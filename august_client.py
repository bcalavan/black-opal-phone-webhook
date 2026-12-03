#!/usr/bin/env python3
"""August lock checks for the phone agent. READ-ONLY by default; writes are dry-run unless ALLOW_WRITES=1.  *** live mode untested ***

Providers (AUGUST_PROVIDER):
  file  : reads an existing pin dump (lock_pins.json, same shape the on-box lock_pins.py writes). Local tests only.
  stub  : tiny fake data from AUGUST_STUB_FILE.
  live  : yalexs (pip install yalexs) with env AUGUST_PASSWORD (+ AUGUST_INSTALL_ID so no 2FA email is needed after the first login).
          Uses the same legacy-API-key patch as the on-box August auth helper. NOT exercised from this build.
Never returns or logs a pin value except through code_matches(), which returns only a boolean.
Pin matching logic mirrors the on-box pre-check-in pin check (names, staff-pin exclusion, window cover).
"""
from __future__ import annotations
import json, os, re, unicodedata
from datetime import datetime, timedelta

ACTIVE_STATES = {"loaded", "enabled", "enable"}

def _load_listing_map() -> dict[str, str]:
    """Guesty listing id -> property name. Kept OUT of the public repo: set env LISTING_MAP_JSON (a JSON object) or put
    listing_map.json next to this file (gitignored). With no map, matching falls back to the listing nickname."""
    raw = os.environ.get("LISTING_MAP_JSON", "")
    if not raw:
        p = os.environ.get("LISTING_MAP_FILE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "listing_map.json")
        try:
            raw = open(p, encoding="utf8").read()
        except OSError:
            raw = ""
    try:
        d = json.loads(raw) if raw else {}
        return {str(k): str(v) for k, v in d.items()} if isinstance(d, dict) else {}
    except ValueError:
        return {}


LISTING_ID_TO_PROPERTY: dict[str, str] = _load_listing_map()

NICKNAME_TO_PROPERTY: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"114", re.I), "114 Captains Cove"),
    (re.compile(r"captain|106", re.I), "106 Captains Cove"),
    (re.compile(r"enf|enfield", re.I), "Enfield"),
    (re.compile(r"comal|com\s*119", re.I), "Comal"),
    (re.compile(r"gla\s*10|glassier", re.I), "10 Glassier"),
    (re.compile(r"108\s*(&|and)\s*109|108\s*/\s*109", re.I), "MLK 108 & 109"),
    (re.compile(r"201\s*/\s*202|201\s*(&|and)\s*202", re.I), "MLK 201/202"),
    (re.compile(r"\b109\b", re.I), "MLK 109"),
    (re.compile(r"\b108\b", re.I), "MLK 108"),
    (re.compile(r"\b202\b", re.I), "MLK 202"),
    (re.compile(r"\b201\b", re.I), "MLK 201"),
    (re.compile(r"vil\s*305|305\s*village", re.I), "305 Village Point"),
    (re.compile(r"vil\s*113|113\s*village", re.I), "113 Village Point"),
    (re.compile(r"sea\s*5220|san\s*luis", re.I), "San Luis Galveston"),
]

PROPERTY_EXPAND: dict[str, list[str]] = {
    "MLK 108 & 109": ["MLK 108", "MLK 109"],
    "MLK 201/202": ["MLK 201", "MLK 202"],
}

NO_AUGUST_LOCK: dict[str, str] = {
    "114 Captains Cove": "114 Captains Cove is not in this August account",
    "305 Village Point": "305 Village Point is not in this August account",
    "MLK 201": "MLK 201 has a house in August but no lock attached",
}

EXCLUDED_LOCK_PATTERNS = (
    re.compile(r"\bold\s*108\b", re.I),
    re.compile(r"cleaner", re.I),
    re.compile(r"closet", re.I),
    re.compile(r"maint", re.I),
)

STAFF_NAME_PATTERNS = (
    re.compile(r"\b(cleaner|cleaners|housekeeping|maintenance|pest|vendor|staff|owner)\b", re.I),
    re.compile(r"\bbrooks\b", re.I),
    re.compile(r"\bmonse\b", re.I),
    re.compile(r"\bculligan\b", re.I),
    re.compile(r"\banswer\s*point\b", re.I),
    re.compile(r"\b(back\s*up|backup)\b", re.I),
    re.compile(r"^\s*access\s*code\s*$", re.I),
    re.compile(r"^\s*guest\s*backup\b", re.I),
    re.compile(r"\bseam\b", re.I),
    re.compile(r"\bRealtor\b", re.I),
    re.compile(r"dad and mom", re.I),
    re.compile(r"mountain property", re.I),
)

PROPERTY_TZ: dict[str, str] = {
    "Enfield": "America/Chicago",
    "Comal": "America/Chicago",
    "MLK 108": "America/Chicago",
    "MLK 109": "America/Chicago",
    "MLK 108 & 109": "America/Chicago",
    "MLK 201": "America/Chicago",
    "MLK 202": "America/Chicago",
    "MLK 201/202": "America/Chicago",
    "106 Captains Cove": "America/Chicago",
    "114 Captains Cove": "America/Chicago",
    "San Luis Galveston": "America/Chicago",
    "10 Glassier": "America/Denver",
    "113 Village Point": "America/Denver",
    "305 Village Point": "America/Denver",
}



def norm_name(v):
    t=unicodedata.normalize("NFKD",v or ""); t="".join(c for c in t if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+"," ",t).strip()

def map_listing(listing_id, nickname):
    if listing_id and listing_id in LISTING_ID_TO_PROPERTY: return LISTING_ID_TO_PROPERTY[listing_id]
    for pat,prop in NICKNAME_TO_PROPERTY:
        if pat.search(nickname or ""): return prop
    return None

def is_staff_pin(pin):
    blob=" ".join(p for p in (pin.get("name"),pin.get("first_name"),pin.get("last_name")) if p)
    return any(p.search(blob) for p in STAFF_NAME_PATTERNS)

def names_match(first,last,pin):
    gf,gl=norm_name(first),norm_name(last)
    if not gf or not gl: return False
    pf,pl,pn=norm_name(pin.get("first_name")),norm_name(pin.get("last_name")),norm_name(pin.get("name"))
    return (pf==gf and pl==gl) or pn==f"{gf} {gl}" or {gf,gl}<=set(pn.split())

def _iso(v):
    if not v: return None
    try: return datetime.fromisoformat(str(v).replace("Z","+00:00"))
    except ValueError: return None

def _covers(pin, now):
    s=pin.get("schedule") or {}
    a,b=_iso(s.get("access_start_time")),_iso(s.get("access_end_time"))
    if (s.get("access_type") or "").lower()=="always" and not a and not b: return True
    if not a or not b: return False
    return a<=now<=b

def _active(pin):
    return (pin.get("status") or "").lower() in ACTIVE_STATES or (pin.get("group") or "").lower() in ACTIVE_STATES

def load_dump():
    prov=os.environ.get("AUGUST_PROVIDER","")
    if prov=="file": return json.load(open(os.environ.get("AUGUST_PINS_FILE","/home/box/shared/august/lock_pins.json")))
    if prov=="stub": return json.load(open(os.environ["AUGUST_STUB_FILE"]))
    if prov=="live": return _live_dump()
    return None

def configured(): return bool(os.environ.get("AUGUST_PROVIDER"))

def check_for_reservation(listing_id, nickname, first, last, now):
    """Is this guest's pin on the right guest-facing lock(s), active, and valid right now? Booleans and short reasons only."""
    prop=map_listing(listing_id,nickname)
    if not prop: return {"known_property": False, "reason": "property_not_mapped"}
    if prop in NO_AUGUST_LOCK: return {"known_property": True, "has_august_lock": False, "reason": "no_august_lock_for_property"}
    d=load_dump()
    if d is None: return {"known_property": True, "reason": "august_not_connected"}
    props=PROPERTY_EXPAND.get(prop,[prop])
    locks=[l for l in d.get("locks") or [] if l.get("property") in props and not any(p.search(l.get("lock_name") or "") for p in EXCLUDED_LOCK_PATTERNS)]
    if not locks: return {"known_property": True, "has_august_lock": False, "reason": "no_lock_found"}
    out=[]
    for l in locks:
        mine=[p for p in l.get("pins") or [] if not is_staff_pin(p) and names_match(first,last,p)]
        act=[p for p in mine if _active(p)]
        out.append({"lock": l.get("lock_name"), "lock_id": l.get("lock_id"), "pin_present": bool(mine), "pin_active": bool(act),
                    "window_covers_now": any(_covers(p,now) for p in act), "online": l.get("online")})
    return {"known_property": True, "has_august_lock": True, "property": prop, "locks": out,
            "all_ok": all(x["pin_active"] and x["window_covers_now"] for x in out)}

def code_matches(listing_id, nickname, first, last, code):
    """True/False/None. Compares the guest's Enso code with the pin on the lock(s). The value never leaves this function."""
    prop=map_listing(listing_id,nickname); d=load_dump()
    if not prop or d is None or not code: return None
    res=[]
    for l in d.get("locks") or []:
        if l.get("property") in PROPERTY_EXPAND.get(prop,[prop]) and not any(p.search(l.get("lock_name") or "") for p in EXCLUDED_LOCK_PATTERNS):
            for p in l.get("pins") or []:
                if not is_staff_pin(p) and _active(p) and names_match(first,last,p) and p.get("code") is not None:
                    res.append(str(p.get("code")).strip()==str(code).strip())
    return (all(res) if res else None)

def unlock(lock_id):
    """Remote unlock of one lock. DRY RUN unless ALLOW_WRITES=1 and the kill switch is off. (Prefer Enso's unlock_door action.)"""
    import enso_client
    if not enso_client.writes_allowed(): return {"dry_run": True, "would": "august remote unlock", "lock_id_tail": str(lock_id)[-4:]}
    return _live_unlock(lock_id)

# ---- live (untested) ----
def _live_dump():
    raise NotImplementedError("live August dump: run lock_pins-style fetch via yalexs; see DEPLOYED/ADVANCED-FEATURES-PLAN.md")

def _live_unlock(lock_id):
    raise NotImplementedError("live unlock not wired; blocked until Brooks approves and supervises the first run")
