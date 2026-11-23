import json
import tempfile
import unittest
from pathlib import Path

from app import app


class SignedInPagesTests(unittest.TestCase):
    """Signed-in users only see the platform; marketing pages send them to their dashboard."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        keys = ["TESTING", "USERS_FILE", "LEARNING_DATABASE"]
        original = {key: app.config[key] for key in keys}
        self.addCleanup(lambda: app.config.update(original))
        app.config.update(TESTING=True, USERS_FILE=str(root / "users.json"), LEARNING_DATABASE=str(root / "learning.sqlite3"))
        users = [{"id": 1, "username": "mentor1", "name": ["Mentor", "One"], "role": "mentor", "partners": [],
                  "subjects": ["maths"], "is_coordinator": False, "email": "mentor@example.com"}]
        Path(app.config["USERS_FILE"]).write_text(json.dumps(users))
        self.client = app.test_client()

    def sign_in(self):
        with self.client.session_transaction() as session:
            session["user_id"] = 1
            session["csrf_token"] = "test-csrf"

    def test_marketing_pages_redirect_signed_in_users_to_dashboard(self):
        self.sign_in()
        for path in ("/", "/about", "/students-and-centres", "/volunteer", "/signup"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.location, "/dashboard")

    def test_platform_pages_stay_available_when_signed_in(self):
        self.sign_in()
        for path in ("/dashboard", "/learning-resources", "/code-of-conduct", "/contact"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)

    def test_signed_in_navigation_has_no_marketing_links(self):
        self.sign_in()
        html = self.client.get("/dashboard").get_data(as_text=True)
        for href in ('href="/about"', 'href="/volunteer"', 'href="/students-and-centres'):
            self.assertNotIn(href, html)

    def test_visitors_still_see_marketing_pages(self):
        for path in ("/", "/about", "/students-and-centres", "/volunteer", "/signup"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)


if __name__ == "__main__":
    unittest.main()
