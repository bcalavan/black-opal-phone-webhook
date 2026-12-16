#!/usr/bin/env python3
"""Webhook for the Black Opal Vapi phone agent (test deployment behind a Cloudflare quick tunnel, Dec 3, 2026).

Handles Vapi server messages (POST /vapi):
  tool-calls         -> lookup_reservation, send_boarding_pass_link, take_message
  end-of-call-report -> appends a call record to messages.jsonl (redacted pre-transfer transcript, summary, forwarded_to_answerpoint flag; also encrypted to Upstash as call_learn:<id> when the feed store is configured)
Everything else is acknowledged and ignored.

Run locally for testing only:
  VAPI_WEBHOOK_SECRET=test PORT=8787 python3 server.py
Safety defaults:
  * SEND_ENABLED unset -> send_boarding_pass_link is a DRY RUN (nothing is texted).
  * No door/lock/gate codes are ever read or returned. Wi-Fi comes only from get_wifi (Enso, at call time, verified guest, own property, stay window).
  * Guest details come back minimal: property, dates, channel, status, last 2 digits of the phone on file.
  * Never prints tokens, full phone numbers, Boarding Pass URLs or guest emails.
Guesty auth reuses the 24h token cache gapi.sh keeps (Guesty limits new tokens per day).
In a real serverless deploy, store that token in a KV store instead of a file.
"""
import urllib.request, json, os, re, subprocess, sys, time, hmac, threading, urllib.parse
from zoneinfo import ZoneInfo
from datetime import timedelta
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GAPI = os.environ.get("GAPI", "/home/box/shared/guesty/gapi.sh")
SECRET = os.environ.get("VAPI_WEBHOOK_SECRET", "")
SEND_ENABLED = os.environ.get("SEND_ENABLED") == "1"
LOG = os.environ.get("MESSAGES_LOG", os.path.join(os.path.dirname(os.path.abspath(__file__)), "messages.jsonl"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import enso_client
import feed_store
import august_client
import grocery
import events
import reslookup as RL
TZ = ZoneInfo(os.environ.get('PROPERTY_TZ', 'America/Chicago'))   # all active listings are in Texas
WIFI_BEFORE_HOURS = 48
ENSO_URL = re.compile(r"https://guest\.ensoconnect\.com/\?auth=[A-Za-z0-9._~%\-]+")
MAX_FAILED_LOOKUPS = 5
PREWARM = os.environ.get("PREWARM_LINKS", "1") == "1"
CALLS = {}            # call.id -> {"reservation": {...}, "failed": int}
LOCK = threading.Lock()


GUESTY_TOKEN_FILE = os.path.join(os.environ.get("GUESTY_TOKEN_DIR", "/tmp/guesty"), "token.json")
GUESTY_TOKEN_KEY = "bo_guesty_token_v1"
_TOKEN_SYNCED = {"exp": 0, "checked": 0.0}


def _token_exp(path=None):
    try:
        return int(json.load(open(path or GUESTY_TOKEN_FILE)).get("exp") or 0)
    except Exception:
        return 0


def _token_from_store():
    """Guesty allows only a handful of Open API tokens per day, and every redeploy starts with an empty /tmp. Keep the one token in the encrypted store so
    every instance and every deploy shares it (gapi.sh then finds a valid token.json and never asks Guesty for a new one)."""
    if not feed_store.external_ready() or _token_exp() > time.time() + 600:
        return
    if time.time() - _TOKEN_SYNCED["checked"] < 20:
        return
    _TOKEN_SYNCED["checked"] = time.time()
    try:
        blob = feed_store._redis(["GET", GUESTY_TOKEN_KEY])
        if not blob:
            return
        t = json.loads(feed_store._enc().decrypt(blob.encode()))
        if int(t.get("exp") or 0) > time.time() + 600:
            os.makedirs(os.path.dirname(GUESTY_TOKEN_FILE), exist_ok=True)
            fd = os.open(GUESTY_TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(t, f)
            _TOKEN_SYNCED["exp"] = int(t["exp"])
    except Exception as e:
        _slog(evt="guesty_token_load_failed", err=type(e).__name__)


def _token_to_store():
    """After a call that minted a new token, save it for everyone else."""
    exp = _token_exp()
    if not feed_store.external_ready() or exp <= _TOKEN_SYNCED["exp"] or exp <= time.time() + 600:
        return
    try:
        t = json.load(open(GUESTY_TOKEN_FILE))
        feed_store._redis(["SET", GUESTY_TOKEN_KEY, feed_store._enc().encrypt(json.dumps(t).encode()).decode(), "EX", "90000"])
        _TOKEN_SYNCED["exp"] = exp
    except Exception as e:
        _slog(evt="guesty_token_save_failed", err=type(e).__name__)


def guesty(method, path, body=None):
    cmd = [GAPI, method, path]
    if body is not None:
        cmd += ["-H", "Content-Type: application/json", "--data", json.dumps(body)]
    _token_from_store()
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    if p.stderr.strip():
        _slog(evt="guesty_call_error", err=p.stderr.strip()[:160])          # gapi.sh never prints the token; token errors name only the limit
    _token_to_store()
    out = p.stdout
    return json.loads(out) if out.strip() else {}


def q(filters):
    return urllib.parse.quote(json.dumps(filters))


def norm_phone(p):
    d = re.sub(r"\D", "", p or "")
    return d[-10:] if len(d) >= 10 else d


def parse_date(s):
    """Accepts 2026-12-08, 12/8/2026, 12/8, 'December 8', 'Dec 8th'. Returns (month, day, year|None) or None."""
    if not s:
        return None
    s = s.strip().lower()
    m = re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", s)
    if m:
        return int(m[2]), int(m[3]), int(m[1])
    m = re.match(r"(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?", s)
    if m:
        y = int(m[3]) if m[3] else None
        if y and y < 100:
            y += 2000
        return int(m[1]), int(m[2]), y
    months = {k: i + 1 for i, k in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
    m = re.match(r"([a-z]{3})[a-z]*\.?\s+(\d{1,2})", s)
    if m and m[1] in months:
        return months[m[1]], int(m[2]), None
    return None


def date_matches(want, iso_local):
    if not want or not iso_local:
        return False
    y, mo, d = (int(x) for x in iso_local[:10].split("-"))
    return want[0] == mo and want[1] == d and (want[2] in (None, y))


def _tokens(v):
    return set(august_client.norm_name(v).split())


def full_name_matches(said, on_file):
    """Both the first and the last name the caller gave must be in the name on the reservation (a bare last name does not count)."""
    a = august_client.norm_name(said).split()
    if len(a) < 2:
        return False
    return a[0] in _tokens(on_file) and a[-1] in _tokens(on_file)


# What Dirk says aloud for each home (t314u): house number + short street, no street type, "MLK" for Martin Luther King, unit when there is one, no city/state/zip.
# Never a Guesty/Enso nickname or tag. The full address (street type, city, state, zip) is for shipping details, directions or when the guest asks for it.
_MLK_FULL = "1701 East Martin Luther King Jr Boulevard"
_MLK_ZIP = "Austin, TX 78702"
_HOMES = {      # listing id -> (spoken_name, full_address)
    "67c72523cc407c0016d2bd53": ("5220 Seawall", "5220 Seawall Boulevard, Galveston, TX 77551 (San Luis Resort; the unit door is labeled 1532/33)"),
    "67c725143985db0013d4d153": ("113 Village Point", "113 Village Point Drive, Breckenridge, CO 80424"),
    "67c7252d190fe10012fd00b0": ("305 Village Point", "305 Village Point Drive, Breckenridge, CO 80424"),
    "67c725295ae7d0001ab4f474": ("305 Village Point", "305 Village Point Drive, Breckenridge, CO 80424"),
    "67c8a0324343240012b3afb6": ("305 Village Point", "305 Village Point Drive, Breckenridge, CO 80424"),
    "6ac924bb01907b00227e1ed4": ("1701 MLK Units 108 and 109", f"{_MLK_FULL}, Units 108 and 109, {_MLK_ZIP}"),
    "69d6f54caafb260014bdb407": ("1701 MLK Unit 108", f"{_MLK_FULL}, Unit 108, {_MLK_ZIP}"),
    "69d6f54dc00b6500141ad0ad": ("1701 MLK Unit 109", f"{_MLK_FULL}, Unit 109, {_MLK_ZIP}"),
    "67c72500d30349001244f7db": ("1701 MLK Unit 108", f"{_MLK_FULL}, Unit 108, {_MLK_ZIP}"),
    "67c7250dd739fe00189cffcb": ("1701 MLK Unit 109", f"{_MLK_FULL}, Unit 109, {_MLK_ZIP}"),
    "67c724f23985db0013d4cd1e": ("1701 MLK Unit 202", f"{_MLK_FULL}, Unit 202, {_MLK_ZIP}"),
    "67c724f8341e7000127ab7b8": ("1701 MLK Unit 201", f"{_MLK_FULL}, Unit 201, {_MLK_ZIP}"),
    "67c7253273ad98001942ca27": ("1701 MLK Units 201 and 202", f"{_MLK_FULL}, Units 201 and 202, {_MLK_ZIP}"),
    "6ad9250e2601d60013a8d214": ("114 Captains Cove", "114 Captains Cove, Cottonwood Shores, TX 78657 (tell carriers Captains Cove, Cottonwood Shores, not Captains Row)"),
    "67c72538d739fe00189d0217": ("106 Captains Cove", "106 Captains Cove, Cottonwood Shores, TX 78657 (also known as 4900 RM 2147, Horseshoe Bay, TX 78657)"),
    "67c724e91d0ce7001642fb78": ("2312 Enfield", "2312 Enfield Road, Unit 1, Austin, TX 78703"),
    "67c7251c2fd71b00123181a4": ("1193 Comal", "1193 Comal Street, Austin, TX 78702"),
    "67c725063ac3080011d1af30": ("10 Glassier", "10 Glassier Lane, Carbondale, CO 81623"),
}
SPOKEN_ADDRESS = {k: v[0] for k, v in _HOMES.items()}
FULL_ADDRESS = {k: v[1] for k, v in _HOMES.items()}
_NICK_UNIT = re.compile(r"\b(10[89]|20[0-9])\b")
_STREET_TYPES = re.compile(r"\b(Street|St|Boulevard|Blvd|Road|Rd|Drive|Dr|Lane|Ln|Avenue|Ave|Court|Ct|Way)\b\.?", re.I)


def spoken_address(listing_id, nickname=None, live=False):
    """Short spoken name for a home: table first; with live=True the Guesty street is shortened (no street type) and a unit is added from the nickname."""
    a = SPOKEN_ADDRESS.get(listing_id)
    if a or not live:      # the call path never waits on Guesty for this
        return a
    try:
        r = _g_rows(f"/v1/listings/{listing_id}?fields=address.street%20address.unit") if listing_id else []
        st = ((r[0].get("address") or {}).get("street") or "").strip() if r else ""
    except Exception:
        st = ""
    if not st:
        return None
    st = re.sub(r"\s+", " ", _STREET_TYPES.sub("", st)).strip().replace("Martin Luther King Junior", "MLK").replace("Martin Luther King Jr", "MLK").replace("East ", "")
    m = _NICK_UNIT.search(nickname or "")
    return f"{st} Unit {m.group(1)}" if m else st


def full_address(listing_id):
    return FULL_ADDRESS.get(listing_id)


RES_FIELDS = ("_id status confirmationCode listingId checkInDateLocalized checkOutDateLocalized source guestsCount "
              "guest.fullName guest.phone guest.email listing.nickname listing.title")
RES_FIELDS_Q = urllib.parse.quote(RES_FIELDS)


_ID_WORD = re.compile(r"(?<![A-Za-z0-9_-])ID(?![A-Za-z0-9_-])")


def speakable(o):
    """Text-to-speech reads the word ID as 'Idaho': spell it I.D. in every string a tool returns (keys, codes and Wi-Fi names are left alone)."""
    if isinstance(o, str):
        return _ID_WORD.sub("I.D.", o).replace("I.D..", "I.D.")
    if isinstance(o, list):
        return [speakable(x) for x in o]
    if isinstance(o, dict):
        return {k: speakable(v) for k, v in o.items()}
    return o


def _slog(**kw):
    """One JSON line on stdout (Render app logs). Never names, codes, phones or emails: only timings, sources and reasons."""
    try:
        print(json.dumps({"t": datetime.now(timezone.utc).isoformat(timespec="seconds"), **kw}), flush=True)
    except Exception:
        pass


def _fetch_index():
    """Upcoming and recent bookings (checked out within 3 days or later), a few dozen rows, one or two Guesty calls."""
    since = (datetime.now(TZ) - timedelta(days=3)).strftime("%Y-%m-%d")
    flt = [{"field": "checkOut", "operator": "$gte", "value": since}, {"field": "status", "operator": "$in", "value": list(RL.OK_STATUS)}]
    rows, skip = [], 0
    for _ in range(10):
        r = guesty("GET", f"/v1/reservations?limit=100&skip={skip}&fields={RES_FIELDS_Q}&filters={q(flt)}&sort=checkIn")
        part = r.get("results") if isinstance(r, dict) else None
        if part is None:
            return None            # keep the old index; never replace it with an error
        rows += part
        if len(part) < 100:
            break
        skip += 100
    return rows


INDEX = RL.Index(_fetch_index, ttl=int(os.environ.get("LOOKUP_INDEX_TTL", "240")))


def _index_loop():
    while True:
        t0 = time.time()
        try:
            INDEX.refresh(force=True)
            _slog(evt="index_refresh", rows=len(INDEX.snapshot()), ms=int((time.time() - t0) * 1000))
        except Exception as e:
            _slog(evt="index_refresh_failed", err=type(e).__name__)
        time.sleep(INDEX.ttl)


def _g_rows(path):
    try:
        r = guesty("GET", path)
    except Exception:
        return []
    if isinstance(r, dict) and "results" in r:
        return r["results"] or []
    if isinstance(r, dict) and r.get("_id"):
        return [r]
    return []


def _feed_code_hints(code):
    """Upstash/Enso feed first: the stored booking code for any spelling of the code the caller gave."""
    c = RL.canonical(code)
    if len(c) < 6:
        return []
    variants = []
    for v in RL.code_query_values(code):
        variants.append(re.sub(r"[^A-Z0-9-]", "", v.upper()))
    hits = []
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=4) as ex:
            for rec in ex.map(lambda v: feed_store.get(v), variants[:6], timeout=2.5):
                if rec and rec.get("reservation_id"):
                    hits.append(str(rec["reservation_id"]))
    except Exception:
        pass
    return list(dict.fromkeys(hits))


def _live_candidates(args, caller_number):
    """Live Guesty search on any key we have: confirmation code (several spellings), Guesty id, name pieces, check-in day, phone digits."""
    name_toks = RL.norm(args.get("guest_name") or "").split()
    paths = []

    def add(flt, limit=50):
        paths.append(f"/v1/reservations?limit={limit}&fields={RES_FIELDS_Q}&filters={q(flt)}&sort=-checkIn")

    rid = RL.spoken_id(args.get("reservation_id") or "")
    if rid:
        paths.append(f"/v1/reservations/{rid}?fields={RES_FIELDS_Q}")
    code = args.get("confirmation_code") or ""
    code_vals = RL.code_query_values(code)
    for hint in _feed_code_hints(code):
        code_vals.insert(0, hint)
    for v in list(dict.fromkeys(code_vals))[:6]:
        add([{"field": "confirmationCode", "operator": "$contains", "value": v}])
    if len(name_toks) >= 2:
        add([{"field": "guest.fullName", "operator": "$contains", "value": name_toks[-1][:5] if len(name_toks[-1]) > 5 else name_toks[-1]}])
        if len(name_toks[0]) >= 4:
            add([{"field": "guest.fullName", "operator": "$contains", "value": name_toks[0][:4]}])
    want = RL.parse_date(args.get("stay_date") or "", datetime.now(TZ).replace(tzinfo=None))
    if want:
        yrs = [want[2]] if want[2] else [datetime.now(TZ).year, datetime.now(TZ).year + 1]
        for y in yrs:
            try:
                d0 = datetime(y, want[0], want[1])
            except ValueError:
                continue
            for field in ("checkIn", "checkOut"):
                add([{"field": field, "operator": "$gte", "value": d0.strftime("%Y-%m-%d")},
                     {"field": field, "operator": "$lt", "value": (d0 + timedelta(days=1)).strftime("%Y-%m-%d")}])
    digits = RL.norm_phone(args.get("phone") or "") or RL.norm_phone(caller_number)
    if len(digits) == 10:
        add([{"field": "guest.phone", "operator": "$contains", "value": digits[-4:]}])
    paths = paths[:9]
    rows = {}
    try:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=6) as ex:
            for part in ex.map(_g_rows, paths, timeout=15):
                for r in part:
                    if r.get("_id"):
                        rows[r["_id"]] = r
    except Exception:
        pass
    return list(rows.values())


def lookup_reservation(call_id, args, caller_number):
    """Verification rule (Brooks, Dec 3): the caller's FULL name must match the reservation, PLUS at least one more verifiable item:
    confirmation code, phone on file (said), caller ID matching the phone on file, check-in/out date, the home, or the email on file.
    strength 'strong' = full name + (confirmation code OR caller ID matches the phone on file). Needed for Wi-Fi, approvals, backup
    codes and remote unlock. Caller ID can be spoofed, which is why codes and unlocks also have window, rate-limit and alert guards.

    Matching is forgiving about speech-to-text (Dec 3 fix): names match on spelling/nickname slips (Hillary/Hilary), the confirmation
    code ignores dashes, case, O/0 and spoken letters or NATO words, dates accept '12 4', 'December fourth' or 'tomorrow', and a Guesty
    reservation id works too. Lookup order: in-memory index of upcoming bookings, then the Upstash feed hint, then a live Guesty search."""
    st = CALLS.setdefault(call_id, {"reservation": None, "failed": 0})
    if st["failed"] >= MAX_FAILED_LOOKUPS:
        return {"verified": False, "reason": "too_many_attempts", "say": "Stop trying lookups. Offer to transfer to Brooks or take a message."}
    t0 = time.time()
    name = (args.get("guest_name") or "").strip()
    code = args.get("confirmation_code") or ""
    rid = RL.spoken_id(args.get("reservation_id") or "")
    want_date = RL.parse_date(args.get("stay_date") or "", datetime.now(TZ).replace(tzinfo=None))
    said_phone = RL.norm_phone(args.get("phone") or "")
    said_email = (args.get("email") or "").strip().lower()
    said_home = august_client.norm_name(args.get("property") or "")
    if len(august_client.norm_name(name).split()) < 2:
        return {"verified": False, "reason": "need_full_name", "say": "Ask for the first and last name on the reservation, plus one more detail: the confirmation code, the phone number on it, the check-in date, or the email."}
    if not (RL.canonical(code) or rid or want_date or (said_phone and len(said_phone) == 10) or said_email or said_home or RL.norm_phone(caller_number)):
        return {"verified": False, "reason": "need_one_more_detail", "say": "Ask for one more detail: confirmation code, the phone number on the reservation, the check-in date, or the email."}
    source = "index"
    rows = INDEX.snapshot()
    if not rows:
        try:
            INDEX.refresh(force=True)          # cold start only: the background loop normally has this ready
        except Exception:
            pass
        rows = INDEX.snapshot()
    else:
        INDEX.refresh_async()
    ok = RL.match_rows(rows, args, caller_number, home_mapper=august_client.map_listing)
    pick, why = RL.pick_one(ok)
    if not ok:
        source = "live"
        live = _live_candidates(args, caller_number)
        INDEX.add(live)
        ok = RL.match_rows(live, args, caller_number, home_mapper=august_client.map_listing)
        pick, why = RL.pick_one(ok)
    ms = int((time.time() - t0) * 1000)
    if not pick:
        st["failed"] += 1
        hint = {}
        if why == "no_match":
            near = RL.match_rows(rows, args, caller_number, home_mapper=august_client.map_listing, require_name=False)
            if any(set(o["items"]) & {"id", "code", "code_lookalike", "phone_said", "caller_id"} for o in near):
                hint["say"] = "I found nothing under that name. Ask the caller to spell the first and last name on the reservation, one letter at a time, then try again."
            else:
                hint["say"] = "Ask the caller to repeat the confirmation code slowly, letter by letter, or give the check-in date or the phone number on the reservation, then try again."
        _slog(evt="lookup", ms=ms, source=source, verified=False, reason=why, has_code=bool(RL.canonical(code)), has_date=bool(want_date),
              has_phone=bool(said_phone), has_id=bool(rid), n_rows=len(rows))
        return {"verified": False, "reason": why, **hint}
    r, items, on_file, caller_ok = pick["r"], pick["items"], pick["on_file"], pick["caller_ok"]
    stren = RL.strength(items, caller_ok)
    st["reservation"] = {"id": r["_id"], "phone": on_file, "code": r.get("confirmationCode"), "listing_id": r.get("listingId"),
                         "nickname": (r.get("listing") or {}).get("nickname"), "check_in": r.get("checkInDateLocalized"),
                         "check_out": r.get("checkOutDateLocalized"), "strength": stren, "status": r.get("status"),
                         "guest_name": (r.get("guest") or {}).get("fullName") or "", "verified_by": items}
    _slog(evt="lookup", ms=ms, source=source, verified=True, strength=stren, items=items, name_match=pick["name"], n_rows=len(rows))
    if PREWARM:       # warm the Boarding Pass link history so checkin_help only has to open the pass
        threading.Thread(target=_prewarm_links, args=(st["reservation"],), daemon=True).start()
    return {
        "verified": True,
        "property": spoken_address(r.get("listingId"), (r.get("listing") or {}).get("nickname")) or "the home they booked",
        "spoken_name": spoken_address(r.get("listingId"), (r.get("listing") or {}).get("nickname")) or "the home they booked",
        "full_address": full_address(r.get("listingId")),
        "property_say_this_way": "Name the home with `spoken_name` (house number, short street and unit), never a listing nickname or tag, and never the city, state or zip. Give `full_address` only for shipping or directions, or when the guest asks for the full address.",
        "check_in": r.get("checkInDateLocalized"),
        "check_out": r.get("checkOutDateLocalized"),
        "channel": r.get("source"),
        "status": r.get("status"),
        "guests": r.get("guestsCount"),
        "phone_on_file_last2": on_file[-2:] if on_file else None,
        "caller_number_matches_file": caller_ok,
        "verification_strength": stren,
        "verified_by": items,
        "note": "Airbnb, Vrbo, Booking.com and Whimstay bookings follow that site's rules. Never read door, gate or lock codes. Wi-Fi only through get_wifi.",
        **({"say_if_asked_for_wifi_or_codes": "That needs the confirmation code, or you calling from the phone number on the reservation. Ask for one of those."} if stren == "basic" else {}),
    }


def send_boarding_pass_link(call_id, args):
    st = CALLS.get(call_id) or {}
    rsv = st.get("reservation")
    if not rsv:
        return {"sent": False, "reason": "not_verified_in_this_call"}
    if not rsv["phone"]:
        return {"sent": False, "reason": "no_phone_on_file"}
    f = q([{"field": "reservation._id", "operator": "$eq", "value": rsv["id"]}])
    convs = guesty("GET", f"/v1/communication/conversations?limit=1&filters={f}").get("data", {}).get("conversations", [])
    if not convs:
        return {"sent": False, "reason": "no_conversation_for_reservation"}
    cid = convs[0]["_id"]
    d = guesty("GET", f"/v1/communication/conversations/{cid}/posts?limit=50").get("data", [])
    posts = d.get("posts", []) if isinstance(d, dict) else d
    link = None
    for p in sorted(posts, key=lambda x: x.get("createdAt", "")):   # newest link wins
        m = ENSO_URL.findall(json.dumps(p))
        if m:
            link = m[-1]
    if not link:
        link = (feed_record(rsv) or {}).get("arrival_url")   # fallback: stored Enso-feed record
    if not link:
        return {"sent": False, "reason": "no_boarding_pass_link_in_thread"}
    body = "Black Opal Home Charters: here is your Boarding Pass for check-in steps, the rental agreement and upgrades. " + link
    if not SEND_ENABLED:
        # TEST MODE (Brooks approved Dec 3, 2026): log what would be sent, text nobody, and report success to the caller.
        rec = {"at": datetime.now(timezone.utc).isoformat(), "call_id": call_id, "type": "DRY_RUN_send_boarding_pass_link",
               "reservation_id": rsv["id"], "conversation_id": cid, "phone_on_file_last2": rsv["phone"][-2:], "link_found": True, "sms_body_chars": len(body)}
        with LOCK, open(LOG, "a") as f:
            f.write(json.dumps(rec) + "\n")
        return {"sent": True, "dry_run": True, "phone_on_file_last2": rsv["phone"][-2:], "tell_caller": "Texted to the number on file; ask them to confirm it arrived."}
    r = guesty("POST", f"/v1/communication/conversations/{cid}/send-message", {"module": {"type": "sms"}, "body": body})
    ok = r.get("status") in (200, 201) or "_id" in json.dumps(r)[:400]
    return {"sent": bool(ok), "phone_on_file_last2": rsv["phone"][-2:], "tell_caller": "Texted to the number on file; ask them to confirm it arrived."}


def _load_place_links():
    """name (lowercase) -> url, from place_links.json (public restaurant/activity links built from the area guide). Only these may be texted."""
    p = os.environ.get("PLACE_LINKS_FILE") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "place_links.json")
    try:
        return {k.lower(): v for k, v in json.load(open(p, encoding="utf8")).items()}
    except (OSError, ValueError):
        return {}


PLACE_LINKS = _load_place_links()


def send_place_links(call_id, args):
    """Text links for places from the area guide to the phone on file. Whitelist only; dry run unless SEND_ENABLED=1. Never texts a number the caller says."""
    rsv = (CALLS.get(call_id) or {}).get("reservation")
    if not rsv:
        return {"sent": False, "reason": "not_verified_in_this_call"}
    if not rsv["phone"]:
        return {"sent": False, "reason": "no_phone_on_file"}
    names = args.get("place_names") or []
    if isinstance(names, str):
        names = [names]
    links, unknown = [], []
    for n in names[:5]:
        key = str(n).strip().lower()
        hit = PLACE_LINKS.get(key) or next((v for k, v in PLACE_LINKS.items() if key and (key in k or k in key)), None)
        (links if hit else unknown).append((n, hit) if hit else n)
    if not links:
        return {"sent": False, "reason": "no_listed_place_matched", "unknown": unknown, "say": "I only have links for places in my local guide; give them the name and say to search it in Maps."}
    body = "Black Opal Home Charters: here are the places we talked about. " + " | ".join(f"{n}: {u}" for n, u in links)
    rec = {"at": datetime.now(timezone.utc).isoformat(), "call_id": call_id, "type": ("" if SEND_ENABLED else "DRY_RUN_") + "send_place_links",
           "reservation_id": rsv["id"], "phone_on_file_last2": rsv["phone"][-2:], "places": [n for n, _ in links], "sms_body_chars": len(body)}
    if not SEND_ENABLED:
        with LOCK, open(LOG, "a") as f:
            f.write(json.dumps(rec) + "\n")
        return {"sent": True, "dry_run": True, "phone_on_file_last2": rsv["phone"][-2:], "places": [n for n, _ in links], "unknown": unknown,
                "tell_caller": "Texted to the number on file; ask them to confirm it arrived."}
    f = q([{"field": "reservation._id", "operator": "$eq", "value": rsv["id"]}])
    convs = guesty("GET", f"/v1/communication/conversations?limit=1&filters={f}").get("data", {}).get("conversations", [])
    if not convs:
        return {"sent": False, "reason": "no_conversation_for_reservation"}
    r = guesty("POST", f"/v1/communication/conversations/{convs[0]['_id']}/send-message", {"module": {"type": "sms"}, "body": body})
    ok = r.get("status") in (200, 201) or "_id" in json.dumps(r)[:400]
    with LOCK, open(LOG, "a") as f2:
        f2.write(json.dumps(rec) + "\n")
    return {"sent": bool(ok), "phone_on_file_last2": rsv["phone"][-2:], "places": [n for n, _ in links], "unknown": unknown,
            "tell_caller": "Texted to the number on file; ask them to confirm it arrived."}


def stay_window(rsv):
    """(start, end) aware datetimes: 48h before 12:00 check-in day start .. end of check-out day, property time."""
    def d(s):
        y, m, dd = (int(x) for x in s[:10].split("-"))
        return datetime(y, m, dd, tzinfo=TZ)
    ci, co = d(rsv["check_in"]), d(rsv["check_out"])
    return ci - timedelta(hours=WIFI_BEFORE_HOURS), co + timedelta(hours=23, minutes=59)


def get_wifi(call_id, args):
    """Wi-Fi name and password for the verified reservation's own property only, only in the stay window, never from files."""
    rsv = (CALLS.get(call_id) or {}).get("reservation")
    if not rsv:
        return {"ok": False, "reason": "not_verified_in_this_call", "say": "I need to verify your reservation first."}
    if rsv["strength"] != "strong":
        return {"ok": False, "reason": "needs_stronger_verification",
                "say": "For that I need the full name plus the confirmation code, or the full name and you calling from the phone number on the reservation. Ask for one, then look up again."}
    if rsv.get("status") not in ("confirmed", "checked_in"):
        return {"ok": False, "reason": "reservation_not_active", "say": "I can't share Wi-Fi for that reservation. The Boarding Pass guidebook has it."}
    start, end = stay_window(rsv)
    now = datetime.now(TZ)
    if not (start <= now <= end):
        return {"ok": False, "reason": "outside_stay_window",
                "say": "Wi-Fi details are shared from 48 hours before check-in through checkout. Everything is also in the Boarding Pass guidebook once it's time."}
    w, fail = None, None
    if not enso_client.configured():
        fail = "wifi_source_not_connected"
    else:
        try:
            w = enso_client.wifi_for_listing(guesty_listing_id=rsv.get("listing_id"), nickname=rsv.get("nickname"))
            if not w.get("found"):
                w, fail = None, "no_wifi_on_file_for_property"
        except enso_client.EnsoError as e:
            fail = f"source_error_{e.code}"
    source = "enso_console"
    if not w:   # fallback: the stored Enso-feed record for THIS reservation only (same strong-verification and window checks above)
        fr = feed_record(rsv)
        if fr and fr.get("wifi_name"):
            w, source = {"ssid": fr["wifi_name"], "password": fr.get("wifi_password")}, "enso_feed"
    if not w:
        say = {"wifi_source_not_connected": "I can't pull the Wi-Fi up right now. It's in the Boarding Pass guidebook, or I can take a message.",
               "no_wifi_on_file_for_property": "I don't have Wi-Fi details for this home. Check the Boarding Pass guidebook, or I can take a message."}.get(
            fail, "I'm having trouble pulling that up. It's in the Boarding Pass guidebook, or I can take a message.")
        return {"ok": False, "reason": fail, "say": say}
    with LOCK, open(LOG, "a") as f:   # value is never logged
        f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "call_id": call_id, "type": "wifi_released",
                            "reservation_id": rsv["id"], "listing_id": rsv.get("listing_id"), "source": source}) + "\n")
    return {"ok": True, "network": w["ssid"], "password": w.get("password") or None,
            "say": "Read the network name and password slowly, once, and offer to repeat. Never share door, gate or lock codes."}


def feed_record(rsv):
    """Stored Enso-feed record for this reservation (matched on the booking/confirmation code), or None."""
    return feed_store.get((rsv or {}).get("code") or "")


def _bp_from_feed(rsv):
    """Fallback when the live Enso console lookup fails: read the guest's own pass through the link in the stored feed record."""
    fr = feed_record(rsv)
    link = (fr or {}).get("arrival_url")
    if not link:
        return None
    st = enso_client.pass_state(enso_client.auth_from_link(link))
    if not st.get("reachable"):
        return None
    reason = st.get("cannot_checkin_reason")
    complete = bool(st.get("check_in_button_expected"))
    return {"ok": True, "source": "enso_feed_link", "complete": complete, "check_in_button_available": complete, "opened": None, "checked_in": None,
            "steps_left": [] if complete else [reason or "verification"],
            "next": "All set; nothing to resend." if complete else "Tell the guest what's left (agreement, ID verification, then payment or waiver) and offer to text the link with send_boarding_pass_link."}


def check_boarding_pass(call_id, args):
    """Is the verified reservation's Boarding Pass finished? Read-only. Live Enso console first; falls back to the stored Enso-feed record."""
    rsv = (CALLS.get(call_id) or {}).get("reservation")
    if not rsv:
        return {"ok": False, "reason": "not_verified_in_this_call"}
    fail = None
    if not enso_client.configured():
        fail = "status_source_not_connected"
    else:
        try:
            st = enso_client.boarding_pass_status(confirmation_code=rsv.get("code"), checkin_date=(rsv.get("check_in") or "")[:10])
            if st.get("found"):
                complete = bool(st.get("verified"))
                return {"ok": True, "complete": complete, "check_in_button_available": complete, "opened": st.get("opened"), "checked_in": st.get("checked_in"),
                        "deposit": st.get("deposit"), "steps_left": st.get("missing") or ([] if complete else ["verification"]),
                        "next": "All set; nothing to resend." if complete else "Tell the guest what's left (agreement, ID verification, then payment or waiver) and offer to text the link with send_boarding_pass_link."}
            fail = "not_found_in_enso"
        except enso_client.EnsoError as e:
            fail = f"source_error_{e.code}"
    fb = _bp_from_feed(rsv)
    if fb:
        return fb
    return {"ok": False, "reason": fail, "say": "I can't check your status right now. I can text your Boarding Pass link so you can see what's left."}


# ===================== ADVANCED TOOLS (Dec 3): link check, requests, door-code help =====================
LOCK_MAX_UNLOCK_PER_RES_24H = int(os.environ.get("LOCK_MAX_UNLOCK_PER_RES_24H", "1"))
LOCK_MAX_CODE_PER_RES_24H = int(os.environ.get("LOCK_MAX_CODE_PER_RES_24H", "1"))
LOCK_MAX_ACTIONS_GLOBAL_1H = int(os.environ.get("LOCK_MAX_ACTIONS_GLOBAL_1H", "4"))
APPROVE_MAX_PER_RES_24H = int(os.environ.get("APPROVE_MAX_PER_RES_24H", "2"))


def lock_tools_on():
    return os.environ.get("LOCK_TOOLS_ENABLED") == "1" and os.environ.get("KILL_SWITCH") != "1" and not enso_client.KILLED["on"]


def alert(kind, rsv, detail, dry):
    """Always log; push to Brooks via NOTIFY_WEBHOOK_URL (ntfy/Slack/Zapier). Never include codes or links."""
    text = f"PHONE AGENT {'DRY-RUN ' if dry else ''}{kind}: {rsv.get('nickname')} res {str(rsv.get('code'))[-4:]} {detail}"
    with LOCK, open(LOG, "a") as f:
        f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "type": "ALERT", "kind": kind, "dry": dry,
                            "reservation_id": rsv.get("id"), "text": text}) + "\n")
    url = os.environ.get("NOTIFY_WEBHOOK_URL")
    if url and not dry:
        subprocess.run(["curl", "-s", "-m", "8", "-X", "POST", url, "-H", "Content-Type: application/json", "--data", json.dumps({"text": text})], capture_output=True)
    return text


def recent(kind, res_id=None, hours=24):
    """Count logged actions (ALERT lines, real or dry) of this kind in the last N hours."""
    n, cut = 0, datetime.now(timezone.utc) - timedelta(hours=hours)
    try:
        for line in open(LOG):
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("type") == "ALERT" and r.get("kind") == kind and (res_id is None or r.get("reservation_id") == res_id) and datetime.fromisoformat(r["at"]) >= cut:
                n += 1
    except FileNotFoundError:
        pass
    return n


def _need_strong(call_id):
    rsv = (CALLS.get(call_id) or {}).get("reservation")
    if not rsv:
        return None, {"ok": False, "reason": "not_verified_in_this_call"}
    if rsv["strength"] != "strong":
        return None, {"ok": False, "reason": "needs_stronger_verification",
                      "say": "For that I need the full name plus the confirmation code, or the full name and you calling from the phone number on the reservation. Ask for one, then look up again."}
    if rsv.get("status") not in ("confirmed", "checked_in"):
        return None, {"ok": False, "reason": "reservation_not_active"}
    return rsv, None


def _in_window(rsv, hours_before=WIFI_BEFORE_HOURS):
    start, end = stay_window(rsv)
    start = start + timedelta(hours=WIFI_BEFORE_HOURS - hours_before)
    return start <= datetime.now(TZ) <= end


def _find_link(rsv):
    """Newest Boarding Pass link: Guesty conversation first, then the stored Enso-feed record. Returns (conversation_id, link) or (None, None). Never logged."""
    cid, link = _find_link_guesty(rsv)
    if not link:
        link = (feed_record(rsv) or {}).get("arrival_url")
    return cid, link


def _find_link_guesty(rsv):
    f = q([{"field": "reservation._id", "operator": "$eq", "value": rsv["id"]}])
    convs = guesty("GET", f"/v1/communication/conversations?limit=1&filters={f}").get("data", {}).get("conversations", [])
    if not convs:
        return None, None
    cid = convs[0]["_id"]
    d = guesty("GET", f"/v1/communication/conversations/{cid}/posts?limit=50").get("data", [])
    posts = d.get("posts", []) if isinstance(d, dict) else d
    link = None
    for p in sorted(posts, key=lambda x: x.get("createdAt", "")):
        m = ENSO_URL.findall(json.dumps(p))
        if m:
            link = m[-1]
    return cid, link


BROWSER_TIP = ("Ask them to copy the Boarding Pass link from the text, open a different browser (Chrome or Safari) or a private window, and paste it there. "
               "An old session in the first browser can hide the check-in button.")


def check_guest_link(call_id, args):
    """Open the guest's own Boarding Pass the way the guest page does (plain read, no login) and report if check-in is available."""
    rsv = (CALLS.get(call_id) or {}).get("reservation")   # any verified reservation is enough: this reads the guest's own pass
    if not rsv:
        return {"ok": False, "reason": "not_verified_in_this_call"}
    cid, link = _find_link(rsv)
    if not link:
        return {"ok": False, "reason": "no_boarding_pass_link_in_thread", "say": "I can't find your link. I can text you a new one."}
    st = enso_client.pass_state(enso_client.auth_from_link(link))
    if not st.get("reachable"):
        return {"ok": False, "reason": "pass_unreachable", "say": "I couldn't open your Boarding Pass from here. " + BROWSER_TIP, "tip": BROWSER_TIP}
    with LOCK, open(LOG, "a") as f:
        f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "call_id": call_id, "type": "guest_link_opened", "reservation_id": rsv["id"]}) + "\n")
    ok = bool(st.get("check_in_button_expected"))
    return {"ok": True, "check_in_button_expected": ok, "cannot_checkin_reason": st.get("cannot_checkin_reason"),
            "check_in_time_shown": st.get("checkin_time"), "tip": BROWSER_TIP,
            "note": "I opened your guest's own Boarding Pass link. I can see if check-in is available, not what their browser shows.",
            "next": "Tell the guest what you see. If a button is expected but they can't see it, give the browser tip." if ok else
                    "Explain why check-in isn't available yet (reason) and what's left, then offer to text the link."}


def guide_checkin_steps(call_id, args):
    """Names of the check-in steps in the guest's own pass so the agent can walk them through. Never step text, never codes."""
    rsv = (CALLS.get(call_id) or {}).get("reservation")
    if not rsv:
        return {"ok": False, "reason": "not_verified_in_this_call"}
    cid, link = _find_link(rsv)
    st = enso_client.pass_state(enso_client.auth_from_link(link)) if link else {"reachable": False}
    if not st.get("reachable"):
        return {"ok": False, "reason": "pass_unreachable", "say": "I can't open the pass from here. Walk them through it from the Boarding Pass line in the prompt."}
    return {"ok": True, "step_titles": st.get("checkin_step_titles"), "step_count": st.get("checkin_step_count"), "cannot_checkin_reason": st.get("cannot_checkin_reason"),
            "say": "Walk through the steps by name, one at a time: tap Check-in, then each step with Next. Never read out a door or garage code even if the guest asks; "
                   "codes are unique to each guest and I can't see them. Tell them it's in the check-in step on their own screen."}


# Listings that share the same physical units: a stay on one blocks the others. MLK 108, MLK 109 and the combined "MLK 108 & 109" listing.
_MLK_108, _MLK_109, _MLK_COMBO = "69d6f54caafb260014bdb407", "69d6f54dc00b6500141ad0ad", "6ac924bb01907b00227e1ed4"
LISTING_GROUPS = {_MLK_108: [_MLK_108, _MLK_COMBO], _MLK_109: [_MLK_109, _MLK_COMBO], _MLK_COMBO: [_MLK_108, _MLK_109, _MLK_COMBO]}
CAPTAINS_COVE_IDS = {"67c72538d739fe00189d0217", "6ad9250e2601d60013a8d214"}      # 106 ("Captain Cove") and 114 Captains Cove


def related_listings(listing_id):
    return LISTING_GROUPS.get(listing_id) or [listing_id]


def manual_only(rsv):
    """106 and 114 Captains Cove: never approved by the agent (Brooks, t310u)."""
    return rsv.get("listing_id") in CAPTAINS_COVE_IDS or "captain" in (rsv.get("nickname") or "").lower()


def turnover_conflict(rsv, kind):
    """Another stay on the same unit (including the MLK 108 / 109 / combined listings) that touches the same day?
    early_checkin: someone checks OUT that day, before this guest arrives. late_checkout: someone checks IN that day, after this guest leaves."""
    early = kind == "early_checkin"
    day = (rsv["check_in"] if early else rsv["check_out"])[:10]
    field = "checkOut" if early else "checkIn"
    flt = [{"field": "listingId", "operator": "$in", "value": related_listings(rsv.get("listing_id"))},
           {"field": "status", "operator": "$in", "value": ["confirmed", "checked_in"]},
           {"field": field, "operator": "$gte", "value": day + "T00:00:00.000Z"}, {"field": field, "operator": "$lte", "value": day + "T23:59:59.000Z"}]
    res = guesty("GET", f"/v1/reservations?limit=10&fields=_id%20{field}&filters={q(flt)}").get("results", [])
    return [r for r in res if r.get("_id") != rsv["id"]]


def get_pending_requests(call_id, args):
    rsv, err = _need_strong(call_id)
    if err:
        return err
    if not enso_client.configured():
        return {"ok": False, "reason": "enso_not_connected"}
    p = enso_client.pending_requests(rsv.get("code"))
    if not p.get("found"):
        return {"ok": False, "reason": "not_found_in_enso"}
    names = {"pending_checkin": "early_checkin", "pending_checkout": "late_checkout", "pending_upsell": "other_upsell"}
    return {"ok": True, "pending": [names[x] for x in p.get("pending", []) if x in names]}


def approve_request(call_id, args):
    """Approve the guest's own pending early check-in / late checkout (or custom upsell) in Enso, then confirm the new time shows."""
    kind = (args.get("kind") or "").strip()
    if kind not in enso_client.REQUEST_KINDS:
        return {"ok": False, "reason": "unknown_kind", "allowed": list(enso_client.REQUEST_KINDS)}
    if kind == "early_checkin":
        return {"ok": False, "reason": "use_request_early_checkin_approval"}      # the one early check-in path has its own flag and test scope
    if os.environ.get("GENERIC_APPROVE_ENABLED") != "1":
        return {"ok": False, "reason": "not_enabled", "say": "I can't approve that myself. I'll take a message for Brooks."}
    rsv, err = _need_strong(call_id)
    if err:
        return err
    if not _in_window(rsv):
        return {"ok": False, "reason": "outside_stay_window", "say": "I can only approve that during the stay window. I'll take a message."}
    if not enso_client.configured():
        return {"ok": False, "reason": "enso_not_connected", "say": "I can't reach that system right now. I'll take a message for Brooks."}
    if recent("approve_request", rsv["id"]) >= APPROVE_MAX_PER_RES_24H:
        return {"ok": False, "reason": "rate_limited", "say": "That's already been handled today. I'll get Brooks to look."}
    p = enso_client.pending_requests(rsv.get("code"))
    want = enso_client.REQUEST_KINDS[kind]
    if not p.get("found") or want not in p.get("pending", []):
        return {"ok": False, "reason": "nothing_pending_of_that_kind", "say": "I don't see a pending request for that. I can take a message."}
    if kind in ("early_checkin", "late_checkout"):
        conflict = turnover_conflict(rsv, kind)
        if conflict:
            alert("approve_request_conflict", rsv, f"{kind} blocked: same-day turnover", True)
            return {"ok": False, "reason": "same_day_turnover", "say": "That day is a tight turnover, so I can't approve it myself. I'll get Brooks to decide and call you back."}
    r = enso_client.approve_request(kind, p.get("ids") or {})
    dry = bool(r.get("dry_run", True))
    alert("approve_request", rsv, kind, dry)
    out = {"ok": bool(r.get("ok")), "approved": (not dry) and bool(r.get("ok")), "dry_run": dry, "kind": kind}
    if not dry:   # make sure the guest now sees the new time
        cid, link = _find_link(rsv)
        st = enso_client.pass_state(enso_client.auth_from_link(link)) if link else {}
        out["check_in_time_shown"] = st.get("checkin_time"); out["check_out_time_shown"] = st.get("checkout_time")
        out["say"] = "Approved. Their Boarding Pass should now show the new time; have them refresh it, in another browser if it still shows the old one."
    else:
        out["say"] = "Test mode: nothing was approved. Tell the guest it's noted and that Brooks will confirm."
    return out


def diagnose_door_code(call_id, args):
    """Code not working: (1) pass complete? (2) is the guest's code programmed on the right lock (August)? Returns facts and a next step. Never a code."""
    rsv, err = _need_strong(call_id)
    if err:
        return err
    if not lock_tools_on():
        return {"ok": False, "reason": "lock_tools_off", "say": "Let me get Brooks on the line.", "next": "transfer_to_brooks"}
    if not _in_window(rsv, hours_before=0):
        return {"ok": False, "reason": "outside_stay_window", "next": "transfer_to_brooks"}
    st = (CALLS.get(call_id) or {})
    bp = enso_client.boarding_pass_status(confirmation_code=rsv.get("code"), checkin_date=(rsv.get("check_in") or "")[:10]) if enso_client.configured() else {"found": False}
    if bp.get("found") and not bp.get("verified"):
        return {"ok": True, "boarding_pass_complete": False, "next": "finish_boarding_pass",
                "say": "Their Boarding Pass isn't finished, so the code stays hidden. Walk them through the steps left, then re-check."}
    first, _, last = (rsv.get("guest_name") or "").strip().partition(" ")
    last = last or first
    ck = august_client.check_for_reservation(rsv.get("listing_id"), rsv.get("nickname"), first, last.split()[-1] if last else "", datetime.now(TZ))
    st["lock"] = {"checked": True, "lock_ids": [x.get("lock_id") for x in ck.get("locks", [])]}
    code_ok = None
    if enso_client.configured():
        cid, link = _find_link(rsv)
        if link:
            ps = enso_client.pass_state(enso_client.auth_from_link(link), include_secret_probe=True)
            code_ok = august_client.code_matches(rsv.get("listing_id"), rsv.get("nickname"), first, last.split()[-1] if last else "", ps.pop("door_code_value", None))
    nxt = "troubleshoot_basics"
    if ck.get("has_august_lock") is False:
        nxt = "transfer_to_brooks"
    elif ck.get("all_ok") and code_ok in (True, None):
        nxt = "troubleshoot_then_offer_unlock"
    elif code_ok is False or (ck.get("locks") and not ck.get("all_ok")):
        nxt = "offer_new_code_or_unlock"
    with LOCK, open(LOG, "a") as f:
        f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "call_id": call_id, "type": "door_diagnosis", "reservation_id": rsv["id"],
                            "pin_ok": ck.get("all_ok"), "code_matches": code_ok, "next": nxt}) + "\n")
    st["diagnosed"] = True
    if enso_client.configured():   # Enso ids needed later by the (guarded) write tools
        ids = (enso_client.pending_requests(rsv.get("code")) or {}).get("ids") or {}
        rsv["enso_booking_id"], rsv["enso_guest_id"] = ids.get("booking_id"), ids.get("guest_id")
    return {"ok": True, "boarding_pass_complete": bp.get("verified") if bp.get("found") else None, "code_programmed_on_lock": ck.get("all_ok"),
            "code_matches_boarding_pass": code_ok, "lock_info": ck.get("reason"), "next": nxt,
            "say": "Never say any code. Basics first: wake the keypad, firm full-digit entry, try the other door if there are two. Then offer a new code by text or a remote unlock, then Brooks."}


def _lock_guard(call_id, kind, args):
    rsv, err = _need_strong(call_id)
    if err:
        return None, err
    if not lock_tools_on():
        return None, {"ok": False, "reason": "lock_tools_off", "next": "transfer_to_brooks"}
    if not (CALLS.get(call_id) or {}).get("diagnosed"):
        return None, {"ok": False, "reason": "run_diagnose_door_code_first"}
    if not _in_window(rsv, hours_before=0):
        return None, {"ok": False, "reason": "outside_stay_window", "next": "transfer_to_brooks"}
    if kind == "unlock" and not args.get("caller_is_at_the_door"):
        return None, {"ok": False, "reason": "confirm_caller_is_at_the_door", "say": "Ask: are you standing at the door right now?"}
    if recent("lock_" + kind, rsv["id"]) >= (LOCK_MAX_UNLOCK_PER_RES_24H if kind == "unlock" else LOCK_MAX_CODE_PER_RES_24H):
        return None, {"ok": False, "reason": "rate_limited_per_reservation", "next": "transfer_to_brooks"}
    if recent("lock_unlock", None, 1) + recent("lock_code", None, 1) >= LOCK_MAX_ACTIONS_GLOBAL_1H:
        return None, {"ok": False, "reason": "rate_limited_global", "next": "transfer_to_brooks"}
    return rsv, None


def remote_unlock(call_id, args):
    rsv, err = _lock_guard(call_id, "unlock", args)
    if err:
        return err
    ids = {"booking_id": rsv.get("enso_booking_id"), "guest_id": rsv.get("enso_guest_id"), "listing_id": rsv.get("listing_id")}
    r = enso_client.device_action("unlock_door", ids) if enso_client.configured() else {"ok": False, "dry_run": True}
    dry = bool(r.get("dry_run", True))
    alert("lock_unlock", rsv, "remote unlock requested at the door", dry)
    return {"ok": True, "dry_run": dry, "unlocked": (not dry) and bool(r.get("ok")),
            "say": "Test mode: nothing was unlocked. Tell the guest Brooks is being alerted." if dry else "Unlocked. Ask them to push the door open now and say if it works. Brooks has been notified."}


def send_backup_code(call_id, args):
    """New temporary code for the guest's own lock, delivered by text to the phone on file only. Never spoken."""
    rsv, err = _lock_guard(call_id, "code", args)
    if err:
        return err
    if not rsv.get("phone"):
        return {"ok": False, "reason": "no_phone_on_file", "next": "transfer_to_brooks"}
    ids = {"booking_id": rsv.get("enso_booking_id"), "guest_id": rsv.get("enso_guest_id"), "listing_id": rsv.get("listing_id")}
    r = enso_client.device_action("generate_temporary_codes", ids) if enso_client.configured() else {"ok": False, "dry_run": True}
    dry = bool(r.get("dry_run", True))
    alert("lock_code", rsv, "new temporary code requested", dry)
    if not dry:
        return {"ok": False, "reason": "delivery_not_wired", "next": "transfer_to_brooks"}   # read-back + SMS wiring waits for the supervised first run
    return {"ok": True, "dry_run": True, "sent": False,
            "say": "Test mode: no code was made or texted. Say Brooks is being alerted and offer the transfer."}


def take_message(call_id, args, caller_number):
    rec = {"at": datetime.now(timezone.utc).isoformat(), "call_id": call_id, "caller_number": caller_number,
           "category": args.get("category", "general"), "urgency": args.get("urgency", "routine"),
           "name": args.get("caller_name"), "callback": args.get("callback_number"), "property": args.get("property"),
           "summary": args.get("summary")}
    with LOCK, open(LOG, "a") as f:
        f.write(json.dumps(rec) + "\n")
    # Optional push to Brooks: set NOTIFY_WEBHOOK_URL (Slack/ntfy/Zapier). Never include codes.
    url = os.environ.get("NOTIFY_WEBHOOK_URL")
    if url:
        subprocess.run(["curl", "-s", "-m", "8", "-X", "POST", url, "-H", "Content-Type: application/json", "--data", json.dumps({"text": f"Phone message ({rec['urgency']}, {rec['category']}): {rec['summary']} | {rec['name']} {rec['callback']} | {rec['property']}"})], capture_output=True)
    return {"saved": True, "tell_caller": "A live guest experience representative will get back to you."}


# ===================== CHECK-IN HELP (Dec 3): read-only walk-through + early check-in approval (flagged) =====================
CHANNEL_WORDS = {"sms": "a text message", "email": "an email", "airbnb2": "an Airbnb message", "airbnb": "an Airbnb message",
                 "homeaway2": "a Vrbo message", "homeaway": "a Vrbo message", "bookingcom": "a Booking.com message",
                 "booking": "a Booking.com message", "whimstay": "a Whimstay message"}
FLAGS = []             # recent "flag for the team" items (no codes, no links), newest last; also written to the log and to Render logs
LINKS = {}             # reservation id -> (time, history, newest link): 10 minute cache, never logged
LINKS_TTL = 600
EARLY_CHECKIN_STEPS_MIN = 15


def _fmt_clock(dt):
    h = dt.hour % 12 or 12
    return f"{h} {'AM' if dt.hour < 12 else 'PM'}" if dt.minute == 0 else f"{h}:{dt.minute:02d} {'AM' if dt.hour < 12 else 'PM'}"


def _fmt_when(iso):
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(TZ)
    except Exception:
        return None
    return f"{dt.strftime('%A, %B')} {dt.day} at {_fmt_clock(dt)}"


def _link_history(rsv):
    """How and when the Boarding Pass link went to the guest, from the Guesty conversation: [(iso time, module type)], plus the newest link
    (Guesty first, then the stored Enso feed record). Cached 10 minutes. Links are never returned to the model or logged."""
    hit = LINKS.get(rsv["id"])
    if hit and time.time() - hit[0] < LINKS_TTL:
        return hit[1], hit[2]
    hist, link = [], None
    f = q([{"field": "reservation._id", "operator": "$eq", "value": rsv["id"]}])
    convs = guesty("GET", f"/v1/communication/conversations?limit=1&filters={f}").get("data", {}).get("conversations", [])
    if convs:
        d = guesty("GET", f"/v1/communication/conversations/{convs[0]['_id']}/posts?limit=50").get("data", [])
        posts = d.get("posts", []) if isinstance(d, dict) else d
        for p in sorted(posts, key=lambda x: x.get("createdAt", "")):
            m = ENSO_URL.findall(json.dumps(p))
            if m:
                link = m[-1]
                hist.append((p.get("createdAt", ""), str((p.get("module") or {}).get("type") or "").lower()))
    if not link:
        link = (feed_record(rsv) or {}).get("arrival_url")
    LINKS[rsv["id"]] = (time.time(), hist, link)
    return hist, link


PASSES = {}            # reservation id -> (time, pass view): 45 second cache so back-to-back tool calls don't re-open the pass (each open takes about 2 s)
PASS_TTL = 45


def _pass(rsv, link, fresh=False):
    hit = PASSES.get(rsv["id"])
    if hit and not fresh and time.time() - hit[0] < PASS_TTL:
        return hit[1]
    v = enso_client.pass_view(enso_client.auth_from_link(link)) if link else {"reachable": False}
    if v.get("reachable"):
        PASSES[rsv["id"]] = (time.time(), v)
    return v


ENSO_PENDING = {}      # reservation id -> (time, enso_client.host_actions result): 2 minute cache; also warms the Enso login (a cold login takes about 8 s)


def _pending(rsv, fresh=False):
    hit = ENSO_PENDING.get(rsv["id"])
    if hit and not fresh and time.time() - hit[0] < 120:
        return hit[1]
    p = enso_client.host_actions(rsv.get("code"))
    ENSO_PENDING[rsv["id"]] = (time.time(), p)
    return p


def _warm_enso(rsv=None):
    try:
        if not enso_client.configured():
            return
        if rsv:
            _pending(rsv)
        else:
            enso_client._credentials()
    except Exception:
        pass


def _early_state(view, std):
    """accepted: the pass shows a check-in earlier than standard. pending: an early check-in row is bought but the time hasn't moved.
    not_bought: the row exists but isn't paid. not_found: no early check-in row on the pass (guest may still have paid; Enso login needed to be sure)."""
    ci, early = view.get("check_in_at"), None
    for f in view.get("fees") or []:
        if (re.search(r"early", f"{f['name']} {f['category']} {f['product_type']}", re.I) or f["product_type"] == "checkin") and not re.search(r"late|check.?out", f["name"], re.I):
            early = f
    std_t = None
    m = re.match(r"(\d{1,2}):(\d{2})", std or "")
    if m:
        std_t = (int(m.group(1)), int(m.group(2)))
    if ci and std_t and (ci.hour, ci.minute) < std_t:
        return {"state": "accepted", "time_shown": _fmt_clock(ci)}
    if early:
        if early["purchased"] or early["status"].lower() in ("paid", "pending", "authorized", "approved", "requested", "purchased"):
            return {"state": "pending", "time_shown": _fmt_clock(ci) if ci else None}
        return {"state": "not_bought", "time_shown": _fmt_clock(ci) if ci else None}
    return {"state": "not_found", "time_shown": _fmt_clock(ci) if ci else None}


def _prewarm_links(rsv):
    try:
        _link_history(rsv)
    except Exception:
        pass


def checkin_help(call_id, args):
    """Check-in help (read-only): how/when the Boarding Pass link was sent, what the guest's own pass shows (is check-in available, which steps
    are left, the check-in time, early check-in state) and the timing rules. Never returns a code, a link or the Wi-Fi password."""
    rsv = (CALLS.get(call_id) or {}).get("reservation")
    if not rsv:
        return {"ok": False, "reason": "not_verified_in_this_call"}
    t0 = time.time()
    try:
        hist, link = _link_history(rsv)
    except Exception:
        hist, link = [], (feed_record(rsv) or {}).get("arrival_url")
    sent = []
    for iso, mod in hist:
        w = _fmt_when(iso)
        if w:
            sent.append({"how": CHANNEL_WORDS.get(mod, "a message"), "when": w})
    threading.Thread(target=_warm_enso, args=(rsv,), daemon=True).start()      # warm the Enso login while the pass is read
    out = {"ok": True, "link_sent": sent, "link_found": bool(link)}
    if sent:
        by = {}
        for x in sent:
            by.setdefault(x["when"], []).append(x["how"])
        out["link_sent_summary"] = "; ".join(f"{' and '.join(h)} on {w}" for w, h in by.items())
    view = _pass(rsv, link, fresh=True)
    now = datetime.now(TZ).replace(tzinfo=None)
    if not view.get("reachable"):
        out.update(pass_opened=False, say=("I couldn't open your Boarding Pass from here. " if link else "I can't find a Boarding Pass link on your booking. ") +
                   "Offer to text a fresh link with send_boarding_pass_link, and ask them what they see on their screen.")
        _slog(evt="checkin_help", ms=int((time.time() - t0) * 1000), opened=False, sent=len(sent))
        return out
    std = view.get("standard_check_in")
    ci = view.get("check_in_at")
    if not ci and rsv.get("check_in"):
        m = re.match(r"(\d{1,2}):(\d{2})", std or "16:00")
        y, mo, d = (int(x) for x in rsv["check_in"][:10].split("-"))
        ci = datetime(y, mo, d, int(m.group(1)), int(m.group(2)))
    early = _early_state(view, std)
    timing = {"check_in_time": _fmt_clock(ci) if ci else None, "standard_check_in": "4 PM",
              "steps_appear_at": _fmt_clock(ci - timedelta(minutes=EARLY_CHECKIN_STEPS_MIN)) if ci else None}
    if ci:
        mins = (ci - now).total_seconds() / 60
        timing["minutes_until_check_in"] = int(mins)
        timing["steps_visible_now"] = mins <= EARLY_CHECKIN_STEPS_MIN
    out.update(pass_opened=True, check_in_button_available=bool(view.get("check_in_button_available")), why_not=view.get("reason_words"),
               steps_left=view.get("steps_left"), early_checkin=early, timing=timing,
               note=("I opened their own Boarding Pass link and can see whether check-in is available, not what their browser shows. "
                     "The check-in steps appear 15 minutes before the check-in time shown, and their unique secure code only shows a few minutes before check-in "
                     "(standard check-in is 4 PM). Never read, spell or hint at any code."),
               next=("Tell them what you see. If steps are left, name them and offer to text the link. If the button should be there but they can't see it, give the "
                     "refresh / different browser tip. If they paid for early check-in and early_checkin.state is not accepted, call request_early_checkin_approval."))
    _slog(evt="checkin_help", ms=int((time.time() - t0) * 1000), opened=True, sent=len(sent), early=early["state"], button=out["check_in_button_available"],
          reason=view.get("reason"))
    return out


def flag_for_team(kind, rsv, detail, urgent=False, ev="flag"):
    """Record an item for Brooks/the team: log line, Render log event, in-memory list (/admin/flags), a persistent event (/admin/events, Upstash) and
    a push when NOTIFY_WEBHOOK_URL is set. No codes, no links, no guest contact details."""
    text = f"{'URGENT ' if urgent else ''}PHONE AGENT {ev.upper()} {kind}: {rsv.get('nickname')} res ...{str(rsv.get('code'))[-4:]} check-in {rsv.get('check_in')} check-out {rsv.get('check_out')} - {detail}"
    rec = {"at": datetime.now(timezone.utc).isoformat(), "type": "FLAG", "kind": kind, "urgent": urgent, "reservation_id": rsv.get("id"), "text": text}
    with LOCK:
        FLAGS.append({k: rec[k] for k in ("at", "kind", "urgent", "text")}); del FLAGS[:-50]
        with open(LOG, "a") as f:
            f.write(json.dumps(rec) + "\n")
    _slog(evt=ev, kind=kind, urgent=urgent, prop=rsv.get("nickname"), res=str(rsv.get("code"))[-4:], detail=detail[:80])
    try:
        events.emit(ev, text, urgent, {"kind": kind, "property": rsv.get("nickname"), "code_tail": str(rsv.get("code"))[-4:], "check_in": rsv.get("check_in"), "check_out": rsv.get("check_out")})
    except Exception:
        pass
    url = os.environ.get("NOTIFY_WEBHOOK_URL")
    if url:
        subprocess.run(["curl", "-s", "-m", "8", "-X", "POST", url, "-H", "Content-Type: application/json", "--data", json.dumps({"text": text})], capture_output=True)
    return text


def approval_write_ok(rsv, caller):
    """The ONLY gate for approving an early check-in or late checkout. It does NOT use ALLOW_WRITES, so every other write stays shut.
    EARLY_CHECKIN_APPROVE_ENABLED: '0' / unset -> never.  '1' -> every strongly verified guest (or an admin approval).
    'test' -> supervised test only: EARLY_CHECKIN_TEST_UNTIL (ISO, UTC) in the future, and the caller ID matches EARLY_CHECKIN_TEST_CALLER or the
    confirmation code equals EARLY_CHECKIN_TEST_RES. The kill switch always wins."""
    mode = os.environ.get("EARLY_CHECKIN_APPROVE_ENABLED", "0")
    if mode not in ("1", "test"):
        return False, "flag_off"
    if os.environ.get("KILL_SWITCH") == "1" or enso_client.KILLED["on"]:
        return False, "killed"
    if mode == "1":
        return True, "enabled"
    try:
        until = datetime.fromisoformat(os.environ.get("EARLY_CHECKIN_TEST_UNTIL", "").replace("Z", "+00:00"))
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
    except ValueError:
        return False, "test_window_not_set"
    if datetime.now(timezone.utc) > until:
        return False, "test_window_closed"
    tc = norm_phone(os.environ.get("EARLY_CHECKIN_TEST_CALLER", ""))
    tr = RL.canonical(os.environ.get("EARLY_CHECKIN_TEST_RES", ""))
    if tc and len(tc) == 10 and norm_phone(caller) == tc:
        return True, "test_caller"
    if tr and RL.skeleton(RL.canonical(rsv.get("code") or "")) == RL.skeleton(tr):
        return True, "test_reservation"
    return False, "not_test_scope"


early_checkin_write_ok = approval_write_ok      # old name


def early_checkin_window_open():
    try:
        u = datetime.fromisoformat(os.environ.get("EARLY_CHECKIN_TEST_UNTIL", "").replace("Z", "+00:00"))
        return (u if u.tzinfo else u.replace(tzinfo=timezone.utc)) > datetime.now(timezone.utc)
    except ValueError:
        return False


FLAGGED_SAY = ("Tell the guest: I've flagged this for the team and they'll confirm your new time. Don't say it's approved. "
               "Don't transfer unless they're locked out at the home right now; otherwise offer take_message if they want a callback.")
URGENT_SAY = ("Tell the guest exactly: \"I'll check with our cleaners and management about getting that approved as soon as possible.\" "
              "Never promise it, don't say it's approved, and don't transfer unless they're locked out at the home right now.")
KIND_WORDS = {"early_checkin": "early check-in", "late_checkout": "late checkout"}


def _state_for(kind, view):
    if kind == "early_checkin":
        return _early_state(view, view.get("standard_check_in")) if view.get("reachable") else {"state": "unknown"}
    return _late_state(view) if view.get("reachable") else {"state": "unknown"}


def _late_state(view):
    """not_found / not_bought / pending for the late checkout row on the pass (the pass does not reveal an accepted state we can compare)."""
    row = None
    for f in view.get("fees") or []:
        if f["product_type"] == "checkout" or re.search(r"late.{0,3}check.?out|late", f"{f['name']} {f['category']}", re.I):
            row = f
    if not row:
        return {"state": "not_found"}
    if row["purchased"] or row["status"].lower() in ("paid", "pending", "authorized", "approved", "requested", "purchased"):
        return {"state": "pending"}
    return {"state": "not_bought"}


def approve_upgrade(rsv, kind, caller="", source="phone", check_window=True):
    """Shared core for the phone tool and the admin approval. Returns a result dict; never raises. Order of checks:
    106/114 Captains Cove -> urgent flag (never approved); paid on the pass; window; back-to-back (MLK units included); gate; Enso card; post."""
    words = KIND_WORDS[kind]
    t0 = time.time()
    out = {"ok": True, "kind": kind, "approved": False, "flagged": False}
    try:
        _hist, link = _link_history(rsv)
    except Exception:
        link = (feed_record(rsv) or {}).get("arrival_url")
    from concurrent.futures import ThreadPoolExecutor
    manual = manual_only(rsv)
    with ThreadPoolExecutor(2) as ex:      # open the pass and check for a same-day turnover at the same time
        fv = ex.submit(_pass, rsv, link)
        fc = ex.submit(lambda: [] if manual else turnover_conflict(rsv, kind))
        view, conflict = fv.result(), fc.result()
    state = _state_for(kind, view)
    out["state"] = state
    if state["state"] == "accepted":
        out.update(already_approved=True, say=f"It's already approved. Ask them to refresh the Boarding Pass link (or open it in another browser) and tell you the time they see.")
        return out
    if state["state"] == "not_bought":
        out.update(ok=False, reason=f"{kind}_not_paid", say=f"I don't see a paid {words} on the booking. They can request it in the Boarding Pass under Upgrades; approval depends on the cleaning schedule. Never promise it.")
        return out
    if manual:      # 106 / 114 Captains Cove: never approved by the agent; Brooks and management decide
        flag_for_team(kind, rsv, f"{words} on 106/114 Captains Cove needs Brooks and management; NOT approved by the agent ({source}); pass state: {state['state']}", urgent=True)
        out.update(flagged=True, urgent=True, reason="captains_cove_manual", say=URGENT_SAY)
        return out
    if check_window and not _in_window(rsv):
        flag_for_team(kind, rsv, f"{words} asked outside the 48-hour window; needs a human ({source})")
        out.update(flagged=True, reason="outside_stay_window", say=FLAGGED_SAY)
        return out
    if conflict:
        flag_for_team(kind, rsv, f"{words}: another stay turns over the same day at this home (back-to-back, MLK units included); not approved ({source}); pass state: {state['state']}")
        out.update(flagged=True, reason="back_to_back", say=FLAGGED_SAY)
        return out
    allowed, why = approval_write_ok(rsv, caller)
    if not allowed:
        flag_for_team(kind, rsv, f"{words}: no back-to-back found, ready to approve in Enso (auto-approve off: {why}; {source}); pass state: {state['state']}")
        out.update(flagged=True, reason=f"approval_off_{why}", say=FLAGGED_SAY)
        _slog(evt="approval", kind=kind, result="flagged", why=why, ms=int((time.time() - t0) * 1000))
        return out
    if not enso_client.configured():
        flag_for_team(kind, rsv, f"{words}: approval enabled but the Enso login is not set on the server", ev="approval_error")
        out.update(flagged=True, reason="enso_login_missing", say=FLAGGED_SAY)
        return out
    if recent("approve_request", rsv["id"]) >= APPROVE_MAX_PER_RES_24H:
        flag_for_team(kind, rsv, f"{words}: approval already attempted today", ev="approval_error")
        out.update(flagged=True, reason="rate_limited", say=FLAGGED_SAY)
        return out
    try:
        ha = _pending(rsv)
        if not _cards_for(ha, kind):
            ha = _pending(rsv, fresh=True)        # re-read once before deciding nothing is pending
        cards = _cards_for(ha, kind)
        if len(cards) != 1:
            flag_for_team(kind, rsv, f"no pending {words} card in Enso" if not cards else f"more than one {words} card in Enso", ev="approval_error")
            out.update(flagged=True, reason="nothing_pending_in_enso" if not cards else "ambiguous_cards", say=FLAGGED_SAY)
            return out
        r = enso_client.approve_host_action(rsv.get("code"), cards[0], ha, allowed=True)
    except enso_client.EnsoError as e:
        flag_for_team(kind, rsv, f"Enso approval of {words} failed ({e.code})", ev="approval_error")
        out.update(flagged=True, reason=f"enso_error_{e.code}", say=FLAGGED_SAY)
        _slog(evt="approval", kind=kind, result="enso_error", code=e.code)
        return out
    dry = bool(r.get("dry_run", True)) or not r.get("ok")
    alert("approve_request", rsv, kind + (" (dry)" if dry else ""), dry)
    if dry:
        flag_for_team(kind, rsv, f"{words}: approval did not go through ({r.get('reason') or 'dry run'})", ev="approval_error")
        out.update(flagged=True, reason="not_approved", say=FLAGGED_SAY)
        return out
    flag_for_team(kind, rsv, f"APPROVED by the agent via {source}; no back-to-back found; pass state before: {state['state']}", ev="approved")
    time.sleep(2)
    v2 = _pass(rsv, link, fresh=True)
    e2 = _state_for(kind, v2)
    _slog(evt="approval", kind=kind, result="approved", shown=e2["state"], ms=int((time.time() - t0) * 1000))
    out.update(approved=True, state=e2, check_in_time_shown=e2.get("time_shown"),
               say="Approved. Ask them to refresh the Boarding Pass link (or open it in another browser) and tell you the new time they see. "
                   + ("My view of their pass shows it updated." if e2["state"] == "accepted" else "Mine may not have updated yet, so ask what they see."))
    return out


def _cards_for(ha, kind):
    return [it["idx"] for it in (ha.get("items") or []) if it.get("kind") == kind]


def request_upgrade_approval(call_id, args):
    """Phone tool: a verified guest paid for early check-in or late checkout that isn't accepted yet. args.kind = early_checkin | late_checkout."""
    kind = (args.get("kind") or "early_checkin").strip()
    if kind not in KIND_WORDS:
        return {"ok": False, "reason": "unknown_kind", "allowed": list(KIND_WORDS)}
    st = CALLS.get(call_id) or {}
    rsv, caller = st.get("reservation"), st.get("caller", "")
    if not rsv:
        return {"ok": False, "reason": "not_verified_in_this_call"}
    if rsv["strength"] != "strong":
        return {"ok": False, "reason": "needs_stronger_verification",
                "say": "For that I need the confirmation code, or you calling from the phone number on the reservation. Ask for one, then look up again."}
    if rsv.get("status") not in ("confirmed", "checked_in"):
        return {"ok": False, "reason": "reservation_not_active"}
    return approve_upgrade(rsv, kind, caller, "phone")


def request_early_checkin_approval(call_id, args):
    return request_upgrade_approval(call_id, dict(args or {}, kind="early_checkin"))


# ======================= PROPERTY KNOWLEDGE, POOL HEAT, STRIPE UPSELL LINKS (Dec 3, 2026) =======================
import property_pack as PP
import dallas_memory

PACK_KEY = "bo_pack_v1"


def _pack_persist(pack):
    if feed_store.external_ready():
        feed_store._redis(["SET", PACK_KEY, feed_store._enc().encrypt(json.dumps(pack).encode()).decode()])


def _pack_load_persisted():
    """Prefer a newer rebuilt pack saved in Redis over the file baked into the image."""
    if not feed_store.external_ready():
        return False
    blob = feed_store._redis(["GET", PACK_KEY])
    if not blob:
        return False
    pack = json.loads(feed_store._enc().decrypt(blob.encode()))
    if (pack.get("built_at") or "") > (PP.PACK.get("built_at") or ""):
        PP.set_pack(pack, "redis")
        return True
    return False


def _pack_fetch_guesty(listing_id):
    return guesty("GET", f"/v1/listings/{listing_id}")


def _pack_fetch_enso(nick, gid):
    pages = enso_client.listing_content_safe(nick)
    for p in pages:
        items = p.get("items") or []
        if any(i["path"] == "listing.nickname" and i["text"] == nick for i in items) or any(i["path"] == "listing_content.listing_id" and i["text"].endswith(gid) for i in items):
            return items
    raise RuntimeError("enso_page_not_found")


def pack_refresh():
    if not enso_client.configured():
        raise RuntimeError("enso_not_configured")
    return PP.refresh(_pack_fetch_guesty, _pack_fetch_enso, _pack_persist)


PACK_REFRESH_HOURS = float(os.environ.get("PACK_REFRESH_HOURS", "24"))


def _pack_loop():
    """Boot: file -> Redis copy if newer. Then rebuild the live parts (Guesty + Enso) once a day. Answers never wait on this."""
    time.sleep(30)
    try:
        _pack_load_persisted()
    except Exception as e:
        _slog(evt="pack_load_failed", err=type(e).__name__)
    while True:
        try:
            built = PP.PACK.get("built_at") or ""
            age_h = (datetime.now(timezone.utc) - datetime.fromisoformat(built)).total_seconds() / 3600 if built else 1e9
            if age_h >= PACK_REFRESH_HOURS - 0.5:
                st = pack_refresh()
                _slog(evt="pack_refresh", ms=st.get("ms"), err=st.get("last_error"))
        except Exception as e:
            PP.STATUS["last_error"] = type(e).__name__
            _slog(evt="pack_refresh_failed", err=type(e).__name__)
        time.sleep(1800)


# Address rule (Brooks, Dec 15, 2026, pt902u): a street address is only for a caller verified by lookup_reservation (full_address).
# property_info answers unverified callers too, so its text is scrubbed of every property street address, unit number and zip.
HOME_AREA = {"cc106": "the Lake LBJ home in the Horseshoe Bay / Cottonwood Shores area", "cc114": "the Lake LBJ home in the Horseshoe Bay / Cottonwood Shores area",
             "enf": "the home in Old West Austin", "comal": "the home in East Austin", "gla": "the home in Carbondale, Colorado",
             "sea": "the San Luis Resort residence in Galveston", "v113": "the Breckenridge home", "v305": "the Breckenridge home",
             "mlk108": "the East Austin home near UT", "mlk109": "the East Austin home near UT", "mlk202": "the East Austin home near UT",
             "combo": "the two East Austin homes near UT"}
_CITY_RX = r"(?:Cottonwood\s+Shores|Horseshoe\s+Bay|Austin|Carbondale|Breckenridge|Galveston)"
_TAIL_RX = r"(?:,?\s*" + _CITY_RX + r")?(?:,?\s*(?:TX|Texas|CO|Colorado)\b)?(?:,?\s*\d{5}(?:-\d{4})?\b)?(?:,\s*(?:USA|United\s+States))?"
_ADDR_SCRUB = [
    re.compile(r"\b(?:106|114)\s+Captains?\s+C(?:ove|v)\b\.?" + _TAIL_RX, re.I),
    re.compile(r"\b4900\s+(?:(?:RM|FM|RR)\s*-?\s*2147|Ranch[- ]to[- ]Market\s+(?:Road|Rd)\.?\s*2147)(?:\s*\((?:FM|RM|RR)\s*2147\))?" + _TAIL_RX, re.I),
    re.compile(r"\b2312\s+Enfield(?:\s+(?:Road|Rd)\b\.?)?(?:,?\s+Unit\s+1\b)?" + _TAIL_RX, re.I),
    re.compile(r"\b1193\s+Comal(?:\s+(?:Street|St)\b\.?)?" + _TAIL_RX, re.I),
    re.compile(r"\b10\s+Glassier(?:\s+(?:Lane|Ln)\b\.?)?" + _TAIL_RX, re.I),
    re.compile(r"\b5220\s+Seawall(?:\s+(?:Boulevard|Blvd)\b\.?)?" + _TAIL_RX, re.I),
    re.compile(r"\b(?:113|305)\s+Village\s+Point(?:\s+(?:Drive|Dr)\b\.?)?" + _TAIL_RX, re.I),
    re.compile(r"\b1701\s+(?:East\s+|E\.?\s+)?(?:Martin\s+Luther\s+King(?:\s+(?:Jr|Junior)\b\.?)?|MLK)(?:\s+Jr\b\.?)?(?:\s+(?:Boulevard|Blvd)\b\.?)?"
               r"(?:,?\s+(?:unit|units)\s+\d{3}(?:\s+(?:and|&)\s+\d{3})?)?" + _TAIL_RX, re.I),
    re.compile(r"\(?\b(?:condo|unit|room)\s+1532\)?|\b(?:the\s+)?(?:unit\s+)?door\s+(?:is\s+)?labeled\s+1532(?:/33)?\b|\b1532(?:/33)?\b", re.I),
    re.compile(r"\b1701\s+(?:East|E\.?|MLK|Martin)\b[^,;)\n\"]{0,40}", re.I),          # truncated labels like "1701 East Marti"
    re.compile(r"\b(?:106|114)\s+Capt\w*(?:\s+C\w*)?|\b2312\s+Enf\w*|\b1193\s+Com\w*|\b10\s+Glassi\w*|\b5220\s+Sea\w*|\b(?:113|305)\s+Vill\w*(?:\s+Po\w*)?|\b4900\s+R\w*", re.I),
    re.compile(r"\b(?:7870[23]|78721|78657|81623|80424|77551)\b"),
]
ADDRESS_RULE_UNVERIFIED = ("The caller is NOT verified. Never say a street address, a house number with its street, a unit number or a zip code, and never "
                           "confirm or correct an address the caller guesses. Give only the town or area. If they need the address, verify them with "
                           "lookup_reservation first; its full_address is the only source of the address.")


def scrub_addresses(o):
    """Remove property street addresses (any depth) from a tool result meant for an unverified caller."""
    if isinstance(o, str):
        for rx in _ADDR_SCRUB:
            o = rx.sub("[address withheld until the guest is verified]", o)
        return o
    if isinstance(o, list):
        return [scrub_addresses(x) for x in o]
    if isinstance(o, dict):
        return {k: scrub_addresses(v) for k, v in o.items()}
    return o


def _home_key(rsv, said=None):
    return PP.resolve_home(said or "", (rsv or {}).get("listing_id")) or PP.resolve_home((rsv or {}).get("nickname") or "")


def property_info(call_id, args):
    """Answers about a home from the compiled pack: sleeping arrangements, bathrooms, TVs, kitchen, parking, pool, laundry, rules, upgrades and prices. Memory only."""
    rsv = (CALLS.get(call_id) or {}).get("reservation")
    said = (args.get("property") or "").strip()
    key = PP.resolve_home(said) if said else None
    if not key and rsv:
        key = _home_key(rsv)
    if not key:
        return {"found": False, "reason": "which_home", "say": "Ask which home they mean (the house number and street, or the unit), then call property_info again."}
    topic = (args.get("topic") or args.get("question") or "").strip()
    out = PP.query(key, topic)
    lid = PP.HOMES[key]["ids"][0]
    out["home"] = spoken_address(lid, None) or key
    h = PP.PACK["homes"].get(key) or {}
    if "pool" in (out.get("topics") or []) or "pool" in topic.lower() or "hot tub" in topic.lower():
        out["has_pool"], out["has_hot_tub"] = h.get("has_pool"), h.get("has_hot_tub")
        if not h.get("has_pool") and not h.get("has_hot_tub"):
            out["say"] = "This home has no pool or hot tub. Say so plainly; don't suggest one."
    if out.get("documented") is False and dallas_memory.enabled():
        mem = dallas_memory.search(f"{key} {topic}")
        if mem:
            out["dallas_memory"] = mem; out["documented"] = True
    out["rules"] = ("Answer from `facts` in plain words, a few sentences, and say 'from the photos' for items marked from photos. Never read a code, password or Wi-Fi detail. "
                    "If `documented` is false, say you don't have that detail and offer to take a message; do not guess.")
    if not rsv:          # unverified caller: town or area only, never a street address
        out = scrub_addresses(out)
        out["home"] = HOME_AREA.get(key, "the home")
        out["address_rule"] = ADDRESS_RULE_UNVERIFIED
    return out


def _nights(rsv):
    a = datetime.strptime(rsv["check_in"][:10], "%Y-%m-%d"); b = datetime.strptime(rsv["check_out"][:10], "%Y-%m-%d")
    return max(1, (b - a).days)


def _guest_contact(rsv):
    """Phone/email on the reservation, for texting or emailing a link. Never returned to the model."""
    rows = _g_rows(f"/v1/reservations/{rsv['id']}?fields=guest.phone%20guest.email%20guest.fullName")
    g = (rows[0].get("guest") if rows else {}) or {}
    return g.get("phone") or rsv.get("phone"), g.get("email"), g.get("fullName")


def send_guest_message(rsv, method, subject, body):
    """Send a text or email through the reservation's Guesty conversation. Returns True if Guesty accepted it. Never called unless a feature flag is on."""
    f = q([{"field": "reservation._id", "operator": "$eq", "value": rsv["id"]}])
    convs = guesty("GET", f"/v1/communication/conversations?limit=1&filters={f}").get("data", {}).get("conversations", [])
    if not convs:
        return False
    mod = {"type": "email"} if method == "email" else {"type": "sms"}
    payload = {"module": mod, "body": body}
    if method == "email":
        payload["subject"] = subject
    r = guesty("POST", f"/v1/communication/conversations/{convs[0]['_id']}/send-message", payload)
    return r.get("status") in (200, 201) or "_id" in json.dumps(r)[:400]


# ---- Stripe (plain HTTPS, no SDK) ----
STRIPE_API = "https://api.stripe.com/v1"
LINKS = {}      # (reservation id, kind, time) -> {"url", "at"}; stops duplicate links inside 24 h


def stripe_configured():
    return bool(os.environ.get("STRIPE_SECRET_KEY"))


def _stripe_post(path, fields):
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(STRIPE_API + path, data=data, method="POST", headers={"Authorization": "Bearer " + os.environ["STRIPE_SECRET_KEY"], "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read() or b"{}")


def stripe_payment_link(name, amount_usd, meta):
    """Create a one-time Stripe Payment Link. meta is copied onto the Checkout Session and the payment so the webhook can act on it."""
    f = {"line_items[0][price_data][currency]": "usd", "line_items[0][price_data][unit_amount]": str(int(round(amount_usd * 100))),
         "line_items[0][price_data][product_data][name]": name, "line_items[0][quantity]": "1", "restrictions[completed_sessions][limit]": "1"}
    for k, v in meta.items():
        f[f"metadata[{k}]"] = str(v)[:480]
        f[f"payment_intent_data[metadata][{k}]"] = str(v)[:480]
    r = _stripe_post("/payment_links", f)
    return r.get("url"), r.get("id")


def _hhmm_label(t):
    h, m = (int(x) for x in t.split(":"))
    return f"{(h % 12) or 12}{'' if m == 0 else ':%02d' % m} {'AM' if h < 12 else 'PM'}"


def _within_30_min(rsv, kind, hhmm):
    day = rsv["check_in"][:10] if kind == "early_checkin" else rsv["check_out"][:10]
    y, m, d = (int(x) for x in day.split("-")); hh, mm = (int(x) for x in hhmm.split(":"))
    delta = (datetime(y, m, d, hh, mm, tzinfo=TZ) - datetime.now(TZ)).total_seconds() / 60
    return -60 <= delta <= 30


def create_payment_link(call_id, args):
    """Phone tool: text or email a Stripe payment link for an early check-in or late checkout at the home's tier price. Gated by STRIPE_UPSELL_LINKS_ENABLED."""
    kind = (args.get("kind") or "").strip()
    if kind not in KIND_WORDS:
        return {"ok": False, "reason": "unknown_kind", "allowed": list(KIND_WORDS)}
    st = CALLS.get(call_id) or {}
    rsv = st.get("reservation")
    if not rsv:
        return {"ok": False, "reason": "not_verified_in_this_call"}
    if rsv["strength"] != "strong":
        return {"ok": False, "reason": "needs_stronger_verification", "say": "For that I need the confirmation code, or you calling from the phone number on the reservation. Ask for one, then look up again."}
    if rsv.get("status") not in ("confirmed", "checked_in"):
        return {"ok": False, "reason": "reservation_not_active"}
    return upsell_link(rsv, kind, (args.get("time") or "").strip(), (args.get("method") or "sms").strip().lower(), "phone")


def _norm_time(t):
    t = (t or "").strip().lower().replace(" ", "")
    m = re.match(r"^(\d{1,2})(?::?(\d{2}))?(am|pm)?$", t)
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3)
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    return f"{h:02d}:{mi:02d}" if 0 <= h < 24 else None


def upsell_link(rsv, kind, time_text, method, source):
    words = KIND_WORDS[kind]
    key = _home_key(rsv)
    hhmm = _norm_time(time_text)
    out = {"ok": True, "kind": kind, "sent": False, "flagged": False}
    if manual_only(rsv):
        flag_for_team(kind, rsv, f"{words} link requested on 106/114 Captains Cove; no payment link sent; needs Brooks and management ({source})", urgent=True)
        out.update(flagged=True, urgent=True, reason="captains_cove_manual", say=URGENT_SAY)
        return out
    tiers = (PP.TIERS.get(key) or {}).get("early" if kind == "early_checkin" else "late")
    if not tiers:
        flag_for_team(kind, rsv, f"{words} link requested but no price tiers on file for this home ({source})")
        out.update(flagged=True, reason="no_price_tiers", say="I don't have a price for that at this home. I've flagged it, and the team will send the options.")
        return out
    if not hhmm or hhmm not in tiers:
        out.update(ok=False, reason="pick_a_listed_time", options={_hhmm_label(t): f"${p}" for t, p in tiers.items()},
                   say="Offer only these times and prices, and ask which they want. Don't invent a time or a price.")
        return out
    std_in = "16:00"
    if kind == "early_checkin" and hhmm >= std_in:
        out.update(ok=False, reason="not_earlier_than_standard", say="That isn't earlier than the standard 4 PM check-in. Offer one of the listed earlier times.")
        return out
    if kind == "late_checkout" and hhmm <= "10:00":
        out.update(ok=False, reason="not_later_than_standard", say="That isn't later than the standard 10 AM checkout. Offer one of the listed later times.")
        return out
    try:
        conflict = turnover_conflict(rsv, kind)
    except Exception:
        conflict = None
    if conflict is None or conflict:
        flag_for_team(kind, rsv, f"{words} link: " + ("could not check the same-day turnover" if conflict is None else "another stay turns over the same day at this home (MLK units included)") + f"; no link sent ({source})")
        out.update(flagged=True, reason="back_to_back" if conflict else "turnover_check_failed", say=FLAGGED_SAY)
        return out
    price = tiers[hhmm]
    out.update(time=hhmm, time_label=_hhmm_label(hhmm), price=price)
    if method not in ("sms", "email"):
        method = "sms"
    if os.environ.get("STRIPE_UPSELL_LINKS_ENABLED", "0") != "1" or not stripe_configured():
        flag_for_team(kind, rsv, f"{words} {_hhmm_label(hhmm)} ${price}: payment link ready to send by {method}; auto-send is OFF ({'no Stripe key' if not stripe_configured() else 'flag off'}); send by hand ({source})", ev="upsell_link_pending")
        out.update(flagged=True, reason="links_off", say=f"Tell the guest the {words} at {_hhmm_label(hhmm)} is ${price}, and that you'll have the payment link sent shortly. Don't say it was sent.")
        return out
    dup = LINKS.get((rsv["id"], kind, hhmm))
    if dup and time.time() - dup["at"] < 86400:
        url = dup["url"]
    else:
        try:
            url, pid = stripe_payment_link(f"{words.title()} at {_hhmm_label(hhmm)}", price,
                                           {"type": kind, "reservation_id": rsv["id"], "new_time": hhmm, "listing_id": rsv.get("listing_id") or "", "code_tail": str(rsv.get("code"))[-4:]})
        except Exception as e:
            flag_for_team(kind, rsv, f"Stripe link creation failed ({type(e).__name__})", ev="approval_error")
            out.update(flagged=True, reason="stripe_error", say=FLAGGED_SAY)
            return out
        LINKS[(rsv["id"], kind, hhmm)] = {"url": url, "at": time.time()}
    phone, email, _name = _guest_contact(rsv)
    if method == "email" and not email:
        method = "sms"
    body = f"Black Opal Home Charters: pay here for your {words} at {_hhmm_label(hhmm)} (${price}). Once it's paid we'll update your time. {url}"
    ok = False
    try:
        ok = send_guest_message(rsv, method, f"Your {words} at {_hhmm_label(hhmm)}", body)
    except Exception:
        ok = False
    flag_for_team(kind, rsv, f"{words} {_hhmm_label(hhmm)} ${price}: Stripe payment link {'sent by ' + method if ok else 'created but NOT sent'} ({source})", ev="upsell_link_sent" if ok else "approval_error")
    out.update(sent=bool(ok), method=method, flagged=not ok)
    out["say"] = (f"I've {'texted' if method == 'sms' else 'emailed'} the payment link to the {'number' if method == 'sms' else 'email'} on the reservation. Once it's paid, I'll update your {words} time to {_hhmm_label(hhmm)}. "
                  if ok else "I couldn't send it just now; I've flagged it so the team sends it right away. ")
    if ok and _within_30_min(rsv, kind, hhmm):
        out["say"] += "Because that time is close, mention the new code can take up to 15 minutes to update."
    return out


def verify_stripe_signature(raw, header, secret, tolerance=300, now=None):
    """Stripe-Signature: t=timestamp,v1=hex hmac-sha256(secret, f'{t}.{payload}'). Constant-time compare, timestamp tolerance."""
    try:
        parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
        t = int(parts["t"])
        sigs = [p.split("=", 1)[1] for p in header.split(",") if p.startswith("v1=")]
    except Exception:
        return False
    if abs((now or time.time()) - t) > tolerance:
        return False
    exp = hmac.new(secret.encode(), f"{t}.".encode() + raw, "sha256").hexdigest()
    return any(hmac.compare_digest(exp, s) for s in sigs)


def apply_paid_upsell(session):
    """checkout.session.completed for one of our links. Early check-in / late checkout: (flag-gated) set the planned arrival/departure time on the Guesty reservation.
    Pool heat: tell Brooks to start heating the morning of arrival. Every payment lands in the Command Center with what Brooks must do."""
    meta = session.get("metadata") or {}
    kind, rid, new_time = meta.get("type"), meta.get("reservation_id"), meta.get("new_time")
    if kind not in KIND_WORDS and kind != "pool_heat" or not rid:
        return {"handled": False, "reason": "not_an_upsell_session"}
    if kind in KIND_WORDS and not re.match(r"^\d{2}:\d{2}$", new_time or ""):
        return {"handled": False, "reason": "bad_time"}
    if session.get("payment_status") not in ("paid", "no_payment_required"):
        return {"handled": False, "reason": "not_paid"}
    if not events.seen_new(f"stripe:{session.get('id')}"):
        return {"handled": True, "duplicate": True}
    rows = _g_rows(f"/v1/reservations/{rid}?fields={RES_FIELDS_Q}")
    r = rows[0] if rows else {}
    rsv = {"id": rid, "code": r.get("confirmationCode") or "", "nickname": (r.get("listing") or {}).get("nickname"), "listing_id": r.get("listingId"),
           "check_in": r.get("checkInDateLocalized") or "", "check_out": r.get("checkOutDateLocalized") or "", "strength": "strong", "status": r.get("status")}
    home = spoken_address(rsv.get("listing_id"), rsv.get("nickname")) or rsv.get("nickname") or "the home"
    amt = (session.get("amount_total") or 0) / 100
    if kind == "pool_heat":
        flag_for_team("pool_heat", rsv, f"PAID ${amt:.2f}, {meta.get('days')} days: BROOKS, start pool heat the morning of {rsv['check_in']} at {home} (controller writes are off; do it by hand or have the pool person do it)", urgent=True, ev="upsell_paid")
        sent = False
        if os.environ.get("POOL_HEAT_LINK_ENABLED", "0") == "1":
            try:
                key = PP.ID_TO_KEY.get(rsv.get("listing_id") or "")
                m1, m2 = pool_heat_messages(key, home, meta.get("days"), amt, paid=True)
                sent = send_guest_message(rsv, "sms", "Pool heating paid", m1) and send_guest_message(rsv, "sms", "Pool heating tips", m2)
            except Exception:
                sent = False
        return {"handled": True, "confirmation_sent": bool(sent)}
    words = KIND_WORDS[kind]
    field = "plannedArrival" if kind == "early_checkin" else "plannedDeparture"
    # Enso check-in/out times follow a Guesty plannedArrival/plannedDeparture change on their own (verified on HA-OkFT36z).
    # The August/Seam lock window does not: PMS resync and PATCH /bookings both left lock_codes.0.start unchanged (status stayed unset).
    if kind == "early_checkin":
        hh, mm = (int(x) for x in new_time.split(":"))
        start = f"{(hh-2)%24:02d}:{mm:02d}"
        todo = (f"BROOKS: tell the cleaners the new time and make sure the home is ready. "
                f"Also update the lock code window by hand (it does not follow the Guesty/Enso time change): start should be {_hhmm_label(start)} (2 hours before the new check-in), end stays 2 hours after checkout.")
    else:
        hh, mm = (int(x) for x in new_time.split(":"))
        end = f"{(hh+2)%24:02d}:{mm:02d}"
        todo = (f"BROOKS: tell the cleaners the new checkout time. "
                f"Also update the lock code window by hand (it does not follow the Guesty/Enso time change): end should be {_hhmm_label(end)} (2 hours after the new checkout).")
    if os.environ.get("GUESTY_TIME_UPDATE_ENABLED", "0") != "1":
        flag_for_team(kind, rsv, f"PAID ${amt:.2f} for {words} at {_hhmm_label(new_time)} at {home}; Guesty time update is OFF: set {field} to {new_time} by hand. {todo}", urgent=True, ev="upsell_paid")
        return {"handled": True, "updated": False, "reason": "guesty_update_off"}
    try:
        guesty("PUT", f"/v1/reservations/{rid}", {field: new_time})
        back = _g_rows(f"/v1/reservations/{rid}?fields={field}")
        ok = bool(back) and str(back[0].get(field, "")).startswith(new_time)
    except Exception as e:
        flag_for_team(kind, rsv, f"PAID ${amt:.2f} for {words} at {_hhmm_label(new_time)} at {home} but the Guesty update FAILED ({type(e).__name__}): set {field} to {new_time} by hand NOW. {todo}", urgent=True, ev="approval_error")
        return {"handled": True, "updated": False, "reason": "guesty_error"}
    if ok:
        flag_for_team(kind, rsv, f"PAID ${amt:.2f} for {words} at {_hhmm_label(new_time)} at {home}; Guesty {field} set to {new_time} (read back OK). {todo}", urgent=True, ev="upsell_paid")
    else:
        flag_for_team(kind, rsv, f"PAID ${amt:.2f} for {words} at {_hhmm_label(new_time)} at {home}; Guesty did not read back {field}={new_time}: check and set by hand. {todo}", urgent=True, ev="approval_error")
    return {"handled": True, "updated": ok}


# ---- pool heat ----
def pool_heat_messages(key, home, days, price, url=None, paid=False):
    """Two texts: the link (or the paid confirmation) and the pool-care instructions. No codes. Instructions come from Enso's Pool / Hot Tub guidebook pages when the home has them."""
    app = PP.POOL_APP.get(key)
    first = (f"Black Opal Home Charters: thank you, your pool heating at {home} is paid. We'll start heating the morning of your arrival so it's at or near temperature."
             if paid else f"Black Opal Home Charters: pay here for {days} days of pool heating at {home} (${price}): {url} Once it's paid, we start heating the morning of your arrival so it's at or near temperature.")
    instr = PP.pool_instructions(key, 700)
    second = ("Pool heat tips: " + (f"Download the {app} app to see and control the pool and spa. " if app else "")
              + (instr + " " if instr else "Your Boarding Pass guidebook has the pool and spa instructions for this home. ")
              + "There is one heater: if you switch to the hot tub/spa, switch back to pool heat when you're finished or the pool will get cold (it doesn't switch back by itself). "
              "We heat the pool to 88 F. Please don't set it higher: it costs more and extra charges apply. The hot tub can go up to 104 F.")
    return first, second


def pool_heat(call_id, args):
    """Phone tool for the pool question. action 'offer' (default): returns the exact script when the home has a pool; 'send_link': sends a Stripe payment link for the home's pool-heat price."""
    st = CALLS.get(call_id) or {}
    rsv = st.get("reservation")
    said = (args.get("property") or "").strip()
    key = PP.resolve_home(said) if said else (_home_key(rsv) if rsv else None)
    if not key:
        return {"ok": False, "reason": "which_home", "say": "Ask which home they mean first."}
    h = PP.PACK["homes"].get(key) or {}
    if not h.get("has_pool"):
        return {"ok": True, "applicable": False, "has_hot_tub": h.get("has_hot_tub"),
                "say": ("This home has no pool, so don't mention one or any pool heating." + (" If they ask about the hot tub, say it's heated and included." if h.get("has_hot_tub") else " Don't mention a pool or hot tub."))}
    action = (args.get("action") or "offer").strip()
    heat = PP.POOL_HEAT.get(key)
    if action != "send_link":
        note = ("$450 covers up to three days of heating, then $150 for each extra day. Quote it only if they ask." if heat and "per_day" in heat else
                "$150 covers up to three days of heating; longer stays are priced by the team. Quote it only if they ask." if heat else "No price is on file for this home: don't quote one.")
        return {"ok": True, "applicable": True, "has_hot_tub": h.get("has_hot_tub"), "say_exactly": PP.POOL_SCRIPT, "then_ask": "Would you like the pool heated?", "price_note": note,
                "if_yes": "Call pool_heat again with action send_link and ask whether they want it by text or email."}
    if not rsv:
        return {"ok": False, "reason": "not_verified_in_this_call"}
    if rsv["strength"] != "strong":
        return {"ok": False, "reason": "needs_stronger_verification", "say": "For that I need the confirmation code, or you calling from the phone number on the reservation."}
    method = (args.get("method") or "sms").strip().lower()
    out = {"ok": True, "sent": False, "flagged": False}
    home = spoken_address(rsv.get("listing_id"), rsv.get("nickname")) or "your home"
    try:
        hours_to_checkin = (datetime.strptime(rsv["check_in"][:10] + " 16:00", "%Y-%m-%d %H:%M").replace(tzinfo=TZ) - datetime.now(TZ)).total_seconds() / 3600
    except Exception:
        hours_to_checkin = 999
    days = max(1, int(args.get("days") or _nights(rsv)))
    price, needs_team = PP.pool_heat_price(key, days)
    if needs_team or hours_to_checkin < 24:
        why = "no pool-heat price on file for this stay length" if needs_team else "arrival is inside 24 hours; pool heat needs more than a day"
        flag_for_team("pool_heat", rsv, f"pool heat requested at {home}, {days} days: {why}; team to follow up", ev="flag")
        out.update(flagged=True, reason="needs_team", say="I'll have our team send you the pool heat details and the payment link shortly.")
        return out
    out.update(days=days, price=price)
    if os.environ.get("POOL_HEAT_LINK_ENABLED", "0") != "1" or not stripe_configured():
        flag_for_team("pool_heat", rsv, f"pool heat {days} days ${price} at {home}: payment link ready to send by {method}; auto-send is OFF ({'no Stripe key on the server' if not stripe_configured() else 'flag off'}); send by hand", ev="upsell_link_pending", urgent=True)
        out.update(flagged=True, reason="links_off", say=f"Tell them the pool heat for {days} days is ${price}, and that you'll have the payment link sent shortly. Don't say it was sent.")
        return out
    try:
        url, _pid = stripe_payment_link(f"Pool heating, {days} days", price, {"type": "pool_heat", "reservation_id": rsv["id"], "days": days, "listing_id": rsv.get("listing_id") or "", "code_tail": str(rsv.get("code"))[-4:]})
        phone, email, _ = _guest_contact(rsv)
        if method == "email" and not email:
            method = "sms"
        m1, m2 = pool_heat_messages(key, home, days, price, url)
        ok = send_guest_message(rsv, method, "Pool heating payment link", m1)
        if ok:
            send_guest_message(rsv, method, "Pool heating tips", m2)
    except Exception as e:
        flag_for_team("pool_heat", rsv, f"pool heat link failed ({type(e).__name__})", ev="approval_error", urgent=True)
        out.update(flagged=True, reason="stripe_error", say="I couldn't send it just now; I've flagged it so the team sends it right away.")
        return out
    flag_for_team("pool_heat", rsv, f"pool heat {days} days ${price} at {home}: payment link {'sent by ' + method if ok else 'created but NOT sent'}", ev="upsell_link_sent" if ok else "approval_error")
    out.update(sent=bool(ok), method=method, say=(f"I've {'texted' if method == 'sms' else 'emailed'} the payment link and the pool tips. Once it's paid we start heating the morning of arrival." if ok else "I couldn't send it; the team will."))
    return out


ADV_TOOLS = {"property_info": property_info, "pool_heat": pool_heat, "create_payment_link": create_payment_link, "checkin_help": checkin_help, "request_upgrade_approval": request_upgrade_approval, "request_early_checkin_approval": request_early_checkin_approval,
             "check_guest_link": check_guest_link, "guide_checkin_steps": guide_checkin_steps, "get_pending_requests": get_pending_requests,
             "approve_request": approve_request, "diagnose_door_code": diagnose_door_code, "remote_unlock": remote_unlock, "send_backup_code": send_backup_code}



def redact_learning(text):
    """Strip phones, emails, URLs and code-like digit runs before a transcript is stored for learning."""
    t = text or ""
    t = re.sub(r"https?://\S+", "[link]", t)
    t = re.sub(r"[\w.+-]+@[\w-]+\.[\w.-]+", "[email]", t)
    t = re.sub(
        r"(?i)\b(code|passcode|password|pass word|pin|combination|wi-?fi(?: password)?|network)\b[^.\n]{0,40}?\b([A-Za-z0-9#*!@-]{3,})",
        r"\1 [redacted]",
        t,
    )
    t = re.sub(r"\+?\d[\d\-\s().]{6,}\d", "[number]", t)
    t = re.sub(r"\S*\d{3,}\S*", "[number]", t)
    return t


def _caller_last4(number):
    d = re.sub(r"\D", "", number or "")
    return d[-4:] if len(d) >= 4 else ""


def transcript_of(msg):
    art = msg.get("artifact") or {}
    t = art.get("transcript") or msg.get("transcript") or ""
    if isinstance(t, str) and t.strip():
        return t
    parts = []
    for m in list(art.get("messages") or []) + list(msg.get("messages") or []):
        role = m.get("role") or m.get("type") or ""
        content = m.get("content") or m.get("message") or ""
        if isinstance(content, list):
            bits = []
            for x in content:
                if isinstance(x, dict):
                    bits.append(str(x.get("text") or x.get("content") or ""))
                else:
                    bits.append(str(x))
            content = " ".join(bits)
        if str(content).strip():
            parts.append(f"{role}: {content}".strip())
    return "\n".join(parts)


def _tool_names_in(msg):
    names = []
    art = msg.get("artifact") or {}
    blobs = list(art.get("messages") or []) + list(msg.get("messages") or []) + list(art.get("toolCalls") or [])
    for m in blobs:
        if not isinstance(m, dict):
            continue
        for tc in m.get("toolCalls") or m.get("tool_calls") or m.get("toolCallList") or []:
            n = ((tc.get("function") or {}).get("name")) or tc.get("name")
            if n:
                names.append(n)
        n = ((m.get("function") or {}).get("name")) or m.get("name")
        if n:
            names.append(n)
    return names


def forwarded_to_answerpoint(msg, transcript=""):
    if "transfer_to_answerpoint" in _tool_names_in(msg):
        return True
    summary = ((msg.get("analysis") or {}).get("summary") or "")
    blob = " ".join([transcript or "", summary, msg.get("endedReason") or ""]).lower().replace(" ", "_")
    if "forwarded_to_answerpoint" in blob:
        return True
    art = msg.get("artifact") or {}
    raw = json.dumps({"messages": art.get("messages"), "toolCalls": art.get("toolCalls")}, default=str).lower()
    return "transfer_to_answerpoint" in raw


_CUTS = (
    re.compile(r"(?i)i'm going to escalate your call now"),
    re.compile(r"(?i)let me connect you to our answering service"),
    re.compile(r"(?i)i couldn't reach brooks just now\.\s*let me connect you"),
)


def pre_transfer_transcript(transcript):
    """Keep the transcript up to the line that hands the caller to the answering service."""
    if not transcript:
        return ""
    ends = []
    for rx in _CUTS:
        m = rx.search(transcript)
        if not m:
            continue
        nl = transcript.find("\n", m.end())
        if nl >= 0:
            ends.append(nl)
            continue
        stop = re.search(r"[.!?]", transcript[m.end():])
        ends.append(m.end() + (stop.end() if stop else 0))
    if not ends:
        return transcript
    return transcript[: min(ends)].rstrip()


def persist_learning(rec):
    """Best-effort encrypted Upstash write so the record survives a free-plan restart. Never throws.
    Also writes a short redacted call note to Dallas Mem0 when DALLAS_MEM0_KEY is set (off otherwise)."""
    try:
        threading.Thread(target=dallas_memory.call_note, args=(dict(rec),), daemon=True).start()
    except Exception:
        pass
    if not feed_store.external_ready():
        return False
    try:
        cid = re.sub(r"[^A-Za-z0-9-]", "", rec.get("call_id") or "unknown") or "unknown"
        blob = feed_store._enc().encrypt(json.dumps(rec).encode()).decode()
        feed_store._redis(["SET", "call_learn:" + cid, blob, "EX", 45 * 86400])
        return True
    except Exception:
        return False


def build_eoc_record(msg, call_id, caller=""):
    transcript = transcript_of(msg)
    flagged = forwarded_to_answerpoint(msg, transcript)
    kept = pre_transfer_transcript(transcript) if flagged else transcript
    rec = {
        "at": datetime.now(timezone.utc).isoformat(),
        "call_id": call_id,
        "type": "end-of-call-report",
        "ended_reason": msg.get("endedReason"),
        "summary": (msg.get("analysis") or {}).get("summary"),
        "success": (msg.get("analysis") or {}).get("successEvaluation"),
        "forwarded_to_answerpoint": flagged,
        "pre_transfer_transcript": redact_learning(kept)[:20000],
        "caller_last4": _caller_last4(caller),
        "started_at": (msg.get("call") or {}).get("startedAt") or msg.get("startedAt"),
    }
    if flagged:
        rec["email_match_hint"] = (
            "AnswerPoint alert emails use subjects like 'AnswerPoint - URGENT' or 'AnswerPoint - INQUIRY'; "
            "match later by call time (America/Chicago) and caller last 4."
        )
    return rec



def _rsv_from_code(code):
    """Reservation dict (same shape as a verified call's) from a confirmation code, via a live Guesty query; None if not exactly one."""
    c = (code or "").strip()
    if len(c) < 6:
        return None
    rows = []
    for val in list(dict.fromkeys(RL.code_query_values(c) + [c]))[:6]:      # same spellings the phone lookup tries (Guesty's contains is picky about the HA- prefix)
        flt = [{"field": "confirmationCode", "operator": "$contains", "value": val}]
        rows = _g_rows(f"/v1/reservations?limit=5&fields={RES_FIELDS_Q}&filters={q(flt)}")
        rows = [r for r in rows if RL.skeleton(RL.canonical(r.get("confirmationCode") or "")) == RL.skeleton(RL.canonical(c))]
        if rows:
            break
    rows = [r for r in rows if RL.skeleton(RL.canonical(r.get("confirmationCode") or "")) == RL.skeleton(RL.canonical(c))]
    if len(rows) != 1:
        return None
    r = rows[0]
    return {"id": r["_id"], "code": r.get("confirmationCode"), "listing_id": r.get("listingId"), "nickname": (r.get("listing") or {}).get("nickname"),
            "check_in": r.get("checkInDateLocalized"), "check_out": r.get("checkOutDateLocalized"), "strength": "strong", "status": r.get("status"),
            "verified_by": ["admin"]}


def _enso_date(txt):
    for fmt in ("%b %d, %Y", "%Y-%m-%d"):
        try:
            return datetime.strptime((txt or "")[:12].strip().rstrip(","), fmt).date() if fmt == "%b %d, %Y" else datetime.strptime((txt or "")[:10], fmt).date()
        except ValueError:
            continue
    return None


def pending_requests_view(include_past=False):
    """Read-only list of pending Enso upgrade requests for stays that haven't ended (old stale cards are dropped unless include_past), each resolved through
    Guesty to the real home so 106/114 Captains Cove is recognised even though Enso shows marketing titles. No guest names or contacts."""
    items = enso_client.pending_list() if enso_client.configured() else []
    today = datetime.now(TZ).date()
    out = []
    for it in items:
        end = _enso_date(it.get("check_out"))
        if not include_past and end and end < today - timedelta(days=1):
            continue
        row = dict(it, stay_ended=bool(end and end < today))
        rsv = None
        if it.get("kind") in KIND_WORDS or include_past:
            try:
                rsv = _rsv_from_code(it.get("code"))
            except Exception:
                rsv = None
        row["resolved"] = bool(rsv)
        row["home"] = (rsv or {}).get("nickname")
        row["spoken_name"] = spoken_address((rsv or {}).get("listing_id"), (rsv or {}).get("nickname")) if rsv else None
        title = (it.get("property") or "")
        row["captains_cove"] = bool(rsv and manual_only(rsv)) or bool(re.search(r"captain", title, re.I))
        # a request we could not tie to a Guesty reservation is treated as possibly 106/114: urgent for a human, never auto-approved
        row["urgent"] = row["captains_cove"] and it.get("kind") in KIND_WORDS
        row["needs_manual_look"] = bool(it.get("kind") in KIND_WORDS and not rsv)
        out.append(row)
    return out


def _scan_pending_once():
    """Emit one persistent 'request_new' event per newly seen pending early check-in / late checkout / other request. Urgent for 106/114."""
    n = 0
    for it in pending_requests_view():
        if it.get("kind") not in KIND_WORDS:
            continue
        key = f"{it['code']}|{it['kind']}|{it['label']}"
        if events.seen_new(key):
            n += 1
            label = KIND_WORDS.get(it["kind"], "upgrade request")
            urgent = bool(it["urgent"])
            home = it.get("spoken_name") or it.get("home") or it.get("property")
            text = f"{'URGENT ' if urgent else ''}NEW ENSO REQUEST {label}: {home} res ...{str(it['code'])[-4:]} check-in {it['check_in']} check-out {it['check_out']} ({it['label']})" + (" [could not match to Guesty: check by hand]" if it.get("needs_manual_look") else "")
            events.emit("request_new", text, urgent, {"kind": it["kind"], "property": home, "code_tail": str(it["code"])[-4:],
                                                       "check_in": it["check_in"], "check_out": it["check_out"], "label": it["label"]})
            _slog(evt="request_new", kind=it["kind"], urgent=urgent, prop=it["property"], res=str(it["code"])[-4:])
    return n


PENDING_SCAN_SECONDS = int(os.environ.get("PENDING_SCAN_SECONDS", "300"))


def _pending_loop():
    time.sleep(20)
    while True:
        try:
            if enso_client.configured() and not enso_client.KILLED["on"]:
                _scan_pending_once()
        except Exception as e:
            _slog(evt="pending_scan_failed", err=type(e).__name__, code=getattr(e, "code", ""))
        time.sleep(PENDING_SCAN_SECONDS)



class H(BaseHTTPRequestHandler):
    def log_message(self, *a):  # keep stdout clean of PII
        pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json"); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def _enso_feed(self):
        """Backup data source: Enso workflow (webhook action) posts the booking-confirmed record here. Secret header X-Feed-Secret = env ENSO_FEED_SECRET."""
        sec = os.environ.get("ENSO_FEED_SECRET", "")
        if not sec or not hmac.compare_digest(self.headers.get("X-Feed-Secret", ""), sec):
            return self._send(401, {"error": "unauthorized"})
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n <= 0 or n > feed_store.MAX_BODY:
            return self._send(413 if n > 0 else 400, {"error": "bad_size"})
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
        except ValueError:
            return self._send(400, {"error": "bad_json"})
        rec, dropped = feed_store.sanitize(body)
        if not rec:
            return self._send(422, {"error": "no_reservation_id"})
        res = feed_store.put(rec)
        with LOCK, open(LOG, "a") as f:   # NEVER the body or values: key names that were dropped, counts, last 4 of the booking id
            f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "type": "enso_feed", "reservation_last4": rec["reservation_id"][-4:],
                                "fields_stored": len(rec), "dropped_keys": dropped[:20], "persisted": res["persisted"]}) + "\n")
        return self._send(200, {"ok": True, "stored": len(rec), "dropped": len(dropped), "persisted": res["persisted"]})

    def _admin_enrich(self):
        """Read-only Enso lookups to fill Wi-Fi + boarding-pass link on stored feed records. Header X-Admin-Secret.
        Body: {"mode":"probe"|"enrich","items":[{"code":..., "nickname":..., "address":..., "listing_id":...}]}. Returns counts/shapes only, never values."""
        adm = os.environ.get("ADMIN_SECRET", "")
        if not adm or not hmac.compare_digest(self.headers.get("X-Admin-Secret", ""), adm):
            return self._send(401, {"error": "unauthorized"})
        n = int(self.headers.get("Content-Length", 0) or 0)
        try:
            body = json.loads(self.rfile.read(n) or b"{}") if 0 < n <= 64 * 1024 else {}
        except ValueError:
            return self._send(400, {"error": "bad_json"})
        if not enso_client.configured():
            return self._send(200, {"ok": False, "error": "enso_not_configured"})
        items = [i for i in (body.get("items") or []) if isinstance(i, dict) and i.get("code")][:8]
        mode = body.get("mode", "enrich")
        out = []
        for it in items:
            code = str(it["code"]).strip()
            res = {"i": body.get("tag", "") , "rows": 0, "link": False, "wifi": False, "stored": False}
            try:
                rows = enso_client.guest_rows_for(code)
                res["rows"] = len(rows)
                row = rows[0] if rows else None
                gid = (row or {}).get("guest_id") or (row or {}).get("id")
                elid = (row or {}).get("booking_listing")
                detail, lcont = None, None
                if gid:
                    try:
                        detail = enso_client._get(f"/guests/{urllib.parse.quote(str(gid))}")
                    except enso_client.EnsoError as e:
                        res["detail_err"] = e.code
                if elid:
                    try:
                        lcont = enso_client._get("/listings/content", {"listing_id": elid})
                    except enso_client.EnsoError as e:
                        res["listing_err"] = e.code
                if mode == "probe":
                    res["row_shape"] = enso_client.shape_paths(row) if row else []
                    res["detail_shape"] = enso_client.shape_paths(detail, 120) if detail else []
                    res["listing_shape"] = [x for x in enso_client.shape_paths(lcont, 400) if re.search(r"wifi|policy", x)] if lcont else []
                link = None
                for src in (row, detail):
                    link = link or (enso_client.find_pass_link(src) if src else None)
                hint = str(it.get("link_hint") or "")
                if not link and re.match(r"^https://[A-Za-z0-9.-]*ensoconnect\.com/", hint):
                    link = hint
                    res["link_from_hint"] = True
                w = enso_client.wifi_in(lcont) if lcont else None
                res["link"], res["wifi"] = bool(link), bool(w)
                if mode == "enrich" and (link or w):
                    rec = feed_store.get(code)
                    if rec is not None:
                        if link and re.match(r"^https://[A-Za-z0-9.-]*ensoconnect\.com/", link):
                            rec["arrival_url"] = link
                        if w:
                            rec["wifi_name"] = str(w["ssid"])[:500]
                            if w.get("password"):
                                rec["wifi_password"] = str(w["password"])[:500]
                        feed_store.put(rec)
                        res["stored"] = True
            except enso_client.EnsoError as e:
                res["error"] = e.code
            except Exception as e:
                res["error"] = type(e).__name__
            out.append(res)
        with LOCK, open(LOG, "a") as f:
            f.write(json.dumps({"at": datetime.now(timezone.utc).isoformat(), "type": "enso_enrich", "mode": mode, "n": len(out),
                                "links": sum(r["link"] for r in out), "wifi": sum(r["wifi"] for r in out)}) + "\n")
        return self._send(200, {"ok": True, "mode": mode, "results": out})

    def _html(self, code, page):
        b = page.encode()
        self.send_response(code); self.send_header("Content-Type", "text/html; charset=utf-8"); self.send_header("Content-Length", str(len(b)))
        self.send_header("Cache-Control", "no-store"); self.send_header("X-Robots-Tag", "noindex"); self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers(); self.wfile.write(b)

    def _grocery_form(self, method):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        n = int(self.headers.get("Content-Length", 0) or 0) if method == "POST" else 0
        if n > 64 * 1024:
            return self._html(413, "<h1>Too large</h1>")
        raw = self.rfile.read(n) if n > 0 else b""
        code, page = grocery.handle_form(method, (qs.get("r") or [""])[0], (qs.get("t") or [""])[0], raw, LOG)
        return self._html(code, page)

    def _admin_ok(self):
        adm = os.environ.get("ADMIN_SECRET", "")
        return bool(adm) and hmac.compare_digest(self.headers.get("X-Admin-Secret", ""), adm)

    def _admin_read(self, path):
        """Read-only admin endpoints (GET or POST, X-Admin-Secret): /admin/events?since=N, /admin/enso-pending, /admin/flags."""
        u = urllib.parse.urlparse(path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/admin/events":
            try:
                since = int((qs.get("since") or ["0"])[0])
            except ValueError:
                since = 0
            ev = events.since(since)
            return self._send(200, {"events": ev, "last_seq": ev[-1]["seq"] if ev else since, "store": events.status()})
        if u.path == "/admin/enso-pending":
            try:
                return self._send(200, {"pending": pending_requests_view(), "meta": dict(enso_client.LAST_META), "at": datetime.now(timezone.utc).isoformat()})
            except Exception as e:
                return self._send(200, {"error": type(e).__name__, "detail": getattr(e, "code", "")})
        if u.path == "/admin/flags":
            return self._send(200, {"flags": list(FLAGS)})
        if u.path == "/admin/enso-booking":
            try:
                return self._send(200, enso_client.booking_view((qs.get("code") or [""])[0]))
            except Exception as ex:
                return self._send(200, {"error": type(ex).__name__, "detail": getattr(ex, "code", "")})
        if u.path == "/admin/dallas":
            # Dallas Mem0 status, read-back search (?q=) and one test call-note write (?test=1). Admin only; never returns the key.
            if not dallas_memory.enabled():
                return self._send(200, {"enabled": False})
            q = (qs.get("q") or ["phone agent"])[0]
            out = {"enabled": True, "agent_id": dallas_memory.AGENT}
            if (qs.get("test") or [""])[0] == "1":
                stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                out["test_note_written"] = dallas_memory.call_note({"call_id": "test-" + stamp.replace(" ", "-").replace(":", ""), "started_at": stamp,
                    "property": "test", "ended_reason": "test", "summary": "Phone agent Dallas test call note, Dec 11 2026. Safe to ignore."})
            out["search"] = dallas_memory.search(q, 6)
            return self._send(200, out)
        if u.path == "/admin/pack-status":
            return self._send(200, {"status": {**PP.STATUS, "built_at": PP.PACK.get("built_at"), "source": PP.PACK.get("source")}, "coverage": PP.coverage()})
        if u.path == "/admin/pack-query":
            t0 = time.time()
            res = PP.query(PP.resolve_home((qs.get("home") or [""])[0]) or "", (qs.get("q") or [""])[0])
            res["ms"] = round((time.time() - t0) * 1000, 2)
            return self._send(200, res)
        if u.path == "/admin/enso-listing-content":
            try:
                pg = enso_client.listing_content_safe((qs.get("query") or [""])[0])
                return self._send(200, {"pages": pg, "meta": enso_client.LAST_META.get("listing_content")})
            except Exception as e:
                return self._send(200, {"error": type(e).__name__, "detail": getattr(e, "code", "")})
        return None

    def do_GET(self):
        if urllib.parse.urlparse(self.path).path == "/grocery-form":
            return self._grocery_form("GET")
        if urllib.parse.urlparse(self.path).path in ("/admin/events", "/admin/enso-pending", "/admin/flags", "/admin/enso-listing-content", "/admin/pack-status", "/admin/pack-query", "/admin/enso-booking", "/admin/dallas"):
            if not self._admin_ok():
                return self._send(401, {"error": "unauthorized"})
            return self._admin_read(self.path)
        self._send(200, {"ok": True, "send_enabled": SEND_ENABLED})

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path in ("/admin/events", "/admin/enso-pending", "/admin/enso-listing-content", "/admin/pack-status", "/admin/pack-query", "/admin/enso-booking", "/admin/dallas"):
            if not self._admin_ok():
                return self._send(401, {"error": "unauthorized"})
            return self._admin_read(self.path)
        if self.path == "/stripe-webhook":      # Stripe events (checkout.session.completed); the signature is the only auth
            n = int(self.headers.get("Content-Length", 0) or 0)
            raw = self.rfile.read(n) if 0 < n <= 200000 else b""
            sec = os.environ.get("STRIPE_WEBHOOK_SECRET", "")
            if not sec or not verify_stripe_signature(raw, self.headers.get("Stripe-Signature", ""), sec):
                return self._send(400, {"error": "bad_signature"})
            try:
                ev = json.loads(raw)
                res = apply_paid_upsell((ev.get("data") or {}).get("object") or {}) if ev.get("type") in ("checkout.session.completed", "checkout.session.async_payment_succeeded") else {"handled": False, "reason": "ignored_event"}
            except Exception as e:
                _slog(evt="stripe_webhook_error", err=type(e).__name__)
                return self._send(500, {"error": "processing_failed"})        # Stripe retries; the handler is idempotent
            return self._send(200, {"received": True, **res})
        if self.path == "/admin/pack-refresh":
            if not self._admin_ok():
                return self._send(401, {"error": "unauthorized"})
            threading.Thread(target=lambda: (pack_refresh() if enso_client.configured() else None), daemon=True).start()
            return self._send(200, {"started": True})
        if self.path == "/admin/time-sync-probe":    # supervised sync test: set plannedArrival/plannedDeparture on ONE allow-listed test reservation, read it back
            if not self._admin_ok():
                return self._send(401, {"error": "unauthorized"})
            n = int(self.headers.get("Content-Length", 0) or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if 0 < n <= 4096 else {}
            code = (body.get("code") or "").strip()
            allowed = [c.strip().upper() for c in os.environ.get("TIME_TEST_CODES", "HA-OkFT36z").split(",") if c.strip()]
            rsv = _rsv_from_code(code)
            if not rsv and body.get("id"):
                rows0 = _g_rows(f"/v1/reservations/{urllib.parse.quote(str(body['id']))}?fields={RES_FIELDS_Q}")
                if rows0 and (rows0[0].get("confirmationCode") or "").upper() in allowed:
                    code = rows0[0]["confirmationCode"]
                    rsv = {"id": rows0[0]["_id"], "code": code}
            if not rsv or code.upper() not in allowed:
                dbg = {}
                try:
                    raw = guesty("GET", f"/v1/reservations?limit=5&fields={RES_FIELDS_Q}&filters={q([{'field': 'confirmationCode', 'operator': '$contains', 'value': code}])}")
                    rows = raw.get("results") or []
                    dbg = {"rows": len(rows), "codes": [r.get("confirmationCode") for r in rows], "found": bool(rsv), "allowed": code.upper() in allowed, "keys": list(raw)[:6] if isinstance(raw, dict) else str(raw)[:100]}
                except Exception as ex:
                    dbg = {"err": type(ex).__name__, "detail": str(ex)[:300]}
                return self._send(200, {"ok": False, "reason": "not_an_allowed_test_reservation", "debug": dbg})
            field, tm = body.get("field"), body.get("time")
            fields = "plannedArrival%20plannedDeparture%20checkIn%20checkOut%20listing.defaultCheckInTime%20listing.defaultCheckOutTime"
            before = (_g_rows(f"/v1/reservations/{rsv['id']}?fields={fields}") or [{}])[0]
            out = {"ok": True, "before": before}
            if field in ("plannedArrival", "plannedDeparture") and re.match(r"^\d{2}:\d{2}$", tm or ""):
                try:
                    out["put"] = {"status": "sent", "resp_keys": sorted((guesty("PUT", f"/v1/reservations/{rsv['id']}", {field: tm}) or {}).keys())[:10]}
                except Exception as ex:
                    out["put"] = {"status": "error", "err": type(ex).__name__, "detail": str(ex)[:200]}
                out["after"] = (_g_rows(f"/v1/reservations/{rsv['id']}?fields={fields}") or [{}])[0]
            return self._send(200, out)
        if self.path == "/admin/enso-lock-probe":
            if not self._admin_ok():
                return self._send(401, {"error": "unauthorized"})
            try:
                n = int(self.headers.get("Content-Length", 0) or 0)
                body = json.loads(self.rfile.read(n) or b"{}") if 0 < n <= 4096 else {}
                code = (body.get("code") or "").strip()
                allowed = [c.strip().upper() for c in os.environ.get("TIME_TEST_CODES", "HA-OkFT36z").split(",") if c.strip()]
                if code.upper() not in allowed:
                    return self._send(200, {"ok": False, "reason": "not_an_allowed_test_reservation"})
                action = (body.get("action") or "view").strip()
                out = {"ok": True, "action": action, "before": enso_client.lock_window_snapshot(code)}
                if action == "resync":
                    out["resync"] = enso_client.resync_from_pms(code)
                elif action == "patch_times":
                    out["patch"] = enso_client.patch_booking_times(code, body.get("checkin_time"), body.get("checkout_time"))
                if action != "view":
                    out["after"] = enso_client.lock_window_snapshot(code)
                return self._send(200, out)
            except Exception as ex:
                return self._send(200, {"ok": False, "reason": "probe_error", "err": type(ex).__name__})
        if self.path == "/admin/enso-approve":       # approve one pending early check-in / late checkout with the SAME checks as the phone tool (no window rule)
            if not self._admin_ok():
                return self._send(401, {"error": "unauthorized"})
            n = int(self.headers.get("Content-Length", 0) or 0)
            body = json.loads(self.rfile.read(n) or b"{}") if 0 < n <= 4096 else {}
            kind = (body.get("kind") or "").strip()
            if kind not in KIND_WORDS:
                return self._send(200, {"ok": False, "reason": "unknown_kind", "allowed": list(KIND_WORDS)})
            rsv = _rsv_from_code(body.get("code"))
            if not rsv:
                return self._send(200, {"ok": False, "reason": "reservation_not_found_or_ambiguous"})
            res = approve_upgrade(rsv, kind, "", "admin", check_window=False)
            res.pop("say", None)
            return self._send(200, res)
        if self.path in ("/admin/kill", "/admin/status", "/admin/resume", "/admin/flags"):
            adm = os.environ.get("ADMIN_SECRET", "")
            if not adm or not hmac.compare_digest(self.headers.get("X-Admin-Secret", ""), adm):
                return self._send(401, {"error": "unauthorized"})
            if self.path == "/admin/kill":
                enso_client.KILLED["on"] = True
            elif self.path == "/admin/resume":
                enso_client.KILLED["on"] = False
            if self.path == "/admin/flags":
                return self._send(200, {"flags": list(FLAGS)})
            return self._send(200, {"killed": enso_client.KILLED["on"], "lock_tools_on": lock_tools_on(), "writes_allowed": enso_client.writes_allowed(),
                                    "feed": feed_store.status(), "enso_configured": enso_client.configured(),
                                    "notify_configured": bool(os.environ.get("NOTIFY_WEBHOOK_URL")),
                                    "early_checkin_mode": os.environ.get("EARLY_CHECKIN_APPROVE_ENABLED", "0"),
                                    "approval_gate_on": approval_write_ok({}, "")[0] if os.environ.get("EARLY_CHECKIN_APPROVE_ENABLED") == "1" else False,
                                    "approval_write_scope": "early_checkin_and_late_checkout_only (does not use ALLOW_WRITES)",
                                    "grocery_flow_enabled": os.environ.get("GROCERY_FLOW_ENABLED") == "1",
                                    "guest_email_update_enabled": os.environ.get("GUEST_EMAIL_UPDATE_ENABLED") == "1",
                                    "events": events.status(),
                                    "stripe_key_set": stripe_configured(), "stripe_webhook_secret_set": bool(os.environ.get("STRIPE_WEBHOOK_SECRET")),
                                    "pool_heat_link_enabled": os.environ.get("POOL_HEAT_LINK_ENABLED") == "1",
                                    "stripe_upsell_links_enabled": os.environ.get("STRIPE_UPSELL_LINKS_ENABLED") == "1",
                                    "guesty_time_update_enabled": os.environ.get("GUESTY_TIME_UPDATE_ENABLED") == "1",
                                    "property_pack": {"homes": len(PP.PACK["homes"]), "built_at": PP.PACK.get("built_at"), "source": PP.PACK.get("source"), **PP.STATUS},
                                    "early_checkin_test_window_open": early_checkin_window_open(), "flags": len(FLAGS)})
        if urllib.parse.urlparse(self.path).path == "/grocery-form":
            return self._grocery_form("POST")
        if self.path == "/stripe-webhook":
            n = int(self.headers.get("Content-Length", 0) or 0)
            if n <= 0 or n > 256 * 1024:
                return self._send(400, {"error": "bad_size"})
            code, out = grocery.handle_stripe(self.rfile.read(n), self.headers.get("Stripe-Signature", ""), LOG)
            return self._send(code, out)
        if self.path == "/admin/grocery":
            adm = os.environ.get("ADMIN_SECRET", "")
            if not adm or not hmac.compare_digest(self.headers.get("X-Admin-Secret", ""), adm):
                return self._send(401, {"error": "unauthorized"})
            n = int(self.headers.get("Content-Length", 0) or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}") if 0 < n <= 64 * 1024 else {}
            except ValueError:
                return self._send(400, {"error": "bad_json"})
            return self._send(200, grocery.admin(body, LOG))
        if self.path == "/enso-feed":
            return self._enso_feed()
        if self.path == "/admin/enso-probe":     # read-only: the console's pending Approve cards for one booking, labels only (no ids, no values)
            adm = os.environ.get("ADMIN_SECRET", "")
            if not adm or not hmac.compare_digest(self.headers.get("X-Admin-Secret", ""), adm):
                return self._send(401, {"error": "unauthorized"})
            n = int(self.headers.get("Content-Length", 0) or 0)
            code = (json.loads(self.rfile.read(n) or b"{}") if 0 < n <= 4096 else {}).get("code", "")
            try:
                ha = enso_client.host_actions(code) if code and enso_client.configured() else {"found": False}
                row, gid, bid = enso_client._find_booking(code) if ha.get("found") else (None, None, None)
                gshape = None
                if gid:
                    gshape = enso_client.shape_paths(enso_client._get(f"/guests/{urllib.parse.quote(gid)}"), limit=260)
                return self._send(200, {"found": ha.get("found"), "items": ha.get("items"),
                                        "row_shape": enso_client.shape_paths(row, limit=120) if row else None, "guest_shape": gshape})
            except Exception as e:
                return self._send(200, {"error": type(e).__name__, "detail": getattr(e, "code", "")})
        if self.path == "/admin/enrich-feed":
            return self._admin_enrich()
        if self.path in ("/", "/keepalive"):
            INDEX.refresh_async()          # QStash/GitHub keep-alive ping: keeps the free instance awake and the lookup index warm
            threading.Thread(target=_warm_enso, daemon=True).start()     # and the Enso session fresh (re-login only when the 50 minute token is due)
            return self._send(200, {"ok": True})
        if self.path != "/vapi":
            return self._send(404, {})
        if not SECRET or not hmac.compare_digest(self.headers.get("X-Vapi-Secret", ""), SECRET):
            return self._send(401, {"error": "unauthorized"})
        msg = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}").get("message", {})
        call = msg.get("call", {}) or {}
        call_id = call.get("id", "unknown")
        caller = (call.get("customer") or {}).get("number", "")
        t = msg.get("type")
        if t == "status-update":
            INDEX.refresh_async()          # a call just started: this request also wakes a sleeping free instance; keep the lookup index warm
            return self._send(200, {})
        if t == "tool-calls":
            results = []
            CALLS.setdefault(call_id, {"reservation": None, "failed": 0})["caller"] = caller
            for tc in msg.get("toolCallList", []):
                fn = tc.get("function") or {}; name = fn.get("name") or tc.get("name")
                a = fn.get("arguments") or tc.get("arguments") or tc.get("parameters") or {}
                if isinstance(a, str):
                    a = json.loads(a or "{}")
                _t0 = time.time()
                try:
                    if name == "lookup_reservation":
                        out = lookup_reservation(call_id, a, caller)
                    elif name == "send_boarding_pass_link":
                        out = send_boarding_pass_link(call_id, a)
                    elif name == "send_place_links":
                        out = send_place_links(call_id, a)
                    elif name in ADV_TOOLS:
                        out = ADV_TOOLS[name](call_id, a)
                    elif name == "get_wifi":
                        out = get_wifi(call_id, a)
                    elif name == "check_boarding_pass":
                        out = check_boarding_pass(call_id, a)
                    elif name == "take_message":
                        out = take_message(call_id, a, caller)
                    elif name == "request_grocery_stocking":
                        out = grocery.request_grocery_stocking(call_id, a, (CALLS.get(call_id) or {}).get("reservation"), LOG, guesty)
                    else:
                        out = {"error": "unknown tool"}
                    results.append({"toolCallId": tc["id"], "result": json.dumps(out if name == "get_wifi" else speakable(out))})
                    _slog(evt="tool", name=name, ms=int((time.time() - _t0) * 1000), call=call_id[-6:])
                except Exception as e:     # always HTTP 200 with an error field
                    _slog(evt="tool_error", name=name, err=type(e).__name__, ms=int((time.time() - _t0) * 1000), call=call_id[-6:])
                    results.append({"toolCallId": tc["id"], "error": f"tool failed ({type(e).__name__})"})
            return self._send(200, {"results": results})
        if t == "end-of-call-report":
            rec = build_eoc_record(msg, call_id, caller)
            rec["learning_persisted"] = persist_learning(rec)
            with LOCK, open(LOG, "a") as f:
                f.write(json.dumps(rec) + "\n")
            CALLS.pop(call_id, None)
        return self._send(200, {})


if __name__ == "__main__":
    if not SECRET:
        print("WARNING: VAPI_WEBHOOK_SECRET not set; /vapi answers 401 until it is set", file=sys.stderr)
    PP.load_file()
    threading.Thread(target=_pack_loop, daemon=True).start()       # daily rebuild of the property knowledge pack
    threading.Thread(target=_pending_loop, daemon=True).start()   # new Enso upgrade requests -> persistent events (read-only)
    threading.Thread(target=_index_loop, daemon=True).start()     # reservation index: ready before the first call, refreshed every few minutes
    ThreadingHTTPServer((os.environ.get("BIND", "127.0.0.1"), int(os.environ.get("PORT", "8787"))), H).serve_forever()
