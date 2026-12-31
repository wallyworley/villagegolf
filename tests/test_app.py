"""API regressions with temporary encrypted profiles and a fake golf worker."""
import importlib
import json
import os
import tempfile
import threading
import time
import types
import unittest
from contextlib import closing
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet

import email_notifications


class ApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.environment = patch.dict(os.environ, {
            "SECRET_KEY": "test-only-session-key", "USER_DB_ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "DISABLE_REQUEST_WATCHER": "1", "SESSION_COOKIE_SECURE": "0", "TRUST_PROXY": "0",
        })
        cls.environment.start()
        with patch("dotenv.load_dotenv"):
            cls.api = importlib.import_module("app")
        cls.api.app.config.update(TESTING=True, SESSION_COOKIE_SECURE=False)

    @classmethod
    def tearDownClass(cls):
        cls.environment.stop()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.api.user_store._DB_PATH = self.tmp.name + "/users.db"
        self.api.user_store._initialized = False
        self.api.user_store._fernet = Fernet(Fernet.generate_key())
        self.api.request_watches._DB_PATH = self.api.user_store._DB_PATH
        self.api.request_watches._initialized = False
        self.api._route_attempts.clear()
        self.api.user_store.set_user("golfer", {
            "tvn_password": "fixture", "golf_password": "1234", "email": "fixture@example.invalid",
            "buddies": [{"id": "111", "name": "Test Golfer"}, {"id": "222", "name": "Test Buddy"}],
        })
        self.client = self.api.app.test_client()
        with self.client.session_transaction() as session:
            session["auth"] = True
            session["username"] = "golfer"
        self.worker = Mock()
        self.worker.call.return_value = {"success": False, "unknown": True, "error": "Fixture unconfirmed"}
        self.worker_patch = patch.object(self.api, "get_worker", return_value=self.worker)
        self.worker_patch.start()
        self.addCleanup(self.worker_patch.stop)
        self.catalog = types.SimpleNamespace(
            get_courses=lambda: [{"id": "silver-lake", "name": "Silver Lake"}],
            route_to_course=Mock(return_value={"success": True, "miles": 2, "minutes": 10}),
            map_image=Mock(return_value=(b"\x89PNG\r\n\x1a\nx", None, 200)),
            CatalogUnavailable=type("CatalogUnavailable", (RuntimeError,), {}),
        )
        self.maps_patch = patch.dict("sys.modules", {"mapping_service": self.catalog})
        self.maps_patch.start()
        self.addCleanup(self.maps_patch.stop)

    def booking(self, **changes):
        value = {"date": "20260912", "course_type": "Executive", "golfer_ids": ["111"],
                 "num_golfers": 1, "has_guests": False, "course": "Silver Lake", "time": "08:00", "search_id": "test-search"}
        value.update(changes)
        return value

    def test_capitalized_username_reaches_the_existing_profile(self):
        # Phones capitalize the first letter; the Villages login ignores case.
        self.assertEqual(self.api.user_store.find_username("Golfer"), "golfer")
        self.assertIsNone(self.api.user_store.find_username("nobody"))
        client = self.api.app.test_client()
        response = client.post("/api/login-user", json={"username": "Golfer", "password": "fixture", "golf_pin": "1234"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["username"], "golfer")
        with client.session_transaction() as session:
            self.assertEqual(session["username"], "golfer")
        self.worker.call.return_value = {"success": True, "primary": {"id": "111", "name": "Test Golfer"},
                                         "buddies": [{"id": "111", "name": "Test Golfer"}]}
        response = client.post("/api/register", json={"username": "GOLFER", "password": "fixture", "golf_pin": "1234"})
        self.assertEqual(response.get_json()["username"], "golfer")
        self.assertEqual(self.worker.call.call_args.kwargs["tvn_username"], "golfer")
        self.assertEqual(self.api.user_store.find_username("GOLFER"), "golfer")
        self.assertEqual(sorted(self.api.user_store.all_users()), ["golfer"])
        self.assertEqual(self.api.user_store.get_user("golfer")["email"], "fixture@example.invalid")

    def test_book_requires_search_identity(self):
        response = self.client.post("/api/book", json=self.booking(search_id=""))
        self.assertEqual(response.status_code, 400)
        self.worker.call.assert_not_called()

    def test_booking_passes_complete_context_and_preserves_unknown(self):
        response = self.client.post("/api/book", json=self.booking(has_guests=True, guest_count=1))
        self.assertTrue(response.json["unknown"])
        kwargs = self.worker.call.call_args.kwargs
        self.assertTrue(kwargs["expected_has_guests"])
        self.assertEqual(kwargs["expected_guest_count"], 1)
        self.assertEqual(kwargs["expected_course_type"], "Executive")
        self.assertEqual(kwargs["search_id"], "test-search")

    def tee_search(self, **changes):
        payload = self.booking(**changes)
        for key in ("course", "time", "search_id"):
            payload.pop(key)
        return payload

    def test_guest_count_must_be_a_small_whole_number(self):
        for value in ("1", True, -1, 4, 1.5, None):
            with self.subTest(value=value):
                payload = self.tee_search(guest_count=value)
                payload.pop("has_guests")
                response = self.client.post("/api/tee-times", json=payload)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json["error"], "Choose between 0 and 3 guests.")
                response = self.client.post("/api/book", json=dict(payload, course="Silver Lake", time="08:00", search_id="s"))
                self.assertEqual(response.status_code, 400)
        self.worker.call.assert_not_called()

    def test_golfer_ids_must_be_ascii_digits(self):
        for ids in (["\u0661\u0660\u0660\u0660\u0660\u0661"], ["10000\u00b2"], ["\uff11\uff10\uff10\uff10\uff10\uff11"]):
            with self.subTest(ids=ids):
                response = self.client.post("/api/tee-times", json=self.tee_search(golfer_ids=ids, num_golfers=1))
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json["error"], "Select distinct, valid golfer IDs.")
        self.worker.call.assert_not_called()

    def test_group_with_guests_cannot_exceed_four_players(self):
        too_many = self.tee_search(golfer_ids=["111", "222", "333"], num_golfers=3, guest_count=2, has_guests=True)
        response = self.client.post("/api/tee-times", json=too_many)
        self.assertEqual(response.status_code, 400)
        self.assertIn("at most 4 players", response.json["error"])
        self.worker.call.assert_not_called()

        self.worker.call.return_value = {"success": True, "times": [], "search_id": "s", "date_label": "Sat 9/12"}
        fits = self.tee_search(golfer_ids=["111", "222"], num_golfers=2, guest_count=2, has_guests=True)
        response = self.client.post("/api/tee-times", json=fits)
        self.assertEqual(response.status_code, 200, response.json)
        kwargs = self.worker.call.call_args.kwargs
        self.assertEqual(kwargs["guest_count"], 2)
        self.assertIs(kwargs["has_guests"], True)

    def test_has_guests_without_a_count_is_refused(self):
        payload = self.tee_search(has_guests=True)
        self.assertNotIn("guest_count", payload)
        response = self.client.post("/api/tee-times", json=payload)
        self.assertEqual(response.status_code, 400)
        self.assertIn("choose your guests again", response.json["error"])
        mismatch = self.client.post("/api/tee-times", json=self.tee_search(has_guests=False, guest_count=1))
        self.assertEqual(mismatch.status_code, 400)
        self.worker.call.assert_not_called()

    def test_search_without_has_guests_uses_the_count_alone(self):
        self.worker.call.return_value = {"success": True, "times": [], "search_id": "s", "date_label": "Sat 9/12"}
        payload = self.tee_search(guest_count=1)
        payload.pop("has_guests")
        self.assertEqual(self.client.post("/api/tee-times", json=payload).status_code, 200)
        kwargs = self.worker.call.call_args.kwargs
        self.assertEqual((kwargs["guest_count"], kwargs["has_guests"]), (1, True))
        payload.pop("guest_count")
        self.assertEqual(self.client.post("/api/tee-times", json=payload).status_code, 200)
        kwargs = self.worker.call.call_args.kwargs
        self.assertEqual((kwargs["guest_count"], kwargs["has_guests"]), (0, False))

    def test_booking_passes_expected_guest_count(self):
        payload = self.booking(guest_count=1)
        payload.pop("has_guests")
        self.client.post("/api/book", json=payload)
        kwargs = self.worker.call.call_args.kwargs
        self.assertEqual(kwargs["expected_guest_count"], 1)
        self.assertIs(kwargs["expected_has_guests"], True)
        self.client.post("/api/book", json=self.booking())
        kwargs = self.worker.call.call_args.kwargs
        self.assertEqual(kwargs["expected_guest_count"], 0)
        self.assertIs(kwargs["expected_has_guests"], False)

    def test_tee_times_log_names_guests_and_filters(self):
        self.worker.call.return_value = {"success": True, "times": [], "search_id": "s", "date_label": "Sat 9/12"}
        with self.assertLogs(self.api.app.logger, "INFO") as logs:
            self.client.post("/api/tee-times", json=self.tee_search(guest_count=1, has_guests=True))
        start = next(line for line in logs.output if "api.start" in line and "action=tee_times" in line)
        for expected in ("guests=1", "region=all", "window=-", "num_golfers=1", "time_filter=None"):
            self.assertIn(expected, start)
        with self.assertLogs(self.api.app.logger, "INFO") as logs:
            self.client.post("/api/tee-times", json=self.tee_search(
                time_filter="all", region_filter="between-the-6s", time_from="08:00", time_to="10:30"))
        start = next(line for line in logs.output if "api.start" in line and "action=tee_times" in line)
        for expected in ("guests=0", "time_filter='all'", "region=between-the-6s", "window=08:00-10:30"):
            self.assertIn(expected, start)
        with self.assertLogs(self.api.app.logger, "INFO") as logs:
            self.client.post("/api/book", json=self.booking(guest_count=2, has_guests=True))
        start = next(line for line in logs.output if "api.start" in line and "action=book" in line)
        self.assertTrue(start.endswith("guests=2"), start)

    def test_booking_email_lists_guests(self):
        def body(**extra):
            with patch.object(email_notifications, "send_email", return_value=True) as send:
                email_notifications.send_booking_confirmation(
                    "fixture@example.invalid", "654321", "Silver Lake", "8:00 AM", "Saturday",
                    golfer_names=["Pat Example"], **extra)
            _, _, text, html = send.call_args.args
            return text, html

        text, html = body(guest_count=1)
        self.assertIn("Golfers: Pat Example + 1 guest\n", text)
        self.assertIn("Golfers: Pat Example + 1 guest</p>", html)
        self.assertIn("Golfers: Pat Example + 3 guests\n", body(guest_count=3)[0])

        for plain in (body()[0], body(guest_count=0)[0], body(guest_count=True)[0]):
            self.assertIn("Golfers: Pat Example\n", plain)
        with patch.object(email_notifications, "send_email", return_value=True) as send:
            email_notifications.send_booking_confirmation(
                "fixture@example.invalid", "1", "Silver Lake", "8:00 AM", "Saturday",
                golfer_names=["<b>Pat</b>"], guest_count=2)
        self.assertIn("&lt;b&gt;Pat&lt;/b&gt; + 2 guests", send.call_args.args[3])

        result = {"reservation_no": "654321", "display_time": "8:00 AM", "date_label": "Saturday", "guest_count": 2}
        recipient = self.api._booking_recipients(["111"], result, "Silver Lake", "golfer")[0]
        self.assertEqual(recipient["payload"]["guest_count"], 2)
        self.assertEqual(recipient["payload"]["golfer_names"], ["Test Golfer"])
        del result["guest_count"]
        # A booking without guests queues no guest_count at all (rollback safety).
        self.assertNotIn("guest_count", self.api._booking_recipients(["111"], result, "Silver Lake", "golfer")[0]["payload"])

    def test_booking_email_guest_line_edge_cases(self):
        def golfers_line(names, guest_count):
            with patch.object(email_notifications, "send_email", return_value=True) as send:
                email_notifications.send_booking_confirmation(
                    "fixture@example.invalid", "654321", "Silver Lake", "8:00 AM", "Saturday",
                    golfer_names=names, guest_count=guest_count)
            text = send.call_args.args[2]
            return next(line for line in text.splitlines() if line.startswith("Golfers:"))

        self.assertEqual(golfers_line([], 1), "Golfers: 1 guest")
        self.assertEqual(golfers_line([], 3), "Golfers: 3 guests")
        self.assertEqual(golfers_line([], 0), "Golfers: N/A")
        self.assertEqual(golfers_line(["Pat Example", "Lee Sample"], 2), "Golfers: Pat Example, Lee Sample + 2 guests")
        for odd in (10 ** 30, "2", True, 4, -1, 1.5, None):
            with self.subTest(odd=odd):
                self.assertEqual(golfers_line(["Pat Example"], odd), "Golfers: Pat Example")
                self.assertEqual(golfers_line([], odd), "Golfers: N/A")

    def test_guest_count_reaches_the_queued_confirmation(self):
        self.worker.call.return_value = {
            "success": True, "golfer_ids": ["111"], "reservation_no": "654321", "guest_count": 2,
            "course": "Silver Lake", "display_time": "8:00 AM", "date_label": "Saturday, 9/12/2026",
        }
        response = self.client.post("/api/book", json=self.booking(guest_count=2, has_guests=True))
        self.assertTrue(response.json["success"])
        with closing(self.api.request_watches._connect()) as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM notification_outbox").fetchall()]
        self.assertEqual(json.loads(rows[0]["payload"])["guest_count"], 2)
        with patch.object(self.api, "send_booking_confirmation", return_value=True) as send:
            self.api._send_pending_outbox()
        self.assertEqual(send.call_args.kwargs["guest_count"], 2)

    def test_invalid_parties_do_not_reach_worker(self):
        for ids in [["111", "111"], ["111"] * 5, ["bad"]]:
            with self.subTest(ids=ids):
                response = self.client.post("/api/tee-times", json=self.booking(golfer_ids=ids, num_golfers=len(ids)))
                self.assertEqual(response.status_code, 400)
        self.worker.call.assert_not_called()

    def test_null_optional_time_window_is_accepted(self):
        # The page sends null for an empty time window; the hook must not
        # reject the search, and the route treats null as no filter.
        self.worker.call.return_value = {"success": True, "times": [], "search_id": "s", "date_label": "Sat 9/12"}
        payload = self.booking(time_from=None, time_to=None, time_filter="all")
        payload.pop("course"); payload.pop("time"); payload.pop("search_id")
        response = self.client.post("/api/tee-times", json=payload)
        self.assertEqual(response.status_code, 200, response.json)
        self.assertTrue(self.worker.call.called)
        bad = self.client.post("/api/tee-times", json=dict(payload, time_from=123))
        self.assertEqual(bad.status_code, 400)

    def test_json_array_and_nonboolean_guest_rejected(self):
        self.assertEqual(self.client.post("/api/book", json=[]).status_code, 400)
        self.assertEqual(self.client.post("/api/book", json=self.booking(has_guests="false")).status_code, 400)

    def test_exact_time_window_filters_real_afternoon_hour(self):
        self.worker.call.return_value = {"success": True, "search_id": "test", "times": [
            {"time": "12:30"}, {"time": "01:15"}, {"time": "02:00"},
        ]}
        response = self.client.post("/api/tee-times", json=self.booking(time_from="13:00", time_to="13:30"))
        self.assertEqual(response.json["times"], [{"time": "01:15"}])

    def test_preferences_are_scoped_and_persist_without_losing_email(self):
        response = self.client.post("/api/preferences", json={"favorites": ["silver-lake"], "arrival_buffer_minutes": 25})
        self.assertEqual(response.status_code, 200)
        self.client.post("/api/update-email", json={"email": "new@example.invalid"})
        profile = self.api.user_store.get_user("golfer")
        self.assertEqual(profile["preferences"]["favorites"], ["silver-lake"])
        self.assertEqual(profile["email"], "new@example.invalid")
        self.api.user_store.set_user("another", {"tvn_password": "fixture", "golf_password": "1234"})
        with self.client.session_transaction() as session:
            session["username"] = "another"
        self.assertEqual(self.client.get("/api/preferences").json["preferences"]["favorites"], [])

    def test_invalid_home_is_not_saved_or_routed(self):
        for origin in [{"latitude": "nan", "longitude": -82}, {"latitude": 40, "longitude": -74}]:
            self.assertEqual(self.client.post("/api/preferences", json={"home": origin}).status_code, 400)
            self.assertEqual(self.client.post("/api/course-route", json={"course_id": "silver-lake", "origin": origin}).status_code, 400)
        self.catalog.route_to_course.assert_not_called()

    def test_mapping_never_uses_golf_worker(self):
        self.client.get("/api/courses")
        result = self.client.post("/api/course-route", json={"course_id": "silver-lake", "origin": {"latitude": 28.9, "longitude": -82.0}})
        self.assertTrue(result.json["success"])
        self.worker.call.assert_not_called()

    def test_cancel_request_cancels_notification_only_on_confirmed_success(self):
        with patch.object(self.api.request_watches, "cancel_request_watch") as cancel:
            self.client.post("/api/delete-request", json={"request_id": "123456"})
            cancel.assert_not_called()
            self.worker.call.return_value = {"success": True}
            self.client.post("/api/delete-request", json={"request_id": "123456"})
            cancel.assert_called_once_with("golfer", "123456")

    def test_request_party_and_time_validation(self):
        value = {"play_date": "20260912", "max_golfers": 1, "course_type": "Executive", "preference": "Course",
                 "course_choices": ["Silver Lake"], "golfer_ids": ["111", "222"],
                 "time_to_play": "08:00", "earliest_time": "07:00", "latest_time": "10:00"}
        self.assertEqual(self.client.post("/api/submit-request", json=value).status_code, 400)
        value.update(golfer_ids=["111"], earliest_time="09:00")
        self.assertEqual(self.client.post("/api/submit-request", json=value).status_code, 400)
        self.worker.call.assert_not_called()

    def test_failed_notification_remains_retryable(self):
        w = self.api.request_watches
        wid = w.add_watch("golfer", "123456", "20260912", "Saturday", ["Silver Lake"], "fixture@example.invalid")
        w.mark_result(wid, "unknown")
        with patch.object(self.api, "send_request_result", return_value=False) as send:
            self.api._send_pending_request_notifications()
            send.assert_called_once()
        record = w.all_watches()[0]
        self.assertEqual(record["notification_status"], "pending")
        self.assertEqual(record["notification_attempts"], 1)

    # A tee time that came from an advance request reaches everyone on it.
    def request_group(self):
        """Four golfers: the submitter, one with an account and email, one with an
        account but no email, and one with no account."""
        store = self.api.user_store
        store.update_user("golfer", lambda u: u.update(primary={"id": "111", "name": "Test Golfer"}))
        store.set_user("partner", {"tvn_password": "x", "golf_password": "1", "email": "partner@example.invalid",
                                   "primary": {"id": "222", "name": "Test Partner"}})
        store.set_user("noemail", {"tvn_password": "x", "golf_password": "1", "email": "",
                                   "primary": {"id": "333", "name": "No Email"}})
        store.set_user("outsider", {"tvn_password": "x", "golf_password": "1", "email": "outsider@example.invalid",
                                    "primary": {"id": "999", "name": "Not Playing"}})
        w = self.api.request_watches
        wid = w.add_watch("golfer", "123456", "20260912", "Saturday, 9/12/2026", ["Silver Lake"],
                          "fixture@example.invalid", preferences={"golfer_ids": ["111", "222", "333", "444"]})
        with closing(w._connect()) as conn, conn:
            conn.execute("UPDATE request_watches SET check_after='2000-01-01 00:00:00' WHERE id=?", (wid,))
        return {"reservation_no": "654321", "course": "Silver Lake", "play_date": "2026-09-12",
                "display_time": "8:15 AM", "time": "8:15 AM"}

    def outbox(self):
        with closing(self.api.request_watches._connect()) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM notification_outbox ORDER BY id").fetchall()]

    def run_watch_pass(self, reservations, send):
        self.worker.call.return_value = {"success": True, "verified": True, "reservations": reservations}
        with patch.object(self.api, "send_request_result", send):
            self.api._run_due_request_checks()
            self.api._send_pending_request_notifications()
            self.api._send_pending_outbox()

    def test_assigned_request_emails_every_registered_golfer_once(self):
        reservation = self.request_group()
        send = Mock(return_value=True)
        self.run_watch_pass([reservation], send)
        self.assertEqual([c.args[0] for c in send.call_args_list],
                         ["fixture@example.invalid", "partner@example.invalid"])
        partner = send.call_args_list[1]
        self.assertEqual(partner.args[1], "matched")
        self.assertEqual(partner.kwargs["requested_by"], "Test Golfer")
        self.assertEqual(partner.kwargs["play_date_label"], "Saturday, 9/12/2026")
        self.assertEqual(partner.kwargs["reservation"]["reservation_no"], "654321")
        self.assertEqual([(r["username"], r["status"]) for r in self.outbox()], [("partner", "sent")])
        self.run_watch_pass([reservation], send)  # later passes never repeat it
        self.assertEqual(send.call_count, 2)

    def test_assigned_request_follows_the_golfers_listed_on_the_reservation(self):
        reservation = self.request_group()
        watch = self.api.request_watches.all_watches()[0]
        self.api._enqueue_result_for_group(watch, self.api.user_store.get_user("golfer"),
                                           {**reservation, "golfer_ids": ["111", "999"]})
        self.assertEqual([r["username"] for r in self.outbox()], ["outsider"])

    def test_failed_group_email_retries_without_repeating_the_submitter(self):
        reservation = self.request_group()
        send = Mock(side_effect=lambda email, *a, **k: email != "partner@example.invalid")
        self.run_watch_pass([reservation], send)
        row = self.outbox()[0]
        self.assertEqual((row["status"], row["attempts"]), ("pending", 1))
        self.assertEqual(self.api.request_watches.all_watches()[0]["notification_status"], "sent")

    def test_group_email_problem_never_blocks_the_submitter(self):
        reservation = self.request_group()
        send = Mock(return_value=True)
        with patch.object(self.api, "_enqueue_result_for_group", side_effect=RuntimeError("boom")):
            self.run_watch_pass([reservation], send)
        self.assertEqual([c.args[0] for c in send.call_args_list], ["fixture@example.invalid"])

    def test_unconfirmed_request_emails_only_the_submitter(self):
        self.request_group()
        send = Mock(return_value=True)
        with patch.object(self.api.request_watches, "bump_attempt", return_value=True):
            self.run_watch_pass([], send)
        self.assertEqual([c.args[:2] for c in send.call_args_list], [("fixture@example.invalid", "unknown")])
        self.assertEqual(self.outbox(), [])

    def test_group_request_email_names_the_submitter(self):
        reservation = {"reservation_no": "654321", "course": "Silver Lake", "display_time": "8:15 AM"}
        with patch.object(email_notifications, "send_email", return_value=True) as send:
            email_notifications.send_request_result("a@example.invalid", "matched", "Saturday", [], reservation,
                                                    requested_by="Pat <b>")
            email_notifications.send_request_result("a@example.invalid", "matched", "Saturday", [], reservation)
        _to, _subject, text, html = send.call_args_list[0].args
        self.assertIn("the request Pat <b> submitted for your group", text)
        self.assertIn("Pat &lt;b&gt;", html)
        self.assertIn("8:15 AM", text)
        self.assertIn("matching your request details", send.call_args_list[1].args[2])

    # Every account must be linked to its own golfer, as the Villages site reports it.
    def mislinked(self, username="partner", **changes):
        """An account from before the fix, linked to the first name in its list."""
        profile = {"tvn_password": "x", "golf_password": "1", "email": f"{username}@example.invalid",
                   "primary": {"id": "100", "name": "Alice First"},
                   "buddies": [{"id": "100", "name": "Alice First"}, {"id": "222", "name": "Test Partner"}]}
        self.api.user_store.set_user(username, {**profile, **changes})

    def link_pass(self, *own_ids):
        self.worker.call.side_effect = lambda name, **k: (
            {"success": True} if name == "release_session" else
            {"success": True, "verified": True, "reservations": [], "own_golfer_id": own_ids[0]})
        with patch.object(self.api, "_watch_pause"), patch.object(self.api, "_worker", None), \
             patch.object(self.api.heatmap, "in_blackout", return_value=False):
            self.api._worker_activity.clear()
            self.api._link_own_golfers()
        self.worker.call.side_effect = None

    def test_every_account_is_linked_to_its_own_golfer_once(self):
        self.api.user_store.delete_user("golfer")
        self.mislinked()
        self.link_pass("222")
        profile = self.api.user_store.get_user("partner")
        self.assertEqual(profile["primary"], {"id": "222", "name": "Test Partner"})
        self.assertTrue(self.api._own_golfer_linked(profile))
        self.assertEqual([c.args[0] for c in self.worker.call.call_args_list], ["view_my_tee_times", "release_session"])
        self.link_pass("222")
        self.assertEqual(self.worker.call.call_count, 2, "a confirmed account is not checked again")
        # The corrected golfer is emailed when someone else books them.
        booked = {"reservation_no": "1", "display_time": "8:00 AM", "date_label": "Saturday"}
        self.assertEqual([r["username"] for r in self.api._booking_recipients(["222"], booked, "Silver Lake", None)],
                         ["partner"])

    def test_unconfirmed_link_waits_a_day_and_never_guesses(self):
        self.api.user_store.delete_user("golfer")
        self.mislinked(primary=None)
        self.link_pass(None)
        profile = self.api.user_store.get_user("partner")
        self.assertIsNone(profile["primary"])
        self.assertFalse(self.api._own_golfer_linked(profile))
        calls = self.worker.call.call_count
        self.link_pass("222")
        self.assertEqual(self.worker.call.call_count, calls, "no second sign-in within a day")

    def test_link_check_yields_to_golfers_and_the_morning_rush(self):
        self.mislinked()
        with patch.object(self.api, "_heatmap_worker_quiet", return_value=False):
            self.api._link_own_golfers()
        with patch.object(self.api.heatmap, "in_blackout", return_value=True):
            self.api._link_own_golfers()
        self.worker.call.assert_not_called()

    def test_normal_use_corrects_the_link_and_hides_the_id_from_the_page(self):
        self.api.user_store.update_user("golfer", lambda u: u.update(primary={"id": "222", "name": "Test Buddy"}))
        self.worker.call.return_value = {"success": True, "verified": True, "reservations": [], "own_golfer_id": "111"}
        response = self.client.get("/api/my-tee-times")
        self.assertNotIn("own_golfer_id", response.json)
        self.assertEqual(self.api.user_store.get_user("golfer")["primary"]["name"], "Test Golfer")

    def test_refresh_keeps_the_link_when_the_site_does_not_name_the_golfer(self):
        self.api.user_store.update_user("golfer", lambda u: u.update(primary={"id": "111", "name": "Test Golfer"}))
        self.worker.call.return_value = {"success": True, "primary": None, "own_golfer_id": None,
                                         "buddies": [{"id": "100", "name": "Alice First"}]}
        self.assertEqual(self.client.post("/api/refresh-buddies").status_code, 200)
        self.assertEqual(self.api.user_store.get_user("golfer")["primary"]["id"], "111")

    def test_due_watch_checks_are_capped_and_paused(self):
        w = self.api.request_watches
        ids = [w.add_watch(f"user{i}", None, "20260912", "Saturday", [], "") for i in range(3)]
        past = "2000-01-01 00:00:00"
        with closing(w._connect()) as conn, conn:
            for wid in ids:
                conn.execute("UPDATE request_watches SET check_after=? WHERE id=?", (past, wid))
        self.worker.call.return_value = {"success": True, "verified": True, "reservations": []}
        fixture_user = self.api.user_store.get_user("golfer")
        with patch.object(self.api, "_WATCH_BATCH_LIMIT", 2), \
             patch.object(self.api, "_watch_pause") as pause, \
             patch.object(self.api, "_get_user", return_value=fixture_user):
            self.api._run_due_request_checks()
        self.assertEqual(self.worker.call.call_count, 2)
        pause.assert_called_once()

    def test_refresh_buddies_without_body_reaches_worker(self):
        self.worker.call.return_value = {
            "success": True,
            "buddies": [{"id": "333", "name": "New Buddy"}],
            "primary": {"id": "111", "name": "Test Golfer"},
        }
        response = self.client.post("/api/refresh-buddies")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["ok"])
        self.assertEqual(self.worker.call.call_args.args[0], "fetch_buddy_list")

    def test_busy_mutation_returns_409(self):
        self.worker.call.return_value = {"success": False, "busy": True, "error": "busy"}
        response = self.client.post("/api/book", json=self.booking())
        self.assertEqual(response.status_code, 409)
        self.assertTrue(response.json["busy"])
        response = self.client.post("/api/delete-reservation", json={"reservation_no": "123456"})
        self.assertEqual(response.status_code, 409)
        self.assertTrue(response.json["busy"])

    def test_mutations_pass_exclusive_key(self):
        self.client.post("/api/book", json=self.booking())
        self.assertEqual(self.worker.call.call_args.kwargs["exclusive_key"], "golfer")

    def test_booking_success_enqueues_durable_confirmation(self):
        self.worker.call.return_value = {
            "success": True, "golfer_ids": ["111"], "reservation_no": "654321",
            "course": "Silver Lake", "display_time": "8:00 AM", "date_label": "Saturday, 9/12/2026",
        }
        with patch.object(self.api, "threading") as fake_threading:
            response = self.client.post("/api/book", json=self.booking())
            fake_threading.Thread.assert_not_called()
        self.assertTrue(response.json["success"])
        with closing(self.api.request_watches._connect()) as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM notification_outbox").fetchall()]
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["username"], "golfer")
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["attempts"], 0)
        payload = json.loads(row["payload"])
        self.assertEqual(payload["golfer_names"], ["Test Golfer"])

    def test_booking_success_survives_email_enqueue_failure(self):
        self.worker.call.return_value = {
            "success": True, "golfer_ids": ["111"], "reservation_no": "654321",
            "course": "Silver Lake", "display_time": "8:00 AM", "date_label": "Saturday, 9/12/2026",
        }
        with patch.object(self.api, "_booking_recipients", side_effect=RuntimeError("boom")):
            response = self.client.post("/api/book", json=self.booking())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["success"])
        self.assertEqual(response.json["reservation_no"], "654321")

        # A malformed buddy record (missing "id") must not raise either, and
        # the booker's own confirmation must still be enqueued.
        self.api.user_store.set_user("golfer", {
            "tvn_password": "fixture", "golf_password": "1234", "email": "fixture@example.invalid",
            "buddies": [{"name": "No Id Buddy"}],
        })
        response = self.client.post("/api/book", json=self.booking())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["success"])
        with closing(self.api.request_watches._connect()) as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM notification_outbox").fetchall()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["username"], "golfer")

    def test_outbox_retries_failed_booking_email(self):
        w = self.api.request_watches
        outbox_id = w.enqueue_notification(
            "booking_confirmation", "golfer", "fixture@example.invalid",
            {"reservation_no": "1", "course": "Silver Lake", "display_time": "8:00 AM",
             "date_label": "Saturday", "golfer_names": ["Test Golfer"]},
        )
        with patch.object(self.api, "send_booking_confirmation", return_value=False) as send:
            self.api._send_pending_outbox()
            send.assert_called_once()
        with closing(w._connect()) as conn:
            row = dict(conn.execute("SELECT * FROM notification_outbox WHERE id=?", (outbox_id,)).fetchone())
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["attempts"], 1)

        with closing(w._connect()) as conn, conn:
            conn.execute(
                "UPDATE notification_outbox SET notify_after=? WHERE id=?", ("2000-01-01 00:00:00", outbox_id)
            )

        with patch.object(self.api, "send_booking_confirmation", return_value=True) as send:
            self.api._send_pending_outbox()
            send.assert_called_once()
        with closing(w._connect()) as conn:
            row = dict(conn.execute("SELECT * FROM notification_outbox WHERE id=?", (outbox_id,)).fetchone())
        self.assertEqual(row["status"], "sent")

    def test_concurrent_outbox_senders_send_once(self):
        w = self.api.request_watches
        outbox_id = w.enqueue_notification(
            "booking_confirmation", "golfer", "fixture@example.invalid",
            {"reservation_no": "1", "course": "Silver Lake", "display_time": "8:00 AM",
             "date_label": "Saturday", "golfer_names": ["Test Golfer"]},
        )
        calls = []

        def slow_send(*args, **kwargs):
            calls.append((args, kwargs))
            time.sleep(0.2)
            return True

        with patch.object(self.api, "send_booking_confirmation", side_effect=slow_send):
            threads = [threading.Thread(target=self.api._send_pending_outbox) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

        self.assertEqual(len(calls), 1)
        with closing(w._connect()) as conn:
            row = dict(conn.execute("SELECT * FROM notification_outbox WHERE id=?", (outbox_id,)).fetchone())
        self.assertEqual(row["status"], "sent")

    def test_unknown_outbox_kind_fails_immediately(self):
        w = self.api.request_watches
        outbox_id = w.enqueue_notification("mystery_kind", "golfer", "fixture@example.invalid", {"x": 1})
        self.api._send_pending_outbox()
        with closing(w._connect()) as conn:
            row = dict(conn.execute("SELECT * FROM notification_outbox WHERE id=?", (outbox_id,)).fetchone())
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["attempts"], 1)

    def test_course_route_reports_service_failure_as_json(self):
        origin = {"latitude": 28.9, "longitude": -82.0}
        payload = {"course_id": "silver-lake", "origin": origin}

        self.catalog.route_to_course = Mock(side_effect=RuntimeError("x"))
        response = self.client.post("/api/course-route", json=payload)
        self.assertEqual(response.status_code, 502)
        self.assertFalse(response.json["success"])

        self.catalog.route_to_course = Mock(return_value={"success": False, "error": "unknown course"})
        response = self.client.post("/api/course-route", json=payload)
        self.assertEqual(response.status_code, 404)

        self.catalog.route_to_course = Mock(
            return_value={"success": False, "error": "routing service unavailable: URLError"}
        )
        response = self.client.post("/api/course-route", json=payload)
        self.assertEqual(response.status_code, 502)

    def test_catalog_unavailable_returns_503_not_500(self):
        self.catalog.get_courses = Mock(side_effect=self.catalog.CatalogUnavailable("boom"))
        response = self.client.get("/api/courses")
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json["success"])

        response = self.client.post("/api/preferences", json={"favorites": ["silver-lake"]})
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json["ok"])

        self.catalog.get_courses = lambda: [{"id": "silver-lake", "name": "Silver Lake"}]
        self.catalog.route_to_course = Mock(side_effect=self.catalog.CatalogUnavailable("boom"))
        response = self.client.post(
            "/api/course-route",
            json={"course_id": "silver-lake", "origin": {"latitude": 28.9, "longitude": -82.0}},
        )
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json["success"])

    def test_tee_times_accepts_band_keys_and_rejects_legacy_regions(self):
        self.worker.call.return_value = {"success": True, "search_id": "test", "times": []}
        response = self.client.post("/api/tee-times", json=self.booking(region_filter="between-the-6s"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.worker.call.call_args.kwargs["region_filter"], "between-the-6s")

        self.worker.call.reset_mock()
        response = self.client.post("/api/tee-times", json=self.booking(region_filter="north"))
        self.assertEqual(response.status_code, 400)
        self.worker.call.assert_not_called()

    def test_map_image_validates_and_serves_png(self):
        params = {"min_lon": "-82.02", "min_lat": "28.88", "max_lon": "-81.96", "max_lat": "28.94", "h": "600"}
        response = self.client.get("/api/map-image", query_string=params)
        self.assertEqual(response.status_code, 400)

        params["w"] = "800"
        response = self.client.get("/api/map-image", query_string=params)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "image/png")
        self.assertIn("max-age", response.headers.get("Cache-Control", ""))

        self.catalog.map_image = Mock(return_value=(None, "map service unavailable: URLError", 502))
        response = self.client.get("/api/map-image", query_string=params)
        self.assertEqual(response.status_code, 502)
        self.assertFalse(response.json["success"])

    def test_map_image_requires_auth(self):
        with self.client.session_transaction() as session:
            session.clear()
        response = self.client.get("/api/map-image", query_string={
            "min_lon": "-82.02", "min_lat": "28.88", "max_lon": "-81.96", "max_lat": "28.94",
            "w": "800", "h": "600",
        })
        self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
