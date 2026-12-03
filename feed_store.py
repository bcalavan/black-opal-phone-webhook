"""Enso feed receiver storage (backup data source copied from the AnswerPoint workflow).  Design rules (Brooks, Dec 3 2026):
 * whitelist of fields only; every other key (door/gate/lock codes, pins, anything unknown) is dropped before storing;
 * raw bodies and values are never logged (only key names that were dropped, and counts);
 * survives a Render free restart ONLY if an external store is configured: FEED_STORE_URL + FEED_STORE_TOKEN (an Upstash-style Redis REST
   endpoint) AND FEED_ENC_KEY (a Fernet key). Values are encrypted before they leave the host. Without them it is memory only (lost on restart).
"""
from __future__ import annotations
import json, os, re, threading, time, urllib.request

FIELDS = ("reservation_id", "arrival_date", "departure_date", "property_name", "property_address1", "property_city", "property_state",
          "first_name", "last_name", "email_address1", "phone1", "wifi_name", "wifi_password", "arrival_url")
TTL_SECONDS = int(os.environ.get("FEED_TTL_DAYS", "45")) * 86400
MAX_BODY = 64 * 1024
_MEM: dict[str, dict] = {}
_LOCK = threading.Lock()


def _key(rid: str) -> str:
    return "enso_feed:" + re.sub(r"[^A-Z0-9-]", "", str(rid).upper())


def _enc():
    k = os.environ.get("FEED_ENC_KEY", "")
    if not k:
        return None
    from cryptography.fernet import Fernet
    return Fernet(k.encode())


def external_ready() -> bool:
    return bool(os.environ.get("FEED_STORE_URL") and os.environ.get("FEED_STORE_TOKEN") and os.environ.get("FEED_ENC_KEY"))


def _redis(cmd):
    req = urllib.request.Request(os.environ["FEED_STORE_URL"].rstrip("/"), data=json.dumps(cmd).encode(), method="POST",
                                 headers={"Authorization": "Bearer " + os.environ["FEED_STORE_TOKEN"], "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read() or b"{}").get("result")


def sanitize(body):
    """-> (record or None, dropped_key_names). Only whitelisted string fields survive; arrival_url must be an https Enso guest link."""
    if not isinstance(body, dict):
        return None, []
    rec, dropped = {}, []
    for k, v in body.items():
        if k in FIELDS and isinstance(v, (str, int)) and str(v).strip():
            rec[k] = str(v).strip()[:500]
        else:
            dropped.append(str(k)[:40])
    u = rec.get("arrival_url")
    if u and not re.match(r"^https://[A-Za-z0-9.-]*ensoconnect\.com/", u):
        rec.pop("arrival_url"); dropped.append("arrival_url(not_enso)")
    if not rec.get("reservation_id"):
        return None, dropped
    return rec, dropped


def put(rec: dict) -> dict:
    row = {"rec": rec, "at": time.time()}
    k = _key(rec["reservation_id"])
    with _LOCK:
        _MEM[k] = row
    persisted = False
    if external_ready():
        try:
            blob = _enc().encrypt(json.dumps(row).encode()).decode()
            _redis(["SET", k, blob, "EX", TTL_SECONDS]); persisted = True
        except Exception:
            persisted = False
    return {"persisted": persisted}


def get(reservation_id: str):
    """Latest stored record for this booking id (case-insensitive) or None. Memory first, then the encrypted external store."""
    if not reservation_id:
        return None
    k = _key(reservation_id)
    with _LOCK:
        row = _MEM.get(k)
    if not row and external_ready():
        try:
            blob = _redis(["GET", k])
            if blob:
                row = json.loads(_enc().decrypt(blob.encode()))
                with _LOCK:
                    _MEM[k] = row
        except Exception:
            row = None
    if not row or time.time() - row["at"] > TTL_SECONDS:
        return None
    return dict(row["rec"])


def status() -> dict:
    return {"records_in_memory": len(_MEM), "external_store": external_ready(), "enc_key_set": bool(os.environ.get("FEED_ENC_KEY"))}
