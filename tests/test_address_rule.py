"""Address rule (Brooks, Dec 15, 2026): no street address for an unverified caller. Everything local: no Guesty, Enso or network."""
import os, re, sys, unittest
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import server as S

ADDR = re.compile(r"\b\d{1,5}\s+(?:Captains?\s+C(?:ove|v)|Enfield|Comal|Glassier|Village\s+Point|Seawall)\b|\b1701\s+(?:E|East|MLK|Martin)\b|\b4900\s+(?:RM|FM|RR|Ranch)\b|\b1532\b|\b(?:7870[23]|78721|78657|81623|80424|77551)\b", re.I)


def flat(o):
    if isinstance(o, dict):
        return " ".join(flat(v) for v in o.values())
    if isinstance(o, list):
        return " ".join(flat(v) for v in o)
    return str(o)


class AddressRule(unittest.TestCase):
    def setUp(self):
        S.CALLS.clear()
        if not S.PP.PACK.get("homes"):
            S.PP.load_file()
        self.assertTrue(S.PP.PACK.get("homes"), "property pack did not load")

    def test_unverified_property_info_has_no_street_address(self):
        homes = ["106 Captains Cove", "114 Captains Cove", "2312 Enfield", "1193 Comal", "10 Glassier", "5220 Seawall", "113 Village Point", "305 Village Point", "MLK 108", "MLK 109", "MLK 202", "108 and 109"]
        checked = []
        for h in homes:
            for topic in ("what's the address", "parking", "where is it located, directions", "check-in arrival"):
                out = S.property_info("u-" + h, {"property": h, "topic": topic})
                self.assertNotEqual(out.get("reason"), "home_not_in_pack", h)
                checked.append(h)
                txt = flat(out)
                self.assertEqual(ADDR.findall(txt), [], f"{h} / {topic}: address leaked")
                self.assertIn("NOT verified", out.get("address_rule", ""))
                self.assertNotRegex(out["home"], r"\d")
        self.assertEqual(len(checked), len(homes) * 4)

    def test_verified_property_info_keeps_spoken_name(self):
        S.CALLS["v1"] = {"reservation": {"id": "r1", "listing_id": "67c72538d739fe00189d0217", "nickname": "Captain Cove", "strength": "basic"}, "failed": 0}
        out = S.property_info("v1", {"topic": "parking"})
        self.assertEqual(out["home"], "106 Captains Cove")
        self.assertNotIn("address_rule", out)

    def test_unverified_lookup_returns_no_address(self):
        for args in ({"guest_name": "Smith"}, {"guest_name": "Pat Nobody"}):
            out = S.lookup_reservation("u-look", args, "")
            self.assertFalse(out.get("verified"))
            self.assertNotIn("full_address", out)

    def test_full_address_table_covers_every_home(self):
        for lid in S.FULL_ADDRESS:
            self.assertTrue(S.full_address(lid))


if __name__ == "__main__":
    unittest.main()

