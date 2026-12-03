#!/usr/bin/env python3
"""Read-only Enso console data client for the Black Opal phone agent webhook.  *** NOT YET TESTED AGAINST LIVE ENSO ***

Enso Connect has no public API. Its own console (console.ensoconnect.com) is a web app that talks to
https://api.ensoconnect.com/prod using a Cognito login. This module does the same login and the same GET calls the
console makes, read-only:
  GET /guests?query=...           -> guest/booking rows (guest.booking_tags: "Verified", "Boarding Pass Opened", ...)
  GET /guests/{id}/verification_report?booking_id=...
  GET /listings/content?...       -> listing_content.policy.wifi_info.{ssid,password}
Auth: Cognito user pool SRP login (pycognito) -> identity-pool temporary credentials -> SigV4-signed requests (execute-api)
plus header X-Enso-User-Id = Cognito sub. (This is how the console's Amplify client is configured; verify on the first live run
with:  python3 enso_client.py probe  -- it prints key names and found/not-found only, never values.)

ADVANCED (Dec 3, v2): guest-side pass check (GET /keycard?auth=<token from the guest link>, no login), pending host requests, and
WRITE actions (POST /actions: approve early check-in / late checkout / custom upsell, unlock_door, generate_temporary_codes).
Every write goes through _write(), which does nothing unless ALLOW_WRITES=1 and the kill switch is off; otherwise it returns a dry-run
description of the exact request. The /actions body shape is taken from the console's own code and is UNCONFIRMED until a first
supervised live run.

Secrets: ENSO_USER and ENSO_PASSWORD come ONLY from environment variables (host secret store). Never written to files or logs.
The pool/client/identity-pool ids below are the console's public front-end config, not secrets.
Provider switch: ENSO_PROVIDER=stub + ENSO_STUB_FILE=<json> is for local tests with fake data only.
"""
import re, json, os, re, sys, time, urllib.parse, urllib.request, urllib.error, threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

API = "https://api.ensoconnect.com/prod"
REGION = "us-east-1"
USER_POOL_ID = "us-east-1_NuF3TfELe"
APP_CLIENT_ID = "5vufgcg4dl9l1lmkvgu8ds5pbm"
IDENTITY_POOL_ID = "us-east-1:d11e672d-486b-4109-9636-bc43b86959e4"

_lock = threading.Lock()
_sess = {"id_token": None, "refresh": None, "sub": None, "creds": None, "creds_exp": 0, "tok_exp": 0}


class EnsoError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def configured():
    if os.environ.get("ENSO_PROVIDER") == "stub":
        return True
    return bool(os.environ.get("ENSO_USER") and os.environ.get("ENSO_PASSWORD"))


# ---------- auth ----------
def _login():
    from pycognito import Cognito
    u = Cognito(USER_POOL_ID, APP_CLIENT_ID, username=os.environ["ENSO_USER"], user_pool_region=REGION)
    try:
        if _sess["refresh"]:
            u.refresh_token = _sess["refresh"]
            u.id_token = _sess["id_token"]
            u.access_token = None
            u.renew_access_token()
        else:
            raise KeyError
    except Exception:
        try:
            u.authenticate(password=os.environ["ENSO_PASSWORD"])
        except Exception as e:
            name = type(e).__name__
            if "MFA" in name or "Challenge" in name:
                raise EnsoError("mfa_required")
            raise EnsoError("login_failed")
    _sess.update(id_token=u.id_token, refresh=u.refresh_token or _sess["refresh"], sub=_jwt_sub(u.id_token),
                 tok_exp=time.time() + 50 * 60, creds=None)


def _jwt_sub(tok):
    import base64
    p = tok.split(".")[1]
    p += "=" * (-len(p) % 4)
    return json.loads(base64.urlsafe_b64decode(p))["sub"]


def _credentials():
    import boto3
    if time.time() > _sess["tok_exp"] or not _sess["id_token"]:
        _login()
    if _sess["creds"] and time.time() < _sess["creds_exp"] - 120:
        return _sess["creds"]
    ci = boto3.client("cognito-identity", region_name=REGION)
    logins = {f"cognito-idp.{REGION}.amazonaws.com/{USER_POOL_ID}": _sess["id_token"]}
    iid = ci.get_id(IdentityPoolId=IDENTITY_POOL_ID, Logins=logins)["IdentityId"]
    c = ci.get_credentials_for_identity(IdentityId=iid, Logins=logins)["Credentials"]
    _sess["creds"] = c
    _sess["creds_exp"] = c["Expiration"].timestamp()
    return c


KILLED = {"on": False}      # flipped instantly by server /admin/kill


def writes_allowed():
    return os.environ.get("ALLOW_WRITES") == "1" and os.environ.get("KILL_SWITCH") != "1" and not KILLED["on"]


def _request(method, path, body=None):
    """Signed Enso API call. Body is JSON-encoded when given. Raises EnsoError('http_NNN') on HTTP errors; never includes response bodies (they can hold codes)."""
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials
    with _lock:
        c = _credentials()
        url = API + path
        data = json.dumps(body).encode() if body is not None else None
        headers = {"X-Enso-User-Id": _sess["sub"]}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = AWSRequest(method=method, url=url, data=data, headers=headers)
        SigV4Auth(Credentials(c["AccessKeyId"], c["SecretKey"], c["SessionToken"]), "execute-api", REGION).add_auth(req)
        r = urllib.request.Request(url, data=data, headers=dict(req.headers.items()), method=method)
    try:
        with urllib.request.urlopen(r, timeout=25) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        try:
            e.read()          # drain, discard (may contain codes)
        except Exception:
            pass
        raise EnsoError(f"http_{e.code}")


def _post(path, body):
    return _request("POST", path, body)


def _patch(path, body):
    return _request("PATCH", path, body)


def _write(path, body, describe):
    """The only write path. Dry run unless ALLOW_WRITES=1 (and not killed)."""
    if not writes_allowed():
        return {"dry_run": True, "would": describe, "path": path, "body_keys": sorted(body.keys())}
    return {"dry_run": False, "response_keys": sorted((_post(path, body) or {}).keys()), "did": describe}


def _get(path, params=None):
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
    from botocore.credentials import Credentials
    with _lock:
        c = _credentials()
        url = API + path + (("?" + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)) if params else "")
        req = AWSRequest(method="GET", url=url, headers={"X-Enso-User-Id": _sess["sub"], "Accept": "application/json"})
        SigV4Auth(Credentials(c["AccessKeyId"], c["SecretKey"], c["SessionToken"]), "execute-api", REGION).add_auth(req)
        r = urllib.request.Request(url, headers=dict(req.headers.items()), method="GET")
    try:
        with urllib.request.urlopen(r, timeout=20) as resp:
            return json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise EnsoError(f"http_{e.code}")


# ---------- helpers ----------
def _walk(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k, v
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def _rows(resp):
    for key in ("guests", "data", "results", "items", "hits"):
        v = resp.get(key) if isinstance(resp, dict) else None
        if isinstance(v, list):
            return v
        if isinstance(v, dict):
            for vv in v.values():
                if isinstance(vv, list):
                    return vv
    return resp if isinstance(resp, list) else []


def _stub():
    return json.load(open(os.environ["ENSO_STUB_FILE"]))


# ---------- public functions ----------
def boarding_pass_status(confirmation_code=None, guest_name=None, checkin_date=None):
    """Returns {'found': bool, 'verified': bool, 'opened': bool, 'checked_in': bool, 'deposit': 'paid'|'collected'|'none',
    'missing': [..]}. Never returns links, ids, or personal data."""
    if os.environ.get("ENSO_PROVIDER") == "stub":
        d = _stub().get("bookings", {}).get((confirmation_code or "").upper())
        return {"found": False} if not d else {"found": True, **d}
    q = confirmation_code or guest_name
    if not q:
        return {"found": False, "reason": "need_code_or_name"}
    rows = _rows(_get("/guests", {"query": q}))
    best = None
    for r in rows:
        blob = json.dumps(r)
        if confirmation_code and confirmation_code.upper() not in blob.upper():
            continue
        if checkin_date and checkin_date not in blob:
            continue
        best = r
        break
    if not best:
        return {"found": False}
    tags = []
    for k, v in _walk(best):
        if k in ("booking_tags", "tags") and isinstance(v, list):
            tags += [t for t in v if isinstance(t, str)]
    tl = {t.lower() for t in tags}
    out = {"found": True, "verified": "verified" in tl,
           "opened": "boarding pass opened" in tl, "checked_in": "checked-in through boarding pass" in tl,
           "deposit": "paid" if "deposit paid" in tl else "collected" if "deposit collected" in tl else "none",
           "manual_override": bool(tl & {"manual verification", "automatic verification", "revoked"}),
           "missing": []}
    if not out["verified"]:
        # the verification report lists which steps are done; shape unverified -> read defensively (step name + done flag only)
        gid = next((v for k, v in _walk(best) if k in ("guest_id", "id") and isinstance(v, str)), None)
        bid = next((v for k, v in _walk(best) if k in ("booking_id",) and isinstance(v, str)), None)
        if gid and bid:
            try:
                rep = _get(f"/guests/{urllib.parse.quote(gid)}/verification_report", {"booking_id": bid})
                for k, v in _walk(rep):
                    if isinstance(v, (bool, str)) and re.search(r"agreement|id|identity|payment|deposit|waiver|selfie|passport", k, re.I):
                        done = v is True or (isinstance(v, str) and v.lower() in ("verified", "complete", "completed", "passed", "approved", "paid", "signed"))
                        if not done:
                            out["missing"].append(k)
            except EnsoError:
                pass
    return out


def wifi_for_listing(guesty_listing_id=None, nickname=None):
    """Returns {'found': bool, 'ssid': str, 'password': str}. The caller must keep values out of logs."""
    if os.environ.get("ENSO_PROVIDER") == "stub":
        d = _stub().get("wifi", {}).get(nickname or guesty_listing_id)
        return {"found": bool(d and d.get("ssid")), **(d or {})}
    for page in _rows(_get("/listings/content", {"query": nickname or guesty_listing_id})):
        blob = json.dumps(page)
        if guesty_listing_id and guesty_listing_id not in blob and nickname and nickname.lower() not in blob.lower():
            continue
        for k, v in _walk(page):
            if k == "wifi_info" and isinstance(v, dict) and v.get("ssid"):
                return {"found": True, "ssid": v.get("ssid"), "password": v.get("password") or ""}
    return {"found": False}


def probe():
    """First-live-run helper: prints SHAPE only (key names, counts, found/not-found). No values."""
    print("configured:", configured())
    r = _get("/guests", {"limit": 3})
    rows = _rows(r)
    print("guests rows:", len(rows), "top keys:", sorted(r.keys()) if isinstance(r, dict) else type(r).__name__)
    if rows:
        print("row key paths:", sorted({k for k, _ in _walk(rows[0])})[:80])
    tagset = {t for row in rows for k, v in _walk(row) if k in ("booking_tags", "tags") and isinstance(v, list) for t in v if isinstance(t, str)}
    print("tag vocabulary seen:", sorted(tagset))


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "probe":
        probe()


# ======================= ADVANCED (Dec 3) =======================
REQUEST_KINDS = {"early_checkin": "pending_checkin", "late_checkout": "pending_checkout", "other_upsell": "pending_upsell"}


def auth_from_link(url):
    m = re.search(r"[?&]auth=([A-Za-z0-9._~%\-]+)", url or "")
    return urllib.parse.unquote(m.group(1)) if m else None


def pass_state(auth_token, include_secret_probe=False):
    """What the guest sees on the Boarding Pass, read the way the guest page does (plain GET, no Enso login).
    Returns structure only: can the check-in button show, why not, step titles, check-in time. Door/gate codes are never returned
    (set include_secret_probe=True to also get door_code_value for an in-memory compare; the caller must never log or speak it).
    NOTE: this is what the guest app does on load, so it can set the 'Boarding Pass Opened' tag (Brooks accepted that)."""
    if os.environ.get("ENSO_PROVIDER") == "stub":
        return dict(_stub().get("pass", {}).get(auth_token or "", {"reachable": False}))
    try:
        url = f"{API}/keycard?" + urllib.parse.urlencode({"auth": auth_token})
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "BlackOpalPhoneAgent/1.0"}), timeout=20) as r:
            d = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"reachable": False, "http": e.code}
    except Exception:
        return {"reachable": False}
    reason, steps, titles, ctime, cotime, codes = None, 0, [], None, None, []
    for k, v in _walk(d):
        if k == "cannot_checkin_reason" and v:
            reason = str(v)
        if k in ("checkin", "check_in_steps") and isinstance(v, list):
            steps = max(steps, len(v))
            titles += [re.sub(r"\d{4,}", "#", str(x.get("title") or x.get("link_label") or x.get("name") or ""))[:60] for x in v if isinstance(x, dict)]
        if k in ("checkin_time", "check_in_time", "checkin_raw", "arrival_time") and v and ctime is None:
            ctime = str(v)
        if k in ("checkout_time", "check_out_time", "checkout_raw") and v and cotime is None:
            cotime = str(v)
        if k in ("smart_lock_code", "door_code", "code") and isinstance(v, (str, int)) and re.fullmatch(r"\d{3,10}", str(v)):
            codes.append(str(v))
    out = {"reachable": True, "check_in_button_expected": steps > 0 and not reason, "cannot_checkin_reason": reason, "checkin_step_count": steps,
           "checkin_step_titles": [t for t in titles if t][:12], "checkin_time": ctime, "checkout_time": cotime, "door_code_present": bool(codes)}
    if include_secret_probe:
        out["door_code_value"] = codes[0] if codes else None
    return out


def pending_requests(confirmation_code):
    """Pending host-approval requests on a booking (early check-in, late checkout, custom upsell) from the console's guest row."""
    if os.environ.get("ENSO_PROVIDER") == "stub":
        return dict(_stub().get("pending", {}).get((confirmation_code or "").upper(), {"found": False}))
    rows = _rows(_get("/guests", {"query": confirmation_code}))
    for r in rows:
        if confirmation_code.upper() not in json.dumps(r).upper():
            continue
        acts = set()
        for k, v in _walk(r):
            if k in ("booking_actions", "actions") and isinstance(v, (list, dict)):
                blob = json.dumps(v)
                for a in REQUEST_KINDS.values():
                    if a in blob:
                        acts.add(a)
        ids = {k: next((v for kk, v in _walk(r) if kk == k and isinstance(v, str)), None) for k in ("guest_id", "booking_id", "listing_id")}
        return {"found": True, "pending": sorted(acts), "ids": ids}
    return {"found": False}


def approve_request(kind, ids):
    """Approve a pending host request. kind in REQUEST_KINDS. DRY RUN unless ALLOW_WRITES=1."""
    act = REQUEST_KINDS[kind]
    body = {"action": act, "booking_id": ids.get("booking_id"), "guest_id": ids.get("guest_id"), "listing_id": ids.get("listing_id")}
    if not all(body.values()):
        return {"ok": False, "reason": "missing_enso_ids"}
    if os.environ.get("ENSO_PROVIDER") == "stub":
        return {"ok": True, "dry_run": not writes_allowed(), "would": f"approve {kind}", "stub": True}
    return {"ok": True, **_write("/actions", body, f"approve {kind}")}


def device_action(kind, ids, device_id=None):
    """kind: unlock_door | generate_temporary_codes | lock_door. DRY RUN unless ALLOW_WRITES=1."""
    if kind not in ("unlock_door", "lock_door", "generate_temporary_codes"):
        return {"ok": False, "reason": "unsupported"}
    body = {"action": kind, "booking_id": ids.get("booking_id"), "guest_id": ids.get("guest_id"), "listing_id": ids.get("listing_id")}
    if device_id:
        body["device_id"] = device_id
    if os.environ.get("ENSO_PROVIDER") == "stub":
        return {"ok": True, "dry_run": not writes_allowed(), "would": kind, "stub": True}
    return {"ok": True, **_write("/actions", body, kind)}


# ======================= FEED ENRICHMENT (Dec 3, read-only) =======================
_ENSO_URL = re.compile(r"https://[A-Za-z0-9.-]*ensoconnect\.com/[^\s\"'<>]*")


def _safe_path(p):
    return re.sub(r"[0-9a-fA-F]{8}-[0-9a-fA-F-]{27}|\d{3,}|[0-9a-fA-F]{16,}", "#", p)[:90]


def shape_paths(obj, limit=150):
    """Key paths only (ids/digits masked), never values."""
    out, seen = [], set()

    def rec(o, pre):
        if len(out) >= limit:
            return
        if isinstance(o, dict):
            for k, v in o.items():
                p = _safe_path(f"{pre}.{k}" if pre else str(k))
                if isinstance(v, (dict, list)):
                    rec(v, p)
                else:
                    kind = "url" if isinstance(v, str) and _ENSO_URL.match(v) else type(v).__name__
                    key = (p, kind)
                    if key not in seen:
                        seen.add(key); out.append(f"{p}:{kind}")
        elif isinstance(o, list):
            for v in o[:3]:
                rec(v, pre + "[]")
    rec(obj, "")
    return out


def guest_rows_for(code):
    rows = _rows(_get("/guests", {"query": code}))
    return [r for r in rows if code.upper() in json.dumps(r).upper()]


def find_pass_link(row):
    """Best Enso guest-pass link (https ensoconnect.com, with auth=) inside a guests row. Never fetched here."""
    cands = []
    for k, v in _walk(row):
        if isinstance(v, str):
            m = _ENSO_URL.search(v)
            if m:
                cands.append((0 if re.search(r"keycard|boarding|pass|arrival|guest", k, re.I) else 1, 0 if "auth=" in m.group(0) else 1, m.group(0)))
    cands.sort()
    return cands[0][2] if cands else None


def wifi_in(obj):
    for k, v in _walk(obj):
        if k == "wifi_info" and isinstance(v, dict) and v.get("ssid"):
            return {"ssid": v.get("ssid"), "password": v.get("password") or ""}
    return None


def listing_wifi(queries, match_any):
    """Try listing-content searches; return {'ssid','password'} or None. match_any: lowercase strings, one must appear in the page blob."""
    for q in queries:
        if not q:
            continue
        try:
            pages = _rows(_get("/listings/content", {"query": q}))
        except EnsoError:
            continue
        for page in pages:
            blob = json.dumps(page).lower()
            if match_any and not any(m and m in blob for m in match_any):
                continue
            w = wifi_in(page)
            if w:
                return w
    return None


# ======================= BOARDING PASS VIEW (Dec 3, read-only, no login) =======================
_VERIF_NAMES = {"traveler_input": "guest count", "details": "guest details", "id_upload": "photo I.D. upload", "agreement": "rental agreement"}
_REASON_WORDS = {"checkin_too_early": "check-in isn't open yet",
                 "verification_pending": "the check-in steps aren't finished",
                 "unpaid": "a payment step isn't finished"}
_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _parse_pass_when(text):
    """'Dec 4, 2026 @ 16:00' -> naive datetime (property local time), or None."""
    m = re.search(r"([A-Za-z]{3})[a-z]*\.? (\d{1,2}), (\d{4}) @ (\d{1,2}):(\d{2})", text or "")
    if not m or m.group(1).lower() not in _MONTHS:
        return None
    from datetime import datetime
    return datetime(int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2)), int(m.group(4)), int(m.group(5)))


def pass_view(auth_token):
    """What the guest's own Boarding Pass shows, from the same plain GET the guest page makes (no Enso login). Structure only:
    why check-in isn't available, which verification steps are left, the check-in time shown, and the upgrade rows (name, category,
    purchased flag, status). NEVER returns the Wi-Fi password, door/gate codes, links or step text. May set the 'Boarding Pass Opened'
    tag (accepted by Brooks)."""
    if os.environ.get("ENSO_PROVIDER") == "stub":
        return dict(_stub().get("view", {}).get(auth_token or "", {"reachable": False}))
    try:
        url = f"{API}/keycard?" + urllib.parse.urlencode({"auth": auth_token})
        with urllib.request.urlopen(urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "BlackOpalPhoneAgent/1.0"}), timeout=15) as r:
            d = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return {"reachable": False, "http": e.code}
    except Exception:
        return {"reachable": False}
    c = d.get("components") or {}
    cv = c.get("completed_verification") or {}
    left = [n for k, n in _VERIF_NAMES.items() if k in cv and cv[k] is False]
    reason = c.get("cannot_checkin_reason") or None
    listing, booking = c.get("listing") or {}, c.get("booking") or {}
    fees = []
    for f in c.get("fees") or []:
        if isinstance(f, dict):
            fees.append({"name": re.sub(r"\d{4,}", "#", str(f.get("name") or ""))[:80], "category": str(f.get("category_name") or "")[:60],
                         "product_type": str(f.get("product_type") or "")[:30], "purchased": bool(f.get("purchased")),
                         "status": str(f.get("status") or "")[:30]})
    steps = c.get("checkin")
    return {"reachable": True, "reason": reason, "reason_words": _REASON_WORDS.get(reason or "", reason),
            "steps_left": left, "verification_complete": not left,
            "check_in_button_available": bool(not reason and not left and booking.get("status") in (None, "confirmed", "checked_in")),
            "checkin_steps_visible": bool(steps), "booking_status": booking.get("status"),
            "check_in_at": _parse_pass_when(booking.get("value") if "check" in str(booking.get("label", "")).lower() else ""),
            "standard_check_in": str(listing.get("checkin_time") or ""), "standard_check_out": str(listing.get("checkout_time") or ""),
            "fees": fees}


# ======================= HOST ACTIONS (console "Approve" buttons), Dec 3 =======================
def _find_booking(code):
    """(row, guest_id, booking_id) for a confirmation code from /guests?query=, or (None, None, None)."""
    for r in _rows(_get("/guests", {"query": code})):
        if code.upper() not in json.dumps(r).upper():
            continue
        gid = next((v for k, v in _walk(r) if k == "guest_id" and isinstance(v, str)), None) or next((v for k, v in _walk(r) if k == "id" and isinstance(v, str)), None)
        bid = next((v for k, v in _walk(r) if k == "booking_id" and isinstance(v, str)), None)
        return r, gid, bid
    return None, None, None


def _classify(label, sec, blob):
    """early_checkin | late_checkout | other for one console card."""
    if re.search(r"verif", label, re.I):
        return "other"
    if re.search(r"late|check.?out", label, re.I):
        return "late_checkout"
    if re.search(r"early", label, re.I) or (sec == "bp_upsells" and re.search(r"early|check.?in", blob, re.I)):
        return "early_checkin"
    return "other"


def _cards(booking):
    """(items, raw) for one booking's pending console cards (actions.booking_actions / bp_actions / bp_upsells / bp_fees)."""
    acts = booking.get("actions") if isinstance(booking.get("actions"), dict) else {}
    items, raw = [], []
    for sec in ("booking_actions", "bp_actions", "bp_upsells", "bp_fees"):
        for it in acts.get(sec) or []:
            if isinstance(it, dict):
                label, blob = str(it.get("label") or ""), json.dumps(it)
                kind = _classify(label, sec, blob)
                items.append({"idx": len(raw), "section": sec, "label": label[:80], "has_deny": bool(it.get("deny")), "kind": kind,
                              "early": kind == "early_checkin", "late": kind == "late_checkout"})
                raw.append(it)
    return items, raw


def host_actions(code):
    """The console's own pending 'Approve / Decline' cards for ONE booking, as the console reads them: GET /guests/{id}, pick the booking whose
    confirmation code matches, then its cards. Returns {'found', 'ids', 'items'}; the raw card objects stay in '_raw' (in memory only,
    never logged or returned to a caller)."""
    row, gid, _bid = _find_booking(code)
    if not (row and gid):
        return {"found": False}
    g = _get(f"/guests/{urllib.parse.quote(gid)}")
    bks = g.get("bookings") if isinstance(g, dict) else None
    bks = [b for b in (bks or []) if isinstance(b, dict)]
    want = re.sub(r"[^A-Za-z0-9]", "", code).upper()
    pick = [b for b in bks if want and want in re.sub(r"[^A-Za-z0-9]", "", json.dumps({k: b.get(k) for k in ("ota_confirmation_code", "integration_booking_id", "id", "booking_id")})).upper()]
    if not pick and len(bks) == 1:
        pick = bks
    if len(pick) != 1:
        return {"found": False, "reason": "booking_not_unique"}
    b = pick[0]
    items, raw = _cards(b)
    return {"found": True, "ids": {"guest_id": b.get("guest_id") or gid, "booking_id": b.get("booking_id")}, "items": items, "_raw": raw}


def _write_scoped(path, body, describe, allowed):
    """A write that does NOT depend on ALLOW_WRITES: the caller passes its own narrow gate (allowed). Still stopped by the kill switch."""
    if not allowed or os.environ.get("KILL_SWITCH") == "1" or KILLED["on"]:
        return {"dry_run": True, "would": describe, "path": path, "body_keys": sorted(body.keys())}
    return {"dry_run": False, "response_keys": sorted((_post(path, body) or {}).keys()), "did": describe}


def approve_host_action(code, index, ha=None, allowed=False):
    """POST /actions exactly as the console's Approve button does: body {action: <the card's action_options>, booking_id, guest_id}.
    Posts only if allowed=True (the server's narrow approval gate) and the kill switch is off; otherwise a dry run. Pass ha= (from host_actions)
    to avoid re-reading Enso."""
    ha = ha or host_actions(code)
    if not ha.get("found") or index is None or index >= len(ha.get("_raw") or []):
        return {"ok": False, "reason": "action_not_found"}
    it = ha["_raw"][index]
    conf = it.get("confirm") if isinstance(it.get("confirm"), dict) else None
    opts = (conf or {}).get("action_options") or it.get("action_options") or it
    body = {"action": opts, "booking_id": ha["ids"].get("booking_id"), "guest_id": ha["ids"].get("guest_id")}
    if not all([body["booking_id"], body["guest_id"]]):
        return {"ok": False, "reason": "missing_enso_ids"}
    return {"ok": True, **_write_scoped("/actions", body, "approve upgrade card", allowed)}


PENDING_FILTER = [{"path": "guest_booking_actions", "value": ["pending_upsell", "pending_checkout", "pending_checkin"], "operator": "=="}]


LAST_META = {}


def pending_list(max_guests=25):
    """READ-ONLY: every pending host request (early check-in, late checkout, other upsell, any channel) as the console's 'Host Actions Required'
    filter shows them. Returns [{code, property, check_in, check_out, kind, label, section}]. No guest names, contacts or ids."""
    rows, last = [], None
    for params in ({"filters": json.dumps(PENDING_FILTER, separators=(",", ":")), "query": ""}, {"filters": json.dumps(PENDING_FILTER, separators=(",", ":"))}):
        try:
            resp = _get("/guests", params); resp_keys = list(resp.keys()) if isinstance(resp, dict) else []
            rows = _rows(resp); last = None; break
        except EnsoError as e:
            last = e
    if last:
        raise last
    LAST_META.clear(); LAST_META.update({"rows": len(rows), "row_keys": sorted(rows[0].keys())[:40] if rows and isinstance(rows[0], dict) else [],
                                         "resp_keys": sorted(resp_keys)[:20]})
    out, seen = [], 0
    for r in rows:
        flat = {a for k, v in _walk(r) if k == "booking_actions" and isinstance(v, list) for a in v if isinstance(a, str)}
        if not flat & {"pending_upsell", "pending_checkout", "pending_checkin"}:
            continue
        gid = r.get("guest_id") or r.get("id")
        if not gid or seen >= max_guests:
            continue
        seen += 1
        g = _get(f"/guests/{urllib.parse.quote(str(gid))}")
        for b in [x for x in (g.get("bookings") or []) if isinstance(x, dict)]:
            items, _raw = _cards(b)
            for it in items:
                out.append({"code": b.get("ota_confirmation_code") or b.get("integration_booking_id") or "", "property": b.get("listing") or "",
                            "check_in": b.get("checkin_date") or "", "check_out": b.get("checkout_date") or "", "kind": it["kind"],
                            "label": it["label"], "section": it["section"]})
    return out


_SECRET_KEY = re.compile(r"pass|code|lock|secret|token|pin\b|key|wifi|ssid|network|credential|door|gate|august|schlage|smartthings", re.I)


def listing_content_safe(query, max_pages=6):
    """READ-ONLY: Enso listing guide text (/listings/content) for a listing, flattened to [{page, items:[{path, text}]}]. Keys that look like codes, lock/door/gate,
    Wi-Fi or secrets are dropped, and so are any values with a long digit run or 'code' wording. Used offline to build the per-property knowledge file."""
    pages, info = [], {}
    try:
        pages = _rows(_get("/listings/content", {"query": query}))[:max_pages]
    except EnsoError as ex:
        info["content_query_error"] = ex.code
        lst = _get("/listings", {"query": query})
        rows = _rows(lst)
        info["listing_rows"] = len(rows)
        info["listing_row_keys"] = sorted(rows[0].keys())[:30] if rows and isinstance(rows[0], dict) else []
        for r in rows[:max_pages]:
            lid = r.get("listing_id") or r.get("id") or r.get("_id")
            if not lid:
                continue
            try:
                c = _get("/listings/content", {"listing_id": lid})
            except EnsoError as ex2:
                info["content_id_error"] = ex2.code
                continue
            c = dict(c) if isinstance(c, dict) else {"content": c}
            c.setdefault("nickname", r.get("nickname") or r.get("name") or r.get("title") or "")
            c.setdefault("listing_row", {k: v for k, v in r.items() if isinstance(v, (str, int, float)) and not _SECRET_KEY.search(k)})
            pages.append(c)
    LAST_META["listing_content"] = info
    out = []
    for pg in pages:
        items = []

        def rec(o, path):
            if isinstance(o, dict):
                for k, v in o.items():
                    if _SECRET_KEY.search(str(k)):
                        continue
                    rec(v, path + [str(k)])
            elif isinstance(o, list):
                for n, v in enumerate(o[:60]):
                    rec(v, path + [str(n)])
            elif isinstance(o, (int, float)) and not isinstance(o, bool):
                if path and re.search(r"price|amount|cost|cents|fee|hours|duration|rate|percent|quantity", path[-1], re.I):
                    items.append({"path": ".".join(path)[:120], "text": str(o)})
            elif isinstance(o, str) and len(o.strip()) > 1:
                t = o.strip()
                if re.search(r"\d{4,}", t) and re.search(r"code|pin|lock|gate|door|password|wifi|wi-fi", t, re.I):
                    return
                items.append({"path": ".".join(path)[:120], "text": t[:2500]})
        rec(pg, [])
        out.append({"page": str((pg.get("listing") or {}).get("nickname") or pg.get("nickname") or pg.get("name") or "") if isinstance(pg, dict) else "", "items": items})
    return out


_TIME_KEY = re.compile(r"integration|pms_|merged|listing_id|time|date|start|end|seam|enso_edited|arriv|depart|check_?in|check_?out|status|sync|source|channel|integration_type|updated|modified|created|edited|override|custom", re.I)
_LOCKISH = re.compile(r"lock|device|august|access|door|pass|code|key|pin", re.I)


def booking_view(code):
    """READ-ONLY: one Enso booking as the console holds it: date/time/status/sync fields with values, and the paths (never the values) of lock/device/code fields,
    so the sync chain Guesty -> Enso -> lock window can be checked without exposing a code."""
    row, gid, _bid = _find_booking(code)
    if not (row and gid):
        return {"found": False}
    g = _get(f"/guests/{urllib.parse.quote(gid)}")
    want = re.sub(r"[^A-Za-z0-9]", "", code).upper()
    bks = [b for b in (g.get("bookings") or []) if isinstance(b, dict) and want in re.sub(r"[^A-Za-z0-9]", "", json.dumps({k: b.get(k) for k in ("ota_confirmation_code", "integration_booking_id", "id", "booking_id")})).upper()]
    if len(bks) != 1:
        return {"found": False, "reason": "booking_not_unique", "n": len(bks)}
    b = bks[0]
    vals, lockish = {}, []

    def rec(o, path):
        if isinstance(o, dict):
            for k, v in o.items():
                rec(v, path + [str(k)])
        elif isinstance(o, list):
            for n, v in enumerate(o[:25]):
                rec(v, path + [str(n)])
        else:
            p = ".".join(path)
            if _LOCKISH.search(p) and not re.search(r"status|time|date|enabled|sync|active|type|state|start|end|seam|edited", path[-1], re.I):
                lockish.append({"path": p[:100], "type": type(o).__name__})
            elif _TIME_KEY.search(p) and len(p) < 100 and isinstance(o, (str, int, float, bool)) and not re.search(r"pass|code|key|pin|secret|token", path[-1], re.I):
                vals[p] = o if not isinstance(o, str) else o[:60]
    rec(b, [])
    return {"found": True, "values": vals, "lock_related_paths": lockish[:40], "top_keys": sorted(b.keys())[:60]}



def _booking_ids(code):
    """Internal only: guest_id and booking_id for one confirmation code. Never logged or returned to a caller."""
    row, gid, bid = _find_booking(code)
    if not (row and gid):
        return None
    g = _get(f"/guests/{urllib.parse.quote(gid)}")
    want = re.sub(r"[^A-Za-z0-9]", "", code).upper()
    bks = [b for b in (g.get("bookings") or []) if isinstance(b, dict) and want in re.sub(r"[^A-Za-z0-9]", "", json.dumps({k: b.get(k) for k in ("ota_confirmation_code", "integration_booking_id", "id", "booking_id")})).upper()]
    if len(bks) != 1 and len(g.get("bookings") or []) == 1:
        bks = [g["bookings"][0]]
    if len(bks) != 1:
        return None
    b = bks[0]
    return {"guest_id": b.get("guest_id") or gid, "booking_id": b.get("booking_id") or bid}


def _ct_ms(ms):
    """Epoch-ms -> 'YYYY-MM-DD HH:MM CT' (America/Chicago). None if not a timestamp."""
    try:
        if not isinstance(ms, (int, float)) or ms < 1e11:
            return None
        return datetime.fromtimestamp(ms / 1000, ZoneInfo("America/Chicago")).strftime("%Y-%m-%d %H:%M CT")
    except Exception:
        return None


def lock_window_snapshot(code):
    """READ-ONLY times and lock window for a booking, in CT. No codes, ids or tokens."""
    v = booking_view(code)
    vals = v.get("values") or {}
    return {
        "found": bool(v.get("found")),
        "checkin_time": vals.get("checkin_time"),
        "checkout_time": vals.get("checkout_time"),
        "checkin_at": _ct_ms(vals.get("checkin_raw")),
        "checkout_at": _ct_ms(vals.get("checkout_raw")),
        "lock_start_at": _ct_ms(vals.get("lock_codes.0.start")),
        "lock_end_at": _ct_ms(vals.get("lock_codes.0.end")),
        "lock_status": vals.get("lock_codes.0.status"),
        "lock_seam_managed": vals.get("lock_codes.0.is_seam_managed"),
        "updated_at": _ct_ms(vals.get("updated_at")) or vals.get("updated_at"),
    }


def expected_lock_window(checkin_time, checkout_time, checkin_day, checkout_day):
    """Enso/Seam window observed on this account: start = check-in minus 2 hours, end = check-out plus 2 hours. Times are 'HH:MM', days 'YYYY-MM-DD'."""
    def at(day, hhmm, delta_h):
        y, m, d = (int(x) for x in day.split("-"))
        hh, mm = (int(x) for x in hhmm.split(":"))
        return (datetime(y, m, d, hh, mm, tzinfo=ZoneInfo("America/Chicago")) + timedelta(hours=delta_h)).strftime("%Y-%m-%d %H:%M CT")
    out = {}
    if checkin_time and checkin_day:
        out["lock_start_at"] = at(checkin_day, checkin_time, -2)
    if checkout_time and checkout_day:
        out["lock_end_at"] = at(checkout_day, checkout_time, 2)
    return out


def resync_from_pms(code):
    """POST /bookings/resync {guest_id}, the console's 'Resync from PMS' button. Returns keys only, never ids."""
    ids = _booking_ids(code)
    if not ids:
        return {"ok": False, "reason": "booking_not_found"}
    try:
        r = _request("POST", "/bookings/resync", {"guest_id": ids["guest_id"]})
    except EnsoError as e:
        return {"ok": False, "reason": str(e)}
    keys = sorted(r.keys())[:20] if isinstance(r, dict) else [type(r).__name__]
    n = 0
    if isinstance(r, dict):
        n = len(r.get("bookings") or ([] if not r.get("booking_id") else [r]))
    return {"ok": True, "response_keys": keys, "n_bookings": n}


def patch_booking_times(code, checkin_time=None, checkout_time=None):
    """PATCH /bookings with the console's booking-edit shape: guest_id, booking_id, and the time fields. Times are 'HH:MM'."""
    ids = _booking_ids(code)
    if not ids:
        return {"ok": False, "reason": "booking_not_found"}
    body = {"guest_id": ids["guest_id"], "booking_id": ids["booking_id"]}
    if checkin_time:
        if not re.match(r"^\d{2}:\d{2}$", checkin_time):
            return {"ok": False, "reason": "bad_time"}
        body["checkin_time"] = checkin_time
    if checkout_time:
        if not re.match(r"^\d{2}:\d{2}$", checkout_time):
            return {"ok": False, "reason": "bad_time"}
        body["checkout_time"] = checkout_time
    if len(body) == 2:
        return {"ok": False, "reason": "no_times"}
    try:
        r = _request("PATCH", "/bookings", body)
    except EnsoError as e:
        return {"ok": False, "reason": str(e)}
    keys = sorted(r.keys())[:20] if isinstance(r, dict) else [type(r).__name__]
    return {"ok": True, "response_keys": keys}
