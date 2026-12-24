import ctypes
import tempfile
import threading
import pygetwindow as gw
import time, json, os
import pythoncom
from pycaw.pycaw import AudioUtilities
try:
    from pycaw.pycaw import IAudioMeterInformation
except Exception:
    IAudioMeterInformation = None
import winsound
# import keyboard
import loge2.bg_keyboard  as bg_keyboard
from pyutmisc.processes.psutil_info import exe_path_str
from pyutmisc.windows.foreground import force_foreground
import net_sync
from agentguikit import (
    App, button, checkbox, container, dialog, label, list_, separator, textfield,
)
from agentguikit.client import launch

# Configuration
# POP_UP_EVERY = 10 * 60
# POP_UP_DURATION = 20
CHECK_INTERVAL = 1

# WebSocket endpoint of the video_control server
# (F:\all\github\tampermonkey_scripts\video_control).  The optional
# "pause video tabs" mode talks to it so only the tabs that were actually
# playing get paused and resumed.
VIDEO_CONTROL_URL = "ws://127.0.0.1:34646"

SETTINGS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")


def _settings_path_override():
    """Allow tests to redirect settings away from the real config file."""
    return os.environ.get("EYE_REST_SETTINGS")


ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "eye_rest_icon.png")

WM_APPCOMMAND = 0x0319
APPCOMMAND_MEDIA_PLAY_PAUSE = 14 << 16
SMTO_ABORTIFHUNG = 0x0002
# Audio sessions stay "Active" in Windows while a browser tab is paused, so
# the active state alone is not proof that media is playing.  Require some
# signal on the session meter when the meter is available.
AUDIO_PEAK_THRESHOLD = 1e-5


def press_play_pause_media(hwnd):
    """Toggle play/pause for the media window ``hwnd``.

    Synthetic media-key input (``keyboard.press_and_release('play/pause
    media')`` or ``keybd_event(VK_MEDIA_PLAY_PAUSE)``) is ignored by
    Chromium/Edge on Windows 11.  Sending ``WM_APPCOMMAND`` with
    ``APPCOMMAND_MEDIA_PLAY_PAUSE`` straight to the window is what a hardware
    media key ends up delivering to the foreground browser, and works for
    Edge, Chrome and other media windows.
    """
    if not hwnd:
        return False
    try:
        send = ctypes.windll.user32.SendMessageTimeoutW
        send.argtypes = [
            ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t,
            ctypes.c_ssize_t, ctypes.c_uint, ctypes.c_uint,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        send.restype = ctypes.c_size_t
        result = ctypes.c_size_t(0)
        ok = send(ctypes.c_void_p(int(hwnd)), WM_APPCOMMAND, 0,
                  APPCOMMAND_MEDIA_PLAY_PAUSE, SMTO_ABORTIFHUNG, 1000,
                  ctypes.byref(result))
        return bool(ok)
    except Exception as e:
        print(f"[media] could not send play/pause command: {e}")
        return False

SETTINGS_KEYS = (
    "ignore_procs", "block_var", "beep_var", "interval_var", "duration_var",
    "resume_var", "sync_var", "remote_block_var", "sync_group_var",
    "sync_port_var", "peer_ips_var", "sync_key_var", "hotkey_enabled_var",
    "hotkey_var", "manual_duration_var", "video_mode_var", "listen_only_var",
)


class _Var:
    """Small thread-safe replacement for the old ``tk.*Var`` objects.

    The attributes keep the same names as the settings.json keys so the
    persisted format stays compatible, and expose ``get()`` / ``set()`` like
    the tkinter variables did.  Widget callbacks update the value with
    ``_from_widget=True`` so the text field the user is typing in is not
    overwritten; background threads only mutate the plain Python value and
    marshal UI changes through ``EyeRestApp._post_ui``.
    """

    __slots__ = ("owner", "name", "kind", "_value")

    def __init__(self, owner, name, value, kind="str"):
        self.owner = owner
        self.name = name
        self.kind = kind
        self._value = self._coerce(value)

    def _coerce(self, value):
        if self.kind == "bool":
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)
        if self.kind == "int":
            if value is None:
                return None
            try:
                if isinstance(value, str) and not value.strip():
                    return None
                return int(float(value))
            except Exception:
                return None
        if self.kind == "float":
            if value is None:
                return None
            try:
                if isinstance(value, str) and not value.strip():
                    return None
                return float(value)
            except Exception:
                return None
        if self.kind == "list":
            if isinstance(value, (list, tuple)):
                return [str(item) for item in value]
            return []
        if value is None:
            return ""
        return str(value)

    def get(self):
        return self._value

    def set(self, value, *, _from_widget=False):
        coerced = self._coerce(value)
        if coerced is None:
            return False
        self._value = coerced
        self.owner._on_var_changed(self.name, from_widget=_from_widget)
        return True


class _SettingsStore:
    """Debounced JSON persistence compatible with the previous settings file.

    Only the persistence surface the app (and older callers) used is kept:
    ``load_settings`` / ``save_settings`` / ``queue_save`` / ``cancel_save`` /
    ``get_obj``.  It no longer depends on tkinter or Tk variables.
    """

    def __init__(self, app, filename, keys):
        self.app = app
        self.filename = filename
        self.keys = tuple(keys)
        self._lock = threading.Lock()
        self._save_timer = threading.Timer(0, lambda: None)
        self._save_timer.daemon = True

    def load_settings(self, *_):
        data = {}
        if os.path.exists(self.filename):
            try:
                with open(self.filename, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    data = loaded
            except Exception as e:
                print(f"[settings] could not read {self.filename}: {e}")
        app = self.app
        for key in self.keys:
            if key not in data or data[key] is None:
                continue
            value = data[key]
            if key == "ignore_procs":
                app.ignore_procs = ([str(item) for item in value]
                                    if isinstance(value, (list, tuple)) else [])
                continue
            var = getattr(app, key, None)
            if isinstance(var, _Var):
                coerced = var._coerce(value)
                if coerced is not None:
                    var._value = coerced

    def get_obj(self):
        result = {}
        app = self.app
        for key in self.keys:
            if key == "ignore_procs":
                result[key] = list(app.ignore_procs)
                continue
            value = getattr(app, key, None)
            result[key] = value.get() if isinstance(value, _Var) else value
        return result

    def queue_save(self, time_=5.0):
        self.cancel_save()
        timer = threading.Timer(float(time_), self.save_settings)
        timer.daemon = True
        timer.name = f"EyeRest--save_settings-{os.path.basename(self.filename)}"
        self._save_timer = timer
        timer.start()

    def cancel_save(self):
        timer = getattr(self, "_save_timer", None)
        if timer is not None and timer.is_alive():
            timer.cancel()

    def save_settings(self):
        data = self.get_obj()
        filename = os.path.abspath(self.filename)
        dir_name = os.path.dirname(filename) or "."
        try:
            os.makedirs(dir_name, exist_ok=True)
        except Exception:
            pass
        with self._lock:
            temp_name = None
            try:
                with tempfile.NamedTemporaryFile(
                        "w", dir=dir_name, delete=False, encoding="utf-8") as tf:
                    temp_name = tf.name
                    json.dump(dict(sorted(data.items(), reverse=True)), tf,
                              indent=4)
                    tf.flush()
                    try:
                        os.fsync(tf.fileno())
                    except Exception:
                        pass
                os.replace(temp_name, filename)
                temp_name = None
            except Exception as e:
                print(f"[settings] could not save {filename}: {e}")
            finally:
                if temp_name:
                    try:
                        os.remove(temp_name)
                    except OSError:
                        pass


class EyeRestApp:
    def _schedule_auto_unpause(self):
        if self.auto_resume_minutes and self.auto_unpause_timer:
            self.auto_unpause_timer.cancel()
        if self.auto_resume_minutes:
            self.auto_unpause_timer = threading.Timer(self.auto_resume_minutes * 60, self._auto_unpause)
            self.auto_unpause_timer.daemon = True
            self.auto_unpause_timer.start()
            self.pause_start_time = time.time()

    def _auto_unpause(self):
        if self.paused:
            self.paused = False
            self.pause_start_time = None

    def get_time_until_auto_unpause(self):
        if not self.paused or not self.pause_start_time or not self.auto_resume_minutes:
            return None
        remaining = self.auto_resume_minutes * 60 - (time.time() - self.pause_start_time)
        return max(0, remaining)
    
    @property
    def auto_resume_minutes(self):
        return self.resume_var.get()
    
    def __init__(self, sync_default=None, listen_only=False, background=False):
        self.paused = False
        self.pause_start_time = None

        self.auto_unpause_timer = None
        # threading.Thread(target=self._input_listener, daemon=True).start()

        self.settings = self.load_settings()
        self.popup_count = 0
        self.session_start = time.time()
        self.total_break_time = 0
        # When True the scheduler never starts breaks on its own; it only shows
        # what arrives from the network (useful for a secondary PC).
        self.listen_only = bool(listen_only)

        # --- break coordination (shared between the UI, hotkey and network) ---
        # Only the main loop thread ever shows or closes an overlay.  Everything
        # else just drops a request here and wakes the loop up.
        self.popup_shown = threading.Event()
        self._break_lock = threading.Lock()
        self._pending_break = None
        self._break_active = False
        self._current_break = None
        self._current_break_id = None
        self._end_break_id = None
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._manual_duration = 20.0
        # Absolute time.time() at which the running break ends.  Hotkey presses
        # during a break push it further into the future.
        self._break_deadline = 0.0

        self._sync = None
        self._hk_stop = None
        self._hotkey_conflict = None
        self._duplicate_instance = False
        self.was_audio_playing = False
        self.unpause_timer = None
        self.audio_source = None
        # Tabs paused by the video_control mode, as (client_id, title) pairs.
        self._video_paused_clients = []
        self._gui = None
        self._sync_status_text = ""
        self._dialog_sources = []
        self._dialog_args = []
        self._cleaned = False
        self._cleanup_lock = threading.Lock()
        self._loading_settings = False

        self.ignore_procs = []

        self.block_var = _Var(self, "block_var", False, "bool")
        self.beep_var = _Var(self, "beep_var", True, "bool")
        self.interval_var = _Var(self, "interval_var", 10.0, "float")
        self.duration_var = _Var(self, "duration_var", 20, "int")
        self.resume_var = _Var(self, "resume_var", 0, "int")

        # LAN sync
        self.sync_var = _Var(self, "sync_var", True if sync_default is None else bool(sync_default), "bool")
        self.remote_block_var = _Var(self, "remote_block_var", True, "bool")
        self.sync_group_var = _Var(self, "sync_group_var", net_sync.DEFAULT_GROUP, "str")
        self.sync_port_var = _Var(self, "sync_port_var", net_sync.DEFAULT_PORT, "int")
        self.peer_ips_var = _Var(self, "peer_ips_var", "", "str")
        self.sync_key_var = _Var(self, "sync_key_var", "", "str")

        # manual break hotkey
        self.hotkey_enabled_var = _Var(self, "hotkey_enabled_var", True, "bool")
        self.hotkey_var = _Var(self, "hotkey_var", "ctrl+alt+b", "str")
        self.manual_duration_var = _Var(self, "manual_duration_var", 20, "int")

        # audio handling: media key (default) or the video_control server
        self.video_mode_var = _Var(self, "video_mode_var", False, "bool")

        # listen-only: mirror LAN breaks, never start one on this PC
        self.listen_only_var = _Var(self, "listen_only_var", self.listen_only, "bool")

        # Plain-Python mirrors of the settings.  Background threads (the hotkey
        # listener, the network receiver, the scheduler) read these instead of
        # touching UI state.
        self._auto_duration = 20.0
        self._manual_duration = 20.0
        self._remote_block = True
        self._sync_enabled = True
        self._interval_seconds = 600.0
        self._block_input_wanted = False
        self._beep_wanted = True
        self._video_mode = False

        self.settings_man = _SettingsStore(
            self, _settings_path_override() or SETTINGS_PATH, SETTINGS_KEYS)
        self._loading_settings = True
        self.settings_man.load_settings()
        # The command-line flag always wins over the saved setting.
        if listen_only:
            self.listen_only_var._value = True
        self._loading_settings = False
        self._sync_all_mirrors()
        # Start the interval from "now": the old `- pop_up_every + 5` made the
        # app break 5 s after launch, which (now that breaks are broadcast)
        # would black out every PC on the LAN whenever the app was started.
        self.last_popup_time = time.time()

        self.HOOKS = {elem: (self.media_prehook_action, self.media_posthook_action) for elem in ["- mpv", "msedge.exe"]}

        self.hook = None
        try:
            from loge2.hook_mp import MouseHookManager
            self.hook = MouseHookManager(lambda *args: 1, run_on_other_process=0)
            self.hook.start()
        except Exception as e:
            print("Failed to import hook", e)

        icon = ICON_PATH if os.path.exists(ICON_PATH) else None
        self._gui = launch(
            self._make_main_app,
            title="Eye Rest Reminder",
            mode="cpu",
            settings_key="eye-rest-7c1e",
            icon=icon,
            tray=True,
            tray_tooltip="Eye Rest Reminder",
            close_to_tray=True,
            remember_window=False,
            remember_zoom=False,
            remember_theme=False,
        )
        self._gui.set_tray_menu([
            ("Break now", self.break_now_from_tray),
            ("Pause / Resume", self.toggle_pause_from_tray),
        ])

        if background:
            self._gui.start()
        self._gui.app.every(0.5, self._update_display, immediate=True)
        self._gui.call_soon(self._center_main_window)
        self._gui.app.after(0.2, self._initial_focus)

        self._start_sync()
        self._start_hotkeys()
        threading.Thread(target=self._main_loop, daemon=True).start()
        threading.Thread(target=self._watch_ui_closed, daemon=True).start()

        if not background:
            try:
                self._gui.run()
            finally:
                self._cleanup()

    def _make_main_app(self):
        return App(520, 820, self._build_main_tree, theme="dark")

    def _center_main_window(self):
        gui = self._gui
        if gui is None:
            return
        try:
            from screeninfo import get_monitors
            monitors = list(get_monitors())
            if monitors:
                m = monitors[0]
                width = int(getattr(gui.app, "width", 520) or 520)
                height = int(getattr(gui.app, "height", 820) or 820)
                x = int(m.x + max(0, (m.width - width) // 2))
                y = int(m.y + max(0, (m.height - height) // 2))
                gui.move_window(x, y)
        except Exception:
            pass

    def _initial_focus(self):
        """Show the sync/hotkey status once things have settled."""
        if self._sync is not None and self._sync.last_error:
            self._schedule_status(f"WARNING: {self._sync.last_error}")
        elif not self.sync_var.get():
            self._schedule_status("Sync disabled - breaks stay on this PC")
        else:
            mode = " | listen-only" if self.listen_only else ""
            self._schedule_status(f"Listening on {self.sync_group_var.get()}:{self.sync_port_var.get()}"
                                  f" | hotkey {self.hotkey_var.get()}{mode}")

    

    @property
    def pop_up_every(self):
        try:
            return max(self.interval_var.get(), 0.5) * 60
        except Exception as e:
            # print("Error in pop_up_every", e)#
            return 10 * 60

    def _block_input(self):
        def task():
            bg_keyboard.set_block_all(1)
            if self.hook:
                self.hook.block()
        threading.Thread(target=task, daemon=True).start()

    def unblock_input(self):
        def task():
            bg_keyboard.set_block_all(0)
            if self.hook:
                self.hook.unblock()
        threading.Thread(target=task, daemon=True).start()

    @property
    def block_input(self):
        return self.block_var.get()
    def load_settings(self):
        defaults = {"popup_interval": 600, "popup_duration": 20, "auto_resume_minutes": 30, 
                   "block_input": True, "beep_warning": True}
        try:
            if os.path.exists("eye_rest_settings.json"):
                with open("eye_rest_settings.json") as f:
                    saved = json.load(f)
                    defaults.update(saved)
        except: pass
        return defaults

    def save_settings(self):
        try:
            with open("eye_rest_settings.json", "w") as f:
                json.dump(self.settings, f, indent=2)
        except: pass

    def _var_text(self, name):
        value = getattr(self, name).get()
        return "" if value is None else str(value)

    def _build_main_tree(self):
        MUTED = "muted"

        def on_change(name):
            return lambda node, text: self._set_var_from_widget(name, text)

        def on_toggle(name):
            return lambda node, checked: self._on_checkbox_toggle(name, checked)

        settings_section = container(
            label("Settings", id="settings_title", size=17),
            container(
                label("Popup Interval (minutes):", size=14, flex=1),
                textfield(id="interval_var", value=self._var_text("interval_var"),
                          width=110, on_change=on_change("interval_var"),
                          disabled=bool(self.listen_only)),
                direction="row", align="center", gap=8, id="row_interval",
            ),
            container(
                label("Popup Duration (seconds):", size=14, flex=1),
                textfield(id="duration_var", value=self._var_text("duration_var"),
                          width=110, on_change=on_change("duration_var")),
                direction="row", align="center", gap=8, id="row_duration",
            ),
            container(
                label("Auto-resume (minutes, 0=off):", size=14, flex=1),
                textfield(id="resume_var", value=self._var_text("resume_var"),
                          width=110, on_change=on_change("resume_var")),
                direction="row", align="center", gap=8, id="row_resume",
            ),
            checkbox("Block input during break", id="block_var",
                     checked=bool(self.block_var.get()),
                     on_toggle=on_toggle("block_var")),
            checkbox("Beep warning before popup", id="beep_var",
                     checked=bool(self.beep_var.get()),
                     on_toggle=on_toggle("beep_var")),
            gap=8, id="settings_section",
        )

        audio_section = container(
            label("Audio", id="audio_title", size=17),
            container(
                label("No audio playing", id="audio_label", size=12,
                      color="#9e9e9e", flex=1, wrap=True),
                button("Detect", id="detect_audio",
                       on_click=lambda node: self._detect_audio_now()),
                button("Ignore list...", id="ignore_list_btn",
                       on_click=lambda node: self.open_ignore_dialog()),
                direction="row", align="center", gap=8, id="audio_row",
            ),
            checkbox("Pause video tabs via video_control", id="video_mode_var",
                     checked=bool(self.video_mode_var.get()),
                     on_toggle=on_toggle("video_mode_var")),
            label("Instead of the media key; requires the video_control server "
                  "on ws://127.0.0.1:34646.",
                  size=11, color=MUTED, wrap=True),
            gap=8, id="audio_section",
        )

        sync_section = container(
            label("Sync & Hotkey", id="sync_title", size=17),
            container(
                checkbox("Sync breaks across LAN", id="sync_var",
                         checked=bool(self.sync_var.get()),
                         on_toggle=on_toggle("sync_var")),
                checkbox("Block input on remote breaks", id="remote_block_var",
                         checked=bool(self.remote_block_var.get()),
                         on_toggle=on_toggle("remote_block_var")),
                direction="row", gap=14, id="sync_checks",
            ),
            container(
                label("Hotkey:", size=14, flex=1),
                textfield(id="hotkey_var", value=self._var_text("hotkey_var"),
                          width=150, on_change=on_change("hotkey_var"),
                          on_submit=lambda node: self.reload_hotkeys()),
                checkbox("On", id="hotkey_enabled_var",
                         checked=bool(self.hotkey_enabled_var.get()),
                         on_toggle=on_toggle("hotkey_enabled_var")),
                direction="row", align="center", gap=8, id="row_hotkey",
            ),
            container(
                label("Manual break (seconds):", size=14, flex=1),
                textfield(id="manual_duration_var",
                          value=self._var_text("manual_duration_var"),
                          width=110, on_change=on_change("manual_duration_var")),
                direction="row", align="center", gap=8, id="row_manual_duration",
            ),
            container(
                label("Peer IPs (optional):", size=14, flex=1),
                textfield(id="peer_ips_var", value=self._var_text("peer_ips_var"),
                          width=180, on_change=on_change("peer_ips_var")),
                direction="row", align="center", gap=8, id="row_peer_ips",
            ),
            container(
                label("Shared key (optional):", size=14, flex=1),
                textfield(id="sync_key_var", value=self._var_text("sync_key_var"),
                          width=130, on_change=on_change("sync_key_var")),
                button("Apply", id="apply_sync",
                       on_click=lambda node: self._apply_sync_and_hotkeys()),
                direction="row", align="center", gap=8, id="row_key",
            ),
            checkbox("Listen only (mirror LAN breaks, never start one here)",
                     id="listen_only_var",
                     checked=bool(self.listen_only_var.get()),
                     on_toggle=on_toggle("listen_only_var")),
            label("When on, the popup interval is ignored on this PC; manual "
                  "breaks still work.",
                  size=11, color=MUTED, wrap=True),
            label(self._sync_status_text, id="sync_status_label", size=11,
                  color=MUTED, wrap=True),
            gap=8, id="sync_section",
        )

        return container(
            label("Eye Rest Reminder", id="title", size=24),
            container(
                label("Status: Active", id="status_label", size=14, color="#4CAF50"),
                label("Next break: --:--", id="time_label", size=18),
                label("Peers: --", id="peers_label", size=11, color=MUTED),
                gap=2, id="status_box",
            ),
            separator(id="sep1"),
            settings_section,
            separator(id="sep2"),
            audio_section,
            separator(id="sep3"),
            sync_section,
            separator(id="sep4"),
            container(
                button("Pause", id="pause_btn", flex=1,
                       on_click=lambda node: self.toggle_pause()),
                button("Break now", id="break_now", flex=1,
                       on_click=lambda node: self.break_now()),
                button("Stats", id="stats", flex=1,
                       on_click=lambda node: self.open_stats()),
                direction="row", gap=8, id="buttons",
            ),
            label(self._tips_text(), id="tips_label", size=11, color=MUTED, wrap=True),
            label("v2.2", id="version_label", size=10, color=MUTED),
            id="root", direction="column", gap=10, padding=16,
            scrollable=True, scroll_anchor="top",
        )

    # ---------------------------------------------------------------- settings

    def _queue_save(self):
        try:
            self.settings_man.queue_save()
        except Exception as e:
            print(f"[settings] queue save failed: {e}")

    def _sync_setting_mirror(self, name):
        try:
            if name == "duration_var":
                self._auto_duration = max(1.0, float(self.duration_var.get()))
            elif name == "manual_duration_var":
                self._manual_duration = max(1.0, float(self.manual_duration_var.get()))
            elif name == "remote_block_var":
                self._remote_block = bool(self.remote_block_var.get())
            elif name == "sync_var":
                self._sync_enabled = bool(self.sync_var.get())
            elif name == "interval_var":
                self._interval_seconds = max(0.5, float(self.interval_var.get())) * 60
            elif name == "block_var":
                self._block_input_wanted = bool(self.block_var.get())
            elif name == "beep_var":
                self._beep_wanted = bool(self.beep_var.get())
            elif name == "video_mode_var":
                self._video_mode = bool(self.video_mode_var.get())
            elif name == "listen_only_var":
                self.listen_only = bool(self.listen_only_var.get())
        except Exception as e:
            print(f"[settings] mirror update failed ({name}): {e}")

    def _sync_all_mirrors(self):
        for name in ("duration_var", "manual_duration_var", "remote_block_var",
                     "sync_var", "interval_var", "block_var", "beep_var",
                     "video_mode_var", "listen_only_var"):
            self._sync_setting_mirror(name)

    def _on_var_changed(self, name, from_widget=False):
        if name == "interval_var":
            self.last_popup_time = time.time()
        self._sync_setting_mirror(name)
        if self._loading_settings:
            return
        self._queue_save()
        if self._gui is not None:
            if not from_widget:
                self._post_ui(lambda n=name: self._sync_widget_value(n))
            if name in ("listen_only_var", "hotkey_var", "hotkey_enabled_var"):
                self._post_ui(lambda n=name: self._apply_setting_ui_side_effects(n))

    def _sync_widget_value(self, name):
        gui = self._gui
        if gui is None:
            return
        var = getattr(self, name, None)
        if not isinstance(var, _Var):
            return
        value = var.get()
        if var.kind in ("int", "float"):
            value = str(value)
        try:
            result = gui.set_value(name, value, notify=False)
            if (var.kind in ("str", "int", "float")
                    and getattr(result, "ok", True) is False):
                # A disabled textfield refuses set_value; update_state still
                # keeps its displayed text in sync with the persisted value.
                gui.update_state(name, {"value": value})
        except Exception:
            pass

    def _apply_setting_ui_side_effects(self, name):
        gui = self._gui
        if gui is None:
            return
        try:
            if name == "listen_only_var":
                gui.update_state("interval_var",
                                 {"disabled": bool(self.listen_only)})
            elif name in ("hotkey_var", "hotkey_enabled_var"):
                gui.update("tips_label", {"text": self._tips_text()})
        except Exception:
            pass

    def _set_var_from_widget(self, name, value):
        var = getattr(self, name, None)
        if isinstance(var, _Var):
            var.set(value, _from_widget=True)

    def _on_checkbox_toggle(self, name, checked):
        var = getattr(self, name, None)
        if not isinstance(var, _Var):
            return
        var.set(bool(checked), _from_widget=True)
        if name == "sync_var":
            self._apply_sync_settings()
        elif name == "hotkey_enabled_var":
            self.reload_hotkeys()

    def _apply_sync_and_hotkeys(self):
        self._apply_sync_settings()
        self.reload_hotkeys()

    # ------------------------------------------------------------------ sync

    def _post_ui(self, fn):
        """Run ``fn`` on the agentguikit UI loop thread; safe from any thread."""
        gui = self._gui
        if gui is None:
            return
        try:
            gui.call_soon(fn)
        except Exception as e:
            print(f"[ui] post failed: {e}")

    def _call_ui(self, fn, timeout=5.0):
        """Run ``fn()`` on the UI thread and wait for it (bounded)."""
        gui = self._gui
        if gui is None or getattr(gui, "closed", False):
            return False
        done = threading.Event()

        def run():
            try:
                fn()
            except Exception as e:
                print(f"[ui] call failed: {e}")
            finally:
                done.set()

        try:
            gui.call_soon(run)
        except Exception:
            return False
        return done.wait(timeout)

    def _safe_save(self):
        try:
            self.settings_man.save_settings()
        except Exception as e:
            print(f"[settings] save failed: {e}")

    def _flush_settings(self):
        """Persist pending changes right now (used on exit)."""
        try:
            self.settings_man.cancel_save()
            self.settings_man.save_settings()
        except Exception as e:
            print(f"[settings] flush failed: {e}")

    def _cleanup(self):
        with self._cleanup_lock:
            if self._cleaned:
                return
            self._cleaned = True
            self._stopping.set()
            self._wake.set()
            try:
                self._stop_hotkeys()
            except Exception:
                pass
            try:
                if self._sync is not None:
                    self._sync.stop()
            except Exception:
                pass
            try:
                self._flush_settings()
            except Exception:
                pass

    def _watch_ui_closed(self):
        gui = self._gui
        if gui is None:
            return
        try:
            gui.wait()
        except Exception:
            pass
        finally:
            self._cleanup()

    def ui_healthy(self):
        """Whether the agentguikit window and its event loop still answer."""
        gui = self._gui
        if gui is None or getattr(gui, "closed", False):
            return False
        try:
            gui.snapshot(format="json")
            return True
        except Exception:
            return False

    def wait_closed(self, timeout=5.0):
        gui = self._gui
        if gui is None:
            return True
        try:
            return bool(gui.wait(timeout))
        except Exception:
            return True

    def _start_sync(self):
        """Start the LAN node on launch (deferred so the UI exists first)."""
        self._apply_sync_settings()

    def _tips_text(self):
        if self.hotkey_enabled_var.get() and self.hotkey_var.get().strip():
            return f"{self.hotkey_var.get()} = break now   |   tray menu: Break now / Pause"
        return "Tray menu: Break now / Pause"

    def _apply_sync_settings(self):
        """(Re)start the LAN node using the current settings."""
        if self._sync is not None:
            self._sync.stop()
            self._sync = None

        if not self.sync_var.get():
            self._set_sync_status("Sync disabled")
            return

        peers = [p for p in str(self.peer_ips_var.get() or "").replace(";", ",").split(",") if p.strip()]
        try:
            port = int(self.sync_port_var.get())
        except Exception:
            self._set_sync_status("WARNING: invalid port")
            return

        node = net_sync.SyncNode(
            on_break=self._on_remote_break,
            on_end=self._on_remote_end,
            on_extend=self._on_remote_extend,
            state_provider=self._sync_state,
            group=str(self.sync_group_var.get() or net_sync.DEFAULT_GROUP).strip(),
            port=port,
            peers=peers,
            secret=str(self.sync_key_var.get() or "").strip(),
        )
        node.start()
        self._sync = node
        if node.last_error:
            detail = node.last_error
            if node.can_send():
                detail += " (sending only)"
            self._set_sync_status(f"WARNING: {detail}")
            if not node.running():
                # A bound UDP port is the most reliable "already running" signal:
                # the second instance cannot listen for breaks either.
                self._duplicate_instance = True
                print(f"[sync] {detail}")
                self._post_ui(self._show_duplicate_warning)
        else:
            self._set_sync_status(f"Listening on {node.group}:{node.port}")

    def _open_message_dialog(self, title, message):
        """Show a simple one-button dialog on the UI thread."""
        gui = self._gui
        if gui is None:
            return
        try:
            gui.open_dialog(dialog(
                label(message, size=14, wrap=True),
                container(
                    container(flex=1),
                    button("OK", id="alert-ok", width=80,
                           on_click=lambda node: self._close_dialog_ui()),
                    direction="row", gap=8, id="alert-actions",
                ),
                id="alert-dialog", title=title, width=460, gap=12,
            ))
        except Exception as e:
            print(f"[ui] could not show dialog: {e}")

    def _close_dialog_ui(self):
        gui = self._gui
        if gui is not None:
            try:
                gui.close_dialog()
            except Exception:
                pass

    def _show_duplicate_warning(self):
        if getattr(self, "_hotkey_dialog_shown", False):
            return
        self._hotkey_dialog_shown = True
        self._open_message_dialog(
            "Eye Rest - already running?",
            f"Port {self.sync_port_var.get()} is already in use, so this copy cannot "
            "receive breaks and its hotkey will not work.\n\n"
            "eye-rest is most likely already running (check the tray icon). "
            "Close the other instance before starting a new one.",
        )

    def _set_sync_status(self, text):
        self._sync_status_text = str(text or "")
        self._post_ui(lambda t=self._sync_status_text: self._apply_sync_status_ui(t))

    def _apply_sync_status_ui(self, text):
        gui = self._gui
        if gui is None:
            return
        try:
            gui.update("sync_status_label", {"text": text, "color": "muted"})
        except Exception:
            pass

    def _sync_state(self):
        """Payload for the presence heartbeat (called from the sync thread)."""
        current = self._current_break
        remaining = 0.0
        break_id = None
        if current:
            remaining = max(0.0, current["until"] - time.time())
            break_id = current["id"]
        return {
            "paused": self.paused,
            "rem": max(0.0, self._interval_seconds - (time.time() - self.last_popup_time)),
            "bid": break_id,
            "rem_break": remaining,
        }

    def _on_remote_break(self, duration, kind, break_id, host):
        """Network thread: queue a break, never touch the UI from here."""
        if self.paused:
            print(f"[sync] ignoring break from {host} (paused)")
            self._schedule_status(f"Break from {host} ignored (paused)")
            return
        if self.request_break(duration, "remote", break_id):
            print(f"[sync] break from {host}: {duration:.0f}s")
            self._schedule_status(f"Break from {host} ({duration:.0f}s)")
        else:
            print(f"[sync] break from {host} dropped: another break is active/pending")
            self._schedule_status(f"Break from {host} dropped (one is already running)")

    def _on_remote_end(self, break_id):
        # Read by the main loop while an overlay is showing.
        with self._break_lock:
            if break_id and break_id == self._current_break_id:
                self._end_break_id = break_id

    def _on_remote_extend(self, break_id, seconds):
        """Network thread: another PC lengthened a break by ``seconds``."""
        if not break_id or seconds <= 0:
            return
        applied = False
        with self._break_lock:
            if self._break_active and break_id == self._current_break_id:
                self._break_deadline += seconds
                if self._current_break:
                    self._current_break["until"] = self._break_deadline
                self.total_break_time += seconds
                applied = True
            elif self._pending_break is not None:
                duration, kind, pending_id = self._pending_break
                if pending_id == break_id:
                    self._pending_break = (duration + seconds, kind, pending_id)
                    applied = True
        if applied:
            print(f"[sync] break extended by {seconds:.0f}s")
            self._schedule_status(f"Break extended by {seconds:.0f}s")

    # --------------------------------------------------------------- hotkeys

    def _start_hotkeys(self):
        if not self.hotkey_enabled_var.get():
            return
        combo = str(self.hotkey_var.get() or "").strip()
        if not combo:
            return
        try:
            from loge2 import start_hotkeys_thread
            from multiprocessing import Event as MpEvent
        except Exception as e:
            self._schedule_status(f"WARNING: hotkey unavailable: {e}")
            return

        stop = MpEvent()
        self._hk_stop = stop
        try:
            self._hk_thread = start_hotkeys_thread(
                {combo: [self._hotkey_break_now]},
                use_system_hotkey=True,
                stop_event=stop,
                tap_timeout=0.3,
            )
        except Exception as e:
            self._schedule_status(f"WARNING: hotkey '{combo}' failed: {e}")
            return
        threading.Thread(target=self._watch_hotkeys, args=(combo, stop), daemon=True).start()

    def _watch_hotkeys(self, combo, stop):
        """loge2 sets the stop event when registration fails; surface that."""
        # Give registration a moment to settle before declaring failure.
        time.sleep(1.5)
        while not self._stopping.is_set():
            if self._hk_stop is not stop:
                return          # superseded by a reload; this result is stale
            if stop.is_set():
                self._report_hotkey_conflict(combo)
                return
            time.sleep(0.5)

    def _report_hotkey_conflict(self, combo):
        """Say loudly that the hotkey is taken -- usually a second instance."""
        message = (
            f"Hotkey '{combo}' could not be registered - another program already owns it.\n\n"
            "Most likely eye-rest is already running (check the tray icon).\n"
            "Close the other instance, or set a different hotkey in the Sync & Hotkey box."
        )
        self._schedule_status(f"WARNING: '{combo}' is taken - see the popup")
        print(f"[hotkey] {message}")
        self._hotkey_conflict = combo
        self._post_ui(lambda: self._show_hotkey_conflict(message))

    def _show_hotkey_conflict(self, message):
        """One-shot dialog so a silent hotkey failure cannot be missed."""
        if getattr(self, "_hotkey_dialog_shown", False):
            return
        self._hotkey_dialog_shown = True
        self._open_message_dialog("Eye Rest - hotkey unavailable", message)

    def _schedule_status(self, text):
        """Set the status line from any thread (marshalled to the UI loop)."""
        def apply():
            try:
                self._gui.update("sync_status_label",
                                 {"text": text, "color": "#FF9800"})
            except Exception:
                pass
        self._post_ui(apply)

    def _manual_break_duration(self):
        """Length of one manual-break step (safe from any thread)."""
        try:
            return max(1.0, float(self._manual_duration))
        except Exception:
            return 20.0

    def _hotkey_break_now(self):
        """Hotkey thread: queue one more step of manual break time.

        Every press adds ``manual_duration`` seconds to the break that is
        running or about to run: press twice for 2x, three times for 3x, ...
        """
        step = self._manual_break_duration()
        announce = None
        with self._break_lock:
            if self._break_active and self._break_deadline > time.time():
                # A break is on screen: make it last longer.
                self._break_deadline += step
                if self._current_break:
                    self._current_break["until"] = self._break_deadline
                self.total_break_time += step
                queued = self._break_deadline - time.time()
                # Other PCs showing the same break must extend too.  This also
                # works for a break that originated on another PC.
                announce = (self._current_break_id, step)
            elif self._pending_break is not None:
                # A break is queued but has not started yet: lengthen it.
                duration, kind, break_id = self._pending_break
                self._pending_break = (duration + step, kind, break_id)
                queued = duration + step
            else:
                # Nothing queued: start a new break with one step.
                self._pending_break = (step, "manual", None)
                self._wake.set()
                queued = step
        if announce and announce[0] and self._sync is not None:
            try:
                self._sync.announce_extend(*announce)
            except Exception as e:
                print(f"[sync] extend failed: {e}")
        print(f"[break] hotkey step {step:.0f}s queued ({queued:.0f}s)")

    def break_now(self):
        self.request_break(self._manual_break_duration(), "manual")

    def reload_hotkeys(self, event=None):
        """Re-register the hotkey (Enter on the field or the Apply button)."""
        self._stop_hotkeys()
        self._start_hotkeys()
        self._post_ui(lambda: self._apply_setting_ui_side_effects("hotkey_var"))

    def _stop_hotkeys(self):
        stop, self._hk_stop = self._hk_stop, None
        if stop is not None:
            try:
                stop.set()
            except Exception:
                pass
        # system_hotkey releases the binding on its own thread; give it a
        # moment so an immediate re-register does not fail as "in use".
        thread = getattr(self, "_hk_thread", None)
        if thread is not None:
            try:
                thread.join(timeout=1.5)
            except Exception:
                pass
        time.sleep(0.3)

    # ----------------------------------------------------------- break queue

    def request_break(self, duration, kind="manual", break_id=None):
        """Ask the main loop for a break.  Safe from any thread."""
        with self._break_lock:
            if self._break_active or self._pending_break is not None:
                return False
            self._pending_break = (float(duration), kind, break_id)
        self._wake.set()
        return True

    def toggle_pause(self):
        self.paused = not self.paused
        if self.paused:
            self.pause_start_time = time.time()
        if not self.paused and self.auto_unpause_timer:
            self.auto_unpause_timer.cancel()
        self._post_ui(self._refresh_pause_button_ui)

    def _refresh_pause_button_ui(self):
        gui = self._gui
        if gui is None:
            return
        try:
            gui.update("pause_btn", {"text": "Resume" if self.paused else "Pause"})
        except Exception:
            pass

    def toggle_pause_from_tray(self):
        self._post_ui(self.toggle_pause)

    def break_now_from_tray(self):
        self._post_ui(self.break_now)

    def _stats_values(self):
        session_mins = int((time.time() - self.session_start) / 60)
        return {
            "session": f"{session_mins} minutes",
            "breaks": str(self.popup_count),
            "rest": f"{int(self.total_break_time / 60)} minutes",
            "status": "Paused" if self.paused else "Active",
        }

    def open_stats(self):
        self._post_ui(self._show_stats_dialog)

    def _show_stats_dialog(self):
        gui = self._gui
        if gui is None:
            return
        values = self._stats_values()

        def row(caption, id_, value):
            return container(
                label(caption, size=14, flex=1),
                label(str(value), id=id_, size=14),
                direction="row", align="center", gap=8,
                id=f"stats_row_{id_}",
            )

        def refresh():
            current = self._stats_values()
            try:
                gui.update("stats_session", {"text": current["session"]})
                gui.update("stats_breaks", {"text": current["breaks"]})
                gui.update("stats_rest", {"text": current["rest"]})
                gui.update("stats_status", {"text": current["status"]})
            except Exception:
                pass

        def reset(node):
            self.popup_count = 0
            self.session_start = time.time()
            self.total_break_time = 0
            refresh()
            try:
                gui.toast("Statistics reset!")
            except Exception:
                pass

        try:
            gui.open_dialog(dialog(
                row("Session Duration:", "stats_session", values["session"]),
                row("Breaks Taken:", "stats_breaks", values["breaks"]),
                row("Total Rest Time:", "stats_rest", values["rest"]),
                row("Status:", "stats_status", values["status"]),
                container(
                    button("Reset Stats", id="stats_reset", highlighted=True,
                           on_click=reset),
                    button("Close", id="stats_close",
                           on_click=lambda node: self._close_dialog_ui()),
                    direction="row", gap=8, id="stats_actions",
                ),
                id="stats-dialog", title="Statistics", width=360, gap=10,
            ))
        except Exception as e:
            print(f"[ui] could not show stats: {e}")

    @staticmethod
    def _format_remaining(seconds):
        """Compact remaining-time text: 45s, 4:05, 1:02:03."""
        seconds = max(0, int(seconds))
        if seconds < 60:
            return f"{seconds}s"
        minutes, seconds = divmod(seconds, 60)
        if minutes < 60:
            return f"{minutes}:{seconds:02d}"
        hours, minutes = divmod(minutes, 60)
        return f"{hours}:{minutes:02d}:{seconds:02d}"

    def _overlay_build(self, width, height):
        """Build one black full-monitor overlay scene."""
        def build():
            return container(
                container(
                    label(".", id="overlay_dot", size=40, color="#999999"),
                    x=0, y=height / 2 - 30, width=width, height=60,
                    direction="column", align="center", gap=0,
                    id="overlay_center",
                ),
                container(
                    container(flex=1),
                    label("", id="overlay_countdown", size=12, color="#777777"),
                    x=0, y=height - 40, width=width, height=30,
                    padding=(0, 14, 0, 0),
                    direction="row", align="center", gap=0,
                    id="overlay_bottom",
                ),
                id="overlay_root", direction="column", gap=0, padding=0,
                width=width, height=height, absolute=True, bg="#000000",
            )
        return build

    def _open_overlay_windows(self, monitors, initial_text, apps):
        """Create one topmost, borderless agentguikit window per monitor."""
        gui = self._gui
        if gui is None:
            return
        for idx, m in enumerate(monitors):
            width = int(getattr(m, "width", 1920) or 1920)
            height = int(getattr(m, "height", 1080) or 1080)
            x = int(getattr(m, "x", 0) or 0)
            y = int(getattr(m, "y", 0) or 0)
            app = App(width, height, self._overlay_build(width, height),
                      background="#000000", theme="dark")
            gui.open_window(app, "Eye Rest Break",
                            name=f"eye-rest-overlay-{idx}",
                            decorated=False, position=(x, y), topmost=True,
                            no_activate=True)
            try:
                app.gui.update("overlay_countdown", {"text": initial_text})
            except Exception:
                pass
            apps.append(app)

    def _update_overlay_text(self, apps, text):
        for app in apps:
            try:
                app.gui.update("overlay_countdown", {"text": text})
            except Exception:
                pass

    def show_popup(self, window, duration=None, block_input=None):
        found = None
        self.popup_shown.set()
        if block_input is None:
            block_input = self._block_input_wanted
        if duration is None:
            duration = self._auto_duration
        # The video_control mode replaces the media-key hook: it pauses exactly
        # the browser tabs that were playing and resumes them afterwards.
        video_mode = self._video_mode
        pre_hook = post_hook = None
        if video_mode:
            self.video_prehook_action()
        else:
            title = getattr(window, "title", None) or ""
            if title:
                for k in self.HOOKS.keys():
                    try:
                        target = title.lower() if ".exe" not in k else exe_path_str(window._hWnd)
                        if k.lower() in target:
                            found = k
                            break
                    except: pass

            pre_hook, post_hook = self.HOOKS.get(found, (None, None))
            if pre_hook:
                pre_hook(window)

        try:
            from screeninfo import get_monitors
            monitors = list(get_monitors())
        except Exception:
            monitors = []
        if not monitors:
            monitors = [type("Monitor", (), {"width": 1920, "height": 1080,
                                             "x": 0, "y": 0})()]
        closed_by_user = False
        start_time = time.time()
        initial_deadline = self._break_deadline or (start_time + duration)
        initial_text = self._format_remaining(initial_deadline - time.time())
        overlay_apps = []
        if self._gui is not None:
            if not self._call_ui(
                    lambda: self._open_overlay_windows(
                        monitors, initial_text, overlay_apps),
                    timeout=5.0):
                print("[overlay] open timed out")

        def on_close():
            self.popup_shown.clear()
            nonlocal closed_by_user
            closed_by_user = True
            if post_hook and window is not None:
                post_hook(window)

        if block_input:
            self._block_input()

        def is_key_pressed(key):
            return bg_keyboard.is_pressed(key)

        # Keys that are already held when the break appears must not cancel it.
        # The manual hotkey is ctrl+alt+b, so Alt (and Ctrl) are still down as
        # the overlay opens -- without this snapshot every manual break would
        # cancel itself immediately and appear to do nothing.
        cancel_keys = ("esc", "alt")
        held_at_start = {key for key in cancel_keys if is_key_pressed(key)}

        last_countdown_text = None
        try:
            while not closed_by_user:
                # Re-read every tick: a hotkey press during the break extends it.
                deadline = self._break_deadline or (start_time + duration)
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                countdown_text = self._format_remaining(remaining)
                if countdown_text != last_countdown_text:
                    last_countdown_text = countdown_text
                    if overlay_apps:
                        apps_copy = list(overlay_apps)
                        self._post_ui(
                            lambda t=countdown_text, a=apps_copy:
                                self._update_overlay_text(a, t))
                # A peer that owns this break may end it early.
                if self._end_break_id and self._end_break_id == self._current_break_id:
                    print("break ended by peer")
                    on_close()
                    break
                if self._stopping.is_set():
                    break
                if not block_input:
                    pressed = {key for key in cancel_keys if is_key_pressed(key)}
                    # A key held since the break started becomes cancellable
                    # again once it is released and pressed afresh.
                    held_at_start &= pressed
                    if pressed - held_at_start:
                        print(f"canceled by keypress {sorted(pressed - held_at_start)}")
                        on_close()
                        break
                time.sleep(0.02)
        except Exception as e:
            print(e)
        finally:
            self.popup_shown.clear()
            if block_input:
                self.unblock_input()
            if video_mode:
                self.video_posthook_action()
            elif not closed_by_user and post_hook and window is not None:
                post_hook(window)
            if overlay_apps and self._gui is not None and not self._stopping.is_set():
                apps_copy = list(overlay_apps)

                def close_overlays():
                    for app in apps_copy:
                        try:
                            self._gui.close_window(app)
                        except Exception:
                            pass

                if not self._call_ui(close_overlays, timeout=2.0):
                    print("[overlay] close timed out")

    def _run_break(self, duration, kind="auto", break_id=None):
        """Show one break and keep local/remote state consistent."""
        try:
            duration = max(1.0, float(duration))
        except Exception:
            duration = 20.0

        with self._break_lock:
            self._break_deadline = time.time() + duration

        broadcast = kind in ("auto", "manual")
        if broadcast and self._sync is not None:
            try:
                break_id = self._sync.announce_break(duration, kind, break_id)
            except Exception as e:
                print(f"[sync] announce failed: {e}")

        self._end_break_id = None
        self._current_break_id = break_id
        self._current_break = {"id": break_id, "until": time.time() + duration, "kind": kind}
        self.last_popup_time = time.time()
        self.popup_count += 1
        self.total_break_time += duration

        block_input = self._remote_block if kind == "remote" else self._block_input_wanted
        try:
            self.show_popup(gw.getActiveWindow(), duration=duration, block_input=block_input)
        except Exception as e:
            print(f"Error: {e}")
        finally:
            with self._break_lock:
                self._break_deadline = 0.0
            self._current_break = None
            self._current_break_id = None
            self._end_break_id = None
            if broadcast and self._sync is not None and break_id:
                try:
                    self._sync.announce_end(break_id)
                except Exception:
                    pass

    def _main_loop(self):
        beep_scheduled = False
        while not self._stopping.is_set():
            # Woken immediately by hotkey / remote break / button, otherwise
            # re-checked every CHECK_INTERVAL seconds.
            self._wake.wait(CHECK_INTERVAL)
            self._wake.clear()
            if self._stopping.is_set():
                break

            with self._break_lock:
                pending = self._pending_break
                self._pending_break = None
                if pending is not None:
                    self._break_active = True

            if pending is not None:
                try:
                    self._run_break(*pending)
                finally:
                    with self._break_lock:
                        self._break_active = False
                beep_scheduled = False
                continue

            if self.paused or self.listen_only:
                continue
            
            now = time.time()
            interval = self._interval_seconds
            if now - self.last_popup_time >= interval:
                with self._break_lock:
                    if self._break_active:
                        continue
                    self._break_active = True
                try:
                    self._run_break(self._auto_duration, "auto")
                finally:
                    with self._break_lock:
                        self._break_active = False
                beep_scheduled = False
            elif self._beep_wanted and not beep_scheduled and 1 < (interval - (now - self.last_popup_time)) <= 5:
                beep_scheduled = True
                for _ in range(3):
                    winsound.Beep(800, 300)
                    time.sleep(0.2)

    def _update_display(self):
        """Refresh the status lines.  Runs on the agentguikit UI thread."""
        gui = self._gui
        if gui is None or self._stopping.is_set():
            return
        try:
            if self.paused:
                remaining = self.get_time_until_auto_unpause()
                if remaining and remaining > 0:
                    mins = int(remaining // 60)
                    secs = int(remaining % 60)
                    text = f"Auto-resume: {mins:02d}:{secs:02d}"
                    gui.update("status_label",
                               {"text": f"Status: Paused - {text}", "color": "#FF9800"})
                    gui.update("time_label", {"text": ""})
                else:
                    gui.update("status_label",
                               {"text": "Status: Paused", "color": "#FF9800"})
                    gui.update("time_label", {"text": ""})
            elif self.listen_only:
                gui.update("status_label",
                           {"text": "Status: Listen-only", "color": "#2196F3"})
                gui.update("time_label", {"text": "Mirroring breaks from the LAN"})
            else:
                remaining = max(0, self._interval_seconds - (time.time() - self.last_popup_time))
                gui.update("status_label",
                           {"text": "Status: Active", "color": "#4CAF50"})
                gui.update("time_label",
                           {"text": f"Next break: {int(remaining//60):02d}:{int(remaining%60):02d}"})
            self._update_peers_label()
            gui.update("pause_btn", {"text": "Resume" if self.paused else "Pause"})
            gui.update("tips_label", {"text": self._tips_text()})
        except Exception as e:
            print(f"[ui] status update failed: {e}")

    def _update_peers_label(self):
        gui = self._gui
        if gui is None:
            return
        if self._sync is None or not self._sync_enabled:
            gui.update("peers_label", {"text": "Peers: sync off", "color": "#9e9e9e"})
            return
        try:
            peers = self._sync.online_peers()
        except Exception:
            return
        if not peers:
            gui.update("peers_label", {"text": "Peers: none online", "color": "#9e9e9e"})
            return
        names = ", ".join(f"{p['host']}{' (paused)' if p.get('paused') else ''}" for p in peers)
        gui.update("peers_label",
                   {"text": f"Peers: {len(peers)} online | {names}", "color": "#4CAF50"})

    def show_window(self, icon=None, item=None):
        """Restore the main window from the system tray."""
        self._post_ui(self._show_window)

    def _show_window(self):
        gui = self._gui
        if gui is None:
            return
        try:
            gui.show_window(activate=True)
        except Exception as e:
            print(f"[ui] could not show window: {e}")

    def quit_app(self, icon=None, item=None):
        """Cleanly exit the application."""
        self._cleanup()
        gui = self._gui
        if gui is not None:
            try:
                gui.stop()
            except Exception:
                pass

    def on_closing(self):
        """Minimize to tray instead of closing."""
        gui = self._gui
        if gui is not None:
            try:
                gui.hide_window()
            except Exception:
                pass


    # ---------------------------------------------------------------- audio
    @staticmethod
    def _ignore_entry_matches(entry, name, cmdline):
        """Does one ignore-list entry match this audio source?

        An entry can be a program name (``msedge.exe``) or any fragment of the
        command line (``--mute-audio``, a URL, a script path...).  Matching is
        case-insensitive.
        """
        entry = str(entry).strip().lower()
        if not entry:
            return False
        if name and entry == name.lower():
            return True
        if cmdline and entry in " ".join(cmdline).lower():
            return True
        return False

    @staticmethod
    def _audio_session_peak(session):
        """Return the session's peak level, or ``None`` if unsupported."""
        if IAudioMeterInformation is None:
            return None
        try:
            ctl = getattr(session, "_ctl", None)
            if ctl is None:
                return None
            meter = ctl.QueryInterface(IAudioMeterInformation)
            return float(meter.GetPeakValue())
        except Exception:
            return None

    @classmethod
    def _audio_session_is_playing(cls, session):
        """Whether this audio session is actually producing sound.

        Windows keeps a paused browser tab's audio session in the Active state,
        which used to make the media key toggle a paused video back to play.
        Check the session meter (two samples, to tolerate a brief silent gap);
        fall back to the Active state only when no meter is available.
        """
        peak = cls._audio_session_peak(session)
        if peak is None:
            return True
        if peak > AUDIO_PEAK_THRESHOLD:
            return True
        time.sleep(0.02)
        peak = cls._audio_session_peak(session)
        if peak is None:
            return True
        return peak > AUDIO_PEAK_THRESHOLD

    def get_playing_audio_sources(self, ignore_procs=None):
        """Return active audio sources as ``{pid, name, cmdline}`` dicts.

        ``ignore_procs`` defaults to the user-managed ignore list.  A source is
        skipped when any entry matches its name or command line.  Each process
        is reported once even when it owns several audio sessions (a browser
        usually has one per tab).
        """
        if ignore_procs is None:
            ignore_procs = self.ignore_procs
        ignored = [str(p).strip() for p in (ignore_procs or []) if str(p).strip()]
        sources = []
        seen = set()
        try:
            pythoncom.CoInitialize()
            sessions = AudioUtilities.GetAllSessions()
        except Exception as e:
            print(f"[audio] could not list audio sessions: {e}")
            return sources
        for session in sessions:
            try:
                if session.State != 1:
                    continue
                if not self._audio_session_is_playing(session):
                    continue
                process = session.Process
            except Exception:
                continue
            if process is None:
                continue
            try:
                name = process.name()
            except Exception:
                name = None
            if not name:
                continue
            try:
                cmdline = list(process.cmdline())
            except Exception:
                cmdline = []
            if any(self._ignore_entry_matches(entry, name, cmdline) for entry in ignored):
                continue
            try:
                pid = process.pid
            except Exception:
                pid = None
            key = (pid, name)
            if key in seen:
                continue
            seen.add(key)
            sources.append({"pid": pid, "name": name, "cmdline": cmdline})
        return sources

    def get_playing_audio_programs(self, ignore_procs=None):
        """Return the distinct program names of the active audio sources."""
        programs = []
        for source in self.get_playing_audio_sources(ignore_procs):
            if source["name"] not in programs:
                programs.append(source["name"])
        return programs

    def is_audio_playing(self, ignore_procs):
        programs = self.get_playing_audio_programs(ignore_procs)
        return programs[0] if programs else False

    def _set_audio_label(self, text, color="#9e9e9e"):
        """Update the audio label from any thread."""
        def apply():
            try:
                self._gui.update("audio_label", {"text": text, "color": color})
            except Exception:
                pass
        self._post_ui(apply)

    def _detect_audio_now(self):
        programs = self.get_playing_audio_programs()
        if programs:
            self._set_audio_label("Playing: " + ", ".join(programs), "#4CAF50")
        else:
            self._set_audio_label("No audio playing", "#9e9e9e")

    def _save_ignore_list(self):
        try:
            self.settings_man.save_settings()
        except Exception as e:
            print(f"[audio] could not save ignore list: {e}")

    @staticmethod
    def _selected_indices(value):
        if value is None:
            return []
        if isinstance(value, (list, tuple)):
            out = []
            for item in value:
                try:
                    out.append(int(item))
                except Exception:
                    pass
            return out
        try:
            return [int(value)]
        except Exception:
            return []

    def open_ignore_dialog(self):
        self._post_ui(self._show_ignore_dialog)

    def _show_ignore_dialog(self):
        gui = self._gui
        if gui is None:
            return
        try:
            self._dialog_sources = self.get_playing_audio_sources()
        except Exception as e:
            print(f"[audio] detection failed: {e}")
            self._dialog_sources = []
        self._dialog_args = []

        def clear_selection(id_):
            try:
                gui.update_state(id_, {"selected": None, "selection": [],
                                       "anchor": None})
            except Exception:
                pass

        def update_audio_label():
            programs = []
            for source in self._dialog_sources:
                name = source.get("name")
                if name and name not in programs:
                    programs.append(name)
            if programs:
                self._set_audio_label("Playing: " + ", ".join(programs), "#4CAF50")
            else:
                self._set_audio_label("No audio playing", "#9e9e9e")

        def refresh_detected(node=None):
            try:
                self._dialog_sources = self.get_playing_audio_sources()
            except Exception as e:
                print(f"[audio] detection failed: {e}")
                self._dialog_sources = []
            self._dialog_args = []
            items = [f"{s['name']}  (pid {s.get('pid')})"
                     for s in self._dialog_sources]
            try:
                gui.update("dialog_detected_list", {"items": items})
                gui.update("dialog_args_list", {"items": []})
            except Exception:
                pass
            clear_selection("dialog_detected_list")
            clear_selection("dialog_args_list")
            update_audio_label()

        def on_detected_select(node, index, text):
            try:
                idx = int(index)
            except Exception:
                return
            if idx < 0 or idx >= len(self._dialog_sources):
                return
            source = self._dialog_sources[idx]
            args = list(source.get("cmdline") or [])
            if not args:
                args = ["(command line not available)"]
            self._dialog_args = args
            try:
                gui.update("dialog_args_list", {"items": args})
            except Exception:
                pass
            clear_selection("dialog_args_list")

        def add_ignore(name=None):
            if name is None:
                try:
                    name = gui.get_value("dialog_ignore_entry")
                except Exception:
                    name = ""
            name = str(name or "").strip()
            if not name:
                return
            if any(name.lower() == str(existing).lower() for existing in self.ignore_procs):
                return
            self.ignore_procs.append(name)
            try:
                gui.set_value("dialog_ignore_entry", "", notify=False)
            except Exception:
                pass
            try:
                gui.update("dialog_ignore_list",
                           {"items": list(self.ignore_procs)})
            except Exception:
                pass
            clear_selection("dialog_ignore_list")
            self._save_ignore_list()

        def remove_ignore(node=None):
            try:
                selection = self._selected_indices(
                    gui.get_value("dialog_ignore_list"))
            except Exception:
                selection = []
            if not selection:
                return
            for index in reversed(sorted(set(selection))):
                if 0 <= index < len(self.ignore_procs):
                    del self.ignore_procs[index]
            try:
                gui.update("dialog_ignore_list",
                           {"items": list(self.ignore_procs)})
            except Exception:
                pass
            clear_selection("dialog_ignore_list")
            self._save_ignore_list()

        def ignore_detected_program(node=None):
            try:
                selection = self._selected_indices(
                    gui.get_value("dialog_detected_list"))
            except Exception:
                selection = []
            for index in selection:
                if 0 <= index < len(self._dialog_sources):
                    add_ignore(self._dialog_sources[index].get("name"))

        def ignore_detected_arg(node=None):
            try:
                selection = self._selected_indices(
                    gui.get_value("dialog_args_list"))
            except Exception:
                selection = []
            if not selection:
                return
            index = selection[0]
            if not (0 <= index < len(self._dialog_args)):
                return
            arg = self._dialog_args[index]
            if str(arg).startswith("("):
                return
            add_ignore(arg)

        detected_items = [f"{s['name']}  (pid {s.get('pid')})"
                          for s in self._dialog_sources]
        node = dialog(
            label("Ignored audio sources", size=17),
            label("An entry blocks a source when it matches the program name "
                  "or any part of its command line (an argument, a path, a "
                  "URL...).",
                  size=11, color="muted", wrap=True),
            list_(list(self.ignore_procs), id="dialog_ignore_list",
                  selection_mode="multi", height=140, max_visible=6,
                  width=460, scroll_anchor="top"),
            container(
                textfield(id="dialog_ignore_entry", flex=1,
                          placeholder="Program name or command-line fragment",
                          on_submit=lambda n: add_ignore()),
                button("Add", id="dialog_add_ignore",
                       on_click=lambda n: add_ignore()),
                button("Remove selected", id="dialog_remove_ignore",
                       on_click=remove_ignore),
                direction="row", align="center", gap=8, width=460,
                id="dialog_ignore_row",
            ),
            container(
                label("Playing audio right now", size=15, flex=1),
                button("Refresh", id="dialog_refresh",
                       on_click=refresh_detected),
                direction="row", align="center", gap=8, width=460,
                id="dialog_detected_head",
            ),
            list_(detected_items, id="dialog_detected_list",
                  selection_mode="multi", height=110, max_visible=4,
                  width=460, scroll_anchor="top",
                  on_select=on_detected_select),
            label("Command line of the selected program (select an argument "
                  "to ignore it)", size=13, wrap=True),
            list_([], id="dialog_args_list", selection_mode="multi",
                  height=130, max_visible=5, width=460,
                  scroll_anchor="top"),
            container(
                button("Ignore program", id="dialog_ignore_program",
                       on_click=ignore_detected_program),
                button("Ignore selected arg", id="dialog_ignore_arg",
                       on_click=ignore_detected_arg),
                direction="row", gap=8, id="dialog_actions",
            ),
            container(
                container(flex=1),
                button("Close", id="dialog_close_ignore",
                       on_click=lambda n: gui.close_dialog()),
                direction="row", gap=8, width=460, id="dialog_footer",
            ),
            id="ignore-dialog", title="Audio programs", width=500, gap=8,
            align="stretch",
        )
        try:
            gui.open_dialog(node)
        except Exception as e:
            print(f"[audio] could not open ignore dialog: {e}")
            return
        update_audio_label()

    def _window_matches_playing(self, window, programs):
        """Whether the active window belongs to one of the playing programs.

        Without this check a media key aimed at the active window toggles that
        window even when the audio is coming from another app -- e.g. a paused
        YouTube tab in Edge gets resumed because something else is playing.
        """
        names = [str(p).strip().lower() for p in (programs or []) if str(p).strip()]
        if not names:
            return False
        exe = ""
        try:
            path = exe_path_str(getattr(window, "_hWnd", None))
            if path:
                exe = os.path.basename(str(path)).lower()
        except Exception:
            exe = ""
        if exe and exe in names:
            return True
        # Some hooks (e.g. "- mpv") identify the window by its title rather
        # than by the process name, so accept a title match on the program stem.
        title = (getattr(window, "title", None) or "").lower()
        for name in names:
            stem = os.path.splitext(name)[0].lower()
            if stem and (title == stem or stem in title):
                return True
        return False

    def media_prehook_action(self, window=None):
        self.was_audio_playing = False
        programs = self.get_playing_audio_programs(self.ignore_procs)
        if not programs:
            self._set_audio_label("No audio playing", "#9e9e9e")
            return
        hwnd = getattr(window, "_hWnd", None)
        if not hwnd or not self._window_matches_playing(window, programs):
            self._set_audio_label(
                "Audio playing in another window: " + ", ".join(programs),
                "#9e9e9e")
            return
        self.audio_source = ", ".join(programs)
        if press_play_pause_media(hwnd):
            self.was_audio_playing = True
            self._set_audio_label("Pausing audio: " + self.audio_source, "#4CAF50")
        else:
            self._set_audio_label("Could not pause audio: " + self.audio_source,
                                  "#FF9800")

    def media_posthook_action(self, window):
        def task():
            if self.was_audio_playing:
                try:
                    force_foreground(window._hWnd)
                    time.sleep(0.03)
                except Exception as e:
                    print(f"Error setting fore, {e}")
                for _ in range(5):
                    press_play_pause_media(getattr(window, "_hWnd", None))
                    time.sleep(0.5)
                    if self.is_audio_playing(self.ignore_procs):
                        break
            self.was_audio_playing = False
            programs = self.get_playing_audio_programs(self.ignore_procs)
            if programs:
                self._set_audio_label("Playing: " + ", ".join(programs), "#4CAF50")
            else:
                self._set_audio_label("No audio playing", "#9e9e9e")
        self.unpause_timer = threading.Timer(0.5, task)
        self.unpause_timer.start()

    # -------------------------------------------------------- video control
    def _video_control_call(self, message, expect, timeout=2.5):
        """Send one message to the video_control server and return its reply."""
        import asyncio
        try:
            import websockets
        except Exception as e:
            print(f"[video] websockets is not installed: {e}")
            return None

        async def run():
            async with websockets.connect(VIDEO_CONTROL_URL, open_timeout=1.5,
                                          close_timeout=0.5) as ws:
                await ws.send(json.dumps(message))
                deadline = time.monotonic() + timeout
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return None
                    try:
                        raw = await asyncio.wait_for(ws.recv(), remaining)
                    except asyncio.TimeoutError:
                        return None
                    try:
                        reply = json.loads(raw)
                    except Exception:
                        continue
                    if reply.get("type") == expect:
                        return reply

        try:
            return asyncio.run(run())
        except Exception as e:
            print(f"[video] video_control unavailable: {e}")
            return None

    def _video_control_clients(self):
        reply = self._video_control_call({"type": "status_request"}, "status")
        if not reply:
            return None
        return reply.get("clients") or []

    def _video_control_command(self, action, target):
        return self._video_control_call({
            "type": "command",
            "action": action,
            "value": None,
            "target": target,
        }, "response")

    def video_prehook_action(self):
        """Pause exactly the browser tabs that were playing."""
        self._video_paused_clients = []
        clients = self._video_control_clients()
        if clients is None:
            self._set_audio_label("video_control offline (or outdated server)", "#FF9800")
            return
        playing = [c for c in clients if c.get("playing")]
        if not playing:
            self._set_audio_label("video_control: no playing video", "#9e9e9e")
            return
        for client in playing:
            cid = client.get("client_id")
            if not cid:
                continue
            reply = self._video_control_command("pause", {"mode": "id", "id": cid})
            if reply and reply.get("status") == "success":
                self._video_paused_clients.append(
                    (cid, client.get("title") or client.get("site") or cid))
        if self._video_paused_clients:
            names = ", ".join(title[:45] for _, title in self._video_paused_clients)
            self._set_audio_label("Paused video: " + names, "#4CAF50")
        else:
            self._set_audio_label("could not pause video tabs", "#FF9800")

    def video_posthook_action(self):
        paused, self._video_paused_clients = self._video_paused_clients, []
        if not paused:
            return
        threading.Thread(target=self._resume_videos, args=(paused,), daemon=True).start()

    def _resume_videos(self, paused):
        resumed = []
        for cid, title in paused:
            reply = self._video_control_command("play", {"mode": "id", "id": cid})
            if reply and reply.get("status") == "success":
                resumed.append(title[:45])
        if resumed:
            self._set_audio_label("Resumed video: " + ", ".join(resumed), "#4CAF50")
        else:
            self._set_audio_label("could not resume video tabs", "#FF9800")

    

def main(argv=None):
    """Entry point.

    ``--no-sync``       start with LAN sync disabled (this machine only).
    ``--listen-only``   never start automatic breaks; only show breaks that
                        arrive from the network (plus manual ones).
    """
    import sys
    argv = list(sys.argv[1:] if argv is None else argv)
    kwargs = {}
    if "--no-sync" in argv:
        kwargs["sync_default"] = False
    if "--listen-only" in argv:
        kwargs["listen_only"] = True
    EyeRestApp(**kwargs)


if __name__ == "__main__":
    main()
