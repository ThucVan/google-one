"""No-device Frida target selection and subscription state regression tests."""
import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

source = Path(__file__).resolve().parents[1] / "ultra0.py"
spec = importlib.util.spec_from_file_location("original_flow_guardrails", source)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def mock_dev(device_id, name="com.google.android.apps.subscriptions.red"):
    device = MagicMock()
    device.id = device_id
    device.type = "usb"
    device.get_process.return_value = types.SimpleNamespace(name=name)
    return device


class OriginalFlowGuardrails(unittest.TestCase):
    def test_plan_a_missing_bundle_reports_a_failure_without_opening_checkout(self):
        from multiline_ultra import main
        from tui_core import cli_issue_outcome

        cases = (
            ("add-ultra", "plan_a_initial_required", 3, "30 GB + Gmail Add-on"),
            ("strip-base", "plan_a_add_ultra_required", 4, "30 GB + Ultra"),
        )
        for stage, code, step, required in cases:
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory, \
                    patch("multiline_ultra.FridaBridge") as bridge, \
                    patch("multiline_ultra.configure_console"), patch("builtins.print") as output:
                state = Path(directory) / "state.json"
                report = Path(directory) / "result.json"
                exit_code = main([
                    "--stage", stage, "--state", str(state), "--result-file", str(report),
                    "--expected-account", "selected@example.test", "--expected-device", "fixture-device",
                ])
                self.assertEqual(exit_code, 1)
                bridge.return_value.__enter__.return_value.launch.assert_not_called()
                self.assertFalse(state.exists())
                self.assertEqual(json.loads(report.read_text(encoding="utf-8")),
                                 {"stage": stage, "status": code})
                outcome = cli_issue_outcome([call.args[0] for call in output.call_args_list], step)
                self.assertEqual(outcome.code, code)
                self.assertIn(required, outcome.title)
                self.assertFalse(outcome.can_review)

    def test_plan_a_changes_use_account_purchase_records_without_local_state(self):
        from multiline_ultra import BASE_SKU, GMAIL_SKU, ULTRA_SKU, StateStore, main

        cases = (("add-ultra", [BASE_SKU, GMAIL_SKU], BASE_SKU),
                 ("strip-base", [BASE_SKU, ULTRA_SKU], ULTRA_SKU))
        for stage, products, retained in cases:
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory, \
                    patch("multiline_ultra.FridaBridge", autospec=True) as fake_bridge, \
                    patch("multiline_ultra.manual_confirm", return_value=True), \
                    patch("multiline_ultra.configure_console"):
                state = Path(directory) / "state.json"
                bridge = fake_bridge.return_value.__enter__.return_value
                bridge.expected_account = "selected@example.test"
                existing = {"products": products, "purchaseState": 1, "purchaseToken": "fixture-existing"}
                changed = {"products": [BASE_SKU, ULTRA_SKU] if stage == "add-ultra" else [ULTRA_SKU],
                           "purchaseState": 1, "purchaseToken": "fixture-changed"}
                bridge.verify.side_effect = [[existing, dict(existing)], [changed]]
                bridge.query.return_value = [{
                    "product": ULTRA_SKU, "token": "fixture-ultra",
                    "phases": [{"period": "P1M", "micros": 1000}],
                }]
                bridge.launch.return_value = {"code": 0}
                report = Path(directory) / "result.json"
                self.assertEqual(main([
                    "--stage", stage, "--state", str(state), "--result-file", str(report),
                    "--expected-account", "selected@example.test", "--expected-device", "fixture-device",
                ]), 0)
                message, = bridge.launch.call_args.args
                self.assertEqual(message["oldToken"], "fixture-existing")
                self.assertEqual(message["items"][0], {"product": retained, "keep": True})
                self.assertEqual(StateStore(state).load()["last_stage"], stage)

    def test_plan_a_change_checks_that_the_existing_purchase_matches_before_checkout(self):
        from multiline_ultra import BASE_SKU, GMAIL_SKU, ULTRA_SKU, StageController, StagePrerequisiteError

        store = MagicMock()
        store.load.return_value = {
            "products": [BASE_SKU, GMAIL_SKU],
            "latest_token": "fixture",
            "offer_tokens": {BASE_SKU: "fixture-offer"},
        }
        bridge = MagicMock()
        bridge.query.return_value = [{
            "product": ULTRA_SKU, "token": "fixture-ultra",
            "phases": [{"period": "P1M", "micros": 1000}],
        }]
        existing = {"purchaseToken": "fixture", "purchaseState": 1, "products": [BASE_SKU, GMAIL_SKU]}
        second = dict(existing, purchaseToken="fixture-two")
        bridge.expected_account = "selected@example.test"
        for purchases in ([], [dict(existing, purchaseState=2)],
                          [dict(existing, products=[BASE_SKU])], [existing, second]):
            with self.subTest(purchases=purchases):
                bridge.verify.return_value = purchases
                with self.assertRaises(StagePrerequisiteError):
                    StageController(bridge, store, MagicMock()).run("add-ultra")
                bridge.launch.assert_not_called()

    def test_plan_a_frida_timeout_is_identified_in_the_dashboard(self):
        from multiline_ultra import FridaBridge, StateError
        from tui_core import cli_issue_outcome

        with patch("builtins.print") as output, self.assertRaises(StateError):
            FridaBridge(timeout=0)._wait("offers")
        outcome = cli_issue_outcome([call.args[0] for call in output.call_args_list], 3)
        self.assertEqual(outcome.code, "plan_a_frida_timeout")
        self.assertFalse(outcome.can_review)

    def test_plan_a_paid_preflight_blocks_wrong_account_and_disconnected_device(self):
        import ultra0
        from multiline_ultra import FridaBridge, StateError

        cases = (
            ([], "", "no longer connected"),
            (["fixture-device"], "another@example.com", "different account"),
            (["fixture-device"], "", "Could not verify"),
        )
        for devices, active, error in cases:
            with self.subTest(error=error), \
                 patch("device_diagnostics.locate_adb", return_value="fixture-adb"), \
                 patch("device_selector.online_serials", return_value=devices), \
                 patch.object(ultra0, "ADB"), patch.object(ultra0, "SERIAL"), \
                 patch.object(ultra0, "ensure_root"), \
                 patch.object(ultra0, "current_play_account", return_value=active), \
                 patch.object(ultra0, "launch_app") as launch, \
                 patch.object(ultra0, "ensure_frida_server") as frida:
                bridge = FridaBridge(expected_account="selected@example.com", expected_device="fixture-device")
                bridge.device = MagicMock()
                with self.assertRaisesRegex(StateError, error):
                    bridge._open_verified_device()
                launch.assert_not_called()
                frida.assert_not_called()

    def test_plan_a_paid_preflight_attaches_to_the_verified_transport(self):
        import ultra0
        from multiline_ultra import FridaBridge

        with patch("device_diagnostics.locate_adb", return_value="fixture-adb"), \
             patch("device_selector.online_serials", return_value=["other-device", "fixture-device"]), \
             patch.object(ultra0, "ADB"), patch.object(ultra0, "SERIAL"), \
             patch.object(ultra0, "ensure_root"), \
             patch.object(ultra0, "current_play_account", return_value="selected@example.com"), \
             patch.object(ultra0, "ensure_module_apk"), \
             patch.object(ultra0, "ensure_frida_server"), \
             patch.object(ultra0, "launch_app", return_value=123), \
             patch.object(ultra0, "get_target_frida_device") as target:
            bridge = FridaBridge(expected_account="selected@example.com", expected_device="fixture-device")
            bridge.device = MagicMock()
            with patch.object(bridge, "_load_script"):
                self.assertIs(bridge._open_verified_device(), bridge)
            target.assert_called_once_with(123, "fixture-device")
            target.return_value.attach.assert_called_once_with(123)

    def test_plan_a_paid_preflight_reconnects_dropped_loopback_transport(self):
        import ultra0
        from multiline_ultra import FridaBridge

        with patch("device_diagnostics.locate_adb", return_value="fixture-adb"), \
             patch("device_selector.online_serials", side_effect=[[], [], ["127.0.0.1:16384"]]), \
             patch("device_selector.adb_command") as adb_call, \
             patch.object(ultra0, "ADB"), patch.object(ultra0, "SERIAL"), \
             patch.object(ultra0, "ensure_root"), \
             patch.object(ultra0, "current_play_account", return_value="selected@example.com"), \
             patch.object(ultra0, "ensure_module_apk"), \
             patch.object(ultra0, "ensure_frida_server"), \
             patch.object(ultra0, "launch_app", return_value=123), \
             patch.object(ultra0, "get_target_frida_device") as target:
            bridge = FridaBridge(expected_account="selected@example.com", expected_device="127.0.0.1:16384")
            bridge.device = MagicMock()
            with patch.object(bridge, "_load_script"):
                self.assertIs(bridge._open_verified_device(), bridge)
            adb_call.assert_called_once_with("fixture-adb", "connect", "127.0.0.1:16384", timeout=10)
            target.assert_called_once_with(123, "127.0.0.1:16384")

    def test_plan_a_purchase_check_keeps_only_selected_account_and_cleans_up(self):
        import sqlite3
        from multiline_ultra import query_library_purchases

        local_files = []

        def adb(*args, **kwargs):
            if args[0] != "pull":
                return
            local = Path(args[2])
            local_files.append(local)
            database = sqlite3.connect(local)
            try:
                database.execute("create table ownership (doc_id text, account text, inapp_purchase_data text)")
                for account, token in (("selected@example.com", "fixture-a"),
                                       ("other@example.com", "fixture-b")):
                    data = {"purchaseToken": token, "productIds": ["g1.30gb"], "purchaseState": 0}
                    database.execute("insert into ownership values (?, ?, ?)",
                                     ("g1.30gb", account, json.dumps(data)))
                database.commit()
            finally:
                database.close()

        device = MagicMock()
        device.sh.side_effect = adb
        purchases = query_library_purchases(device, "selected@example.com")
        self.assertEqual([purchase["purchaseToken"] for purchase in purchases], ["fixture-a"])
        device.sh.assert_called_with("shell", "rm", "-f", device.sh.call_args_list[1].args[1], timeout=10)
        self.assertFalse(local_files[0].exists())

    def test_catalog_main_reports_plans_without_account_lookup_or_checkout(self):
        from multiline_ultra import DEFAULT_BILLING_MODULE_SOURCE, FridaBridge

        row = {"product": "g1.30gb", "base_plan": "monthly", "id": "",
               "micros": "1000000", "period": "P1M", "currency": "USD"}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(mod, "find_adb", return_value="fixture-adb"), \
             patch.object(mod, "pick_device"), patch.object(mod, "ensure_root"), \
             patch.object(mod, "ensure_network"), patch.object(mod, "ensure_frida_server"), \
             patch.object(mod, "ensure_module_apk") as module, \
             patch.object(mod, "ensure_vending", return_value=True), \
             patch.object(mod, "launch_app", return_value=123), \
             patch.object(mod, "get_target_frida_device") as target, \
             patch.object(mod, "current_play_account", side_effect=mod.UICaptureError), \
             patch.object(mod, "process") as process, \
             patch.object(FridaBridge, "read_catalog", return_value=[row]) as catalog:
            result_file = Path(directory) / "result.json"
            argv = ["ultra0.py", "--catalog-only", "--result-file", str(result_file)]
            with patch.object(sys, "argv", argv):
                self.assertEqual(mod.main(), 0)
            result = json.loads(result_file.read_text(encoding="utf-8"))

        module.assert_called_once_with(DEFAULT_BILLING_MODULE_SOURCE, "/data/local/tmp/eplus-plan-a-catalog-910.apk")
        catalog.assert_called_once_with(target.return_value, 123, "/data/local/tmp/eplus-plan-a-catalog-910.apk",
                                        report=result)
        process.assert_not_called()
        self.assertEqual(result, {"status": "listed", "offers": [row], "account_binding_verified": False})

    def test_billing_910_catalog_queries_only_plan_a_and_drops_private_fields(self):
        from multiline_ultra import FridaBridge

        target = MagicMock()
        session = target.attach.return_value
        script = session.create_script.return_value
        rows = [
            {"product": "g1.30gb", "id": "", "period": "P1M", "micros": "1000000", "token": "private"},
            {"product": "g1.play.20tb", "period": "P1M", "micros": "1000000"},
            {"product": "g1.ai.pro", "period": "P1Y", "micros": "0"},
        ]

        def emit(payload):
            script.on.call_args.args[1]({"type": "send", "payload": payload}, None)

        script.load.side_effect = lambda: emit({"ev": "ready"})
        script.post.side_effect = lambda _: emit({"ev": "offers", "rows": rows})
        result = FridaBridge.read_catalog(target, 123, "/data/local/tmp/catalog.apk")

        script.post.assert_called_once_with({
            "type": "command", "action": "query",
            "products": ["g1.30gb", "g1.workspace_addon", "g1.ai.pro"],
        })
        self.assertIn("var CATALOG_ONLY = true;", session.create_script.call_args.args[0])
        self.assertEqual([row["product"] for row in result], ["g1.30gb"])
        self.assertNotIn("token", result[0])
        script.unload.assert_called_once()
        session.detach.assert_called_once()

    def test_offer_check_restarts_google_one_once_when_startup_fails(self):
        for pid, status in ((456, "listed"), (0, "app_not_started")):
            with self.subTest(pid=pid), \
                 patch.object(mod, "current_play_account", return_value="test@example.com"), \
                 patch.object(mod, "launch_app", side_effect=[0, pid]) as launch, \
                 patch.object(mod, "query_offers_with_recovery",
                              return_value={"query_complete": True, "offers": [{"id": "test"}]}) as offers:
                result = mod.process("current@device", add=False, list_only=True)
                self.assertEqual(result["status"], status)
                self.assertEqual(launch.call_count, 2)
                if pid:
                    self.assertEqual(offers.call_args.args[0], pid)
                else:
                    offers.assert_not_called()

    def test_read_only_transient_frida_failure_restarts_once(self):
        class TransportError(Exception):
            pass
        frida = types.SimpleNamespace(TransportError=TransportError)
        expected = {"offers": [{"id": "test"}]}
        with patch.dict(sys.modules, {"frida": frida}), \
             patch.object(mod, "run_trial", side_effect=[TransportError(), expected]) as run, \
             patch.object(mod, "ensure_frida_server") as server, \
             patch.object(mod, "launch_app", return_value=456):
            self.assertEqual(mod.query_offers_with_recovery(123, plan="pro"), expected)
        server.assert_called_once()
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args.args[0], 456)
        self.assertTrue(run.call_args.kwargs["list_only"])

    def test_unknown_failure_is_not_retried(self):
        with patch.dict(sys.modules, {"frida": types.SimpleNamespace()}), \
             patch.object(mod, "run_trial", side_effect=RuntimeError("wrong device")) as run, \
             patch.object(mod, "ensure_frida_server") as server:
            with self.assertRaisesRegex(RuntimeError, "wrong device"):
                mod.query_offers_with_recovery(123)
        run.assert_called_once()
        server.assert_not_called()

    def test_android_account_inventory_is_deduplicated_and_not_active_play_identity(self):
        entries = [
            "Account {name=First@Gmail.com, type=com.google}",
            "Account {name=second@example.com, type=com.google}",
            "Account {name=FIRST@gmail.com, type=com.google}",
            "Account {name=third@example.com, type=com.other}",
            "hidden Account {name=REDACTED, type=com.google}",
        ]
        with patch.object(mod, "accounts_on_device", return_value=entries):
            self.assertEqual(mod.available_google_accounts(), [
                "first@gmail.com", "second@example.com"
            ])

    def test_play_account_refuses_ambiguous_multi_account_profile(self):
        def fake_nodes(xml):
            if 'com.android.vending' in xml:
                return [{"desc": "Account and settings", "text": "", "x": 10, "y": 20}]
            return [
                {"desc": "Primary one@example.com", "text": ""},
                {"desc": "Other two@example.com", "text": ""},
            ]

        with patch.object(mod, "ui_xml", side_effect=[
                 '<node package="com.android.vending"/>', 'PROFILE'
             ]), \
             patch.object(mod, "nodes", side_effect=fake_nodes), \
             patch.object(mod, "tap"), \
             patch.object(mod.time, "sleep"), \
             patch.object(mod, "sh") as shell:
            self.assertEqual(mod.current_play_account(), "")
        shell.assert_called_with("shell", "input keyevent 4")

    def test_play_account_accepts_only_one_visible_profile_account(self):
        with patch.object(mod, "ui_xml", side_effect=[
                 '<node package="com.android.vending"/>', 'PROFILE'
             ]), \
             patch.object(mod, "nodes", side_effect=[
                 [{"desc": "Account and settings", "text": "", "x": 10, "y": 20}],
                 [{"desc": "one@example.com", "text": ""},
                  {"desc": "one@example.com", "text": ""}]
             ]), \
             patch.object(mod, "tap"), \
             patch.object(mod.time, "sleep"), \
             patch.object(mod, "sh"):
            self.assertEqual(mod.current_play_account(), "one@example.com")

    def test_play_account_rejects_email_without_opening_profile(self):
        with patch.object(mod, "ui_xml", side_effect=[
                 '<node package="com.android.vending"/>', 'MAIN'
             ]), \
             patch.object(mod, "nodes", side_effect=[
                 [{"desc": "Unrelated label", "text": "", "x": 10, "y": 20}],
                 [{"desc": "one@example.com", "text": ""}]
             ]), \
             patch.object(mod, "sh"):
            self.assertEqual(mod.current_play_account(), "")

    def test_offer_tokens_are_never_saved_in_reports(self):
        device = MagicMock()
        session = MagicMock()
        script = MagicMock()
        device.attach.return_value = session
        session.create_script.return_value = script
        callbacks = {}
        script.on.side_effect = lambda event, handler: callbacks.setdefault(event, handler)

        def simulate_offer():
            callbacks["message"]({
                "type": "send", "payload": {
                    "ev": "offer", "product": "g1.2tb.ai.subs_variant",
                    "id": "12months-eft", "micros": "0", "period": "P1Y",
                    "token": "private-token", "title": "private-title",
                },
            }, None)

            callbacks["message"]({"type": "send", "payload": {"ev": "list_only"}}, None)

        script.load.side_effect = simulate_offer
        with patch.object(mod, "get_target_frida_device", return_value=device):
            report = mod.run_trial(123, list_only=True)
        self.assertEqual(report["offers"][0]["id"], "12months-eft")
        self.assertNotIn("token", report["offers"][0])
        self.assertNotIn("title", report["offers"][0])
        session.detach.assert_called_once()

    def test_read_only_scan_requires_terminal_success(self):
        cases = (
            ([{"ev": "pd", "code": 0}, {"ev": "list_only"}], True),
            ([{"ev": "offer"}, {"ev": "disc"}], False),
            ([{"ev": "offer"}], False),
            ([{"ev": "setup", "code": 3}, {"ev": "plan_a_catalog_done"}], False),
            ([{"ev": "invalid_details"}], False),
            ([{"ev": "pd", "code": 6}], False),
            ([{"ev": "boot_err"}], False),
            ([], False),
        )
        for events, completed in cases:
            with self.subTest(events=events):
                target = MagicMock()
                session = target.attach.return_value
                script = session.create_script.return_value

                def emit():
                    callback = script.on.call_args.args[1]
                    for payload in events:
                        callback({"type": "send", "payload": payload}, None)

                script.load.side_effect = emit
                with patch.object(mod, "get_target_frida_device", return_value=target):
                    report = mod.run_trial(123, wait=0, list_only=True)
                if events and events[0].get("ev") in ("setup", "pd") and events[0].get("code"):
                    self.assertEqual(report["errors"], [events[0]])
                self.assertEqual(report["query_complete"], completed)
                self.assertEqual(report["offers"], [])
                session.detach.assert_called_once()

    def test_late_offer_callback_cannot_publish_after_timeout(self):
        import threading
        target = MagicMock()
        session = target.attach.return_value
        script = session.create_script.return_value
        entered, release = threading.Event(), threading.Event()
        workers = []

        def emit():
            callback = script.on.call_args.args[1]
            worker = threading.Thread(target=callback, args=({"type": "send", "payload": {"ev": "offer"}}, None))
            workers.append(worker)
            worker.start()
            self.assertTrue(entered.wait(2))

        def note(message):
            if message.startswith("offer "):
                entered.set()
                release.wait(2)

        script.load.side_effect = emit
        with patch.object(mod, "get_target_frida_device", return_value=target), patch.object(mod, "note", side_effect=note):
            report = mod.run_trial(123, wait=0, list_only=True)
        release.set()
        workers[0].join(3)
        self.assertFalse(workers[0].is_alive())
        self.assertEqual(report["offers"], [])
        self.assertEqual(report["errors"], [{"ev": "query_timeout"}])

    def test_script_error_keeps_only_safe_diagnostic_fields(self):
        target = MagicMock()
        script = target.attach.return_value.create_script.return_value
        script.load.side_effect = lambda: script.on.call_args.args[1]({
            "type": "error", "description": "TypeError: private-value", "lineNumber": 41,
            "stack": "private-account@example.test",
        }, None)
        with patch.object(mod, "get_target_frida_device", return_value=target):
            report = mod.run_trial(123, wait=0, list_only=True)
        self.assertEqual(report["errors"], [{"ev": "frida_script_error", "kind": "TypeError", "line": 41}])

    def test_standalone_inspect_reports_completeness_and_hides_tokens(self):
        import multiline_ultra as engine
        from contextlib import redirect_stdout
        from io import StringIO
        from tempfile import TemporaryDirectory
        from unittest.mock import patch
        for partial, has_rows, status, code in [
            (False, False, "listed", 0), (True, True, "partial", 0), (True, False, "offer_query_failed", 1),
        ]:
            with self.subTest(status=status), TemporaryDirectory() as tmp:
                report = Path(tmp) / "result.json"
                with patch.object(engine, "FridaBridge") as factory, patch.object(engine, "configure_console"), redirect_stdout(StringIO()) as out:
                    bridge = factory.return_value.__enter__.return_value
                    bridge.query_incomplete = partial
                    bridge.query.return_value = [{"product": "observed", "token": "private-value"}] if has_rows else []
                    bridge.verify.return_value = [{"purchaseToken": "private-value"}]
                    rc = engine.main(["--stage", "inspect", "--result-file", str(report),
                                      "--expected-account", "tester@example.test", "--expected-device", "fixture"])
                self.assertEqual(rc, code)
                self.assertEqual(json.loads(report.read_text())["status"], status)
                self.assertNotIn("private-value", out.getvalue())
                self.assertEqual("observed |" in out.getvalue(), has_rows)
                bridge.launch.assert_not_called()

    def test_catalog_separates_empty_rows_from_invalid_response(self):
        from tui_core import outcome_for_stage

        for payload, status in (({"rows": []}, "listed"), ({}, "offer_query_failed"),
                                ({"rows": {}}, "offer_query_failed"), ({"rows": [None]}, "offer_query_failed"),
                                ({"rows": [{}]}, "offer_query_failed"),
                                ({"rows": [], "incomplete": True}, "offer_query_failed"),
                                ({"rows": [{"product": "g1.30gb", "period": "P1M", "micros": "500"}],
                                  "incomplete": True}, "listed")):
            with self.subTest(payload=payload):
                target = MagicMock()
                script = target.attach.return_value.create_script.return_value

                def emit(event):
                    script.on.call_args.args[1]({"type": "send", "payload": event}, None)

                script.load.side_effect = lambda: emit({"ev": "ready"})
                script.post.side_effect = lambda _: emit({"ev": "offers", **payload})
                with patch.object(mod, "ensure_vending", return_value=True), patch.object(
                        mod, "launch_app", return_value=123), patch.object(mod, "ensure_module_apk"), patch.object(
                        mod, "get_target_frida_device", return_value=target):
                    result = mod.list_plan_a_catalog()
                self.assertEqual(result["status"], status)
                outcome = outcome_for_stage(1, 0, result)
                if result.get("offers"):
                    self.assertTrue(result["incomplete"])
                    self.assertEqual(outcome.title, "Partial offer results")
                else:
                    self.assertEqual(outcome.title, "No matching offers returned" if status == "listed"
                                     else "Could not load offers")
                script.unload.assert_called_once()
                target.attach.return_value.detach.assert_called_once()

    def test_session_is_detached_on_script_failure(self):
        session = MagicMock()
        session.create_script.side_effect = RuntimeError("script failure")
        device = MagicMock()
        device.attach.return_value = session
        with patch.object(mod, "get_target_frida_device", return_value=device):
            with self.assertRaisesRegex(RuntimeError, "script failure"):
                mod.run_trial(123, list_only=True)
        session.detach.assert_called_once()

    def test_serial_match_takes_precedence(self):
        devices = [mock_dev("127.0.0.1:16384"), mock_dev("emulator-5554")]
        module = types.SimpleNamespace(get_device_manager=lambda: types.SimpleNamespace(
            enumerate_devices=lambda: devices))
        with patch.dict(sys.modules, {"frida": module}), \
             patch.object(mod, "verify_adb_target_pid", return_value=mod.PKG):
            self.assertIs(mod.get_target_frida_device(123, "emulator-5554"), devices[1])

    def test_different_frida_devices_do_not_default_to_first(self):
        devices = [mock_dev("device-a"), mock_dev("device-b")]
        module = types.SimpleNamespace(get_device_manager=lambda: types.SimpleNamespace(
            enumerate_devices=lambda: devices))
        with patch.dict(sys.modules, {"frida": module}):
            with self.assertRaisesRegex(RuntimeError, "Cannot map ADB serial"):
                mod.get_target_frida_device(123, "emulator-5554")

    def test_frida_process_enumeration_failure_does_not_block_valid_adb_pid(self):
        device = mock_dev("emulator-5554")
        device.get_process.side_effect = RuntimeError("Android 15 process enumeration unavailable")
        module = types.SimpleNamespace(get_device_manager=lambda: types.SimpleNamespace(
            enumerate_devices=lambda: [device]))
        with patch.dict(sys.modules, {"frida": module}), \
             patch.object(mod, "verify_adb_target_pid", return_value=mod.PKG):
            self.assertIs(mod.get_target_frida_device(11004, "emulator-5554"), device)
        device.get_process.assert_not_called()

    def test_unrelated_adb_process_is_rejected(self):
        from unittest.mock import patch as mock_patch
        device = mock_dev("emulator-5554")
        module = types.SimpleNamespace(get_device_manager=lambda: types.SimpleNamespace(
            enumerate_devices=lambda: [device]))
        with patch.dict(sys.modules, {"frida": module}), \
             mock_patch.object(mod, "verify_adb_target_pid",
                               side_effect=RuntimeError("ADB PID 123 is unrelated")):
            with self.assertRaisesRegex(RuntimeError, "unrelated"):
                mod.get_target_frida_device(123, "emulator-5554")

    def test_missing_purchase_token_has_distinct_failure(self):
        s, message = mod.diagnose_launch_failure(
            {"launched": None, "errors": [{"ev": "no_purchase"}]})
        self.assertEqual(s, "subscription_update_unavailable")
        self.assertIn("token", message)

    def test_read_only_listing_saves_verified_play_account(self):
        with patch.dict(sys.modules, {"frida": types.SimpleNamespace()}), \
             patch.object(mod, "current_play_account", return_value="test@example.com"), \
             patch.object(mod, "launch_app", return_value=123), \
             patch.object(mod, "run_trial", return_value={
                 "offers": [{"id": "12months-eft", "micros": "0"}],
                 "launched": None, "errors": [], "query_complete": True}):
            result = mod.process("current@device", add=False, list_only=True, plan="pro")
        self.assertEqual(result["status"], "listed")
        self.assertEqual(result["detected_play_account"], "test@example.com")

    def test_frida_bridge_wakes_immediately_on_detach_with_sanitized_reason(self):
        import threading
        import time
        from multiline_ultra import FridaBridge, StateError

        for raw_reason, expected_reason in (
            ("process-terminated", "process-terminated"),
            ("crash user@example.com token=SECRET", "unknown"),
        ):
            with self.subTest(raw_reason=raw_reason):
                bridge = FridaBridge(timeout=30)
                bridge.script = MagicMock()
                timer = threading.Timer(0.05, bridge._on_detached, args=(raw_reason, "RAW_CRASH"))
                timer.start()
                started = time.monotonic()
                try:
                    with self.assertRaises(StateError) as ctx:
                        bridge._wait("offers")
                finally:
                    timer.cancel()
                self.assertLess(time.monotonic() - started, 5.0)
                self.assertIn(f"detached ({expected_reason})", str(ctx.exception))
                self.assertNotIn("user@example.com", str(ctx.exception))
                self.assertNotIn("SECRET", str(ctx.exception))
                self.assertNotIn("RAW_CRASH", str(ctx.exception))
                with self.assertRaisesRegex(StateError, expected_reason):
                    bridge.query(["g1.30gb"])
                bridge.script.post.assert_not_called()

    def test_frida_bridge_wakes_immediately_on_billing_disconnect(self):
        import threading
        import time
        from multiline_ultra import FridaBridge, StateError

        bridge = FridaBridge(timeout=30)
        bridge.script = MagicMock()
        timer = threading.Timer(
            0.05, bridge._on_message, args=({"type": "send", "payload": {"ev": "disconnected"}}, None)
        )
        timer.start()
        started = time.monotonic()
        try:
            with self.assertRaisesRegex(StateError, "Google Play Billing service disconnected"):
                bridge._wait("launched")
        finally:
            timer.cancel()
        self.assertLess(time.monotonic() - started, 5.0)
        with self.assertRaisesRegex(StateError, "Google Play Billing service disconnected"):
            bridge.launch({"action": "launch", "stage": "stack-trials"})
        bridge.script.post.assert_not_called()

    def test_frida_bridge_exit_ignores_expected_detach_and_removes_listener(self):
        from multiline_ultra import FRIDA_JS, FridaBridge

        bridge = FridaBridge(timeout=5)
        session = MagicMock()
        script = MagicMock()
        bridge.session = session
        bridge.script = script
        bridge._attach_session_listener()
        session.on.assert_called_once_with("detached", bridge._on_detached)
        script.unload.side_effect = lambda: bridge._on_detached("application-requested")

        bridge.__exit__(None, None, None)

        self.assertNotIn("error", bridge.payloads)
        script.unload.assert_called_once()
        session.off.assert_called_once_with("detached", bridge._on_detached)
        session.detach.assert_called_once()
        self.assertIn("rpc.exports = { dispose: closeBilling };", FRIDA_JS)
        self.assertIn("client.endConnection();", FRIDA_JS)
        self.assertIn("Java.performNow(", FRIDA_JS)


if __name__ == "__main__":
    unittest.main()
