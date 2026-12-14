"""Offline regressions for Pro trial stacking (scan, approval gate, one checkout).

Nothing here connects to a device, Frida or Google Play.
"""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from textual.widgets import Button, Static

import pro_trial_stack as stack
from tui import GoogleAITUI, ProOfferReview
from tui_core import parse_pro_stack_scan, pro_stack_approval_message, filter_pro_offer_review

SERIAL = "emulator-5554"
ACCOUNT = "tester@example.com"


def row(product, micros="0", period="P6M", token="SECRET_TOKEN", offer="trial"):
    return {"product": product, "id": offer, "token": token, "title": "Google AI Pro",
            "phases": [{"micros": micros, "period": period},
                       {"micros": "19990000", "period": "P1M"}]}


class FakeBridge:
    def __init__(self, rows, launch_result=None):
        self.rows = rows
        self.query_incomplete = False
        self.launch_result = {"code": 0} if launch_result is None else launch_result
        self.launched = []
        self.queried = []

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


def run_stack(bridge, **kwargs):
    seen = {}

    def factory(serial, account):
        seen["args"] = (serial, account)
        return bridge

    with redirect_stdout(io.StringIO()) as output:
        code = stack.run(SERIAL, ACCOUNT, bridge_factory=factory, **kwargs)
    return code, output.getvalue(), seen


class SelectionTests(unittest.TestCase):
    def test_only_zero_price_first_phase_sorted_short_to_long(self):
        rows = [
            row("g1.2tb.ai.12months_eft", period="P1Y"),
            row("g1.2tb.ai.2months_eft", period="P2M"),
            row("g1.2tb.ai.6months_eft", micros="1000000"),       # paid first phase
            row("g1.unknown.product"),                             # not a Pro product ID
            row("g1.2tb.ai.4months_eft", token=""),                # no offer token
            row("g1.2tb.ai.3months_eft", micros="free"),           # malformed price
            row("g1.2tb.ai.1month_eft", period="bad"),             # malformed period
            row("g1.2tb.ai.2months_eft", period="P9M"),            # duplicate product
            {"product": "g1.play.ai", "token": "T", "phases": []},
            "not-a-row",
        ]
        picked = stack.select_free_trials(rows)
        self.assertEqual(["g1.2tb.ai.2months_eft", "g1.2tb.ai.12months_eft"],
                         [item["product"] for item in picked])
        self.assertEqual([2.0, 12.0], [item["months"] for item in picked])

    def test_public_rows_never_include_offer_tokens(self):
        public = stack.public_trials(stack.select_free_trials([row("g1.play.2tb.ai", period="P3M")]))
        self.assertEqual([{"product": "g1.play.2tb.ai", "offer": "trial", "months": 3.0,
                           "label": "3 months"}], public)
        self.assertNotIn("SECRET_TOKEN", json.dumps(public))

    def test_catalog_valid_hyphenated_long_sku_survives_scan_and_approval(self):
        product = "g1." + ("a" * 78) + "-" + ("b" * 15)
        with patch.object(stack, "PRO_PRODUCTS", (product,)), \
             patch.object(stack, "MAX_TRIALS", 1):
            scan_bridge = FakeBridge([row(product)])
            scan_code, scan_text, _ = run_stack(scan_bridge)
            self.assertEqual(0, scan_code)
            parsed = parse_pro_stack_scan(scan_text)
            self.assertEqual([product], [item["product"] for item in parsed])

            approved = stack._parse_approved(product)
            launch_bridge = FakeBridge([row(product)])
            launch_code, launch_text, _ = run_stack(
                launch_bridge, launch=True, approved=approved
            )
            self.assertEqual(0, launch_code)
            self.assertEqual(1, len(launch_bridge.launched))
            self.assertEqual([product], launch_bridge.launched[0]["expectedProducts"])
            self.assertIn(stack.LAUNCHED_MARKER, launch_text)

    def test_malformed_input_is_empty(self):
        for value in (None, {}, "x", [None, 1]):
            self.assertEqual([], stack.select_free_trials(value))


class RunTests(unittest.TestCase):
    ROWS = [row("g1.2tb.ai.6months_eft"), row("g1.play.2tb.ai", period="P3M")]

    def test_scan_uses_verified_account_and_device_and_never_launches(self):
        bridge = FakeBridge(self.ROWS)
        code, text, seen = run_stack(bridge)
        self.assertEqual(0, code)
        self.assertEqual((SERIAL, ACCOUNT), seen["args"])
        self.assertEqual([], bridge.launched)
        self.assertNotIn("SECRET_TOKEN", text)
        trials = parse_pro_stack_scan(text)
        self.assertEqual(["g1.play.2tb.ai", "g1.2tb.ai.6months_eft"], [t["product"] for t in trials])

    def test_scan_marks_active_play_purchases_and_filters_them_by_default(self):
        class BridgeWithActive(FakeBridge):
            def query_purchases(self):
                return [
                    {"products": ["g1.play.2tb.ai"], "purchaseState": 1, "purchaseToken": "SECRET_PURCHASE"},
                    {"products": ["g1.2tb.ai.6months_eft"], "purchaseState": 0, "purchaseToken": "PENDING"},
                ]

        bridge = BridgeWithActive(self.ROWS)
        code, text, _ = run_stack(bridge)
        self.assertEqual(0, code)
        self.assertNotIn("SECRET_PURCHASE", text)
        trials = parse_pro_stack_scan(text)
        self.assertTrue(trials[0].get("active"))
        self.assertNotIn("active", trials[1])
        self.assertEqual(["g1.2tb.ai.6months_eft"],
                         [t["product"] for t in filter_pro_offer_review(trials, "all")])
        self.assertEqual(["g1.2tb.ai.6months_eft"],
                         [t["product"] for t in filter_pro_offer_review(trials, "exclude15")])
        self.assertEqual(["g1.play.2tb.ai", "g1.2tb.ai.6months_eft"],
                         [t["product"] for t in filter_pro_offer_review(trials, "custom", [0, 1])])

    def test_incomplete_scan_distinguishes_observed_rows_from_empty(self):
        for rows in ([], self.ROWS):
            with self.subTest(rows=bool(rows)):
                bridge = FakeBridge(rows)
                bridge.query_incomplete = True
                code, text, _ = run_stack(bridge)
                if rows:
                    self.assertEqual(code, 0)
                    self.assertIn("EPLUS_PRO_SCAN_PARTIAL", text)
                    self.assertEqual(len(parse_pro_stack_scan(text)), len(rows))
                else:
                    self.assertNotEqual(code, 0)
                    self.assertIsNone(parse_pro_stack_scan(text))
                    self.assertIn("Scan incomplete", text)
                self.assertEqual(bridge.launched, [])

    def test_launch_opens_one_checkout_with_exactly_the_approved_offers(self):
        bridge = FakeBridge(self.ROWS)
        code, text, _ = run_stack(bridge, launch=True,
                                  approved={"g1.2tb.ai.6months_eft", "g1.play.2tb.ai"})
        self.assertEqual(0, code)
        self.assertEqual(1, len(bridge.launched))
        message = bridge.launched[0]
        self.assertEqual("", message["oldToken"])
        self.assertEqual(["g1.play.2tb.ai", "g1.2tb.ai.6months_eft"], message["expectedProducts"])
        self.assertTrue(all(item["keep"] is False and item["offerToken"] == "SECRET_TOKEN"
                            for item in message["items"]))
        self.assertIn(stack.LAUNCHED_MARKER, text)
        self.assertNotIn("SECRET_TOKEN", text)

    def test_launch_accepts_non_empty_subset_of_observed_offers(self):
        """Exclude 15-Month and Custom Selection pass a subset; it must launch."""
        bridge = FakeBridge(self.ROWS)
        code, text, _ = run_stack(bridge, launch=True, approved={"g1.2tb.ai.6months_eft"})
        self.assertEqual(0, code)
        self.assertEqual(1, len(bridge.launched))
        message = bridge.launched[0]
        self.assertEqual(["g1.2tb.ai.6months_eft"], message["expectedProducts"])
        self.assertIn(stack.LAUNCHED_MARKER, text)

    def test_launch_refuses_when_approved_product_is_no_longer_observed(self):
        bridge = FakeBridge(self.ROWS)
        code, text, _ = run_stack(bridge, launch=True, approved={"g1.2tb.ai.12months_eft"})
        self.assertEqual(2, code)
        self.assertEqual([], bridge.launched)
        self.assertIn(stack.CHANGED_MARKER, text)
        self.assertNotIn(stack.LAUNCHED_MARKER, text)

    def test_launch_without_approval_or_trials_never_opens_checkout(self):
        bridge = FakeBridge(self.ROWS)
        self.assertEqual(1, run_stack(bridge, launch=True)[0])
        empty = FakeBridge([row("g1.2tb.ai.6months_eft", micros="990000")])
        self.assertEqual(2, run_stack(empty, launch=True, approved={"g1.2tb.ai.6months_eft"})[0])
        self.assertEqual([], bridge.launched + empty.launched)

    def test_launch_failure_response_is_not_reported_as_launched(self):
        for raw_code, expected in (
            (6, "code=6"),
            ("-1", "code=-1"),
            (False, "code=unknown"),
            ("token=SECRET", "code=unknown"),
            (None, "code=unknown"),
        ):
            with self.subTest(raw_code=raw_code):
                bridge = FakeBridge(self.ROWS, launch_result={"code": raw_code, "message": "PRIVATE_MSG"})
                code, text, _ = run_stack(bridge, launch=True,
                                          approved={"g1.2tb.ai.6months_eft", "g1.play.2tb.ai"})
                self.assertEqual(1, code)
                self.assertNotIn(stack.LAUNCHED_MARKER, text)
                self.assertIn(expected, text)
                self.assertNotIn("SECRET", text)
                self.assertNotIn("PRIVATE_MSG", text)

    def test_bridge_detach_surfaces_safe_detail_and_preserves_unknown_launch_outcome(self):
        from multiline_ultra import StateError

        class DetachedDuringQuery(FakeBridge):
            def query(self, products):
                raise StateError("frida: Google One billing session detached (process-terminated).")

        code, text, _ = run_stack(DetachedDuringQuery([]), launch=True, approved={"g1.play.2tb.ai"})
        self.assertEqual(1, code)
        self.assertIn(stack.NOT_OPENED_MARKER, text)
        self.assertIn("process-terminated", text)

        class DetachedDuringLaunch(FakeBridge):
            def launch(self, message):
                raise StateError("billing: Google Play Billing service disconnected.")

        code, text, _ = run_stack(DetachedDuringLaunch(self.ROWS), launch=True, approved={"g1.play.2tb.ai"})
        self.assertEqual(1, code)
        self.assertNotIn(stack.NOT_OPENED_MARKER, text)
        self.assertIn("Google Play Billing service disconnected", text)

    def test_engine_errors_are_reported_without_raw_exception_text(self):
        class Boom(FakeBridge):
            def query(self, products):
                raise RuntimeError("C:\\private\\path token=SECRET")

        code, text, _ = run_stack(Boom([]))
        self.assertEqual(1, code)
        self.assertNotIn("SECRET", text)
        self.assertNotIn("private", text)

    def test_invalid_identity_is_rejected_before_any_bridge_use(self):
        factory = MagicMock()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(1, stack.run("bad serial;", ACCOUNT, bridge_factory=factory))
            self.assertEqual(1, stack.run(SERIAL, "not-an-email", bridge_factory=factory))
        factory.assert_not_called()

    def test_cli_requires_explicit_mode_and_validates_approved_list(self):
        with self.assertRaises(SystemExit):
            stack.main(["--serial", SERIAL, "--account", ACCOUNT])
        with redirect_stdout(io.StringIO()):
            self.assertEqual(1, stack.main(["--serial", SERIAL, "--account", ACCOUNT,
                                            "--launch", "--approved", "g1.evil.sku"]))
            self.assertEqual(1, stack.main(["--serial", SERIAL, "--account", ACCOUNT,
                                            "--launch"]))

    def test_default_bridge_is_account_and_device_verified(self):
        with patch("multiline_ultra.FridaBridge") as bridge:
            stack._open_bridge(SERIAL, ACCOUNT)
        bridge.assert_called_once_with(expected_account=ACCOUNT, expected_device=SERIAL)

    def test_prelaunch_error_marks_not_opened_while_launch_exception_does_not(self):
        class PrelaunchBoom(FakeBridge):
            def query(self, products):
                raise RuntimeError("boom before launch")

        code, text, _ = run_stack(PrelaunchBoom([]), launch=True, approved={"g1.play.2tb.ai"})
        self.assertEqual(1, code)
        self.assertIn(stack.NOT_OPENED_MARKER, text)

        class LaunchBoom(FakeBridge):
            def launch(self, message):
                raise RuntimeError("boom during launch")

        code, text, _ = run_stack(LaunchBoom(self.ROWS), launch=True, approved={"g1.play.2tb.ai"})
        self.assertEqual(1, code)
        self.assertNotIn(stack.NOT_OPENED_MARKER, text)


class CloseBlockingAppsTests(unittest.TestCase):
    @staticmethod
    def fake_adb(running):
        calls = []

        def adb_command(adb, *args, timeout=8):
            calls.append(args)
            tail = args[3:]
            if tail[0] == "pidof":
                alive = tail[1] in running
                return SimpleNamespace(returncode=0 if alive else 1, stdout="1234\n" if alive else "")
            return SimpleNamespace(returncode=0, stdout="")

        return adb_command, calls

    def test_closes_only_running_google_one_and_google_pay(self):
        import device_selector as selector

        fake, calls = self.fake_adb({selector.GOOGLE_ONE, "com.google.android.apps.walletnfcrel"})
        with patch.object(selector, "adb_command", fake):
            closed = selector.close_blocking_apps("adb", SERIAL)
        self.assertEqual(["Google One", "Google Pay"], closed)
        stopped = [call[-1] for call in calls if "force-stop" in call]
        self.assertEqual([selector.GOOGLE_ONE, "com.google.android.apps.walletnfcrel"], stopped)
        self.assertTrue(all(call[:2] == ("-s", SERIAL) for call in calls))

    def test_nothing_running_stops_nothing(self):
        import device_selector as selector

        fake, calls = self.fake_adb(set())
        with patch.object(selector, "adb_command", fake):
            self.assertEqual([], selector.close_blocking_apps("adb", SERIAL))
        self.assertFalse(any("force-stop" in call for call in calls))

    def test_adb_failure_never_raises(self):
        import device_selector as selector

        with patch.object(selector, "adb_command", return_value=None):
            self.assertEqual([], selector.close_blocking_apps("adb", SERIAL))

    def test_stack_run_closes_apps_before_the_engine_opens(self):
        order = []
        bridge = FakeBridge([row("g1.2tb.ai.6months_eft")])

        def factory(serial, account):
            order.append("bridge")
            return bridge

        with redirect_stdout(io.StringIO()):
            stack.run(SERIAL, ACCOUNT, bridge_factory=factory,
                      prepare=lambda serial: order.append(("close", serial)))
        self.assertEqual([("close", SERIAL), "bridge"], order)

    def test_stack_run_does_not_close_apps_for_invalid_identity(self):
        prepare = MagicMock()
        with redirect_stdout(io.StringIO()):
            stack.run("bad serial;", ACCOUNT, prepare=prepare, bridge_factory=MagicMock())
        prepare.assert_not_called()

    def test_runtime_lookup_closes_apps_only_when_requested(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "runtime_lookup", Path(__file__).resolve().parents[1] / "scripts" / "runtime-lookup.py")
        lookup = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lookup)
        fake_ultra = SimpleNamespace(current_play_account=lambda restart=False: ACCOUNT,
                                     UICaptureError=RuntimeError)
        for flag in (False, True):
            close = MagicMock()
            with (
                patch.dict("sys.modules", {"ultra0": fake_ultra}),
                patch("device_diagnostics.locate_adb", return_value="adb"),
                patch("device_selector.online_serials", return_value=[SERIAL]),
                patch("device_selector.same_boot_transports", return_value=True),
                patch("device_selector.adb_command",
                      return_value=SimpleNamespace(returncode=0, stdout="eplus-adb-check\n")),
                patch("device_selector.close_blocking_apps", close),
            ):
                result = lookup.read_active_play_profile(close_apps=flag)
            self.assertEqual("ready", result["status"])
            self.assertEqual(flag, close.called)


class ParsingTests(unittest.TestCase):
    def test_parse_rejects_malformed_and_missing_results(self):
        for text in ("", "no marker", "EPLUS_PRO_STACK:{bad", 'EPLUS_PRO_STACK:{"a":1}',
                     'EPLUS_PRO_STACK:[{"product":"x y","offer":"o","label":"l"}]',
                     'EPLUS_PRO_STACK:[1]'):
            self.assertIsNone(parse_pro_stack_scan(text))
        self.assertEqual([], parse_pro_stack_scan("EPLUS_PRO_STACK:[]"))

    def test_approval_text_keeps_billing_warnings(self):
        text = pro_stack_approval_message(
            [{"product": "g1.play.2tb.ai", "offer": "o", "label": "3 months"}], ACCOUNT)
        for fragment in ("g1.play.2tb.ai", "never taps Subscribe", "amount due today",
                         "not additive", "does not guarantee", "te***@example.com"):
            self.assertIn(fragment, text)
        self.assertNotIn(ACCOUNT, text)


    def test_pro_review_filters_are_read_only(self):
        trials = [
            {"product": "g1.2tb.ai.15months_eft", "label": "15 months"},
            {"product": "g1.2tb.ai.18months_eft", "label": "18 months"},
        ]
        self.assertEqual(trials, filter_pro_offer_review(trials))
        self.assertEqual(trials[1:], filter_pro_offer_review(trials, "exclude15"))
        self.assertEqual(trials[:1], filter_pro_offer_review(trials, "custom", [0]))
        self.assertEqual([], filter_pro_offer_review(trials, "custom", []))
        self.assertEqual(2, len(trials))

    def test_antigravity_warning_for_reported_sku(self):
        text = pro_stack_approval_message(
            [{"product": "g1.2tb.ai.15months_eft", "label": "15 months"}], ACCOUNT)
        self.assertIn("Antigravity warning:", text)
        self.assertIn("community reports", text)
        self.assertIn("Google has not confirmed", text)
        self.assertIn("compatibility is not guaranteed", text)

    def test_other_trials_do_not_claim_antigravity_compatibility(self):
        text = pro_stack_approval_message(
            [{"product": "g1.2tb.ai.18months_eft", "label": "18 months"}], ACCOUNT)
        self.assertNotIn("Antigravity warning:", text)
        self.assertIn("compatibility is not guaranteed", text)


SCAN_OK = SimpleNamespace(returncode=0, stdout="EPLUS_PRO_STACK:" + json.dumps([
    {"product": "g1.play.2tb.ai", "offer": "o", "months": 3.0, "label": "3 months"},
    {"product": "g1.2tb.ai.6months_eft", "offer": "o", "months": 6.0, "label": "6 months"}]))
LAUNCH_OK = SimpleNamespace(returncode=0, stdout="EPLUS_PRO_STACK_LAUNCHED\nCheckout opened")


class DefaultTabTests(unittest.IsolatedAsyncioTestCase):
    async def test_main_opens_on_pro_unless_a_step_is_requested(self):
        import tui

        for argv, expected in (([], "pro"), (["--step", "1"], "settings"), (["--sequence"], "settings")):
            with patch.object(tui, "GoogleAITUI") as app:
                tui.main(argv)
            self.assertEqual(expected, app.call_args.kwargs["initial_tab"], argv)

    async def test_pro_tab_is_visible_on_start_and_other_tabs_still_work(self):
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory), initial_tab="pro")
            with patch.object(app, "_poll_connection"):
                async with app.run_test(size=(90, 20)) as pilot:
                    self.assertTrue(app.query_one("#pro_group").display)
                    self.assertFalse(app.query_one("#settings_group").display)
                    self.assertTrue(app.query_one("#tab_pro").has_class("active-tab"))
                    await pilot.click("#tab_settings")
                    self.assertTrue(app.query_one("#settings_group").display)
                    self.assertTrue(app.query_one("#quickstart").visible)

    def test_windows_launcher_passes_step_only_when_requested(self):
        script = (Path(__file__).resolve().parents[1] / "run-all.ps1").read_text(encoding="utf-8")
        start = script.index('$tuiArgs = @((Join-Path $PSScriptRoot "tui.py"))')
        block = script[start:script.index("& $pythonPath @tuiArgs")]
        self.assertNotIn('"tui.py"), "--step"', block)
        self.assertIn('if ($AllStages -or $PSBoundParameters.ContainsKey("Step"))', block)

    async def test_default_constructor_still_opens_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            app = GoogleAITUI(repo=Path(directory))
            with patch.object(app, "_poll_connection"):
                async with app.run_test(size=(90, 20)):
                    self.assertTrue(app.query_one("#settings_group").display)


async def press(app, pilot, selector):
    """Press a button directly: a pointer click can miss while layout is still settling."""
    await pilot.pause()
    app.screen.query_one(selector, Button).press()
    await pilot.pause()


async def settle(app, pilot, condition, attempts=100):
    """Wait for background workers and the UI to reach a state (load-tolerant)."""
    for _ in range(attempts):
        await app.workers.wait_for_complete()
        await pilot.pause()
        if condition():
            return
        await pilot.pause(0.05)
    raise AssertionError("dashboard did not reach the expected state")


def approval_open(app):
    return isinstance(app.screen, ProOfferReview)


def idle(app):
    return not app.busy and not app._diagnosing


class StackDashboardTests(unittest.IsolatedAsyncioTestCase):
    def make_app(self, directory, account=ACCOUNT):
        app = GoogleAITUI(repo=Path(directory))
        app._selected_account = account
        return app

    async def test_run_step_opens_review_with_default_all_and_no_checkout(self):
        from textual.widgets import Select, SelectionList
        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory)
            with (
                patch.object(app, "_checkout_device", return_value=SERIAL),
                patch.object(app, "_poll_connection"),
                patch("tui.run_child", side_effect=[SCAN_OK, LAUNCH_OK]) as run,
            ):
                async with app.run_test(size=(110, 35)) as pilot:
                    await pilot.click("#tab_pro")
                    await press(app, pilot, "#stack_pro_step")
                    await settle(app, pilot, lambda: approval_open(app))
                    self.assertEqual(1, run.call_count)
                    self.assertIn("--scan", run.call_args.args[0])
                    self.assertIsInstance(app.screen, ProOfferReview)
                    mode = app.screen.query_one("#pro_review_mode", Select)
                    choices = app.screen.query_one("#pro_review_custom", SelectionList)
                    self.assertEqual("all", mode.value)
                    self.assertIn("Review", str(app.query_one("#stage_pro", Static).render()))
                    self.assertFalse(choices.display)
                    mode.value = "exclude15"
                    await pilot.pause()
                    self.assertFalse(choices.display)
                    mode.value = "custom"
                    await pilot.pause()
                    self.assertTrue(choices.display)
                    choices.deselect(1)
                    await pilot.pause()
                    self.assertIn("1 observed offer(s) shown.", str(app.screen.query_one("#pro_review_count", Static).render()))
                    self.assertNotIn("6 months", str(app.screen.query_one("#pro_review_rows", Static).render()))
                    choices.deselect(0)
                    await pilot.pause()
                    self.assertIn("No offers selected.", str(app.screen.query_one("#pro_review_rows", Static).render()))
                    button = app.screen.query_one("#pro_review_continue", Button)
                    self.assertTrue(button.disabled)
                    self.assertEqual(1, run.call_count)
                    choices.select(0)
                    await pilot.pause()
                    self.assertFalse(button.disabled)
                    await press(app, pilot, "#pro_review_continue")
                    await settle(app, pilot, lambda: run.call_count == 2 and not approval_open(app))
                    launch_cmd = run.call_args_list[1].args[0]
                    self.assertIn("--launch", launch_cmd)
                    self.assertIn("--approved", launch_cmd)
                    self.assertIn("g1.play.2tb.ai", launch_cmd[launch_cmd.index("--approved") + 1])
                    self.assertFalse(app.busy)
                    self.assertFalse(app.query_one("#stack_pro_step", Button).disabled)
                    self.assertIn("Completed", str(app.query_one("#stage_pro", Static).render()))
                    self.assertIn("Checkout opened on Android", str(app.query_one("#state", Static).render()))

    async def test_review_warning_follows_visible_offers(self):
        from textual.widgets import Select
        from tui_core import PRO_15_MONTH_PRODUCT
        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory)
            with patch.object(app, "_poll_connection"):
                async with app.run_test(size=(90, 20)) as pilot:
                    app.push_screen(ProOfferReview([
                        {"product": PRO_15_MONTH_PRODUCT, "label": "15 months"},
                        {"product": "example.other", "label": "Other offer"},
                    ], partial=True))
                    await pilot.pause()
                    warning = app.screen.query_one("#pro_review_warning", Static)
                    mode = app.screen.query_one("#pro_review_mode", Select)
                    self.assertIn("Community reports", str(warning.render()))
                    self.assertIn("not confirmed by Google", str(warning.render()))
                    mode.value = "exclude15"
                    await pilot.pause()
                    self.assertIn("All Offers includes only offers observed", str(warning.render()))
                    self.assertNotIn("Community reports", str(warning.render()))
                    self.assertIn("compatibility is not guaranteed", str(warning.render()))
                    mode.value = "all"
                    await pilot.pause()
                    self.assertIn("Community reports", str(warning.render()))

    async def test_active_play_offers_are_skipped_by_default_and_bulk_buttons_work(self):
        from textual.widgets import Select, SelectionList
        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory)
            with patch.object(app, "_poll_connection"):
                async with app.run_test(size=(110, 35)) as pilot:
                    app.push_screen(ProOfferReview([
                        {"product": "g1.play.2tb.ai", "label": "3 months", "active": True},
                        {"product": "g1.2tb.ai.6months_eft", "label": "6 months"},
                    ]))
                    await pilot.pause()
                    self.assertIn("1 observed offer(s) shown. (1 active in Play skipped)",
                                  str(app.screen.query_one("#pro_review_count", Static).render()))
                    table_text = str(app.screen.query_one("#pro_review_rows", Static).render())
                    self.assertIn("Plan", table_text)
                    self.assertIn("Google AI Pro", table_text)
                    self.assertIn("6 months", table_text)
                    self.assertNotIn("g1.2tb.ai.6months_eft", table_text)
                    self.assertFalse(app.screen.query_one("#pro_review_bulk").display)
                    mode = app.screen.query_one("#pro_review_mode", Select)
                    mode.value = "custom"
                    await pilot.pause()
                    self.assertTrue(app.screen.query_one("#pro_review_bulk").display)
                    choices = app.screen.query_one("#pro_review_custom", SelectionList)
                    self.assertEqual([1], choices.selected)
                    self.assertIn("1 of 2 selected",
                                  str(app.screen.query_one("#pro_review_count", Static).render()))
                    await press(app, pilot, "#pro_review_clear")
                    self.assertEqual([], choices.selected)
                    self.assertTrue(app.screen.query_one("#pro_review_continue", Button).disabled)
                    self.assertIn("0 of 2 selected",
                                  str(app.screen.query_one("#pro_review_count", Static).render()))
                    await press(app, pilot, "#pro_review_select_all")
                    self.assertEqual([0, 1], choices.selected)
                    self.assertFalse(app.screen.query_one("#pro_review_continue", Button).disabled)

    async def test_offer_table_fits_compact_and_standard_widths_without_wrapping(self):
        rows = [
            {"product": f"g1.2tb.ai.{i}months_eft", "label": f"{i} months", "offer": f"eft-{i}months"}
            for i in range(2, 10)
        ] + [
            {"product": "g1.gemini.2tb.12months_eft", "label": "12 months (1 year)", "offer": "eft-12months"},
            {"product": "g1.2tb.ai.15months_eft", "label": "15 months", "offer": "eft-15months"},
        ]
        for size in ((90, 20), (110, 35)):
            with tempfile.TemporaryDirectory() as directory:
                app = self.make_app(directory)
                with patch.object(app, "_poll_connection"):
                    async with app.run_test(size=size) as pilot:
                        app.push_screen(ProOfferReview(rows, partial=True))
                        await pilot.pause()
                        rows_widget = app.screen.query_one("#pro_review_rows", Static)
                        table_text = str(rows_widget.render())
                        lines = table_text.splitlines()
                        self.assertGreater(len(lines), 4)
                        self.assertLessEqual(max(len(line) for line in lines), rows_widget.region.size.width)
                        self.assertEqual(len(lines), rows_widget.region.size.height)
                        self.assertIn("Google AI Pro", table_text)
                        self.assertNotIn("g1.gemini.2tb.12months_eft", table_text)
                        self.assertIn("12 months (1 year)", table_text)
                        self.assertIn("15m warn", table_text)
                        if size == (90, 20):
                            self.assertGreaterEqual(app.screen.query_one("#pro_review_scroll").region.size.height, 5)

    async def test_duplicate_plan_labels_keep_sku_identity_across_filters(self):
        from sku_catalog import CATALOG
        from textual.widgets import Select, SelectionList
        first, second = CATALOG.pro_trial_products[:2]
        rows = [
            {"product": first, "label": "12 months", "offer": "fixture-a"},
            {"product": second, "label": "12 months", "offer": "fixture-b"},
        ]
        for size in ((90, 20), (110, 35)):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as directory:
                app = self.make_app(directory)
                selected = []
                with patch.object(app, "_poll_connection"):
                    async with app.run_test(size=size) as pilot:
                        screen = ProOfferReview(rows)
                        app.push_screen(screen, selected.append)
                        await pilot.pause()
                        table = str(screen.query_one("#pro_review_rows", Static).render())
                        self.assertIn(first, table)
                        self.assertIn(second, table)
                        screen.query_one("#pro_review_mode", Select).value = "custom"
                        await pilot.pause()
                        screen.query_one("#pro_review_custom", SelectionList).deselect(0)
                        await pilot.pause()
                        table = str(screen.query_one("#pro_review_rows", Static).render())
                        self.assertNotIn(first, table)
                        self.assertIn(second, table)
                        await pilot.click("#pro_review_continue")
                        await pilot.pause()
                        self.assertEqual(selected, [[second]])

    async def test_profile_callback_does_not_leave_stale_scanning_state(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory)
            with patch.object(app, "_poll_connection"), patch("tui.run_child") as run:
                async with app.run_test(size=(90, 20)):
                    app._set_pro_state("Scanning")
                    app._accounts_loading = True
                    app._start_pro_stack_scan(active_profile=(ACCOUNT, SERIAL))
                    self.assertIn("Ready", str(app.query_one("#stage_pro", Static).render()))
                    run.assert_not_called()
                    app._accounts_loading = False

    async def test_cancel_review_never_launches(self):
        for cancel_with_escape in (False, True):
            with self.subTest(escape=cancel_with_escape), tempfile.TemporaryDirectory() as directory:
                app = self.make_app(directory)
                with (
                    patch.object(app, "_checkout_device", return_value=SERIAL),
                    patch.object(app, "_poll_connection"),
                    patch("tui.run_child", return_value=SCAN_OK) as run,
                ):
                    async with app.run_test(size=(110, 35)) as pilot:
                        await pilot.click("#tab_pro")
                        await press(app, pilot, "#stack_pro_step")
                        await settle(app, pilot, lambda: approval_open(app))
                        if cancel_with_escape:
                            await pilot.press("escape")
                        else:
                            await press(app, pilot, "#pro_review_cancel")
                        await settle(app, pilot, lambda: idle(app) and not approval_open(app))
                        self.assertIn("Ready", str(app.query_one("#stage_pro", Static).render()))
                        self.assertEqual(1, run.call_count)
                        self.assertIn("No checkout opened", str(app.query_one("#message", Static).render()))

    async def test_launch_failure_reports_failed(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory)
            fail = SimpleNamespace(returncode=1, stdout="EPLUS_ISSUE:launch_failed\n")
            with (
                patch.object(app, "_checkout_device", return_value=SERIAL),
                patch.object(app, "_poll_connection"),
                patch("tui.run_child", side_effect=[SCAN_OK, fail]) as run,
            ):
                async with app.run_test(size=(110, 35)) as pilot:
                    await pilot.click("#tab_pro")
                    await press(app, pilot, "#stack_pro_step")
                    await settle(app, pilot, lambda: approval_open(app))
                    await press(app, pilot, "#pro_review_continue")
                    await settle(app, pilot, lambda: run.call_count == 2 and not approval_open(app))
                    self.assertIn("Failed", str(app.query_one("#stage_pro", Static).render()))
                    self.assertIn("Checkout outcome unknown", str(app.query_one("#state", Static).render()))
                    self.assertFalse(app.busy)

    async def test_prelaunch_device_mismatch_reports_checkout_was_not_opened(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory)
            fail = SimpleNamespace(
                returncode=1,
                stdout=f"EPLUS_ISSUE:checkout_device_mismatch\n{stack.NOT_OPENED_MARKER}\n[X] Pro trial stacking stopped: off\n",
                stderr="",
            )
            with (
                patch.object(app, "_checkout_device", return_value=SERIAL),
                patch.object(app, "_poll_connection"),
                patch("tui.run_child", side_effect=[SCAN_OK, fail]) as run,
            ):
                async with app.run_test(size=(110, 35)) as pilot:
                    await pilot.click("#tab_pro")
                    await press(app, pilot, "#stack_pro_step")
                    await settle(app, pilot, lambda: approval_open(app))
                    await press(app, pilot, "#pro_review_continue")
                    await settle(app, pilot, lambda: run.call_count == 2 and not approval_open(app))
                    self.assertIn("Failed", str(app.query_one("#stage_pro", Static).render()))
                    self.assertIn("Pro · Checkout was not opened", str(app.query_one("#state", Static).render()))
                    self.assertIn("Selected Android device is unavailable", str(app.query_one("#message", Static).render()))
                    self.assertFalse(app.busy)

    async def test_billing_installer_mismatch_surfaces_guidance_on_pro_scan_and_launch(self):
        from tui import SetupNotice

        scan_mismatch = SimpleNamespace(
            returncode=1,
            stdout="EPLUS_ISSUE:billing_installer_mismatch\n[X] Pro trial stacking stopped: Play Store Billing for Google One is bound to a different Google account than the one selected.\n",
            stderr="",
        )
        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory)
            with (
                patch.object(app, "_checkout_device", return_value=SERIAL),
                patch.object(app, "_poll_connection"),
                patch("tui.run_child", return_value=scan_mismatch),
            ):
                async with app.run_test(size=(110, 35)) as pilot:
                    await pilot.click("#tab_pro")
                    await press(app, pilot, "#stack_pro_step")
                    await settle(app, pilot, lambda: isinstance(app.screen, SetupNotice))
                    self.assertIn("Failed", str(app.query_one("#stage_pro", Static).render()))
                    self.assertIn("bound to another account", str(app.query_one("#message", Static).render()))

        launch_mismatch = SimpleNamespace(
            returncode=1,
            stdout=f"EPLUS_ISSUE:billing_installer_mismatch\n{stack.NOT_OPENED_MARKER}\n",
            stderr="",
        )
        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory)
            with (
                patch.object(app, "_checkout_device", return_value=SERIAL),
                patch.object(app, "_poll_connection"),
                patch("tui.run_child", side_effect=[SCAN_OK, launch_mismatch]) as run,
            ):
                async with app.run_test(size=(110, 35)) as pilot:
                    await pilot.click("#tab_pro")
                    await press(app, pilot, "#stack_pro_step")
                    await settle(app, pilot, lambda: approval_open(app))
                    await press(app, pilot, "#pro_review_continue")
                    await settle(app, pilot, lambda: run.call_count == 2 and not approval_open(app))
                    self.assertIn("Pro · Checkout was not opened", str(app.query_one("#state", Static).render()))
                    self.assertIn("bound to another account", str(app.query_one("#message", Static).render()))

    async def test_reads_active_play_account_without_prior_offer_check(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory, None)
            profile = json.dumps({"status": "ready", "account": ACCOUNT.upper(), "serial": SERIAL})
            with (
                patch.object(app, "_checkout_device", return_value=None),
                patch.object(app, "_poll_connection"),
                patch.object(app, "_account_runtime_value", return_value=profile) as lookup,
                patch("tui.run_child", return_value=SCAN_OK) as run,
            ):
                async with app.run_test(size=(110, 35)) as pilot:
                    await pilot.click("#tab_pro")
                    await press(app, pilot, "#stack_pro_step")
                    await settle(app, pilot, lambda: approval_open(app))
                    lookup.assert_called_once_with("active-play-profile", close_apps=True)
                    command = run.call_args.args[0]
                    self.assertIn("--scan", command)
                    self.assertEqual(SERIAL, command[command.index("--serial") + 1])
                    self.assertEqual(ACCOUNT, command[command.index("--account") + 1])
                    await press(app, pilot, "#pro_review_cancel")
                    self.assertEqual(1, run.call_count)
                    self.assertFalse(app.busy)

    async def test_unreadable_or_mismatched_play_account_starts_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            cases = (
                (None, {"status": "device_missing"}),
                (None, {"status": "ui_capture_failed"}),
                ("other@example.com", {"status": "ready", "account": ACCOUNT, "serial": SERIAL}),
            )
            for selected, data in cases:
                app = self.make_app(directory, selected)
                with (
                    patch.object(app, "_checkout_device", return_value=None),
                    patch.object(app, "_poll_connection"),
                    patch.object(app, "_account_runtime_value", return_value=json.dumps(data)),
                    patch("tui.run_child") as run,
                ):
                    async with app.run_test(size=(110, 35)) as pilot:
                        await pilot.click("#tab_pro")
                        await press(app, pilot, "#stack_pro_step")
                        await settle(app, pilot, lambda: idle(app))
                        run.assert_not_called()
                        self.assertFalse(app.busy)
                        self.assertFalse(app._diagnosing)
                        self.assertFalse(app.query_one("#stack_pro_step", Button).disabled)

    async def test_empty_scan_opens_no_approval(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory)
            empty = SimpleNamespace(returncode=0, stdout="EPLUS_PRO_STACK:[]")
            with (
                patch.object(app, "_checkout_device", return_value=SERIAL),
                patch.object(app, "_poll_connection"),
                patch("tui.run_child", return_value=empty) as run,
            ):
                async with app.run_test(size=(110, 35)) as pilot:
                    await pilot.click("#tab_pro")
                    await press(app, pilot, "#stack_pro_step")
                    await settle(app, pilot, lambda: idle(app) and run.call_count == 1)
                    self.assertNotIsInstance(app.screen, ProOfferReview)
                    self.assertEqual(1, run.call_count)
                    self.assertFalse(app.busy)
                    self.assertIn("Completed", str(app.query_one("#stage_pro", Static).render()))

    async def test_scan_failure_releases_controls(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory)
            with (
                patch.object(app, "_checkout_device", return_value=SERIAL),
                patch.object(app, "_poll_connection"),
                patch("tui.run_child", return_value=SimpleNamespace(returncode=1, stdout="")) as run,
            ):
                async with app.run_test(size=(90, 20)) as pilot:
                    await pilot.click("#tab_pro")
                    await press(app, pilot, "#stack_pro_step")
                    await settle(app, pilot, lambda: idle(app) and run.call_count == 1)
                    self.assertNotIsInstance(app.screen, ProOfferReview)
                    self.assertIn("Failed", str(app.query_one("#stage_pro", Static).render()))
                    self.assertFalse(app.query_one("#stack_pro_step", Button).disabled)

    async def test_stack_button_is_visible_at_compact_size(self):
        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory)
            with patch.object(app, "_poll_connection"):
                async with app.run_test(size=(90, 20)) as pilot:
                    await pilot.click("#tab_pro")
                    pro = app.query_one("#pro_group")
                    button = pro.query_one("#stack_pro_step", Button)
                    self.assertTrue(pro.region.contains_region(button.region))
                    self.assertLess(app.query_one("#status_panel").region.y, 20)

    async def test_scan_can_be_stopped_without_opening_checkout(self):
        import threading

        calls = []

        class Child:
            pid, returncode = 4244, None

            def __init__(self):
                self.released = threading.Event()

            def poll(self):
                return self.returncode

        def blocking_scan(command, *, timeout, cancellable=False, on_start=None, **kwargs):
            child = Child()
            calls.append((command, cancellable, child))
            on_start(child)
            child.released.wait(10)
            on_start(None)
            return SimpleNamespace(returncode=child.returncode, stdout="")

        def kill(child):
            child.returncode = 1
            child.released.set()

        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory)
            with (
                patch.object(app, "_checkout_device", return_value=SERIAL),
                patch.object(app, "_poll_connection"),
                patch("tui.run_child", side_effect=blocking_scan),
                patch.object(GoogleAITUI, "_kill_process_tree", side_effect=kill) as killer,
            ):
                async with app.run_test(size=(90, 20)) as pilot:
                    await pilot.click("#tab_pro")
                    await press(app, pilot, "#stack_pro_step")
                    for _ in range(50):
                        if calls:
                            break
                        await pilot.pause(0.05)
                    command, cancellable, child = calls[0]
                    self.assertIn("--scan", command)
                    self.assertTrue(cancellable)
                    stop = app.query_one("#pro_scan_stop", Button)
                    self.assertTrue(stop.display)
                    self.assertFalse(stop.disabled)
                    self.assertEqual("Stop scan", str(stop.label))
                    self.assertEqual(stop.region.y, app.query_one("#stack_pro_label").region.y)
                    self.assertEqual(stop.region.width, 18)
                    self.assertFalse(app.query_one("#stack_pro_step", Button).display)
                    self.assertTrue(app.query_one("#stack_pro_step", Button).disabled)
                    self.assertFalse(app.query_one("#stop", Button).display)
                    await pilot.click("#tab_settings")
                    self.assertTrue(app.query_one("#stop", Button).display)
                    await pilot.click("#tab_pro")
                    self.assertFalse(app.query_one("#stop", Button).display)
                    self.assertTrue(app.query_one("#pro_scan_stop", Button).display)
                    await pilot.click("#pro_scan_stop")
                    await settle(app, pilot, lambda: idle(app))
                    killer.assert_called_once_with(child)
                    self.assertEqual(1, len(calls))
                    self.assertNotIsInstance(app.screen, ProOfferReview)
                    self.assertIn("Ready", str(app.query_one("#stage_pro", Static).render()))
                    self.assertIn("Pro · Scan stopped", str(app.query_one("#state", Static).render()))
                    self.assertIn("No checkout was opened", str(app.query_one("#message", Static).render()))
                    self.assertFalse(app.query_one("#stop", Button).display)
                    self.assertFalse(app.query_one("#pro_scan_stop", Button).display)
                    self.assertTrue(app.query_one("#stack_pro_step", Button).display)
                    self.assertFalse(app.query_one("#stack_pro_step", Button).disabled)

    async def test_opening_pro_checkout_has_no_stop(self):
        import threading

        calls = []
        release = threading.Event()

        def fake_run(command, *, timeout, cancellable=False, on_start=None, **kwargs):
            calls.append((command, cancellable, on_start))
            if "--scan" in command:
                return SCAN_OK
            release.wait(10)
            return LAUNCH_OK

        with tempfile.TemporaryDirectory() as directory:
            app = self.make_app(directory)
            with (
                patch.object(app, "_checkout_device", return_value=SERIAL),
                patch.object(app, "_poll_connection"),
                patch("tui.run_child", side_effect=fake_run),
                patch.object(GoogleAITUI, "_kill_process_tree") as killer,
            ):
                async with app.run_test(size=(110, 35)) as pilot:
                    await pilot.click("#tab_pro")
                    await press(app, pilot, "#stack_pro_step")
                    await settle(app, pilot, lambda: approval_open(app))
                    await press(app, pilot, "#pro_review_continue")
                    for _ in range(50):
                        if len(calls) == 2:
                            break
                        await pilot.pause(0.05)
                    command, cancellable, on_start = calls[1]
                    self.assertIn("--launch", command)
                    self.assertFalse(cancellable)
                    self.assertIsNone(on_start)
                    self.assertTrue(app.busy)
                    self.assertFalse(app.query_one("#stop", Button).display)
                    self.assertFalse(app.query_one("#pro_scan_stop", Button).display)
                    self.assertEqual("Opening...", str(app.query_one("#stack_pro_step", Button).label))
                    app.stop_pressed()
                    killer.assert_not_called()
                    release.set()
                    await settle(app, pilot, lambda: idle(app))
                    killer.assert_not_called()
                    self.assertIn("Checkout opened on Android", str(app.query_one("#state", Static).render()))


if __name__ == "__main__":
    unittest.main()
