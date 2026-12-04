from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app import app
from learning import activity_for_user, get_db
from push_notifications import deliver_one


class GroupPairingTests(unittest.TestCase):
    """One mentor, several mentees, one shared room and chat."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        keys = ["TESTING", "USERS_FILE", "LEARNING_DATABASE"]
        original = {key: app.config[key] for key in keys}
        self.addCleanup(lambda: app.config.update(original))
        app.config.update(TESTING=True, USERS_FILE=str(root / "users.json"), LEARNING_DATABASE=str(root / "learning.sqlite3"))
        users = [
            {"id": 1, "username": "coord", "name": ["Co", "Ordinator"], "role": "mentor", "partners": [],
             "subjects": [], "is_coordinator": True},
            {"id": 2, "username": "mia", "name": ["Mia", "Mentor"], "role": "mentor", "partners": [6], "subjects": ["maths"]},
            {"id": 7, "username": "pending", "name": ["Pat", "Pending"], "role": "mentor", "partners": [],
             "subjects": [], "mentor_approval_status": "pending"},
            {"id": 8, "username": "sam", "name": ["Sam", "Second"], "role": "mentor", "partners": [3], "subjects": ["maths"]},
        ] + [
            {"id": id, "username": f"student{id}", "name": [f"Student{id}", "Example"], "role": "mentee",
             "centre": "Example Centre", "partners": {3: [8], 6: [2]}.get(id, []), "subjects": ["maths"]}
            for id in (3, 4, 5, 6)
        ]
        Path(app.config["USERS_FILE"]).write_text(json.dumps(users))
        self.client = app.test_client()

    def sign_in(self, user_id):
        with self.client.session_transaction() as session:
            session.clear()
            session["user_id"] = user_id
            session["csrf_token"] = "test-csrf"

    def create_group(self, mentor_id=2, mentee_ids=(3, 4), name="Maths group"):
        self.sign_in(1)
        return self.client.post("/coordinator/groups", data={
            "_csrf_token": "test-csrf", "name": name, "mentor_id": str(mentor_id),
            "mentee_ids": [str(id) for id in mentee_ids]})

    def update_group(self, action, group_id=1, **fields):
        self.sign_in(1)
        return self.client.post(f"/coordinator/groups/{group_id}", data={"_csrf_token": "test-csrf", "action": action, **fields})

    def lesson_form(self, days=2):
        start = datetime.now(ZoneInfo("Asia/Kuala_Lumpur")) + timedelta(days=days)
        return {"_csrf_token": "test-csrf", "title": "Group fractions", "scheduled_at": start.strftime("%Y-%m-%dT%H:%M"),
                "planned_minutes": "60", "zoom_url": "https://meet.google.com/abc-defg-hij"}

    def test_coordinator_creates_group_and_every_member_shares_the_room(self):
        response = self.create_group(mentee_ids=(3, 4, 5))
        self.assertEqual(response.status_code, 302)
        page = self.client.get("/coordinator/pairings").get_data(as_text=True)
        self.assertIn("Maths group", page)
        self.assertIn('href="/coordinator/pairings/2/g1"', page)

        for user_id in (2, 3, 4, 5):
            self.sign_in(user_id)
            dashboard = self.client.get("/dashboard").get_data(as_text=True)
            self.assertIn('href="/pairings/2/g1"', dashboard)
            room = self.client.get("/pairings/2/g1")
            self.assertEqual(room.status_code, 200)
            self.assertIn("Group chat", room.get_data(as_text=True))

        self.sign_in(6)  # Mia's 1:1 mentee is not in the group.
        self.assertEqual(self.client.get("/pairings/2/g1").status_code, 403)
        self.assertNotIn("/pairings/2/g1", self.client.get("/dashboard").get_data(as_text=True))
        self.sign_in(1)
        self.assertEqual(self.client.get("/coordinator/pairings/2/g1").status_code, 200)

    def test_group_chat_is_shared_by_all_members(self):
        self.create_group(mentee_ids=(3, 4, 5))
        with app.app_context(), get_db() as db:
            for user_id in (2, 3, 4):
                db.execute("INSERT INTO push_subscriptions(endpoint, user_id, subscription, vapid_key, updated_at) "
                           "VALUES (?, ?, '{}', 'key', 0)", (f"https://push.example/{user_id}", user_id))
        self.sign_in(3)
        sent = self.client.post("/pairings/2/g1/messages", data={"_csrf_token": "test-csrf", "message": "Hi everyone!"})
        self.assertEqual(sent.status_code, 200)
        with app.app_context():
            recipients = {row["recipient_id"] for row in get_db().execute("SELECT recipient_id FROM push_outbox")}
        self.assertEqual(recipients, {2, 4})  # Everyone subscribed except the sender.

        for user_id in (2, 4, 5):
            self.sign_in(user_id)
            messages = self.client.get("/pairings/2/g1/messages").get_json()["messages"]
            self.assertEqual([(m["body"], m["sender"]) for m in messages], [("Hi everyone!", "Student3 Example")])
        self.sign_in(6)
        self.assertEqual(self.client.get("/pairings/2/g1/messages").status_code, 403)

        with patch("push_notifications.ready", return_value=True), patch("push_notifications.public_key", return_value="key"), \
                patch("push_notifications.webpush") as send, app.app_context():
            while deliver_one():
                pass
        notices = [json.loads(call.kwargs["data"]) for call in send.call_args_list]
        self.assertEqual(len(notices), 2)
        self.assertTrue(all(n["url"] == "/pairings/2/g1#chat" and "group chat" in n["body"] for n in notices))

    def test_group_lessons_reach_every_member_and_check_their_other_lessons(self):
        self.create_group(mentee_ids=(3, 4))
        self.sign_in(2)
        response = self.client.post("/pairings/2/g1/lessons", data=self.lesson_form())
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/pairings/2/g1#lessons"))
        for user_id in (3, 4):
            self.sign_in(user_id)
            self.assertIn("Group fractions", self.client.get("/dashboard").get_data(as_text=True))
            self.assertEqual(self.client.post("/pairings/2/g1/lessons", data=self.lesson_form(days=3)).status_code, 403)

        # Overlaps are checked across group and 1:1 lessons for every person involved.
        self.sign_in(2)
        clash = self.client.post("/pairings/2/6/lessons", data=self.lesson_form())
        self.assertEqual(clash.status_code, 409)
        self.assertIn("You already have a lesson scheduled", clash.get_data(as_text=True))
        self.sign_in(8)  # Student 3's other mentor.
        clash = self.client.post("/pairings/8/3/lessons", data=self.lesson_form())
        self.assertEqual(clash.status_code, 409)
        self.assertIn("The mentee already has a lesson scheduled", clash.get_data(as_text=True))
        self.assertEqual(self.client.post("/pairings/8/3/lessons", data=self.lesson_form(days=4)).status_code, 302)
        self.sign_in(2)
        clash = self.client.post("/pairings/2/g1/lessons", data=self.lesson_form(days=4))
        self.assertEqual(clash.status_code, 409)
        self.assertIn("A student in this group already has a lesson scheduled", clash.get_data(as_text=True))

    def test_recorded_group_lesson_counts_for_each_member_and_survives_removal(self):
        self.create_group(mentee_ids=(3, 4))
        start = int(time.time()) - 7200
        with app.app_context(), get_db() as db:
            db.execute("""INSERT INTO lessons(id, mentor_id, mentee_id, title, scheduled_at, planned_minutes, zoom_url,
                created_by, created_at, recording_seconds, recorded_at) VALUES ('l1', 2, -1, 'Past group lesson', ?, 60,
                'https://zoom.us/j/1', 2, ?, 1800, ?)""", (start, start, start + 3600))
        self.update_group("remove_member", mentee_id="4")
        with app.test_request_context():
            self.assertEqual(activity_for_user(3)["hours"], 0.5)
            self.assertEqual(activity_for_user(4)["hours"], 0.5)  # Removed, but history is kept.
            self.assertFalse(activity_for_user(4)["finished"][0]["active_pair"])
        self.sign_in(4)
        self.assertEqual(self.client.get("/pairings/2/g1").status_code, 403)
        self.assertNotIn("/pairings/2/g1\"", self.client.get("/dashboard").get_data(as_text=True))

        self.update_group("add_members", mentee_ids=["4"])
        self.sign_in(4)
        self.assertEqual(self.client.get("/pairings/2/g1").status_code, 200)

    def test_archiving_closes_the_room_for_members_but_not_coordinators(self):
        self.create_group()
        self.update_group("archive")
        self.sign_in(3)
        self.assertEqual(self.client.get("/pairings/2/g1").status_code, 403)
        self.sign_in(1)
        page = self.client.get("/coordinator/pairings/2/g1").get_data(as_text=True)
        self.assertIn("This group is inactive", page)
        self.update_group("restore")
        self.sign_in(3)
        self.assertEqual(self.client.get("/pairings/2/g1").status_code, 200)

    def test_group_validation(self):
        self.assertEqual(self.create_group(mentee_ids=(3,)).status_code, 400)
        self.assertEqual(self.create_group(mentee_ids=(3, 2)).status_code, 400)  # 2 is a mentor.
        self.assertEqual(self.create_group(mentor_id=7).status_code, 409)  # Mentor not yet approved.
        self.assertEqual(self.create_group(name="  ").status_code, 400)
        self.sign_in(2)
        self.assertEqual(self.client.post("/coordinator/groups", data={
            "_csrf_token": "test-csrf", "name": "x", "mentor_id": "2", "mentee_ids": ["3", "4"]}).status_code, 403)
        # Group rooms only open under their own mentor.
        self.create_group()
        self.sign_in(1)
        self.assertEqual(self.client.get("/coordinator/pairings/7/g1").status_code, 404)
        self.assertEqual(self.client.get("/coordinator/pairings/2/g99").status_code, 404)


if __name__ == "__main__":
    unittest.main()
