"""Guest grocery stocking (Brooks, Dec 3 2026). Everything here is OFF unless GROCERY_FLOW_ENABLED=1.

Flow: Dirk's `request_grocery_stocking` tool (verified caller only) opens a request -> the guest gets a private order-form link
(/grocery-form?r=<code>&t=<token>) -> the form posts items to Upstash (encrypted) and alerts Brooks -> the operator (Grok Bot, with a
browser) builds the Walmart+ InHome cart and records the grocery total via /admin/grocery -> a Stripe payment link for
groceries + $75 + 5% processing is created with metadata {flow: grocery_stocking, request_id} -> /stripe-webhook marks it paid on
checkout.session.completed and alerts -> the operator places the Walmart order and records status until delivered.

Rules: no door/gate/lock codes ever enter this module, its store or its logs (Walmart access is set up in Walmart's own UI).
Guests never see internal process wording. Raw bodies are never logged.
Env: GROCERY_FLOW_ENABLED, GROCERY_FORM_SECRET (falls back to ADMIN_SECRET), PUBLIC_BASE_URL, STRIPE_WEBHOOK_SECRET,
     GROCERY_SERVICE_FEE_CENTS (7500), GROCERY_PROCESSING_PCT (5), GROCERY_FEE_BASE (groceries_plus_service | groceries),
     NOTIFY_WEBHOOK_URL, FEED_STORE_URL/FEED_STORE_TOKEN/FEED_ENC_KEY (shared with feed_store).
"""
from __future__ import annotations
import hashlib, hmac, html, json, os, re, secrets, subprocess, threading, time, urllib.parse
from datetime import datetime, timezone
import feed_store
import walmart_access
import guest_email

_MEM: dict = {}
_LOCK = threading.Lock()
TTL = 120 * 86400
MAX_ROWS = 60
STATUSES = ("requested", "list_received", "needs_clarification", "cart_built", "link_sent", "paid", "order_placed",
            "out_for_delivery", "delivered", "failed", "cancelled", "refunded")


def enabled() -> bool:
    return os.environ.get("GROCERY_FLOW_ENABLED") == "1" and os.environ.get("KILL_SWITCH") != "1"


# ---------- money ----------
# Sales tax on OUR fees (Brooks t291u: "add sales tax"; Stripe Tax stays OFF, it is a paid feature). Combined state+local general rates
# as of Dec 2026 (TX Comptroller Oct 2026 city table; CO DR 1002 Jul 2026).
# Keyed by walmart_access PLAN property names. Walmart's own order total (which already includes any tax Walmart charged on the
# groceries) is recorded as the grocery cost, so groceries are NOT taxed again here.
TAX_PCT = {
    "Enfield": "8.25", "Comal": "8.25", "MLK 108": "8.25", "MLK 109": "8.25", "MLK 108 & 109": "8.25", "MLK 202": "8.25",  # Austin
    "106 Captains Cove": "8.25", "114 Captains Cove": "8.25",       # Cottonwood Shores / Horseshoe Bay TX, both 6.25 + 2.00
    "113 Village Point": "8.875", "305 Village Point": "8.875",     # Breckenridge CO (2.9 + 2.0 county + 2.5 town + 0.75 transit + 0.725 housing)
    "10 Glassier": "8.45",                                           # Basalt/Willits, Eagle County CO; confirm exact address with CDOR lookup
    "San Luis Galveston": "8.25",                                    # not offered; listed so a stray quote still has a rate
}
TAX_DEFAULT_PCT = "8.25"


def tax_rate_for(prop):
    from decimal import Decimal
    if prop in TAX_PCT:
        return Decimal(TAX_PCT[prop]), False
    return Decimal(os.environ.get("GROCERY_TAX_DEFAULT_PCT", TAX_DEFAULT_PCT)), True


def _round_half_up(x):
    from decimal import Decimal, ROUND_HALF_UP
    return int(Decimal(x).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def quote(groceries_cents: int, prop: str | None = None) -> dict:
    """groceries + $75 service + 5% processing + sales tax on our fees.
    * groceries_cents = Walmart's order total (already includes any tax Walmart charged), passed through at cost.
    * processing = 5% of (groceries + service), BEFORE tax (GROCERY_FEE_BASE=groceries switches to 5% of groceries only).
    * tax = property's combined rate x (service + processing) by default (GROCERY_TAX_BASE=fees | fees_and_groceries | none).
      Stripe Tax is never used."""
    from decimal import Decimal
    g = int(groceries_cents)
    svc = int(os.environ.get("GROCERY_SERVICE_FEE_CENTS", "7500"))
    pct = float(os.environ.get("GROCERY_PROCESSING_PCT", "5"))
    base_mode = os.environ.get("GROCERY_FEE_BASE", "groceries_plus_service")
    base = g if base_mode == "groceries" else g + svc
    proc = int((base * pct / 100) + 0.5)   # round half up to the cent
    tax_mode = os.environ.get("GROCERY_TAX_BASE", "fees")
    rate, assumed = tax_rate_for(prop)
    tax_base = {"none": 0, "fees": svc + proc, "fees_and_groceries": g + svc + proc}.get(tax_mode, svc + proc)
    tax = _round_half_up(Decimal(tax_base) * rate / Decimal(100))
    return {"groceries_cents": g, "service_fee_cents": svc, "processing_pct": pct, "fee_base": base_mode,
            "processing_fee_cents": proc, "tax_mode": tax_mode, "tax_pct": str(rate), "tax_base_cents": tax_base,
            "tax_cents": tax, "tax_rate_assumed": assumed, "property": prop, "total_cents": g + svc + proc + tax}


def _key(rid):
    return "grocery:" + re.sub(r"[^A-Za-z0-9-]", "", str(rid))[:64]


def _put(rec: dict) -> bool:
    rec["updated_at"] = datetime.now(timezone.utc).isoformat()
    with _LOCK:
        _MEM[rec["id"]] = dict(rec)
    if not feed_store.external_ready():
        return False
    try:
        blob = feed_store._enc().encrypt(json.dumps(rec).encode()).decode()
        feed_store._redis(["SET", _key(rec["id"]), blob, "EX", TTL])
        feed_store._redis(["SADD", "grocery:index", rec["id"]])
        return True
    except Exception:
        return False


def get(rid: str):
    with _LOCK:
        r = _MEM.get(rid)
    if r:
        return dict(r)
    if feed_store.external_ready():
        try:
            blob = feed_store._redis(["GET", _key(rid)])
            if blob:
                r = json.loads(feed_store._enc().decrypt(blob.encode()))
                with _LOCK:
                    _MEM[rid] = r
                return dict(r)
        except Exception:
            return None
    return None


def list_ids():
    ids = set(_MEM)
    if feed_store.external_ready():
        try:
            ids |= set(feed_store._redis(["SMEMBERS", "grocery:index"]) or [])
        except Exception:
            pass
    return sorted(ids)


def find_by_code(code: str):
    code = (code or "").strip().lower()
    for rid in list_ids():
        r = get(rid)
        if r and (r.get("reservation_code") or "").lower() == code and r.get("status") not in ("cancelled", "refunded"):
            return r
    return None


def _event(rec, what):
    rec.setdefault("history", []).append({"at": datetime.now(timezone.utc).isoformat(), "event": what[:200]})


# ---------- alerts (Brooks) ----------
def notify(text: str, log_path: str | None = None):
    """Push to NOTIFY_WEBHOOK_URL when set; always one log line. Never codes, links with tokens, or card data."""
    if log_path:
        with open(log_path, "a") as f:
            f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "type": "GROCERY", "text": text}) + "\n")
    url = os.environ.get("NOTIFY_WEBHOOK_URL")
    if url:
        subprocess.run(["curl", "-s", "-m", "8", "-X", "POST", url, "-H", "Content-Type: application/json",
                        "--data", json.dumps({"text": text})], capture_output=True)


def _short(rec):
    return f"{rec.get('property')} res …{str(rec.get('reservation_code'))[-4:]} arr {str(rec.get('arrival'))[:10]}"


# ---------- form token / URL ----------
def _form_secret():
    return os.environ.get("GROCERY_FORM_SECRET") or os.environ.get("ADMIN_SECRET") or ""


def form_token(code: str) -> str:
    s = _form_secret()
    if not s:
        return ""
    return hmac.new(s.encode(), ("grocery-form:" + code.strip().lower()).encode(), hashlib.sha256).hexdigest()[:32]


def form_url(code: str) -> str:
    base = os.environ.get("PUBLIC_BASE_URL", "").rstrip("/")
    return f"{base}/grocery-form?r={urllib.parse.quote(code)}&t={form_token(code)}"


def token_ok(code: str, tok: str) -> bool:
    want = form_token(code or "")
    return bool(want and tok and hmac.compare_digest(want, tok))


# ---------- Vapi tool ----------
def _clean_items(items):
    out = []
    if isinstance(items, str):
        items = [{"product": x.strip()} for x in re.split(r"[\n;,]+", items) if x.strip()]
    for it in (items or [])[:MAX_ROWS]:
        if not isinstance(it, dict):
            continue
        row = {k: str(it.get(k) or "").strip()[:120] for k in ("product", "brand", "type", "qty", "notes")}
        if row["product"]:
            out.append(row)
    return out


VAGUE = re.compile(r"^(milk|cheese|bread|eggs?|juice|coffee|creamer|yogurt|chips|cereal|meat|chicken|beer|wine|water|soda|fruit|"
                   r"vegetables|veggies|snacks|butter|ice cream|lunch meat|deli meat)s?$", re.I)


def needs_clarification(rows):
    """Rows that are too vague to buy (e.g. just 'milk' with no type/size). Brooks t284u: confirm type, size, brand before ordering."""
    return [r["product"] for r in rows if VAGUE.match(r["product"]) and not (r.get("type") or r.get("brand"))]


def hours_until_arrival(check_in):
    """Hours from now until check-in (date at 3 PM America/Chicago, all InHome homes are in Austin). None if unparseable."""
    from zoneinfo import ZoneInfo
    try:
        d = datetime.fromisoformat(str(check_in)[:10])
    except (ValueError, TypeError):
        return None
    tz = ZoneInfo("America/Chicago")
    return (d.replace(hour=15, tzinfo=tz) - datetime.now(tz)).total_seconds() / 3600


def too_late(rsv):
    """Brooks t294u: guests must ask at least 24 hours before arrival (GROCERY_MIN_HOURS)."""
    need = float(os.environ.get("GROCERY_MIN_HOURS", "24"))
    h = hours_until_arrival((rsv or {}).get("check_in"))
    return (h is not None and h < need), h


def _new_rec(rsv, oc):
    rec = find_by_code(rsv.get("code") or "") or {
        "id": "gr_" + secrets.token_hex(6), "reservation_code": rsv.get("code"), "reservation_id": rsv.get("id"),
        "property": rsv.get("nickname"), "listing_id": rsv.get("listing_id"), "arrival": rsv.get("check_in"),
        "departure": rsv.get("check_out"), "guest_name": rsv.get("guest_name"), "status": "requested",
        "created_at": datetime.now(timezone.utc).isoformat()}
    rec["access_property"] = oc.get("property")
    rec["access_status"] = walmart_access.instructions(oc.get("property") or "").get("status")
    return rec


TOO_LATE_SAY = ("I'm sorry, we need at least 24 hours before arrival to shop and stock the home, so I can't promise it for this stay. "
                "I can take a message for Brooks, and the closest grocery store is an easy stop on the way in.")


def request_grocery_stocking(call_id, args, rsv, log_path=None, guesty=None):
    """Brooks t287u: Dirk does NOT take items by phone. He confirms the guest's real email (read back), calls this tool, and tells
    them a form and a payment link will come through Enso Connect. Item specifics happen on the form."""
    if not enabled():
        return {"available": False, "say": "Grocery stocking isn't set up on this line yet. Offer to take a message for Brooks."}
    if not rsv:
        return {"error": "not_verified_in_this_call", "say": "Verify the reservation first with lookup_reservation."}
    oc = walmart_access.offer_check(rsv.get("listing_id"), rsv.get("nickname"))
    if not oc["offer"]:
        return {"available": False, "reason": "not_offered_at_property", "say": oc["say"],
                "do_not_say": "Don't explain why or mention Walmart or delivery access."}
    late, hrs = too_late(rsv)
    if late:
        return {"available": False, "reason": "less_than_24h_before_arrival", "say": TOO_LATE_SAY,
                "do_not_say": "Don't mention Walmart or how ordering works."}
    em = guest_email.check(args.get("guest_email") or "")
    if not em["ok"]:
        return {"ok": False, "reason": "email_" + em["reason"], "say": em["say"]}
    if not args.get("email_confirmed"):
        return {"ok": False, "reason": "email_not_read_back",
                "say": "Read the email back letter by letter and ask them to confirm, then call this tool again with email_confirmed true."}
    rec = _new_rec(rsv, oc)
    rec["guest_email"] = em["email"]
    rec["email_confirmed_on_call"] = True
    if args.get("notes"):
        rec["guest_notes"] = str(args["notes"])[:500]
    eu = guest_email.update_guesty(guesty, rsv.get("id"), em["email"]) if guesty else {"ok": False, "reason": "no_guesty"}
    rec["guesty_email_update"] = eu
    rec["outbox"] = {"form_link": "to_send_via_enso", "payment_link": "after_pricing"}
    _event(rec, "tool request (email confirmed; form + pay link to go via Enso)")
    persisted = _put(rec)
    notify(f"GROCERY REQUEST: {_short(rec)} - email confirmed ({guest_email.mask(em['email'])}); Guesty email "
           f"{'updated' if eu.get('changed') else ('dry-run' if eu.get('dry_run') else eu.get('reason', 'not changed'))}. "
           "Next: send the order form via Enso.", log_path)
    return {"ok": True, "request_id": rec["id"], "persisted": persisted, "status": rec["status"],
            "say": ("Perfect. I'll send you a short grocery order form through our guest messaging, where you can pick exactly what you'd "
                    "like, brand, type and size. Anything unclear gets confirmed with you before it's ordered. Once it's priced, you'll "
                    "get a secure payment link the same way, and everything's stocked before you arrive."),
            "do_not_say": "Never mention Walmart, which store, or how ordering, delivery or entry works. Don't take items over the phone."}


# ---------- order form ----------
CSS = """body{font-family:-apple-system,system-ui,Segoe UI,Roboto,sans-serif;margin:0;background:#f6f5f2;color:#1b1b1b}
.wrap{max-width:720px;margin:0 auto;padding:18px}h1{font-size:1.35rem;margin:.2em 0}.sub{color:#555;font-size:.95rem}
.card{background:#fff;border-radius:12px;padding:14px;margin:12px 0;box-shadow:0 1px 3px rgba(0,0,0,.08)}
.meta{display:grid;grid-template-columns:1fr 1fr;gap:6px;font-size:.92rem}.meta b{display:block;color:#666;font-weight:600;font-size:.78rem}
.row{border-top:1px solid #eee;padding:10px 0;display:grid;grid-template-columns:1fr 1fr;gap:8px}.row:first-of-type{border-top:0}
.row .n{grid-column:1/-1;font-size:.8rem;color:#888}label{font-size:.78rem;color:#555;display:block}
input,textarea{width:100%;box-sizing:border-box;padding:9px;border:1px solid #ccc;border-radius:8px;font-size:16px}
.full{grid-column:1/-1}button{background:#1f3b2d;color:#fff;border:0;border-radius:10px;padding:13px 18px;font-size:1rem;width:100%}
.ghost{background:#fff;color:#1f3b2d;border:1px solid #1f3b2d;margin-bottom:10px}.note{background:#fff8e1;border-radius:10px;padding:10px;font-size:.9rem}
@media(max-width:480px){.row{grid-template-columns:1fr}}"""

ROW_HTML = """<div class="row"><div class="n">Item {i}</div>
<div><label>Product</label><input name="product_{i}" value="{product}" placeholder="e.g. Milk"></div>
<div><label>Brand</label><input name="brand_{i}" value="{brand}" placeholder="e.g. Horizon (or any)"></div>
<div><label>Specific type / size / variety</label><input name="type_{i}" value="{type}" placeholder="e.g. 2% reduced fat, 1 gallon"></div>
<div><label>Qty</label><input name="qty_{i}" value="{qty}" inputmode="numeric" placeholder="1"></div>
<div class="full"><label>Notes (substitution OK?)</label><input name="notes_{i}" value="{notes}" placeholder="e.g. OK to substitute similar brand"></div></div>"""


def _esc(v):
    return html.escape(str(v or ""), quote=True)


def render_form(rec, code, tok, msg=""):
    rows = rec.get("items") or []
    n = max(len(rows) + 3, 8)
    body = "".join(ROW_HTML.format(i=i + 1, **{k: _esc((rows[i] if i < len(rows) else {}).get(k)) for k in ("product", "brand", "type", "qty", "notes")})
                   for i in range(min(n, MAX_ROWS)))
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Grocery order - Black Opal Home Charters</title><style>{CSS}</style></head><body><div class="wrap">
<h1>Grocery stocking order</h1><div class="sub">Black Opal Home Charters</div>
{('<div class="card note">' + _esc(msg) + '</div>') if msg else ''}
<div class="card meta"><div><b>Reservation</b>{_esc(code)}</div><div><b>Property</b>{_esc(rec.get('property'))}</div>
<div><b>Arrival</b>{_esc(str(rec.get('arrival') or '')[:10])}</div><div><b>Guest</b>{_esc((rec.get('guest_name') or '').split(' ')[0])}</div></div>
<div class="card note">Please be specific for each item: brand, type and size (for example "Horizon organic 2% milk, half gallon" or
"Tillamook medium cheddar, 8 oz block", not just "milk" or "cheese"). Any item that's unclear will be confirmed with you before we order.
Pricing: groceries at cost, plus a $75 stocking fee, a 5% processing fee and sales tax on those fees. You'll get a secure payment link once your list is priced.</div>
<form method="post" action="/grocery-form?r={urllib.parse.quote(code)}&t={_esc(tok)}"><div class="card">{body}</div>
<div class="card"><label>Anything else? (allergies, delivery notes, preferred substitutions)</label><textarea name="guest_notes" rows="3">{_esc(rec.get('guest_notes'))}</textarea></div>
<button type="submit">Submit my list</button></form>
<p class="sub" style="text-align:center;margin-top:16px">You can come back to this link to update your list until it's priced.</p>
</div></body></html>"""


def render_thanks(n):
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>Thanks</title><style>{CSS}</style></head><body><div class="wrap"><div class="card">
<h1>Thanks, we've got your list</h1><p>{n} item(s) received. If anything is unclear we'll confirm it with you before ordering.
Next, you'll receive a secure payment link for the total.</p></div></div></body></html>"""


def parse_form(raw: bytes):
    f = urllib.parse.parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=False)
    g = lambda k: (f.get(k) or [""])[0]
    rows = []
    for i in range(1, MAX_ROWS + 1):
        row = {k: g(f"{k}_{i}").strip()[:120] for k in ("product", "brand", "type", "qty", "notes")}
        if row["product"]:
            rows.append(row)
    return rows, g("guest_notes").strip()[:1000]


def handle_form(method, code, tok, raw, log_path=None):
    """-> (http_status, html). 404 when the flow is off or the token is wrong (no oracle)."""
    if not enabled() or not token_ok(code, tok):
        return 404, "<h1>Not found</h1>"
    rec = find_by_code(code)
    if not rec:
        return 404, "<h1>Not found</h1>"
    locked = rec.get("status") in ("link_sent", "paid", "order_placed", "out_for_delivery", "delivered")
    if method == "GET":
        return 200, render_form(rec, code, tok, "Your list has been priced and can't be changed here. Reply to our message for changes." if locked else "")
    if locked:
        return 409, render_form(rec, code, tok, "Your list has already been priced. Reply to our message for changes.")
    rows, notes = parse_form(raw)
    if not rows:
        return 400, render_form(rec, code, tok, "Please add at least one item.")
    vague = needs_clarification(rows)
    rec.update({"items": rows, "items_source": "form", "guest_notes": notes,
                "status": "needs_clarification" if vague else "list_received"})
    _event(rec, f"form submitted ({len(rows)} items)")
    _put(rec)
    notify(f"GROCERY LIST IN: {_short(rec)} - {len(rows)} items via form"
           f"{'; needs clarifying: ' + ', '.join(vague[:6]) if vague else ''}. Next: build the InHome cart.", log_path)
    return 200, render_thanks(len(rows))


# ---------- Stripe webhook ----------
def verify_stripe(raw: bytes, sig_header: str, secret: str, tolerance=300) -> bool:
    try:
        parts = dict(p.split("=", 1) for p in sig_header.split(",") if "=" in p)
        sigs = [p.split("=", 1)[1] for p in sig_header.split(",") if p.startswith("v1=")]
        ts = int(parts.get("t", "0"))
    except Exception:
        return False
    if not ts or abs(time.time() - ts) > tolerance:
        return False
    want = hmac.new(secret.encode(), f"{ts}.".encode() + raw, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(want, s) for s in sigs)


def handle_stripe(raw: bytes, sig_header: str, log_path=None):
    sec = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    if not sec or not verify_stripe(raw, sig_header or "", sec):
        return 400, {"error": "bad_signature"}
    try:
        ev = json.loads(raw)
    except ValueError:
        return 400, {"error": "bad_json"}
    typ = ev.get("type")
    obj = (ev.get("data") or {}).get("object") or {}
    md = obj.get("metadata") or {}
    if md.get("flow") != "grocery_stocking":
        return 200, {"ignored": True}
    if not enabled():
        notify(f"GROCERY PAYMENT EVENT {typ} arrived while the flow is OFF (request {md.get('request_id')}). Check Stripe.", log_path)
        return 200, {"ignored": "flow_off"}
    rec = get(md.get("request_id") or "")
    if not rec:
        notify(f"GROCERY PAYMENT {typ} for unknown request {md.get('request_id')} - check Stripe.", log_path)
        return 200, {"unknown_request": True}
    if typ in ("checkout.session.completed", "checkout.session.async_payment_succeeded") and obj.get("payment_status") == "paid":
        if rec.get("status") in ("paid", "order_placed", "out_for_delivery", "delivered"):
            return 200, {"duplicate": True}
        paid, want = int(obj.get("amount_total") or 0), int((rec.get("quote") or {}).get("total_cents") or 0)
        rec["paid_cents"] = paid
        rec["stripe_session"] = obj.get("id")
        rec["status"] = "paid"
        _event(rec, f"paid {paid/100:.2f} via Stripe")
        _put(rec)
        mismatch = want and paid != want
        notify(f"GROCERY PAID: {_short(rec)} ${paid/100:.2f}" + (f" (EXPECTED ${want/100:.2f} - check before ordering)" if mismatch else "")
               + ". Next: place the Walmart InHome order.", log_path)
        return 200, {"ok": True, "status": "paid", "amount_mismatch": bool(mismatch)}
    if typ in ("checkout.session.async_payment_failed", "checkout.session.expired"):
        _event(rec, typ); _put(rec)
        notify(f"GROCERY PAYMENT {typ.split('.')[-1].upper()}: {_short(rec)}.", log_path)
    return 200, {"ok": True}


# ---------- operator admin (X-Admin-Secret checked by caller) ----------
UPDATABLE = ("status", "walmart_cart_cents", "walmart_order_id", "walmart_slot", "walmart_tracking_note", "payment_link_id",
             "payment_link_url", "inhome_eligible", "operator_note", "clarifications")


def admin(body: dict, log_path=None):
    act = body.get("action")
    if act == "list":
        out = []
        for rid in list_ids():
            r = get(rid)
            if r:
                out.append({k: r.get(k) for k in ("id", "reservation_code", "property", "arrival", "status", "updated_at")} | {"items": len(r.get("items") or [])})
        return {"requests": out, "flow_enabled": enabled()}
    if act == "access_plan":   # per-property Walmart access plan, statuses only, never codes
        return {k: {kk: v.get(kk) for kk in ("offer", "garage", "gate", "door", "lock_online", "walmart_address", "note", "why")}
                for k, v in walmart_access.PLAN.items()}
    if act == "open":   # guest replied YES in the Enso/Guesty thread (Brooks t294u): operator supplies the reservation facts
        need = [k for k in ("reservation_code", "nickname", "check_in") if not body.get(k)]
        if need:
            return {"error": "missing", "need": ["reservation_code", "nickname", "check_in", "listing_id?", "reservation_id?", "guest_name?", "check_out?", "guest_email?"]}
        rsv = {"code": body["reservation_code"], "id": body.get("reservation_id"), "nickname": body["nickname"], "listing_id": body.get("listing_id"),
               "check_in": body["check_in"], "check_out": body.get("check_out"), "guest_name": body.get("guest_name")}
        oc = walmart_access.offer_check(rsv["listing_id"], rsv["nickname"])
        if not oc["offer"]:
            return {"ok": False, "reason": "not_offered_at_property", "property": oc.get("property")}
        late, hrs = too_late(rsv)
        if late and not body.get("override_24h"):
            return {"ok": False, "reason": "less_than_24h_before_arrival", "hours": round(hrs, 1), "say": TOO_LATE_SAY}
        rec = _new_rec(rsv, oc)
        em = guest_email.check(body.get("guest_email") or "") if body.get("guest_email") else None
        if em and em["ok"]:
            rec["guest_email"] = em["email"]
        rec["email_confirmed_on_call"] = False
        rec["source"] = "guest_message_yes"
        rec["outbox"] = {"form_link": "to_send_via_enso", "payment_link": "after_pricing"}
        _event(rec, "opened by operator: guest said yes in messaging (email NOT verified on a call; confirm a personal email in the thread)")
        _put(rec)
        notify(f"GROCERY REQUEST (guest said yes): {_short(rec)}. Next: send the order form via Enso, then price and send the pay link.", log_path)
        first = (rec.get("guest_name") or "").split(" ")[0] or "there"
        return {"ok": True, "request_id": rec["id"], "status": rec["status"], "form_url": form_url(rec.get("reservation_code") or ""),
                "enso_messages": {"form_message": f"Hi {first}! Wonderful, we'd be happy to stock your home. Here's a short order form for {rec.get('property')}: please list each item with brand, type and size, and note if substitutions are OK: {form_url(rec.get('reservation_code') or '')}. Once we have your list we'll price it and send you a secure payment link; everything gets stocked before you arrive."}}
    rec = get(body.get("id") or "") or (find_by_code(body.get("reservation_code") or "") if body.get("reservation_code") else None)
    if act == "quote":
        return quote(int(body.get("groceries_cents") or 0), body.get("property") or (rec or {}).get("access_property"))
    if act == "get":
        if not rec:
            return {"error": "not_found"}
        first = (rec.get("guest_name") or "").split(" ")[0] or "there"
        msgs = {"form_message": f"Hi {first}! Here's your grocery order form for {rec.get('property')}. Please list each item with brand, "
                                f"type and size, and note if substitutions are OK: {form_url(rec.get('reservation_code') or '')}"}
        if rec.get("payment_link_url") and rec.get("quote"):
            msgs["payment_message"] = (f"Your grocery order is priced: ${rec['quote']['total_cents']/100:.2f} (groceries, $75 stocking fee, 5% processing "
                                       f"and ${rec['quote'].get('tax_cents', 0)/100:.2f} sales tax on our fees). Pay securely here and we'll have everything stocked before you arrive: {rec['payment_link_url']}")
        return rec | {"form_url": form_url(rec.get("reservation_code") or ""), "enso_messages": msgs}
    if act == "update":
        if not rec:
            return {"error": "not_found"}
        ch = {k: body[k] for k in UPDATABLE if k in body}
        if "status" in ch and ch["status"] not in STATUSES:
            return {"error": "bad_status", "allowed": STATUSES}
        if "walmart_cart_cents" in ch:
            rec["quote"] = quote(int(ch["walmart_cart_cents"]), rec.get("access_property"))
        rec.update(ch)
        _event(rec, "admin update: " + ", ".join(sorted(ch)))
        _put(rec)
        if "status" in ch:
            notify(f"GROCERY STATUS {ch['status'].upper()}: {_short(rec)}" + (f" - {str(body.get('operator_note'))[:140]}" if body.get("operator_note") else ""), log_path)
        return {"ok": True, "status": rec.get("status"), "quote": rec.get("quote")}
    return {"error": "unknown_action", "actions": ["list", "get", "update", "quote", "access_plan", "open"]}
