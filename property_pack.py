"""Pre-compiled per-property knowledge pack for the phone agent (Dec 3, 2026).
Built from: Guesty listing data (descriptions, amenities, bed arrangements), Enso listing content (description, house rules, saved replies, upsells, amenities),
the Black Opal property websites, the Black Opal knowledge-base files, and listing photos (captions plus a vision pass, marked 'from photos').
Everything is compiled into in-memory chunks so property_info() answers in a few milliseconds with no live fetch. A daily job rebuilds the live parts
(Guesty + Enso) and keeps the static parts (website, knowledge base, photo notes) from property_static.json. Codes, passwords, Wi-Fi details and lock info are never stored."""
from __future__ import annotations
import json, os, re, html, threading, time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
PACK_FILE = os.path.join(HERE, "property_pack.json")
STATIC_FILE = os.path.join(HERE, "property_static.json")

# key -> Guesty listing ids (first is primary), Enso nickname for listing content, aliases a guest or the model might use
HOMES = {
    "mlk109": {"ids": ["69d6f54dc00b6500141ad0ad", "67c7250dd739fe00189cffcb"], "enso": "MLK 109", "aliases": ["mlk 109", "109", "pink longhorn", "glam getaway", "unit 109"]},
    "mlk108": {"ids": ["69d6f54caafb260014bdb407", "67c72500d30349001244f7db"], "enso": "MLK 108", "aliases": ["mlk 108", "108", "horns hideout", "unit 108"]},
    "mlk202": {"ids": ["67c724f23985db0013d4cd1e"], "enso": "EAS1701 - 202", "aliases": ["mlk 202", "202", "unit 202", "eas1701"]},
    "combo": {"ids": ["6ac924bb01907b00227e1ed4"], "enso": "MLK 108 & 109", "aliases": ["combo", "108 and 109", "both units", "bride tribe", "groom crew"]},
    "cc114": {"ids": ["6ad9250e2601d60013a8d214"], "enso": "114 Captains Cove", "aliases": ["114", "114 captains cove", "lakefront infinity pool", "lake lbj"]},
    "cc106": {"ids": ["67c72538d739fe00189d0217"], "enso": "Captain Cove", "aliases": ["106", "106 captains cove", "captain cove", "lakefront home", "4900"]},
    "enf": {"ids": ["67c724e91d0ce7001642fb78"], "enso": "ENF2312", "aliases": ["2312", "enfield", "2312 enfield", "luxury modern haven"]},
    "comal": {"ids": ["67c7251c2fd71b00123181a4"], "enso": "COM1193", "aliases": ["1193", "comal", "1193 comal", "modern 5br oasis"]},
    "gla": {"ids": ["67c725063ac3080011d1af30"], "enso": "GLA10", "aliases": ["glassier", "10 glassier", "mountain lodge", "carbondale"]},
    "sea": {"ids": ["67c72523cc407c0016d2bd53"], "enso": "SEA5220", "aliases": ["5220", "seawall", "5220 seawall", "san luis", "galveston", "15th floor"]},
    "v113": {"ids": ["67c725143985db0013d4d153"], "enso": "VIL113", "aliases": ["113", "113 village point", "luxe 2br chalet"]},
    "v305": {"ids": ["67c7252d190fe10012fd00b0", "67c725295ae7d0001ab4f474", "67c8a0324343240012b3afb6"], "enso": "VIL305 (1)", "aliases": ["305", "305 village point", "breck luxe"]},
}
ID_TO_KEY = {i: k for k, h in HOMES.items() for i in h["ids"]}

TOPICS = {
    "beds": r"\b(beds?|bedrooms?|king|queen|twin|full[- ]size|bunks?|trundle|sofa ?bed|murphy|mattress|futon|sleeps?|sleeping|crib|pack ?n ?play|cot)\b",
    "bathrooms": r"\b(bath(room)?s?|shower|tub|bathtub|toilet|vanity|ensuite|en suite|soaking)\b",
    "tv": r"\b(tvs?|television|smart tv|streaming|netflix|roku|cable|sound system|stereo|speakers?|soundbar|projector|game console|playstation|xbox|arcade|poker|darts|foosball|pool table|ping ?pong|table tennis|air hockey|board games?|game room)\b",
    "kitchen": r"\b(kitchen|fridge|refrigerator|freezer|ice ?maker|disposal|garbage disposal|stove|oven|fridge|refrigerator|freezer|dishwasher|microwave|coffee|espresso|keurig|kettle|toaster|blender|cookware|dishes|silverware|pots|pans|ice maker|cooking|pantry|wine)\b",
    "parking": r"\b(park(ing)?|garage|driveway|carport|ev charger|street|spaces?|gate)\b",
    "pool": r"\b(pool|hot tub|spa|jacuzzi|swim|infinity|plunge|heated|heat(ing)?)\b",
    "laundry": r"\b(washer|dryer|laundry|iron|ironing|detergent)\b",
    "outdoor": r"\b(patio|yard|backyard|grill|bbq|barbecue|balcony|deck|dock|slip|kayaks?|paddle ?boards?|fire ?pit|porch|lanai|garden|putting|bocce|basketball|outdoor|lake|view)\b",
    "rules": r"\b(rules?|quiet hours?|smoking|parties|party|events?|visitors?|pets?|age|21|25|occupancy|maximum|max guests?|no shoes|trash|noise)\b",
    "checkin": r"\b(check-?in|check-?out|arriv(e|al)|early|late|self check|boarding pass|key|keypad|entry|entrance|access)\b",
    "climate": r"\b(a/?c|air conditioning|heating|thermostat|ceiling fan|fireplace|heat|cooling|hvac)\b",
    "safety": r"\b(smoke|carbon monoxide|fire extinguisher|first aid|safety|fence|camera|security|alarm)\b",
    "family": r"\b(kids?|children|child|toddler|infant|baby|crib|high ?chair|family|pack ?n ?play|playpen)\b",
    "workspace": r"\b(desk|workspace|work space|office|monitor|laptop|remote work)\b",
    "location": r"\b(walk(ing)?|nearby|neighborhood|restaurants?|downtown|distance|miles?|minutes?|stadium|moody|ut\b|slopes?|beach|seawall|shops?)\b",
    "accessibility": r"\b(stairs?|steps?|elevator|accessible|wheelchair|step-free|ground floor|first floor|floor)\b",
    "fees": r"\b(fees?|deposit|waiver|price|cost|\$\d+|tax|cleaning fee|extra guest)\b",
    "upsells": r"\b(upsell|upgrade|early check-?in|late check-?out|pool heat|tip|grocery|chef)\b",
    "troubleshoot": r"\b(not working|broken|won'?t|isn'?t|doesn'?t|stopped|no hot water|hot water|no power|power (is )?out|outage|breaker|tripped|gfci|outlet|disposal|jammed|no signal|input|source|frozen|error|reset|troubleshoot\w*|not cooling|not heating|wifi (is )?down|internet (is )?down|router|modem)\b",
}
TOPIC_RX = {k: re.compile(v, re.I) for k, v in TOPICS.items()}
SYNONYMS = {
    "beds": ["bed arrangement", "bed arrangements", "sleeping arrangement", "sleeping arrangements", "beds", "bedrooms", "bedroom", "who sleeps where", "where do we sleep", "how many beds", "bunk", "sofa bed", "sleeps"],
    "tv": ["tv", "tvs", "television", "where's the tv", "where is the tv", "streaming", "netflix", "cable", "entertainment", "games", "game room", "arcade", "ping pong", "pool table", "foosball", "sound system", "speaker"],
    "bathrooms": ["bathroom", "bathrooms", "shower", "tub", "toilet"],
    "kitchen": ["kitchen", "coffee", "stove", "oven", "dishes", "cookware", "fridge", "dishwasher", "microwave"],
    "parking": ["parking", "park", "garage", "driveway", "where do we park", "ev", "charger"],
    "pool": ["pool", "hot tub", "spa", "jacuzzi", "heated", "swim"],
    "laundry": ["laundry", "washer", "dryer", "iron"],
    "outdoor": ["patio", "yard", "grill", "bbq", "balcony", "deck", "dock", "kayak", "fire pit", "porch", "outdoor", "backyard"],
    "rules": ["rules", "house rules", "quiet hours", "smoking", "pets", "parties", "events", "visitors", "age"],
    "checkin": ["check in", "check-in", "checkout", "check-out", "arrival", "entry"],
    "climate": ["ac", "air conditioning", "heat", "thermostat", "fireplace", "fan"],
    "safety": ["safety", "smoke detector", "fire extinguisher", "first aid", "cameras"],
    "family": ["kids", "children", "baby", "crib", "high chair", "toddler", "family"],
    "workspace": ["desk", "workspace", "work from home", "office"],
    "location": ["nearby", "restaurants", "walk", "neighborhood", "close to", "distance"],
    "accessibility": ["stairs", "elevator", "accessible", "wheelchair", "ground floor"],
    "fees": ["fee", "fees", "deposit", "cost", "price"],
    "upsells": ["upgrade", "upgrades", "upsell", "early check-in price", "late checkout price", "pool heat price"],
    "troubleshoot": ["not working", "broken", "won't", "isn't", "doesn't", "stopped working", "hot water", "no power", "power went out", "power is out", "outage", "breaker", "outlet", "disposal", "jammed", "no signal", "input", "wifi is down", "wifi down", "internet down", "internet is down", "router", "not cooling", "not heating", "troubleshoot", "error code", "reset"],
    "amenities": ["amenities", "what's included", "what is included", "what do you provide", "what's provided", "everything", "features"],
}
SECRET_LINE = re.compile(r"(door|gate|lock|keypad|lockbox|garage|alarm|wifi|wi-fi|network|router|password|passcode|pin|access)\b.{0,40}\b(code|password|passcode|pin|combination)\b|\b(code|password|passcode|pin|combination)\b.{0,25}(is|:)\s*[A-Za-z0-9#*-]{3,}|\b\d{4,8}#?\b.{0,20}\b(code|pin)\b|\b(code|pin)\b.{0,20}\b\d{4,8}#?\b|ssid|wifi password|wi-fi password", re.I)
BAD_REPLY = re.compile(r"do your best|don't include anything not provided|you are an? (ai|assistant)|as an ai|saved reply|instructions? for the ai", re.I)

# early check-in / late checkout / pool heat prices (Enso Guest Services policy as in general-policies.md, Dec 2026). Flat price per approved request.
TIERS = {
    "cc106": {"early": {"10:00": 725, "12:00": 300, "14:00": 200, "15:00": 100}, "late": {"11:00": 100, "12:00": 200, "14:00": 300, "16:00": 725}},
    "cc114": {"early": {"10:00": 550, "12:00": 225, "14:00": 150, "15:00": 75}, "late": {"11:00": 75, "12:00": 150, "14:00": 225, "16:00": 550}},
    "comal": {"early": {"10:00": 450, "12:00": 250, "14:00": 175, "15:00": 100}, "late": {"11:00": 99, "12:00": 250, "14:00": 350, "16:00": 450}},
    "mlk": {"early": {"10:00": 200, "12:00": 150, "14:00": 100, "15:00": 45}, "late": {"11:00": 49, "12:00": 125, "14:00": 150, "16:00": 200}},
    "village": {"early": {"10:00": 300, "12:00": 200, "14:00": 125, "15:00": 59}, "late": {"11:00": 59, "12:00": 125, "14:00": 200, "16:00": 300}},
}
TIERS["enf"] = TIERS["gla"] = TIERS["comal"]
TIERS["mlk108"] = TIERS["mlk109"] = TIERS["mlk202"] = TIERS["mlk"]
TIERS["v113"] = TIERS["v305"] = TIERS["sea"] = TIERS["village"]
# the combined MLK 108 & 109 listing has no tiers on file
# pool heat: 106/114 $150 per day, 3-day minimum ($450); Comal and Enfield $150 for up to 3 days (Enso Pool guidebook), longer stays priced by the team
POOL_HEAT = {"cc106": {"per_day": 150, "min_days": 3}, "cc114": {"per_day": 150, "min_days": 3}, "comal": {"flat": 150, "flat_days": 3}, "enf": {"flat": 150, "flat_days": 3}}
POOL_APP = {"cc106": "ScreenLogic", "comal": "ScreenLogic", "enf": "ScreenLogic", "cc114": "Jandy"}


def pool_heat_price(key, days):
    """(price, needs_team). None price when the home has no heat price or the stay is longer than a flat price covers."""
    h = POOL_HEAT.get(key)
    if not h:
        return None, True
    if "flat" in h:
        return (h["flat"], False) if days <= h["flat_days"] else (None, True)
    return h["per_day"] * max(days, h["min_days"]), False
POOL_SCRIPT = ("We do include heating the hot tub, however utilities are much more costly to heat the pool, so we charge a fee for that, "
               "and it takes about 8 hours to heat it to 88 degrees.")

_LOCK = threading.Lock()
PACK = {"homes": {}, "built_at": None, "source": "none"}
STATUS = {"last_refresh": None, "last_error": None, "refreshes": 0}


def tier_price(key, kind, time_hhmm):
    t = (TIERS.get(key) or {}).get(kind) or {}
    return t.get(time_hhmm)


def _strip(txt):
    t = re.sub(r"(?is)<(script|style|head)[^>]*>.*?</\1>", " ", txt or "")
    t = re.sub(r"(?i)<(br|/p|/li|/h[1-6]|/div|/tr)[^>]*>", "\n", t)
    t = html.unescape(re.sub(r"<[^>]+>", " ", t))
    return re.sub(r"[ \t\u00a0]+", " ", t).strip()


def _sentences(txt):
    out = []
    for para in re.split(r"\n+", txt):
        para = para.strip(" -•*\t")
        if not para:
            continue
        for s in re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", para):
            s = s.strip()
            if len(s) > 2:
                out.append(s)
    return out


def classify(text):
    return [k for k, rx in TOPIC_RX.items() if rx.search(text)]


def _clean_chunk(text):
    text = re.sub(r"\s+", " ", text).strip()
    if SECRET_LINE.search(text) or re.search(r"https?://", text):
        text = re.sub(r"https?://\S+", "", text).strip()
        if SECRET_LINE.search(text):
            return None
    return text if 8 <= len(text) <= 1200 else (text[:1200] if len(text) > 1200 else None)


HEAD_SLEEP = re.compile(r"(sleeping arrangements?|sleeping|bedrooms?( and bathrooms?)?|beds?\b|where you.ll sleep|bed arrangements?|bedroom details)\s*[:\-–—]?", re.I)
HEAD_NEXT = re.compile(r"(amenities|kitchen|outdoor|entertainment|location|parking|house rules|the neighborhood|getting around|check-?in|good to know|notes?|about the|pool|hot tub|family|work-?friendly|laundry|safety|pets)\s*[:\-–—]", re.I)


def sleeping_sections(text, source):
    """Keep a home's own 'Sleeping Arrangements' write-up whole (the sentence chunker would cut bed lists apart)."""
    t = re.sub(r"\s+", " ", _strip(text))
    out = []
    for m in re.finditer(r"(?i)sleeping arrangements?\s*[:\-–—]?|bed arrangements?\s*[:\-–—]?|bedrooms?\s*[:\-–—]\s|comfort for every guest|relax in \d+ designer bedrooms|the residence designed", t):
        seg = t[m.start(): m.start() + 900]
        n = HEAD_NEXT.search(seg, 25)
        if n:
            seg = seg[: n.start()]
        seg = seg.strip()
        if len(seg) > 40 and not SECRET_LINE.search(seg):
            out.append({"t": ["beds"], "x": seg[:900], "s": source + " (sleeping section)"})
    return out


def make_chunks(text, source, extra_topics=(), group=4):
    """Split text into small chunks (a few sentences each), tag topics, drop anything that looks like a code or password."""
    out, buf = [], []
    for s in _sentences(_strip(text)):
        buf.append(s)
        if sum(len(x) for x in buf) > 380 or len(buf) >= group:
            c = _clean_chunk(" ".join(buf)); buf = []
            if c:
                out.append({"t": sorted(set(classify(c)) | set(extra_topics)), "x": c, "s": source})
    if buf:
        c = _clean_chunk(" ".join(buf))
        if c:
            out.append({"t": sorted(set(classify(c)) | set(extra_topics)), "x": c, "s": source})
    return out


BED_NAMES = {"KING_BED": "king bed", "QUEEN_BED": "queen bed", "DOUBLE_BED": "full bed", "SINGLE_BED": "twin bed", "SOFA_BED": "sofa bed", "COUCH": "couch",
             "AIR_MATTRESS": "air mattress", "BUNK_BED": "bunk bed", "FLOOR_MATTRESS": "floor mattress", "TODDLER_BED": "toddler bed", "CRIB": "crib",
             "WATER_BED": "water bed", "HAMMOCK": "hammock", "SMALL_DOUBLE_BED": "small double bed"}


def from_guesty(l):
    """Chunks + facts from one raw Guesty listing."""
    pd = l.get("publicDescription") or {}
    chunks, facts = [], {}
    beds = {}
    for r in l.get("listingRooms") or []:
        for b in r.get("beds") or []:
            nm = BED_NAMES.get(b.get("type"), str(b.get("type", "")).lower().replace("_", " "))
            beds[nm] = beds.get(nm, 0) + int(b.get("quantity") or 1)
    facts = {"sleeps": l.get("accommodates"), "bedrooms": l.get("bedrooms"), "bathrooms": l.get("bathrooms"), "beds": l.get("beds"), "bed_types": beds,
             "check_in": l.get("defaultCheckInTime"), "check_out": l.get("defaultCheckOutTime"), "area_sqft": l.get("areaSquareFeet")}
    cap = f"Sleeps up to {l.get('accommodates')} guests. {l.get('bedrooms')} bedrooms, {l.get('bathrooms')} bathrooms, {l.get('beds')} beds in the listing."
    if beds:
        cap += " Bed types on file: " + ", ".join(f"{n} {k}{'s' if n > 1 else ''}" for k, n in beds.items()) + "."
    chunks.append({"t": ["beds", "bathrooms"], "x": cap, "s": "Guesty"})
    for sec in ("summary", "space", "access", "interactionWithGuests", "notes", "neighborhood", "transit", "houseRules"):
        if pd.get(sec):
            if sec in ("space", "summary", "notes"):
                chunks += sleeping_sections(pd[sec], f"Guesty {sec}")
            extra = ["rules"] if sec == "houseRules" else (["location"] if sec in ("neighborhood", "transit") else [])
            chunks += make_chunks(pd[sec], f"Guesty {sec}", extra)
    am = [a for a in (l.get("amenities") or []) if isinstance(a, str)]
    return chunks, facts, am


def _enso_group(items, prefix):
    g = {}
    for it in items:
        if it["path"].startswith(prefix):
            m = re.match(re.escape(prefix) + r"(\d+)\.(.*)", it["path"])
            if m:
                g.setdefault(int(m.group(1)), []).append((m.group(2), it["text"]))
    return g


def from_enso(items):
    """Chunks + upsells + amenities from one flattened Enso listing-content page (see enso_client.listing_content_safe)."""
    chunks, upsells, am = [], [], []
    for k, txt in sorted((i["path"], i["text"]) for i in items if re.match(r"listing_content\.(description|short_description|rules)\.\d+\.value$", i["path"])):
        src = "Enso " + k.split(".")[1].replace("_", " ")
        if ".rules." not in k:
            chunks += sleeping_sections(txt, src)
        chunks += make_chunks(txt, src, ["rules"] if ".rules." in k else [])
    for i in items:
        if re.match(r"listing_content\.amenities\.\d+\.id$", i["path"]):
            am.append(i["text"].replace("_", " "))
        if i["path"].endswith("policy.smoking_policy"):
            chunks.append({"t": ["rules"], "x": "Smoking: " + i["text"].replace("_", " ") + ".", "s": "Enso policy"})
        if i["path"].endswith("policy.pet_policy.allowed_pets"):
            chunks.append({"t": ["rules"], "x": "Pets: " + i["text"].replace("_", " ") + " (see the pet fee in the policies).", "s": "Enso policy"})
    # saved replies per question type (Enso knowledge): keep real answers, not instructions to the AI
    kn = {}
    for i in items:
        m = re.match(r"listing_content\.knowledge\.([^.]+)\.(\d+)\.properties\.replies\.0\.\d+\.value$", i["path"])
        if m and not BAD_REPLY.search(i["text"]):
            kn.setdefault(m.group(1), []).append(i["text"])
    for cat, vals in kn.items():
        for v in vals:
            chunks += make_chunks(v, "Enso saved reply: " + cat)
    # Enso guidebooks (boarding-pass pages: Pool, Hot Tub, Grill, Parking, Sound System ...). Restaurant and activity guides are skipped here (the KB area files cover those).
    for n, kv in sorted(_enso_group(items, "guidebooks.").items()):
        d = dict(kv)
        name = d.get("properties.main_page.name.0.value") or ""
        if not name or re.search(r"restaurant|things to do|guide to|local|dining|activities", name, re.I):
            continue
        texts = [d.get("properties.main_page.text.0.value"), d.get("properties.preview_text")] + [v for k, v in kv if re.match(r"properties\.components\.\d+\.text\.0\.value$", k)]
        seen_t = set()
        for t in texts:
            t = re.sub(r"\.ql-editor[^{]*\{[^}]*\}|img \{[^}]*\}", " ", t or "")
            tt = _strip(t)
            if len(tt) < 30 or tt[:60] in seen_t:
                continue
            seen_t.add(tt[:60])
            chunks += make_chunks(f"{name}: {tt}", f"Enso guidebook ({name[:40]})", classify(name), group=5)
    for n, kv in sorted(_enso_group(items, "listing_content.upsells.").items()):
        d = dict(kv)
        name = d.get("properties.name.0.value") or d.get("properties.internal_name") or "upsell"
        ptype = d.get("properties.product_type", "")
        desc = _strip(re.sub(r"\.ql-editor[^{]*\{[^}]*\}", " ", d.get("properties.description.0.value") or ""))
        if desc and not desc.lower().startswith("<!doctype") and len(desc) < 600:
            chunks += make_chunks(f"{name}: {desc}", "Enso upsell", ["upsells"])
        opts = []
        for k, v in kv:
            m = re.match(r"properties\.skus\.(\d+)\.name\.0\.value$", k)
            if m:
                t = d.get(f"properties.skus.{m.group(1)}.checkin_time") or d.get(f"properties.skus.{m.group(1)}.checkout_time")
                opts.append({"name": v, "time": t})
        upsells.append({"name": name, "type": ptype, "options": opts})
    return chunks, upsells, am


def guess_features(l):
    """Feature mentions pulled from Guesty photo captions (marked 'from photos')."""
    pats = {"ping pong table": r"ping ?pong|table tennis", "pool table": r"pool table|billiard", "foosball table": r"foosball", "air hockey table": r"air hockey",
            "arcade games": r"arcade", "poker table": r"poker", "darts": r"\bdarts?\b", "fire pit": r"fire ?pit", "grill": r"\bgrill\b|bbq|barbecue", "hot tub": r"hot tub|spa\b",
            "pool": r"\bpool\b(?! table)", "putting green": r"putting green", "bocce court": r"bocce", "basketball court": r"basketball", "game room": r"game room|game wall",
            "garage": r"garage", "elevator": r"elevator", "dock or boat slip": r"\bdock\b|boat slip|wet slip", "EV charger": r"ev charger|electric vehicle", "fireplace": r"fireplace",
            "home office desk": r"\bdesk\b|office", "bunk beds": r"bunk", "kayaks and paddle boards": r"kayak|paddle"}
    found = {}
    for p in l.get("pictures") or []:
        cap = (p.get("caption") or "")
        for name, rx in pats.items():
            if re.search(rx, cap, re.I) and name not in found:
                found[name] = cap[:160]
    return [{"t": classify(f"{n} {c}") or ["outdoor"], "x": f"Photos show: {n} (caption: {c}).", "s": "from photos (Guesty caption)"} for n, c in found.items()]


def detect_amenities(amen, chunks):
    blob = " ".join(amen).lower() + " " + " ".join(c["x"].lower() for c in chunks if c["s"].startswith(("Guesty", "Enso description", "Enso short", "web")))
    has_pool = bool(re.search(r"\b(swimming pool|infinity pool|private pool|plunge pool|pool\b(?! table))", blob)) and bool(
        re.search(r"(^|\W)(pool|plunge pool|infinity pool|swimming pool)(\W|$)", " ".join(amen).lower()) or re.search(r"\b(heated pool|private pool|infinity pool|plunge pool|swimming pool|pool and hot tub|pool, hot tub|pool & hot tub)\b", blob))
    has_hot = bool(re.search(r"hot tub|jacuzzi|\bspa\b", blob))
    return has_pool, has_hot


def build_home(key, guesty_raw=None, enso_items=None, static=None):
    """Compile one home. guesty_raw: raw Guesty listing; enso_items: flattened Enso page items; static: that home's static section."""
    static = static or {}
    chunks, facts, amen, upsells = [], {}, [], []
    if guesty_raw:
        c, facts, am = from_guesty(guesty_raw); chunks += c; amen += am; chunks += guess_features(guesty_raw)
    if enso_items:
        c, upsells, am2 = from_enso(enso_items); chunks += c; amen += am2
    chunks += static.get("kb", []) + static.get("web", []) + static.get("photos", [])
    # de-duplicate by normalized text
    seen, uniq = set(), []
    for c in chunks:
        n = re.sub(r"\W+", " ", c["x"].lower()).strip()
        if n in seen or len(n) < 6:
            continue
        seen.add(n); uniq.append(c)
    amen_clean = sorted({a.strip() for a in amen if a and not SECRET_LINE.search(a)}, key=str.lower)
    has_pool, has_hot = detect_amenities(amen_clean, uniq)
    ov = static.get("overrides", {})
    has_pool = ov.get("has_pool", has_pool); has_hot = ov.get("has_hot_tub", has_hot)
    tiers = TIERS.get(key)
    return {"key": key, "aliases": HOMES[key]["aliases"], "facts": facts, "has_pool": has_pool, "has_hot_tub": has_hot,
            "pool_heat": POOL_HEAT.get(key), "tiers": tiers, "upsells": upsells, "amenities": amen_clean, "chunks": uniq,
            "gaps": static.get("gaps", []), "sources": sorted({c["s"].split(" ")[0] + (" photos" if "photos" in c["s"] else "") for c in uniq})}


def build_all(guesty_by_key, enso_by_key, static):
    homes = {k: build_home(k, guesty_by_key.get(k), enso_by_key.get(k), (static.get("homes") or {}).get(k)) for k in HOMES}
    return {"homes": homes, "built_at": datetime.now(timezone.utc).isoformat()}


def load_static():
    try:
        return json.load(open(STATIC_FILE, encoding="utf8"))
    except (OSError, ValueError):
        return {"homes": {}}


TROUBLE_FILE = os.path.join(HERE, "troubleshooting.json")


def _merge_troubleshooting(homes):
    """Add the guest-safe troubleshooting chunks (troubleshooting.json, Dec 11 2026) to every home, whatever the pack source (file, Redis or refresh)."""
    try:
        tj = json.load(open(TROUBLE_FILE, encoding="utf8"))
    except (OSError, ValueError):
        return homes
    for k, h in homes.items():
        extra = [dict(c, s="Troubleshooting guide (manufacturer manuals)") for c in tj.get("_all", []) + (tj.get("homes") or {}).get(k, [])]
        have = {c["x"] for c in h.get("chunks", [])}
        h["chunks"] = [c for c in h.get("chunks", []) if not c.get("s", "").startswith("Troubleshooting guide")] + [c for c in extra if not SECRET_LINE.search(c["x"])]
    return homes


# Owner-verified Enfield layout. Guesty/Enso/web still say 4 bedrooms because they count the
# open bunk room as a bedroom. Keep this override at pack-load time so a cached pack or the
# daily refresh can't undo it. Other homes are left unchanged.
ENF_SLEEP = (
    "Sleeps up to 11 guests. 3 bedrooms and 2.5 bathrooms, plus an open bunk room with no door "
    "(3 twin bunk beds in a shared sleeping area). Beds: 1 king, 2 queens, 3 twin bunks, 1 queen sleeper sofa."
)
ENF_FACTS = {
    "sleeps": 11, "bedrooms": 3, "bathrooms": 2.5, "beds": 7,
    "bed_types": {"king bed": 1, "queen bed": 2, "twin bunk bed": 3, "queen sleeper sofa": 1},
}
_ENF_TEXT_FIXES = (
    ("Luxury 4BR Haven", "Luxury 3-bedroom Haven"),
    ("4 bedrooms2.5 bathrooms", "3 bedrooms, plus an open bunk room, 2.5 bathrooms "),
    ("a modern 4BR, 2.5BA retreat", "a modern 3-bedroom, 2.5-bath plus open bunk room retreat"),
    ("4-bedroom, 2.5-bath home", "3-bedroom, 2.5-bath plus open bunk room home"),
    ("3-bedroom, 2.5-bath plus bunk room home", "3-bedroom, 2.5-bath home plus an open bunk room with no door"),
    ("Sleeps up to 11 guests. 4 bedrooms, 2.5 bathrooms, 7 beds in the listing. Bed types on file: 1 king bed, 2 queen beds, 1 sofa bed, 3 twin beds.",
     ENF_SLEEP),
    ("Guest Bedrooms: 1 Queen bed and 1 king bed", "Guest Bedrooms: 2 Queen beds"),
    ("Bedrooms: 1 Queen bed and 1 king bed", "Guest Bedrooms: 2 Queen beds"),
    ("Flex Room: 3 Twin bunk beds", "Open bunk room with no door: 3 twin bunk beds in a shared sleeping area"),
    ("Upstairs Lounge: Sleeper sofa for extra guests", "Upstairs Lounge: Queen sleeper sofa for extra guests"),
    ("From photos: A bunk bed in one room.", "From photos: An open bunk room with no door and 3 twin bunk beds in a shared sleeping area."),
    ("A bunk bed in one room.", "An open bunk room with no door and 3 twin bunk beds in a shared sleeping area."),
)
_ENF_STALE_GAPS = frozenset({
    "Bedroom and bed layout aren't documented in Enso or Prohost.",
    "Don't quote a bed count.",
})


def _fix_enf_text(text):
    t = text or ""
    for old, new in _ENF_TEXT_FIXES:
        t = t.replace(old, new)
    return t


def owner_verified_enfield(home):
    """Rewrite one Enfield home dict in place: 3 bedrooms plus an open bunk room, never a 4th bedroom."""
    if not home:
        return home
    facts = dict(home.get("facts") or {})
    facts.update(ENF_FACTS)
    home["facts"] = facts
    for c in home.get("chunks") or []:
        if "x" in c:
            c["x"] = _fix_enf_text(c["x"])
    home["gaps"] = [g for g in (home.get("gaps") or []) if g not in _ENF_STALE_GAPS]
    return home


def set_pack(pack, source):
    homes = _merge_troubleshooting(pack["homes"])
    if "enf" in homes:
        owner_verified_enfield(homes["enf"])
    with _LOCK:
        PACK["homes"] = homes; PACK["built_at"] = pack.get("built_at"); PACK["source"] = source


def load_file():
    try:
        p = json.load(open(PACK_FILE, encoding="utf8"))
        set_pack(p, "file")
        return True
    except (OSError, ValueError):
        return False


def resolve_home(text, listing_id=None):
    """Home key from a verified reservation's listing id, or from words the caller used."""
    if listing_id and listing_id in ID_TO_KEY:
        return ID_TO_KEY[listing_id]
    t = (text or "").lower()
    if not t:
        return None
    best, score = None, 0
    for k, h in HOMES.items():
        for a in h["aliases"]:
            if a in t and len(a) > score:
                best, score = k, len(a)
    if best == "mlk109" and re.search(r"108.{0,12}109|109.{0,12}108|both", t):
        return "combo"
    return best


def topics_for(query):
    q = (query or "").lower()
    found = [t for t, words in SYNONYMS.items() if any(w in q for w in words)]
    return found or [t for t in TOPIC_RX if TOPIC_RX[t].search(q)]


def _score(chunk, topics, words):
    s = sum(3 for t in topics if t in chunk["t"])
    low = chunk["x"].lower()
    s += min(4, sum(len(TOPIC_RX[t].findall(low)) for t in topics if t in TOPIC_RX)) * 0.5
    if chunk["s"].startswith("Troubleshooting guide") and "troubleshoot" in topics:
        s += 6
    if "sleeping section" in chunk["s"] and "beds" in topics:
        s += 6
    s += sum(1 for w in words if w in low)
    if chunk["s"].startswith("from photos"):
        s += 0.5
    return s


# Owner-verified inventory, not channel amenity labels. Keep this override at
# query time so an older cached pack or tomorrow's refresh can't undo it.
HIGH_CHAIR_HOMES = frozenset({"cc106", "cc114", "enf", "comal", "gla", "sea"})
FAMILY_GEAR_RX = re.compile(
    r"\b(?:pack[\W_]*(?:n|and)[\W_]*play|play[\W_]*pen|play[\W_]*yard|playard|"
    r"high[\W_]*chairs?|cribs?|travel[\W_]*cots?)\b", re.I
)


def _family_gear(key):
    if key in HIGH_CHAIR_HOMES:
        return "A high chair and a Pack ’n Play are provided. No separate playpen is provided; a separate crib is not confirmed."
    return "A Pack ’n Play is provided. No high chair or separate playpen is provided; a separate crib is not confirmed."


def query(key, topic_text, limit=7):
    """Answer pack for one home and question. Pure memory; a few milliseconds."""
    h = PACK["homes"].get(key)
    if not h:
        return {"found": False, "reason": "home_not_in_pack"}
    topics = topics_for(topic_text)
    gear_question = bool(FAMILY_GEAR_RX.search(topic_text or ""))
    if gear_question and "family" not in topics:
        topics.append("family")
    words = [w for w in re.findall(r"[a-z0-9']{3,}", (topic_text or "").lower()) if w not in {"the", "and", "for", "have", "does", "what", "where", "how", "many", "there", "any", "your", "with", "that", "this", "are", "you"}]
    out = {"found": True, "topics": topics or ["general"]}
    f = h["facts"]
    if "beds" in topics or "bathrooms" in topics or not topics:
        out["capacity"] = {"sleeps": f.get("sleeps"), "bedrooms": f.get("bedrooms"), "bathrooms": f.get("bathrooms"), "beds": f.get("beds"), "bed_types_on_file": f.get("bed_types")}
        if key == "enf":
            out["capacity"] = {"sleeps": 11, "bedrooms": 3, "bathrooms": 2.5, "beds": 7, "bed_types_on_file": dict(ENF_FACTS["bed_types"])}
    ranked = sorted((c for c in h["chunks"] if not FAMILY_GEAR_RX.search(c["x"])),
                    key=lambda c: -_score(c, topics, words))
    amenities = [a for a in h["amenities"] if not FAMILY_GEAR_RX.search(a)]
    picked = []
    for c in ranked:
        if len(picked) >= limit or _score(c, topics, words) < (3 if topics else 1):
            break
        n = re.sub(r"\W+", " ", c["x"].lower()).strip()
        if any(n[:70] == m[:70] or n in m or m in n for m in (re.sub(r"\W+", " ", p["x"].lower()).strip() for p in picked)):
            continue
        picked.append(c)
    picked = picked or ranked[:3]
    out["facts"] = [{"say": c["x"], "from": c["s"]} for c in picked]
    if key == "enf" and ("beds" in topics or "bathrooms" in topics or not topics):
        out["facts"].insert(0, {"say": ENF_SLEEP, "from": "Owner-verified sleeping layout"})
    show_gear = gear_question or "family" in topics or "amenities" in topics or not topics
    if show_gear:
        out["facts"].insert(0, {"say": _family_gear(key), "from": "Owner-verified family gear"})
    if "amenities" in topics or not topics:
        verified_gear = ["Pack ’n Play"] + (["High chair"] if key in HIGH_CHAIR_HOMES else [])
        out["amenities"] = (verified_gear + amenities)[:80]
    elif topics:
        rxs = [TOPIC_RX[t] for t in topics if t in TOPIC_RX]
        am = [a for a in amenities if any(rx.search(a) for rx in rxs)]
        if am:
            out["amenities_matching"] = am[:25]
    if "upsells" in topics or "fees" in topics:
        out["upsells"] = [{"name": u["name"], "options": [o["name"] for o in u["options"]]} for u in h["upsells"]]
        if h.get("tiers"):
            out["early_checkin_prices"] = h["tiers"]["early"]; out["late_checkout_prices"] = h["tiers"]["late"]
    if "pool" in topics:
        out["has_pool"] = h["has_pool"]; out["has_hot_tub"] = h["has_hot_tub"]
    if not gear_question and (not picked or all(_score(c, topics, words) < 1 for c in picked)):
        out["documented"] = False
    out["gaps"] = [g for g in h["gaps"] if any(t in g.lower() for t in topics + words[:3])][:3]
    return out


def refresh(fetch_guesty, fetch_enso, persist=None):
    """Rebuild the live parts. fetch_guesty(listing_id) -> raw listing; fetch_enso(nickname, guesty_id) -> flattened items. Failures keep the old data for that home."""
    t0 = time.time()
    static = load_static()
    g, e = {}, {}
    errs = []
    for k, h in HOMES.items():
        try:
            g[k] = fetch_guesty(h["ids"][0])
        except Exception as ex:
            errs.append(f"guesty {k} {type(ex).__name__}")
        try:
            e[k] = fetch_enso(h["enso"], h["ids"][0])
        except Exception as ex:
            errs.append(f"enso {k} {type(ex).__name__}")
    old = PACK["homes"]
    new = build_all(g, e, static)
    for k in HOMES:                      # never replace a home with an emptier build because a fetch failed
        if (k not in g or k not in e) and k in old and len(old[k]["chunks"]) > len(new["homes"][k]["chunks"]):
            new["homes"][k] = old[k]
    set_pack(new, "refresh")
    STATUS.update(last_refresh=datetime.now(timezone.utc).isoformat(), last_error="; ".join(errs[:6]) or None, refreshes=STATUS["refreshes"] + 1, ms=int((time.time() - t0) * 1000))
    if persist:
        try:
            persist(new)
        except Exception as ex:
            STATUS["last_error"] = f"persist {type(ex).__name__}"
    return STATUS


def coverage():
    out = {}
    for k, h in PACK["homes"].items():
        tc = {}
        for c in h["chunks"]:
            for t in c["t"]:
                tc[t] = tc.get(t, 0) + 1
        out[k] = {"chunks": len(h["chunks"]), "amenities": len(h["amenities"]), "upsells": len(h["upsells"]), "has_pool": h["has_pool"], "has_hot_tub": h["has_hot_tub"],
                  "sources": h["sources"], "topics": {t: tc.get(t, 0) for t in ("beds", "bathrooms", "tv", "kitchen", "parking", "pool", "laundry", "outdoor", "rules", "checkin", "climate")}}
    return out


def pool_instructions(key, limit=900):
    """Enso/KB pool and spa switching text for a home (guidebook pages named Pool / Hot Tub / Pool and spa panel). Empty string when none is on file."""
    h = PACK["homes"].get(key) or {}
    keep = []
    for c in h.get("chunks", []):
        if (c["s"].startswith("Enso guidebook") and re.search(r"pool|hot tub|spa", c["s"], re.I)) or re.search(r"pool and spa panel|spa-side remote|V picks spa|screenlogic|jandy", c["x"], re.I):
            keep.append(re.sub(r"\s+", " ", c["x"]))
    out, total = [], 0
    for t in keep:
        if total + len(t) > limit:
            break
        out.append(t); total += len(t)
    return " ".join(out)
