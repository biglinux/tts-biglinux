"""Ctrl+Q reaches Quit while the welcome dialog is open.

An open AdwDialog keeps the window's shortcuts from firing, and the window
only hides to the tray, so without its own Ctrl+Q the first run could not be
quit from the keyboard. Skipped without a display.
"""
import importlib
from types import SimpleNamespace

import pytest

gi = pytest.importorskip("gi")
gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, Gdk, Gtk  # noqa: E402

if not Gtk.init_check() or Gdk.Display.get_default() is None:
    pytest.skip("no display for GTK", allow_module_level=True)
Adw.init()

wd = importlib.import_module("ui.welcome_dialog")


def test_the_welcome_dialog_quits_on_ctrl_q():
    current = SimpleNamespace(show_welcome=True, shortcut=SimpleNamespace(keybinding="<Alt>v"))
    settings = SimpleNamespace(get=lambda: current, save=lambda _settings: None)
    dialog = wd.WelcomeDialog(application=None, settings_service=settings)

    triggers = []
    controllers = dialog.observe_controllers()
    for index in range(controllers.get_n_items()):
        controller = controllers.get_item(index)
        if not isinstance(controller, Gtk.ShortcutController):
            continue
        for position in range(controller.get_n_items()):
            shortcut = controller.get_item(position)
            action = shortcut.get_action()
            if isinstance(action, Gtk.NamedAction):
                triggers.append((shortcut.get_trigger().to_string(), action.get_action_name()))

    assert ("<Control>q", "app.quit") in triggers
