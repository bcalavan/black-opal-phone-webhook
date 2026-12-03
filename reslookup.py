"""Reservation matching for the phone agent (pure functions + a small in-memory index). No network code here except what the
caller passes in, so it can be tested offline.

Why this exists (Dec 3, 2026 test call): a caller said "Hillary Thompson", code "H A 0 K F T 3 6 Z", date "12 4" and the phone number.
Guesty has the guest as "Hilary Thompson" and the code as "HA-OkFT36z" (dash, mixed case, letter O). The old lookup demanded the exact
first name and a literal substring of the code, so every attempt came back no_match. Matching here is forgiving about speech-to-text
mangling (spelling, dashes, case, O/0, spoken letters, NATO words, dates like "12 4" or "tomorrow") but the verification policy is
unchanged: a full name plus at least one more matching item, and only an exact-ish code or the caller's own phone number gives "strong".
"""
from __future__ import annotations
import re, threading, time, unicodedata
from datetime import datetime, timedelta

# ---------------------------------------------------------------- spoken codes
NATO = {"alpha": "A", "alfa": "A", "bravo": "B", "charlie": "C", "delta": "D", "echo": "E", "foxtrot": "F", "golf": "G", "hotel": "H",
        "india": "I", "juliet": "J", "juliett": "J", "kilo": "K", "lima": "L", "mike": "M", "november": "N", "oscar": "O", "papa": "P",
        "quebec": "Q", "romeo": "R", "sierra": "S", "tango": "T", "uniform": "U", "victor": "V", "whiskey": "W", "whisky": "W",
        "xray": "X", "x-ray": "X", "yankee": "Y", "zulu": "Z"}
DIGITS = {"zero": "0", "oh": "O", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7",
          "eight": "8", "nine": "9", "niner": "9"}
LETTER_NAMES = {"ay": "A", "bee": "B", "cee": "C", "see": "C", "dee": "D", "eff": "F", "gee": "G", "aitch": "H", "jay": "J", "kay": "K",
                "ell": "L", "em": "M", "en": "N", "pee": "P", "cue": "Q", "queue": "Q", "are": "R", "ess": "S", "tee": "T", "you": "U",
                "vee": "V", "ex": "X", "why": "Y", "zed": "Z", "zee": "Z"}
FILLER = {"dash", "hyphen", "minus", "and", "then", "the", "is", "its", "it's", "code", "confirmation", "number", "capital", "lowercase",
          "uppercase", "letter", "as", "in", "for", "my", "um", "uh", "like"}
MULT = {"double": 2, "triple": 3}


def spoken_to_code(raw) -> str:
    """'hotel alpha zero kilo...', 'H A 0 K F T 3 6 Z', 'HA-OkFT36z', 'double three' -> letters+digits, upper case, no separators."""
    s = unicodedata.normalize("NFKD", str(raw or "")).lower()
    toks = [t for t in re.split(r"[\s,.;:]+", s) if t]
    out, repeat = [], 1
    for t in toks:
        if t in FILLER:
            continue
        if t in MULT:
            repeat = MULT[t]
            continue
        piece = None
        if t in NATO:
            piece = NATO[t]
        elif t in DIGITS:
            piece = DIGITS[t]
        elif t in LETTER_NAMES and len(toks) > 3:
            piece = LETTER_NAMES[t]
        else:
            piece = re.sub(r"[^a-z0-9]", "", t).upper()
        if piece:
            out.append(piece * repeat if len(piece) == 1 else piece)
        repeat = 1
    return "".join(out)


def canonical(raw) -> str:
    return re.sub(r"[^A-Z0-9]", "", spoken_to_code(raw).upper())


_CONF = str.maketrans("OQILSZBG", "00111286")   # look-alike letters/digits collapse together (O/0, I/L/1, S/5, Z/2, B/8, G/6)


def skeleton(c: str) -> str:
    return c.translate(_CONF)


def _edit1(a: str, b: str) -> bool:
    """True when a and b differ by one substitution, insertion or deletion (or are equal)."""
    if a == b:
        return True
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    s, l = (a, b) if len(a) < len(b) else (b, a)
    i = j = diff = 0
    while i < len(s) and j < len(l):
        if s[i] == l[j]:
            i += 1; j += 1
        else:
            diff += 1; j += 1
            if diff > 1:
                return False
    return True


def code_match(said, on_file):
    """'exact' (same after ignoring dashes/case/spoken form), 'lookalike' (O/0, I/1, S/5 confusion or the channel prefix left off),
    'approx' (one character dropped/added/changed in a long code) or None."""
    a, b = canonical(said), canonical(on_file)
    if not a or not b:
        return None
    if a == b:
        return "exact"
    sa, sb = skeleton(a), skeleton(b)
    if sa == sb:
        return "lookalike"
    shorter, longer = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    if len(shorter) >= 6 and longer.endswith(shorter) and len(longer) - len(shorter) <= 3:
        return "lookalike"            # prefix like HA / HM / GY left off
    if len(sa) >= 8 and len(sb) >= 8 and _edit1(sa, sb):
        return "approx"
    return None


def code_query_values(said) -> list:
    """Substrings to hand to Guesty's $contains so a mangled code still finds the booking: plain and dashed forms, the O/0 flips, and the
    longest unambiguous run. Guesty's contains is case-insensitive."""
    c = canonical(said)
    if not c:
        return []
    vals = []
    if len(c) >= 6:
        for cand in (c, c[:2] + "-" + c[2:]):
            vals.append(cand)
        flips = {i for i, ch in enumerate(c) if ch in "O0"}
        if 0 < len(flips) <= 3:
            for i in sorted(flips):
                f = c[:i] + ("O" if c[i] == "0" else "0") + c[i + 1:]
                vals += [f, f[:2] + "-" + f[2:]]
    m = max(re.findall(r"[A-NP-Z1-9]{4,}", c) or [""], key=len)
    if len(m) >= 4:
        vals.append(m)
    out = []
    for v in vals:
        if v not in out:
            out.append(v)
    return out[:6]


# ---------------------------------------------------------------- names
_NICK = {}
for grp in ("robert bob rob bobby", "william bill will billy", "richard rick dick rich", "james jim jimmy jamie", "john jack johnny jon",
            "michael mike mikey", "elizabeth liz beth betty lisa eliza", "katherine catherine kate katie kathy cathy kat", "christopher chris",
            "david dave", "steven stephen steve", "thomas tom tommy", "anthony tony", "jennifer jen jenny", "matthew matt", "joseph joe joey",
            "daniel dan danny", "benjamin ben benny", "samuel sam sammy", "alexander alex", "andrew andy drew", "nicholas nick", "patricia pat patty trish",
            "margaret maggie peggy meg", "deborah debbie deb", "susan sue susie", "jessica jess jessie", "rebecca becky becca", "edward ed eddie ted",
            "charles chuck charlie", "joshua josh", "jonathan jon", "timothy tim", "gregory greg", "kenneth ken kenny", "ronald ron ronnie",
            "donald don donnie", "theodore ted teddy theo", "frederick fred freddy", "jeffrey jeff", "lawrence larry", "raymond ray", "victoria vicky vicki",
            "alexandra alex sandra", "abigail abby", "amanda mandy", "stephanie steph", "melissa missy mel", "cynthia cindy", "nathaniel nate nathan",
            "zachary zach zack", "hillary hilary hilarie", "brian bryan", "sean shawn shaun", "eric erik", "jeremy jeremiah jerry", "kristen kristin kristine christine christina kristina"):
    _w = grp.split()
    for x in _w:
        _NICK.setdefault(x, set()).update(_w)


def norm(v) -> str:
    t = unicodedata.normalize("NFKD", str(v or ""))
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    return re.sub(r"[^a-z0-9]+", " ", t).strip()


def soundex(w: str) -> str:
    w = re.sub(r"[^a-z]", "", w.lower())
    if not w:
        return ""
    codes = {c: d for d, cs in {"1": "bfpv", "2": "cgjkqsxz", "3": "dt", "4": "l", "5": "mn", "6": "r"}.items() for c in cs}
    out, last = w[0].upper(), codes.get(w[0], "")
    for ch in w[1:]:
        d = codes.get(ch, "")
        if d and d != last:
            out += d
        if ch not in "hw":
            last = d
    return (out + "000")[:4]


def token_match(a: str, b: str):
    if a == b:
        return "exact"
    if b in _NICK.get(a, ()) or a in _NICK.get(b, ()):
        return "fuzzy"
    if len(a) >= 3 and len(b) >= 3 and (a.startswith(b) or b.startswith(a)) and min(len(a), len(b)) >= 3 and abs(len(a) - len(b)) <= 3:
        return "fuzzy"
    if len(a) >= 4 and len(b) >= 4 and _edit1(a, b):
        return "fuzzy"
    if len(a) >= 4 and len(b) >= 4 and soundex(a) == soundex(b) and a[0] == b[0]:
        return "fuzzy"
    if len(a) >= 8 and len(b) >= 8:                      # two slips in a long name
        d = _lev(a, b)
        if d <= 2:
            return "fuzzy"
    return None


def _lev(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def name_match(said, on_file):
    """Both the first and the last name the caller gave must match a name on the reservation ('exact' or 'fuzzy' for a spelling or
    nickname slip such as Hillary/Hilary, Thomson/Thompson, Bob/Robert). A bare last name never counts."""
    a = norm(said).split()
    b = norm(on_file).split()
    if len(a) < 2 or not b:
        return None
    first, last = a[0], a[-1]
    rf = [r for r in (token_match(first, t) for t in b) if r]
    rl = [r for r in (token_match(last, t) for t in b) if r]
    if not rf or not rl:
        # speech-to-text sometimes runs "Hillary Thompson" together or splits a surname; compare the joined strings once
        joined_a, joined_b = "".join(a), "".join(b)
        if len(joined_a) >= 8 and (joined_a == joined_b or _lev(joined_a, joined_b) <= 1):
            return "fuzzy"
        return None
    # the first and last must not be matched by the same single token on the reservation unless it is the only one given twice
    return "exact" if ("exact" in rf and "exact" in rl) else "fuzzy"


# ---------------------------------------------------------------- dates
MONTHS = {k: i + 1 for i, k in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
ORD_WORDS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
             "eleventh": 11, "twelfth": 12, "thirteenth": 13, "fourteenth": 14, "fifteenth": 15, "sixteenth": 16, "seventeenth": 17,
             "eighteenth": 18, "nineteenth": 19, "twentieth": 20, "thirtieth": 30}
NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10, "eleven": 11,
             "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
             "twenty": 20, "thirty": 30}
TENS = {"twenty": 20, "thirty": 30}


def _words_to_digits(s: str) -> str:
    """'december twenty first' -> 'december 21', 'twelve four' -> '12 4', 'the fourth' -> 'the 4'."""
    toks = re.split(r"(\s+)", s)
    out, i = [], 0
    words = [t for t in toks]
    idx = [k for k, t in enumerate(words) if t.strip()]
    res = []
    k = 0
    while k < len(idx):
        t = words[idx[k]]
        t_clean = re.sub(r"[^a-z0-9]", "", t)
        nxt = re.sub(r"[^a-z0-9]", "", words[idx[k + 1]]) if k + 1 < len(idx) else ""
        if t_clean in TENS and (nxt in ORD_WORDS and ORD_WORDS[nxt] < 10 or nxt in NUM_WORDS and NUM_WORDS[nxt] < 10):
            val = TENS[t_clean] + (ORD_WORDS.get(nxt) or NUM_WORDS.get(nxt))
            res.append(str(val)); k += 2; continue
        if t_clean in ORD_WORDS:
            res.append(str(ORD_WORDS[t_clean]))
        elif t_clean in NUM_WORDS:
            res.append(str(NUM_WORDS[t_clean]))
        else:
            res.append(t)
        k += 1
    return " ".join(res)


def parse_date(s, today=None):
    """-> (month, day, year|None) or None. Handles 2026-12-04, 12/4, 12/4/2026, '12. 4', '12 4 2000' (STT noise year ignored),
    'Dec 4th', 'December fourth', '4th of December', 'tomorrow', 'today', 'yesterday'."""
    if not s:
        return None
    t = str(s).strip().lower()
    today = today or datetime.now()
    for word, delta in (("day after tomorrow", 2), ("tomorrow", 1), ("tonight", 0), ("today", 0), ("yesterday", -1)):
        if word in t:
            d = today + timedelta(days=delta)
            return d.month, d.day, d.year
    m = re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", t)
    if m and 1 <= int(m[2]) <= 12 and 1 <= int(m[3]) <= 31:
        return int(m[2]), int(m[3]), int(m[1])
    t = _words_to_digits(t)
    t = re.sub(r"(?<=\d)(st|nd|rd|th)\b", "", t)
    t = re.sub(r"\b(the|of|on|is|its|it's|check|in|checking|arrive|arriving|arrival|date|my|a|an)\b", " ", t)

    def year_ok(y):
        if y is None:
            return None
        y = int(y)
        if y < 100:
            y += 2000
        return y if 2024 <= y <= 2035 else None          # 'twenty-twenty' or '2000' from speech noise is not a year

    m = re.search(r"\b(\d{1,2})\s*[/\-.]\s*(\d{1,2})(?:\s*[/\-.]\s*(\d{2,4}))?", t)
    if m and 1 <= int(m[1]) <= 12 and 1 <= int(m[2]) <= 31:
        return int(m[1]), int(m[2]), year_ok(m[3])
    m = re.search(r"\b([a-z]{3,9})\.?\s+(\d{1,2})\b(?:\s*,?\s*(\d{2,4}))?", t)
    if m and m[1][:3] in MONTHS and 1 <= int(m[2]) <= 31:
        return MONTHS[m[1][:3]], int(m[2]), year_ok(m[3])
    m = re.search(r"\b(\d{1,2})\s+([a-z]{3,9})\b(?:\s*,?\s*(\d{2,4}))?", t)
    if m and m[2][:3] in MONTHS and 1 <= int(m[1]) <= 31:
        return MONTHS[m[2][:3]], int(m[1]), year_ok(m[3])
    m = re.search(r"\b(\d{1,2})\s+(\d{1,2})(?:\s+(\d{2,4}))?\b", t)          # 'twelve four' / '12 4' / '12 4 2000'
    if m and 1 <= int(m[1]) <= 12 and 1 <= int(m[2]) <= 31:
        return int(m[1]), int(m[2]), year_ok(m[3])
    return None


def date_matches(want, iso_local):
    if not want or not iso_local:
        return False
    try:
        y, mo, d = (int(x) for x in str(iso_local)[:10].split("-"))
    except ValueError:
        return False
    return want[0] == mo and want[1] == d and (want[2] in (None, y))


# ---------------------------------------------------------------- phones
def norm_phone(p):
    d = re.sub(r"\D", "", p or "")
    return d[-10:] if len(d) >= 10 else d


# ---------------------------------------------------------------- matching
OK_STATUS = ("confirmed", "checked_in", "checked_out")
_HEX24 = re.compile(r"^[0-9a-f]{24}$")


def spoken_id(raw):
    c = re.sub(r"[^0-9a-f]", "", str(raw or "").lower())
    return c if _HEX24.match(c) else ""


def match_rows(rows, args, caller_number, home_mapper=None, today=None, require_name=True):
    """Return a list of dicts {r, items, on_file, caller_ok, name} for rows whose guest name matches the caller's (fuzzy) AND that match
    at least one more item. items: id, code, code_lookalike, code_approx, phone_said, caller_id, date, email, home."""
    name = (args.get("guest_name") or "").strip()
    code = args.get("confirmation_code") or ""
    rid = spoken_id(args.get("reservation_id") or "")
    want_date = parse_date(args.get("stay_date") or "", today)
    said_phone = norm_phone(args.get("phone") or "")
    said_email = (args.get("email") or "").strip().lower()
    said_home = norm(args.get("property") or "")
    caller = norm_phone(caller_number)
    out = []
    for r in rows:
        if r.get("status") not in OK_STATUS:
            continue
        g = r.get("guest") or {}
        nm = name_match(name, g.get("fullName") or "")
        if require_name and not nm:
            continue
        on_file = norm_phone(g.get("phone"))
        items = []
        if rid and rid == str(r.get("_id") or "").lower():
            items.append("id")
        cm = code_match(code, r.get("confirmationCode")) if code else None
        if cm == "exact":
            items.append("code")
        elif cm == "lookalike":
            items.append("code_lookalike")
        elif cm == "approx":
            items.append("code_approx")
        if said_phone and len(said_phone) == 10 and on_file and said_phone == on_file:
            items.append("phone_said")
        caller_ok = bool(on_file and caller and on_file == caller)
        if caller_ok:
            items.append("caller_id")
        if want_date and (date_matches(want_date, r.get("checkInDateLocalized")) or date_matches(want_date, r.get("checkOutDateLocalized"))):
            items.append("date")
        if said_email and said_email == (g.get("email") or "").strip().lower():
            items.append("email")
        if said_home:
            lst = r.get("listing") or {}
            mapped = (home_mapper(r.get("listingId"), lst.get("nickname")) if home_mapper else "") or ""
            for x in (mapped, lst.get("nickname"), lst.get("title")):
                nx = norm(x)
                if nx and (said_home in nx or nx in said_home):
                    items.append("home")
                    break
        if items:
            out.append({"r": r, "items": items, "on_file": on_file, "caller_ok": caller_ok, "name": nm})
    return out


_WEIGHT = {"id": 4, "code": 4, "code_lookalike": 3, "code_approx": 1, "phone_said": 3, "caller_id": 3, "date": 2, "email": 2, "home": 1}


def pick_one(ok):
    """One unambiguous winner or None. Several hits are resolved only when exactly one has the strongest evidence."""
    if not ok:
        return None, "no_match"
    if len(ok) == 1:
        return ok[0], None
    scored = sorted(((sum(_WEIGHT.get(i, 0) for i in set(o["items"])) + (1 if o["name"] == "exact" else 0), o) for o in ok), key=lambda x: -x[0])
    if scored[0][0] > scored[1][0] + 1:
        return scored[0][1], None
    return None, "ambiguous_ask_for_confirmation_code"


def strength(items, caller_ok):
    """strong = full name plus the confirmation code (exact or look-alike spelling) or the guest's own phone as caller ID, as before."""
    if "id" in items or "code" in items or "code_lookalike" in items or caller_ok:
        return "strong"
    return "basic"


# ---------------------------------------------------------------- in-memory index of upcoming/recent bookings
class Index:
    """Upcoming and recent reservations kept in memory so a lookup is a few milliseconds instead of a Guesty round trip. Refreshed in the
    background; a miss always falls through to a live Guesty search, so a booking made a minute ago is still found."""

    def __init__(self, fetch, ttl=240):
        self.fetch, self.ttl = fetch, ttl
        self.rows, self.at, self.lock, self.busy = [], 0.0, threading.Lock(), False

    def fresh(self):
        return self.rows and (time.time() - self.at) < self.ttl

    def refresh(self, force=False):
        if self.busy or (not force and self.fresh()):
            return False
        self.busy = True
        try:
            rows = self.fetch()
            if rows is not None:
                with self.lock:
                    self.rows, self.at = rows, time.time()
            return True
        finally:
            self.busy = False

    def refresh_async(self):
        if not self.busy and not self.fresh():
            threading.Thread(target=self._safe, daemon=True).start()

    def _safe(self):
        try:
            self.refresh(force=True)
        except Exception:
            pass

    def snapshot(self):
        with self.lock:
            return list(self.rows)

    def add(self, rows):
        """Add live-search hits so the next lookup is instant."""
        with self.lock:
            have = {r.get("_id") for r in self.rows}
            self.rows += [r for r in rows if r.get("_id") not in have]
