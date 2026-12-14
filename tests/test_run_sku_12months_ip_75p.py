"""Offline regressions for the single-SKU checkout of g1.2tb.ai.12months_ip_75p.

Nothing here connects to a device, Frida or Google Play.
"""
import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import run_sku_12months_ip_75p as single

SERIAL = "emulator-5554"
ACCOUNT = "tester@example.com"
SKU = "g1.2tb.ai.12months_ip_75p"
TOKEN = "SECRET_OFFER_TOKEN"


def phase(micros, period="P12M", formatted="$0.00", currency="USD", cycles=None):
    value = {"micros": micros, "period": period, "formatted": formatted, "currency": currency}
    if cycles is not None:
        value["cycles"] = cycles
    return value


def row(product=SKU, offer="trial", token=TOKEN, phases=None):
    return {"product": product, "id": offer, "token": token,
            "phases": phases if phases is not None else [
                phase("0", "P12M", "$0.00", "USD", 1),
                phase("1299990000", "P12M", "$1299.99", "USD"),
            ]}


BASE_PLAN = [phase("1299990000", "P12M", "$1299.99", "USD")]


class FakeBridge:
    def __init__(self, rows, launch_result=None):
        self.rows = rows
        self.query_incomplete = False
        self.launch_result = {"code": 0} if launch_result is None else launch_result
        self.queried = []
        self.launched = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def query(self, products):
        self.queried.append(list(products))
        return self.rows

    def launch(self, message):
        self.launched.append(message)
        return self.launch_result


def run_single(bridge, **kwargs):
    def factory(serial, account):
        return bridge

    output = io.StringIO()
    with redirect_stdout(output):
        code = single.run(SERIAL, ACCOUNT, bridge_factory=factory, **kwargs)
    return code, output.getvalue()


def answers(*values):
    queue = list(values)
    return lambda _prompt="": queue.pop(0)


class SelectOffersTest(unittest.TestCase):
    def test_only_target_sku_and_introductory_offer_first(self):
        rows = [
            row(phases=BASE_PLAN),
            row(product="g1.2tb.ai.15months_eft"),
            row(product="g1.2tb.ai.18months_eft", offer="other"),
            {"product": SKU, "id": "no_token", "phases": BASE_PLAN},
            {"product": SKU, "id": "bad_phases", "token": "t", "phases": []},
            row(offer="intro"),
        ]
        offers = single.select_sku_offers(rows)
        self.assertEqual(2, len(offers))
        self.assertEqual("intro", offers[0]["id"])
        self.assertEqual(2, len(offers[0]["phases"]))
        self.assertEqual(1, len(offers[1]["phases"]))

    def test_duplicates_are_collapsed(self):
        rows = [row(), row()]
        self.assertEqual(1, len(single.select_sku_offers(rows)))

    def test_invalid_input_is_not_a_list(self):
        self.assertEqual([], single.select_sku_offers(None))
        self.assertEqual([], single.select_sku_offers("nope"))

    def test_public_offers_and_digest_hide_tokens(self):
        offers = single.select_sku_offers([row()])
        public = single.public_offers(offers)
        self.assertNotIn("token", public[0])
        self.assertEqual(public, single.public_offers(single.select_sku_offers([row()])))
        self.assertEqual(64, len(single.approval_digest(public)))

    def test_offer_line_has_no_token(self):
        offers = single.select_sku_offers([row()])
        text = single.format_offer_line(offers[0], 1)
        self.assertIn("offerId=trial", text)
        self.assertIn("phase 2", text)
        self.assertNotIn(TOKEN, text)

    def test_launch_message_targets_only_the_selected_offer(self):
        offers = single.select_sku_offers([row()])
        message = single.build_launch_message(offers[0])
        self.assertEqual([{"product": SKU, "offerToken": TOKEN, "keep": False}], message["items"])
        self.assertEqual([SKU], message["expectedProducts"])

    def test_mask_account_hides_the_local_part(self):
        self.assertEqual("te***@example.com", single.mask_account(ACCOUNT))
        self.assertEqual("***", single.mask_account(""))


class RunTest(unittest.TestCase):
    def test_scan_never_launches_and_leaks_nothing(self):
        bridge = FakeBridge([row()])
        code, output = run_single(bridge, scan_only=True)
        self.assertEqual(0, code)
        self.assertIn(single.SCAN_MARKER, output)
        self.assertEqual([], bridge.launched)
        self.assertNotIn(TOKEN, output)
        self.assertNotIn(ACCOUNT, output)
        self.assertIn("te***@example.com", output)
        self.assertEqual([[SKU]], bridge.queried)

    def test_interactive_decline_does_not_launch(self):
        for answer in ("n", "no", "", "nope"):
            with self.subTest(answer=answer):
                bridge = FakeBridge([row()])
                code, output = run_single(bridge, input_fn=answers(answer))
                self.assertEqual(0, code)
                self.assertIn("Cancelled", output)
                self.assertEqual([], bridge.launched)
                self.assertNotIn(single.LAUNCHED_MARKER, output)

    def test_interactive_confirm_launches_exact_sku(self):
        for answer in ("y", "Y", "yes", "YES", " y "):
            with self.subTest(answer=answer):
                bridge = FakeBridge([row()])
                code, output = run_single(bridge, input_fn=answers(answer))
                self.assertEqual(0, code)
                self.assertIn(single.LAUNCHED_MARKER, output)
                self.assertEqual(1, len(bridge.launched))
                message = bridge.launched[0]
                self.assertEqual("single-sku", message["stage"])
                self.assertEqual([{"product": SKU, "offerToken": TOKEN, "keep": False}],
                                 message["items"])
                self.assertNotIn(TOKEN, output)
                self.assertIn(single.WARNING, output)

    def test_multi_offer_selection_picks_the_chosen_offer(self):
        bridge = FakeBridge([row(offer="base", token="T1", phases=BASE_PLAN), row(offer="intro", token="T2")])
        # The introductory offer is listed first, so index 1 selects it.
        code, output = run_single(bridge, input_fn=answers("1", "YES"))
        self.assertEqual(0, code)
        self.assertEqual("T2", bridge.launched[0]["items"][0]["offerToken"])
        self.assertIn("offerId=intro", output)

    def test_multi_offer_selection_can_choose_the_base_plan(self):
        bridge = FakeBridge([row(offer="base", token="T1", phases=BASE_PLAN), row(offer="intro", token="T2")])
        code, _output = run_single(bridge, input_fn=answers("2", "YES"))
        self.assertEqual(0, code)
        self.assertEqual("T1", bridge.launched[0]["items"][0]["offerToken"])

    def test_multi_offer_selection_enter_defaults_to_first_offer(self):
        bridge = FakeBridge([row(offer="base", token="T1", phases=BASE_PLAN), row(offer="intro", token="T2")])
        code, output = run_single(bridge, input_fn=answers("", "y"))
        self.assertEqual(0, code)
        self.assertEqual("T2", bridge.launched[0]["items"][0]["offerToken"])
        self.assertIn(single.LAUNCHED_MARKER, output)

    def test_multi_offer_selection_can_cancel(self):
        bridge = FakeBridge([row(offer="base", token="T1", phases=BASE_PLAN), row(offer="intro", token="T2")])
        code, output = run_single(bridge, input_fn=answers("q"))
        self.assertEqual(0, code)
        self.assertIn("Cancelled", output)
        self.assertEqual([], bridge.launched)

    def test_offer_flag_filters_by_offer_id(self):
        bridge = FakeBridge([row(offer="base", token="T1", phases=BASE_PLAN), row(offer="intro", token="T2")])
        code, _output = run_single(bridge, offer_id="intro", input_fn=answers("YES"))
        self.assertEqual(0, code)
        self.assertEqual("T2", bridge.launched[0]["items"][0]["offerToken"])

    def test_offer_flag_unknown_does_not_launch(self):
        bridge = FakeBridge([row()])
        code, output = run_single(bridge, offer_id="missing")
        self.assertEqual(1, code)
        self.assertIn("[X]", output)
        self.assertEqual([], bridge.launched)

    def test_approve_digest_match_launches(self):
        digest = single.approval_digest(single.public_offers(single.select_sku_offers([row()])))
        bridge = FakeBridge([row()])
        code, output = run_single(bridge, approved=digest)
        self.assertEqual(0, code)
        self.assertIn(single.LAUNCHED_MARKER, output)
        self.assertEqual(1, len(bridge.launched))

    def test_approve_digest_mismatch_stops(self):
        bridge = FakeBridge([row()])
        code, output = run_single(bridge, approved="0" * 64)
        self.assertEqual(2, code)
        self.assertIn(single.CHANGED_MARKER, output)
        self.assertEqual([], bridge.launched)

    def test_billing_error_code_returns_one(self):
        bridge = FakeBridge([row()], launch_result={"code": 5})
        code, output = run_single(bridge, input_fn=answers("YES"))
        self.assertEqual(1, code)
        self.assertIn("code=5", output)
        self.assertNotIn(single.LAUNCHED_MARKER, output)

    def test_missing_offers_returns_one(self):
        bridge = FakeBridge([])
        code, output = run_single(bridge, scan_only=True)
        self.assertEqual(1, code)
        self.assertIn("[X]", output)

    def test_other_sku_is_not_used(self):
        bridge = FakeBridge([row(product="g1.2tb.ai.15months_eft")])
        code, _output = run_single(bridge, scan_only=True)
        self.assertEqual(1, code)

    def test_invalid_device_or_account_is_refused(self):
        bridge = FakeBridge([row()])
        output = io.StringIO()
        with redirect_stdout(output):
            code = single.run("bad serial", ACCOUNT, bridge_factory=lambda s, a: bridge)
        self.assertEqual(1, code)
        self.assertEqual([], bridge.queried)

    def test_bridge_exception_is_sanitized(self):
        class Boom(FakeBridge):
            def query(self, products):
                raise RuntimeError("token=%s" % TOKEN)

        bridge = Boom([row()])
        code, output = run_single(bridge, scan_only=True)
        self.assertEqual(1, code)
        self.assertIn("[X]", output)
        self.assertNotIn(TOKEN, output)


    def test_closed_stdin_cancels_instead_of_crashing(self):
        def boom(_prompt=""):
            raise EOFError

        bridge = FakeBridge([row()])
        code, output = run_single(bridge, input_fn=boom)
        self.assertEqual(0, code)
        self.assertIn("Cancelled", output)
        self.assertEqual([], bridge.launched)


class MuMuDetectionTest(unittest.TestCase):
    def test_connect_mumu_device_probes_ports_and_returns_serial(self):
        seen = []

        def serials(adb):
            return list(seen) and ["127.0.0.1:16384"] or []

        def command(adb, *args, **_kwargs):
            if args[:2] == ("connect", "127.0.0.1:16384"):
                seen.append("127.0.0.1:16384")
            return None

        with patch.object(single, "online_serials", side_effect=serials), \
                patch.object(single, "adb_command", side_effect=command), \
                patch.object(single, "auto_select_device",
                             side_effect=lambda adb, serials=None: (serials or [None])[0]), \
                redirect_stdout(io.StringIO()) as output:
            resolved = single.connect_mumu_device("adb")
        self.assertEqual("127.0.0.1:16384", resolved)
        self.assertIn("127.0.0.1:16384", output.getvalue())

    def test_connect_mumu_device_uses_mumu_manager_port_first(self):
        attempts = []

        def command(adb, *args, **_kwargs):
            attempts.append(args)
            return None

        with patch.object(single, "online_serials", return_value=[]), \
                patch.object(single, "mumu_running_adb_ports", return_value=["16416"]), \
                patch.object(single, "adb_command", side_effect=command), \
                patch.object(single, "auto_select_device", return_value=""), \
                redirect_stdout(io.StringIO()):
            self.assertEqual("", single.connect_mumu_device("adb"))
        self.assertEqual(("connect", "127.0.0.1:16416"), attempts[0][:2])
        # The manager port is already in MUMU_ADB_PORTS, so it is tried only once.
        self.assertEqual(len(attempts), len(single.MUMU_ADB_PORTS))
        self.assertIn("16416", single.MUMU_ADB_PORTS)

    def test_connect_mumu_device_skips_probing_when_already_online(self):
        with patch.object(single, "online_serials", return_value=["emulator-5554"]), \
                patch.object(single, "adb_command") as command, \
                patch.object(single, "auto_select_device", return_value="emulator-5554"):
            self.assertEqual("emulator-5554", single.connect_mumu_device("adb"))
        command.assert_not_called()

    def test_mumu_running_adb_ports_reads_manager_metadata(self):
        payload = '{"index": "0", "is_android_started": true, "adb_port": 16384}'
        manager = "MuMuManager.exe"
        completed = type("R", (), {"returncode": 0, "stdout": payload})()
        with patch.object(single.subprocess, "run", return_value=completed), \
                patch("mumu_remote.find_manager", return_value=manager):
            self.assertEqual(["16384"], single.mumu_running_adb_ports())

    def test_mumu_running_adb_ports_tolerates_bad_output(self):
        completed = type("R", (), {"returncode": 0, "stdout": "not json"})()
        with patch.object(single.subprocess, "run", return_value=completed), \
                patch("mumu_remote.find_manager", return_value="MuMuManager.exe"):
            self.assertEqual([], single.mumu_running_adb_ports())
        with patch.object(single.subprocess, "run", side_effect=OSError), \
                patch("mumu_remote.find_manager", return_value="MuMuManager.exe"):
            self.assertEqual([], single.mumu_running_adb_ports())

    def test_resolve_device_reports_multiple_devices_clearly(self):
        with patch.object(single, "find_adb_binary", return_value="adb"), \
                patch.object(single, "auto_select_device", return_value=None), \
                patch.object(single, "online_serials",
                             return_value=["127.0.0.1:16384", "emulator-5554"]):
            with self.assertRaises(ValueError) as raised:
                single.resolve_device_and_account(None, None)
        message = str(raised.exception)
        self.assertIn("--serial", message)
        self.assertIn("127.0.0.1:16384", message)

    def test_resolve_device_reports_mumu_guidance_when_none_found(self):
        with patch.object(single, "find_adb_binary", return_value="adb"), \
                patch.object(single, "auto_select_device", return_value=None), \
                patch.object(single, "connect_mumu_device", return_value=""), \
                patch.object(single, "online_serials", return_value=[]):
            with self.assertRaises(ValueError) as raised:
                single.resolve_device_and_account(None, None)
        message = str(raised.exception)
        self.assertIn("MuMu", message)
        self.assertIn("--serial", message)

    def test_resolve_device_uses_connected_mumu_serial(self):
        with patch.object(single, "find_adb_binary", return_value="adb"), \
                patch.object(single, "auto_select_device", side_effect=[None, "127.0.0.1:16384"]), \
                patch.object(single, "connect_mumu_device", return_value="127.0.0.1:16384"), \
                patch.object(single, "online_serials", return_value=[]), \
                patch.dict("os.environ", {}, clear=False):
            serial, account = single.resolve_device_and_account(None, ACCOUNT)
        self.assertEqual("127.0.0.1:16384", serial)
        self.assertEqual(ACCOUNT, account)

    def test_resolve_device_reconnects_dropped_loopback_serial(self):
        with patch.object(single, "find_adb_binary", return_value="adb"), \
                patch.object(single, "online_serials", return_value=[]), \
                patch.object(single, "reconnect_loopback_serial", return_value=True) as reconnect:
            serial, account = single.resolve_device_and_account("127.0.0.1:16384", ACCOUNT)
        reconnect.assert_called_once_with("adb", "127.0.0.1:16384")
        self.assertEqual("127.0.0.1:16384", serial)
        self.assertEqual(ACCOUNT, account)


if __name__ == "__main__":
    unittest.main()
