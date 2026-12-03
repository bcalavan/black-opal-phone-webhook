"""Offline tests for reservation matching and the lookup_reservation tool (no network, no Guesty).
Run: python3 -m unittest discover -s tests -v   (from the repo root)"""
import json, os, sys, unittest
from datetime import datetime
os.environ.update(MESSAGES_LOG="/tmp/test-res-messages.jsonl", VAPI_WEBHOOK_SECRET="x", ENSO_PROVIDER="stub", ENSO_STUB_FILE="/tmp/test-res-stub.json")
for k in ("ALLOW_WRITES", "LOCK_TOOLS_ENABLED", "KILL_SWITCH"):
    os.environ.pop(k, None)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import reslookup as R

TODAY = datetime(2026, 12, 3)


def row(i, code, name, phone, ci, co, status="confirmed", nick="MLK 109", email=""):
    return {"_id": i, "status": status, "confirmationCode": code, "listingId": "L" + i[:3], "checkInDateLocalized": ci + "T15:00:00",
            "checkOutDateLocalized": co + "T11:00:00", "source": "HomeAway US", "guestsCount": 2,
            "guest": {"fullName": name, "phone": phone, "email": email}, "listing": {"nickname": nick, "title": nick}}


ROWS = [
    row("6b0a116e45086a67616436c0", "HA-OkFT36z", "Hilary Thompson", "+1 (985) 360-8570", "2026-12-04", "2026-12-07"),
    row("aaaaaaaaaaaaaaaaaaaaaaa1", "HM9F3MMBK5", "Ben Thompson", "+15125550101", "2026-12-04", "2026-12-06", nick="Comal"),
    row("aaaaaaaaaaaaaaaaaaaaaaa2", "HMEECAEP8K", "Kenda Thompson", "+15125550102", "2026-12-20", "2026-12-23", nick="Captain Cove"),
    row("aaaaaaaaaaaaaaaaaaaaaaa3", "1631552443", "Kim Hill", "+15125550103", "2026-12-04", "2026-12-05", nick="Captain Cove"),
    row("aaaaaaaaaaaaaaaaaaaaaaa4", "HA-vAUwpaS", "Derek Hilley", "+15125550104", "2026-12-09", "2026-12-12", nick="Captain Cove"),
    row("aaaaaaaaaaaaaaaaaaaaaaa5", "HMCANCEL01", "Hilary Thompson", "+19853608570", "2026-12-04", "2026-12-05", status="canceled"),
]
HILARY = ROWS[0]


def m(args, caller="", rows=ROWS):
    return R.match_rows(rows, args, caller, today=TODAY)


class Codes(unittest.TestCase):
    def test_exact_ignoring_dash_case(self):
        self.assertEqual(R.code_match("ha-okft36z", "HA-OkFT36z"), "exact")
        self.assertEqual(R.code_match("HAOKFT36Z", "HA-OkFT36z"), "exact")

    def test_zero_vs_letter_o(self):       # the Dec 3 failure: caller/STT said zero, Guesty has the letter O
        self.assertEqual(R.code_match("ha0kft36z", "HA-OkFT36z"), "lookalike")

    def test_spoken_letters_and_digits(self):
        self.assertEqual(R.canonical("H A 0 K F T 3 6 Z"), "HA0KFT36Z")
        self.assertEqual(R.canonical("h a oh k f t three six z"), "HAOKFT36Z")
        self.assertEqual(R.code_match("hotel alpha zero kilo foxtrot tango three six zulu", "HA-OkFT36z"), "lookalike")
        self.assertEqual(R.canonical("double three"), "33")
        self.assertEqual(R.code_match("H M 9 F 3 M M B K 5", "HM9F3MMBK5"), "exact")

    def test_prefix_left_off(self):
        self.assertEqual(R.code_match("0KFT36Z", "HA-OkFT36z"), "lookalike")

    def test_one_char_off_is_only_approx(self):
        self.assertEqual(R.code_match("HM9F3MMBK6", "HM9F3MMBK5"), "approx")
        self.assertIsNone(R.code_match("HM9F3XXXX5", "HM9F3MMBK5"))

    def test_unrelated(self):
        self.assertIsNone(R.code_match("ZZZ999", "HA-OkFT36z"))
        self.assertIsNone(R.code_match("", "HA-OkFT36z"))

    def test_query_values_cover_dash_and_o_flip(self):
        v = [x.upper() for x in R.code_query_values("ha0kft36z")]
        self.assertIn("HA-OKFT36Z", v)
        self.assertIn("HA-0KFT36Z", v)


class Names(unittest.TestCase):
    def test_spelling_slip(self):
        self.assertEqual(R.name_match("Hillary Thompson", "Hilary Thompson"), "fuzzy")
        self.assertEqual(R.name_match("Hilary Thomson", "Hilary Thompson"), "fuzzy")

    def test_exact_and_nickname(self):
        self.assertEqual(R.name_match("hilary thompson", "Hilary Thompson"), "exact")
        self.assertEqual(R.name_match("Bob Smith", "Robert Smith"), "fuzzy")

    def test_last_name_only_never_counts(self):
        self.assertIsNone(R.name_match("Thompson", "Hilary Thompson"))

    def test_different_people(self):
        self.assertIsNone(R.name_match("Pat Nobody", "Hilary Thompson"))
        self.assertIsNone(R.name_match("Hilary Jones", "Hilary Thompson"))
        self.assertIsNone(R.name_match("Ben Thompson", "Kenda Thompson"))


class Dates(unittest.TestCase):
    def test_formats(self):
        for s in ("12. 4", "12 4", "12/4", "12-4", "December 4", "December 4th", "december fourth", "4th of December", "Dec 4", "twelve four"):
            self.assertEqual(R.parse_date(s, TODAY)[:2], (12, 4), s)

    def test_stt_noise_year_ignored(self):
        self.assertEqual(R.parse_date("12 4 2000", TODAY), (12, 4, None))
        self.assertEqual(R.parse_date("12/4/2026", TODAY), (12, 4, 2026))
        self.assertEqual(R.parse_date("2026-12-04", TODAY), (12, 4, 2026))

    def test_relative(self):
        self.assertEqual(R.parse_date("tomorrow", TODAY), (12, 4, 2026))
        self.assertEqual(R.parse_date("today", TODAY), (12, 3, 2026))

    def test_garbage(self):
        self.assertIsNone(R.parse_date("", TODAY))
        self.assertIsNone(R.parse_date("soon", TODAY))

    def test_match(self):
        self.assertTrue(R.date_matches((12, 4, None), "2026-12-04T15:00:00"))
        self.assertFalse(R.date_matches((12, 5, None), "2026-12-04T15:00:00"))
        self.assertFalse(R.date_matches((12, 4, 2025), "2026-12-04T15:00:00"))


class Matching(unittest.TestCase):
    def one(self, args, caller=""):
        pick, why = R.pick_one(m(args, caller))
        return pick, why

    def test_dec3_regression_name_and_code_as_heard(self):
        pick, why = self.one({"guest_name": "Hillary Thompson", "confirmation_code": "ha0kft36z"})
        self.assertIsNone(why)
        self.assertEqual(pick["r"]["_id"], HILARY["_id"])
        self.assertEqual(R.strength(pick["items"], pick["caller_ok"]), "strong")

    def test_dec3_regression_name_and_phone_as_heard(self):
        pick, why = self.one({"guest_name": "Hillary Thompson", "phone": "9853608570"})
        self.assertEqual(pick["r"]["_id"], HILARY["_id"])
        self.assertEqual(R.strength(pick["items"], pick["caller_ok"]), "basic")      # a said phone is not caller ID

    def test_dec3_regression_name_and_date_as_heard(self):
        pick, why = self.one({"guest_name": "Hillary Thompson", "stay_date": "12. 4"})
        self.assertEqual(pick["r"]["_id"], HILARY["_id"])
        self.assertIn("date", pick["items"])

    def test_caller_id_is_strong(self):
        pick, why = self.one({"guest_name": "Hilary Thompson"}, caller="+19853608570")
        self.assertEqual(pick["r"]["_id"], HILARY["_id"])
        self.assertEqual(R.strength(pick["items"], pick["caller_ok"]), "strong")

    def test_guesty_id(self):
        pick, why = self.one({"guest_name": "Hilary Thompson", "reservation_id": "6B0A116E45086A67616436C0"})
        self.assertIn("id", pick["items"])
        self.assertEqual(R.strength(pick["items"], pick["caller_ok"]), "strong")

    def test_tomorrow(self):
        pick, why = self.one({"guest_name": "Hilary Thompson", "stay_date": "tomorrow"})
        self.assertEqual(pick["r"]["_id"], HILARY["_id"])

    def test_wrong_name_right_code_fails(self):
        pick, why = self.one({"guest_name": "Pat Nobody", "confirmation_code": "HA-OkFT36z"})
        self.assertIsNone(pick)

    def test_last_name_only_fails(self):
        self.assertIsNone(self.one({"guest_name": "Thompson", "confirmation_code": "HA-OkFT36z"})[0])

    def test_wrong_code_no_other_item_fails(self):
        self.assertIsNone(self.one({"guest_name": "Hilary Thompson", "confirmation_code": "ZZZ999"})[0])

    def test_name_alone_never_verifies(self):
        self.assertIsNone(self.one({"guest_name": "Hilary Thompson"})[0])

    def test_canceled_is_skipped(self):
        only_cancel = [ROWS[-1]]
        self.assertEqual(R.match_rows(only_cancel, {"guest_name": "Hilary Thompson", "stay_date": "12/4"}, "", today=TODAY), [])

    def test_two_thompsons_same_day_resolved_by_name(self):
        pick, why = self.one({"guest_name": "Ben Thompson", "stay_date": "12/4"})
        self.assertEqual(pick["r"]["_id"], ROWS[1]["_id"])

    def test_ambiguous_when_two_equal_hits(self):
        twin = dict(HILARY, _id="bbbbbbbbbbbbbbbbbbbbbbb1", confirmationCode="HA-TWIN001")
        ok = R.match_rows([HILARY, twin], {"guest_name": "Hilary Thompson", "stay_date": "12/4"}, "", today=TODAY)
        self.assertEqual(R.pick_one(ok)[1], "ambiguous_ask_for_confirmation_code")

    def test_code_beats_date_when_two_hits(self):
        twin = dict(HILARY, _id="bbbbbbbbbbbbbbbbbbbbbbb1", confirmationCode="HA-TWIN001")
        ok = R.match_rows([HILARY, twin], {"guest_name": "Hilary Thompson", "stay_date": "12/4", "confirmation_code": "HA-OkFT36z"}, "", today=TODAY)
        self.assertEqual(R.pick_one(ok)[0]["r"]["_id"], HILARY["_id"])

    def test_approx_code_is_basic_not_strong(self):
        pick, _ = self.one({"guest_name": "Ben Thompson", "confirmation_code": "HM9F3MMBK6"})
        self.assertEqual(R.strength(pick["items"], pick["caller_ok"]), "basic")


class ToolLevel(unittest.TestCase):
    """lookup_reservation end to end with Guesty and the index faked."""

    @classmethod
    def setUpClass(cls):
        import server as S
        cls.S = S

    def setUp(self):
        S = self.S
        S.CALLS.clear(); S.PREWARM = False
        self.live_calls = []
        S.INDEX.rows, S.INDEX.at = list(ROWS), 10 ** 12          # fresh: no refresh, no network
        S.INDEX.refresh_async = lambda: None
        S.INDEX.ttl = 10 ** 9
        self._guesty = S.guesty

        def fake(method, path, body=None):
            self.live_calls.append(path)
            return {"results": []}
        S.guesty = fake

    def tearDown(self):
        self.S.guesty = self._guesty

    def test_index_hit_makes_no_guesty_call(self):
        out = self.S.lookup_reservation("c1", {"guest_name": "Hillary Thompson", "confirmation_code": "ha0kft36z"}, "+15550000000")
        self.assertTrue(out["verified"])
        self.assertEqual(out["verification_strength"], "strong")
        self.assertEqual(self.live_calls, [])
        self.assertEqual(self.S.CALLS["c1"]["reservation"]["id"], HILARY["_id"])

    def test_index_miss_falls_back_to_live_search(self):
        fresh = row("cccccccccccccccccccccc01", "HM0LIVE001", "Sam Rivera", "+15125550199", "2026-12-30", "2027-01-02")
        calls = self.live_calls

        def fake(method, path, body=None):
            calls.append(path)
            return {"results": [fresh]} if "HM0LIVE001" in path.upper() or "Rivera" in path or "Rive" in path else {"results": []}
        self.S.guesty = fake
        out = self.S.lookup_reservation("c2", {"guest_name": "Sam Rivera", "confirmation_code": "hm0live001"}, "")
        self.assertTrue(out["verified"], out)
        self.assertTrue(calls, "expected a live Guesty search")
        self.assertTrue(any(r["_id"] == fresh["_id"] for r in self.S.INDEX.snapshot()), "live hit is added to the index")

    def test_no_match_counts_failure_and_guides_the_model(self):
        out = self.S.lookup_reservation("c3", {"guest_name": "Pat Nobody", "confirmation_code": "ZZZ999"}, "")
        self.assertFalse(out["verified"])
        self.assertEqual(out["reason"], "no_match")
        self.assertIn("say", out)
        self.assertEqual(self.S.CALLS["c3"]["failed"], 1)

    def test_name_misspelled_beyond_fuzzy_asks_for_spelling(self):
        out = self.S.lookup_reservation("c4", {"guest_name": "Hannah Tompkins", "confirmation_code": "HA-OkFT36z"}, "")
        self.assertFalse(out["verified"])
        self.assertIn("spell", out["say"])

    def test_full_name_still_required(self):
        out = self.S.lookup_reservation("c5", {"guest_name": "Thompson", "confirmation_code": "HA-OkFT36z"}, "")
        self.assertEqual(out["reason"], "need_full_name")

    def test_no_pii_in_result_beyond_minimum(self):
        out = self.S.lookup_reservation("c6", {"guest_name": "Hilary Thompson", "stay_date": "12/4"}, "")
        blob = json.dumps(out)
        self.assertNotIn("985", blob)               # phone digits
        self.assertNotIn("360-8570", blob)
        self.assertEqual(out["phone_on_file_last2"], "70")

    def test_five_failures_lock_out(self):
        for _ in range(5):
            self.S.lookup_reservation("c7", {"guest_name": "Pat Nobody", "confirmation_code": "ZZZ999"}, "")
        self.assertEqual(self.S.lookup_reservation("c7", {"guest_name": "Hilary Thompson", "stay_date": "12/4"}, "")["reason"], "too_many_attempts")

    def test_write_flags_untouched(self):
        for k in ("ALLOW_WRITES", "LOCK_TOOLS_ENABLED"):
            self.assertNotEqual(os.environ.get(k), "1")


if __name__ == "__main__":
    unittest.main()
