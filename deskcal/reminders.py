"""Local, opt-in reminders. Calendar feeds are never modified."""

import hashlib
import json
from datetime import timedelta
from urllib.parse import urlsplit

import requests

CHANNELS = ("desktop", "push")
PUSH_MESSAGE = "You have a calendar reminder. Open DeskCal for details."


def event_key(event):
    if not event.source_id or not event.uid:
        return ""
    identity = [event.source_id, event.uid, event.instance if event.recurring else ""]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def clean_rules(value):
    if not isinstance(value, dict):
        print("deskcal: invalid reminder settings; ignoring them")
        return {}
    rules = {}
    for key, rule in value.items():
        if (not isinstance(key, str) or len(key) != 64 or
                any(c not in "0123456789abcdef" for c in key) or
                not isinstance(rule, dict) or
                type(rule.get("minutes")) is not int or
                not 0 <= rule["minutes"] <= 1440 or
                not all(isinstance(rule.get(c), bool) for c in CHANNELS)):
            print("deskcal: invalid event reminder; ignoring it")
            continue
        sent = rule.get("sent", [])
        rules[key] = {k: rule[k] for k in ("minutes", *CHANNELS)}
        rules[key]["sent"] = [s for s in sent if isinstance(s, str)][-2:] \
            if isinstance(sent, list) else []
    return rules


def validate_push_url(url):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or
            parsed.password or parsed.query or parsed.fragment or
            not parsed.path.strip("/")):
        raise ValueError("Use an HTTPS ntfy topic URL without credentials, query or fragment.")
    return url


def publish(url):
    validate_push_url(url)
    try:
        response = requests.post(url, data=PUSH_MESSAGE.encode("utf-8"),
                                 headers={"Content-Type": "text/plain; charset=utf-8",
                                          "Title": "DeskCal reminder"},
                                 timeout=10, allow_redirects=False)
        if not 200 <= response.status_code < 300:
            raise RuntimeError(f"ntfy returned HTTP {response.status_code}")
    except requests.RequestException:
        # Network exceptions can contain the secret topic URL.
        raise RuntimeError("ntfy could not be reached; check the topic and network") from None


def notify_desktop(event):
    from gi.repository import Gio, GLib

    bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    body = GLib.markup_escape_text(
        f"{event.title}\n{event.start.strftime('%a %d %b %H:%M')} - {event.calendar}")
    bus.call_sync(
        "org.freedesktop.Notifications", "/org/freedesktop/Notifications",
        "org.freedesktop.Notifications", "Notify",
        GLib.Variant("(susssasa{sv}i)",
                     ("DeskCal", 0, "x-office-calendar", "Calendar reminder",
                      body, [], {}, -1)),
        GLib.VariantType.new("(u)"), Gio.DBusCallFlags.NONE, 10000, None)


class Scheduler:
    def __init__(self):
        self.pending = set()
        self.failures = {}

    def due(self, events, rules, now):
        """Claim each channel once; catch up until five minutes after the start."""
        jobs = []
        for event in events:
            key = event_key(event)
            rule = rules.get(key)
            if not rule:
                continue
            due = event.start - timedelta(minutes=rule["minutes"])
            if not due <= now <= event.start + timedelta(minutes=5):
                continue
            for channel in CHANNELS:
                fingerprint = hashlib.sha256(
                    f"{key}:{event.start.timestamp()}:{rule['minutes']}:{channel}".encode()).hexdigest()
                attempts, retry_at = self.failures.get(fingerprint, (0, now))
                if (not rule[channel] or fingerprint in rule.get("sent", []) or
                        fingerprint in self.pending or attempts >= 3 or now < retry_at):
                    continue
                self.pending.add(fingerprint)
                jobs.append((key, fingerprint, channel, event))
        return jobs

    def finished(self, fingerprint, now, success):
        self.pending.discard(fingerprint)
        if success:
            self.failures.pop(fingerprint, None)
        else:
            attempts, _ = self.failures.get(fingerprint, (0, now))
            self.failures[fingerprint] = (attempts + 1, now + timedelta(seconds=60))
