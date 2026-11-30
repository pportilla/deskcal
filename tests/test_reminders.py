"""Offline reminder tests: python -m unittest discover -s tests -p test_reminders.py."""

import copy
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

import requests

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from deskcal import config, reminders, sources  # noqa: E402


class ReminderTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)
        self.event = sources.Event(
            "Private meeting", self.now + timedelta(minutes=10),
            self.now + timedelta(hours=1), False, "Work", "#3584e4",
            uid="event-1", instance="2026-12-01T10:10:00Z", source_id="ics:work",
            recurring=True)
        self.key = reminders.event_key(self.event)
        self.rules = {self.key: {"minutes": 10, "desktop": True, "push": True, "sent": []}}
        self.scheduler = reminders.Scheduler()

    def test_due_channels_are_independent_and_claimed_once(self):
        self.assertEqual(self.scheduler.due([self.event], self.rules,
                                            self.now - timedelta(seconds=1)), [])
        jobs = self.scheduler.due([self.event, self.event], self.rules, self.now)
        self.assertEqual([j[2] for j in jobs], ["desktop", "push"])
        self.assertEqual(self.scheduler.due([self.event], self.rules, self.now), [])
        desktop, push = jobs
        self.scheduler.finished(desktop[1], self.now, True)
        self.rules[self.key]["sent"].append(desktop[1])
        self.scheduler.finished(push[1], self.now, False)
        self.assertEqual(self.scheduler.due([self.event], self.rules,
                                            self.now + timedelta(seconds=59)), [])
        retry = self.scheduler.due([self.event], self.rules, self.now + timedelta(minutes=1))
        self.assertEqual([j[2] for j in retry], ["push"])

    def test_failed_delivery_has_bounded_retries(self):
        self.rules[self.key]["push"] = False
        for minute in range(3):
            now = self.now + timedelta(minutes=minute)
            jobs = self.scheduler.due([self.event], self.rules, now)
            self.assertEqual(len(jobs), 1)
            self.scheduler.finished(jobs[0][1], now, False)
        self.assertEqual(self.scheduler.due([self.event], self.rules,
                                            self.now + timedelta(minutes=3)), [])

    def test_resume_window_and_expiry(self):
        self.assertEqual(len(self.scheduler.due(
            [self.event], self.rules, self.event.start + timedelta(minutes=5))), 2)
        self.assertEqual(reminders.Scheduler().due(
            [self.event], self.rules,
            self.event.start + timedelta(minutes=5, seconds=1)), [])

    def test_persistent_success_and_event_rescheduling(self):
        jobs = self.scheduler.due([self.event], self.rules, self.now)
        self.rules[self.key]["sent"] = [j[1] for j in jobs]
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(config, "CONFIG_DIR", Path(tmp)), \
                    patch.object(config, "CONFIG_FILE", Path(tmp) / "config.json"):
                cfg = copy.deepcopy(config.DEFAULTS)
                cfg["reminders"] = self.rules
                config.save(cfg)
                loaded = config.load()
                self.assertEqual(reminders.Scheduler().due(
                    [self.event], loaded["reminders"], self.now), [])
                if os.name == "posix":
                    self.assertEqual(config.CONFIG_FILE.stat().st_mode & 0o777, 0o600)
        moved = replace(self.event, start=self.event.start + timedelta(minutes=1))
        self.assertEqual(len(reminders.Scheduler().due(
            [moved], self.rules, self.now + timedelta(minutes=1))), 2)

    def test_identity_separates_sources_and_occurrences_not_names(self):
        self.assertEqual(reminders.event_key(replace(self.event, calendar="Renamed")), self.key)
        for changes in ({"source_id": "eds:other"}, {"uid": "other"},
                        {"instance": "next-occurrence"}):
            self.assertNotEqual(reminders.event_key(replace(self.event, **changes)), self.key)
        self.assertEqual(reminders.event_key(replace(self.event, uid="")), "")
        self.assertEqual(reminders.event_key(replace(self.event, source_id="")), "")

    def test_parse_recurrences_and_all_day_events(self):
        ics = b"""BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:daily
DTSTART:20261201T101000Z
DTEND:20261201T111000Z
RRULE:FREQ=DAILY;COUNT=2
SUMMARY:Daily
END:VEVENT
BEGIN:VEVENT
UID:holiday
DTSTART;VALUE=DATE:20261201
SUMMARY:Holiday
END:VEVENT
BEGIN:VEVENT
UID:cancelled
DTSTART:20261201T101000Z
STATUS:CANCELLED
END:VEVENT
END:VCALENDAR
"""
        events = sources.parse_ics(ics, "Work", "#3584e4", self.now.date(),
                                   (self.now + timedelta(days=3)).date(), "eds:work")
        daily = [e for e in events if e.uid == "daily"]
        self.assertEqual(len(daily), 2)
        self.assertNotEqual(reminders.event_key(daily[0]), reminders.event_key(daily[1]))
        self.assertTrue(all(e.source_id == "eds:work" for e in events))
        self.assertFalse(any(e.uid == "cancelled" for e in events))
        holiday = next(e for e in events if e.uid == "holiday")
        self.assertTrue(holiday.all_day)
        self.assertEqual(holiday.start.hour, 0)
        moved_ics = ics.replace(b"DTSTART;VALUE=DATE:20261201", b"DTSTART;VALUE=DATE:20261202")
        moved = next(e for e in sources.parse_ics(
            moved_ics, "Renamed", "#3584e4", self.now.date(),
            (self.now + timedelta(days=3)).date(), "eds:work") if e.uid == "holiday")
        self.assertEqual(reminders.event_key(holiday), reminders.event_key(moved))
        rules = {reminders.event_key(holiday):
                 {"minutes": 0, "desktop": True, "push": False}}
        self.assertEqual(len(self.scheduler.due([holiday], rules, holiday.start)), 1)

    def test_configuration_rejects_malformed_rules(self):
        for bad in (None, [], "bad"):
            self.assertEqual(reminders.clean_rules(bad), {})
        for changes in ({"minutes": True}, {"minutes": -1}, {"minutes": 1441},
                        {"desktop": "yes"}, {"push": None}):
            rule = dict(self.rules[self.key], **changes)
            self.assertEqual(reminders.clean_rules({self.key: rule}), {})
        self.assertEqual(reminders.clean_rules({"not-a-key": self.rules[self.key]}), {})
        self.assertEqual(reminders.clean_rules(json.loads(json.dumps(self.rules))), self.rules)

    def test_push_is_generic_timed_out_and_never_redirected(self):
        with patch.object(reminders.requests, "post") as post:
            post.return_value.status_code = 200
            reminders.publish("https://ntfy.example/private-topic")
            args = post.call_args.kwargs
            self.assertEqual(args["data"].decode(), reminders.PUSH_MESSAGE)
            self.assertNotIn(self.event.title, args["data"].decode())
            self.assertEqual(args["timeout"], 10)
            self.assertIs(args["allow_redirects"], False)
            for code in (302, 401, 429, 500):
                post.return_value.status_code = code
                with self.assertRaisesRegex(RuntimeError, f"HTTP {code}"):
                    reminders.publish("https://ntfy.example/private-topic")
            post.side_effect = requests.Timeout("https://ntfy.example/SECRET")
            with self.assertRaises(RuntimeError) as raised:
                reminders.publish("https://ntfy.example/SECRET")
            self.assertNotIn("SECRET", str(raised.exception))

    def test_invalid_topic_makes_no_network_request(self):
        with patch.object(reminders.requests, "post") as post:
            for url in ("http://ntfy.example/topic", "file:///tmp/topic",
                        "https://ntfy.example/", "https://user:pass@ntfy.example/topic",
                        "https://ntfy.example/topic?auth=secret", "https://ntfy.example/topic#part"):
                with self.assertRaises(ValueError):
                    reminders.publish(url)
            post.assert_not_called()

    @unittest.skipUnless(shutil.which("openssl"), "HTTPS integration needs openssl")
    def test_push_over_real_https_and_redirect_rejection(self):
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(302 if self.path == "/redirect" else 200)
                self.send_header("Location", "/must-not-follow")
                self.end_headers()

            def log_message(self, *_):
                pass

        with tempfile.TemporaryDirectory() as tmp:
            cert, key = str(Path(tmp) / "cert.pem"), str(Path(tmp) / "key.pem")
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                 "-keyout", key, "-out", cert, "-days", "1", "-subj", "/CN=localhost",
                 "-addext", "subjectAltName=DNS:localhost"],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            server.socket = context.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                with patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": cert, "NO_PROXY": "localhost"}):
                    base = f"https://localhost:{server.server_port}"
                    reminders.publish(base + "/topic")
                    with self.assertRaisesRegex(RuntimeError, "HTTP 302"):
                        reminders.publish(base + "/redirect")
                self.assertEqual(received, [
                    ("/topic", reminders.PUSH_MESSAGE.encode()),
                    ("/redirect", reminders.PUSH_MESSAGE.encode())])
            finally:
                server.shutdown()
                server.server_close()
                thread.join()


if __name__ == "__main__":
    unittest.main()
