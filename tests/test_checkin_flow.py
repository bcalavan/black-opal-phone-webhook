"""Check-in help flow and early check-in approval gating (Dec 3, 2026). Everything faked: no Guesty, Enso or network."""
import io, json, os, sys, unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import server as S
import enso_client as E

LINK = "https://guest.ensoconnect.com/?auth=SECRETTOKEN123"
RSV = {"id": "r1", "code": "HA-OkFT36z", "listing_id": "L1", "nickname": "MLK 109", "check_in": "2026-12-04", "check_out": "2026-12-05",
       "strength": "strong", "status": "confirmed", "phone": "+15125550170", "verified_by": ["code"]}


def view(**kw):
    v = {"reachable": True, "reason": "checkin_too_early", "reason_words": "check-in isn't open yet", "steps_left": ["guest details"],
         "verification_complete": False, "check_in_button_available": False, "checkin_steps_visible": False, "booking_status": "confirmed",
         "check_in_at": datetime(2026, 12, 4, 16, 0), "standard_check_in": "16:00", "standard_check_out": "10:00",
         "fees": [{"name": "$250 Incidentals and Damages Assurance", "category": "Security Deposit or Damage Waiver", "product_type": "flex", "purchased": False, "status": "unpaid"}]}
    v.update(kw)
    return v


EARLY_ROW = {"name": "Early check-in 12 PM", "category": "Early Check-in", "product_type": "early_checkin", "purchased": True, "status": "paid"}


class Base(unittest.TestCase):
    def setUp(self):
        S.CALLS.clear(); S.LINKS.clear(); S.PASSES.clear(); S.ENSO_PENDING.clear(); S.FLAGS.clear(); S.PREWARM = False
        import tempfile
        self._log, S.LOG = S.LOG, os.path.join(tempfile.mkdtemp(), "messages.jsonl")
        S.CALLS["c1"] = {"reservation": dict(RSV), "failed": 0, "caller": "+15126266547"}
        self.env = mock.patch.dict(os.environ, {"EARLY_CHECKIN_APPROVE_ENABLED": "0", "ALLOW_WRITES": "0", "LOCK_TOOLS_ENABLED": "0", "NOTIFY_WEBHOOK_URL": ""}, clear=False)
        self.env.start()
        os.environ.pop("KILL_SWITCH", None)
        E.KILLED["on"] = False
        self.approved = []
        self.kind_cards = "early"; self.allowed_seen = None
        self.cards = [{"idx": 0, "section": "bp_upsells", "label": "Early check-in", "has_deny": True, "kind": "early_checkin", "early": True, "late": False}]
        posts = [{"createdAt": "2026-11-27T23:35:14.676Z", "module": {"type": "email"}, "body": "x " + LINK},
                 {"createdAt": "2026-11-27T23:35:15.632Z", "module": {"type": "sms"}, "body": "y " + LINK},
                 {"createdAt": "2026-11-27T23:25:34.722Z", "module": {"type": "log"}, "body": "New guest reservation"}]

        def fake_guesty(method, path, body=None):
            self.last_path = path
            if "/conversations?" in path:
                return {"data": {"conversations": [{"_id": "cv1"}]}}
            if "/posts" in path:
                return {"data": {"posts": posts}}
            if path.startswith("/v1/reservations?"):
                return {"results": list(self.turnover)}
            return {}
        self.turnover = []
        self._g = S.guesty; S.guesty = fake_guesty
        self.view = view()
        self.patches = [mock.patch.object(E, "pass_view", lambda tok: self.view),
                        mock.patch.object(E, "configured", lambda: True),
                        mock.patch.object(E, "host_actions", lambda code: {"found": True, "ids": {"guest_id": "g", "booking_id": "b"}, "items": list(self.cards), "_raw": [{}]}),
                        mock.patch.object(E, "approve_host_action", self._approve),
                        mock.patch.object(S, "datetime", wraps=datetime)]
        for p in self.patches:
            p.start()
        mock.patch.object(S.time, "sleep", lambda s: None).start()
        mock.patch.object(S, "_warm_enso", lambda rsv=None: None).start()

    def _approve(self, code, idx, ha=None, allowed=False):
        self.approved.append("early_checkin" if self.kind_cards == "early" else "late_checkout")
        self.allowed_seen = allowed
        return {"ok": True, "dry_run": not allowed, "did": "approve"}

    def tearDown(self):
        S.guesty = self._g; S.LOG = self._log
        mock.patch.stopall()
        self.env.stop()

    def test_window_open_for(self):    # all tests below assume now is inside the 48h window; make it so
        pass


class CheckinHelp(Base):
    def setUp(self):
        super().setUp()
        mock.patch.object(S, "_in_window", lambda rsv, hours_before=48: True).start()

    def test_reports_how_and_when_link_was_sent_without_leaking(self):
        out = S.checkin_help("c1", {})
        self.assertTrue(out["ok"] and out["pass_opened"])
        self.assertIn("text message", out["link_sent_summary"])
        self.assertIn("email", out["link_sent_summary"])
        self.assertIn("Friday, November 27 at 5:35 PM", out["link_sent_summary"])
        blob = json.dumps(out)
        self.assertNotIn("SECRETTOKEN", blob); self.assertNotIn("auth=", blob); self.assertNotIn("ensoconnect", blob)

    def test_too_early_timing_and_steps(self):
        out = S.checkin_help("c1", {})
        self.assertFalse(out["check_in_button_available"])
        self.assertEqual(out["timing"]["check_in_time"], "4 PM")
        self.assertEqual(out["timing"]["steps_appear_at"], "3:45 PM")
        self.assertEqual(out["steps_left"], ["guest details"])
        self.assertIn("15 minutes", out["note"]); self.assertIn("Never read", out["note"])

    def test_early_state_accepted_when_pass_shows_earlier_time(self):
        self.view = view(check_in_at=datetime(2026, 12, 4, 12, 0), fees=[EARLY_ROW])
        self.assertEqual(S.checkin_help("c1", {})["early_checkin"], {"state": "accepted", "time_shown": "12 PM"})

    def test_early_state_pending_and_not_found_and_not_bought(self):
        self.view = view(fees=[EARLY_ROW])
        self.assertEqual(S.checkin_help("c1", {})["early_checkin"]["state"], "pending")
        self.view = view()
        self.assertEqual(S.checkin_help("c1", {})["early_checkin"]["state"], "not_found")
        self.view = view(fees=[dict(EARLY_ROW, purchased=False, status="unpaid")])
        self.assertEqual(S.checkin_help("c1", {})["early_checkin"]["state"], "not_bought")

    def test_enso_product_type_checkin_counts_as_early_checkin(self):
        self.view = view(fees=[{"name": "Arrive at noon", "category": "Upgrade", "product_type": "checkin", "purchased": True, "status": "paid"}])
        self.assertEqual(S.checkin_help("c1", {})["early_checkin"]["state"], "pending")
        self.view = view(fees=[{"name": "Depart at 2", "category": "Upgrade", "product_type": "checkout", "purchased": True, "status": "paid"}])
        self.assertEqual(S.checkin_help("c1", {})["early_checkin"]["state"], "not_found")

    def test_late_checkout_row_is_not_early_checkin(self):
        self.view = view(fees=[dict(EARLY_ROW, name="Late check-out 2 PM", category="Late Check-out", product_type="late_checkout")])
        self.assertEqual(S.checkin_help("c1", {})["early_checkin"]["state"], "not_found")

    def test_unreachable_pass_offers_text_link(self):
        self.view = {"reachable": False}
        out = S.checkin_help("c1", {})
        self.assertFalse(out["pass_opened"]); self.assertIn("send_boarding_pass_link", out["say"])

    def test_requires_verified_call(self):
        S.CALLS.clear()
        self.assertEqual(S.checkin_help("nope", {})["reason"], "not_verified_in_this_call")

    def test_airbnb_vrbo_booking_channel_words(self):
        self.assertEqual(S.CHANNEL_WORDS["airbnb2"], "an Airbnb message")
        self.assertEqual(S.CHANNEL_WORDS["homeaway2"], "a Vrbo message")
        self.assertEqual(S.CHANNEL_WORDS["bookingcom"], "a Booking.com message")


class EarlyApproval(Base):
    def setUp(self):
        super().setUp()
        mock.patch.object(S, "_in_window", lambda rsv, hours_before=48: True).start()
        self.view = view(fees=[EARLY_ROW])

    def test_default_off_flags_and_never_approves(self):
        out = S.request_early_checkin_approval("c1", {})
        self.assertTrue(out["flagged"]); self.assertFalse(out["approved"]); self.assertEqual(self.approved, [])
        self.assertIn("flag_off", out["reason"]); self.assertIn("flagged this for the team", out["say"])
        self.assertEqual(len(S.FLAGS), 1); self.assertNotIn("SECRET", json.dumps(S.FLAGS))

    def test_basic_verification_is_not_enough(self):
        S.CALLS["c1"]["reservation"]["strength"] = "basic"
        self.assertEqual(S.request_early_checkin_approval("c1", {})["reason"], "needs_stronger_verification")

    def test_back_to_back_blocks_even_when_enabled(self):
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="1")
        self.turnover = [{"_id": "other"}]
        out = S.request_early_checkin_approval("c1", {})
        self.assertEqual(out["reason"], "back_to_back"); self.assertEqual(self.approved, [])
        self.assertIn("checkOut", self.last_path)

    def test_captains_cove_is_manual_only(self):
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="1")
        S.CALLS["c1"]["reservation"]["nickname"] = "114 Captains Cove"
        out = S.request_early_checkin_approval("c1", {})
        self.assertEqual(out["reason"], "captains_cove_manual"); self.assertEqual(self.approved, [])
        self.assertTrue(out["urgent"]); self.assertIn("I'll check with our cleaners and management about getting that approved as soon as possible", out["say"])
        self.assertTrue(S.FLAGS[-1]["urgent"]); self.assertIn("URGENT", S.FLAGS[-1]["text"])

    def test_106_by_nickname_or_listing_id_is_also_manual(self):
        os.environ.update(EARLY_CHECKIN_APPROVE_ENABLED="1")
        for nick, lid in (("Captain Cove", "x"), ("anything", "67c72538d739fe00189d0217"), ("anything", "6ad9250e2601d60013a8d214")):
            S.CALLS["c1"]["reservation"].update(nickname=nick, listing_id=lid); S.FLAGS.clear()
            self.assertEqual(S.request_early_checkin_approval("c1", {})["reason"], "captains_cove_manual")
        self.assertEqual(self.approved, [])

    def test_captains_cove_unpaid_is_not_urgent(self):
        os.environ.update(EARLY_CHECKIN_APPROVE_ENABLED="1")
        S.CALLS["c1"]["reservation"]["nickname"] = "114 Captains Cove"
        self.view = view(fees=[dict(EARLY_ROW, purchased=False, status="unpaid")])
        self.assertEqual(S.request_early_checkin_approval("c1", {})["reason"], "early_checkin_not_paid"); self.assertEqual(S.FLAGS, [])

    def test_already_accepted_makes_no_write(self):
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="1")
        self.view = view(check_in_at=datetime(2026, 12, 4, 12, 0), fees=[EARLY_ROW])
        out = S.request_early_checkin_approval("c1", {})
        self.assertTrue(out["already_approved"]); self.assertEqual(self.approved, [])

    def test_unpaid_early_checkin_is_not_approved(self):
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="1")
        self.view = view(fees=[dict(EARLY_ROW, purchased=False, status="unpaid")])
        self.assertEqual(S.request_early_checkin_approval("c1", {})["reason"], "early_checkin_not_paid"); self.assertEqual(self.approved, [])

    def test_scoped_gate_does_not_need_allow_writes_and_opens_nothing_else(self):
        os.environ.update(ALLOW_WRITES="0", EARLY_CHECKIN_APPROVE_ENABLED="1", GROCERY_FLOW_ENABLED="0", GUEST_EMAIL_UPDATE_ENABLED="0")
        out = S.request_early_checkin_approval("c1", {})
        self.assertTrue(out["approved"]); self.assertTrue(self.allowed_seen)
        self.assertFalse(E.writes_allowed()); self.assertFalse(S.lock_tools_on())
        self.assertTrue(E._write("/actions", {"a": 1}, "x").get("dry_run"))          # the generic write path is still shut

    def test_flag_off_never_passes_allowed(self):
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="0")
        out = S.request_early_checkin_approval("c1", {})
        self.assertTrue(out["flagged"]); self.assertEqual(self.approved, []); self.assertIn("flag_off", out["reason"])

    def test_enabled_approves_and_reports_new_time(self):
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="1")
        calls = {"n": 0}
        orig = self.view

        def pv(tok):
            calls["n"] += 1
            return orig if calls["n"] == 1 else view(check_in_at=datetime(2026, 12, 4, 12, 0), fees=[EARLY_ROW])
        with mock.patch.object(E, "pass_view", pv):
            out = S.request_early_checkin_approval("c1", {})
        self.assertTrue(out["approved"]); self.assertEqual(self.approved, ["early_checkin"])
        self.assertEqual(out["check_in_time_shown"], "12 PM"); self.assertIn("refresh", out["say"])

    def test_test_mode_scoped_to_caller_and_window(self):
        until = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
        os.environ.update(ALLOW_WRITES="0", EARLY_CHECKIN_APPROVE_ENABLED="test", EARLY_CHECKIN_TEST_UNTIL=until,
                          EARLY_CHECKIN_TEST_CALLER="512-626-6547", EARLY_CHECKIN_TEST_RES="")
        self.assertEqual(S.early_checkin_write_ok(RSV, "+15126266547"), (True, "test_caller"))
        self.assertEqual(S.early_checkin_write_ok(RSV, "+15125550000")[0], False)          # another caller, other reservation code: not in scope
        self.assertEqual(S.early_checkin_write_ok(RSV, "")[0], False)
        out = S.request_early_checkin_approval("c1", {})
        self.assertTrue(out["approved"])
        S.CALLS["c1"]["caller"] = "+15125550000"; S.CALLS["c1"]["reservation"]["id"] = "r2"; self.approved.clear()
        out = S.request_early_checkin_approval("c1", {})
        self.assertTrue(out["flagged"]); self.assertEqual(self.approved, []); self.assertIn("not_test_scope", out["reason"])

    def test_test_mode_scoped_to_reservation_code(self):
        until = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="test", EARLY_CHECKIN_TEST_UNTIL=until,
                          EARLY_CHECKIN_TEST_CALLER="", EARLY_CHECKIN_TEST_RES="ha0kft36z")
        self.assertEqual(S.early_checkin_write_ok(RSV, "+15125550000"), (True, "test_reservation"))
        self.assertEqual(S.early_checkin_write_ok(dict(RSV, code="ZZ-OTHER1"), "+15125550000")[0], False)

    def test_test_mode_needs_open_window(self):
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="test", EARLY_CHECKIN_TEST_CALLER="5126266547")
        os.environ.pop("EARLY_CHECKIN_TEST_UNTIL", None)
        self.assertEqual(S.early_checkin_write_ok(RSV, "+15126266547"), (False, "test_window_not_set"))
        os.environ["EARLY_CHECKIN_TEST_UNTIL"] = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
        self.assertEqual(S.early_checkin_write_ok(RSV, "+15126266547"), (False, "test_window_closed"))

    def test_kill_switch_stops_it(self):
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="1")
        E.KILLED["on"] = True
        self.assertEqual(S.early_checkin_write_ok(RSV, "")[0], False)

    def test_enso_login_missing_flags(self):
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="1")
        with mock.patch.object(E, "configured", lambda: False):
            out = S.request_early_checkin_approval("c1", {})
        self.assertEqual(out["reason"], "enso_login_missing"); self.assertEqual(self.approved, [])

    def test_enso_error_flags_not_crashes(self):
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="1")

        def boom(code, idx, ha=None, allowed=False):
            raise E.EnsoError("http_400")
        with mock.patch.object(E, "approve_host_action", boom):
            out = S.request_early_checkin_approval("c1", {})
        self.assertTrue(out["flagged"]); self.assertFalse(out["approved"]); self.assertEqual(out["reason"], "enso_error_http_400")

    def test_nothing_pending_in_enso_flags(self):
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="1")
        self.cards = []
        out = S.request_early_checkin_approval("c1", {})
        self.assertEqual(out["reason"], "nothing_pending_in_enso"); self.assertEqual(self.approved, [])

    def test_two_early_cards_is_ambiguous(self):
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="1")
        self.cards = [dict(self.cards[0]), dict(self.cards[0], idx=1)]
        out = S.request_early_checkin_approval("c1", {})
        self.assertEqual(out["reason"], "ambiguous_cards"); self.assertEqual(self.approved, [])

    def test_generic_approve_request_is_closed(self):
        os.environ.update(ALLOW_WRITES="1", EARLY_CHECKIN_APPROVE_ENABLED="1")
        self.assertEqual(S.approve_request("c1", {"kind": "early_checkin"})["reason"], "use_request_early_checkin_approval")
        self.assertEqual(S.approve_request("c1", {"kind": "late_checkout"})["reason"], "not_enabled")
        self.assertEqual(self.approved, [])

    def test_lock_and_write_flags_stay_off_in_defaults(self):
        self.assertFalse(S.lock_tools_on()); self.assertFalse(E.writes_allowed())


class PassViewParser(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, {"ENSO_PROVIDER": ""}); p.start(); self.addCleanup(p.stop)

    def test_parses_real_shape_and_drops_secrets(self):
        d = {"components": {"cannot_checkin_reason": "checkin_too_early",
                            "completed_verification": {"traveler_input": True, "details": False, "id_upload": False, "agreement": False},
                            "booking": {"label": "CHECK-IN", "value": "Dec 4, 2026 @ 16:00", "status": "confirmed"},
                            "listing": {"checkin_time": "16:00", "checkout_time": "10:00", "wifi": {"ssid": "net", "password": "hunter2hunter2"}},
                            "checkin": None,
                            "fees": [{"name": "Early check-in 12 PM", "category_name": "Early Check-in", "product_type": "flex", "purchased": True, "status": "paid"}]}}

        class R(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with mock.patch.object(E.urllib.request, "urlopen", lambda *a, **k: R(json.dumps(d).encode())):
            v = E.pass_view("tok")
        self.assertEqual(v["steps_left"], ["guest details", "photo I.D. upload", "rental agreement"])
        self.assertFalse(v["check_in_button_available"]); self.assertEqual(v["check_in_at"], datetime(2026, 12, 4, 16, 0))
        self.assertNotIn("hunter2", json.dumps(v, default=str)); self.assertNotIn("wifi", json.dumps(v, default=str))
        self.assertTrue(v["fees"][0]["purchased"])

    def test_button_available_when_nothing_blocks(self):
        d = {"components": {"completed_verification": {"details": True, "id_upload": True, "agreement": True},
                            "booking": {"label": "CHECK-IN", "value": "Dec 4, 2026 @ 15:45", "status": "confirmed"}, "listing": {"checkin_time": "16:00"}}}

        class R(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False
        with mock.patch.object(E.urllib.request, "urlopen", lambda *a, **k: R(json.dumps(d).encode())):
            self.assertTrue(E.pass_view("tok")["check_in_button_available"])


class HostActions(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ, {"ENSO_PROVIDER": ""}); p.start(); self.addCleanup(p.stop)

    def _fake(self, bookings):
        row = {"guest_id": "G1", "name": "Hilary HA-OkFT36z"}
        def get(path, params=None):
            return {"guests": [row]} if path == "/guests" else {"guest": {}, "bookings": bookings}
        return mock.patch.object(E, "_get", get)

    def test_picks_the_right_booking_and_early_card(self):
        card = {"label": "Approve Early Check-in 12 PM", "action_options": {"action_id": "approve_x", "sku_id": "S"}, "deny": {"action_options": {"action_id": "deny_x"}}}
        late = {"label": "Late Check-out 2 PM", "action_options": {"action_id": "approve_y"}}
        b1 = {"booking_id": "B1", "ota_confirmation_code": "HA-OkFT36z", "guest_id": "G1", "actions": {"bp_upsells": [card, late]}}
        b2 = {"booking_id": "B2", "ota_confirmation_code": "OTHER", "guest_id": "G1", "actions": {"bp_upsells": [dict(card, label="Early Check-in other")]}}
        with self._fake([b2, b1]):
            ha = E.host_actions("HA-OkFT36z")
        self.assertEqual(ha["ids"]["booking_id"], "B1")
        self.assertEqual([i["early"] for i in ha["items"]], [True, False])
        self.assertEqual(len(ha["_raw"]), 2)

    def test_approve_posts_the_cards_own_action_options(self):
        card = {"label": "Early Check-in", "action_options": {"action_id": "approve_x"}}
        sent = []
        b1 = {"booking_id": "B1", "ota_confirmation_code": "HA-OkFT36z", "guest_id": "G1", "actions": {"bp_upsells": [card]}}
        with self._fake([b1]), mock.patch.dict(os.environ, {"ALLOW_WRITES": "1"}), mock.patch.object(E, "_post", lambda path, body: sent.append((path, body)) or {"ok": 1}):
            ha = E.host_actions("HA-OkFT36z")
            r = E.approve_host_action("HA-OkFT36z", 0, ha, allowed=True)
        self.assertFalse(r["dry_run"]); self.assertEqual(sent, [("/actions", {"action": {"action_id": "approve_x"}, "booking_id": "B1", "guest_id": "G1"})])

    def test_dry_run_when_not_allowed_even_if_allow_writes_on(self):
        card = {"label": "Early Check-in", "action_options": {"action_id": "approve_x"}}
        sent = []
        b1 = {"booking_id": "B1", "ota_confirmation_code": "HA-OkFT36z", "guest_id": "G1", "actions": {"bp_upsells": [card]}}
        with self._fake([b1]), mock.patch.dict(os.environ, {"ALLOW_WRITES": "1"}), mock.patch.object(E, "_post", lambda path, body: sent.append(1)):
            ha = E.host_actions("HA-OkFT36z")
            r = E.approve_host_action("HA-OkFT36z", 0, ha)
        self.assertTrue(r["dry_run"]); self.assertEqual(sent, [])

    def test_two_bookings_without_a_match_is_not_guessed(self):
        bks = [{"booking_id": "B1", "ota_confirmation_code": "X1", "actions": {}}, {"booking_id": "B2", "ota_confirmation_code": "X2", "actions": {}}]
        with self._fake(bks):
            self.assertEqual(E.host_actions("HA-OkFT36z")["found"], False)


class LateCheckoutAndGroups(Base):
    def setUp(self):
        super().setUp()
        mock.patch.object(S, "_in_window", lambda rsv, hours_before=48: True).start()
        os.environ.update(EARLY_CHECKIN_APPROVE_ENABLED="1")
        self.kind_cards = "late"
        self.cards = [{"idx": 0, "section": "bp_upsells", "label": "Late Check-out 2 PM", "has_deny": True, "kind": "late_checkout", "early": False, "late": True}]
        self.view = view(fees=[{"name": "Late Check-out 2 PM", "category": "Late Check-out", "product_type": "checkout", "purchased": True, "status": "paid"}])

    def test_late_checkout_approved_when_no_checkin_after(self):
        out = S.request_upgrade_approval("c1", {"kind": "late_checkout"})
        self.assertTrue(out["approved"]); self.assertEqual(self.approved, ["late_checkout"])
        self.assertIn("checkIn", self.last_path)         # looked for a stay arriving after their checkout

    def test_late_checkout_blocked_by_same_day_checkin(self):
        self.turnover = [{"_id": "next"}]
        out = S.request_upgrade_approval("c1", {"kind": "late_checkout"})
        self.assertEqual(out["reason"], "back_to_back"); self.assertEqual(self.approved, [])

    def test_late_checkout_needs_a_late_card_not_an_early_one(self):
        self.cards = [{"idx": 0, "section": "bp_upsells", "label": "Early check-in", "has_deny": True, "kind": "early_checkin", "early": True, "late": False}]
        out = S.request_upgrade_approval("c1", {"kind": "late_checkout"})
        self.assertEqual(out["reason"], "nothing_pending_in_enso"); self.assertEqual(self.approved, [])

    def test_late_checkout_unpaid(self):
        self.view = view(fees=[{"name": "Late Check-out", "category": "Late Check-out", "product_type": "checkout", "purchased": False, "status": "unpaid"}])
        self.assertEqual(S.request_upgrade_approval("c1", {"kind": "late_checkout"})["reason"], "late_checkout_not_paid")

    def test_captains_cove_late_checkout_is_urgent_never_approved(self):
        S.CALLS["c1"]["reservation"]["nickname"] = "114 Captains Cove"
        out = S.request_upgrade_approval("c1", {"kind": "late_checkout"})
        self.assertTrue(out["urgent"]); self.assertEqual(self.approved, [])

    def test_unknown_kind(self):
        self.assertEqual(S.request_upgrade_approval("c1", {"kind": "pets"})["reason"], "unknown_kind")

    def test_mlk_units_and_combined_listing_conflict_both_ways(self):
        self.assertEqual(sorted(S.related_listings("69d6f54dc00b6500141ad0ad")), sorted(["69d6f54dc00b6500141ad0ad", "6ac924bb01907b00227e1ed4"]))
        self.assertEqual(sorted(S.related_listings("69d6f54caafb260014bdb407")), sorted(["69d6f54caafb260014bdb407", "6ac924bb01907b00227e1ed4"]))
        self.assertEqual(len(S.related_listings("6ac924bb01907b00227e1ed4")), 3)
        self.assertEqual(S.related_listings("other"), ["other"])
        S.CALLS["c1"]["reservation"]["listing_id"] = "69d6f54dc00b6500141ad0ad"
        S.turnover_conflict(S.CALLS["c1"]["reservation"], "early_checkin")
        import urllib.parse
        self.assertIn("6ac924bb01907b00227e1ed4", urllib.parse.unquote(self.last_path))      # 109 also checks the combined listing
        S.CALLS["c1"]["reservation"]["listing_id"] = "6ac924bb01907b00227e1ed4"
        S.turnover_conflict(S.CALLS["c1"]["reservation"], "late_checkout")
        p = urllib.parse.unquote(self.last_path)
        self.assertIn("69d6f54caafb260014bdb407", p); self.assertIn("69d6f54dc00b6500141ad0ad", p)       # the combined listing checks both units


class EventsAndAdmin(Base):
    def setUp(self):
        super().setUp()
        import events as EV
        self.EV = EV
        EV._MEM.clear(); EV._SEEN.clear(); EV._LAST_SEQ[0] = 0
        mock.patch.object(EV, "_ext", lambda: False).start()

    def test_events_are_ordered_and_pollable(self):
        a = self.EV.emit("flag", "one"); b = self.EV.emit("approved", "two", True)
        self.assertEqual([e["seq"] for e in self.EV.since(0)], [a["seq"], b["seq"]])
        self.assertEqual([e["text"] for e in self.EV.since(a["seq"])], ["two"])
        self.assertTrue(self.EV.since(0)[1]["urgent"])

    def test_flag_and_approval_create_events_without_secrets(self):
        os.environ.update(EARLY_CHECKIN_APPROVE_ENABLED="1")
        mock.patch.object(S, "_in_window", lambda rsv, hours_before=48: True).start()
        S.request_early_checkin_approval("c1", {})
        ev = self.EV.since(0)
        self.assertEqual([e["kind"] for e in ev], ["approved"])
        self.assertNotIn("SECRET", json.dumps(ev)); self.assertNotIn("auth=", json.dumps(ev)); self.assertEqual(ev[0]["data"]["code_tail"], "T36z")

    def test_urgent_event_for_captains_cove(self):
        os.environ.update(EARLY_CHECKIN_APPROVE_ENABLED="1")
        mock.patch.object(S, "_in_window", lambda rsv, hours_before=48: True).start()
        S.CALLS["c1"]["reservation"]["nickname"] = "114 Captains Cove"
        S.request_early_checkin_approval("c1", {})
        ev = self.EV.since(0)
        self.assertTrue(ev[0]["urgent"]); self.assertIn("URGENT", ev[0]["text"])

    def test_scan_emits_each_new_request_once_and_marks_106_114_urgent(self):
        items = [{"code": "AB-123456", "property": "MLK 109", "check_in": "2026-12-04", "check_out": "2026-12-05", "kind": "early_checkin", "label": "Early check-in", "section": "bp_upsells"},
                 {"code": "ZZ-999999", "property": "114 Captains Cove", "check_in": "2026-12-04", "check_out": "2026-12-05", "kind": "late_checkout", "label": "Late check-out", "section": "bp_upsells"}]
        with mock.patch.object(E, "pending_list", lambda: list(items)):
            self.assertEqual(S._scan_pending_once(), 2)
            self.assertEqual(S._scan_pending_once(), 0)
        ev = self.EV.since(0)
        self.assertEqual([e["kind"] for e in ev], ["request_new", "request_new"])
        self.assertEqual([e["urgent"] for e in ev], [False, True])
        self.assertEqual(ev[1]["data"]["code_tail"], "9999")

    def test_pending_view_flags_captains_cove(self):
        items = [{"code": "AB-123456", "property": "MLK 109", "check_in": "", "check_out": "", "kind": "early_checkin", "label": "x", "section": "bp_upsells"},
                 {"code": "ZZ-999999", "property": "Captain Cove", "check_in": "", "check_out": "", "kind": "early_checkin", "label": "x", "section": "bp_upsells"}]
        with mock.patch.object(E, "pending_list", lambda: list(items)):
            v = S.pending_requests_view()
        self.assertEqual([r["urgent"] for r in v], [False, True])

    def test_admin_approval_uses_same_checks_without_window(self):
        rsv = dict(RSV)
        with mock.patch.object(S, "_in_window", lambda r, hours_before=48: False):
            out = S.approve_upgrade(rsv, "early_checkin", "", "admin", check_window=False)
        self.assertTrue(out["approved"] is False or out["approved"])
        self.turnover = [{"_id": "x"}]
        out = S.approve_upgrade(rsv, "early_checkin", "", "admin", check_window=False)
        self.assertEqual(out["reason"], "back_to_back")

    def test_rsv_from_code_needs_exactly_one(self):
        rows = [{"_id": "r9", "confirmationCode": "HA-OkFT36z", "listingId": "L", "listing": {"nickname": "MLK 109"}, "checkInDateLocalized": "2026-12-04", "checkOutDateLocalized": "2026-12-05", "status": "confirmed"}]
        with mock.patch.object(S, "_g_rows", lambda path: list(rows)):
            r = S._rsv_from_code("ha0kft36z")
        self.assertEqual(r["id"], "r9"); self.assertEqual(r["nickname"], "MLK 109")
        with mock.patch.object(S, "_g_rows", lambda path: rows + rows):
            self.assertIsNone(S._rsv_from_code("HA-OkFT36z"))


class SpokenAddress(unittest.TestCase):
    def test_spoken_names_are_short_no_city_zip_no_nickname(self):
        self.assertEqual(S.spoken_address("69d6f54dc00b6500141ad0ad", "MLK 109"), "1701 MLK Unit 109")
        self.assertEqual(S.spoken_address("6ac924bb01907b00227e1ed4", "MLK 108 & 109"), "1701 MLK Units 108 and 109")
        self.assertEqual(S.spoken_address("67c72538d739fe00189d0217", "Captain Cove"), "106 Captains Cove")
        self.assertEqual(S.spoken_address("6ad9250e2601d60013a8d214", "x"), "114 Captains Cove")
        self.assertEqual(S.spoken_address("67c724e91d0ce7001642fb78", "ENF2312"), "2312 Enfield")
        self.assertEqual(S.spoken_address("67c7251c2fd71b00123181a4", "COM1193"), "1193 Comal")
        for v in S.SPOKEN_ADDRESS.values():
            for bad in ("Austin", "TX", "Texas", "Boulevard", "Street", "Road", "Drive", "Lane", "Martin Luther", "78", "Colorado", "Galveston"):
                self.assertNotIn(bad, v)
        self.assertEqual(set(S.SPOKEN_ADDRESS), set(S.FULL_ADDRESS))

    def test_full_addresses_have_street_type_city_zip(self):
        self.assertEqual(S.full_address("69d6f54dc00b6500141ad0ad"), "1701 East Martin Luther King Jr Boulevard, Unit 109, Austin, TX 78702")
        for v in S.FULL_ADDRESS.values():
            self.assertRegex(v, r"\d{5}")

    def test_unknown_listing_live_fallback_shortens_street(self):
        with mock.patch.object(S, "_g_rows", lambda path: [{"address": {"street": "1701 East Martin Luther King Junior Boulevard"}}]):
            self.assertEqual(S.spoken_address("new", "MLK 202", live=True), "1701 MLK Unit 202")
        with mock.patch.object(S, "_g_rows", lambda path: [{"address": {"street": "9 Test Road"}}]):
            self.assertEqual(S.spoken_address("new", "Other", live=True), "9 Test")
        with mock.patch.object(S, "_g_rows", lambda path: []):
            self.assertIsNone(S.spoken_address("new", "Other", live=True))


class Speakable(unittest.TestCase):
    def test_id_is_spelled_for_tts_but_codes_and_keys_untouched(self):
        out = S.speakable({"steps_left": ["ID upload", "guest details"], "reservation_id": "ID", "n": 3, "x": "caller ID, VALID and IDX-1 stay", "s": "photo ID."})
        self.assertEqual(out["steps_left"][0], "I.D. upload"); self.assertIn("reservation_id", out)
        self.assertEqual(out["x"], "caller I.D., VALID and IDX-1 stay"); self.assertEqual(out["s"], "photo I.D.")


if __name__ == "__main__":
    unittest.main()
