"""Property pack, pool heat, Stripe upsell links and the Stripe webhook (Dec 3, 2026). All faked: no Guesty, Stripe, Enso or network."""
import json, os, sys, time, hmac, unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import server as S
import property_pack as PP
from test_checkin_flow import Base, RSV

COMBO, CC106, CC114, COMAL, MLK109, GLA = "6ac924bb01907b00227e1ed4", "67c72538d739fe00189d0217", "6ad9250e2601d60013a8d214", "67c7251c2fd71b00123181a4", "69d6f54dc00b6500141ad0ad", "67c725063ac3080011d1af30"


class Up(Base):
    def setUp(self):
        super().setUp()
        PP.load_file()
        os.environ.update(STRIPE_UPSELL_LINKS_ENABLED="1", POOL_HEAT_LINK_ENABLED="1", GUESTY_TIME_UPDATE_ENABLED="1", STRIPE_SECRET_KEY="sk_test_x", STRIPE_WEBHOOK_SECRET="whsec_x")
        self.sent, self.stripe = [], []
        self.puts = []
        orig = S.guesty

        def g(method, path, body=None):
            if method == "POST" and "send-message" in path:
                self.sent.append(body); return {"status": 200, "_id": "m"}
            if method == "PUT":
                self.puts.append((path, body)); return {}
            return orig(method, path, body)
        S.guesty = g
        self.pl = lambda name, amt, meta: (self.stripe.append((name, amt, meta)) or ("https://buy.stripe.com/test_x", "plink_1"))
        mock.patch.object(S, "stripe_payment_link", lambda name, amt, meta: self.pl(name, amt, meta)).start()
        mock.patch.object(S, "_guest_contact", lambda rsv: ("+15125550170", "g@example.com", "Guest")).start()
        mock.patch.object(S, "_within_30_min", lambda rsv, kind, t: False).start()

    def rsv(self, lid=MLK109, nick="MLK 109", ci="2026-12-20", co="2026-12-23"):
        S.CALLS["c1"]["reservation"].update(listing_id=lid, nickname=nick, check_in=ci, check_out=co)


class Pack(unittest.TestCase):
    def setUp(self):
        PP.load_file()

    def test_all_twelve_homes_have_beds_and_fast_answers(self):
        self.assertEqual(len(PP.PACK["homes"]), 12)
        for k in PP.HOMES:
            t = time.time(); r = PP.query(k, "bed arrangements"); self.assertLess(time.time() - t, 0.2)
            self.assertTrue(r["found"] and r["facts"], k)
            self.assertIn("beds", r["topics"])

    def test_synonyms(self):
        for q in ("sleeping arrangements", "how many beds", "bedrooms", "where's the TV"):
            self.assertTrue(PP.topics_for(q), q)
        self.assertIn("tv", PP.topics_for("where's the TV"))

    def test_no_codes_in_pack(self):
        blob = json.dumps(PP.PACK["homes"])
        import re
        self.assertFalse(re.search(r"gate code (is|:)|door code (is|:)|wifi password|ssid", blob, re.I))
        self.assertNotIn("SECRETTOKEN", blob)

    def test_pool_flags(self):
        H = PP.PACK["homes"]
        for k in ("cc106", "cc114", "comal", "enf"):
            self.assertTrue(H[k]["has_pool"], k)
        for k in ("mlk109", "mlk108", "mlk202", "combo", "gla", "v113", "v305"):
            self.assertFalse(H[k]["has_pool"], k)
        self.assertTrue(H["gla"]["has_hot_tub"]); self.assertFalse(H["mlk109"]["has_hot_tub"])

    def test_pool_heat_price(self):
        self.assertEqual(PP.pool_heat_price("cc106", 3), (450, False)); self.assertEqual(PP.pool_heat_price("cc114", 5), (750, False))
        self.assertEqual(PP.pool_heat_price("comal", 3), (150, False)); self.assertEqual(PP.pool_heat_price("comal", 4), (None, True))
        self.assertEqual(PP.pool_heat_price("gla", 3), (None, True))

    def test_pool_instructions_for_106(self):
        self.assertIn("switch V back to Pool", PP.pool_instructions("cc106"))

    def test_speaks_i_d(self):
        self.assertNotRegex(json.dumps(S.speakable({"x": "photo ID upload"})), r"\bID\b")

    def test_enfield_has_three_bedrooms_plus_open_bunk_room(self):
        enf = PP.PACK["homes"]["enf"]
        self.assertEqual(enf["facts"]["bedrooms"], 3)
        self.assertEqual(enf["facts"]["bathrooms"], 2.5)
        self.assertEqual(enf["facts"]["sleeps"], 11)
        r = PP.query("enf", "how many bedrooms and beds")
        self.assertEqual(r["capacity"]["bedrooms"], 3)
        self.assertEqual(r["capacity"]["bathrooms"], 2.5)
        self.assertEqual(r["capacity"]["sleeps"], 11)
        blob = json.dumps({"facts": enf["facts"], "chunks": enf["chunks"], "gaps": enf["gaps"], "answer": r})
        self.assertNotRegex(blob, r"4 bedrooms|4BR|4-bedroom|Luxury 4BR")
        self.assertIn("open bunk room", blob.lower())
        self.assertIn("no door", blob.lower())
        combo = PP.query("combo", "how many bedrooms")
        self.assertEqual(PP.PACK["homes"]["combo"]["facts"]["bedrooms"], 4)
        self.assertEqual(combo["capacity"]["bedrooms"], 4)


class PropertyInfo(Up):
    def test_defaults_to_the_verified_home(self):
        self.rsv(GLA, "GLA10")
        out = S.property_info("c1", {"topic": "bed arrangements"})
        self.assertEqual(out["home"], "10 Glassier"); self.assertTrue(out["facts"])

    def test_names_a_home_without_a_call(self):
        out = S.property_info("none", {"topic": "TV", "property": "2312 Enfield"})
        self.assertEqual(out["home"], "the home in Old West Austin")      # unverified caller: area only (address rule, Dec 15)
        self.assertTrue(out["facts"])

    def test_no_pool_home_says_so(self):
        self.rsv(MLK109)
        self.assertIn("no pool", S.property_info("c1", {"topic": "pool"})["say"])


class PoolHeat(Up):
    def test_no_pool_no_mention(self):
        self.rsv(MLK109)
        out = S.pool_heat("c1", {})
        self.assertFalse(out["applicable"]); self.assertIn("don't mention", out["say"])

    def test_script_exact_for_pool_home(self):
        self.rsv(CC106, "Captain Cove")
        out = S.pool_heat("c1", {})
        self.assertEqual(out["say_exactly"], PP.POOL_SCRIPT); self.assertIn("8 hours to heat it to 88 degrees", out["say_exactly"])

    def test_link_sent_at_106_with_all_instructions(self):
        self.rsv(CC106, "Captain Cove")
        out = S.pool_heat("c1", {"action": "send_link", "method": "sms"})
        self.assertTrue(out["sent"]); self.assertEqual(out["price"], 450)
        self.assertEqual(self.stripe[0][2]["type"], "pool_heat")
        body = " ".join(m["body"] for m in self.sent)
        for need in ("ScreenLogic", "switch back to pool heat", "88 F", "104 F", "morning of your arrival", "https://buy.stripe.com"):
            self.assertIn(need, body)
        self.assertNotIn("1975", body)

    def test_114_uses_jandy(self):
        self.rsv(CC114, "114 Captains Cove")
        S.pool_heat("c1", {"action": "send_link"})
        self.assertIn("Jandy", " ".join(m["body"] for m in self.sent))

    def test_long_stay_at_comal_goes_to_team(self):
        self.rsv(COMAL, "COM1193")
        out = S.pool_heat("c1", {"action": "send_link", "days": 5})
        self.assertTrue(out["flagged"]); self.assertEqual(self.sent, [])

    def test_key_missing_flags_instead_of_sending(self):
        os.environ["STRIPE_SECRET_KEY"] = ""
        self.rsv(CC106, "Captain Cove")
        out = S.pool_heat("c1", {"action": "send_link"})
        self.assertEqual(out["reason"], "links_off"); self.assertEqual(self.sent, []); self.assertTrue(S.FLAGS[-1]["urgent"])

    def test_inside_24_hours_needs_team(self):
        self.rsv(CC106, "Captain Cove", ci=time.strftime("%Y-%m-%d"), co="2099-01-01")
        self.assertEqual(S.pool_heat("c1", {"action": "send_link"})["reason"], "needs_team")


class UpsellLinks(Up):
    def test_early_checkin_link_sent(self):
        self.rsv()
        out = S.create_payment_link("c1", {"kind": "early_checkin", "time": "12 PM", "method": "sms"})
        self.assertTrue(out["sent"]); self.assertEqual(out["price"], 150)
        m = self.stripe[0][2]; self.assertEqual((m["type"], m["new_time"], m["reservation_id"]), ("early_checkin", "12:00", "r1"))
        self.assertNotIn("15 minutes", out["say"])

    def test_close_time_mentions_code_delay(self):
        self.rsv()
        S._within_30_min = lambda rsv, kind, t: True
        self.assertIn("15 minutes", S.create_payment_link("c1", {"kind": "early_checkin", "time": "3pm"})["say"])

    def test_late_checkout_link(self):
        self.rsv()
        out = S.create_payment_link("c1", {"kind": "late_checkout", "time": "12:00"})
        self.assertTrue(out["sent"]); self.assertEqual(out["price"], 125)

    def test_106_and_114_no_link_urgent(self):
        for lid, nick in ((CC106, "Captain Cove"), (CC114, "114 Captains Cove")):
            self.rsv(lid, nick)
            out = S.create_payment_link("c1", {"kind": "early_checkin", "time": "12:00"})
            self.assertTrue(out["urgent"]); self.assertEqual(self.stripe, []); self.assertIn("cleaners and management", out["say"])

    def test_back_to_back_no_link(self):
        self.rsv(); self.turnover = [{"_id": "x"}]
        out = S.create_payment_link("c1", {"kind": "early_checkin", "time": "12:00"})
        self.assertEqual(out["reason"], "back_to_back"); self.assertEqual(self.sent, [])

    def test_unlisted_time_offers_options(self):
        self.rsv()
        out = S.create_payment_link("c1", {"kind": "early_checkin", "time": "1 PM"})
        self.assertEqual(out["reason"], "pick_a_listed_time"); self.assertIn("12 PM", out["options"])

    def test_combo_has_no_tiers(self):
        self.rsv(COMBO, "MLK 108 & 109")
        self.assertEqual(S.create_payment_link("c1", {"kind": "early_checkin", "time": "12:00"})["reason"], "no_price_tiers")

    def test_needs_strong_verification(self):
        self.rsv(); S.CALLS["c1"]["reservation"]["strength"] = "basic"
        self.assertEqual(S.create_payment_link("c1", {"kind": "early_checkin", "time": "12:00"})["reason"], "needs_stronger_verification")

    def test_flag_off_or_no_key_flags(self):
        self.rsv(); os.environ["STRIPE_UPSELL_LINKS_ENABLED"] = "0"
        out = S.create_payment_link("c1", {"kind": "early_checkin", "time": "12:00"})
        self.assertEqual(out["reason"], "links_off"); self.assertEqual(self.sent, []); self.assertIn("sent shortly", out["say"])

    def test_duplicate_link_is_reused(self):
        self.rsv()
        S.create_payment_link("c1", {"kind": "early_checkin", "time": "12:00"}); S.create_payment_link("c1", {"kind": "early_checkin", "time": "12:00"})
        self.assertEqual(len(self.stripe), 1)


class StripeWebhook(Up):
    def sess(self, **kw):
        s = {"id": "cs_1", "payment_status": "paid", "amount_total": 15000, "metadata": {"type": "early_checkin", "reservation_id": "r1", "new_time": "12:00"}}
        s.update(kw); return s

    def setUp(self):
        super().setUp()
        import events
        events._SEEN.clear(); mock.patch.object(events, "_ext", lambda: False).start()
        mock.patch.object(S, "_g_rows", lambda path: [{"confirmationCode": "HA-OkFT36z", "listing": {"nickname": "MLK 109"}, "listingId": MLK109, "checkInDateLocalized": "2026-12-20", "checkOutDateLocalized": "2026-12-23",
                                                       "plannedArrival": "12:00", "plannedDeparture": "12:00", "status": "confirmed"}]).start()

    def test_signature(self):
        raw = b'{"a":1}'; t = int(time.time())
        sig = hmac.new(b"whsec_x", f"{t}.".encode() + raw, "sha256").hexdigest()
        self.assertTrue(S.verify_stripe_signature(raw, f"t={t},v1={sig}", "whsec_x"))
        self.assertFalse(S.verify_stripe_signature(raw, f"t={t},v1={'0' * 64}", "whsec_x"))
        self.assertFalse(S.verify_stripe_signature(raw, f"t={t - 4000},v1={sig}", "whsec_x"))
        self.assertFalse(S.verify_stripe_signature(b'{"a":2}', f"t={t},v1={sig}", "whsec_x"))

    def test_paid_early_updates_guesty_and_flags(self):
        out = S.apply_paid_upsell(self.sess())
        self.assertTrue(out["updated"]); self.assertEqual(self.puts[0], ("/v1/reservations/r1", {"plannedArrival": "12:00"}))
        self.assertTrue(S.FLAGS[-1]["urgent"]); self.assertIn("PAID $150.00", S.FLAGS[-1]["text"])
        self.assertIn("lock code window", S.FLAGS[-1]["text"])

    def test_paid_late_updates_departure(self):
        S.apply_paid_upsell(self.sess(metadata={"type": "late_checkout", "reservation_id": "r1", "new_time": "12:00"}))
        self.assertEqual(self.puts[0][1], {"plannedDeparture": "12:00"})

    def test_idempotent(self):
        S.apply_paid_upsell(self.sess()); out = S.apply_paid_upsell(self.sess())
        self.assertTrue(out["duplicate"]); self.assertEqual(len(self.puts), 1)

    def test_guesty_flag_off_flags_by_hand(self):
        os.environ["GUESTY_TIME_UPDATE_ENABLED"] = "0"
        out = S.apply_paid_upsell(self.sess())
        self.assertFalse(out["updated"]); self.assertEqual(self.puts, []); self.assertIn("by hand", S.FLAGS[-1]["text"])

    def test_unpaid_and_foreign_sessions_ignored(self):
        self.assertFalse(S.apply_paid_upsell(self.sess(payment_status="unpaid"))["handled"])
        self.assertFalse(S.apply_paid_upsell({"id": "x", "metadata": {}})["handled"])

    def test_pool_heat_payment_tells_brooks_when_to_start(self):
        out = S.apply_paid_upsell(self.sess(metadata={"type": "pool_heat", "reservation_id": "r1", "days": "3"}, amount_total=45000))
        self.assertTrue(out["handled"]); t = S.FLAGS[-1]["text"]
        self.assertIn("start pool heat the morning of 2026-12-20", t); self.assertTrue(S.FLAGS[-1]["urgent"])
        self.assertTrue(any("paid" in m["body"] for m in self.sent))


if __name__ == "__main__":
    unittest.main()


class EnsoLockHelpers(unittest.TestCase):
    def test_expected_window_is_minus_two_plus_two(self):
        import enso_client as E
        e = E.expected_lock_window("12:00", "10:00", "2026-12-04", "2026-12-05")
        self.assertEqual(e["lock_start_at"], "2026-12-04 10:00 CT")
        self.assertEqual(e["lock_end_at"], "2026-12-05 12:00 CT")
        e2 = E.expected_lock_window("16:00", "10:00", "2026-12-04", "2026-12-05")
        self.assertEqual(e2["lock_start_at"], "2026-12-04 14:00 CT")

    def test_resync_and_patch_return_keys_only(self):
        import enso_client as E
        E._booking_ids = lambda code: {"guest_id": "g-test", "booking_id": "b-test"}
        seen = []
        E._request = lambda method, path, body=None: (seen.append((method, path, sorted((body or {}).keys()))) or {"bookings": [{}], "status": "ok"})
        r = E.resync_from_pms("HA-OkFT36z")
        self.assertTrue(r["ok"])
        self.assertEqual(seen[0][:2], ("POST", "/bookings/resync"))
        self.assertNotIn("g-test", json.dumps(r))
        p = E.patch_booking_times("HA-OkFT36z", checkin_time="12:00")
        self.assertTrue(p["ok"])
        self.assertEqual(seen[1][:2], ("PATCH", "/bookings"))
        self.assertEqual(E.patch_booking_times("HA-OkFT36z", checkin_time="noon")["reason"], "bad_time")
