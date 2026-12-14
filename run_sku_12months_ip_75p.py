#!/usr/bin/env python3
"""Single-SKU Google Play checkout for ``g1.2tb.ai.12months_ip_75p``.

This is a focused, standalone entrypoint for one explicit product ID. It reuses
the maintained Frida billing bridge and the existing validation helpers; it does
not reimplement any Android, Frida, account or Google Play Billing logic.

Modes:

* ``--scan``             Query the product and print the observed offers
                         (token-free JSON on stdout). Opens no checkout.
* ``--approve DIGEST``   Re-query and open ONE checkout only if the freshly
                         observed offers still match the reviewed digest.
* ``--launch``           Interactive: press Enter to accept the first offer
                         (or type an index when several are returned) and then
                         type ``y`` to open checkout.
* no mode                Same as ``--launch`` (interactive confirmation).

Opening the checkout is not a purchase: nothing is subscribed until the user
taps Subscribe inside Google Play, where the real price and renewal terms are
authoritative. Offer tokens and full account addresses are never printed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

from device_diagnostics import locate_adb
from device_selector import auto_select_device, adb_command, online_serials, reconnect_loopback_serial
from pro_trial_stack import _close_blocking_apps, _open_bridge
from ultra_checkout import _ensure_pinned_frida, _safe_offer

TARGET_SKU = "g1.2tb.ai.12months_ip_75p"
SCAN_MARKER = "EPLUS_SKU_SCAN:"
LAUNCHED_MARKER = "EPLUS_SKU_LAUNCHED"
CHANGED_MARKER = "EPLUS_SKU_CHANGED"
# ADB TCP ports observed on MuMu Player and other Android emulators. 16384 is
# the MuMu Player 12 default; the others cover older builds and BlueStacks.
MUMU_ADB_PORTS = ("16384", "7555", "16416", "16448", "16480", "62001", "21503")
_MUMU_INSTALL_NAMES = (
    ("Netease", "MuMuPlayer-12.0", "shell"),
    ("Netease", "MuMuPlayerGlobal-12.0", "shell"),
    ("Netease", "MuMuPlayer-12.0", "nx_device", "12.0", "shell"),
    ("Netease", "MuMu Player 12", "shell"),
    ("Netease", "MuMu", "nx_main"),
    ("Netease", "MuMu", "nx_device", "12.0", "shell"),
)
_MUMU_DRIVE_ROOTS = ("C:/", "D:/", "E:/", "F:/")
_MUMU_PROGRAM_DIRS = ("Program Files", "Program Files (x86)")

WARNING = (
    "Refunds are not guaranteed. This opens a real Google Play checkout for "
    "g1.2tb.ai.12months_ip_75p and Google Play may charge the full local price. "
    "Check the price, the introductory phase (if any) and the renewal terms in "
    "Google Play before tapping Subscribe."
)
AFTER_LAUNCH = (
    "Checkout is open on Android; nothing is confirmed yet. Verify the product, "
    "today's charge and the renewal date and price in Google Play, then decide "
    "manually whether to tap Subscribe. Cancel in Google Play to avoid any charge."
)

_ACCOUNT_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_SERIAL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,89}")
_DIGEST_RE = re.compile(r"[0-9a-f]{64}")


def mask_account(account: object) -> str:
    """Keep only the first two local characters so no full address is printed."""
    text = account if isinstance(account, str) else ""
    local, separator, domain = text.partition("@")
    if not separator or not local:
        return "***"
    return local[:2] + "***@" + domain


def _phase_key(phase: dict) -> tuple:
    return (phase.get("micros"), phase.get("currency"), phase.get("period"),
            phase.get("cycles"))


def select_sku_offers(rows: object, sku: str = TARGET_SKU) -> list[dict]:
    """Return validated, deduplicated offers for exactly one product ID.

    Invalid rows (no token, malformed phases) are dropped. Offers with an
    introductory or discounted first phase are listed before plain base plans,
    preserving the order Google Play returned within each group.
    """
    offers: list[dict] = []
    seen: set[tuple] = set()
    if not isinstance(rows, list):
        return offers
    for row in rows:
        if not isinstance(row, dict) or row.get("product") != sku:
            continue
        safe = _safe_offer(row)
        if safe is None:
            continue
        key = (safe["id"], tuple(_phase_key(phase) for phase in safe["phases"]))
        if key in seen:
            continue
        seen.add(key)
        offers.append(safe)
    offers.sort(key=lambda offer: 0 if len(offer["phases"]) > 1 else 1)
    return offers


def public_offers(offers: list[dict]) -> list[dict]:
    """Strip private offer tokens before printing or hashing."""
    rows = []
    for offer in offers:
        rows.append({
            "product": offer["product"],
            "id": offer["id"],
            "phases": [
                {key: phase[key] for key in ("micros", "formatted", "currency", "period", "cycles")
                 if key in phase}
                for phase in offer["phases"]
            ],
        })
    return rows


def approval_digest(public: list[dict]) -> str:
    payload = json.dumps(public, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def format_offer_line(offer: dict, index: int) -> str:
    """Render one offer without exposing its purchase token."""
    parts = []
    for position, phase in enumerate(offer["phases"], 1):
        detail = "%s (%s, %s" % (phase.get("formatted"), phase.get("currency"), phase.get("period"))
        if "cycles" in phase:
            detail += ", cycles=%s" % phase["cycles"]
        detail += ")"
        parts.append("phase %d: %s" % (position, detail))
    label = offer.get("id") or "(base)"
    return "[%d] offerId=%s | %s" % (index, label, " -> ".join(parts))


def build_launch_message(offer: dict) -> dict:
    return {
        "action": "launch",
        "stage": "single-sku",
        "oldToken": "",
        "items": [{"product": offer["product"], "offerToken": offer["token"], "keep": False}],
        "expectedProducts": [offer["product"]],
    }


def _mumu_adb_candidates() -> list[Path]:
    """List ADB binaries shipped with MuMu Player, without downloading anything."""
    paths: list[Path] = []
    try:
        import mumu_remote

        manager = mumu_remote.find_manager()
    except Exception:
        manager = None
    if manager is not None:
        base = Path(manager).parent
        paths.extend([base / "adb.exe", base.parent / "shell" / "adb.exe",
                      base.parent / "nx_main" / "adb.exe",
                      base.parent / "nx_device" / "12.0" / "shell" / "adb.exe"])
    for drive in _MUMU_DRIVE_ROOTS:
        for program in _MUMU_PROGRAM_DIRS:
            for parts in _MUMU_INSTALL_NAMES:
                paths.append(Path(drive) / program / Path(*parts) / "adb.exe")
    return paths


def find_adb_binary() -> str | None:
    """Locate any usable ADB, falling back to MuMu Player's bundled copy."""
    found = locate_adb()
    if found:
        return found
    return next((str(path) for path in _mumu_adb_candidates() if path.is_file()), None)


def mumu_running_adb_ports() -> list[str]:
    """Read running MuMu instances' ADB ports; never launches the emulator."""
    try:
        import mumu_remote

        manager = mumu_remote.find_manager()
        result = subprocess.run([str(manager), "info", "-v", "all"],
                                capture_output=True, text=True, errors="replace",
                                timeout=8, check=False)
    except Exception:
        return []
    if result.returncode:
        return []
    try:
        data = json.loads(result.stdout)
    except (TypeError, ValueError):
        return []
    if not isinstance(data, dict):
        return []
    instances = ([data] if any(key in data for key in ("adb_port", "index", "vmindex"))
                 else list(data.values()))
    ports: list[str] = []
    for instance in instances:
        if not isinstance(instance, dict):
            continue
        port = instance.get("adb_port")
        if type(port) is int and 1 <= port <= 65535:
            value = str(port)
            if value not in ports:
                ports.append(value)
    return ports


def connect_mumu_device(adb: str, *, ports: list[str] | tuple[str, ...] | None = None) -> str:
    """Auto-connect a running MuMu/emulator ADB port and return one serial."""
    online = online_serials(adb)
    if online:
        return auto_select_device(adb, serials=online) or ""
    candidates: list[str] = []
    for port in [*(ports if ports is not None else mumu_running_adb_ports()), *MUMU_ADB_PORTS]:
        value = str(port).strip()
        if value.isdecimal() and value not in candidates:
            candidates.append(value)
    for port in candidates:
        adb_command(adb, "connect", "127.0.0.1:%s" % port, timeout=5)
        online = online_serials(adb)
        if online:
            print("Connected emulator ADB at 127.0.0.1:%s." % port)
            return auto_select_device(adb, serials=online) or ""
    return ""


def resolve_device_and_account(serial: str | None, account: str | None) -> tuple[str, str]:
    """Use the explicit values when supplied, otherwise resolve them safely."""
    adb = find_adb_binary()
    if not adb:
        raise ValueError("ADB is unavailable. Install Android platform-tools or start MuMu Player.")
    # Keep the shared engine on the same ADB binary this script resolved.
    os.environ.setdefault("ADB_PATH", adb)
    resolved = serial or ""
    if not resolved:
        resolved = auto_select_device(adb) or ""
        if not resolved:
            if not online_serials(adb):
                resolved = connect_mumu_device(adb)
            online = online_serials(adb)
            if not resolved and len(online) > 1:
                raise ValueError("Multiple Android devices are connected (%s). "
                                 "Pass --serial to select one." % ", ".join(online))
            if not resolved:
                raise ValueError("No connected Android/MuMu device was found. Start MuMu Player, "
                                 "enable ADB debugging, or pass --serial 127.0.0.1:<port>.")
    elif adb and resolved not in online_serials(adb):
        # A loopback MuMu transport can drop between runs; re-attach it.
        reconnect_loopback_serial(adb, resolved)
    if not _SERIAL_RE.fullmatch(resolved):
        raise ValueError("The Android device identifier is invalid.")
    resolved_account = account or ""
    if not resolved_account:
        import ultra0

        ultra0.ADB = adb
        ultra0.SERIAL = resolved
        ultra0.ensure_root()
        try:
            resolved_account = ultra0.current_play_account(restart=True) or ""
        except Exception:
            resolved_account = ""
    if not _ACCOUNT_RE.fullmatch(resolved_account):
        raise ValueError("Could not determine the active Google Play account.")
    return resolved, resolved_account


def _safe_code(code: object) -> str:
    if type(code) in (int, str) and re.fullmatch(r"-?[0-9]{1,6}", str(code)):
        return str(code)
    return "unknown"


def _ask(input_fn, prompt: str) -> str | None:
    """Read one answer; ``None`` means stdin closed or the user pressed Ctrl+C."""
    try:
        return input_fn(prompt)
    except (EOFError, KeyboardInterrupt):
        print("")
        return None


def run(serial: str, account: str, *, scan_only: bool = False, offer_id: str = "",
        approved: str | None = None, bridge_factory=_open_bridge, prepare=None,
        input_fn=input) -> int:
    if not _SERIAL_RE.fullmatch(serial or "") or not _ACCOUNT_RE.fullmatch(account or ""):
        print("[X] A valid Android device and Google Play account are required.")
        return 1
    try:
        if bridge_factory is _open_bridge:
            _ensure_pinned_frida()
        if prepare:
            prepare(serial)
        with bridge_factory(serial, account) as bridge:
            offers = select_sku_offers(bridge.query([TARGET_SKU]))
            if not offers:
                print("[X] No offers returned by Google Play for %s." % TARGET_SKU)
                return 1
            if offer_id:
                offers = [offer for offer in offers if offer["id"] == offer_id]
                if not offers:
                    print("[X] No offer with id %s was returned for %s." % (offer_id, TARGET_SKU))
                    return 1
            print("Device: %s" % serial)
            print("Account: %s" % mask_account(account))
            print("Product: %s" % TARGET_SKU)
            for index, offer in enumerate(offers, 1):
                print(format_offer_line(offer, index))
            if scan_only:
                print(SCAN_MARKER + json.dumps(public_offers(offers), ensure_ascii=True))
                return 0
            if approved is not None:
                if len(offers) == 1:
                    matches = offers if approval_digest(public_offers(offers)) == approved else []
                else:
                    matches = [offer for offer in offers
                               if approval_digest(public_offers([offer])) == approved]
                if len(matches) != 1:
                    print(CHANGED_MARKER)
                    print("[!] The observed offers changed since you reviewed them. "
                          "No checkout was opened. Scan again and review the new list.")
                    return 2
                selected = matches[0]
            else:
                selected = offers[0]
                if len(offers) > 1:
                    answer = _ask(input_fn, "Select offer [1-%d] (Enter for 1, or q to cancel): "
                                  % len(offers))
                    if answer is None:
                        print("Cancelled. No checkout was opened.")
                        return 0
                    text = answer.strip()
                    if text:
                        if not text.isdigit() or not 1 <= int(text) <= len(offers):
                            print("Cancelled. No checkout was opened.")
                            return 0
                        selected = offers[int(text) - 1]
                print(WARNING)
                print("Selected: " + format_offer_line(selected, 1))
                answer = _ask(input_fn, "Type y or YES to open Google Play checkout for %s [y/N]: "
                              % TARGET_SKU)
                if (answer or "").strip().lower() not in ("y", "yes"):
                    print("Cancelled. No checkout was opened.")
                    return 0
            result = bridge.launch(build_launch_message(selected)) or {}
            code = result.get("code")
            if type(code) not in (int, str) or code not in (0, "0"):
                print("[X] Google Play did not open the checkout (code=%s)." % _safe_code(code))
                return 1
            print(LAUNCHED_MARKER)
            print(AFTER_LAUNCH)
            if bridge_factory is _open_bridge:
                # Google Play renders the payment sheet in its own activity
                # after the billing call returns; stay attached long enough for
                # that activity to start before tearing the Frida session down.
                time.sleep(2.0)
            return 0
    except SystemExit as exc:
        if "root" in str(exc).lower():
            print("[X] Android root access is unavailable. Enable root in emulator settings and restart.")
        else:
            print("[X] Android preflight stopped before checking offers.")
        return 1
    except Exception as exc:  # The engine raises StateError with user-safe text.
        name = type(exc).__name__
        if name in {"StateError", "UserAborted"}:
            message = str(exc)
            if len(message) > 200 or any(ord(char) < 32 for char in message):
                message = "The single-SKU checkout stopped. Check Google Play before retrying."
            print("[X] %s" % message)
        elif isinstance(exc, ValueError):
            print("[X] %s" % str(exc))
        elif isinstance(exc, RuntimeError) and str(exc) == "Frida 16.5.9 installation failed.":
            print("[X] Frida 16.5.9 could not be installed. Check pip/network or run: "
                  "python -m pip install frida==16.5.9")
        else:
            print("[X] The offer or checkout could not be verified. Check Google Play before retrying.")
        return 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description=WARNING)
    parser.add_argument("--serial", default="", help="Connected Android device; auto-detected when omitted")
    parser.add_argument("--account", default="", help="Google Play account; read from Play Store when omitted")
    parser.add_argument("--offer", default="", help="Exact offerId to use when several are returned")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--scan", action="store_true", help="Print the observed offers; open no checkout")
    mode.add_argument("--launch", action="store_true", help="Ask for confirmation, then open one checkout")
    mode.add_argument("--approve", metavar="REVIEW_DIGEST",
                      help="Open checkout only if the offers still match this reviewed digest")
    args = parser.parse_args(argv)
    if args.approve is not None and not _DIGEST_RE.fullmatch(args.approve):
        parser.error("Invalid review digest")
    try:
        serial, account = resolve_device_and_account(args.serial or None, args.account or None)
    except ValueError as exc:
        print("[X] %s" % exc)
        return 1
    except Exception:
        print("[X] The Android device or Google Play account could not be resolved.")
        return 1
    return run(serial, account, scan_only=args.scan, offer_id=args.offer,
               approved=args.approve, prepare=_close_blocking_apps)


if __name__ == "__main__":
    raise SystemExit(main())
