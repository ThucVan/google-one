#!/usr/bin/env python3
"""Google AI Pro free-trial stacking for the Pro tab of the ePlus AI Toolkit.

Two explicit modes, both called by the dashboard with the selected device and
Google Play account:

* ``--scan``   Query the fixed Pro product IDs and list the offers whose FIRST
               pricing phase is zero-priced. Opens no checkout.
* ``--launch`` Query again and, only if the approved product IDs are a
               non-empty subset of the currently observed zero-priced set,
               open ONE Google Play checkout that contains exactly the
               approved offers. The user still has to tap Subscribe in
               Google Play. Nothing is purchased by this script.

The shared Frida billing bridge is reused with account and device verification;
this module does not reimplement any Android, Frida or billing logic. Offer
tokens are never printed.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sku_check_core import SKU_RE  # noqa: E402
from pro_trials import PRO_PRODUCTS  # noqa: E402

SCAN_MARKER = "EPLUS_PRO_STACK:"
LAUNCHED_MARKER = "EPLUS_PRO_STACK_LAUNCHED"
CHANGED_MARKER = "EPLUS_PRO_STACK_CHANGED"
NOT_OPENED_MARKER = "EPLUS_PRO_STACK_NOT_OPENED"
MAX_TRIALS = len(PRO_PRODUCTS)

_PERIOD_RE = re.compile(r"P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)W)?(?:(\d+)D)?")
_PRODUCT_RE = SKU_RE
_ACCOUNT_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_SERIAL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,89}")


def period_to_months(period: object) -> float:
    if not period:
        return 0.0
    match = _PERIOD_RE.fullmatch(str(period).strip())
    if not match or not any(match.groups()):
        return 0.0
    years, months, weeks, days = (int(part or 0) for part in match.groups())
    return years * 12 + months + weeks * 7 / 30.0 + days / 30.0


def months_label(months: float) -> str:
    if months <= 0:
        return "unknown"
    if abs(months - round(months)) < 0.01:
        count = int(round(months))
        if count % 12 == 0 and count >= 12:
            years = count // 12
            return f"{count} months ({years} year" + ("" if years == 1 else "s") + ")"
        return f"{count} month" + ("" if count == 1 else "s")
    return f"{months:.1f} months"


def select_free_trials(rows: object) -> list[dict]:
    """Return offers whose first phase is zero-priced, shortest first.

    A trial offer has two phases: the free introductory phase followed by the
    paid recurring phase, so only ``phases[0]`` is inspected. One offer is kept
    per product. Offer tokens stay in the returned dictionaries for launching
    and must not be printed.
    """
    trials: list[dict] = []
    seen: set[str] = set()
    if not isinstance(rows, list):
        return trials
    for row in rows:
        if not isinstance(row, dict):
            continue
        product, token = row.get("product"), row.get("token")
        if (product not in PRO_PRODUCTS or not token or product in seen):
            continue
        phases = row.get("phases")
        if not isinstance(phases, list) or not phases or not isinstance(phases[0], dict):
            continue
        try:
            micros = int(phases[0].get("micros"))
        except (TypeError, ValueError):
            continue
        if micros != 0:
            continue
        period = phases[0].get("period")
        months = period_to_months(period)
        if months <= 0:
            continue
        seen.add(product)
        trials.append({
            "product": product,
            "offer": str(row.get("id") or "(base)"),
            "token": str(token),
            "period": str(period),
            "months": months,
        })
    trials.sort(key=lambda item: (item["months"], item["product"]))
    return trials


def _active_play_products(bridge) -> set[str]:
    """Return active Play product IDs when the bridge exposes query_purchases."""
    query_purchases = getattr(bridge, "query_purchases", None)
    if not callable(query_purchases):
        return set()
    try:
        rows = query_purchases()
    except Exception:
        return set()
    active: set[str] = set()
    if not isinstance(rows, list):
        return active
    for row in rows:
        if not isinstance(row, dict) or row.get("purchaseState") != 1:
            continue
        for product in row.get("products") or ():
            if isinstance(product, str) and _PRODUCT_RE.fullmatch(product):
                active.add(product)
    return active


def public_trials(trials: list[dict], active_products: set[str] | frozenset[str] | None = None) -> list[dict]:
    """Strip private offer tokens before anything is printed."""
    active = active_products or frozenset()
    rows = []
    for item in trials:
        entry = {
            "product": item["product"],
            "offer": item["offer"],
            "months": round(item["months"], 2),
            "label": months_label(item["months"]),
        }
        if item["product"] in active:
            entry["active"] = True
        rows.append(entry)
    return rows


def build_launch_message(trials: list[dict]) -> dict:
    return {
        "action": "launch",
        "stage": "stack-trials",
        "oldToken": "",
        "items": [{"product": item["product"], "offerToken": item["token"], "keep": False}
                  for item in trials],
        "expectedProducts": [item["product"] for item in trials],
    }


def _parse_approved(value: str) -> set[str]:
    approved = {part.strip() for part in value.split(",") if part.strip()}
    if not approved or len(approved) > MAX_TRIALS:
        raise ValueError("approved offer list is invalid")
    for product in approved:
        if not _PRODUCT_RE.fullmatch(product) or product not in PRO_PRODUCTS:
            raise ValueError("approved offer list contains an unknown product")
    return approved


def _open_bridge(serial: str, account: str):
    import multiline_ultra as engine

    return engine.FridaBridge(expected_account=account, expected_device=serial)


def _close_blocking_apps(serial: str) -> None:
    """Close Google One and Google Pay if they are open; never raises."""
    try:
        from device_diagnostics import locate_adb
        from device_selector import close_blocking_apps

        adb = locate_adb()
        closed = close_blocking_apps(adb, serial) if adb else []
    except Exception:
        return
    if closed:
        print("Closed before starting: " + ", ".join(closed) + ".")


def run(serial: str, account: str, *, launch: bool = False,
        approved: set[str] | None = None, bridge_factory=_open_bridge, prepare=None) -> int:
    if not _SERIAL_RE.fullmatch(serial) or not _ACCOUNT_RE.fullmatch(account):
        print("[X] A valid Android device and Google Play account are required.")
        return 1
    if launch and not approved:
        print("[X] Launch requires the list of offers approved in the dashboard.")
        return 1

    if prepare is not None:
        prepare(serial)
    print(f"Querying {len(PRO_PRODUCTS)} Google AI Pro product IDs for zero-price first phases...")
    launch_started = False
    try:
        with bridge_factory(serial, account) as bridge:
            trials = select_free_trials(bridge.query(list(PRO_PRODUCTS)))
            print(f"Zero-price first phases observed: {len(trials)}")
            if not launch:
                active = _active_play_products(bridge) if trials else set()
                if bridge.query_incomplete:
                    if not trials:
                        print("[X] Scan incomplete. Google Play could not fetch some requested products.")
                        return 1
                    print("EPLUS_PRO_SCAN_PARTIAL")
                print(SCAN_MARKER + json.dumps(public_trials(trials, active)))
                return 0
            current = {item["product"] for item in trials}
            # Approved must be a non-empty subset of the offers just observed.
            # This allows All Offers, Exclude 15-Month, and Custom Selection
            # while still refusing unknown or disappeared products.
            if not trials or not approved or not approved.issubset(current):
                print(CHANGED_MARKER)
                print("[!] The observed offers changed since you reviewed them. "
                      "No checkout was opened. Scan again and review the new list.")
                return 2
            selected = [item for item in trials if item["product"] in approved]
            launch_started = True
            result = bridge.launch(build_launch_message(selected)) or {}
            raw_code = result.get("code")
            if type(raw_code) not in (int, str) or raw_code not in (0, "0"):
                code_text = (str(raw_code) if type(raw_code) in (int, str)
                             and re.fullmatch(r"-?[0-9]{1,6}", str(raw_code)) else "unknown")
                print(f"[X] Google Play did not open the checkout (code={code_text}). No checkout was opened.")
                return 1
            print(LAUNCHED_MARKER)
            print(f"Checkout opened on Android with {len(selected)} stacked offers.")
            return 0
    except Exception as exc:  # The engine raises StateError with user-safe text.
        if launch and not launch_started:
            print(NOT_OPENED_MARKER)
        name = type(exc).__name__
        detail = str(exc) if name in {"StateError", "UserAborted"} else "unexpected engine error"
        print(f"[X] Pro trial stacking stopped: {detail}")
        return 1


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description="Pro trial stacking (dashboard-integrated)")
    parser.add_argument("--serial", required=True, help="ADB serial selected in the dashboard")
    parser.add_argument("--account", required=True, help="Google Play account selected in the dashboard")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--scan", action="store_true", help="List zero-price first phases; open no checkout")
    mode.add_argument("--launch", action="store_true", help="Open one checkout with the approved offers")
    parser.add_argument("--approved", default="", help="Comma-separated product IDs approved in the dashboard")
    args = parser.parse_args(argv)
    try:
        approved = _parse_approved(args.approved) if args.launch else None
    except ValueError as exc:
        print(f"[X] {exc}")
        return 1
    return run(args.serial, args.account, launch=args.launch, approved=approved,
               prepare=_close_blocking_apps)


if __name__ == "__main__":
    raise SystemExit(main())
