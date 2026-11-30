import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ["PS_SCHEDULER"] = "0"
os.environ["ADMIN_PASSWORD"] = "test"
os.environ["ADMIN_SESSION_SECRET"] = "test-secret"

from fastapi.testclient import TestClient

from ps_internet.db import (
    ensure_student,
    excused_ids,
    gateway_config,
    get_student,
    list_audit,
    list_rules,
    observe_rules,
    replace_assignments,
    update_student,
)
from ps_internet.unifi import UnifiError
from ps_internet.web import app


class AdminRuleChoiceTests(unittest.TestCase):
    def setUp(self):
        self._old_db = os.environ.get("APP_DB")
        self._dir = tempfile.TemporaryDirectory()
        os.environ["APP_DB"] = str(Path(self._dir.name) / "app.db")
        ensure_student("ada", "Ada")
        ensure_student("bea", "Bea")
        observe_rules(
            "ada",
            [
                {"id": "fast", "name": "student_uptime_morning", "enabled": True, "description": "07:00–09:00"},
                {"id": "slow", "name": "student_basespeed", "enabled": True, "description": "ALWAYS"},
            ],
        )
        self.client = TestClient(app)
        login = self.client.get("/admin/login")
        token = login.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
        signed_in = self.client.post("/admin/login", data={"password": "test", "csrf": token})
        self.assertEqual(signed_in.status_code, 200)
        self.assertIn("Students", signed_in.text)
        self.assertIn("Ada", signed_in.text)
        self.assertIn("Bea", signed_in.text)
        detail = self.client.get("/admin/students/ada")
        self.assertIn("Assignments", detail.text)
        self.assertNotIn("QoS rules", detail.text)
        self.assertIn("Ada · right now", detail.text)
        self.assertIn("Internet is not being controlled from this page.", detail.text)

    def tearDown(self):
        if self._old_db is None:
            os.environ.pop("APP_DB", None)
        else:
            os.environ["APP_DB"] = self._old_db
        self._dir.cleanup()

    def test_each_rule_can_be_rule_based_override_or_both(self):
        page = self.client.get("/admin/students/ada/settings")
        self.assertIn("Rule based", page.text)
        self.assertIn("Override", page.text)
        self._save("fast", use_rules=True, use_override=False)
        self._save("slow", use_rules=True, use_override=True)
        rows = {rule["policy_id"]: rule for rule in list_rules("ada")}
        self.assertTrue(rows["fast"]["use_rules"])
        self.assertFalse(rows["fast"]["use_override"])
        self.assertTrue(rows["slow"]["use_rules"])
        self.assertTrue(rows["slow"]["use_override"])
        again = self.client.get("/admin/students/ada/settings")
        fast = again.text.split("student_uptime_morning", 1)[1].split("</form>", 1)[0]
        slow = again.text.split("student_basespeed", 1)[1].split("</form>", 1)[0]
        self.assertIn('name="use_rules" value="1" checked', fast)
        self.assertNotIn('name="use_override" value="1" checked', fast)
        self.assertIn('name="use_rules" value="1" checked', slow)
        self.assertIn('name="use_override" value="1" checked', slow)

    def _save(self, policy_id: str, use_rules: bool, use_override: bool) -> None:
        page = self.client.get("/admin/students/ada/settings")
        token = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
        data = {"csrf": token, "policy_id": policy_id, "when_internet": "enable"}
        if use_rules:
            data["use_rules"] = "1"
        if use_override:
            data["use_override"] = "1"
        saved = self.client.post("/admin/students/ada/rules", data=data)
        self.assertEqual(saved.status_code, 200)
        self.assertIn("Rule saved", saved.text)

    def test_excuse_and_rule_changes_can_save_without_a_new_page(self):
        replace_assignments(
            "ada",
            [
                {
                    "assignment_id": "a1",
                    "course": "History",
                    "name": "Outline",
                    "due_date": "2026-11-02",
                    "missing": True,
                    "percent": None,
                    "exempt": False,
                }
            ],
        )
        replace_assignments(
            "bea",
            [
                {
                    "assignment_id": "b1",
                    "course": "French",
                    "name": "Drill",
                    "due_date": "2026-11-01",
                    "missing": True,
                    "percent": None,
                    "exempt": False,
                }
            ],
        )
        page = self.client.get("/admin/students/ada")
        token = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
        excused = self.client.post(
            "/admin/students/ada/excuse",
            data={"csrf": token, "assignment_id": "a1", "excused": "1"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(excused.status_code, 200)
        self.assertTrue(excused.json()["ok"])
        self.assertTrue(excused.json()["excused"])
        self.assertEqual(excused.json()["until"], "")
        self.assertEqual(excused_ids("ada"), {"a1"})
        self.assertEqual(excused_ids("bea"), set())
        rule = self.client.post(
            "/admin/students/ada/rules",
            data={"csrf": token, "policy_id": "slow", "use_override": "1", "when_internet": "disable"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(rule.status_code, 200)
        self.assertTrue(rule.json()["ok"])
        saved = {row["policy_id"]: row for row in list_rules("ada")}["slow"]
        self.assertFalse(saved["use_rules"])
        self.assertTrue(saved["use_override"])
        self.assertEqual(saved["when_internet"], "disable")

    def test_the_public_page_stays_blank_until_that_students_link_is_on(self):
        replace_assignments(
            "ada",
            [{"assignment_id": "a1", "course": "History", "name": "Outline", "due_date": "2026-11-02", "missing": True, "percent": None}],
        )
        replace_assignments(
            "bea",
            [{"assignment_id": "b1", "course": "French", "name": "Drill", "due_date": "2026-11-01", "missing": True, "percent": None}],
        )
        update_student("ada", courses_json='[{"period": "1", "name": "History", "store_code": "Q2", "grade": "D 65"}]')
        home = self.client.get("/")
        self.assertNotIn("History", home.text)
        self.assertNotIn("French", home.text)
        token = get_student("ada")["public_token"]
        hidden = self.client.get(f"/s/{token}")
        self.assertNotIn("History", hidden.text)
        update_student("ada", public_enabled=True)
        shown = self.client.get(f"/s/{token}")
        self.assertIn("History", shown.text)
        self.assertNotIn("French", shown.text)
        self.assertIn("Ada", shown.text)

    def test_a_day_excuse_is_separate_from_the_open_ended_excuse(self):
        replace_assignments(
            "ada",
            [{"assignment_id": "a1", "course": "History", "name": "Outline", "due_date": "2026-11-02", "missing": True, "percent": None}],
        )
        page = self.client.get("/admin/students/ada")
        self.assertIn("1 day", page.text)
        self.assertIn("5 days", page.text)
        token = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
        held = self.client.post(
            "/admin/students/ada/excuse",
            data={"csrf": token, "assignment_id": "a1", "choice": "3"},
            headers={"Accept": "application/json"},
        )
        self.assertTrue(held.json()["ok"])
        self.assertTrue(held.json()["until"])
        self.assertEqual(excused_ids("ada"), {"a1"})
        shown = self.client.get("/admin/students/ada")
        self.assertIn("Until ", shown.text)
        forever = self.client.post(
            "/admin/students/ada/excuse",
            data={"csrf": token, "assignment_id": "a1", "choice": "forever"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(forever.json()["until"], "")
        self.assertEqual(excused_ids("ada"), {"a1"})
        cleared = self.client.post(
            "/admin/students/ada/excuse",
            data={"csrf": token, "assignment_id": "a1", "choice": "clear"},
            headers={"Accept": "application/json"},
        )
        self.assertFalse(cleared.json()["excused"])
        self.assertEqual(excused_ids("ada"), set())

    def test_a_change_shows_up_in_the_activity_log(self):
        replace_assignments(
            "ada",
            [{"assignment_id": "a1", "course": "History", "name": "Outline", "due_date": "2026-11-02", "missing": True, "percent": None}],
        )
        page = self.client.get("/admin/students/ada")
        token = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
        saved = self.client.post(
            "/admin/students/ada/excuse",
            data={"csrf": token, "assignment_id": "a1", "choice": "forever"},
            headers={"Accept": "application/json"},
        )
        self.assertTrue(saved.json()["ok"])
        activity = self.client.get("/admin/audit")
        self.assertEqual(activity.status_code, 200)
        self.assertIn("Activity", activity.text)
        self.assertIn("Ada", activity.text)
        self.assertIn("Excused History · Outline with no end", activity.text)
        self.assertIn("testclient", activity.text)
        self.assertIn("Signed in", activity.text)
        row = next(item for item in list_audit() if item["action"].startswith("Excused"))
        self.assertEqual(row["student_name"], "Ada")
        self.assertEqual(row["client_ip"], "testclient")
        self.assertTrue(row["at"])

    def test_a_failed_sign_in_records_the_address_and_not_the_password(self):
        outsider = TestClient(app)
        login = outsider.get("/admin/login")
        token = login.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
        guess = "super-secret-guess"
        refused = outsider.post("/admin/login", data={"password": guess, "csrf": token})
        self.assertIn("did not match", refused.text)
        failed = [row for row in list_audit() if row["action"] == "Sign-in failed"]
        self.assertTrue(failed)
        self.assertEqual(failed[0]["client_ip"], "testclient")
        self.assertEqual(failed[0]["student_name"], "")
        stored = " ".join(row["action"] + row["student_name"] + row["client_ip"] for row in list_audit())
        self.assertNotIn(guess, stored)
        hidden = outsider.get("/admin/audit", follow_redirects=False)
        self.assertEqual(hidden.status_code, 303)

    def test_expiring_cookies_signs_out_every_browser(self):
        other = TestClient(app)
        login = other.get("/admin/login")
        token = login.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
        signed_in = other.post("/admin/login", data={"password": "test", "csrf": token}, follow_redirects=False)
        self.assertEqual(signed_in.status_code, 303)
        self.assertEqual(other.get("/admin", follow_redirects=False).status_code, 200)

        page = self.client.get("/admin/audit")
        self.assertIn("Expire all cookies right now", page.text)
        token = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
        expired = self.client.post("/admin/expire-sessions", data={"csrf": token}, follow_redirects=False)
        self.assertEqual(expired.status_code, 303)
        self.assertEqual(expired.headers["location"], "/admin/login")

        self.assertEqual(self.client.get("/admin", follow_redirects=False).status_code, 303)
        self.assertEqual(other.get("/admin/students/ada", follow_redirects=False).status_code, 303)
        blocked = other.post(
            "/admin/students/ada/override",
            data={"csrf": token, "internet": "on", "minutes": "30"},
            follow_redirects=False,
        )
        self.assertEqual(blocked.status_code, 303)

        login = self.client.get("/admin/login")
        token = login.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
        again = self.client.post("/admin/login", data={"password": "test", "csrf": token}, follow_redirects=False)
        self.assertEqual(again.status_code, 303)
        self.assertEqual(self.client.get("/admin/audit", follow_redirects=False).status_code, 200)
        self.assertTrue(any(row["action"] == "Expired every signed-in browser" for row in list_audit()))

    def test_gateway_page_saves_a_key_without_showing_it(self):
        old_url = os.environ.get("UNIFI_URL")
        old_key = os.environ.get("UNIFI_API_KEY")
        os.environ["UNIFI_URL"] = "https://gateway.example"
        os.environ["UNIFI_API_KEY"] = "server-key"
        try:
            page = self.client.get("/admin/gateway")
            self.assertEqual(page.status_code, 200)
            self.assertIn("https://gateway.example", page.text)
            self.assertIn("server configuration", page.text)
            self.assertNotIn("server-key", page.text)
            token = page.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
            with patch("ps_internet.web.UnifiClient") as gateway:
                gateway.return_value.__enter__.return_value.list_policies.return_value = []
                saved = self.client.post(
                    "/admin/gateway",
                    data={"csrf": token, "url": "https://192.168.10.10", "api_key": "typed-key"},
                )
            self.assertEqual(saved.status_code, 200)
            self.assertIn("The gateway answered", saved.text)
            self.assertNotIn("typed-key", saved.text)
            self.assertEqual(gateway.call_args.args[0], "https://192.168.10.10")
            self.assertEqual(gateway.call_args.args[2], "typed-key")
            stored = gateway_config()
            self.assertEqual(stored["url"], "https://192.168.10.10")
            self.assertEqual(stored["api_key"], "typed-key")
            token = saved.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
            with patch("ps_internet.web.UnifiClient") as gateway:
                gateway.return_value.__enter__.return_value.list_policies.side_effect = UnifiError(
                    "list qos rules returned HTTP 401"
                )
                kept = self.client.post(
                    "/admin/gateway",
                    data={"csrf": token, "url": "https://192.168.10.10", "api_key": ""},
                )
            self.assertIn("Gateway saved.", kept.text)
            self.assertIn("HTTP 401", kept.text)
            self.assertEqual(gateway_config()["api_key"], "typed-key")
            self.assertNotIn("typed-key", kept.text)
            self.assertTrue(any(row["action"] == "Saved the UniFi gateway connection" for row in list_audit()))
            self.assertFalse(any("typed-key" in row["action"] for row in list_audit()))
            token = kept.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
            rejected = self.client.post(
                "/admin/gateway",
                data={"csrf": token, "url": "not a url", "api_key": "another-key"},
            )
            self.assertIn("must start with https://", rejected.text)
            self.assertEqual(gateway_config()["api_key"], "typed-key")
            self.assertNotIn("another-key", rejected.text)
            token = rejected.text.split('name="csrf" value="', 1)[1].split('"', 1)[0]
            with patch("ps_internet.web.UnifiClient") as gateway:
                gateway.return_value.__enter__.return_value.list_policies.side_effect = OSError("timed-key refused")
                missed = self.client.post(
                    "/admin/gateway",
                    data={"csrf": token, "url": "https://192.168.10.10", "api_key": "timed-key"},
                )
            self.assertIn("Gateway saved.", missed.text)
            self.assertIn("did not answer", missed.text)
            self.assertNotIn("timed-key", missed.text)
            self.assertEqual(gateway_config()["api_key"], "timed-key")
        finally:
            if old_url is None:
                os.environ.pop("UNIFI_URL", None)
            else:
                os.environ["UNIFI_URL"] = old_url
            if old_key is None:
                os.environ.pop("UNIFI_API_KEY", None)
            else:
                os.environ["UNIFI_API_KEY"] = old_key


if __name__ == "__main__":
    unittest.main()
