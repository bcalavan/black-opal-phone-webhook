"""Walmart+ InHome access plan per property (Brooks t285u, Dec 3 2026). NO CODE VALUES LIVE IN THIS FILE.

Rules:
 * Walmart InHome (Brooks t294u): ONLY the Austin homes (Comal, MLK 108/109/202/combo, Enfield) get the grocery offer. Horseshoe Bay (106, 114),
   Colorado (10 Glassier, 113, 305) and San Luis are declined; an unknown property is declined too (default deny).
 * San Luis condo: grocery stocking is NOT offered (condo management office controls access; a fob is needed for the secured entrance doors). Dirk declines and suggests local stores.
 * Garage-entry homes (2312 Enfield, 10 Glassier, and any home whose boarding pass says entry is through the garage): myQ linked to
   Walmart InHome (one-time geofenced garage access). If an opener isn't myQ, Walmart's keypad entry with the garage keypad code is
   the fallback.
 * Gate codes in Walmart's delivery instructions: 106 and 114 Captains Cove, Comal (1194 Comal St), from the boarding pass.
 * Door: 113 and 305 Village Point use the static code in Enso. All others: an August code named "Walmart", programmed for the
   delivery window, plus the boarding-pass directions to reach the August lock. Offline locks: the boarding-pass code, verified
   read-only against the pins programmed in August.
 * Codes never go to chat, reports, ClickUp, logs or alerts. Functions here return 'set'/'missing'. The only path that returns a
   code is instructions(..., reveal=True), allowed only when GROCERY_ACCESS_REVEAL=1, for typing straight into Walmart's own form.
 * Programming the "Walmart" code is a lock WRITE: it does nothing unless LOCK_TOOLS_ENABLED=1 AND ALLOW_WRITES=1 AND the kill
   switch is off. Brooks gave a written OK (t286u) for 'Walmart' codes only; the scoped box tool is
   /home/box/shared/august/walmart_code.py (WALMART_CODE_WRITES + allowlist), supervised test first. This server never writes locks.
"""
from __future__ import annotations
import os, re, secrets
from datetime import datetime, timedelta
import august_client

# Static plan. lock_status as read (read-only) Thu Dec 3, 2026 ~3:55 AM CT via /home/box/shared/august/lock_status.py.
PLAN = {
    "San Luis Galveston": {"offer": False, "decline_store": "Kroger, 5730 Seawall Blvd, Galveston (409) 741-8580",
                           "why": "Condo management office controls access; a fob is needed for the secured entrance doors, so Walmart can't get in."},
    "106 Captains Cove": {"offer": False, "inhome": False, "decline_store": "Bayside Fresh Market, 9710 Ranch to Market Rd 2147, Horseshoe Bay (830) 598-6300", "why": "Walmart InHome is not available here (Brooks t294u: Austin homes only).", "garage": None, "gate": "boarding_pass", "door": "august_walmart",
                          "locks": ["106 Captains cove", "106 Captains Cove Back Door"], "lock_online": True,
                          "note": "Main lock battery critical (10%); back door 28%."},
    "114 Captains Cove": {"offer": False, "inhome": False, "decline_store": "Bayside Fresh Market, 9710 Ranch to Market Rd 2147, Horseshoe Bay (830) 598-6300", "why": "Walmart InHome is not available here (Brooks t294u: Austin homes only).", "garage": "myq_planned", "gate": "boarding_pass", "door": "schlage_walmart",
                          "locks": [], "lock_online": True,
                          "note": "No August lock: Schlage '114 Front Door' (online). Brooks OK'd a 'Walmart' Schlage code (t290u); created by Brooks in the Schlage Home app. myQ-code opener planned."},
    "Comal": {"offer": True, "inhome": True, "garage": None, "gate": "boarding_pass", "door": "august_walmart",
              "locks": ["Front House"], "lock_online": True, "walmart_address": "1194 Comal St, Austin, TX",
              "note": "Brooks t286u: real address is 1194 Comal St (Guesty/Enso/OTAs show 1193, a typo; listings not changed). "
                      "Brooks t291u: Walmart uses the FRONT HOUSE door, so only the 'Front House' August lock gets the Walmart code (not the back house)."},
    "Enfield": {"offer": True, "inhome": True, "garage": "myq_or_keypad", "gate": None, "door": "august_walmart", "locks": ["2312 Enfield"],
                "lock_online": True, "note": "Garage keypad left of the garage door, then the door from garage to living room."},
    "10 Glassier": {"offer": False, "inhome": False, "decline_store": "Whole Foods Market, 340 Reed Street, Basalt (970) 927-1500", "why": "Walmart InHome is not available here (Brooks t294u: Austin homes only).", "garage": "myq_or_keypad", "gate": None, "door": "boarding_pass_offline_verify",
                    "locks": ["10 glassier ln"], "lock_online": False, "note": "August lock offline since Jun 2025 (bridge)."},
    "MLK 108": {"offer": True, "inhome": True, "garage": None, "gate": "boarding_pass_hoa", "door": "august_walmart", "locks": ["Mlk 108  back door "],
                "lock_online": True, "note": "HOA gate on the walk to the back patio (boarding pass)."},
    "MLK 109": {"offer": True, "inhome": True, "garage": None, "gate": "boarding_pass_hoa", "door": "august_walmart", "locks": ["Mlk  109"],
                "lock_online": True, "note": "HOA gate on the walk to the unit (boarding pass)."},
    "MLK 108 & 109": {"offer": True, "inhome": True, "garage": None, "gate": "boarding_pass_hoa", "door": "august_walmart",
                      "locks": ["Mlk 108  back door ", "Mlk  109"], "lock_online": True, "note": "Combo: deliver to one unit's kitchen."},
    "MLK 202": {"offer": True, "inhome": True, "garage": None, "gate": "check", "door": "august_walmart", "locks": ["MLK202"], "lock_online": True,
                "note": "Courtyard door beside the Leona St gate; confirm whether a gate code is needed. Battery low."},
    "113 Village Point": {"offer": False, "inhome": False, "decline_store": "City Market, 400 N Park Ave, Breckenridge (970) 453-0818", "why": "Walmart InHome is not available here (Brooks t294u: Austin homes only).", "garage": None, "gate": None, "door": "enso_static", "locks": ["113  Village Point"],
                          "lock_online": False, "note": "Static code in Enso; August lock offline since Nov 2024."},
    "305 Village Point": {"offer": False, "inhome": False, "decline_store": "City Market, 400 N Park Ave, Breckenridge (970) 453-0818", "why": "Walmart InHome is not available here (Brooks t294u: Austin homes only).", "garage": None, "gate": None, "door": "enso_static", "locks": [], "lock_online": None,
                          "note": "Static code in Enso; lock not in August."},
}


def property_for(listing_id, nickname):
    return august_client.map_listing(listing_id, nickname)


def offer_check(listing_id, nickname):
    prop = property_for(listing_id, nickname)
    p = PLAN.get(prop or "")
    if p and p.get("offer"):
        return {"offer": True, "property": prop, "known": True}
    if prop == "San Luis Galveston":
        return {"offer": False, "property": prop,
                "say": "I'm so sorry, we can't offer grocery stocking at the San Luis. The condo management office controls access, "
                       "and a fob is needed to get through the secured entrance doors. The closest grocery store is "
                       + p["decline_store"] + ", and there's plenty nearby to grab what you like when you arrive."}
    if p:
        return {"offer": False, "property": prop,
                "say": "I'm sorry, we don't offer grocery stocking at that home. The closest grocery store is "
                       + p["decline_store"] + ", and there's plenty nearby to grab what you like when you arrive."}
    return {"offer": False, "property": prop, "known": False,
            "say": "I'm sorry, I can't set up grocery stocking for that home. I'd be glad to take a message for Brooks."}


# ---------- boarding-pass extraction (in memory only; never logged) ----------
_KIND = (("gate", re.compile(r"gate", re.I)), ("garage", re.compile(r"garage", re.I)),
         ("door", re.compile(r"door|lock|unit|entry|front|back", re.I)))
_NUM = re.compile(r"(?<![\d#])(\d{4,8})(?!\d)")


def codes_from_pass_text(steps: list[str]) -> dict:
    """steps: check-in step texts from the guest's boarding pass. -> {'gate': [..], 'garage': [..], 'door': [..], 'directions': [...]}.
    Classifies each 4-8 digit number by the nearest keyword in the 60 chars before it. Values stay in memory."""
    out = {"gate": [], "garage": [], "door": [], "directions": []}
    for t in steps or []:
        t = str(t)
        for m in _NUM.finditer(t):
            after = t[m.end():m.end() + 30]
            if re.match(r"\s*(?:[NSEW]\.?\s+)?[A-Za-z .]{0,20}\b(street|st|road|rd|blvd|boulevard|ave|avenue|drive|dr|lane|ln|way|cove|point|seawall)\b", after, re.I):
                continue   # street address
            ctx = t[max(0, m.start() - 60):m.start()]
            best, pos = None, -1
            for k, rx in _KIND:
                hits = [x.start() for x in rx.finditer(ctx)]
                if hits and hits[-1] > pos:
                    best, pos = k, hits[-1]
            if not best and re.search(r"keypad|code", ctx, re.I):
                best = "door"
            if best:
                out[best].append(m.group(1))
        out["directions"].append(_NUM.sub("[code]", t)[:400])
    return out


# ---------- August "Walmart" code (WRITE, gated) ----------
def lock_writes_on() -> bool:
    import enso_client
    return (os.environ.get("LOCK_TOOLS_ENABLED") == "1" and os.environ.get("ALLOW_WRITES") == "1"
            and os.environ.get("KILL_SWITCH") != "1" and not enso_client.KILLED["on"])


def program_walmart_code(prop: str, slot_start: datetime, slot_end: datetime) -> dict:
    """Program a temporary August pin named 'Walmart' on the property's lock(s), valid slot_start-30min .. slot_end+30min.
    Returns status only. DRY RUN unless lock_writes_on(). The live path is intentionally not wired until a supervised test."""
    p = PLAN.get(prop) or {}
    if p.get("door") != "august_walmart":
        return {"ok": False, "reason": f"door_method_{p.get('door')}", "programmed": False}
    win = (slot_start - timedelta(minutes=30), slot_end + timedelta(minutes=30))
    if not lock_writes_on():
        return {"ok": True, "dry_run": True, "programmed": False, "would": "add August pin named 'Walmart'",
                "locks": p["locks"], "window": [win[0].isoformat(), win[1].isoformat()],
                "reason": "LOCK_TOOLS_ENABLED/ALLOW_WRITES off (needs Brooks's written OK + supervised test)"}
    pin = f"{secrets.randbelow(10**6):06d}"   # generated in memory; returned only to the reveal path, never logged
    raise NotImplementedError("live August pin write not wired; enable only during the supervised test")  # pragma: no cover


def verify_offline_code(prop: str, code: str):
    """Read-only: is this boarding-pass code actually programmed (active) on the property's August lock? True/False/None. Value never leaves."""
    d = august_client.load_dump()
    if d is None or not code:
        return None
    names = set((PLAN.get(prop) or {}).get("locks") or [])
    hits = [str(pn.get("code") or "").strip() == str(code).strip()
            for l in d.get("locks") or [] if l.get("lock_name") in names
            for pn in l.get("pins") or [] if august_client._active(pn)]
    return any(hits) if hits else None


# ---------- delivery instructions ----------
def instructions(prop: str, pass_steps: list[str] | None = None, static_door_code: str | None = None,
                 walmart_code: str | None = None, reveal: bool = False) -> dict:
    """Build Walmart's delivery/access instructions. Default returns only 'set'/'missing' per item. reveal=True (and env
    GROCERY_ACCESS_REVEAL=1) also returns the text with codes, for typing straight into Walmart's access fields."""
    p = PLAN.get(prop)
    if not p:
        return {"error": "unknown_property"}
    if not p["offer"]:
        return {"offer": False, "reason": p["why"]}
    found = codes_from_pass_text(pass_steps or [])
    gate_code = (found["gate"] or [None])[0] if p["gate"] else None
    garage_code = (found["garage"] or [None])[0] if p["garage"] else None
    if p["door"] == "enso_static":
        door_code, door_src = static_door_code, "enso_static"
    elif p["door"] == "boarding_pass_offline_verify":
        door_code, door_src = (found["door"] or [None])[0], "boarding_pass (offline lock)"
    else:
        door_code, door_src = walmart_code, "august 'Walmart' code"
    verified = verify_offline_code(prop, door_code) if p["door"] == "boarding_pass_offline_verify" and door_code else None
    status = {"property": prop,
              "garage": ("n/a" if not p["garage"] else ("myq" if p["garage"].startswith("myq") and garage_code is None else ("set" if garage_code else "missing"))),
              "gate": "n/a" if not p["gate"] else ("set" if gate_code else "missing"),
              "door": "set" if door_code else "missing", "door_source": door_src,
              "offline_code_verified_in_august": verified, "directions": "set" if found["directions"] else "missing",
              "lock_online": p["lock_online"], "note": p["note"]}
    out = {"status": status}
    if reveal and os.environ.get("GROCERY_ACCESS_REVEAL") == "1":
        lines = []
        if p["gate"] and gate_code:
            lines.append(f"Gate code: {gate_code}.")
        if p["garage"] and garage_code:
            lines.append(f"Garage keypad (left of the garage door): {garage_code}, then press Home.")
        if door_code:
            lines.append(f"Door keypad code: {door_code}, then press the check mark.")
        lines += [d for d in found["directions"][:4]]
        lines.append("Please put cold items in the refrigerator, re-lock the door and close the garage when you leave.")
        out["walmart_instructions"] = " ".join(lines)[:1500]
    return out
