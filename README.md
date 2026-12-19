# Eyes rest 0.02

Simple python script to help you rest your eyes.

It will display a blank window in the whole screen and block the mouse and keyboard for 20 seconds every 10 minutes.

## Two machines, one break

`rest_eyes2.py` can keep several PCs in sync over the local network, so the
monitor next to you goes black at the same moment as your main screen.

* No server, no config file editing, no fixed IPs required.
* Any PC can start a break: the timer fires, or you press the hotkey. Every
  other running instance blacks out too.
* Breaks are de-duplicated by id, so a break never stacks or fires twice.
* A PC that boots in the middle of a break joins it for the remaining seconds.

Both machines run the same app; install the packages in `requirements.txt`
(the network layer itself is stdlib only).

### Hotkey

Default is **`Ctrl+Alt+B`**: shows a black window for the "Manual break"
duration (default 20 s) and resets the automatic interval, so you do not get a
second break right after. Change it in the *Sync & Hotkey* section; press
Enter or click away to re-register. If the combo is already taken by another
program the status line says so.

Each extra press adds one more step: press it twice and the break lasts
2 × the manual duration, three times 3 ×, and so on. Presses made while the
break is already showing extend it; presses made while it is queued lengthen
the queued break. Extensions are broadcast over the LAN too, so every PC in the
sync group keeps showing the break for the same (longer) time.

There is also **Break now** in the window and in the tray menu. The tray menu
offers Show/Hide, Break now, Pause / Resume and Quit; closing the main window
hides it to the tray. The UI is built with `agentguikit` (Skia) instead of
tkinter, and settings stay in the same `settings.json` format.

### Settings

Stored in `settings.json` next to the script:

| Key | Meaning |
| --- | --- |
| `sync_var` | enable LAN sync |
| `sync_group_var` / `sync_port_var` | multicast group and UDP port (default `239.255.42.99:50505`) |
| `peer_ips_var` | optional comma-separated peers, e.g. `192.168.1.194` — use when multicast is filtered |
| `sync_key_var` | optional shared secret; packets with another key are ignored |
| `remote_block_var` | whether a break coming from another PC blocks input on this one |
| `hotkey_var` / `hotkey_enabled_var` | manual break hotkey |
| `manual_duration_var` | manual break length in seconds |
| `ignore_procs` | program names or command-line fragments whose audio is never paused |
| `video_mode_var` | pause video tabs through video_control instead of the media key |
| `listen_only_var` | mirror LAN breaks only (same as `--listen-only`) |

### Audio and video during breaks

The **Audio** box shows which program(s) are playing audio. Before a break the
app sends the play/pause media key (for the media windows it knows about) and
resumes afterwards. Audio from programs in the ignore list is skipped:

* **Detect** refreshes the label with what is playing right now.
* **Ignore list…** lets you add an entry by hand, remove selected entries, or
  pick a detected program. The dialog lists every program playing audio with
  its command line: you can ignore the whole program by name or just one
  argument (for example a specific script path or `--mute-audio`). An entry
  matches when it equals the program name or appears anywhere in its command
  line, case-insensitively.

Tick **Pause video tabs via video_control** for an alternative mode: instead of
the media key, the app talks to the
`F:\all\github\tampermonkey_scripts\video_control` server on
`ws://127.0.0.1:34646`. It asks which browser tabs are playing, pauses exactly
those tabs for the break, and resumes only those afterwards. The video_control
app (or `python video_control_server.py`) must be running for this mode.

### Command line

```
python run_rest_eyes2.py                # normal
python run_rest_eyes2.py --no-sync      # this PC only
python run_rest_eyes2.py --listen-only  # never start breaks by itself,
                                        # only mirror breaks from the LAN
```

`--listen-only` is also a checkbox in the *Sync & Hotkey* box, so the mode can
be toggled at runtime. While it is on, the window shows **Status: Listen-only**
and the popup interval field is disabled.

### Behaviour notes

* The overlay shows the remaining break time in its bottom-right corner; it
  updates live when the hotkey extends a break.
* Pausing suppresses automatic breaks **and** ignores incoming remote breaks.
* A remote break uses this PC's own `remote_block_var`, not its
  "Block input during break" setting.
* The interval restarts from the end of every break (manual or remote).

### Troubleshooting

* **"UDP port 50505 is already in use"** / **"already running?" popup** — another
  instance is running. Close it (tray icon → Quit). Windows would otherwise let
  the stale copy swallow every packet, and the second copy cannot register the
  hotkey either.
* **Hotkey does nothing** — either another instance already owns it (the popup
  says so), or another program has the combo. Pick a different one in the
  *Sync & Hotkey* box and press Enter.
* **No peers found** — check that Windows Firewall allows the app on private
  networks, or fill in `peer_ips_var` to bypass multicast.

Note: the manual hotkey is `Ctrl+Alt+B`, so **Alt is still held down when the
break appears**. The overlay ignores keys that were already held when it opened,
otherwise every manual break would cancel itself instantly. Esc/Alt cancel the
break only when pressed *after* it starts.

## Self-tests

```
python selftest_net_sync.py        # protocol: dedup, secrets, multicast, late join
python selftest_app.py             # break queue, pause, interval reset
python selftest_overlay.py         # real overlay shows and cleans up
python selftest_hotkey.py          # hotkey fires with a real keystroke
python selftest_hotkey_reload.py   # changing/disabling the hotkey at runtime
```

Cross-machine helpers (run one here, the other on the peer):

```
python tools_net_listen.py 40      # print breaks arriving from the LAN
python tools_net_send.py 3 auto    # broadcast a 3 s break
```

`rest-eyes.py` is the original single-machine script and is unchanged.
