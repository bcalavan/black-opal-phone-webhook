"""Offline build of property_static.json (knowledge-base files, websites, photo notes) and property_pack.json from saved Guesty/Enso pulls.
Usage: python3 tools/build_pack_offline.py  (reads /workspace/property-info and the box knowledge-base folder; writes next to server.py)."""
import json, os, re, sys, glob
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import property_pack as P

INFO = "/workspace/property-info"
KB = "/home/box/shared/black-opal/phone-agent/vapi-build/kb"
KB_FILES = {"mlk109": ["property-mlk-109", "area-mlk-109"], "mlk108": ["property-mlk-108", "area-mlk-108"], "mlk202": ["property-mlk-202", "area-mlk-202"],
            "combo": ["property-mlk-108-109-combo", "area-mlk-108-109-combo"], "cc114": ["property-114-captains-cove", "area-114-captains-cove"],
            "cc106": ["property-106-captains-cove", "area-106-captains-cove"], "enf": ["property-enfield-2312", "area-enfield-2312"],
            "comal": ["property-comal-1193", "area-comal-1193"], "gla": ["property-glassier-10", "area-glassier-10"], "sea": ["property-san-luis-5220", "area-san-luis-5220"],
            "v113": ["property-village-point-113", "area-village-point-113"], "v305": ["property-village-point-305", "area-village-point-305"]}
WEB = {"pink-longhorn": "mlk109", "horns-hideout": "mlk108", "guesty-6ac924bb01907b00227e1ed4": "combo", "lake-lbj": "cc114", "lakefront-estate": "cc106",
       "austin-haven": "enf", "austin-oasis": "comal", "mountain-lodge": "gla", "san-luis-residence": "sea", "two-bedroom-chalet": "v113", "breck-luxe": "v305"}
ENSO_FILES = {"mlk109": ("enso-MLK_109.json", "MLK 109"), "mlk108": ("enso-MLK_108.json", "MLK 108 1"), "mlk202": ("enso-EAS1701___202.json", "EAS1701 - 202"),
              "combo": ("enso-MLK_109.json", "MLK 108 & 109"), "cc114": ("enso-114_Captains_Cove.json", "114 Captains Cove"), "cc106": ("enso-Captain_Cove.json", "Captain Cove"),
              "enf": ("enso-ENF2312.json", "ENF2312"), "comal": ("enso-COM1193.json", "COM1193"), "gla": ("enso-GLA10.json", "GLA10"), "sea": ("enso-SEA5220.json", "SEA5220"),
              "v113": ("enso-VIL113.json", "VIL113"), "v305": ("enso-VIL305.json", "VIL305 (1)")}
# Vision pass over the listing photos (contact sheets reviewed Dec 3, 2026). Only things plainly visible.
PHOTOS = {
    "cc106": ["A swimming pool with an artificial putting green beside it.", "A covered outdoor kitchen with a built-in grill and a covered outdoor dining area with a TV.",
              "A foosball table on the covered lanai next to the pool.", "TVs in the living areas and in the bedrooms.", "An elevator inside the home.",
              "A kids' bunk loft bed with a playhouse look in one bedroom.", "An espresso machine in a kitchenette.", "A wet bar with beverage fridges and a neon-lit lounge room.",
              "A washer and dryer in a laundry room.", "A lake view with a dock at the water's edge.", "A detached building by the pool that looks like a pool house or garage."],
    "cc114": ["An infinity pool with a spillover hot tub overlooking the lake.", "A covered boat slip with a dock.", "A foosball table in the main living area.",
              "A garage-style room with large glass doors and a ping pong table.", "A fireplace with a TV in the living room.", "A lake-facing covered patio with seating and a dining table.",
              "A washer and dryer in a laundry room."],
    "comal": ["A swimming pool and hot tub in the backyard with lounge seating.", "A bocce court in the backyard.", "A foosball table by the kitchen and dining area.",
              "TVs in the living room and in the bedrooms.", "A bunk bed in one bedroom and sofa beds in the living areas."],
    "gla": ["A large hot tub in the backyard.", "An air hockey table in the game room.", "A ping pong table in the garage.", "An EV charger in the garage.",
            "A fire pit on the back patio.", "Bunk beds in two bedrooms.", "Both an espresso machine and a drip coffee maker in the kitchen.", "A covered porch with Adirondack chairs and a fireplace in the living room.",
            "A washer and dryer in the laundry room."],
    "enf": ["A small plunge pool with an artificial putting green in the walled backyard.", "An open bunk room with no door and 3 twin bunk beds in a shared sleeping area.", "A stacked washer and dryer.", "A TV in the main living room."],
    "v305": ["A gas fireplace with a TV in the living room.", "A desk with a monitor in a work nook.", "Twin-over-full bunk beds in a bunk room.", "A washer and dryer.", "TVs in the bedrooms."],
}
GAPS = {k: [] for k in KB_FILES}
OVERRIDES = {"mlk202": {"has_pool": False, "has_hot_tub": False}, "mlk108": {"has_pool": False, "has_hot_tub": False}, "mlk109": {"has_pool": False, "has_hot_tub": False},
             "combo": {"has_pool": False, "has_hot_tub": False}, "gla": {"has_pool": False, "has_hot_tub": True}, "v113": {"has_pool": False, "has_hot_tub": True},
             "v305": {"has_pool": False, "has_hot_tub": False}, "sea": {"has_pool": True, "has_hot_tub": True}}


def md_chunks(path, src):
    txt = open(path, encoding="utf8").read()
    out, gaps = [], []
    for sec in re.split(r"\n(?=## )", txt):
        head = sec.split("\n", 1)[0]
        body = sec.split("\n", 1)[1] if "\n" in sec else ""
        body = re.sub(r"\((?:E|P|G|A)(?:,\s*(?:E|P|G|A))*\)", "", body)
        if "known gaps" in head.lower():
            gaps += [s for s in re.split(r"(?<=[.])\s+", re.sub(r"\s+", " ", body).strip()) if len(s) > 10]
            continue
        extra = P.classify(head)
        out += P.make_chunks(body, f"{src} ({head.strip('# ').strip()[:40]})", extra)
    return out, gaps


def web_chunks(name):
    t = open(f"{INFO}/web/{name}.txt", encoding="utf8").read()
    lines = [l.strip() for l in t.split("\n") if len(l.strip()) >= 35 and "Skip to content" not in l and "Booking links" not in l]
    return P.make_chunks("\n".join(lines), "web (blackopalhc.com)")


def main():
    static = {"homes": {}}
    for k, files in KB_FILES.items():
        ch, gaps = [], []
        for f in files:
            c, g = md_chunks(f"{KB}/{f}.md", "KB " + ("area" if f.startswith("area") else "property")); ch += c; gaps += g
        static["homes"][k] = {"kb": ch, "gaps": gaps, "web": [], "photos": [{"t": P.classify(x) or ["outdoor"], "x": "From photos: " + x, "s": "from photos (vision review)"} for x in PHOTOS.get(k, [])]}
    for name, k in WEB.items():
        static["homes"][k]["web"] = web_chunks(name)
    for k, ov in OVERRIDES.items():
        static["homes"][k]["overrides"] = ov
    json.dump(static, open(P.STATIC_FILE, "w"), ensure_ascii=False)
    raw = json.load(open(f"{INFO}/guesty-raw.json"))
    k2g = {"sea": "sea", "v113": "v113", "v305": "v305", "combo": "combo", "mlk108": "mlk108", "mlk109": "mlk109", "mlk202": "mlk202", "cc114": "cc114", "cc106": "cc106", "enf": "enf", "comal": "comal", "gla": "gla"}
    g = {k: raw[v] for k, v in k2g.items()}
    e = {}
    for k, (f, nick) in ENSO_FILES.items():
        d = json.load(open(f"{INFO}/{f}"))
        pg = [p for p in d["pages"] if any(i["path"] == "listing.nickname" and i["text"] == nick for i in p["items"])]
        if pg:
            e[k] = pg[0]["items"]
    pack = P.build_all(g, e, static)
    json.dump(pack, open(P.PACK_FILE, "w"), ensure_ascii=False)
    P.set_pack(pack, "file")
    print(json.dumps(P.coverage(), indent=0)[:6000])


if __name__ == "__main__":
    main()
