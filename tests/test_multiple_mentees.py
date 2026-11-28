import json
import tempfile
import unittest
from pathlib import Path

from app import app


class MultipleMenteesTests(unittest.TestCase):
    """One mentor can mentor several students; mentees are invited to ask about small groups."""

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
             "subjects": [], "is_coordinator": True, "email": "coord@example.com"},
            {"id": 2, "username": "mentor", "name": ["Mia", "Mentor"], "role": "mentor", "partners": [],
             "subjects": ["maths"], "email": "mentor@example.com"},
        ] + [
            {"id": id, "username": f"student{id}", "name": [f"Student{id}", "Example"], "role": "mentee",
             "centre": "Example Centre", "partners": [], "subjects": ["maths"], "email": f"s{id}@example.com"}
            for id in (3, 4, 5)
        ]
        Path(app.config["USERS_FILE"]).write_text(json.dumps(users))
        self.client = app.test_client()

    def sign_in(self, user_id):
        with self.client.session_transaction() as session:
            session.clear()
            session["user_id"] = user_id
            session["csrf_token"] = "test-csrf"

    def link(self, mentor_id, mentee_id):
        return self.client.post("/coordinator/pairings", data={
            "_csrf_token": "test-csrf", "action": "link", "mentor_id": str(mentor_id), "mentee_id": str(mentee_id)})

    def test_mentor_can_be_linked_to_several_mentees(self):
        self.sign_in(1)
        for mentee_id in (3, 4, 5):
            self.assertEqual(self.link(2, mentee_id).status_code, 302)
        saved = {user["id"]: user for user in json.loads(Path(app.config["USERS_FILE"]).read_text())}
        self.assertEqual(saved[2]["partners"], [3, 4, 5])
        self.assertIn("· 3 mentees</option>", self.client.get("/coordinator/pairings").get_data(as_text=True))

        self.sign_in(2)
        dashboard = self.client.get("/dashboard").get_data(as_text=True)
        for mentee_id in (3, 4, 5):
            self.assertIn(f'href="/pairings/2/{mentee_id}"', dashboard)
            self.assertEqual(self.client.get(f"/pairings/2/{mentee_id}").status_code, 200)

    def test_unlinking_one_mentee_keeps_the_others(self):
        self.sign_in(1)
        for mentee_id in (3, 4):
            self.link(2, mentee_id)
        self.client.post("/coordinator/pairings", data={
            "_csrf_token": "test-csrf", "action": "unlink", "mentor_id": "2", "mentee_id": "3"})
        saved = {user["id"]: user for user in json.loads(Path(app.config["USERS_FILE"]).read_text())}
        self.assertEqual(saved[2]["partners"], [4])

    def test_only_mentees_see_small_group_invitation(self):
        self.sign_in(3)
        self.assertIn("small group with your friend", self.client.get("/dashboard").get_data(as_text=True))
        self.sign_in(2)
        self.assertNotIn("small group with your friend", self.client.get("/dashboard").get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
