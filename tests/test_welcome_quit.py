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


def test_ctrl_q_saves_the_choice_and_quits():
    current = SimpleNamespace(show_welcome=True, shortcut=SimpleNamespace(keybinding="<Alt>v"))
    saved = []
    settings = SimpleNamespace(get=lambda: current, save=lambda value: saved.append(value.show_welcome))
    activated = []
    application = SimpleNamespace(activate_action=lambda name, _param: activated.append(name))
    dialog = wd.WelcomeDialog(application=application, settings_service=settings)
    dialog._show_switch.set_active(False)

    shortcuts = []
    controllers = dialog.observe_controllers()
    for index in range(controllers.get_n_items()):
        controller = controllers.get_item(index)
        if isinstance(controller, Gtk.ShortcutController):
            for position in range(controller.get_n_items()):
                shortcut = controller.get_item(position)
                if shortcut.get_trigger().to_string() == "<Control>q":
                    shortcuts.append(shortcut)
    assert len(shortcuts) == 1

    shortcuts[0].get_action().activate(Gtk.ShortcutActionFlags.EXCLUSIVE, dialog, None)

    assert saved == [False]
    assert activated == ["quit"]
