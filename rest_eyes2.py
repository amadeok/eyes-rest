import msvcrt
import queue
import threading
import tkinter as tk
from tkinter import ttk, messagebox
import pygetwindow as gw
import time, json, os
import pythoncom
from pycaw.pycaw import AudioUtilities
import winsound
import pywinstyles
import win32api, win32con
# import keyboard
import loge2.bg_keyboard  as bg_keyboard
from  keyboard import press_and_release
from pyutmisc.processes.psutil_info import exe_path_str
from pyutmisc.windows.foreground import force_foreground
import settingsManager
import pystray
from PIL import Image, ImageDraw
import net_sync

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
    
    def __init__(self, sync_default=None, listen_only=False):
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

        # Callables posted from background threads (sync, hotkey, tray, audio
        # timers) for the Tk thread to run.  Tk is not thread-safe: calling
        # root.after()/widget.config() from another thread can abort the
        # process with "Tcl_AsyncDelete: async handler deleted by the wrong
        # thread", so every cross-thread UI update goes through this queue and
        # is drained by _update_display on the Tk thread.
        self._ui_queue = queue.Queue()

        self._sync = None
        self._hk_stop = None
        self._hotkey_conflict = None
        self._duplicate_instance = False
        self.tray_icon = None
        self.was_audio_playing = False
        self.unpause_timer = None
        self.audio_source = None
        # Tabs paused by the video_control mode, as (client_id, title) pairs.
        self._video_paused_clients = []
        
        self.root = tk.Tk()
        self.root.title("👁️ Eye Rest Reminder")
        self.root.geometry("430x780")
        self.root.configure(bg="#2b2b2b")
        self.root.protocol("WM_DELETE_WINDOW", self.on_closing)
        
        self.ignore_procs = []
                
        self.block_var = tk.BooleanVar(value=False)
        self.beep_var = tk.BooleanVar(value=True)
        self.interval_var = tk.DoubleVar(value=10)
        self.duration_var = tk.IntVar(value=20)
        self.resume_var = tk.IntVar(value=0)

        # LAN sync
        self.sync_var = tk.BooleanVar(value=True if sync_default is None else bool(sync_default))
        self.remote_block_var = tk.BooleanVar(value=True)
        self.sync_group_var = tk.StringVar(value=net_sync.DEFAULT_GROUP)
        self.sync_port_var = tk.IntVar(value=net_sync.DEFAULT_PORT)
        self.peer_ips_var = tk.StringVar(value="")
        self.sync_key_var = tk.StringVar(value="")

        # manual break hotkey
        self.hotkey_enabled_var = tk.BooleanVar(value=True)
        self.hotkey_var = tk.StringVar(value="ctrl+alt+b")
        self.manual_duration_var = tk.IntVar(value=20)

        # audio handling: media key (default) or the video_control server
        self.video_mode_var = tk.BooleanVar(value=False)

        # listen-only: mirror LAN breaks, never start one on this PC
        self.listen_only_var = tk.BooleanVar(value=self.listen_only)

        def task(*args): self.last_popup_time = time.time()
        self.interval_var.trace_add("write", task)

        # Plain-Python mirrors of the Tk variables.  Background threads (the
        # hotkey listener, the network receiver) must never call .get() on a
        # tk.Variable, so they read these instead.
        self._auto_duration = 20.0
        self._manual_duration = 20.0
        self._remote_block = True
        self._sync_enabled = True
        self._interval_seconds = 600.0
        self._block_input_wanted = False
        self._beep_wanted = True
        self._video_mode = False

        def sync_auto(*_):
            try: self._auto_duration = max(1.0, float(self.duration_var.get()))
            except Exception: pass

        def sync_manual(*_):
            try: self._manual_duration = max(1.0, float(self.manual_duration_var.get()))
            except Exception: pass

        def sync_remote_block(*_):
            try: self._remote_block = bool(self.remote_block_var.get())
            except Exception: pass

        def sync_enabled(*_):
            try: self._sync_enabled = bool(self.sync_var.get())
            except Exception: pass

        def sync_interval(*_):
            try: self._interval_seconds = max(0.5, float(self.interval_var.get())) * 60
            except Exception: pass

        def sync_block(*_):
            try: self._block_input_wanted = bool(self.block_var.get())
            except Exception: pass

        def sync_beep(*_):
            try: self._beep_wanted = bool(self.beep_var.get())
            except Exception: pass

        def sync_video_mode(*_):
            try: self._video_mode = bool(self.video_mode_var.get())
            except Exception: pass

        def sync_listen_only(*_):
            try: self.listen_only = bool(self.listen_only_var.get())
            except Exception: pass
            entry = getattr(self, "interval_entry", None)
            if entry is not None:
                try: entry.config(state="disabled" if self.listen_only else "normal")
                except Exception: pass

        self.duration_var.trace_add("write", sync_auto)
        self.manual_duration_var.trace_add("write", sync_manual)
        self.remote_block_var.trace_add("write", sync_remote_block)
        self.sync_var.trace_add("write", sync_enabled)
        self.interval_var.trace_add("write", sync_interval)
        self.block_var.trace_add("write", sync_block)
        self.beep_var.trace_add("write", sync_beep)
        self.video_mode_var.trace_add("write", sync_video_mode)
        self.listen_only_var.trace_add("write", sync_listen_only)
        sync_auto(); sync_manual(); sync_remote_block(); sync_enabled()
        sync_interval(); sync_block(); sync_beep(); sync_video_mode(); sync_listen_only()

        self.settings_man = settingsManager.SettingsManager(
            filename=_settings_path_override() or SETTINGS_PATH,
            defaults={"ignore_procs", "block_var", "beep_var", "interval_var", "duration_var", "resume_var",
                      "sync_var", "remote_block_var", "sync_group_var", "sync_port_var", "peer_ips_var",
                      "sync_key_var", "hotkey_enabled_var", "hotkey_var", "manual_duration_var",
                      "video_mode_var", "listen_only_var"},
            target=self)
        # Patch before loading: loading touches the Tk variables, which
        # schedules a debounced save, and that timer must already be the
        # thread-safe version.
        self._install_threadsafe_save()
        self.settings_man.load_settings()
        # The command-line flag always wins over the saved setting.
        if listen_only:
            self.listen_only_var.set(True)
        # Start the interval from "now": the old `- pop_up_every + 5` made the
        # app break 5 s after launch, which (now that breaks are broadcast)
        # would black out every PC on the LAN whenever the app was started.
        self.last_popup_time = time.time()

        self._create_widgets()
        self.center_window()
        
        self.HOOKS = {elem: (self.media_prehook_action, self.media_posthook_action) for elem in ["- mpv", "msedge.exe"]}
        threading.Thread(target=self._main_loop, daemon=True).start()
        self.root.after(0, self._update_display)
        
        def task(e):
            return
            # print(self.popup_shown.is_set())
            if  self.block_input and self.popup_shown.is_set() :
                return False
            return True
        
        # bg_keyboard.hook(task)
        
        self.hook = None
        try:
            from loge2.hook_mp import MouseHookManager
            self.hook = MouseHookManager(lambda *args: 1, run_on_other_process=0)
            self.hook.start()
        except Exception as e:
            print("Failed to import hook", e)
        self._setup_tray()
        self._start_sync()
        self._start_hotkeys()
        self.root.after(200, self._initial_focus)
        self.root.mainloop()

    def _initial_focus(self):
        """Show the sync/hotkey status once things have settled."""
        if self._sync is not None and self._sync.last_error:
            self._schedule_status(f"⚠️ {self._sync.last_error}")
        elif not self.sync_var.get():
            self._schedule_status("Sync disabled - breaks stay on this PC")
        else:
            mode = " · listen-only" if self.listen_only else ""
            self._schedule_status(f"Listening on {net_sync.DEFAULT_GROUP}:{self.sync_port_var.get()}"
                                  f" · hotkey {self.hotkey_var.get()}{mode}")

    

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

    def _create_widgets(self):
        colors = {"bg": "#2b2b2b", "fg": "#ffffff", "btn_bg": "#3c3c3c", "entry_bg": "#3c3c3c"}
        
        # Header
        tk.Label(self.root, text="👁️ Eye Rest Reminder", font=("Arial", 16, "bold"),
                bg=colors["bg"], fg=colors["fg"]).pack(pady=(10, 4))
        
        # Status Frame
        status_frame = tk.Frame(self.root, bg=colors["bg"])
        status_frame.pack(pady=(0, 6), fill="x", padx=20)
        
        self.status_label = tk.Label(status_frame, text="Status: Active", font=("Arial", 12),
                                     bg=colors["bg"], fg="#4CAF50")
        self.status_label.pack()
        
        self.time_label = tk.Label(status_frame, text="Next break: --:--", font=("Arial", 14, "bold"),
                                   bg=colors["bg"], fg=colors["fg"])
        self.time_label.pack(pady=2)

        self.peers_label = tk.Label(status_frame, text="Peers: --", font=("Arial", 9),
                                    bg=colors["bg"], fg="#9e9e9e")
        self.peers_label.pack()
        
        ttk.Separator(self.root, orient='horizontal').pack(fill='x', pady=6, padx=20)
        
        # Settings Frame
        settings_frame = tk.LabelFrame(self.root, text="⚙️ Settings", font=("Arial", 11, "bold"),
                                       bg=colors["bg"], fg=colors["fg"], padx=15, pady=6)
        settings_frame.pack(pady=6, fill="x", padx=20)
        


        # Popup Interval
        tk.Label(settings_frame, text="Popup Interval (minutes):", font=("Arial", 10),
                bg=colors["bg"], fg=colors["fg"]).grid(row=0, column=0, sticky="w", pady=3)

        self.interval_entry = tk.Entry(settings_frame, textvariable=self.interval_var, width=10,
                                       bg=colors["entry_bg"], fg=colors["fg"])
        self.interval_entry.grid(row=0, column=1, padx=10, pady=3)
        if self.listen_only:
            self.interval_entry.config(state="disabled")
        
        # Popup Duration
        tk.Label(settings_frame, text="Popup Duration (seconds):", font=("Arial", 10),
                bg=colors["bg"], fg=colors["fg"]).grid(row=1, column=0, sticky="w", pady=3)
        duration_entry = tk.Entry(settings_frame, textvariable=self.duration_var, width=10,
                                  bg=colors["entry_bg"], fg=colors["fg"])
        duration_entry.grid(row=1, column=1, padx=10, pady=3)
        
        # Auto Resume
        tk.Label(settings_frame, text="Auto-resume (minutes, 0=off):", font=("Arial", 10),
                bg=colors["bg"], fg=colors["fg"]).grid(row=2, column=0, sticky="w", pady=3)
        resume_entry = tk.Entry(settings_frame, textvariable=self.resume_var, width=10,
                                bg=colors["entry_bg"], fg=colors["fg"])
        resume_entry.grid(row=2, column=1, padx=10, pady=3)
        
        # # Checkboxes
        # self.block_var.set(self.settings["block_input"])
        # self.beep_var.set(self.settings["beep_warning"])
        
        tk.Checkbutton(settings_frame, text="Block input during break", variable=self.block_var,
                      bg=colors["bg"], fg=colors["fg"], selectcolor=colors["bg"]).grid(
                      row=3, column=0, columnspan=2, sticky="w", pady=2)
        
        tk.Checkbutton(settings_frame, text="Beep warning before popup", variable=self.beep_var,
                      bg=colors["bg"], fg=colors["fg"], selectcolor=colors["bg"]).grid(
                      row=4, column=0, columnspan=2, sticky="w", pady=2)

        # ---------------------------------------------------------- audio
        audio_frame = tk.LabelFrame(self.root, text="🎵 Audio", font=("Arial", 11, "bold"),
                                    bg=colors["bg"], fg=colors["fg"], padx=15, pady=6)
        audio_frame.pack(pady=6, fill="x", padx=20)
        audio_frame.grid_columnconfigure(0, weight=1)

        self.audio_label = tk.Label(audio_frame, text="🔇 No audio playing", font=("Arial", 9),
                                    bg=colors["bg"], fg="#9e9e9e", anchor="w", justify="left",
                                    wraplength=270)
        self.audio_label.grid(row=0, column=0, sticky="w")

        audio_buttons = tk.Frame(audio_frame, bg=colors["bg"])
        audio_buttons.grid(row=0, column=1, sticky="e", padx=(8, 0))
        tk.Button(audio_buttons, text="Detect", command=self._detect_audio_now,
                  font=("Arial", 8), bg=colors["btn_bg"], fg=colors["fg"], padx=6).pack(side="left")
        tk.Button(audio_buttons, text="Ignore list…", command=self.open_ignore_dialog,
                  font=("Arial", 8), bg=colors["btn_bg"], fg=colors["fg"], padx=6).pack(
                  side="left", padx=(6, 0))

        tk.Checkbutton(audio_frame,
                       text="Pause video tabs via video_control (instead of media key)",
                       variable=self.video_mode_var, bg=colors["bg"], fg=colors["fg"],
                       selectcolor=colors["bg"], anchor="w", justify="left").grid(
                       row=1, column=0, columnspan=2, sticky="w", pady=(4, 0))

        # ---------------------------------------------------------- LAN sync
        sync_frame = tk.LabelFrame(self.root, text="🌐 Sync & Hotkey", font=("Arial", 11, "bold"),
                                   bg=colors["bg"], fg=colors["fg"], padx=15, pady=6)
        sync_frame.pack(pady=6, fill="x", padx=20)

        tk.Checkbutton(sync_frame, text="Sync breaks across LAN", variable=self.sync_var,
                      bg=colors["bg"], fg=colors["fg"], selectcolor=colors["bg"],
                      command=self._apply_sync_settings).grid(row=0, column=0, sticky="w", pady=2)

        tk.Checkbutton(sync_frame, text="Block input on remote breaks", variable=self.remote_block_var,
                      bg=colors["bg"], fg=colors["fg"], selectcolor=colors["bg"]).grid(
                      row=0, column=1, sticky="w", pady=2, padx=(10, 0))

        tk.Label(sync_frame, text="Hotkey:", font=("Arial", 10),
                bg=colors["bg"], fg=colors["fg"]).grid(row=1, column=0, sticky="w", pady=3)
        hotkey_row = tk.Frame(sync_frame, bg=colors["bg"])
        hotkey_row.grid(row=1, column=1, sticky="w", pady=3)
        hotkey_entry = tk.Entry(hotkey_row, textvariable=self.hotkey_var, width=12,
                                bg=colors["entry_bg"], fg=colors["fg"])
        hotkey_entry.pack(side="left")
        hotkey_entry.bind("<Return>", self.reload_hotkeys)
        hotkey_entry.bind("<FocusOut>", self.reload_hotkeys)
        tk.Checkbutton(hotkey_row, text="on", variable=self.hotkey_enabled_var,
                      bg=colors["bg"], fg=colors["fg"], selectcolor=colors["bg"],
                      command=self.reload_hotkeys).pack(side="left", padx=(6, 0))

        tk.Label(sync_frame, text="Manual break (seconds):", font=("Arial", 10),
                bg=colors["bg"], fg=colors["fg"]).grid(row=2, column=0, sticky="w", pady=3)
        tk.Entry(sync_frame, textvariable=self.manual_duration_var, width=12,
                 bg=colors["entry_bg"], fg=colors["fg"]).grid(row=2, column=1, sticky="w", padx=10, pady=3)

        tk.Label(sync_frame, text="Peer IPs (optional):", font=("Arial", 10),
                bg=colors["bg"], fg=colors["fg"]).grid(row=3, column=0, sticky="w", pady=3)
        tk.Entry(sync_frame, textvariable=self.peer_ips_var, width=12,
                 bg=colors["entry_bg"], fg=colors["fg"]).grid(row=3, column=1, sticky="w", padx=10, pady=3)

        tk.Label(sync_frame, text="Shared key (optional):", font=("Arial", 10),
                bg=colors["bg"], fg=colors["fg"]).grid(row=4, column=0, sticky="w", pady=3)
        key_row = tk.Frame(sync_frame, bg=colors["bg"])
        key_row.grid(row=4, column=1, sticky="w", pady=3)
        tk.Entry(key_row, textvariable=self.sync_key_var, width=8, show="*",
                 bg=colors["entry_bg"], fg=colors["fg"]).pack(side="left")
        tk.Button(key_row, text="Apply", command=self._apply_sync_settings, font=("Arial", 8),
                  bg=colors["btn_bg"], fg=colors["fg"], padx=6).pack(side="left", padx=(6, 0))

        tk.Checkbutton(sync_frame, text="Listen only (mirror LAN breaks, never start one here)",
                       variable=self.listen_only_var, bg=colors["bg"], fg=colors["fg"],
                       selectcolor=colors["bg"], anchor="w").grid(
                       row=5, column=0, columnspan=2, sticky="w", pady=(4, 0))

        self.sync_status_label = tk.Label(sync_frame, text="", font=("Arial", 8),
                                          bg=colors["bg"], fg="#9e9e9e", anchor="w", justify="left")
        self.sync_status_label.grid(row=6, column=0, columnspan=2, sticky="w", pady=(2, 0))
        
        
        ttk.Separator(self.root, orient='horizontal').pack(fill='x', pady=6, padx=20)
        
        # Control Buttons Frame
        btn_frame = tk.Frame(self.root, bg=colors["bg"])
        btn_frame.pack(pady=6)
        
        self.pause_btn = tk.Button(btn_frame, text="⏸️ Pause", command=self.toggle_pause,
                                  font=("Arial", 11), bg=colors["btn_bg"], fg=colors["fg"], width=11)
        self.pause_btn.pack(side="left", padx=4)

        tk.Button(btn_frame, text="⏱️ Break now", command=self.break_now,
                 font=("Arial", 11), bg=colors["btn_bg"], fg=colors["fg"], width=11).pack(side="left", padx=4)
        
        tk.Button(btn_frame, text="📊 Stats", command=self.open_stats,
                 font=("Arial", 11), bg=colors["btn_bg"], fg=colors["fg"], width=9).pack(side="left", padx=4)
        
        ttk.Separator(self.root, orient='horizontal').pack(fill='x', pady=6, padx=20)
        
        # Tips
        self.tips_label = tk.Label(self.root, text=self._tips_text(),
                                   font=("Arial", 9), bg=colors["bg"], fg=colors["fg"], justify="left")
        self.tips_label.pack(pady=4, fill="x", padx=20)
        
        # Version
        tk.Label(self.root, text="v2.2", font=("Arial", 8), bg=colors["bg"], fg="gray").pack(side="bottom", pady=4)
        pywinstyles.apply_style( self.root, "dark")

    # ------------------------------------------------------------------ sync

    def _install_threadsafe_save(self):
        """Route settings writes through the Tk thread.

        SettingsManager saves from a ``threading.Timer`` thread, but every value
        it reads lives in a ``tk.Variable``.  Reading those off the Tk thread
        raises "main thread is not in main loop" and loses the write, so marshal
        the actual save onto the UI thread.
        """
        manager = self.settings_man
        original_save = manager.save_settings

        def save_on_ui_thread():
            if threading.current_thread() is threading.main_thread():
                original_save()
                return
            self._post_ui(self._safe_save)

        manager.save_settings = save_on_ui_thread

    def _post_ui(self, fn):
        """Run ``fn`` on the Tk thread; safe to call from any thread.

        Never call Tk (root.after, widget.config, ...) from a background
        thread directly: Tcl aborts the process with "Tcl_AsyncDelete: async
        handler deleted by the wrong thread" when the calling thread exits.
        """
        if threading.current_thread() is threading.main_thread():
            try:
                fn()
            except Exception as e:
                print(f"[ui] main-thread call failed: {e}")
            return
        try:
            self._ui_queue.put(fn)
        except Exception:
            pass

    def _drain_ui_queue(self):
        """Run queued UI updates (called from _update_display on the Tk thread)."""
        for _ in range(100):
            try:
                fn = self._ui_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as e:
                print(f"[ui] queued call failed: {e}")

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

    def _start_sync(self):
        """Start the LAN node on launch (deferred so the UI exists first)."""
        self._apply_sync_settings()

    def _tips_text(self):
        if self.hotkey_enabled_var.get() and self.hotkey_var.get().strip():
            return f"💡 {self.hotkey_var.get()} = break now   •   tray menu: Break / Pause"
        return "💡 Tray menu: Break now / Pause"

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
            self._set_sync_status("⚠️ invalid port")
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
            self._set_sync_status(f"⚠️ {detail}")
            if not node.running():
                # A bound UDP port is the most reliable "already running" signal:
                # the second instance cannot listen for breaks either.
                self._duplicate_instance = True
                print(f"[sync] {detail}")
                try:
                    self._post_ui(lambda: self.root.after(400, self._show_duplicate_warning))
                except Exception:
                    pass
        else:
            self._set_sync_status(f"Listening on {node.group}:{node.port}")

    def _show_duplicate_warning(self):
        if getattr(self, "_hotkey_dialog_shown", False):
            return
        self._hotkey_dialog_shown = True
        try:
            messagebox.showwarning(
                "Eye Rest - already running?",
                f"Port {self.sync_port_var.get()} is already in use, so this copy cannot "
                "receive breaks and its hotkey will not work.\n\n"
                "eye-rest is most likely already running (check the tray icon). "
                "Close the other instance before starting a new one.",
            )
        except Exception:
            pass

    def _set_sync_status(self, text):
        try:
            self.sync_status_label.config(text=text)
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
        """Network thread: queue a break, never touch Tk from here."""
        if self.paused:
            print(f"[sync] ignoring break from {host} (paused)")
            self._schedule_status(f"🌐 Break from {host} ignored (paused)")
            return
        if self.request_break(duration, "remote", break_id):
            print(f"[sync] break from {host}: {duration:.0f}s")
            self._schedule_status(f"🌐 Break from {host} ({duration:.0f}s)")
        else:
            print(f"[sync] break from {host} dropped: another break is active/pending")
            self._schedule_status(f"🌐 Break from {host} dropped (one is already running)")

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
            self._schedule_status(f"🌐 Break extended by {seconds:.0f}s")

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
            self._schedule_status(f"⚠️ hotkey unavailable: {e}")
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
            self._schedule_status(f"⚠️ hotkey '{combo}' failed: {e}")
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
        self._schedule_status(f"⚠️ '{combo}' is taken - see the popup")
        print(f"[hotkey] {message}")
        self._hotkey_conflict = combo
        try:
            self._post_ui(lambda: self._show_hotkey_conflict(message))
        except Exception:
            pass

    def _show_hotkey_conflict(self, message):
        """One-shot dialog so a silent hotkey failure cannot be missed."""
        if getattr(self, "_hotkey_dialog_shown", False):
            return
        self._hotkey_dialog_shown = True
        try:
            messagebox.showwarning("Eye Rest - hotkey unavailable", message)
        except Exception:
            pass

    def _schedule_status(self, text):
        """Set the status line from any thread (Tk is not thread-safe)."""
        def apply():
            try:
                self.sync_status_label.config(text=text, fg="#FF9800")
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
        """Re-register the hotkey (bound to Enter / focus-out on its entry)."""
        self._stop_hotkeys()
        self._start_hotkeys()
        try:
            self.tips_label.config(text=self._tips_text())
        except Exception:
            pass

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
        self.pause_btn.config(text="▶️ Resume" if self.paused else "⏸️ Pause")
        if not self.paused and self.auto_unpause_timer:
            self.auto_unpause_timer.cancel()

    def toggle_pause_from_tray(self):
        self._post_ui(self.toggle_pause)

    def break_now_from_tray(self):
        self._post_ui(self.break_now)

    def open_stats(self):
        win = tk.Toplevel(self.root)
        win.title("Statistics")
        win.geometry("350x250")
        win.configure(bg="#2b2b2b")
        win.transient(self.root)
        
        session_mins = int((time.time() - self.session_start) / 60)
        stats = [
            ("Session Duration:", f"{session_mins} minutes"),
            ("Breaks Taken:", self.popup_count),
            ("Total Rest Time:", f"{int(self.total_break_time / 60)} minutes"),
            ("Status:", "Paused" if self.paused else "Active")
        ]
        
        for i, (label, value) in enumerate(stats):
            tk.Label(win, text=label, font=("Arial", 10, "bold"), bg="#2b2b2b", fg="white"
                    ).grid(row=i, column=0, sticky="w", padx=20, pady=5)
            tk.Label(win, text=str(value), font=("Arial", 10), bg="#2b2b2b", fg="white"
                    ).grid(row=i, column=1, sticky="w", padx=10, pady=5)
        
        def reset():
            self.popup_count = 0
            self.session_start = time.time()
            self.total_break_time = 0
            win.destroy()
            messagebox.showinfo("Stats Reset", "Statistics reset!")
        
        tk.Button(win, text="Reset Stats", command=reset, bg="#FF9800", fg="white",
                 padx=20).grid(row=4, column=0, columnspan=2, pady=20)

    def center_window(self):
        self.root.update_idletasks()
        # Fit the content instead of clipping it in a fixed 780 px window, but
        # never grow past the screen (small laptops keep a usable window).
        width = min(max(self.root.winfo_reqwidth(), 430),
                    self.root.winfo_screenwidth() - 40)
        height = min(self.root.winfo_reqheight() + 8,
                     self.root.winfo_screenheight() - 80)
        self.root.geometry(f"{width}x{height}")
        x = (self.root.winfo_screenwidth() - width) // 2
        y = (self.root.winfo_screenheight() - height) // 2
        self.root.geometry(f"+{x}+{y}")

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
                pre_hook()
        
        from screeninfo import get_monitors
        roots = []
        countdown_labels = []
        closed_by_user = False
        start_time = time.time()
        
        def on_close():
            self.popup_shown.clear()
            nonlocal closed_by_user
            closed_by_user = True
            if post_hook and window is not None:
                post_hook(window)
            for r in roots:
                try: r.destroy()
                except: pass
        
        for m in get_monitors() or [type('', (), {'width': 1920, 'height': 1080, 'x': 0, 'y': 0})()]:
            root = tk.Tk()
            root.geometry(f"{m.width}x{m.height}+{m.x}+{m.y}")
            root.attributes("-topmost", True)
            root.configure(bg="black")
            root.overrideredirect(True)
            tk.Label(root, text=".", font=("Helvetica", 32, "bold"), fg="#999999", bg="black"
                    ).pack(expand=True)
            # Small remaining-time text in the bottom-right corner.
            countdown = tk.Label(root, text="", font=("Arial", 10), fg="#777777", bg="black",
                                 anchor="e")
            countdown.place(relx=1.0, rely=1.0, anchor="se", x=-14, y=-10)
            countdown_labels.append(countdown)
            roots.append(root)
        
        if block_input:
            self._block_input()
        
        def is_key_pressed(key):
            return bg_keyboard.is_pressed(key)
            return win32api.GetAsyncKeyState(key) & 0x8000 #win32con.VK_ESCAPE # win32con.VK_MENU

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
                    for label in countdown_labels:
                        try: label.config(text=countdown_text)
                        except: pass
                # A peer that owns this break may end it early.
                if self._end_break_id and self._end_break_id == self._current_break_id:
                    print("break ended by peer")
                    on_close()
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
                for root in roots:
                    root.update()
                time.sleep(0.01)
        except Exception as e:
            print(e)
            pass
        finally:
            self.popup_shown.clear()
            if block_input:
                self.unblock_input()
            if video_mode:
                self.video_posthook_action()
            elif not closed_by_user and post_hook and window is not None:
                post_hook(window)
            for root in roots:
                try: root.destroy()
                except: pass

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
        """Refresh the status line.  Runs on the Tk thread via `after`."""
        # Apply UI updates posted by background threads while we are here on
        # the Tk thread (including a root.destroy() queued by tray Exit).
        self._drain_ui_queue()
        if self._stopping.is_set():
            return
        try:
            if self.root.winfo_exists():
                if self.paused:
                    remaining = self.get_time_until_auto_unpause()
                    if remaining and remaining > 0:
                        # Show auto-resume countdown
                        mins = int(remaining // 60)
                        secs = int(remaining % 60)
                        text = f"Auto-resume: {mins:02d}:{secs:02d}"
                        self.status_label.config(text=f"Status: Paused - {text}", fg="#FF9800")
                        self.time_label.config(text="")
                    else:
                        # Paused without auto-resume or timer expired
                        self.status_label.config(text="Status: Paused", fg="#FF9800")
                        self.time_label.config(text="")
                elif self.listen_only:
                    self.status_label.config(text="Status: Listen-only", fg="#2196F3")
                    self.time_label.config(text="Mirroring breaks from the LAN")
                else:
                    remaining = max(0, self._interval_seconds - (time.time() - self.last_popup_time))
                    self.status_label.config(text="Status: Active", fg="#4CAF50")
                    self.time_label.config(text=f"Next break: {int(remaining//60):02d}:{int(remaining%60):02d}")
                self._update_peers_label()
        except Exception:
            return
        try:
            self.root.after(500, self._update_display)
        except Exception:
            pass

    def _update_peers_label(self):
        if self._sync is None or not self._sync_enabled:
            self.peers_label.config(text="Peers: sync off", fg="#9e9e9e")
            return
        try:
            peers = self._sync.online_peers()
        except Exception:
            return
        if not peers:
            self.peers_label.config(text="Peers: none online", fg="#9e9e9e")
            return
        names = ", ".join(f"{p['host']}{' (paused)' if p.get('paused') else ''}" for p in peers)
        self.peers_label.config(text=f"Peers: {len(peers)} online · {names}", fg="#4CAF50")

    def _create_tray_image(self):
        """Create a simple eye icon for the system tray."""
        width = 64
        height = 64
        image = Image.new('RGBA', (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        # Draw a simple eye shape
        draw.ellipse([8, 16, 56, 48], fill='white', outline='white')
        draw.ellipse([20, 24, 44, 40], fill='#2b2b2b', outline='#2b2b2b')
        draw.ellipse([26, 30, 38, 34], fill='white', outline='white')
        return image

    def _setup_tray(self):
        """Set up the system tray icon."""
        icon_image = self._create_tray_image()
        menu = pystray.Menu(
            pystray.MenuItem('Show', self.show_window, default=True),
            pystray.MenuItem('Break now', self.break_now_from_tray),
            pystray.MenuItem('Pause / Resume', self.toggle_pause_from_tray),
            pystray.MenuItem('Exit', self.quit_app)
        )
        self.tray_icon = pystray.Icon('eye_rest', icon_image, 'Eye Rest Reminder', menu)
        threading.Thread(target=self.tray_icon.run, daemon=True).start()

    def show_window(self, icon=None, item=None):
        """Restore the main window from the system tray."""
        self._post_ui(self._show_window)

    def _show_window(self):
        """Actually restore the window (called on main thread)."""
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def quit_app(self, icon=None, item=None):
        """Cleanly exit the application."""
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
        try:
            if self.tray_icon:
                self.tray_icon.stop()
        except Exception:
            pass
        import sys
        if threading.current_thread() is threading.main_thread():
            try:
                self.root.destroy()
            except Exception:
                pass
            sys.exit(0)
        # Called from the tray thread: destroying Tk from here would hit the
        # same cross-thread Tcl crash, so hand it to the Tk thread; mainloop()
        # then returns and the process exits normally.
        self._post_ui(self.root.destroy)

    def on_closing(self):
        """Minimize to tray instead of closing."""
        self.root.withdraw()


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
                self.audio_label.config(text=text, fg=color)
            except Exception:
                pass
        self._post_ui(apply)

    def _detect_audio_now(self):
        programs = self.get_playing_audio_programs()
        if programs:
            self._set_audio_label("🔊 Playing: " + ", ".join(programs), "#4CAF50")
        else:
            self._set_audio_label("🔇 No audio playing", "#9e9e9e")

    def _save_ignore_list(self):
        try:
            self.settings_man.save_settings()
        except Exception as e:
            print(f"[audio] could not save ignore list: {e}")

    def open_ignore_dialog(self):
        colors = {"bg": "#2b2b2b", "fg": "#ffffff", "btn_bg": "#3c3c3c", "entry_bg": "#3c3c3c"}
        win = tk.Toplevel(self.root)
        win.title("Audio programs")
        win.geometry("500x680")
        win.configure(bg=colors["bg"])
        win.transient(self.root)

        tk.Label(win, text="Ignored audio sources", font=("Arial", 11, "bold"),
                 bg=colors["bg"], fg=colors["fg"]).pack(anchor="w", padx=12, pady=(10, 0))
        tk.Label(win, text="An entry blocks a source when it matches the program name or any\n"
                           "part of its command line (an argument, a path, a URL...).",
                 font=("Arial", 8), bg=colors["bg"], fg="#9e9e9e", justify="left"
                 ).pack(anchor="w", padx=12)

        list_row = tk.Frame(win, bg=colors["bg"])
        list_row.pack(fill="both", expand=True, padx=12, pady=6)
        ignore_box = tk.Listbox(list_row, bg=colors["entry_bg"], fg=colors["fg"],
                                selectbackground="#007acc", height=6, exportselection=False)
        ignore_box.pack(side="left", fill="both", expand=True)
        ignore_sb = tk.Scrollbar(list_row, command=ignore_box.yview)
        ignore_sb.pack(side="right", fill="y")
        ignore_box.configure(yscrollcommand=ignore_sb.set)

        entry_row = tk.Frame(win, bg=colors["bg"])
        entry_row.pack(fill="x", padx=12, pady=(0, 6))
        entry_var = tk.StringVar()
        tk.Entry(entry_row, textvariable=entry_var, bg=colors["entry_bg"], fg=colors["fg"]
                 ).pack(side="left", fill="x", expand=True)

        detected_head = tk.Frame(win, bg=colors["bg"])
        detected_head.pack(fill="x", padx=12)
        tk.Label(detected_head, text="Playing audio right now", font=("Arial", 10, "bold"),
                 bg=colors["bg"], fg=colors["fg"]).pack(side="left")
        detected_row = tk.Frame(win, bg=colors["bg"])
        detected_row.pack(fill="both", expand=True, padx=12, pady=6)
        detected_box = tk.Listbox(detected_row, bg=colors["entry_bg"], fg=colors["fg"],
                                  selectbackground="#007acc", height=4, exportselection=False)
        detected_box.pack(side="left", fill="both", expand=True)
        detected_sb = tk.Scrollbar(detected_row, command=detected_box.yview)
        detected_sb.pack(side="right", fill="y")
        detected_box.configure(yscrollcommand=detected_sb.set)

        tk.Label(win, text="Command line of the selected program (select an argument to ignore it)",
                 font=("Arial", 9, "bold"), bg=colors["bg"], fg=colors["fg"], justify="left",
                 wraplength=470).pack(anchor="w", padx=12)
        args_row = tk.Frame(win, bg=colors["bg"])
        args_row.pack(fill="both", expand=True, padx=12, pady=6)
        args_box = tk.Listbox(args_row, bg=colors["entry_bg"], fg=colors["fg"],
                              selectbackground="#007acc", height=5, exportselection=False)
        args_box.pack(side="left", fill="both", expand=True)
        args_sb = tk.Scrollbar(args_row, command=args_box.yview)
        args_sb.pack(side="right", fill="y")
        args_box.configure(yscrollcommand=args_sb.set)

        sources = []

        def refresh_ignore_box():
            ignore_box.delete(0, "end")
            for proc in self.ignore_procs:
                ignore_box.insert("end", proc)

        def refresh_detected():
            detected_box.delete(0, "end")
            args_box.delete(0, "end")
            sources[:] = self.get_playing_audio_sources()
            for source in sources:
                detected_box.insert("end", f"{source['name']}  (pid {source['pid']})")
            programs = []
            for source in sources:
                if source["name"] not in programs:
                    programs.append(source["name"])
            if programs:
                self._set_audio_label("🔊 Playing: " + ", ".join(programs), "#4CAF50")
            else:
                self._set_audio_label("🔇 No audio playing", "#9e9e9e")

        def show_selected_args(_event=None):
            args_box.delete(0, "end")
            selection = detected_box.curselection()
            if not selection:
                return
            source = sources[selection[0]]
            if source["cmdline"]:
                for arg in source["cmdline"]:
                    args_box.insert("end", arg)
            else:
                args_box.insert("end", "(command line not available)")

        def add_ignore(name=None):
            name = str(name if name is not None else entry_var.get()).strip()
            if not name:
                return
            if any(name.lower() == str(existing).lower() for existing in self.ignore_procs):
                return
            self.ignore_procs.append(name)
            entry_var.set("")
            refresh_ignore_box()
            self._save_ignore_list()

        def remove_ignore():
            for index in reversed(ignore_box.curselection()):
                ignore_box.delete(index)
                del self.ignore_procs[index]
            self._save_ignore_list()

        def ignore_detected_program():
            for index in detected_box.curselection():
                add_ignore(sources[index]["name"])

        def ignore_detected_arg():
            selection = args_box.curselection()
            if not selection:
                return
            arg = args_box.get(selection[0])
            if arg.startswith("("):
                return
            add_ignore(arg)

        detected_box.bind("<<ListboxSelect>>", show_selected_args)

        tk.Button(entry_row, text="Add", command=add_ignore, font=("Arial", 8),
                  bg=colors["btn_bg"], fg=colors["fg"], padx=8).pack(side="left", padx=(6, 0))
        tk.Button(entry_row, text="Remove selected", command=remove_ignore, font=("Arial", 8),
                  bg=colors["btn_bg"], fg=colors["fg"], padx=8).pack(side="left", padx=(6, 0))
        tk.Button(detected_head, text="Refresh", command=refresh_detected, font=("Arial", 8),
                  bg=colors["btn_bg"], fg=colors["fg"], padx=8).pack(side="right")

        action_row = tk.Frame(win, bg=colors["bg"])
        action_row.pack(fill="x", padx=12)
        tk.Button(action_row, text="Ignore program", command=ignore_detected_program,
                  font=("Arial", 9), bg=colors["btn_bg"], fg=colors["fg"], padx=8).pack(side="left")
        tk.Button(action_row, text="Ignore selected arg", command=ignore_detected_arg,
                  font=("Arial", 9), bg=colors["btn_bg"], fg=colors["fg"], padx=8).pack(
                  side="left", padx=(6, 0))
        tk.Button(win, text="Close", command=win.destroy, font=("Arial", 9),
                  bg=colors["btn_bg"], fg=colors["fg"], padx=8).pack(anchor="e", padx=12, pady=10)

        refresh_ignore_box()
        refresh_detected()

    def media_prehook_action(self):
        programs = self.get_playing_audio_programs(self.ignore_procs)
        if programs:
            self.was_audio_playing = True
            self.audio_source = ", ".join(programs)
            self._set_audio_label("⏸️ Pausing audio: " + self.audio_source, "#4CAF50")
            press_and_release('play/pause media')
        else:
            self._set_audio_label("🔇 No audio playing", "#9e9e9e")

    def media_posthook_action(self, window):
        def task():
            if self.was_audio_playing:
                try:
                    force_foreground(window._hWnd)
                    time.sleep(0.03)
                except Exception as e:
                    print(f"Error setting fore, {e}")
                for _ in range(5):
                    press_and_release('play/pause media')
                    time.sleep(0.5)
                    if self.is_audio_playing(self.ignore_procs):
                        break
            self.was_audio_playing = False
            programs = self.get_playing_audio_programs(self.ignore_procs)
            if programs:
                self._set_audio_label("🔊 Playing: " + ", ".join(programs), "#4CAF50")
            else:
                self._set_audio_label("🔇 No audio playing", "#9e9e9e")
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
            self._set_audio_label("⚠️ video_control offline (or outdated server)", "#FF9800")
            return
        playing = [c for c in clients if c.get("playing")]
        if not playing:
            self._set_audio_label("🔇 video_control: no playing video", "#9e9e9e")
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
            self._set_audio_label("⏸️ Paused video: " + names, "#4CAF50")
        else:
            self._set_audio_label("⚠️ could not pause video tabs", "#FF9800")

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
            self._set_audio_label("▶️ Resumed video: " + ", ".join(resumed), "#4CAF50")
        else:
            self._set_audio_label("⚠️ could not resume video tabs", "#FF9800")

    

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
