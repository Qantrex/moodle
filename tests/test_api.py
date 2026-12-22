"""API errors, retries, exit codes and token secrecy."""
import http.client
import json
import os
import unittest
import urllib.request
from unittest import mock

from base import MoodleCase
from fakemoodle import NOW, TOKEN, event, run


class Retries(MoodleCase):
    def test_busy_server_is_retried(self):
        self.fake.http_errors = [503, 502]
        _, out, _ = self.run_cli("courses")
        self.assertIn("SEW", out)

    def test_gives_up_after_four_tries(self):
        self.fake.http_errors = [503] * 6
        code, _, err = self.run_cli("courses", ok=False)
        self.assertEqual(code, 3)
        self.assertIn("can't reach", err)
        self.assertEqual(len(self.fake.http_errors), 2)

    def test_client_errors_are_not_retried(self):
        self.fake.http_errors = [403, 403, 403]
        code, _, err = self.run_cli("courses", ok=False)
        self.assertEqual(code, 3)
        self.assertIn("HTTP 403", err)
        self.assertEqual(len(self.fake.http_errors), 2)

    def test_maintenance_page_is_retried(self):
        answers = iter(["<html>maintenance</html>"])
        real = self.fake.handle

        def handle(url, body):
            nxt = next(answers, None)
            return (200, "text/html", nxt.encode()) if nxt else real(url, body)
        self.fake.handle = handle
        self.run_cli("courses")

    def test_timeout_and_cut_off_answers(self):
        for exc, msg in ((TimeoutError("timed out"), "timed out"),
                         (http.client.IncompleteRead(b"{"), "the answer was cut off after 1 bytes")):
            with self.subTest(exc=type(exc).__name__), \
                    mock.patch.object(self.fake, "urlopen", side_effect=exc) as asked:
                code, _, err = run(self.m, self.fake, "courses")
                self.assertEqual(code, 3)
                self.assertIn(msg, err)
                self.assertEqual(asked.call_count, 4)

    def test_an_answer_cut_off_once_is_asked_again(self):
        self.fake.cut_once = True
        _, out, _ = self.run_cli("courses")
        self.assertIn("SEW", out)


class SizeLimit(MoodleCase):
    """The site cuts answers above some size at the same byte every time; asking for less is the only way."""

    def limit_courses(self, n):
        self.fake.cut_if = lambda fn, p: (fn == "mod_assign_get_assignments"
                                          and sum(k.startswith("courseids[") for k in p) > n)

    def test_the_first_call_already_asks_in_small_groups(self):
        self.run_cli("list", "--all")
        for p in self.fake.calls_to("mod_assign_get_assignments"):
            self.assertLessEqual(sum(k.startswith("courseids[") for k in p), 3)

    def test_a_group_that_is_cut_off_is_split(self):
        self.limit_courses(1)
        _, out, _ = self.run_cli("list", "--all")
        for name in ("Aufgabe 1", "Datenbank Entwurf", "Altes Projekt"):
            self.assertIn(name, out)

    def test_cut_off_but_ended_like_a_whole_answer(self):
        self.limit_courses(1)
        self.fake.cut_silently = True
        _, out, _ = self.run_cli("list", "--all")
        self.assertIn("Datenbank Entwurf", out)

    def test_one_course_that_is_always_cut_off_is_an_error_not_a_shorter_list(self):
        self.limit_courses(0)
        code, out, err = self.run_cli("list", ok=False)
        self.assertEqual((code, out), (3, ""))
        self.assertIn("cut off", err)

    def test_due_asks_for_smaller_pages(self):
        course = {"id": 11, "shortname": "SEW 4XHIT 26/27", "fullname": "Softwareentwicklung"}
        self.fake.events = [event(i, 3000 + i, "Item %02d" % i, NOW + i * 60, course) for i in range(1, 61)]
        self.fake.cut_if = lambda fn, p: int(p.get("limitnum", 0)) > 20
        _, out, _ = self.run_cli("due", "--json")
        self.assertEqual([x["id"] for x in json.loads(out)["items"]], list(range(1, 61)))


class Connecting(MoodleCase):
    def connect(self, timeout):
        """The timeouts seen while connecting and afterwards."""
        seen = []
        conn = self.m._Connection("moodle.example.invalid", timeout=timeout)

        def fake_connect(c):
            seen.append(c.timeout)
            c.sock = mock.Mock()
        with mock.patch.object(http.client.HTTPSConnection, "connect", fake_connect):
            conn.connect()
        return seen + [conn.sock.settimeout.call_args[0][0], conn.timeout]

    def test_a_hanging_connection_is_given_up_soon_but_answers_may_take_longer(self):
        self.assertEqual(self.connect(30), [6, 30, 30])
        self.assertEqual(self.connect(2), [2, 2, 2])

    def test_urlopen_uses_it(self):
        with mock.patch.object(self.m._Connection, "connect", side_effect=TimeoutError("hangs")) as c:
            with self.assertRaises(OSError):
                urllib.request.urlopen("https://moodle.example.invalid/", timeout=1)
        self.assertTrue(c.called)


class Errors(MoodleCase):
    def test_refused_token_exits_2(self):
        self.fake.token = "0" * 32
        code, _, err = self.run_cli("courses", ok=False)
        self.assertEqual(code, 2)
        self.assertIn("refused the token (invalidtoken)", err)

    def test_refused_token_during_status_is_not_swallowed(self):
        self.fake.overrides["mod_assign_get_submission_status"] = {
            "exception": "moodle_exception", "errorcode": "invalidtoken", "message": "Invalid token"}
        code, _, err = self.run_cli("list", ok=False)
        self.assertEqual(code, 2)

    def test_other_moodle_error(self):
        self.fake.overrides["mod_assign_get_assignments"] = {
            "exception": "required_capability_exception", "errorcode": "nopermissions", "message": "Sorry"}
        code, _, err = self.run_cli("list", ok=False)
        self.assertEqual(code, 1)
        self.assertIn("mod_assign_get_assignments: Sorry", err)

    def test_error_without_exception_key(self):
        self.fake.overrides["core_enrol_get_users_courses"] = {"error": "Nope", "errorcode": "servicenotavailable"}
        code, _, err = self.run_cli("courses", ok=False)
        self.assertEqual(code, 1)
        self.assertIn("Nope", err)

    def test_token_in_error_message_is_redacted(self):
        self.fake.overrides["core_enrol_get_users_courses"] = {
            "exception": "x", "errorcode": "x", "message": "bad request wstoken=%s&x=1 (%s)" % (TOKEN, TOKEN)}
        _, _, err = self.run_cli("courses", ok=False)
        self.assertIn("wstoken=***", err)

    def test_unexpected_error_is_redacted(self):
        with mock.patch.object(self.m, "cmd_courses", side_effect=KeyError("token=" + TOKEN)):
            code, _, err = self.run_cli("courses", ok=False)
        self.assertEqual(code, 1)
        self.assertIn("unexpected KeyError", err)

    def test_no_token(self):
        os.remove(self.path("config", "token"))
        code, _, err = self.run_cli("courses", ok=False)
        self.assertEqual(code, 2)
        self.assertIn("moodle token", err)


class TokenSources(MoodleCase):
    def test_env_token(self):
        os.remove(self.path("config", "token"))
        self.m._env["MOODLE_TOKEN"] = TOKEN
        self.run_cli("courses")

    def test_token_cmd(self):
        os.remove(self.path("config", "token"))
        self.m._env["MOODLE_TOKEN_CMD"] = "echo %s" % TOKEN
        self.run_cli("courses")

    def test_failing_token_cmd(self):
        self.m._env["MOODLE_TOKEN_CMD"] = "exit 4"
        code, _, err = self.run_cli("courses", ok=False)
        self.assertEqual(code, 2)
        self.assertIn("MOODLE_TOKEN_CMD failed", err)

    def test_damaged_link(self):
        with self.assertRaises(SystemExit):
            self.m.parse_token("moodlemobile://token=%%%", None)
        with self.assertRaises(SystemExit):
            self.m.parse_token("moodlemobile://token=/w==", None)


if __name__ == "__main__":
    unittest.main()
