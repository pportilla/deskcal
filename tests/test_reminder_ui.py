"""Integration: dbus-run-session -- xvfb-run -a python tests/test_reminder_ui.py."""

import os
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("Gdk", "3.0")
from gi.repository import Gio, GLib, Gtk  # noqa: E402

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
from deskcal import config, reminders, sources  # noqa: E402
from deskcal.app import DeskCalApp  # noqa: E402


def spin_until(predicate, timeout=5):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        while GLib.MainContext.default().iteration(False):
            pass
        time.sleep(0.01)
    if not predicate():
        raise AssertionError("Timed out waiting for reminder delivery")


def descendants(widget):
    yield widget
    if isinstance(widget, Gtk.Container):
        for child in widget.get_children():
            yield from descendants(child)


class ReminderUIIntegration(unittest.TestCase):
    def test_popover_save_real_dbus_delivery_persistence_and_error_status(self):
        delivered = []
        bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        bus.call_sync("org.freedesktop.DBus", "/org/freedesktop/DBus",
                      "org.freedesktop.DBus", "RequestName",
                      GLib.Variant("(su)", ("org.freedesktop.Notifications", 0)),
                      None, Gio.DBusCallFlags.NONE, -1, None)
        interface = Gio.DBusNodeInfo.new_for_xml("""
          <node><interface name="org.freedesktop.Notifications">
          <method name="Notify">
          <arg type="s" direction="in"/><arg type="u" direction="in"/>
          <arg type="s" direction="in"/><arg type="s" direction="in"/>
          <arg type="s" direction="in"/><arg type="as" direction="in"/>
          <arg type="a{sv}" direction="in"/><arg type="i" direction="in"/>
          <arg type="u" direction="out"/>
          </method></interface></node>""").interfaces[0]

        def notified(_bus, _sender, _path, _iface, _method, params, invocation):
            delivered.append(params.unpack())
            invocation.return_value(GLib.Variant("(u)", (len(delivered),)))

        registration = bus.register_object("/org/freedesktop/Notifications", interface,
                                           notified, None, None)
        app = None
        with tempfile.TemporaryDirectory() as tmp:
            try:
                with patch.object(config, "CONFIG_DIR", Path(tmp)), \
                        patch.object(config, "CONFIG_FILE", Path(tmp) / "config.json"), \
                        patch.object(sources, "fetch_all", return_value=sources.FetchResult()), \
                        patch.object(sources, "list_eds_calendars", return_value=[]), \
                        patch.object(config, "lookup_feed_url", return_value=None):
                    app = DeskCalApp()
                    app.register(None)
                    app.do_command_line(type("Command", (), {
                        "get_options_dict": lambda _: GLib.VariantDict.new(None)})())
                    window = app.window
                    spin_until(lambda: not window.fetching)
                    now = datetime.now().astimezone()
                    event = sources.Event(
                        "<Private & event>", now + timedelta(minutes=1),
                        now + timedelta(hours=1), False, "Work", "#3584e4",
                        uid="meeting", instance="today", source_id="ics:test")
                    window.events = [event]
                    window.show_event(window.clock, event)
                    controls = list(descendants(window.popover))
                    minutes = next(w for w in controls if isinstance(w, Gtk.SpinButton))
                    minutes.set_value(10)
                    desktop = next(w for w in controls if isinstance(w, Gtk.CheckButton)
                                   and w.get_label() == "Ubuntu desktop notification")
                    desktop.set_active(True)
                    save = next(w for w in controls if isinstance(w, Gtk.Button)
                                and w.get_label() == "Save reminder")
                    save.clicked()
                    key = reminders.event_key(event)
                    spin_until(lambda: bool(app.cfg["reminders"][key].get("sent")))
                    self.assertEqual(len(delivered), 1)
                    self.assertIn("&lt;Private &amp; event&gt;", delivered[0][4])
                    self.assertEqual(config.load()["reminders"], app.cfg["reminders"])
                    window._check_reminders()
                    self.assertEqual(len(delivered), 1)
                    app.cfg["reminders"][key]["push"] = True
                    window._check_reminders()
                    spin_until(lambda: "push" in window.reminder_errors)
                    window._render_status()
                    self.assertIn("Configure an ntfy topic", window.status.get_text())
                    self.assertEqual(len(app.cfg["reminders"][key]["sent"]), 1)
                    settings = list(descendants(app.settings))
                    topic = next(w for w in settings if isinstance(w, Gtk.Entry)
                                 and w.get_placeholder_text() ==
                                 "https://ntfy.sh/your-unguessable-topic")
                    save_topic = next(w for w in settings if isinstance(w, Gtk.Button)
                                      and w.get_label() == "Save topic")
                    with patch.object(config, "store_feed_url") as store:
                        topic.set_text("http://insecure.example/topic")
                        save_topic.clicked()
                        store.assert_not_called()
                        self.assertFalse(app.cfg["ntfy"]["enabled"])
                        topic.set_text("https://ntfy.example/test-topic")
                        save_topic.clicked()
                        self.assertTrue(config.load()["ntfy"]["enabled"])
                    with patch.object(config, "lookup_feed_url",
                                      return_value="https://ntfy.example/test-topic"), \
                            patch.object(reminders, "publish") as publish:
                        window.reminders = reminders.Scheduler()
                        window._check_reminders()
                        spin_until(lambda: len(app.cfg["reminders"][key]["sent"]) == 2)
                        publish.assert_called_once_with("https://ntfy.example/test-topic")
                    self.assertNotIn("push", window.reminder_errors)
                    self.assertEqual(len(delivered), 1)
                    topic.set_text("")
                    save_topic.clicked()
                    self.assertFalse(config.load()["ntfy"]["enabled"])
                    window._reminder_pool.shutdown(wait=True)
            finally:
                if app:
                    if app.settings:
                        app.settings.destroy()
                    if app.window:
                        app.window.destroy()
                    app.quit()
                bus.unregister_object(registration)


if __name__ == "__main__":
    unittest.main()
