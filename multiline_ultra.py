#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Plan A integrated into ePlus: 30GB + Gmail → Direct Ultra (step 2 removed) → strip.

Step 2 (add-ultra) has been removed and replaced by ePlus direct-ultra.
"""

import argparse
import json
import os
import re
import sys
import tempfile
import threading
import time
from pathlib import Path
from uuid import uuid4

from sku_catalog import CATALOG

STAGE_INITIAL = "initial"
STAGE_ADD_ULTRA = "add-ultra"
STAGE_STRIP_BASE = "strip-base"
STAGE_AUTO = "auto"
STAGE_INSPECT = "inspect"

# Plan A product IDs come from assets/catalog/sku_catalog.json.
BASE_SKU = CATALOG.plan_a_base
GMAIL_SKU = CATALOG.plan_a_gmail_addon
ULTRA_SKU = CATALOG.plan_a_ultra
BUNDLES_TO_CHANGE = {
    STAGE_ADD_ULTRA: {BASE_SKU, GMAIL_SKU},
    STAGE_STRIP_BASE: {BASE_SKU, ULTRA_SKU},
}
WITHOUT_PRORATION = 3
DEFAULT_STATE_PATH = "multiline-ultra-report/plan-a-state.json"
DEFAULT_BILLING_MODULE = "/data/local/tmp/module_910.apk"
DEFAULT_BILLING_MODULE_SOURCE = str(
    Path(__file__).resolve().parent / "modules" / "module_910.apk"
)
PLAY_ACCOUNT = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
ADB_SERIAL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,89}")


class OfferSelectionError(ValueError):
    """No offer meets the requirements for this stage."""


class StateError(RuntimeError):
    """The purchase or device state does not allow this stage to continue."""


class StagePrerequisiteError(StateError):
    def __init__(self, stage):
        self.issue, bundle = {
            STAGE_ADD_ULTRA: ("plan_a_initial_required", "30 GB + Gmail Add-on"),
            STAGE_STRIP_BASE: ("plan_a_add_ultra_required", "30 GB + Ultra"),
        }[stage]
        super().__init__(f"Could not verify the existing {bundle} purchase for this change.")


class UserAborted(RuntimeError):
    """The user did not confirm the checkout result."""


def _micros(value):
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def select_regular_offer(offers, product_id):
    """Select a regular paid monthly offer with one pricing phase."""
    for row in offers:
        if row.get("product") != product_id or not row.get("token"):
            continue
        phases = row.get("phases")
        if not isinstance(phases, list) or len(phases) != 1:
            continue
        recurring = phases[0]
        if recurring.get("period") == "P1M" and (_micros(recurring.get("micros")) or 0) > 0:
            return row
    raise OfferSelectionError("No regular one-phase monthly (P1M) offer is available for %s." % product_id)


class StateStore:
    """Store purchase and offer references needed for subscription changes."""

    VERSION = 1

    def __init__(self, path):
        self.path = Path(path)

    @staticmethod
    def empty():
        return {
            "version": StateStore.VERSION,
            "latest_token": "",
            "products": [],
            "offer_tokens": {},
            "last_stage": "",
            "history": [],
        }

    def load(self):
        if not self.path.exists():
            return self.empty()
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise StateError("Could not read the saved purchase details: %s" % exc) from exc
        valid = (
            isinstance(data, dict)
            and data.get("version") == self.VERSION
            and isinstance(data.get("latest_token"), str)
            and isinstance(data.get("products"), list)
            and isinstance(data.get("offer_tokens"), dict)
            and isinstance(data.get("last_stage"), str)
            and isinstance(data.get("history"), list)
        )
        if not valid:
            raise StateError("The saved purchase details are invalid. Check Google Play subscriptions before retrying.")
        return data

    def save(self, state):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(self.path)

    def record(self, purchase, offer_tokens, stage):
        token = purchase.get("purchaseToken") if purchase else ""
        if not token:
            raise StateError("The purchase reference is missing. No purchase result was saved.")
        state = self.load()
        state["latest_token"] = token
        state["products"] = list(purchase.get("products") or [])
        merged = dict(state.get("offer_tokens") or {})
        merged.update({key: value for key, value in offer_tokens.items() if value})
        state["offer_tokens"] = merged
        state["last_stage"] = stage
        state["history"].append({
            "stage": stage,
            "purchaseToken": token,
            "products": state["products"],
            "purchaseTime": purchase.get("purchaseTime", 0),
        })
        state["history"] = state["history"][-20:]
        self.save(state)
        return state


def build_launch_message(stage, offers, old_token=""):
    """Build the Frida launch message for the selected Plan A stage."""
    if stage != STAGE_INITIAL and not old_token:
        raise StateError("The existing purchase reference is missing.")

    if stage == STAGE_INITIAL:
        items = [
            {"product": BASE_SKU, "offerToken": select_regular_offer(offers, BASE_SKU)["token"], "keep": False},
            {"product": GMAIL_SKU, "offerToken": select_regular_offer(offers, GMAIL_SKU)["token"], "keep": False},
        ]
    elif stage == STAGE_ADD_ULTRA:
        items = [
            {"product": BASE_SKU, "keep": True},
            {
                "product": ULTRA_SKU,
                "offerToken": select_regular_offer(offers, ULTRA_SKU)["token"],
                "keep": False,
                "replaceFrom": GMAIL_SKU,
                "replacementMode": WITHOUT_PRORATION,
            },
        ]
    elif stage == STAGE_STRIP_BASE:
        # Ultra is already subscribed; do not buy it again. KEEP_EXISTING keeps only Ultra.
        items = [{"product": ULTRA_SKU, "keep": True}]
    else:
        raise ValueError("Unsupported checkout stage: %s" % stage)

    message = {
        "action": "launch",
        "stage": stage,
        "oldToken": old_token,
        "items": items,
        "expectedProducts": [row["product"] for row in items],
    }
    return message


FRIDA_JS = r'''// Plan A uses Billing 9.1.0 item replacement and manual confirmation.
var dexLoader = null, ctxRef = null, clientRef = null;
var pdMap = {}, replacementParamsClass = null, billingReady = false, pending = [];
var closing = false, timer = null, keepAlive = null;
var KEEP_EXISTING = 6;
var CATALOG_ONLY = false;
function L(value) { Java.classFactory.loader = value; }
function S(value) { send(value); }

function getActivity() {
  L(null);
  try {
    var AT = Java.use("android.app.ActivityThread");
    var Activity = Java.use("android.app.Activity");
    var thread = AT.currentActivityThread();
    var activities = thread ? thread.mActivities.value : null;
    if (activities) {
      var iterator = activities.values().iterator();
      while (iterator.hasNext()) {
        var record = iterator.next();
        var field = record.getClass().getDeclaredField("activity");
        field.setAccessible(true);
        var activity = Java.cast(field.get(record), Activity);
        if (activity && !activity.isFinishing() && !activity.isDestroyed()) return activity;
      }
    }
  } catch (e) { S({ev: "getActivity_thread_err", message: String(e).slice(0, 200)}); }
  try {
    var found = null;
    Java.choose("android.app.Activity", {
      onMatch: function(a) {
        try {
          if (!found && a && !a.isFinishing() && !a.isDestroyed()) found = a;
        } catch (_) {}
      },
      onComplete: function() {}
    });
    if (found) return found;
  } catch (e) { S({ev: "error", where: "getActivity", message: String(e)}); }
  return null;
}

function queryProducts(products) {
  L(dexLoader);
  var Product = Java.use("com.android.billingclient.api.QueryProductDetailsParams$Product");
  var Params = Java.use("com.android.billingclient.api.QueryProductDetailsParams");
  var Listener = Java.use("com.android.billingclient.api.ProductDetailsResponseListener");
  var callback = Java.registerClass({
    name: "pa.Q" + Date.now(), implements: [Listener], methods: {
      onProductDetailsResponse: function(result, detailsOrResult, maybeList) {
        try {
          L(dexLoader);
          var list = maybeList || (detailsOrResult && detailsOrResult.getProductDetailsList
            ? detailsOrResult.getProductDetailsList() : detailsOrResult);
          var code = result.getResponseCode();
          if (code !== 0) {
            S({ev: "error", where: "queryProducts", code: code,
               message: String(result.getDebugMessage() || "")});
            return;
          }
          var PD = Java.use("com.android.billingclient.api.ProductDetails");
          var Offer = Java.use("com.android.billingclient.api.ProductDetails$SubscriptionOfferDetails");
          var Phase = Java.use("com.android.billingclient.api.ProductDetails$PricingPhase");
          if (!list) {
            S({ev: "error", where: "queryProducts", message: "Missing product details list."});
            return;
          }
          var rows = [];
          pdMap = {};
          for (var i = 0; list && i < list.size(); i++) {
            var pd = Java.cast(list.get(i), PD);
            var productId = String(pd.getProductId());
          if (CATALOG_ONLY && products.indexOf(productId) === -1) continue;
          if (!CATALOG_ONLY) pdMap[productId] = pd;
            var offers = pd.getSubscriptionOfferDetails();
            if (!offers) continue;
            for (var j = 0; j < offers.size(); j++) {
              var offer = Java.cast(offers.get(j), Offer);
              var phaseList = offer.getPricingPhases().getPricingPhaseList();
              if (CATALOG_ONLY) {
                if (phaseList.size() !== 1) continue;
                var monthly = Java.cast(phaseList.get(0), Phase);
                var micros = String(monthly.getPriceAmountMicros());
                if (String(monthly.getBillingPeriod()) !== "P1M" || !(Number(micros) > 0)) continue;
                var offerId = offer.getOfferId();
                rows.push({
                  product: productId, id: offerId === null ? "" : String(offerId),
                  base_plan: String(offer.getBasePlanId()), period: "P1M",
                  micros: micros, currency: String(monthly.getPriceCurrencyCode())
                });
                continue;
              }
              var phases = [];
              for (var k = 0; k < phaseList.size(); k++) {
                var phase = Java.cast(phaseList.get(k), Phase);
                phases.push({
                  micros: String(phase.getPriceAmountMicros()),
                  period: String(phase.getBillingPeriod()),
                  cycles: phase.getBillingCycleCount(),
                  formatted: String(phase.getFormattedPrice()),
                  currency: String(phase.getPriceCurrencyCode())
                });
              }
              rows.push({
                product: productId,
                id: String(offer.getOfferId()),
                token: String(offer.getOfferToken()),
                title: String(pd.getTitle()),
                phases: phases
              });
            }
          }
          var unfetched = detailsOrResult && detailsOrResult.getUnfetchedProductList
            ? detailsOrResult.getUnfetchedProductList().size() : 0;
          S({ev: "offers", rows: rows, incomplete: unfetched > 0});
        } catch (e) { S({ev: "error", where: "onProductDetails", message: String(e)}); }
      }
    }
  });
  var requested = Java.use("java.util.ArrayList").$new();
  for (var i = 0; i < products.length; i++) {
    requested.add(Product.newBuilder().setProductId(products[i]).setProductType("subs").build());
  }
  clientRef.queryProductDetailsAsync(Params.newBuilder().setProductList(requested).build(), callback.$new());
}

function launch(message) {
  S({ev: "launch_stage", detail: "begin"});
  L(dexLoader);
  if (!replacementParamsClass) throw new Error("Plan A requires the Billing 9.1.0 item replacement API.");
  var PDP = Java.use("com.android.billingclient.api.BillingFlowParams$ProductDetailsParams");
  var BFP = Java.use("com.android.billingclient.api.BillingFlowParams");
  var list = Java.use("java.util.ArrayList").$new();
  for (var i = 0; i < message.items.length; i++) {
    var item = message.items[i];
    var pd = pdMap[item.product];
    if (!pd) throw new Error("Product details are unavailable for " + item.product);
    var builder = PDP.newBuilder().setProductDetails(pd);
    if (item.keep) {
      var kept = replacementParamsClass.newBuilder()
        .setOldProductId(item.product).setReplacementMode(KEEP_EXISTING).build();
      builder = builder.setSubscriptionProductReplacementParams(kept);
    } else {
      if (!item.offerToken) throw new Error("Offer reference is missing for " + item.product);
      builder = builder.setOfferToken(item.offerToken);
      if (item.replaceFrom) {
        var replacement = replacementParamsClass.newBuilder()
          .setOldProductId(item.replaceFrom).setReplacementMode(item.replacementMode).build();
        builder = builder.setSubscriptionProductReplacementParams(replacement);
      }
    }
    list.add(builder.build());
  }
  var flow = BFP.newBuilder().setProductDetailsParamsList(list);
  if (message.oldToken) {
    var SUP = Java.use("com.android.billingclient.api.BillingFlowParams$SubscriptionUpdateParams");
    var update = SUP.newBuilder().setOldPurchaseToken(message.oldToken);
    if (message.replacementMode) update = update.setSubscriptionReplacementMode(message.replacementMode);
    flow = flow.setSubscriptionUpdateParams(update.build());
  }
  S({ev: "launch_stage", detail: "params_built", items: message.items.length});
  var params = flow.build();
  var activity = getActivity();
  if (!activity) { S({ev: "error", where: "launch", message: "No Android activity is available to open checkout."}); return; }
  L(null);
  var Handler = Java.use("android.os.Handler"), Looper = Java.use("android.os.Looper");
  var Runnable = Java.use("java.lang.Runnable");
  var runner = Java.registerClass({
    name: "pa.R" + Date.now(), implements: [Runnable], methods: {
      run: function() {
        try {
          L(dexLoader);
          var Activity = Java.use("android.app.Activity");
          var result = clientRef.launchBillingFlow(Java.cast(activity, Activity), params);
          S({ev: "launched", stage: message.stage, code: result.getResponseCode(),
             message: String(result.getDebugMessage() || "")});
        } catch (e) { S({ev: "error", where: "launchBillingFlow", message: String(e)}); }
      }
    }
  });
  Handler.$new(Looper.getMainLooper()).post(runner.$new());
}

function queryPurchases() {
  L(dexLoader);
  var Params = Java.use("com.android.billingclient.api.QueryPurchasesParams");
  var Listener = Java.use("com.android.billingclient.api.PurchasesResponseListener");
  var callback = Java.registerClass({
    name: "pa.P" + Date.now(), implements: [Listener], methods: {
      onQueryPurchasesResponse: function(result, list) {
        try {
          L(dexLoader);
          var rows = [];
          var Purchase = Java.use("com.android.billingclient.api.Purchase");
          for (var i = 0; list && i < list.size(); i++) {
            var purchase = Java.cast(list.get(i), Purchase);
            var source = purchase.getProducts(), products = [];
            for (var j = 0; j < source.size(); j++) products.push(String(source.get(j)));
            var orderId = "";
            try { orderId = String(purchase.getOrderId() || ""); } catch (_) {}
            var autoRenewing = null;
            try { autoRenewing = Boolean(purchase.isAutoRenewing()); } catch (_) {}
            rows.push({
              products: products,
              purchaseToken: String(purchase.getPurchaseToken()),
              purchaseTime: Number(String(purchase.getPurchaseTime())),
              purchaseState: purchase.getPurchaseState(),
              acknowledged: purchase.isAcknowledged(),
              autoRenewing: autoRenewing,
              orderId: orderId
            });
          }
          S({ev: "purchases", code: result.getResponseCode(), rows: rows});
        } catch (e) { S({ev: "error", where: "queryPurchases", message: String(e)}); }
      }
    }
  });
  clientRef.queryPurchasesAsync(Params.newBuilder().setProductType("subs").build(), callback.$new());
}

function handle(message) {
  try {
    if (message.action === "query") queryProducts(message.products || []);
    else if (!CATALOG_ONLY && message.action === "launch") launch(message);
    else if (!CATALOG_ONLY && message.action === "verify") queryPurchases();
  } catch (e) { S({ev: "error", where: String(message.action || "command"), message: String(e)}); }
}

function commandHandler(message) {
  if (!billingReady) pending.push(message);
  else handle(message);
  recv("command", commandHandler);
}
recv("command", commandHandler);

function closeBilling() {
  closing = true;
  billingReady = false;
  pending = [];
  if (timer !== null) { clearInterval(timer); timer = null; }
  if (keepAlive !== null) { clearInterval(keepAlive); keepAlive = null; }
  var client = clientRef;
  clientRef = null;
  if (!client) return;
  try {
    Java.performNow(function() {
      try {
        L(dexLoader);
        client.endConnection();
      } catch (_) {}
    });
  } catch (_) {}
}
rpc.exports = { dispose: closeBilling };

function boot() {
  if (closing) return;
  Java.perform(function() {
    if (closing) return;
    try {
      L(null);
      ctxRef = Java.use("android.app.ActivityThread").currentApplication().getApplicationContext();
      var Dex = Java.use("dalvik.system.DexClassLoader");
      var baseLoader = ctxRef.getClassLoader();
      var parentLoader = baseLoader ? baseLoader.getParent() : null;
      dexLoader = Dex.$new("/data/local/tmp/module_910.apk",
        ctxRef.getCodeCacheDir().getAbsolutePath(), null, parentLoader);
      L(dexLoader);
      var BillingClient = Java.use("com.android.billingclient.api.BillingClient");
      var PurchaseListener = Java.use("com.android.billingclient.api.PurchasesUpdatedListener");
      var listener = Java.registerClass({
        name: "pa.L" + Date.now(), implements: [PurchaseListener], methods: {
          onPurchasesUpdated: function(result, purchases) {
            S({ev: "purchase_cb", code: result.getResponseCode(),
               message: String(result.getDebugMessage() || "")});
          }
        }
      });
      var builder = BillingClient.newBuilder(ctxRef).setListener(listener.$new());
      try {
        var Pending = Java.use("com.android.billingclient.api.PendingPurchasesParams");
        builder.enablePendingPurchases(Pending.newBuilder().enableOneTimeProducts().build());
      } catch (_) {
        try { builder.enablePendingPurchases(); } catch (_) {}
      }
      clientRef = builder.build();
      if (closing) { closeBilling(); return; }
      try {
        replacementParamsClass = Java.use("com.android.billingclient.api.BillingFlowParams$ProductDetailsParams$SubscriptionProductReplacementParams");
      } catch (_) { replacementParamsClass = null; }
      var StateListener = Java.use("com.android.billingclient.api.BillingClientStateListener");
      var stateListener = Java.registerClass({
        name: "pa.S" + Date.now(), implements: [StateListener], methods: {
          onBillingSetupFinished: function(result) {
            if (closing) { closeBilling(); return; }
            var code = result.getResponseCode();
            if (code !== 0) {
              S({ev: "error", where: "billingSetup", code: code,
                 message: String(result.getDebugMessage() || "")});
              return;
            }
            if (!replacementParamsClass) {
              S({ev: "error", where: "billingSetup", message: "The Billing 9.1.0 item replacement API is unavailable."});
              return;
            }
            billingReady = true;
            S({ev: "ready"});
            for (var i = 0; i < pending.length; i++) handle(pending[i]);
            pending = [];
          },
          onBillingServiceDisconnected: function() {
            billingReady = false;
            if (!closing) S({ev: "disconnected"});
          }
        }
      });
      clientRef.startConnection(stateListener.$new());
    } catch (e) { S({ev: "error", where: "boot", message: String(e)}); }
  });
}

var tries = 0;
timer = setInterval(function() {
  if (closing) { clearInterval(timer); timer = null; return; }
  try {
    L(null);
    var app = Java.use("android.app.ActivityThread").currentApplication();
    tries++;
    if (app || tries > 10) { clearInterval(timer); timer = null; boot(); }
  } catch (_) {
    tries++;
    if (tries > 10) { clearInterval(timer); timer = null; boot(); }
  }
}, 400);
keepAlive = setInterval(function() {}, 1000);
'''


def auto_stages():
    return [STAGE_INITIAL, STAGE_ADD_ULTRA, STAGE_STRIP_BASE]


def can_advance(launched, purchase):
    return bool(
        launched and launched.get("code") == 0 and purchase and purchase.get("purchaseToken")
    )


def select_stage_purchase(purchases, expected_products, previous_tokens=()):
    expected = set(expected_products)
    if isinstance(previous_tokens, str):
        previous_tokens = {previous_tokens}
    else:
        previous_tokens = set(previous_tokens)
    candidates = []
    for row in purchases:
        if row.get("purchaseState", 1) != 1:
            continue
        token = row.get("purchaseToken") or ""
        if not token or token in previous_tokens:
            continue
        if expected == set(row.get("products") or []):
            candidates.append(row)
    if not candidates:
        return None
    return max(candidates, key=lambda row: int(row.get("purchaseTime") or 0))


def select_deferred_strip_purchase(purchases, previous_token):
    """Accept a new Ultra-only purchase or the manually confirmed deferred removal of 30 GB."""
    immediate = select_stage_purchase(purchases, {ULTRA_SKU}, previous_token)
    if immediate:
        return immediate
    for row in purchases:
        if (
            row.get("purchaseState", 1) == 1
            and row.get("purchaseToken") == previous_token
            and set(row.get("products") or []) == {BASE_SKU, ULTRA_SKU}
        ):
            return row
    return None


def library_row_to_purchase(raw):
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    token = data.get("purchaseToken") or ""
    products = data.get("productIds") or []
    if not token or not products:
        return None
    return {
        "products": products,
        "purchaseToken": token,
        "purchaseTime": data.get("purchaseTime", 0),
        "purchaseState": 1 if data.get("purchaseState") == 0 else 0,
        "orderId": data.get("orderId", ""),
    }


def query_library_purchases(device, expected_account=""):
    """Read Play ownership records without retaining the database copy."""
    import sqlite3

    remote = f"/data/local/tmp/eplus-plan-a-{uuid4().hex}.db"
    try:
        device.sh("shell", f"umask 077; cp /data/data/com.android.vending/databases/library.db {remote}",
                  check=True)
        with tempfile.TemporaryDirectory(prefix="eplus-plan-a-play-") as directory:
            local = Path(directory) / "library.db"
            device.sh("pull", remote, str(local), check=True)
            con = sqlite3.connect(str(local))
            try:
                query = "select inapp_purchase_data from ownership where doc_id like ?"
                params = ("%g1.%",)
                if expected_account:
                    query += " and lower(account) = ?"
                    params += (expected_account.lower(),)
                raw_rows = con.execute(query, params).fetchall()
            finally:
                con.close()
    except (OSError, RuntimeError, sqlite3.Error):
        raise StateError("Could not read Plan A subscription records from Google Play.") from None
    finally:
        try:
            device.sh("shell", "rm", "-f", remote, timeout=10)
        except (OSError, RuntimeError):
            pass
    rows = [library_row_to_purchase(raw) for (raw,) in raw_rows]
    return [row for row in rows if row]


def products_for_query(stage):
    if stage == STAGE_INITIAL:
        return [BASE_SKU, GMAIL_SKU]
    if stage == STAGE_ADD_ULTRA:
        return [BASE_SKU, ULTRA_SKU]
    if stage == STAGE_STRIP_BASE:
        return [ULTRA_SKU]
    return [BASE_SKU, GMAIL_SKU, ULTRA_SKU]


def matching_bundle_tokens(purchases, stage):
    return {
        row["purchaseToken"] for row in purchases
        if isinstance(row.get("purchaseToken"), str) and row["purchaseToken"]
        and row.get("purchaseState") == 1
        and set(row.get("products") or []) == BUNDLES_TO_CHANGE[stage]
    }


class StageController:
    def __init__(self, bridge, store, confirm, verify_retries=1, retry_delay=0):
        self.bridge = bridge
        self.store = store
        self.confirm = confirm
        self.verify_retries = max(1, verify_retries)
        self.retry_delay = max(0, retry_delay)

    def run(self, stage):
        state = self.store.load()
        purchases = self.bridge.verify()
        old_token = ""
        if stage in BUNDLES_TO_CHANGE:
            # Play ownership records are already scoped to the verified account.
            # The original Plan A workflow uses these instead of the Frida purchase callback.
            matches = matching_bundle_tokens(purchases, stage)
            if not self.bridge.expected_account:
                matches &= {state["latest_token"]}
            if len(matches) != 1:
                raise StagePrerequisiteError(stage)
            old_token = next(iter(matches))
        offers = self.bridge.query(products_for_query(stage))
        message = build_launch_message(stage, offers, old_token)
        previous_tokens = {row.get("purchaseToken") for row in purchases if row.get("purchaseToken")}
        previous_tokens.add(message["oldToken"])
        launched = self.bridge.launch(message)
        if launched.get("code") != 0:
            raise StateError("Could not open Google Play checkout: %s" % launched.get("message", launched))
        if not self.confirm(message):
            raise UserAborted("Purchase confirmation was declined.")

        purchase = None
        for attempt in range(self.verify_retries):
            if stage == STAGE_STRIP_BASE:
                purchase = select_deferred_strip_purchase(
                    self.bridge.verify(), message["oldToken"],
                )
            else:
                purchase = select_stage_purchase(
                    self.bridge.verify(), message["expectedProducts"], previous_tokens,
                )
            if purchase or attempt + 1 >= self.verify_retries:
                break
            time.sleep(self.retry_delay)
        if not can_advance(launched, purchase):
            raise StateError("Google Play did not return a purchase matching this change. Check your subscriptions before retrying.")

        offer_tokens = {row["product"]: row["offerToken"] for row in message["items"] if "offerToken" in row}
        self.store.record(purchase, offer_tokens, stage)
        return purchase

    def run_auto(self):
        return [self.run(stage) for stage in auto_stages()]


def ensure_billing_module(device_module, remote_path, local_source):
    """Install Billing 9.1.0 from the specified local APK."""
    if not local_source:
        raise StateError("A local Billing 9.1.0 APK is required.")
    source = Path(local_source)
    if not source.is_file():
        raise StateError("The local billing module APK was not found: %s" % source)
    device_module.sh("push", str(source), remote_path, timeout=120, check=True)


class FridaBridge:
    def __init__(self, timeout=90, frida_port=27042, billing_module=DEFAULT_BILLING_MODULE,
                 billing_module_source=DEFAULT_BILLING_MODULE_SOURCE,
                 expected_account="", expected_device=""):
        self.timeout = timeout
        self.frida_port = frida_port
        self.billing_module = billing_module
        self.billing_module_source = billing_module_source
        self.events = {}
        self.payloads = {}
        self.query_incomplete = False
        self.session = None
        self.script = None
        self.device = None
        self.expected_account = expected_account
        self.expected_device = expected_device
        self._adb = None
        self._billing_marker = ""
        self._installer_account_verified = False
        self._lock = threading.Lock()
        self._closing = False
        self._detached_reason = ""
        self._billing_disconnected = False

    def _verify_billing_installer_account(self):
        if self._installer_account_verified or not self.expected_account or not self.expected_device:
            return
        if not self._adb:
            return
        from device_diagnostics import play_account_digest, read_google_one_billing_digest

        observed = read_google_one_billing_digest(self._adb, self.expected_device, self._billing_marker)
        if not observed:
            return
        expected = play_account_digest(self.expected_account)
        if not expected:
            return
        if observed != expected:
            print("EPLUS_ISSUE:billing_installer_mismatch", flush=True)
            raise StateError(
                "Play Store Billing for Google One is bound to a different Google account than the one selected."
            )
        self._installer_account_verified = True

    def __enter__(self):
        import frida
        import plan_a_device as device

        self.device = device
        if self.expected_account or self.expected_device:
            return self._open_verified_device()
        device.ADB = device.find_adb()
        device.pick_device()
        device.ensure_root()
        device.ensure_network()
        device.stop_frida_server()
        device.ensure_vending()
        pid = device.launch_app()
        if not pid:
            raise StateError("Google One did not start.")
        try:
            device.ensure_frida_server(self.frida_port)
            ensure_billing_module(device, self.billing_module, self.billing_module_source)
            device.sh("forward", "tcp:%d" % self.frida_port, "tcp:%d" % self.frida_port)
            remote = frida.get_device_manager().add_remote_device("127.0.0.1:%d" % self.frida_port)
            self.session = remote.attach(pid)
            self._attach_session_listener()
            self._load_script()
            return self
        except Exception:
            device.stop_frida_server()
            raise

    def _open_verified_device(self):
        import ultra0
        from device_diagnostics import locate_adb, mark_billing_check
        from device_selector import online_serials, reconnect_loopback_serial

        if not PLAY_ACCOUNT.fullmatch(self.expected_account) or not ADB_SERIAL.fullmatch(self.expected_device):
            raise StateError("A selected Google Play account and Android device are required.")
        adb = locate_adb()
        if not adb:
            print("EPLUS_ISSUE:adb_missing", flush=True)
            raise StateError("ADB is unavailable.")
        online = online_serials(adb, distinguish_failure=True)
        if online is None or self.expected_device not in online:
            if not reconnect_loopback_serial(adb, self.expected_device):
                if online is None:
                    time.sleep(0.5)
                    online = online_serials(adb)
                if self.expected_device not in (online or ()):
                    print("EPLUS_ISSUE:checkout_device_mismatch", flush=True)
                    raise StateError("The selected Android device is no longer connected.")
        ultra0.ADB = self.device.ADB = adb
        ultra0.SERIAL = self.device.SERIAL = self.expected_device
        ultra0.ensure_root()
        print("Checking the active Google Play account.", flush=True)
        try:
            active = ultra0.current_play_account(restart=True)
        except ultra0.UICaptureError:
            print("EPLUS_ISSUE:ui_capture_failed", flush=True)
            raise StateError("Could not read the active Google Play account.") from None
        if not active:
            print("EPLUS_ISSUE:account_unverified", flush=True)
            raise StateError("Could not verify the active Google Play account.")
        if active.casefold() != self.expected_account.casefold():
            print("EPLUS_ISSUE:account_mismatch", flush=True)
            raise StateError("Play Store is using a different account than the one selected.")
        ultra0.ensure_frida_server()
        ultra0.ensure_module_apk(self.billing_module_source, self.billing_module)
        self._adb = adb
        self._billing_marker = mark_billing_check(adb, self.expected_device)
        self._installer_account_verified = False
        pid = ultra0.launch_app()
        if not pid:
            print("EPLUS_ISSUE:app_not_started", flush=True)
            raise StateError("Google One did not start.")
        target = ultra0.get_target_frida_device(pid, self.expected_device)
        self.session = target.attach(pid)
        self._attach_session_listener()
        try:
            self._load_script()
            self._verify_billing_installer_account()
        except Exception:
            self.__exit__(None, None, None)
            raise
        return self

    def _load_script(self, *, catalog_only=False):
        source = FRIDA_JS.replace(DEFAULT_BILLING_MODULE, self.billing_module)
        if catalog_only:
            source = source.replace("var CATALOG_ONLY = false;", "var CATALOG_ONLY = true;", 1)
        self.script = self.session.create_script(source)
        self.script.on("message", self._on_message)
        self.script.load()
        self._wait("ready")

    @classmethod
    def read_catalog(cls, target, pid, billing_module, *, report=None):
        """Query Plan A on an already validated device without changing its Frida service."""
        bridge = cls(billing_module=billing_module)
        bridge.session = target.attach(pid)
        bridge._attach_session_listener()
        try:
            bridge._load_script(catalog_only=True)
            products = products_for_query(STAGE_INSPECT)
            fields = ("product", "id", "base_plan", "period", "micros", "currency")
            rows = bridge.query(products)
            if bridge.query_incomplete:
                if report is not None:
                    report["incomplete"] = True
                if not rows:
                    raise StateError("Google Play could not fetch all requested products.")
            return [
                {field: row.get(field) for field in fields}
                for row in rows
                if isinstance(row, dict) and row.get("product") in products
                and row.get("period") == "P1M" and (_micros(row.get("micros")) or 0) > 0
            ]
        finally:
            bridge.__exit__(None, None, None)

    def _attach_session_listener(self):
        if self.session is not None and callable(getattr(self.session, "on", None)):
            self.session.on("detached", self._on_detached)

    def _on_detached(self, reason="", _crash=None):
        text = str(reason or "unknown").strip().lower()
        safe_reason = text if re.fullmatch(r"[a-z0-9_-]{1,40}", text) else "unknown"
        with self._lock:
            self._detached_reason = safe_reason
            if self._closing:
                return
            self.payloads.setdefault(
                "error",
                {
                    "ev": "error",
                    "where": "frida",
                    "message": "Google One billing session detached (%s)." % safe_reason,
                },
            )
            for waiter in self.events.values():
                waiter.set()

    def _session_failure_error(self):
        if self._detached_reason:
            return "frida: Google One billing session detached (%s)." % self._detached_reason
        if self._billing_disconnected:
            return "billing: Google Play Billing service disconnected."
        return ""

    def _post_command(self, event, payload):
        with self._lock:
            failure = self._session_failure_error()
            if failure:
                raise StateError(failure)
            self.events.setdefault(event, threading.Event()).clear()
            self.payloads.pop(event, None)
            self.payloads.pop("error", None)
        try:
            self.script.post(payload)
        except Exception:
            with self._lock:
                failure = self._session_failure_error()
            if failure:
                raise StateError(failure) from None
            raise

    def __exit__(self, exc_type, exc_value, traceback):
        with self._lock:
            self._closing = True
        if self.script:
            try:
                self.script.unload()
            except Exception:
                pass
        if self.session:
            try:
                if callable(getattr(self.session, "off", None)):
                    self.session.off("detached", self._on_detached)
            except Exception:
                pass
            try:
                self.session.detach()
            except Exception:
                pass
        if self.device and not self.expected_device:
            try:
                self.device.stop_frida_server()
            except Exception:
                pass

    def _on_message(self, message, _data):
        if message.get("type") != "send":
            payload = {"ev": "error", "where": "frida", "message": str(message)}
        else:
            payload = message.get("payload") or {}
        event = payload.get("ev", "")
        if not event:
            return
        if event == "launch_stage":
            print("   [launch] %s" % payload, flush=True)
        with self._lock:
            if event == "ready":
                self._billing_disconnected = False
            elif event == "disconnected":
                self._billing_disconnected = True
                if not self._closing:
                    self.payloads.setdefault(
                        "error",
                        {
                            "ev": "error",
                            "where": "billing",
                            "message": "Google Play Billing service disconnected.",
                        },
                    )
                    for waiter in self.events.values():
                        waiter.set()
            self.payloads[event] = payload
            if event in self.events:
                self.events[event].set()
            if event == "error":
                for waiter in self.events.values():
                    waiter.set()

    def _wait(self, event):
        with self._lock:
            waiter = self.events.setdefault(event, threading.Event())
            should_wait = event not in self.payloads and "error" not in self.payloads
            if should_wait:
                failure = self._session_failure_error()
                if failure:
                    where, _, msg = failure.partition(": ")
                    self.payloads["error"] = {"ev": "error", "where": where, "message": msg}
                    should_wait = False
        if should_wait:
            if not waiter.wait(self.timeout):
                print("EPLUS_ISSUE:plan_a_frida_timeout", flush=True)
                raise StateError("Timed out waiting for the Frida event: %s" % event)
        with self._lock:
            if "error" in self.payloads:
                error = self.payloads.pop("error")
                raise StateError("%s: %s" % (error.get("where", "Frida"), error.get("message", error)))
            return self.payloads.get(event) or {}

    def query(self, products):
        print("   [host] query %s" % products, flush=True)
        self._post_command("offers", {"type": "command", "action": "query", "products": products})
        response = self._wait("offers")
        self.query_incomplete = response.get("incomplete") is True
        rows = response.get("rows")
        if not isinstance(rows, list) or any(
                not isinstance(row, dict) or not isinstance(row.get("product"), str) or not row["product"]
                for row in rows):
            raise StateError("Invalid offer response from the billing query.")
        print("   [host] offers=%d" % len(rows), flush=True)
        self._verify_billing_installer_account()
        return rows

    def launch(self, message):
        print("   [host] launch %s" % message.get("stage"), flush=True)
        self._post_command("launched", {"type": "command", **message})
        return self._wait("launched")

    def verify(self):
        if not self.device:
            raise StateError("The Android device is not connected.")
        return query_library_purchases(self.device, self.expected_account)

    def query_purchases(self):
        """Read active subscriptions directly from Google Play Billing."""
        self._post_command("purchases", {"type": "command", "action": "verify"})
        response = self._wait("purchases")
        code = response.get("code")
        if code != 0:
            raise StateError("Google Play could not read active subscriptions (code=%s)." % code)
        rows = response.get("rows")
        if not isinstance(rows, list):
            raise StateError("Invalid subscription response from the billing service.")
        self._verify_billing_installer_account()
        return rows

def print_offers(rows):
    for row in rows:
        phases = " → ".join(
            "%s/%s" % (phase.get("formatted"), phase.get("period"))
            for phase in row.get("phases", [])
        )
        print("%s | %s | %s" % (row.get("product"), row.get("id"), phases))


def print_purchases(rows):
    if not rows:
        print("No active subscriptions were found.")
    for row in sorted(rows, key=lambda item: int(item.get("purchaseTime") or 0), reverse=True):
        print("products=%s | time=%s | state=%s" % (
            ",".join(row.get("products") or []), row.get("purchaseTime"), row.get("purchaseState"),
        ))


def manual_confirm(message):
    print("\nStage %s" % message["stage"])
    for row in message["items"]:
        print("  %s %s" % ("[Keep]" if row["keep"] else "[Add or replace]", row["product"]))
    if message["stage"] == STAGE_INITIAL:
        print("Review today's total, each offer and the renewal price for the 30 GB plan and Gmail Add-on.")
    elif message["stage"] == STAGE_ADD_ULTRA:
        print("Check that Google Play keeps 30 GB and replaces the Gmail Add-on with Ultra. Verify that Ultra takes effect immediately. Review today's total, the first combined billing date and the renewal price.")
    elif message["stage"] == STAGE_STRIP_BASE:
        print("Check that the change keeps Ultra and removes 30 GB. Review today's total, the renewal price and the effective date. In Google Play Subscriptions, confirm that the next payment covers Ultra only. The current billing period may still show the bundle.")
    else:
        raise StateError("Unsupported confirmation stage: %s" % message["stage"])
    print("Confirm the change yourself in Google Play. After it completes, return here to verify the result.")
    if os.environ.get("EPLUS_TUI") == "1":
        print("EPLUS_PLAN_A_REVIEW", flush=True)
    try:
        return input("Check the subscription in Google Play? [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="Plan A subscription changes with manual confirmation in Google Play."
    )
    parser.add_argument("--stage", default=STAGE_INSPECT,
                        choices=[STAGE_INSPECT, STAGE_INITIAL, STAGE_ADD_ULTRA, STAGE_STRIP_BASE, STAGE_AUTO])
    parser.add_argument("--state", default=DEFAULT_STATE_PATH, help="Local saved purchase details in JSON format")
    parser.add_argument("--expected-account", default="", help="Require this active Google Play account")
    parser.add_argument("--expected-device", default="", help="Require this exact ADB transport")
    parser.add_argument("--result-file", type=Path, help="Write the result of this dashboard invocation")
    parser.add_argument("--timeout", type=int, default=90, help="Timeout in seconds for each Frida event")
    parser.add_argument("--frida-port", type=int, default=27042, help="Local forwarded Frida port")
    parser.add_argument("--billing-module", default=DEFAULT_BILLING_MODULE,
                        help="Path to the Billing 9.1.0 module on Android")
    parser.add_argument("--billing-module-source", default=DEFAULT_BILLING_MODULE_SOURCE,
                        help="Local Billing 9.1.0 APK")
    args = parser.parse_args(argv)
    guarded = (args.result_file is not None or args.expected_account or args.expected_device
               or (os.environ.get("EPLUS_TUI") == "1" and sys.platform == "win32" and args.stage != STAGE_INSPECT))
    if guarded and (not PLAY_ACCOUNT.fullmatch(args.expected_account) or not ADB_SERIAL.fullmatch(args.expected_device)):
        parser.error("Select a Play Store account and Android device before a paid dashboard step.")
    return args


def configure_console():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass



def write_tui_report(state_path: Path, stage: str, status: str, message: str = "", email: str = "",
                     result_file=None) -> None:
    """Write a minimal report that the ePlus TUI can read after the step finishes."""
    if result_file is not None:
        with result_file.open("x", encoding="utf-8") as output:
            json.dump({"status": status, "stage": stage}, output)
        return
    report_dir = state_path.parent
    report_dir.mkdir(parents=True, exist_ok=True)
    data = {
        "status": status,
        "stage": stage,
        "email": email,
        "message": message,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
    }
    # Write where the ePlus TUI looks (ultra0-report) and next to the state file
    tui_dir = Path("ultra0-report")
    tui_dir.mkdir(parents=True, exist_ok=True)
    # Name must not be current.json for step >= 2
    name = f"{stage}-{int(time.time())}.json"
    (tui_dir / name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    (report_dir / f"step-{stage}.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def main(argv=None):
    configure_console()
    args = parse_args(argv)
    store = StateStore(args.state)
    # Derive a display email from the state filename when possible
    stem = Path(args.state).stem
    email = args.expected_account or (stem.replace("_", "@", 1).replace("_", ".") if stem != "plan-a-state" else "")
    try:
        with FridaBridge(timeout=args.timeout, frida_port=args.frida_port,
                         billing_module=args.billing_module,
                         billing_module_source=args.billing_module_source,
                         expected_account=args.expected_account, expected_device=args.expected_device) as bridge:
            if args.stage == STAGE_INSPECT:
                print("=== ProductDetails / Offers ===")
                rows = bridge.query(products_for_query(STAGE_INSPECT))
                print_offers(rows)
                if bridge.query_incomplete:
                    status = "partial" if rows else "offer_query_failed"
                    summary = f"Partial scan: {len(rows)} rows observed. Google Play could not fetch all requested products."
                else:
                    status = "listed"
                    summary = f"Scan complete: {len(rows)} offer rows returned."
                print("\n=== Purchases ===")
                print_purchases(bridge.verify())
                print(summary)
                write_tui_report(Path(args.state), args.stage, status, summary, email, args.result_file)
                return 1 if status == "offer_query_failed" else 0
            controller = StageController(
                bridge, store, manual_confirm, verify_retries=6, retry_delay=5,
            )
            if args.stage == STAGE_AUTO:
                controller.run_auto()
            else:
                controller.run(args.stage)
            print("Plan A state saved.")
            status = "plan_a_review" if args.result_file else "checkout_requested"
            write_tui_report(Path(args.state), args.stage, status,
                             "Review the result in Google Play", email, args.result_file)
            return 0
    except UserAborted as exc:
        print("Stopped: %s" % exc)
        write_tui_report(Path(args.state), args.stage, "user_aborted", str(exc), email, args.result_file)
        return 2
    except StagePrerequisiteError as exc:
        print(str(exc), flush=True)
        print(f"EPLUS_ISSUE:{exc.issue}", flush=True)
        write_tui_report(Path(args.state), args.stage, exc.issue, str(exc), email, args.result_file)
        return 1
    except (OfferSelectionError, StateError, RuntimeError) as exc:
        print("Error: %s" % exc)
        write_tui_report(Path(args.state), args.stage, "error", str(exc), email, args.result_file)
        return 1
    except KeyboardInterrupt:
        print("Stopped by the user.")
        write_tui_report(Path(args.state), args.stage, "interrupted", "User interrupted", email, args.result_file)
        return 130


if __name__ == "__main__":
    sys.exit(main())
