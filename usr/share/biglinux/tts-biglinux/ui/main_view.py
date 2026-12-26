"""
Main view — unified settings page for BigLinux TTS.

Layout:
1. Hero section (status indicator + test button)
2. Quick settings (voice, speed, pitch, volume)
3. Expanders (backend, text processing, shortcut, advanced)
"""

# ruff: noqa: E402  # gi.require_version must run before repository imports.

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from contextlib import contextmanager
from typing import TYPE_CHECKING, Iterator

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
from gi.repository import Adw, GLib, Gtk

from config import (
    PITCH_MAX,
    PITCH_MIN,
    PITCH_STEP,
    RATE_MAX,
    RATE_MIN,
    RATE_STEP,
    TTSBackend,
    TTSState,
    VOLUME_MAX,
    VOLUME_MIN,
    VOLUME_STEP,
)
from services.desktop_integration_service import DesktopIntegrationService
from services.tts_service import engine_name
from services.kokoro_voice_service import is_kokoro_installed
from services.text_processor import get_system_language
from services.voice_manager import (
    VoiceCatalog,
    VoiceInfo,
    discover_voices,
)
from services import shortcut_service
from services.voice_manager import EngineAvailability
from ui.components import (
    ShortcutKeys,
    create_action_row_with_scale,
    create_action_row_with_switch,
    create_button_row,
    create_combo_row,
    create_icon_button,
    create_preferences_group,
    create_state_pill,
    set_row_icon,
    set_state_pill,
)
from utils.async_utils import run_in_thread
from utils.i18n import _

if TYPE_CHECKING:
    from config import AppSettings
    from services.settings_service import SettingsService
    from services.tts_service import TTSService

logger = logging.getLogger(__name__)


class MainView(Adw.NavigationPage):
    """
    Main settings view with hero, quick settings, and expanders.

    Follows progressive disclosure: basic on top, advanced in expanders.
    """

    def __init__(
        self,
        tts_service: TTSService,
        settings_service: SettingsService,
        on_toast: Callable[[str, int], None],
    ) -> None:
        super().__init__()
        self.set_title(_("BigLinux TTS"))

        self._tts = tts_service
        self._settings_service = settings_service
        self._settings: AppSettings = settings_service.get()
        self._on_toast = on_toast
        self._catalog: VoiceCatalog | None = None
        self._installing_backends: set[str] = set()  # engines a running install will give voices to
        self._voice_list: list[VoiceInfo] = []
        self._updating_ui = False  # Prevent feedback loops
        # Shortcut being registered: (new, previous) until the desktop answers.
        self._pending_shortcut: tuple[str, str] | None = None
        self._shortcut_status = shortcut_service.ShortcutStatus(
            accel=settings_service.get().shortcut.keybinding
        )
        # "Stopped" is shown briefly after the person stops speech.
        self._stopped_until_id = 0
        self._shown_state: TTSState = TTSState.IDLE

        # Connect TTS state changes
        self._tts.set_on_state_changed(self._on_tts_state_changed)

        # Build UI
        self._build_ui()

        # Apply saved playback mode
        from ui.audio_player import AudioPlayerWidget
        AudioPlayerWidget.set_playback_mode(self._settings.history.playback_mode)

        # Discover voices in background
        run_in_thread(discover_voices, on_done=self._on_voices_discovered)

    @contextmanager
    def _guard_ui(self) -> Iterator[None]:
        """Block callback handlers during programmatic widget updates.

        Exception-safe and nesting-safe: restores previous flag value
        even if an exception occurs during the guarded block.
        """
        prev = self._updating_ui
        self._updating_ui = True
        try:
            yield
        finally:
            self._updating_ui = prev

    # ── Root resolution ──────────────────────────────────────────────
    # MainView is not itself in the widget tree (only its sidebar_box/content_box
    # are reparented into the window), so self._root_window() is None. Resolve the
    # window/application through a widget that IS in the tree.

    def _root_window(self):
        for w in (getattr(self, "content_box", None),
                  getattr(self, "sidebar_box", None),
                  getattr(self, "_hero", None)):
            if w is not None:
                root = w.get_root()
                if root is not None:
                    return root
        return None

    def _root_app(self):
        win = self._root_window()
        return win.get_application() if win is not None else None

    # ── UI Construction ──────────────────────────────────────────────

    def _build_ui(self) -> None:
        """Build the view content into two reusable boxes for a split layout.

        `sidebar_box` holds the settings (placed in the window's left sidebar),
        `content_box` holds the main hero/text/speak area (right content pane) —
        mirroring the big-audio-converter two-pane layout. The boxes are left
        unparented so the window can place them; MainView itself is a logic/state
        holder and is not displayed directly.
        """
        # ── Sidebar: only the essential voice/speech settings + Advanced button.
        # Text processing moves to the content pane (next to the text area) and
        # advanced options open in a modal, keeping the sidebar simple.
        self.sidebar_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        self.sidebar_box.set_margin_top(12)
        self.sidebar_box.set_margin_bottom(24)
        self.sidebar_box.set_margin_start(12)
        self.sidebar_box.set_margin_end(12)

        self.sidebar_box.append(self._build_quick_settings())
        self.sidebar_box.append(self._build_advanced_button())

        # Advanced options live in a modal (built lazily); build the group now so
        # its widgets exist for restore_defaults / launcher toggle references.
        self._advanced_group = self._build_advanced_section()
        self._advanced_dialog: Adw.Window | None = None

        # ── Content pane: hero (status + text + speak) with Text Processing
        # options directly below it (it's a text/speech area).
        self.content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        self.content_box.set_vexpand(True)
        self.content_box.set_hexpand(True)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        scroll.set_vexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(600)
        clamp.set_tightening_threshold(400)

        col = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        col.set_margin_top(24)
        col.set_margin_bottom(24)
        col.set_margin_start(18)
        col.set_margin_end(18)
        self._hero = self._build_hero_section()
        col.append(self._hero)
        col.append(self._build_text_processing_section())

        clamp.set_child(col)
        scroll.set_child(clamp)
        self.content_box.append(scroll)

        # MainView is not shown directly; keep a harmless empty child.
        self.set_child(Gtk.Box())

    def _build_advanced_button(self) -> Adw.PreferencesGroup:
        """A single row that opens the Advanced options modal."""
        group = create_preferences_group(title="", description="")
        row = Adw.ActionRow()
        row.set_title(_("Advanced options"))
        row.set_subtitle(_("Shortcut, performance, behavior"))
        set_row_icon(row, "emblem-system-symbolic")
        row.set_activatable(True)
        row.connect("activated", self._open_advanced_dialog)
        arrow = Gtk.Image.new_from_icon_name("go-next-symbolic")
        arrow.set_valign(Gtk.Align.CENTER)
        arrow.add_css_class("dim-label")
        row.add_suffix(arrow)
        group.add(row)
        return group

    def _open_advanced_dialog(self, *_args) -> None:
        """Present the Advanced options in a modal window."""
        if self._advanced_dialog is None:
            dlg = Adw.Window()
            dlg.set_title(_("Advanced options"))
            dlg.set_default_size(540, 420)
            dlg.set_modal(True)
            dlg.set_hide_on_close(True)

            toolbar = Adw.ToolbarView()
            toolbar.add_top_bar(Adw.HeaderBar())
            adv_scroll = Gtk.ScrolledWindow()
            adv_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
            adv_scroll.set_vexpand(True)
            adv_clamp = Adw.Clamp()
            adv_clamp.set_maximum_size(600)
            adv_clamp.set_margin_top(18)
            adv_clamp.set_margin_bottom(18)
            adv_clamp.set_margin_start(12)
            adv_clamp.set_margin_end(12)
            adv_clamp.set_child(self._advanced_group)
            adv_scroll.set_child(adv_clamp)
            toolbar.set_content(adv_scroll)
            dlg.set_content(toolbar)
            self._advanced_dialog = dlg

        win = self._root_window()
        if win is not None:
            self._advanced_dialog.set_transient_for(win)
        self._advanced_dialog.present()

    # ── Hero Section ─────────────────────────────────────────────────

    def _build_hero_section(self) -> Gtk.Box:
        """The "Ready to speak" card and the voice test area below it.

        The card shows the real request state (ready, loading the voice,
        speaking, stopped, error) and the shortcut as keyboard keys — the
        element with the most weight after the title.
        """
        outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        card.add_css_class("card")
        card.add_css_class("hero-card")
        self._hero_card = card

        # Status badge: icon, or a spinner while the voice loads.
        self._hero_badge = Gtk.Stack()
        self._hero_badge.add_css_class("hero-badge")
        self._hero_badge.set_halign(Gtk.Align.CENTER)
        self._hero_badge.set_valign(Gtk.Align.CENTER)
        self._hero_icon = Gtk.Image.new_from_icon_name("audio-speakers-symbolic")
        self._hero_icon.set_pixel_size(32)
        self._hero_badge.add_named(self._hero_icon, "icon")
        spinner = Adw.Spinner() if hasattr(Adw, "Spinner") else Gtk.Spinner(spinning=True)
        spinner.set_size_request(32, 32)
        spinner.set_halign(Gtk.Align.CENTER)
        spinner.set_valign(Gtk.Align.CENTER)
        self._hero_badge.add_named(spinner, "spinner")
        card.append(self._hero_badge)

        self._hero_title = Gtk.Label()
        self._hero_title.add_css_class("title-1")
        self._hero_title.add_css_class("hero-title")
        self._hero_title.set_wrap(True)
        self._hero_title.set_justify(Gtk.Justification.CENTER)
        card.append(self._hero_title)

        self._hero_subtitle = Gtk.Label()
        self._hero_subtitle.add_css_class("dim-label")
        self._hero_subtitle.set_wrap(True)
        self._hero_subtitle.set_justify(Gtk.Justification.CENTER)
        self._hero_subtitle.set_max_width_chars(48)
        card.append(self._hero_subtitle)

        # The shortcut, as keys.
        self._hero_keys = ShortcutKeys(large=True)
        self._hero_keys.set_margin_top(10)
        card.append(self._hero_keys)

        # Shortcut problems (not registered / conflict) and the way out.
        self._hero_shortcut_note = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._hero_shortcut_note.set_halign(Gtk.Align.CENTER)
        self._hero_shortcut_icon = Gtk.Image.new_from_icon_name("emblem-important-symbolic")
        self._hero_shortcut_icon.add_css_class("warning")
        self._hero_shortcut_note.append(self._hero_shortcut_icon)
        self._hero_shortcut_label = Gtk.Label()
        self._hero_shortcut_label.set_wrap(True)
        self._hero_shortcut_label.set_max_width_chars(40)
        self._hero_shortcut_label.add_css_class("caption")
        self._hero_shortcut_note.append(self._hero_shortcut_label)
        self._hero_shortcut_fix = Gtk.Button(label=_("Change shortcut"))
        self._hero_shortcut_fix.add_css_class("flat")
        self._hero_shortcut_fix.set_valign(Gtk.Align.CENTER)
        self._hero_shortcut_fix.connect("clicked", self._on_shortcut_change_clicked)
        self._hero_shortcut_note.append(self._hero_shortcut_fix)
        self._hero_shortcut_note.set_visible(False)
        card.append(self._hero_shortcut_note)

        # Error recovery actions (only in the error state).
        self._hero_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._hero_actions.set_halign(Gtk.Align.CENTER)
        self._hero_actions.set_margin_top(6)
        self._hero_retry = Gtk.Button(label=_("Try again"))
        self._hero_retry.add_css_class("pill")
        self._hero_retry.connect("clicked", lambda _b: self._on_test_voice())
        self._hero_actions.append(self._hero_retry)
        self._hero_manage = Gtk.Button(label=_("Open Voice Manager"))
        self._hero_manage.add_css_class("pill")
        self._hero_manage.connect("clicked", lambda _b: self._on_manage_current_engine())
        self._hero_actions.append(self._hero_manage)
        self._hero_details = Gtk.Button(label=_("Details"))
        self._hero_details.add_css_class("flat")
        self._hero_details.connect("clicked", self._on_error_details)
        self._hero_actions.append(self._hero_details)
        self._hero_actions.set_visible(False)
        card.append(self._hero_actions)

        outer.append(card)

        # ── Voice test: type something and hear the selected voice.
        test_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        self._test_entry = Gtk.Entry()
        self._test_entry.set_text(_("This is a test, welcome to BigLinux!"))
        self._test_entry.set_placeholder_text(_("Type text to test…"))
        self._test_entry.set_hexpand(True)
        self._test_entry.set_max_length(500)
        self._test_entry.update_property([Gtk.AccessibleProperty.LABEL], [_("Text to test the voice")])
        self._test_entry.connect("activate", lambda _e: self._on_test_voice())
        test_box.append(self._test_entry)

        self._test_button = create_button_row(
            label=_("Test voice"),
            style_class="suggested-action",
            on_clicked=self._on_test_voice,
            accessible_name=_("Test the selected voice"),
        )
        self._test_button.add_css_class("test-button")
        self._test_button.set_valign(Gtk.Align.CENTER)
        test_box.append(self._test_button)
        outer.append(test_box)

        self._render_hero(TTSState.IDLE)
        return outer

    # ── Quick Settings ───────────────────────────────────────────────

    def _build_quick_settings(self) -> Adw.PreferencesGroup:
        """Build the voice and speech parameter controls."""
        group = create_preferences_group(
            title=_("Voice settings"),
            description=_("Choose voice and adjust speech parameters"),
        )

        # TTS Backend selection (above voice combo)
        backends = [
            _("RHVoice (Native)"),
            _("espeak-ng"),
            _("Piper (Neural TTS)"),
            _("Kokoro (Neural TTS)"),
        ]
        self._backend_map = {
            0: TTSBackend.RHVOICE.value,
            1: TTSBackend.ESPEAK_NG.value,
            2: TTSBackend.PIPER.value,
            3: TTSBackend.KOKORO.value,
        }
        current_backend = self._settings.speech.backend
        current_idx = 0
        for idx, val in self._backend_map.items():
            if val == current_backend:
                current_idx = idx
                break

        self._backend_combo = create_combo_row(
            title=_("TTS Backend"),
            subtitle=_("Engine used for speech synthesis"),
            options=backends,
            selected_index=current_idx,
            on_selected=self._on_backend_selected,
            accessible_name=_("Select TTS engine"),
            value_as_subtitle=True,
        )
        group.add(self._backend_combo)

        # Engine status: is each engine installed, does it have voices, and
        # what is the selected one doing right now (never simulated).
        self._engine_expander = Adw.ExpanderRow()
        self._engine_expander.set_title(_("Engine status"))
        self._engine_expander.set_subtitle(_("Checking installed engines…"))
        self._engine_summary_pill = create_state_pill(_("Checking…"))
        self._engine_expander.add_suffix(self._engine_summary_pill)
        self._engine_rows: dict[str, tuple[Adw.ActionRow, Gtk.Label]] = {}
        for backend in (
            TTSBackend.RHVOICE.value,
            TTSBackend.ESPEAK_NG.value,
            TTSBackend.PIPER.value,
            TTSBackend.KOKORO.value,
        ):
            row = Adw.ActionRow()
            row.set_title(engine_name(backend))
            pill = create_state_pill(_("Checking…"))
            row.add_suffix(pill)
            self._engine_expander.add_row(row)
            self._engine_rows[backend] = (row, pill)
        group.add(self._engine_expander)

        # Voice selection combo
        self._voice_combo = create_combo_row(
            title=_("Voice"),
            subtitle=_("Loading voices..."),
            options=[_("Detecting installed voices...")],
            on_selected=self._on_voice_selected,
            accessible_name=_("Select TTS voice"),
            value_as_subtitle=True,
        )
        # Add refresh button as suffix
        refresh_btn = create_icon_button(
            icon_name="view-refresh-symbolic",
            tooltip=_("Refresh voice list"),
            on_clicked=self._on_refresh_voices,
        )
        self._voice_combo.add_suffix(refresh_btn)

        # Add manage voices button as suffix
        manage_btn = create_icon_button(
            icon_name="list-add-symbolic",
            tooltip=_("Manage voices for current engine"),
            on_clicked=self._on_manage_current_engine,
        )
        self._voice_combo.add_suffix(manage_btn)
        group.add(self._voice_combo)

        # SizeGroup for scale title alignment
        title_sg = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)

        # Speed
        self._speed_row, self._speed_scale = create_action_row_with_scale(
            title=_("Speed"),
            subtitle=_("Speech rate"),
            min_value=RATE_MIN,
            max_value=RATE_MAX,
            value=self._settings.speech.rate,
            step=RATE_STEP,
            digits=0,
            on_changed=self._on_rate_changed,
            marks=[(RATE_MIN, _("Slow")), (0, _("Normal")), (RATE_MAX, _("Fast"))],
            accessible_name=_("Speech speed"),
            title_size_group=title_sg,
        )
        group.add(self._speed_row)

        # Pitch
        self._pitch_row, self._pitch_scale = create_action_row_with_scale(
            title=_("Pitch"),
            subtitle=_("Voice tone"),
            min_value=PITCH_MIN,
            max_value=PITCH_MAX,
            value=self._settings.speech.pitch,
            step=PITCH_STEP,
            digits=0,
            on_changed=self._on_pitch_changed,
            marks=[(PITCH_MIN, _("Low")), (0, _("Normal")), (PITCH_MAX, _("High"))],
            accessible_name=_("Voice pitch"),
            title_size_group=title_sg,
        )
        group.add(self._pitch_row)
        self._update_pitch_row_for_backend(self._settings.speech.backend)

        # Volume
        self._volume_row, self._volume_scale = create_action_row_with_scale(
            title=_("Volume"),
            subtitle=_("Speech volume"),
            min_value=VOLUME_MIN,
            max_value=VOLUME_MAX,
            value=self._settings.speech.volume,
            step=VOLUME_STEP,
            digits=0,
            on_changed=self._on_volume_changed,
            marks=[(VOLUME_MIN, _("Mute")), (50, "50%"), (VOLUME_MAX, _("Max"))],
            accessible_name=_("Speech volume"),
            title_size_group=title_sg,
        )
        group.add(self._volume_row)
        self._update_kokoro_unsupported_sliders(self._settings.speech.backend)

        # ── Kokoro-specific controls (visible only when Kokoro is active) ──
        is_kokoro = self._settings.speech.backend == TTSBackend.KOKORO.value

        # Expression style combo
        emotion_presets = [
            _("Neutral"),
            _("Happy"),
            _("Calm"),
            _("Urgent"),
            _("Narrative"),
        ]
        self._kokoro_emotion_values = [
            "neutral", "happy", "calm", "urgent", "narrative",
        ]
        current_emotion = self._settings.speech.kokoro.emotion_preset
        emotion_idx = 0
        for i, v in enumerate(self._kokoro_emotion_values):
            if v == current_emotion:
                emotion_idx = i
                break

        self._kokoro_emotion_combo = create_combo_row(
            title=_("Expression style"),
            subtitle=_("Changes speed and intonation to match the mood"),
            options=emotion_presets,
            selected_index=emotion_idx,
            on_selected=self._on_kokoro_emotion_selected,
            accessible_name=_("Select expression style"),
            value_as_subtitle=True,
        )
        self._kokoro_emotion_combo.set_visible(is_kokoro)
        group.add(self._kokoro_emotion_combo)

        # Voice blend combo — select a second voice to mix with the primary
        self._kokoro_blend_voices = [""]  # "" = no blend (populated later)
        self._kokoro_blend_labels = [_("None (single voice)")]

        self._kokoro_blend_combo = create_combo_row(
            title=_("Voice blend"),
            subtitle=_("Mix a second voice with the primary voice"),
            options=self._kokoro_blend_labels,
            selected_index=0,
            on_selected=self._on_kokoro_blend_selected,
            accessible_name=_("Select blend voice"),
            value_as_subtitle=True,
        )
        self._kokoro_blend_combo.set_visible(is_kokoro)
        group.add(self._kokoro_blend_combo)

        return group

    # ── Backend Section ──────────────────────────────────────────────

    # ── Text Processing Section ──────────────────────────────────────

    def _build_text_processing_section(self) -> Adw.PreferencesGroup:
        """Build text processing options as a flat list (no title, no expander)."""
        group = Adw.PreferencesGroup()

        # Expand abbreviations
        abbr_row, self._abbr_switch = create_action_row_with_switch(
            title=_("Expand abbreviations"),
            subtitle=_("Replace common abbreviations with full words"),
            active=self._settings.text.expand_abbreviations,
            on_toggled=self._on_abbreviations_toggled,
            accessible_name=_("Expand text abbreviations"),
        )
        group.add(abbr_row)

        # Process special characters
        chars_row, self._chars_switch = create_action_row_with_switch(
            title=_("Read special characters"),
            subtitle=_("Speak symbols like # @ % by name"),
            active=self._settings.text.process_special_chars,
            on_toggled=self._on_special_chars_toggled,
            accessible_name=_("Read special characters aloud"),
        )
        group.add(chars_row)

        # Strip formatting
        fmt_row, self._fmt_switch = create_action_row_with_switch(
            title=_("Remove formatting"),
            subtitle=_("Strip Markdown and HTML before reading"),
            active=self._settings.text.strip_formatting,
            on_toggled=self._on_strip_formatting_toggled,
            accessible_name=_("Remove text formatting"),
        )
        group.add(fmt_row)

        # Process URLs
        url_row, self._url_switch = create_action_row_with_switch(
            title=_("Read URLs"),
            subtitle=_("Read web addresses aloud instead of skipping them"),
            active=self._settings.text.process_urls,
            on_toggled=self._on_urls_toggled,
            accessible_name=_("Read URLs aloud"),
        )
        group.add(url_row)

        # Max characters — combo with presets
        char_options = [
            _("Unlimited"),
            _("1 000"),
            _("5 000"),
            _("10 000"),
            _("50 000"),
            _("100 000"),
        ]
        self._char_limit_values = [0, 1000, 5000, 10000, 50000, 100000]

        current_limit = self._settings.text.max_chars
        current_char_idx = 0  # default: Unlimited
        for i, val in enumerate(self._char_limit_values):
            if val == current_limit:
                current_char_idx = i
                break

        self._max_chars_combo = create_combo_row(
            title=_("Character limit"),
            subtitle=_("Maximum number of characters to read at once"),
            options=char_options,
            selected_index=current_char_idx,
            on_selected=self._on_max_chars_selected,
            accessible_name=_("Maximum character limit"),
        )
        group.add(self._max_chars_combo)

        return group

    # ── Advanced Section ─────────────────────────────────────────────

    def _build_advanced_section(self) -> Adw.PreferencesGroup:
        """Build advanced settings (shown flat inside the Advanced modal)."""
        group = Adw.PreferencesGroup()

        # ── Shortcut editor ──
        shortcut_row = Adw.ActionRow()
        shortcut_row.set_title(_("Keyboard shortcut"))
        shortcut_row.set_subtitle(
            _(
                "Select text anywhere and press the shortcut to read aloud. Press again to stop."
            )
        )
        set_row_icon(shortcut_row, "input-keyboard-symbolic")
        self._shortcut_row = shortcut_row

        # Current keys + whether the desktop confirmed them.
        self._shortcut_keys = ShortcutKeys()
        self._shortcut_keys.set_accelerator(self._settings.shortcut.keybinding)
        self._shortcut_pill = create_state_pill(_("Checking…"))

        # "Change" button to start recording
        self._shortcut_button = Gtk.Button(label=_("Change"))
        self._shortcut_button.set_valign(Gtk.Align.CENTER)
        self._shortcut_button.add_css_class("flat")
        self._shortcut_button.update_property([Gtk.AccessibleProperty.LABEL], [_("Change keyboard shortcut")])
        self._shortcut_button.connect("clicked", self._on_shortcut_change_clicked)

        shortcut_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        shortcut_box.append(self._shortcut_keys)
        shortcut_box.append(self._shortcut_pill)
        shortcut_box.append(self._shortcut_button)
        shortcut_row.add_suffix(shortcut_box)

        group.add(shortcut_row)

        # ── Show speak action in app launcher ──
        launcher_row, self._launcher_switch_widget = create_action_row_with_switch(
            title=_("Tray icon"),
            subtitle=_("Fixes quick access and allows running in the background"),
            active=self._settings.shortcut.show_in_launcher,
            on_toggled=self._on_launcher_toggle,
            accessible_name=_("Show system tray icon"),
        )
        set_row_icon(launcher_row, "tts-biglinux-symbolic")
        group.add(launcher_row)

        # ── History save ──
        from services.history_service import display_history_dir

        history = self._settings.history
        history_row, self._history_switch_widget = create_action_row_with_switch(
            title=_("Save history"),
            subtitle=_("Keep what you listen to, only on this computer, in {folder}").format(
                folder=GLib.markup_escape_text(display_history_dir())
            ),
            active=history.enabled,
            on_toggled=self._on_history_toggle,
            accessible_name=_("Save speech history"),
        )
        set_row_icon(history_row, "document-save-symbolic")
        group.add(history_row)

        self._history_audio_row, self._history_audio_switch = create_action_row_with_switch(
            title=_("Keep the audio"),
            subtitle=_("Listen to each reading again, with the same voice"),
            active=history.save_audio,
            on_toggled=lambda active: self._on_history_option("save_audio", active),
            accessible_name=_("Keep the audio of each reading"),
        )
        group.add(self._history_audio_row)
        self._history_text_row, self._history_text_switch = create_action_row_with_switch(
            title=_("Keep the text"),
            subtitle=_("Search, copy and read again what was read"),
            active=history.save_text,
            on_toggled=lambda active: self._on_history_option("save_text", active),
            accessible_name=_("Keep the text of each reading"),
        )
        group.add(self._history_text_row)
        self._retention_values = [100, 500, 1000, 5000, 0]
        self._history_limit_row = Adw.ComboRow()
        self._history_limit_row.set_title(_("Keep at most"))
        self._history_limit_row.set_subtitle(_("The oldest readings are deleted beyond this number"))
        self._history_limit_row.set_model(Gtk.StringList.new(["100", "500", "1000", "5000", _("Unlimited")]))
        limit = history.max_entries if history.max_entries in self._retention_values else 1000
        self._history_limit_row.set_selected(self._retention_values.index(limit))
        self._history_limit_row.connect("notify::selected", self._on_history_limit_changed)
        group.add(self._history_limit_row)
        self._sync_history_rows()

        # ── Playback mode for history player ──
        playback_row = self._playback_row = Adw.ComboRow()
        playback_row.set_title(_("Audio playback mode"))
        playback_row.set_subtitle(_("Behavior when playing multiple audios or speech"))
        set_row_icon(playback_row, "media-playback-start-symbolic")
        playback_modes = Gtk.StringList.new(
            [_("Interrupt previous"), _("Queue"), _("Simultaneous")]
        )
        playback_row.set_model(playback_modes)
        mode_map = {"interrupt": 0, "queue": 1, "simultaneous": 2}
        current = self._settings.history.playback_mode
        playback_row.set_selected(mode_map.get(current, 0))
        playback_row.connect("notify::selected", self._on_playback_mode_changed)
        group.add(playback_row)

        # ── Media player (MPRIS mini-player while reading) ──
        media_row, self._media_switch_widget = create_action_row_with_switch(
            title=_("Media player"),
            subtitle=_("Show a system mini-player (play/stop, time) while reading"),
            active=getattr(self._settings, "show_media_player", True),
            on_toggled=self._on_media_player_toggle,
            accessible_name=_("Show system media player"),
        )
        set_row_icon(media_row, "multimedia-player-symbolic")
        group.add(media_row)

        return group

    def _on_media_player_toggle(self, active: bool) -> None:
        """Enable/disable the MPRIS media player."""
        if self._updating_ui:
            return
        self._settings.show_media_player = active
        self._settings_service.save(self._settings)
        app = self._root_app()
        if app is None:
            return
        if active and hasattr(app, "enable_media_player"):
            app.enable_media_player()
        elif not active and hasattr(app, "disable_media_player"):
            app.disable_media_player()

    def _on_shortcut_change_clicked(self, button: Gtk.Button) -> None:
        """Open a small key-capture window for shortcut recording."""
        parent = self._root_window()

        # Block global shortcuts so the current binding does not fire
        DesktopIntegrationService.block_global_shortcuts(True)

        # Create a capture window
        win = Adw.Window()
        win.set_title(_("Set new shortcut"))
        win.set_default_size(500, 320)
        win.set_modal(True)
        if parent:
            win.set_transient_for(parent)
        win.set_resizable(False)

        # Custom smaller icon
        icon = Gtk.Image.new_from_icon_name("input-keyboard-symbolic")
        icon.set_pixel_size(48)
        icon.set_margin_top(24)
        icon.add_css_class("dim-label")

        desc_label = Gtk.Label()
        desc_label.set_markup(
            _(
                "<b>Hold modifier keys</b> (Alt, Ctrl, Shift, Super)\n"
                "and press a letter or key.\n\n"
                "<small>Press Escape to cancel</small>"
            )
        )
        desc_label.set_justify(Gtk.Justification.CENTER)
        desc_label.set_margin_top(16)
        desc_label.set_margin_bottom(8)

        # Why a combination was refused (shown in place, window stays open).
        error_label = Gtk.Label()
        error_label.add_css_class("error")
        error_label.set_wrap(True)
        error_label.set_max_width_chars(44)
        error_label.set_justify(Gtk.Justification.CENTER)
        error_label.set_margin_bottom(16)
        error_label.set_visible(False)
        win._error_label = error_label  # type: ignore[attr-defined]

        title_label = Gtk.Label(label=_("Press the new shortcut"))
        title_label.add_css_class("title-3")
        title_label.set_margin_top(12)

        content_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        content_box.set_valign(Gtk.Align.CENTER)
        content_box.set_halign(Gtk.Align.CENTER)
        content_box.append(icon)
        content_box.append(title_label)
        content_box.append(desc_label)
        content_box.append(error_label)

        win.set_content(content_box)

        # Restore global shortcuts when the capture window is closed
        win.connect(
            "close-request",
            lambda w: DesktopIntegrationService.block_global_shortcuts(False) or False,
        )

        # Key controller on the capture window
        key_ctrl = Gtk.EventControllerKey()
        key_ctrl.connect("key-pressed", self._on_capture_key_pressed, win)
        win.add_controller(key_ctrl)

        win.present()

    def _on_capture_key_pressed(
        self,
        controller: Gtk.EventControllerKey,
        keyval: int,
        keycode: int,
        state: int,
        win: Adw.Window,
    ) -> bool:
        """Handle key press in the capture window."""

        from gi.repository import Gdk

        # Ignore modifier-only presses
        modifier_keys = {
            Gdk.KEY_Shift_L,
            Gdk.KEY_Shift_R,
            Gdk.KEY_Control_L,
            Gdk.KEY_Control_R,
            Gdk.KEY_Alt_L,
            Gdk.KEY_Alt_R,
            Gdk.KEY_Super_L,
            Gdk.KEY_Super_R,
            Gdk.KEY_Meta_L,
            Gdk.KEY_Meta_R,
        }
        if keyval in modifier_keys:
            return False

        # Escape = cancel
        if keyval == Gdk.KEY_Escape and not (
            state
            & (
                Gdk.ModifierType.CONTROL_MASK
                | Gdk.ModifierType.ALT_MASK
                | Gdk.ModifierType.SUPER_MASK
            )
        ):
            win.close()
            return True

        # Build accelerator string from modifiers + key
        mods = state & (
            Gdk.ModifierType.CONTROL_MASK
            | Gdk.ModifierType.SHIFT_MASK
            | Gdk.ModifierType.ALT_MASK
            | Gdk.ModifierType.SUPER_MASK
        )

        accel = Gtk.accelerator_name(keyval, mods)
        if not accel:
            return False

        problem = shortcut_service.validate(accel)
        if problem:
            win._error_label.set_label(problem)  # type: ignore[attr-defined]
            win._error_label.set_visible(True)  # type: ignore[attr-defined]
            return True

        previous = self._settings.shortcut.keybinding
        DesktopIntegrationService.block_global_shortcuts(False)
        win.close()  # the capture window (not the main window)

        if accel == previous:
            return True

        self._settings.shortcut.keybinding = accel
        self._settings_service.save_now()
        logger.info("Shortcut change requested: %s", accel)

        # Registration answers later (on_shortcut_status); no success message
        # until the desktop confirms the new keys.
        self._pending_shortcut = (accel, previous)
        app = self._root_app()
        if app is not None and hasattr(app, "apply_shortcut"):
            app.apply_shortcut(accel)
        self._render_shortcut()
        return True

    # ── Launcher toggle ────────────────────────────────────────────

    def _on_launcher_toggle(self, active: bool) -> None:
        """Enable/disable system tray icon."""
        if self._updating_ui:
            return

        self._settings.shortcut.show_in_launcher = active
        self._settings_service.save()

        win = self._root_window()
        if win is not None and hasattr(win, "sync_tray_action"):
            win.sync_tray_action(active)

        # Toggle system tray icon
        app = self._root_app()
        if hasattr(app, "enable_tray") and active:
            app.enable_tray()
            self._on_toast(_("Tray icon enabled"), 2)
        elif hasattr(app, "disable_tray") and not active:
            app.disable_tray()
            self._on_toast(_("Tray icon disabled"), 2)

    def _on_history_toggle(self, active: bool) -> None:
        """The "Save history" switch."""
        if self._updating_ui:
            return
        self.set_history_enabled(active)
        self._on_toast(
            _("History saving enabled") if active
            else _("History saving disabled. Saved readings are kept."), 3,
        )

    def set_history_enabled(self, active: bool) -> None:
        """Turn saving on/off (Advanced options or the History page).

        Turning it off only stops saving new readings: the History stays
        available and nothing saved is deleted.
        """
        self._settings.history.enabled = active
        self._settings_service.save()
        if active:
            from services.history_service import ensure_history_dir

            try:
                ensure_history_dir()
            except OSError as e:
                logger.warning("History folder unavailable: %s", e)
        switch = getattr(self, "_history_switch_widget", None)
        if switch is not None and switch.get_active() != active:
            self._updating_ui = True
            try:
                switch.set_active(active)
            finally:
                self._updating_ui = False
        self._sync_history_rows()
        window = self._root_window()
        if hasattr(window, "update_history_tab_visibility"):
            window.update_history_tab_visibility(active)

    def _sync_history_rows(self) -> None:
        enabled = self._settings.history.enabled
        for name in ("_history_audio_row", "_history_text_row", "_history_limit_row"):
            row = getattr(self, name, None)
            if row is not None:
                row.set_sensitive(enabled)

    def _on_history_option(self, name: str, active: bool) -> None:
        if self._updating_ui:
            return
        setattr(self._settings.history, name, active)
        self._settings_service.save()

    def _on_history_limit_changed(self, row: Adw.ComboRow, _pspec) -> None:
        if self._updating_ui:
            return
        self._settings.history.max_entries = self._retention_values[row.get_selected()]
        self._settings_service.save()

    def _on_playback_mode_changed(self, combo: Adw.ComboRow, _pspec: object) -> None:
        """Handle audio playback mode selection."""
        if self._updating_ui:
            return
        modes = ["interrupt", "queue", "simultaneous"]
        idx = combo.get_selected()
        if 0 <= idx < len(modes):
            self._settings.history.playback_mode = modes[idx]
            self._settings_service.save()
            # Update AudioPlayerWidget class setting
            from ui.audio_player import AudioPlayerWidget
            AudioPlayerWidget.set_playback_mode(modes[idx])

    def _on_kokoro_emotion_selected(self, index: int) -> None:
        """Handle Kokoro emotion preset selection."""
        if self._updating_ui:
            return
        preset = self._kokoro_emotion_values[index]
        self._settings.speech.kokoro.emotion_preset = preset
        self._settings_service.save()

    def _on_kokoro_blend_selected(self, index: int) -> None:
        """Handle Kokoro voice blend combo selection."""
        if self._updating_ui:
            return
        voice_id = self._kokoro_blend_voices[index] if index < len(self._kokoro_blend_voices) else ""
        self._settings.speech.kokoro.voice_blend = voice_id
        self._settings_service.save()

    def _populate_kokoro_blend_combo(self, current_blend: str = "") -> None:
        """Populate voice blend combo with available Kokoro voices."""
        voices = [""]
        labels = [_("None (single voice)")]

        # Get available Kokoro voices from catalog
        if self._catalog:
            for v in self._catalog.get_by_backend(TTSBackend.KOKORO.value):
                voices.append(v.voice_id)
                labels.append(v.name or v.voice_id)

        self._kokoro_blend_voices = voices
        self._kokoro_blend_labels = labels

        # Rebuild combo model — guard to prevent callback from clearing selection
        with self._guard_ui():
            model = Gtk.StringList()
            for label in labels:
                model.append(label)
            self._kokoro_blend_combo.set_model(model)

            # Restore selection
            if not current_blend:
                current_blend = self._settings.speech.kokoro.voice_blend
            sel_idx = 0
            for i, vid in enumerate(voices):
                if vid == current_blend:
                    sel_idx = i
                    break
            self._kokoro_blend_combo.set_selected(sel_idx)

    def _on_refresh_voices(self) -> None:
        """Manually trigger voice discovery."""
        self._voice_combo.set_tooltip_text(_("Refreshing voices..."))
        run_in_thread(discover_voices, on_done=self._on_voices_discovered)
        self._on_toast(_("Refreshing voice list…"), 2)

    def _on_manage_current_engine(self) -> None:
        """Open Voice Manager filtered by current backend."""
        backend = self._settings.speech.backend
        # Map internal backend IDs to Voice Manager engine names
        engine_map = {
            "rhvoice": "RHVoice",
            "piper": "Piper",
            "espeak-ng": "espeak-ng",
            "kokoro": "Kokoro",
        }
        engine_filter = engine_map.get(backend.lower())
        
        # If still not found, check if backend string contains engine name
        if not engine_filter:
            for key in ["rhvoice", "piper", "espeak-ng"]:
                if key in backend.lower():
                    engine_filter = engine_map[key]
                    break

        self._on_open_voice_manager(engine_filter)

    def _on_open_voice_manager(self, engine_filter: str | None = None) -> None:
        """Open the Voice Manager dialog, optionally filtered by engine."""
        from ui.voice_manager_dialog import VoiceManagerDialog

        dialog = VoiceManagerDialog(
            on_voices_changed=self._on_refresh_voices,
            engine_filter=engine_filter,
        )
        parent = self._root_window()
        dialog.present(parent)


    # ── Voice Discovery Callback ─────────────────────────────────────

    def _on_voices_discovered(self, catalog: VoiceCatalog) -> None:
        """Handle voice discovery completion (called on main thread)."""
        self._catalog = catalog
        logger.info("Voices discovered: %d voices in catalog", len(catalog.voices))

        if not catalog.voices:
            self._voice_combo.set_tooltip_text(
                _("No voices found — install rhvoice or espeak-ng")
            )
            self._voice_combo.set_model(Gtk.StringList.new([_("No voices available")]))
            self._voice_list = []
            return

        # Filter voices by selected backend
        current_backend = self._settings.speech.backend
        filtered = catalog.get_by_backend(current_backend)

        # If selected backend has no voices, auto-switch to one that does
        if not filtered and catalog.backends_available and current_backend not in self._installing_backends:
            # Prefer backends in this order
            preferred = [
                TTSBackend.RHVOICE.value,
                TTSBackend.PIPER.value,
                TTSBackend.KOKORO.value,
                TTSBackend.ESPEAK_NG.value,
            ]
            for pref in preferred:
                if pref in catalog.backends_available:
                    current_backend = pref
                    break
            else:
                current_backend = catalog.backends_available[0]

            filtered = catalog.get_by_backend(current_backend)
            logger.info(
                "Auto-switched backend from %s to %s (no voices for original)",
                self._settings.speech.backend, current_backend,
            )
            self._settings.speech.backend = current_backend
            self._settings_service.save(self._settings)

            # Update backend combo to reflect the auto-switch
            backend_idx_map = {
                TTSBackend.RHVOICE.value: 0,
                TTSBackend.ESPEAK_NG.value: 1,
                TTSBackend.PIPER.value: 2,
                TTSBackend.KOKORO.value: 3,
            }
            with self._guard_ui():
                self._backend_combo.set_selected(
                    backend_idx_map.get(current_backend, 0)
                )
            self._refresh_backend_controls(current_backend)

        if not filtered:
            # No voices for selected backend
            self._voice_list = []
            with self._guard_ui():
                self._voice_combo.set_model(
                    Gtk.StringList.new([_("No voices available for this engine")])
                )
                self._voice_combo.set_tooltip_text(
                    _("Install {engine} voices first").format(engine=engine_name(current_backend))
                )
                self._test_button.set_sensitive(False)
            self._refresh_engine_status()
            return

        self._voice_list = filtered
        logger.info("Filtered voices for backend %s: %s", current_backend, [v.name for v in filtered])
        self._test_button.set_sensitive(True)

        # Sort voices alphabetically by language name, then by name
        self._voice_list.sort(key=lambda v: (v.language_name, v.name))

        # Build display names
        display_names: list[str] = []
        for v in self._voice_list:
            quality_tag = ""
            if v.quality == "neural":
                quality_tag = " · " + _("Neural")
            elif v.quality == "high":
                quality_tag = " · " + _("High quality")

            display_names.append(f"{v.name} — {v.language_name}{quality_tag}")

        # Update combo
        with self._guard_ui():
            model = Gtk.StringList.new(display_names)
            self._voice_combo.set_model(model)
            status_msg = _("Voices available: {count}").format(count=len(display_names))
            self._voice_combo.set_tooltip_text(status_msg)

            # Select current voice (accent-insensitive match)
            current_voice_id = self._settings.speech.voice_id
            selected_idx = 0
            found = False

            if current_voice_id:
                import unicodedata

                def _norm(s: str) -> str:
                    s = unicodedata.normalize("NFD", s)
                    return "".join(c for c in s if unicodedata.category(c) != "Mn").lower()

                norm_current = _norm(current_voice_id)
                for i, v in enumerate(self._voice_list):
                    if _norm(v.voice_id) == norm_current:
                        selected_idx = i
                        found = True
                        break

            # If current voice not in filtered list, auto-select best (a saved
            # voice that happens to be first in the list is kept as is).
            if not found and current_voice_id:
                # Voice not found in current backend — pick best for language
                sys_lang = get_system_language()
                for i, v in enumerate(self._voice_list):
                    if v.language.startswith(sys_lang):
                        selected_idx = i
                        break

            self._voice_combo.set_selected(selected_idx)

        # Update settings with selected voice
        if self._voice_list:
            voice = self._voice_list[selected_idx]
            self._settings.speech.voice_id = voice.voice_id
            self._settings.speech.backend = voice.backend
            self._settings_service.save(self._settings)

        logger.info(
            "Voice catalog loaded: %d voices (filtered from %d)",
            len(self._voice_list),
            len(catalog.voices),
        )

        # Refresh Kokoro blend combo if Kokoro is active
        if current_backend == TTSBackend.KOKORO.value:
            self._populate_kokoro_blend_combo()
        self._refresh_engine_status()

    # ── Event Handlers ───────────────────────────────────────────────

    def _on_voice_selected(self, index: int) -> None:
        """Handle voice selection change."""
        if self._updating_ui or not self._voice_list:
            return
        if 0 <= index < len(self._voice_list):
            voice = self._voice_list[index]
            self._settings.speech.voice_id = voice.voice_id
            self._settings.speech.backend = voice.backend
            self._settings_service.save(self._settings)
            logger.debug("Voice selected: %s (%s)", voice.name, voice.voice_id)
            # Prewarm the newly-selected model (no audio) for a warm first Alt+V.
            self._tts.prewarm(voice.backend, voice.voice_id)

    def _on_rate_changed(self, value: float) -> None:
        """Handle speed change."""
        self._settings.speech.rate = int(value)
        self._settings_service.save(self._settings)

    def _update_pitch_row_for_backend(self, backend: str) -> None:
        """Relabel the pitch control per backend.

        Piper has no real pitch control — the slider maps to noise_scale
        (voice expressiveness). Labeling it "Pitch" would mislead the user, so
        it is shown as "Expressiveness" for Piper. See docs/04.
        """
        row = getattr(self, "_pitch_row", None)
        if row is None:
            return
        title_lbl = getattr(row, "_title_label", None)
        sub_lbl = getattr(row, "_subtitle_label", None)
        if backend == TTSBackend.PIPER.value:
            title, subtitle = _("Expressiveness"), _("Voice variation (not pitch)")
        else:
            title, subtitle = _("Pitch"), _("Voice tone")
        if title_lbl is not None:
            title_lbl.set_label(title)
        if sub_lbl is not None:
            sub_lbl.set_label(subtitle)
            sub_lbl.set_visible(bool(subtitle))
        self._update_kokoro_unsupported_sliders(backend)

    def _update_kokoro_unsupported_sliders(self, backend: str) -> None:
        """Kokoro (koko pipe) plays the audio itself and has no pitch or volume
        option: the pitch slider would do nothing, so it is made insensitive.

        The volume slider stays usable — Kokoro honors 0 (mute) — and its
        tooltip says that only mute applies.
        """
        is_kokoro = backend == TTSBackend.KOKORO.value
        pitch_scale = getattr(self, "_pitch_scale", None)
        if pitch_scale is not None:
            pitch_scale.set_sensitive(not is_kokoro)
            self._pitch_row.set_tooltip_text(
                _("Kokoro voices do not support this setting.") if is_kokoro else None
            )
        if getattr(self, "_volume_row", None) is not None:
            # Kept usable: Kokoro honors mute (0), just not the level between.
            self._volume_row.set_tooltip_text(
                _("Kokoro voices only follow Mute. Use the system volume to change how loud they are.")
                if is_kokoro else None
            )

    def _on_pitch_changed(self, value: float) -> None:
        """Handle pitch change."""
        self._settings.speech.pitch = int(value)
        self._settings_service.save(self._settings)

    def _on_volume_changed(self, value: float) -> None:
        """Handle volume change."""
        self._settings.speech.volume = int(value)
        self._settings_service.save(self._settings)

    def _refresh_backend_controls(self, backend: str) -> None:
        """Kokoro-only combos, pitch row and sliders for ``backend``.

        Also after an automatic switch (no voices, cancelled installation),
        which does not go through _on_backend_selected.
        """
        is_kokoro = backend == TTSBackend.KOKORO.value
        self._kokoro_emotion_combo.set_visible(is_kokoro)
        self._kokoro_blend_combo.set_visible(is_kokoro)
        if is_kokoro:
            self._populate_kokoro_blend_combo()
        self._update_pitch_row_for_backend(backend)

    def _on_backend_selected(self, index: int) -> None:
        """Handle backend selection."""
        if self._updating_ui:
            return
        backend_map = {
            0: TTSBackend.RHVOICE.value,
            1: TTSBackend.ESPEAK_NG.value,
            2: TTSBackend.PIPER.value,
            3: TTSBackend.KOKORO.value,
        }
        backend = backend_map.get(index, TTSBackend.RHVOICE.value)
        logger.debug("Backend selected: index=%d → %s", index, backend)

        # Stop any active speech before switching
        self._tts.stop()

        self._settings.speech.backend = backend
        self._settings_service.save(self._settings)
        self._refresh_backend_controls(backend)
        # Prewarm the new backend's model (no audio) so the first Alt+V is warm.
        self._tts.prewarm(backend, self._settings.speech.voice_id)

        # Use existing catalog for immediate update
        if self._catalog:
            filtered = self._catalog.get_by_backend(backend)
            if filtered:
                self._on_voices_discovered(self._catalog)
                return

        # If no voices in catalog, or switching to native RHVoice for first time
        if backend == TTSBackend.RHVOICE.value:
            self._voice_combo.set_tooltip_text(_("Searching for voices..."))
            run_in_thread(
                discover_voices,
                on_done=self._on_voices_discovered,
            )
            return

        # Its voices are read when the running install ends
        if self._catalog and backend in self._installing_backends:
            self._on_voices_discovered(self._catalog)
            return

        # Kokoro: check if engine is installed before anything else
        if backend == TTSBackend.KOKORO.value and not is_kokoro_installed():
            self._ask_install_kokoro()
            return

        # Refresh voices for new backend
        if self._catalog:
            filtered = self._catalog.get_by_backend(backend)
            if filtered:
                self._on_voices_discovered(self._catalog)
                return
            elif backend == TTSBackend.PIPER.value:
                # If Piper is selected but no voices are found, try discovering again
                # before asking to install (it might have been just installed)
                self._voice_combo.set_tooltip_text(_("Checking for Piper voices..."))
                run_in_thread(
                    discover_voices,
                    on_done=lambda cat: self._on_piper_discovery_retry(cat),
                )
                return
            elif backend == TTSBackend.KOKORO.value:
                # Kokoro installed but no voices — re-discover
                self._voice_combo.set_tooltip_text(_("Checking for Kokoro voices..."))
                run_in_thread(
                    discover_voices,
                    on_done=self._on_voices_discovered,
                )
                return
            else:
                self._on_toast(
                    _("No voices found for {engine} — install it first").format(
                        engine=engine_name(backend),
                    ),
                    4,
                )
            self._on_voices_discovered(self._catalog)

    # ── Engine installation (pacman, checked first) ─────────────────

    KOKORO_PACKAGE = "biglinux-kokoro-tts"
    _PIPER_VOICE_PACKAGES = {
        "pt": "piper-voices-pt-BR",
        "en": "piper-voices-en-US",
        "es": "piper-voices-es-ES",
        "fr": "piper-voices-fr-FR",
        "de": "piper-voices-de-DE",
        "it": "piper-voices-it-IT",
        "ru": "piper-voices-ru-RU",
        "ja": "piper-voices-ja-JP",
        "ko": "piper-voices-ko-KR",
        "zh": "piper-voices-zh-CN",
    }

    def _revert_to_rhvoice(self) -> None:
        with self._guard_ui():
            self._settings.speech.backend = TTSBackend.RHVOICE.value
            self._settings_service.save(self._settings)
            self._backend_combo.set_selected(0)
            self._refresh_backend_controls(TTSBackend.RHVOICE.value)
            if self._catalog:
                self._on_voices_discovered(self._catalog)

    def _piper_voice_package(self) -> str:
        """The Piper voices of the system's language, English where Piper has none."""
        return self._PIPER_VOICE_PACKAGES.get(get_system_language(), "piper-voices-en-US")

    def _piper_package_plan(self) -> list:
        """Where each Piper package can come from (worker).

        Each package under either spelling (BigLinux stable has
        piper-voices-pt-br, testing piper-voices-pt-BR), the AUR last.
        """
        from services import package_installer

        wanted = ["piper-tts-bin", self._piper_voice_package()]
        if "piper-voices-pt-BR" not in wanted:
            wanted.append("piper-voices-pt-BR")  # BigLinux default language
        return package_installer.resolve(wanted)

    def _ask_install_piper(self) -> None:
        """Offer to install Piper — only the packages that really exist."""
        run_in_thread(self._piper_package_plan, on_done=self._show_piper_install_dialog)

    def _show_piper_install_dialog(self, plan: list) -> None:
        voices = [r for r in plan if r.wanted.startswith("piper-voices-")]
        if not any(r.source for r in voices):
            dialog = Adw.AlertDialog.new(
                _("Piper is not available"),
                _("No Piper voice package was found in your repositories ({packages}). Update the system (sudo pacman -Syu) and try again.").format(
                    packages=", ".join(r.wanted for r in voices)
                ),
            )
            dialog.add_response("ok", _("OK"))
            dialog.connect("response", lambda *_a: self._revert_to_rhvoice())
            dialog.present(self._root_window())
            return
        repo = [r.name for r in plan if r.source == "repo"]
        aur = [r.name for r in plan if r.source == "aur"]
        if not repo and not aur:  # everything is installed already
            from services.package_installer import InstallResult

            self._on_piper_installed(InstallResult(True))
            return
        body = _("Piper provides natural neural voices. These packages will be installed:") + "\n"
        body += "\n".join([f"• {name}" for name in repo] + [f"• {name} (AUR)" for name in aur])
        if aur:
            body += "\n\n" + _("Packages marked AUR are not in your repositories: they come from the Arch User Repository, are maintained by the community and are built on this computer, which takes longer.")
        body += "\n\n" + _("This requires administrator permissions.")
        dialog = Adw.AlertDialog.new(_("Install Piper Neural TTS?"), body)
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("install", _("Install"))
        dialog.set_response_appearance("install", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("install")
        dialog.set_close_response("cancel")

        def _install(activation_token: str):
            from services import package_installer

            result = package_installer.install(repo) if repo else package_installer.InstallResult(True)
            if result.ok and aur:
                result = package_installer.install_aur(aur, activation_token=activation_token)
            return result

        def _on_response(_d, response: str) -> None:
            if response != "install":
                self._revert_to_rhvoice()
                return
            token = self._pamac_activation_token() if aur else ""
            self._run_install_with_progress(
                backend=TTSBackend.PIPER.value,
                title=_("Installing Piper TTS"),
                status_text=_("Downloading and installing packages…"),
                worker=lambda: _install(token),
                on_done=self._on_piper_installed,
            )

        dialog.connect("response", _on_response)
        dialog.present(self._root_window())

    def _pamac_activation_token(self) -> str:
        """The click's token, with which Wayland lets Pamac's window open in front
        of this one; X11 gives none."""
        return self.get_display().get_app_launch_context().get_startup_notify_id(None, None) or ""

    def _ask_install_kokoro(self) -> None:
        """Offer to install Kokoro if its package exists; say so if it does not."""
        from services import package_installer

        run_in_thread(
            lambda: package_installer.query(self.KOKORO_PACKAGE),
            on_done=self._show_kokoro_install_dialog,
        )

    def _show_kokoro_install_dialog(self, info) -> None:
        if not info.available:
            dialog = Adw.AlertDialog.new(
                _("Kokoro is not available"),
                _("The {package} package was not found in your repositories, so Kokoro cannot be installed yet. Update the system (sudo pacman -Syu) and try again.").format(
                    package=self.KOKORO_PACKAGE
                ),
            )
            dialog.add_response("ok", _("OK"))
            dialog.connect("response", lambda *_a: self._revert_to_rhvoice())
            dialog.present(self._root_window())
            return
        size = f" ({info.download_size})" if info.download_size else ""
        dialog = Adw.AlertDialog.new(
            _("Install Kokoro neural voices?"),
            _("Kokoro offers natural neural voices in several languages, with expression styles and voice blending.") + "\n\n"
            + _("The {package} package{size} will be installed. This requires administrator permissions.").format(
                package=self.KOKORO_PACKAGE, size=size
            ),
        )
        dialog.add_response("cancel", _("Cancel"))
        dialog.add_response("install", _("Install"))
        dialog.set_response_appearance("install", Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("install")
        dialog.set_close_response("cancel")

        def _on_response(_d, response: str) -> None:
            if response != "install":
                self._revert_to_rhvoice()
                return
            from services import package_installer

            self._run_install_with_progress(
                backend=TTSBackend.KOKORO.value,
                title=_("Installing Kokoro TTS"),
                status_text=_("Downloading and installing packages…"),
                worker=lambda: package_installer.install([self.KOKORO_PACKAGE]),
                on_done=self._on_kokoro_installed,
            )

        dialog.connect("response", _on_response)
        dialog.present(self._root_window())

    def _run_install_with_progress(
        self,
        backend: str,
        title: str,
        status_text: str,
        worker: Callable[[], object],
        on_done: Callable[[object], None],
    ) -> None:
        """Run a package install in the background, showing only the thin OSD
        progress bar at the top of the window (no modal, no text) until
        ``_end_install``. ``backend`` is the engine it gives voices to."""
        if backend in self._installing_backends:
            return
        self._installing_backends.add(backend)
        window = self._root_window()
        if window is not None and hasattr(window, "start_install_progress"):
            window.start_install_progress()

        def _threaded() -> None:
            try:
                result = worker()
            except Exception as e:  # never leave the progress bar running
                from services.package_installer import InstallResult

                logger.exception("Package installation crashed")
                result = InstallResult(False, _("The installation failed."), str(e))

            GLib.idle_add(on_done, result)

        threading.Thread(target=_threaded, daemon=True).start()

    def _end_install(self, backend: str) -> None:
        self._installing_backends.discard(backend)
        window = self._root_window()
        if not self._installing_backends and hasattr(window, "stop_install_progress"):
            window.stop_install_progress()

    def _show_install_failure(self, heading: str, result) -> None:
        """Explain a failed install: what happened, what to do, pacman's words."""
        dialog = Adw.AlertDialog.new(heading, result.message)
        if result.detail:
            detail = Gtk.Label(label=result.detail, xalign=0)
            detail.set_wrap(True)
            detail.set_selectable(True)
            detail.add_css_class("monospace")
            detail.add_css_class("dim-label")
            dialog.set_extra_child(detail)
        dialog.add_response("ok", _("OK"))
        dialog.present(self._root_window())

    def _on_engine_installed(self, result, engine_name: str, backend: str) -> None:
        if result.ok:
            def _on_done(catalog: VoiceCatalog) -> None:
                self._end_install(backend)
                self._on_voices_discovered(catalog)

            self._on_toast(_("{engine} installed. Looking for voices…").format(engine=engine_name), 3)
            run_in_thread(discover_voices, on_done=_on_done)
            return
        self._end_install(backend)
        self._show_install_failure(
            _("{engine} could not be installed").format(engine=engine_name), result
        )
        # Another engine may have been chosen while this one was installing.
        if self._settings.speech.backend == backend:
            self._revert_to_rhvoice()

    def _on_kokoro_installed(self, result) -> None:
        self._on_engine_installed(result, "Kokoro", TTSBackend.KOKORO.value)

    def _on_piper_installed(self, result) -> None:
        if not result.missing:
            self._on_engine_installed(result, "Piper", TTSBackend.PIPER.value)
            return

        def _on_done(catalog: VoiceCatalog) -> None:
            # Piper needs only the person's voices to speak, and Pamac's window
            # already told them which packages it left out.
            language = self._piper_voice_package().removeprefix("piper-voices-")
            if any(v.language == language for v in catalog.get_by_backend(TTSBackend.PIPER.value)):
                self._end_install(TTSBackend.PIPER.value)
                self._on_voices_discovered(catalog)
            else:
                self._on_engine_installed(result, "Piper", TTSBackend.PIPER.value)

        run_in_thread(discover_voices, on_done=_on_done)

    def _on_piper_discovery_retry(self, catalog: VoiceCatalog) -> None:
        """Second attempt at discovery after switching to Piper."""
        self._catalog = catalog
        filtered = catalog.get_by_backend(TTSBackend.PIPER.value)
        if not filtered:
            self._ask_install_piper()
        else:
            self._on_voices_discovered(catalog)

    def _on_abbreviations_toggled(self, active: bool) -> None:
        if self._updating_ui:
            return
        self._settings.text.expand_abbreviations = active
        self._settings_service.save()

    def _on_special_chars_toggled(self, active: bool) -> None:
        if self._updating_ui:
            return
        self._settings.text.process_special_chars = active
        self._settings_service.save()

    def _on_strip_formatting_toggled(self, active: bool) -> None:
        if self._updating_ui:
            return
        self._settings.text.strip_formatting = active
        self._settings_service.save()

    def _on_urls_toggled(self, active: bool) -> None:
        if self._updating_ui:
            return
        self._settings.text.process_urls = active
        self._settings_service.save()

    def _on_max_chars_selected(self, idx: int) -> None:
        """Handle character limit combo selection."""
        if self._updating_ui:
            return
        if 0 <= idx < len(self._char_limit_values):
            self._settings.text.max_chars = self._char_limit_values[idx]
            self._settings_service.save()

    # ── Test Voice ───────────────────────────────────────────────────

    def current_voice_label(self) -> str:
        """Human-readable name of the currently selected voice (for the bar)."""
        return self._voice_display_name()

    def _on_test_voice(self) -> None:
        """Test the selected voice / stop if already speaking."""
        # Toggle: if speaking, stop
        if self._tts.is_speaking:
            self._tts.stop()
            return

        # Read text from the test entry field
        phrase = self._test_entry.get_text().strip()
        if not phrase:
            self._on_toast(_("Type some text to test"), 2)
            return

        # Get selected voice
        voice = None
        idx = self._voice_combo.get_selected()
        if self._voice_list and 0 <= idx < len(self._voice_list):
            voice = self._voice_list[idx]

        settings = self._settings.speech

        # Warn if volume is at zero
        test_volume = settings.volume
        if test_volume <= 0:
            self._on_toast(_("Volume is at zero — increasing to minimum for test"), 3)
            test_volume = 10

        logger.info(
            "Test voice: backend=%s, voice_id=%s, volume=%d",
            voice.backend if voice else settings.backend,
            voice.voice_id if voice else settings.voice_id,
            test_volume,
        )
        win = self._root_window()
        app = win.get_application() if win is not None else None
        options = app.speak_options() if hasattr(app, "speak_options") else {}
        options["volume"] = test_volume
        success = self._tts.speak(phrase, voice=voice, **options)
        # A failure is shown on the card (with its reason and a way out).
        if not success:
            logger.info("Test voice failed: %s", self._tts.last_error)

    # ── TTS State Callback ───────────────────────────────────────────

    def _on_tts_state_changed(self, state: TTSState) -> None:
        """TTS state changed (always delivered on the GTK main thread)."""
        if state == TTSState.IDLE and self._tts.stopped_by_user and self._shown_state in (
            TTSState.LOADING, TTSState.SPEAKING,
        ):
            self._show_stopped()
        else:
            self._render_hero(state)
        self._refresh_engine_status()

    def _show_stopped(self) -> None:
        """Say "Stopped" for a moment after the person stops speech."""
        if self._stopped_until_id:
            GLib.source_remove(self._stopped_until_id)

        def _back() -> bool:
            self._stopped_until_id = 0
            self._render_hero(self._tts.state)
            return False

        self._render_hero(TTSState.IDLE, stopped=True)
        self._stopped_until_id = GLib.timeout_add(2500, _back)

    def _voice_display_name(self) -> str:
        idx = self._voice_combo.get_selected() if hasattr(self, "_voice_combo") else -1
        if self._voice_list and 0 <= idx < len(self._voice_list):
            return self._voice_list[idx].name
        return ""

    def _render_hero(self, state: TTSState, *, stopped: bool = False) -> None:
        """Show ``state`` on the card, the test button and the shortcut line."""
        if not hasattr(self, "_hero_title"):
            return
        if state != TTSState.IDLE and self._stopped_until_id:
            GLib.source_remove(self._stopped_until_id)
            self._stopped_until_id = 0
        self._shown_state = state
        badge = self._hero_badge
        for cls in ("speaking", "error", "stopped"):
            badge.remove_css_class(cls)
        busy = state in (TTSState.LOADING, TTSState.SPEAKING)
        shortcut = shortcut_service.display_text(self._settings.shortcut.keybinding)

        if state == TTSState.LOADING:
            badge.set_visible_child_name("spinner")
            title = _("Loading voice…")
            voice = self._voice_display_name()
            subtitle = (
                _("Preparing {voice}. Speech starts in a moment.").format(voice=voice)
                if voice else _("Preparing the voice. Speech starts in a moment.")
            )
        elif state == TTSState.SPEAKING:
            badge.set_visible_child_name("icon")
            badge.add_css_class("speaking")
            self._hero_icon.set_from_icon_name("audio-volume-high-symbolic")
            title = _("Speaking…")
            subtitle = (
                _("Press {shortcut} again to stop.").format(shortcut=shortcut)
                if shortcut else _("Use Stop to end the reading.")
            )
        elif state == TTSState.ERROR:
            badge.set_visible_child_name("icon")
            badge.add_css_class("error")
            self._hero_icon.set_from_icon_name("emblem-important-symbolic")
            title = _("Could not read the text")
            subtitle = self._tts.last_error or _("The speech engine reported a problem.")
        elif stopped:
            badge.set_visible_child_name("icon")
            badge.add_css_class("stopped")
            self._hero_icon.set_from_icon_name("media-playback-stop-symbolic")
            title = _("Stopped")
            subtitle = _("Reading was stopped.")
        else:
            badge.set_visible_child_name("icon")
            self._hero_icon.set_from_icon_name("audio-speakers-symbolic")
            title = _("Ready to speak")
            subtitle = _("Select any text and use the shortcut to hear it.")

        self._hero_title.set_label(title)
        self._hero_subtitle.set_label(subtitle)
        self._hero_subtitle.set_selectable(state == TTSState.ERROR)
        self._hero_card.update_property(
            [Gtk.AccessibleProperty.LABEL], [f"{title}. {subtitle}"]
        )

        # Error recovery
        is_error = state == TTSState.ERROR
        action = self._tts.last_error_action if is_error else ""
        self._hero_actions.set_visible(is_error)
        self._hero_manage.set_visible(action == "voice-manager")
        self._hero_retry.set_visible(is_error and action != "voice-manager")
        self._hero_details.set_visible(is_error and bool(self._tts.last_error_detail))

        # Test button mirrors the request: Stop while busy.
        label = _("Stop") if busy else _("Test voice")
        self._test_button.set_label(label)
        self._test_button.update_property([Gtk.AccessibleProperty.LABEL], [label if busy else _("Test the selected voice")])
        self._test_button.remove_css_class("destructive-action" if not busy else "suggested-action")
        self._test_button.add_css_class("destructive-action" if busy else "suggested-action")

        self._render_shortcut()

    def _render_shortcut(self) -> None:
        """Keys + what the desktop said about them."""
        accel = self._settings.shortcut.keybinding
        self._hero_keys.set_accelerator(accel)
        if hasattr(self, "_shortcut_keys"):
            self._shortcut_keys.set_accelerator(accel)
        status = self._shortcut_status
        failed = status.registered is False and status.accel == accel
        self._hero_shortcut_note.set_visible(failed)
        if failed:
            self._hero_shortcut_label.set_label(status.message or _("The shortcut is not active."))
        row = getattr(self, "_shortcut_row", None)
        if row is not None:
            if status.accel == accel and status.registered is None:
                sub = _("Checking the shortcut with the desktop…")
            elif failed:
                sub = status.message or _("The shortcut is not active.")
            else:
                sub = _("Select text anywhere and press the shortcut to read aloud. Press again to stop.")
            row.set_subtitle(sub)
            set_state_pill(
                self._shortcut_pill,
                _("Not active") if failed else (_("Checking…") if status.registered is None else _("Active")),
                "error" if failed else ("" if status.registered is None else "ready"),
            )

    def on_shortcut_status(self, status) -> None:
        """Registration result from the application (main thread)."""
        self._shortcut_status = status
        pending = self._pending_shortcut
        if pending and status.accel == pending[0] and status.registered is not None:
            new, previous = pending
            self._pending_shortcut = None
            if status.registered:
                self._on_toast(
                    _("Shortcut changed to {keys}").format(keys=shortcut_service.display_text(new)), 3
                )
            elif status.conflicts and previous and previous != new:
                # Keep a working shortcut instead of leaving a conflicting one.
                self._settings.shortcut.keybinding = previous
                self._settings_service.save_now()
                self._on_toast(status.message, 6)
                app = self._root_app()
                if app is not None and hasattr(app, "apply_shortcut"):
                    app.apply_shortcut(previous)
            else:
                self._on_toast(status.message or _("The shortcut is not active."), 6)
        self._render_shortcut()
        win = self._root_window()
        if win is not None and hasattr(win, "refresh_status"):
            win.refresh_status()

    @staticmethod
    def _engine_install_hint(backend: str) -> str:
        return {
            TTSBackend.RHVOICE.value: _("Not installed. Install the rhvoice package and a voice."),
            TTSBackend.ESPEAK_NG.value: _("Not installed. Install the espeak-ng package."),
            TTSBackend.PIPER.value: _("Not installed. Install Piper from the TTS Backend list."),
            TTSBackend.KOKORO.value: _("Not installed. Install the biglinux-kokoro-tts package."),
        }.get(backend, _("Not installed"))

    def _refresh_engine_status(self) -> None:
        """Engine rows: installed / voices, plus the selected engine's activity."""
        if not hasattr(self, "_engine_rows"):
            return
        catalog = self._catalog
        engines = catalog.engines if catalog else {}
        active = self._settings.speech.backend
        state = self._tts.state
        summary = None
        for backend, (row, pill) in self._engine_rows.items():
            avail = engines.get(backend)
            if avail is None:
                text, kind, sub = _("Checking…"), "", ""
            elif avail == EngineAvailability.NOT_INSTALLED:
                text, kind = _("Not installed"), "warning"
                sub = self._engine_install_hint(backend)
            elif avail == EngineAvailability.NO_VOICES:
                text, kind = _("No voices"), "warning"
                sub = _("Installed, but no voice is available. Open the Voice Manager.")
            else:
                count = len(catalog.get_by_backend(backend)) if catalog else 0
                text, kind = _("Ready"), "ready"
                sub = _("Voices installed: {count}").format(count=count)
            if backend == active and avail == EngineAvailability.READY:
                if state == TTSState.LOADING:
                    text, kind = _("Loading"), "busy"
                elif state == TTSState.SPEAKING:
                    text, kind = _("Speaking"), "busy"
                elif state == TTSState.ERROR:
                    text, kind = _("Error"), "error"
                    sub = self._tts.last_error or sub
            row.set_subtitle(sub)
            set_state_pill(pill, text, kind)
            row.update_property([Gtk.AccessibleProperty.DESCRIPTION], [f"{text}. {sub}"])
            if backend == active:
                summary = (text, kind)
        if summary:
            self._engine_expander.set_subtitle(
                _("{engine}: {state}").format(engine=engine_name(active), state=summary[0])
            )
            set_state_pill(self._engine_summary_pill, summary[0], summary[1])

    def _on_error_details(self, _button: Gtk.Button) -> None:
        dialog = Adw.AlertDialog.new(_("Technical details"), None)
        dialog.set_body(self._tts.last_error_detail or "")
        dialog.add_response("close", _("Close"))
        dialog.present(self._root_window())

    # ── Restore Defaults ─────────────────────────────────────────────

    def restore_defaults(self) -> None:
        """Reset all settings to defaults and update UI."""
        self._settings = self._settings_service.reset_to_defaults()
        self._update_ui_from_settings()

        # Explicitly sync tray state since _update_ui_from_settings blocks callbacks
        # via the _updating_ui guard. Default is show_in_launcher=True (tray enabled).
        app = self._root_app()
        if self._settings.shortcut.show_in_launcher:
            if hasattr(app, "enable_tray"):
                app.enable_tray()
        else:
            if hasattr(app, "disable_tray"):
                app.disable_tray()

        # Also guarded above: the history player mode and the media player.
        from ui.audio_player import AudioPlayerWidget

        mode = self._settings.history.playback_mode
        AudioPlayerWidget.set_playback_mode(mode)
        modes = ["interrupt", "queue", "simultaneous"]
        with self._guard_ui():
            self._playback_row.set_selected(modes.index(mode) if mode in modes else 0)
            self._media_switch_widget.set_active(self._settings.show_media_player)
        if self._settings.show_media_player:
            if hasattr(app, "enable_media_player"):
                app.enable_media_player()
        elif hasattr(app, "disable_media_player"):
            app.disable_media_player()

        self._on_toast(_("Settings restored to defaults"), 3)

    def _update_ui_from_settings(self) -> None:
        """Sync all UI widgets with current settings."""
        with self._guard_ui():
            # Voice settings sliders
            self._speed_scale.set_value(self._settings.speech.rate)
            self._pitch_scale.set_value(self._settings.speech.pitch)
            self._volume_scale.set_value(self._settings.speech.volume)

            # Text processing switches
            self._abbr_switch.set_active(self._settings.text.expand_abbreviations)
            self._chars_switch.set_active(self._settings.text.process_special_chars)
            self._fmt_switch.set_active(self._settings.text.strip_formatting)
            self._url_switch.set_active(self._settings.text.process_urls)

            # Character limit combo
            current_limit = self._settings.text.max_chars
            for i, val in enumerate(self._char_limit_values):
                if val == current_limit:
                    self._max_chars_combo.set_selected(i)
                    break

            # Backend combo
            backend_map = {
                TTSBackend.RHVOICE.value: 0,
                TTSBackend.ESPEAK_NG.value: 1,
                TTSBackend.PIPER.value: 2,
                TTSBackend.KOKORO.value: 3,
            }
            current_backend = self._settings.speech.backend
            if current_backend not in backend_map:
                # Handle legacy/removed speech-dispatcher engine
                current_backend = TTSBackend.RHVOICE.value
                self._settings.speech.backend = current_backend
                self._settings_service.save_now()

            backend_idx = backend_map.get(current_backend, 0)
            self._backend_combo.set_selected(backend_idx)

            # Keyboard shortcut
            accel = self._settings.shortcut.keybinding

            # Launcher toggle
            self._launcher_switch_widget.set_active(
                self._settings.shortcut.show_in_launcher
            )

            # History toggles
            history = self._settings.history
            self._history_switch_widget.set_active(history.enabled)
            if hasattr(self, "_history_audio_switch"):
                self._history_audio_switch.set_active(history.save_audio)
                self._history_text_switch.set_active(history.save_text)
                limit = history.max_entries if history.max_entries in self._retention_values else 1000
                self._history_limit_row.set_selected(self._retention_values.index(limit))
            self._sync_history_rows()

            self._update_pitch_row_for_backend(current_backend)

            # Kokoro controls — visible only when Kokoro is selected
            is_kokoro = current_backend == TTSBackend.KOKORO.value
            self._kokoro_emotion_combo.set_visible(is_kokoro)
            self._kokoro_blend_combo.set_visible(is_kokoro)
            kokoro = self._settings.speech.kokoro
            for i, v in enumerate(self._kokoro_emotion_values):
                if v == kokoro.emotion_preset:
                    self._kokoro_emotion_combo.set_selected(i)
                    break
            if is_kokoro:
                self._populate_kokoro_blend_combo(kokoro.voice_blend)

        # Register the default shortcut in the background (result arrives via
        # on_shortcut_status).
        app = self._root_app()
        if app is not None and hasattr(app, "apply_shortcut"):
            app.apply_shortcut(accel)
        self._render_hero(self._tts.state)

    def set_launcher_enabled(self, enabled: bool) -> None:
        """Expose launcher toggle state change to other components."""
        if self._launcher_switch_widget:
            self._launcher_switch_widget.set_active(enabled)
            # This will trigger the _on_launcher_toggle callback automatically
