"""Guest's real email (Brooks t287u, Dec 3 2026). OTAs pass relay addresses, so Dirk asks for the real one, reads it back, and the
grocery tool saves it. This module then updates the guest's main email in Guesty (Open API PUT /v1/guests-crud/{guestId}), keeping
the old address as an additional email and saving it (encrypted, Upstash) for rollback. OFF unless GUEST_EMAIL_UPDATE_ENABLED=1
(dry run otherwise) until a supervised test. Enso Connect has no public API: Enso syncs guests from Guesty (two-way, ~2 min), so the
supervised test checks whether Enso picks the new email up; if not, the operator edits it in the Enso console (browser step).
Never logs full emails (masked only).
"""
from __future__ import annotations
import json, os, re, time
import feed_store

EMAIL = re.compile(r"^[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
RELAY = re.compile(r"@(guest\.airbnb\.com|airbnb\.com|guest\.booking\.com|m\.expediapartnercentral\.com|messages\.homeaway\.com|"
                   r"guest\.vrbo\.com|relay\.|.*\.relay\.|whimstay\.com)", re.I)
_MEM: dict = {}


def enabled() -> bool:
    return os.environ.get("GUEST_EMAIL_UPDATE_ENABLED") == "1" and os.environ.get("KILL_SWITCH") != "1"


def mask(e: str) -> str:
    u, _, d = (e or "").partition("@")
    return (u[:1] + "***@" + d) if d else "***"


def check(email: str) -> dict:
    e = (email or "").strip().lower().replace(" at ", "@").replace(" dot ", ".")
    e = re.sub(r"\s+", "", e)
    if not EMAIL.match(e):
        return {"ok": False, "reason": "invalid", "say": "Ask them to spell the email again, slowly."}
    if RELAY.search(e):
        return {"ok": False, "reason": "relay_address", "say": "That looks like a booking-site relay address. Ask for their personal email instead."}
    return {"ok": True, "email": e}


def _save_rollback(rid, row):
    _MEM[rid] = row
    if feed_store.external_ready():
        try:
            feed_store._redis(["SET", "guest_email_rollback:" + rid, feed_store._enc().encrypt(json.dumps(row).encode()).decode(), "EX", 180 * 86400])
            return True
        except Exception:
            return False
    return False


def update_guesty(guesty, reservation_id: str, new_email: str) -> dict:
    """guesty(method, path, body) is server.guesty. Returns status only (masked)."""
    r = guesty("GET", f"/v1/reservations/{reservation_id}?fields=guestId%20guest.email%20guest.emails")
    gid = r.get("guestId")
    old = ((r.get("guest") or {}).get("email") or "").strip()
    others = (r.get("guest") or {}).get("emails") or []
    if not gid:
        return {"ok": False, "reason": "no_guest_id"}
    if old.lower() == new_email.lower():
        return {"ok": True, "changed": False, "reason": "already_set"}
    body = {"email": new_email, "emails": sorted({x for x in [*others, old] if x and x.lower() != new_email.lower()})}
    if not enabled():
        return {"ok": True, "dry_run": True, "would": f"PUT /v1/guests-crud/{gid[-4:]}… email {mask(old)} -> {mask(new_email)} (old kept in emails)"}
    persisted = _save_rollback(reservation_id, {"guest_id": gid, "old_email": old, "old_emails": others, "new_email": new_email, "at": time.time()})
    res = guesty("PUT", f"/v1/guests-crud/{gid}", body)
    ok = isinstance(res, dict) and not res.get("error")
    return {"ok": ok, "changed": ok, "rollback_saved": persisted, "from": mask(old), "to": mask(new_email)}


def rollback(guesty, reservation_id: str) -> dict:
    row = _MEM.get(reservation_id)
    if not row and feed_store.external_ready():
        blob = feed_store._redis(["GET", "guest_email_rollback:" + reservation_id])
        row = json.loads(feed_store._enc().decrypt(blob.encode())) if blob else None
    if not row:
        return {"ok": False, "reason": "no_rollback_record"}
    if not enabled():
        return {"ok": True, "dry_run": True, "would": f"restore {mask(row['old_email'])}"}
    res = guesty("PUT", f"/v1/guests-crud/{row['guest_id']}", {"email": row["old_email"], "emails": row.get("old_emails") or []})
    return {"ok": isinstance(res, dict) and not res.get("error"), "restored": mask(row["old_email"])}
