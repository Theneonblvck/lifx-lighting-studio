"""
24-bit TrueColor Live Interactive TUI Controller for LIFX Lighting Studio (L5).

Manages the raw alternate-screen event loop, guaranteed termios/signal restoration,
unbuffered modal prompts, non-blocking live takeover & refresh, command bar, and
wizard handoff. Re-exports terminal primitives & view symbols for compatibility.
"""

import math
import os
import select
import shutil
import signal
import sys
import termios
import threading
import time
from typing import List, Optional

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from cli import deploy
from cli.term import (
    BG_SEL,
    BOLD,
    DIM,
    ESC,
    FG_AMBER,
    FG_CYAN,
    FG_GREEN,
    FG_MUTED,
    FG_ROSE,
    FG_WHITE,
    KeyDecoder,
    RESET,
    _ANSI_RE,
    _visible_pad,
    char_display_width,
    hsbk_to_ansi_rgb,
    render_slider,
    render_tube_bar,
    sanitize_display_text,
    visible_pad,
    visible_truncate,
    visible_width,
)
from cli.tui_view import StudioUIState, render_dashboard_frame
from lib import daemon_ipc
from lib.fx_registry import (
    BUILTIN_PRESETS,
    ConfigLoadError,
    ModifierSpec,
    OrchestratorEngine,
    delete_custom_preset,
    delete_playlist,
    load_playlists,
    save_custom_preset,
    save_playlist,
    validate_identifier,
)
from lib.lan_color import clamp

_CMD_USAGE = {
    "play": "Usage: :play <preset>",
    "load": "Usage: :load <preset>",
    "playlist": "Usage: :playlist <name>",
    "orch": "Usage: :orch <playlist>",
    "orchestrate": "Usage: :orchestrate <playlist>",
    "variant": "Usage: :variant <name>",
    "bri": "Usage: :bri <0.15..2.0>",
    "brightness": "Usage: :brightness <0.15..2.0>",
    "spd": "Usage: :spd <0.20..3.0>",
    "speed": "Usage: :speed <0.20..3.0>",
    "hue": "Usage: :hue <-180..180>",
    "hue_shift": "Usage: :hue_shift <-180..180>",
    "sat": "Usage: :sat <0.0..1.5>",
    "sat_scale": "Usage: :sat_scale <0.0..1.5>",
    "kelvin": "Usage: :kelvin <-1500..2000>",
    "temp": "Usage: :temp <-1500..2000>",
    "fade": "Usage: :fade <0.5..15.0>",
    "save": "Usage: :save <custom_name>",
}


class _TUITerminate(BaseException):
    """Internal signal-abort exception for immediate SIGTERM teardown."""


class InteractiveStudioTUI:
    def __init__(
        self,
        engine: OrchestratorEngine,
        external_streamers: Optional[List[dict]] = None,
        runtime_dir: Optional[str] = None,
    ):
        self.engine = engine
        self.engine.emit_config_stderr = False
        self.runtime_dir = runtime_dir
        self.ui = StudioUIState()
        self.ui.external_streamers = list(external_streamers or [])
        self._orig_termios = None
        self._in_alt_screen = False
        self._in_run_loop = False
        self._stop_requested = False
        self._resized = False
        self._key_decoder = KeyDecoder()
        self._pending_keys: List[str] = []
        self._last_telem_poll = 0.0
        self._live_lock = deploy.LiveOwnerLock(kind="studio-tui", runtime_dir=runtime_dir)
        self._refresh_daemon_telemetry(force=True)

    def _sync_live_owner_lock(self):
        try:
            self._live_lock.set_live(bool(self.engine.live))
        except deploy.LiveOwnershipError as exc:
            self.engine.set_live_mode(False)
            try:
                self._live_lock.set_live(False)
            except OSError:
                pass
            self.ui.notice = f"Live blocked (safe preview): {sanitize_display_text(exc)}"
        except OSError:
            pass

    def _refresh_daemon_telemetry(self, force: bool = False):
        """Query local daemon IPC non-blockingly and prune exited external streamers."""
        now = time.monotonic()
        if not force and (now - self._last_telem_poll) < 1.5:
            return
        self._last_telem_poll = now

        if self.ui.external_streamers:
            self.ui.external_streamers = [
                p for p in self.ui.external_streamers
                if isinstance(p.get("pid"), int) and deploy._pid_alive(p["pid"])
            ]

        ptr = deploy.get_sock_pointer_file(self.runtime_dir)
        sock = deploy.resolve_ipc_socket_path(self.runtime_dir)
        if not os.path.exists(sock) and not os.path.exists(ptr):
            self.ui.daemon_telemetry = None
            return
        try:
            self.ui.daemon_telemetry = daemon_ipc.query_daemon_telemetry(
                runtime_dir=self.runtime_dir, timeout=0.15
            )
        except Exception:
            self.ui.daemon_telemetry = None

    def _release_live_for_deploy(self):
        """Release UDP 56700 ownership cleanly BEFORE a daemon/LaunchAgent spawns."""
        self.engine.set_live_mode(False)
        self._sync_live_owner_lock()

    def close_live_lock(self):
        self._live_lock.release()

    def _enter_raw(self):
        fd = sys.stdin.fileno()
        self._orig_termios = termios.tcgetattr(fd)
        mode = termios.tcgetattr(fd)
        mode[3] = mode[3] & ~(termios.ECHO | termios.ICANON | termios.ISIG)
        mode[6][termios.VMIN] = 1
        mode[6][termios.VTIME] = 0
        termios.tcsetattr(fd, termios.TCSANOW, mode)
        sys.stdout.write(f"{ESC}?1049h{ESC}?25l")
        sys.stdout.flush()
        self._in_alt_screen = True

    def _leave_raw(self):
        """Idempotently restore cursor, main screen buffer, SGR reset, and termios."""
        if self._in_alt_screen:
            self._in_alt_screen = False
            try:
                sys.stdout.write(f"{ESC}?25h{ESC}?1049l{RESET}")
                sys.stdout.flush()
            except OSError:
                pass
        if self._orig_termios is not None:
            saved_orig = self._orig_termios
            self._orig_termios = None
            try:
                termios.tcsetattr(sys.stdin.fileno(), termios.TCSANOW, saved_orig)
            except (termios.error, OSError, ValueError):
                pass

    def _read_cooked_line(self) -> Optional[str]:
        """Read one line without Python BufferedReader over-reading past '\\n' on TTY fds."""
        try:
            is_tty = bool(sys.stdin.isatty())
            fd = sys.stdin.fileno() if is_tty else -1
        except (AttributeError, OSError, ValueError):
            is_tty = False
            fd = -1

        if not is_tty or fd < 0:
            val = sys.stdin.readline()
            return val if val else None

        buf = bytearray()
        while not self._stop_requested:
            try:
                ch = os.read(fd, 1)
            except InterruptedError:
                if self._stop_requested:
                    return None
                continue
            if not ch:
                return buf.decode("utf-8", errors="replace") if buf else None
            if ch == b"\x03":
                return None
            buf.extend(ch)
            if ch in (b"\n", b"\r"):
                break
        return buf.decode("utf-8", errors="replace")

    def _prompt_line(self, prompt_label: str, default: str = "") -> Optional[str]:
        """Temporarily switch to cooked input on bottom row to read a user string."""
        fd = -1
        saved = None
        try:
            fd = sys.stdin.fileno()
            saved = termios.tcgetattr(fd)
        except (AttributeError, termios.error, OSError, ValueError):
            pass

        cols, rows = shutil.get_terminal_size((80, 24))
        try:
            if fd >= 0 and self._orig_termios is not None:
                try:
                    termios.tcsetattr(fd, termios.TCSANOW, self._orig_termios)
                except (termios.error, OSError, ValueError):
                    pass
            prompt_core = sanitize_display_text(prompt_label)
            def_txt = f" [{sanitize_display_text(default)}]" if default else ""
            prompt_full = visible_truncate(f"{prompt_core}{def_txt}", max(10, cols - 4))
            sys.stdout.write(
                f"{ESC}{rows};1H{ESC}K{ESC}?25h{FG_AMBER}{BOLD}{prompt_full}{RESET}: "
            )
            sys.stdout.flush()
            val = self._read_cooked_line()
            if self._stop_requested or val is None:
                return None
            val = val.strip()
            return val if val else default
        except (KeyboardInterrupt, EOFError, OSError):
            return None
        finally:
            if not self._stop_requested and fd >= 0 and saved is not None and self._orig_termios is not None:
                try:
                    termios.tcsetattr(fd, termios.TCSANOW, saved)
                except (termios.error, OSError, ValueError):
                    pass
                try:
                    sys.stdout.write(f"{ESC}?25l")
                    sys.stdout.flush()
                except OSError:
                    pass

    def _read_key(self, timeout: float = 0.065) -> Optional[str]:
        if self._pending_keys:
            return self._pending_keys.pop(0)

        fd = sys.stdin.fileno()
        deadline = time.monotonic() + max(0.0, float(timeout))
        while not self._stop_requested:
            now = time.monotonic()
            flushed = self._key_decoder.flush_timeouts(now)
            if flushed:
                self._pending_keys.extend(flushed)
                return self._pending_keys.pop(0)

            remaining = deadline - now
            if remaining <= 0.0 and not self._key_decoder.in_sequence:
                return None
            wait_s = min(max(0.005, remaining), 0.02) if self._key_decoder.in_sequence else max(0.0, remaining)
            try:
                rlist, _, _ = select.select([fd], [], [], wait_s)
            except InterruptedError:
                if self._stop_requested or self._resized:
                    return None
                continue
            except (OSError, ValueError):
                return "EOF"

            if not rlist:
                if self._key_decoder.in_sequence:
                    flushed = self._key_decoder.flush_timeouts(time.monotonic())
                    if flushed:
                        self._pending_keys.extend(flushed)
                        return self._pending_keys.pop(0)
                    if time.monotonic() >= deadline:
                        return None
                    continue
                return None

            try:
                chunk = os.read(fd, 1)
            except InterruptedError:
                if self._stop_requested:
                    return None
                continue
            except OSError:
                return "EOF"

            if not chunk:
                return "EOF"

            decoded = self._key_decoder.feed(chunk, now=time.monotonic())
            if decoded:
                self._pending_keys.extend(decoded)
                return self._pending_keys.pop(0)
            deadline = max(deadline, time.monotonic() + self._key_decoder.esc_timeout)
        return None

    def _trigger_async_discover(self):
        if self.engine.live:
            self.engine.request_refresh()
            self.ui.notice = "Scanning LAN fixtures in background..."
            return

        def _bg_probe():
            try:
                found = self.engine.discover_fixtures()
                self.ui.notice = f"Rediscovered {len(found)} live fixture(s)."
            except Exception as exc:
                self.ui.notice = f"Discovery error: {sanitize_display_text(exc)}"

        self.ui.notice = "Scanning LAN fixtures in background..."
        threading.Thread(target=_bg_probe, name="lifx-tui-discover", daemon=True).start()

    def _wizard_save_custom(self):
        snap = self.engine.get_snapshot(include_frames=False)
        name = self._prompt_line("Save custom preset name")
        if not name:
            self.ui.notice = "Save cancelled."
            return
        try:
            clean_name = validate_identifier(name, kind="preset")
            if clean_name in BUILTIN_PRESETS:
                raise ValueError(f"'{clean_name}' is a built-in preset name; choose a unique custom name")
        except ValueError as exc:
            self.ui.notice = f"Save failed: {exc}"
            return
        desc = self._prompt_line("Short description", default=f"Tuned {snap['preset']}")
        if desc is None:
            self.ui.notice = "Save cancelled."
            return
        try:
            save_custom_preset(
                name=clean_name,
                base=snap["base"],
                variant=snap["variant"],
                modifiers=ModifierSpec.from_dict(snap["modifiers"]),
                description=desc,
            )
            self.ui.notice = f"Saved custom preset '{clean_name}' -> config/custom_presets.json"
        except (ValueError, ConfigLoadError, OSError) as exc:
            self.ui.notice = f"Save failed: {exc}"

    def _wizard_add_cue(self):
        snap = self.engine.get_snapshot(include_frames=False)
        playlists = load_playlists(emit_stderr=False)
        existing = ", ".join(sorted(playlists.keys())) or "none"
        pname = self._prompt_line(f"Target playlist (existing: {existing})", default="custom_show")
        if not pname:
            self.ui.notice = "Cue builder cancelled."
            return
        if pname not in playlists:
            try:
                pname = validate_identifier(pname, kind="playlist")
            except ValueError as exc:
                self.ui.notice = f"Invalid playlist name: {exc}"
                return

        hold_s = self._prompt_line("Cue hold duration seconds", default="60")
        if hold_s is None:
            self.ui.notice = "Cue builder cancelled."
            return
        fade_s = self._prompt_line("Crossfade transition seconds", default=f"{self.ui.fade_sec:.0f}")
        if fade_s is None:
            self.ui.notice = "Cue builder cancelled."
            return
        try:
            dur = float(hold_s or 60)
            xf = float(fade_s or 6)
            if not math.isfinite(dur) or dur <= 0.0:
                raise ValueError("Cue hold duration must be a finite number > 0")
            if not math.isfinite(xf) or xf < 0.0:
                raise ValueError("Crossfade transition must be a finite number >= 0")
            dur = max(5.0, dur)
            xf = max(0.0, min(30.0, xf))
        except ValueError as exc:
            self.ui.notice = f"Invalid cue timing: {exc}"
            return

        cue = {
            "preset": snap["preset"],
            "duration_sec": dur,
            "transition_sec": xf,
            "modifiers": snap["modifiers"],
        }
        if snap["variant"]:
            cue["variant"] = snap["variant"]

        try:
            if pname in playlists:
                pl = playlists[pname]
                cues = list(pl.get("cues", [])) + [cue]
                save_playlist(pname, pl.get("description", ""), cues, loop=bool(pl.get("loop", True)))
                self.ui.notice = f"Appended cue #{len(cues)} ({snap['preset']}) to playlist '{pname}'"
            else:
                desc = self._prompt_line("New playlist description", default="Custom orchestrated show")
                if desc is None:
                    self.ui.notice = "Cue builder cancelled."
                    return
                save_playlist(pname, desc, [cue], loop=True)
                self.ui.notice = f"Created playlist '{pname}' with 1st cue ({snap['preset']})"
        except (ValueError, ConfigLoadError, OSError) as exc:
            self.ui.notice = f"Playlist save failed: {exc}"

    def _wizard_delete_selected(self):
        items = self.ui.catalog_items()
        if not items or self.ui.cursor >= len(items):
            return
        item = items[self.ui.cursor]
        if item["kind"] == "builtin":
            self.ui.notice = "Built-in presets cannot be deleted (save a custom variation with [w])."
            return
        confirm = self._prompt_line(f"Delete {item['kind']} '{item['name']}'? (yes/no)", default="no")
        if confirm and confirm.lower() in ("y", "yes"):
            try:
                if item["kind"] == "custom":
                    delete_custom_preset(item["name"])
                else:
                    delete_playlist(item["name"])
                self.ui.clamp_cursor()
                self.ui.notice = f"Deleted {item['kind']} '{item['name']}'"
            except (ValueError, ConfigLoadError, OSError) as exc:
                self.ui.notice = f"Delete failed: {exc}"
        else:
            self.ui.notice = "Delete cancelled."

    def _wizard_deploy(self):
        snap = self.engine.get_snapshot(include_frames=False)
        mode = "playlist" if snap["playlist"] else "preset"
        target_name = snap["playlist"] if snap["playlist"] else snap["preset"]
        choice = self._prompt_line(
            "Deploy [1:Takeover Live | 2:Daemon | 3:LaunchAgent | 4:Stop External | 5:Preview]",
            default="1",
        )
        if not choice:
            return
        try:
            if choice == "1":
                stopped = deploy.stop_conflicting_streamers(
                    exclude_pid=os.getpid(), unload_agents=True, runtime_dir=self.runtime_dir
                )
                self.ui.external_streamers = []
                self.ui.daemon_telemetry = None
                self._live_lock.set_live(True)
                ok, msg = self.engine.set_live_mode(True, allow_wait=True)
                if not ok:
                    self._live_lock.set_live(False)
                extra = f" ({'; '.join(stopped)})" if stopped else ""
                self.ui.notice = f"{msg}{extra}" if ok else f"Live takeover error: {msg}"
            elif choice == "2":
                self._release_live_for_deploy()
                ok, msg, _pid = deploy.deploy_background_daemon(
                    mode=mode,
                    target_name=target_name,
                    variant=snap["variant"],
                    modifiers=snap["modifiers"],
                    fps=snap["fps"],
                    exclude_pid=os.getpid(),
                    runtime_dir=self.runtime_dir,
                )
                self.ui.external_streamers = deploy.scan_running_streamers(
                    exclude_pid=os.getpid(), runtime_dir=self.runtime_dir
                )
                self._refresh_daemon_telemetry(force=True)
                self.ui.notice = msg if ok else f"Deploy failed: {msg}"
            elif choice == "3":
                self._release_live_for_deploy()
                ok, msg = deploy.install_launchagent(
                    mode=mode,
                    target_name=target_name,
                    variant=snap["variant"],
                    modifiers=snap["modifiers"],
                    fps=snap["fps"],
                    dry_run=False,
                    exclude_pid=os.getpid(),
                    runtime_dir=self.runtime_dir,
                )
                self.ui.external_streamers = deploy.scan_running_streamers(
                    exclude_pid=os.getpid(), runtime_dir=self.runtime_dir
                )
                self._refresh_daemon_telemetry(force=True)
                self.ui.notice = msg if ok else f"LaunchAgent failed: {msg}"
            elif choice == "4":
                self._release_live_for_deploy()
                actions = deploy.stop_conflicting_streamers(
                    exclude_pid=os.getpid(), unload_agents=True, runtime_dir=self.runtime_dir
                )
                self.ui.external_streamers = []
                self.ui.daemon_telemetry = None
                self.ui.notice = "; ".join(actions) if actions else "No external streamers or LaunchAgents running."
            elif choice == "5":
                self._release_live_for_deploy()
                self._refresh_daemon_telemetry(force=True)
                self.ui.notice = "Switched to safe virtual preview mode (zero UDP packets)."
            else:
                self.ui.notice = f"Unknown deploy option '{choice}' (choose 1–5)."
        except Exception as exc:
            self.ui.notice = f"Deploy error: {exc}"

    def _launch_wizard(self, track: Optional[str] = None):
        """Temporarily exit raw alternate-screen TUI, run guided wizard, and load result smoothly."""
        from cli import wizard as wizard_mod

        was_raw = self._orig_termios is not None
        if was_raw:
            self._leave_raw()
        result = None
        wizard_err = None
        cancelled = False
        try:
            result = wizard_mod.run_wizard(
                track=track,
                skip_lan_probe=not self.engine.live,
                before_deploy=self._release_live_for_deploy,
                runtime_dir=self.runtime_dir,
            )
        except KeyboardInterrupt:
            cancelled = True
        except Exception as exc:
            wizard_err = exc
        finally:
            if was_raw and not self._stop_requested:
                self._enter_raw()
                self._resized = True

        self.ui.external_streamers = deploy.scan_running_streamers(
            exclude_pid=os.getpid(), runtime_dir=self.runtime_dir
        )
        self._refresh_daemon_telemetry(force=True)

        if cancelled:
            self._sync_live_owner_lock()
            self.ui.notice = "Wizard cancelled."
            return

        if wizard_err is not None:
            self._sync_live_owner_lock()
            self.ui.notice = f"Wizard error: {wizard_err}"
            return

        if not result:
            self._sync_live_owner_lock()
            self.ui.notice = "Returned from wizard."
            return

        if result.get("stopped_all"):
            self._release_live_for_deploy()
            self.ui.daemon_telemetry = None
            self.ui.notice = "Stopped all streamers — TUI in safe preview mode."
            return

        deployed = result.get("deployed")
        deploy_failed = result.get("deploy_ok") is False
        if deployed:
            self._release_live_for_deploy()

        try:
            if result.get("kind") == "playlist" and result.get("playlist"):
                self.engine.start_playlist(result["playlist"], emit_stderr=False)
                self.ui.tab = "playlists"
                if deploy_failed:
                    self.ui.notice = f"Deploy failed: {result.get('deploy_msg') or 'unknown error'}"
                elif deployed:
                    self.ui.notice = f"Deployed {deployed} for playlist '{result['playlist']}' — TUI in safe preview mode"
                else:
                    self.ui.notice = f"Wizard loaded playlist '{result['playlist']}'"
            elif result.get("kind") == "preset" and result.get("preset"):
                mods = result.get("modifiers")
                self.engine.load_preset(
                    result["preset"],
                    variant=result.get("variant"),
                    modifiers=mods if isinstance(mods, ModifierSpec) else None,
                    transition_sec=self.ui.fade_sec,
                    emit_stderr=False,
                )
                self.ui.tab = "presets"
                if deploy_failed:
                    self.ui.notice = f"Deploy failed: {result.get('deploy_msg') or 'unknown error'}"
                elif deployed:
                    self.ui.notice = f"Deployed {deployed} for '{result['preset']}' — TUI in safe preview mode"
                else:
                    self.ui.notice = f"Wizard applied '{result['preset']}' ({self.ui.fade_sec:.1f}s xfade)"
            elif deploy_failed:
                self.ui.notice = f"Deploy failed: {result.get('deploy_msg') or 'unknown error'}"
            elif deployed:
                self.ui.notice = f"Deployed {deployed} — TUI in safe preview mode"
        except Exception as exc:
            self.ui.notice = f"Wizard apply error: {exc}"
        self._sync_live_owner_lock()

    def _parse_finite_arg(self, name: str, raw: str) -> float:
        val = float(raw)
        if not math.isfinite(val):
            raise ValueError(f"'{name}' must be a finite number (got {raw!r})")
        return val

    def _run_command_bar(self, raw_override: Optional[str] = None):
        raw = raw_override if raw_override is not None else self._prompt_line(":")
        if not raw:
            return
        parts = raw.split()
        if not parts:
            return
        cmd = parts[0].lower()
        arg = parts[1] if len(parts) > 1 else None
        if arg is None and cmd in _CMD_USAGE:
            self.ui.notice = _CMD_USAGE[cmd]
            return
        try:
            if cmd in ("play", "load") and arg:
                self.engine.load_preset(arg, transition_sec=self.ui.fade_sec, emit_stderr=False)
                self.ui.notice = f"Crossfading to '{arg}'"
            elif cmd in ("playlist", "orch", "orchestrate") and arg:
                self.engine.start_playlist(arg, emit_stderr=False)
                self.ui.notice = f"Started orchestration '{arg}'"
            elif cmd == "variant" and arg:
                self.engine.set_variant(arg, transition_sec=min(self.ui.fade_sec, 3.0), emit_stderr=False)
                self.ui.notice = self.engine.get_snapshot(include_frames=False).get("status_msg") or f"Variant -> {arg}"
            elif cmd in ("bri", "brightness") and arg:
                v = self._parse_finite_arg("brightness", arg)
                self.engine.update_modifiers(brightness=v)
                self.ui.notice = f"Brightness -> {clamp(v, 0.15, 2.0):.2f}x"
            elif cmd in ("spd", "speed") and arg:
                v = self._parse_finite_arg("speed", arg)
                self.engine.update_modifiers(speed=v)
                self.ui.notice = f"Speed -> {clamp(v, 0.20, 3.0):.2f}x"
            elif cmd in ("hue", "hue_shift") and arg:
                v = self._parse_finite_arg("hue_shift", arg)
                self.engine.update_modifiers(hue_shift=v)
                self.ui.notice = f"Hue shift -> {v:+.0f}°"
            elif cmd in ("sat", "sat_scale") and arg:
                v = self._parse_finite_arg("sat_scale", arg)
                self.engine.update_modifiers(sat_scale=v)
                self.ui.notice = f"Saturation -> {clamp(v, 0.0, 1.5):.2f}x"
            elif cmd in ("kelvin", "temp") and arg:
                v = self._parse_finite_arg("kelvin_offset", arg)
                self.engine.update_modifiers(kelvin_offset=v)
                self.ui.notice = f"Kelvin offset -> {clamp(v, -1500.0, 2000.0):+.0f}K"
            elif cmd == "fade" and arg:
                v = self._parse_finite_arg("fade", arg)
                self.ui.fade_sec = clamp(v, 0.5, 15.0)
                self.ui.notice = f"Crossfade -> {self.ui.fade_sec:.1f}s"
            elif cmd == "save" and arg:
                snap = self.engine.get_snapshot(include_frames=False)
                clean_name = validate_identifier(arg, kind="preset")
                save_custom_preset(clean_name, snap["base"], snap["variant"], ModifierSpec.from_dict(snap["modifiers"]))
                self.ui.notice = f"Saved custom preset '{clean_name}'"
            elif cmd == "wizard":
                trk = arg if arg in ("mood", "fx", "show", "deploy") else None
                self._launch_wizard(track=trk)
            elif cmd == "discover":
                self._trigger_async_discover()
            elif cmd == "reset":
                self.engine.reset_modifiers()
                self.ui.notice = "Reset all live modifiers to defaults"
            else:
                self.ui.notice = (
                    f"Unknown command '{sanitize_display_text(raw)}'. "
                    f"Try: play <p>, playlist <pl>, bri <n>, speed <n>, hue <deg>, fade <s>, save <name>, reset"
                )
        except Exception as exc:
            self.ui.notice = f"Command error: {exc}"

    def handle_key(self, key: str, snap: Optional[dict] = None) -> bool:
        """Dispatch a single decoded hotkey safely. Returns False on quit, True otherwise."""
        if not key or key in ("IGNORE", "ESC", "DELETE", "INSERT", "LEFT", "RIGHT"):
            return True
        if key in ("q", "\x03", "EOF"):
            return False

        if snap is None:
            snap = self.engine.get_snapshot(include_frames=False)

        try:
            if key in ("\t", "BACKTAB"):
                self.ui.tab = "playlists" if self.ui.tab == "presets" else "presets"
                self.ui.cursor = 0
            elif key == "UP":
                self.ui.cursor = max(0, self.ui.cursor - 1)
            elif key == "DOWN":
                items = self.ui.catalog_items()
                self.ui.cursor = min(max(0, len(items) - 1), self.ui.cursor + 1)
            elif key == "HOME":
                self.ui.cursor = 0
            elif key == "END":
                items = self.ui.catalog_items()
                self.ui.cursor = max(0, len(items) - 1)
            elif key == "PGUP":
                step = max(1, self.ui.last_page_size - 1)
                self.ui.cursor = max(0, self.ui.cursor - step)
            elif key == "PGDN":
                items = self.ui.catalog_items()
                step = max(1, self.ui.last_page_size - 1)
                self.ui.cursor = min(max(0, len(items) - 1), self.ui.cursor + step)
            elif key in ("\r", "\n"):
                items = self.ui.catalog_items()
                if items and self.ui.cursor < len(items):
                    item = items[self.ui.cursor]
                    if item["kind"] == "playlist":
                        self.engine.start_playlist(item["name"], emit_stderr=False)
                        self.ui.notice = f"Orchestrating '{item['name']}'"
                    else:
                        self.engine.load_preset(item["name"], transition_sec=self.ui.fade_sec, emit_stderr=False)
                        self.ui.notice = f"Crossfading -> {item['name']} ({self.ui.fade_sec:.1f}s)"
            elif key in "123456789":
                keys = list(BUILTIN_PRESETS.keys())
                idx = int(key) - 1
                if idx < len(keys):
                    self.engine.load_preset(keys[idx], transition_sec=self.ui.fade_sec, emit_stderr=False)
                    self.ui.tab = "presets"
                    self.ui.cursor = idx
                    self.ui.notice = f"Crossfading -> {keys[idx]} ({self.ui.fade_sec:.1f}s)"
            elif key == "b":
                self.engine.adjust_modifier("brightness", -0.05)
            elif key == "B":
                self.engine.adjust_modifier("brightness", +0.05)
            elif key == "s":
                self.engine.adjust_modifier("speed", -0.10)
            elif key == "S":
                self.engine.adjust_modifier("speed", +0.10)
            elif key == "h":
                self.engine.adjust_modifier("hue_shift", -10.0)
            elif key == "H":
                self.engine.adjust_modifier("hue_shift", +10.0)
            elif key == "c":
                self.engine.adjust_modifier("sat_scale", -0.08)
            elif key == "C":
                self.engine.adjust_modifier("sat_scale", +0.08)
            elif key == "k":
                self.engine.adjust_modifier("kelvin_offset", -150.0)
            elif key == "K":
                self.engine.adjust_modifier("kelvin_offset", +150.0)
            elif key == "[":
                self.ui.fade_sec = clamp(self.ui.fade_sec - 0.5, 0.5, 15.0)
            elif key == "]":
                self.ui.fade_sec = clamp(self.ui.fade_sec + 0.5, 0.5, 15.0)
            elif key == "v":
                nv = self.engine.cycle_variant(transition_sec=min(self.ui.fade_sec, 3.0), emit_stderr=False)
                if nv:
                    st = self.engine.get_snapshot(include_frames=False).get("status_msg") or ""
                    self.ui.notice = st if "detached" in st else f"Variant -> {nv}"
                else:
                    self.ui.notice = "Active preset has no sub-variants."
            elif key == "f":
                cur = snap["modifiers"]["flip_vertical"]
                self.engine.update_modifiers(flip_vertical=not cur)
                self.ui.notice = f"Vertical Top/Bottom flip -> {'ON' if not cur else 'OFF'}"
            elif key == "m":
                cur = snap["modifiers"]["mirror_horizontal"]
                self.engine.update_modifiers(mirror_horizontal=not cur)
                self.ui.notice = f"Horizontal mirror -> {'ON' if not cur else 'OFF'}"
            elif key == "0":
                self.engine.reset_modifiers()
                self.ui.notice = "Reset modifiers to defaults."
            elif key == " ":
                self.engine.toggle_pause()
            elif key in ("n", "N"):
                if not snap.get("playlist"):
                    self.ui.notice = "No active playlist — press Tab and Enter to start an orchestration."
                else:
                    skipped = (
                        self.engine.next_cue(emit_stderr=False, skip_broken=True)
                        if key == "n"
                        else self.engine.prev_cue(emit_stderr=False, skip_broken=True)
                    )
                    if skipped:
                        self.ui.notice = f"Skipped {len(skipped)} broken cue(s) (Error: {sanitize_display_text(skipped[0])})"
            elif key == "r":
                self._trigger_async_discover()
            elif key == "w":
                self._wizard_save_custom()
            elif key == "W":
                self._launch_wizard()
            elif key == "e":
                self._wizard_add_cue()
            elif key == "x":
                self._wizard_delete_selected()
            elif key == "d":
                self._wizard_deploy()
            elif key == ":":
                self._run_command_bar()
            elif key == "?":
                self.ui.show_help = not self.ui.show_help
        except Exception as exc:
            self.ui.notice = f"Error: {sanitize_display_text(exc)}"
        return True

    def run(self):
        self._stop_requested = False
        self._resized = False
        prev_sigterm = None
        prev_sigwinch = None
        installed_sigterm = False
        installed_sigwinch = False

        if threading.current_thread() is threading.main_thread():
            def _on_sigterm(_signum, _frame):
                self._stop_requested = True
                if self._in_run_loop:
                    raise _TUITerminate()

            def _on_sigwinch(_signum, _frame):
                self._resized = True

            prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)
            installed_sigterm = True
            if hasattr(signal, "SIGWINCH"):
                prev_sigwinch = signal.signal(signal.SIGWINCH, _on_sigwinch)
                installed_sigwinch = True

        self.engine.start()
        self._sync_live_owner_lock()
        self._enter_raw()
        last_size = (0, 0)
        try:
            self._in_run_loop = True
            while not self._stop_requested:
                cols, rows = shutil.get_terminal_size((80, 24))
                if not self.engine.live:
                    self._refresh_daemon_telemetry(force=False)
                snap = self.engine.get_snapshot()
                frame = render_dashboard_frame(snap, self.ui, cols, rows)

                clear_prefix = f"{ESC}2J{ESC}H" if (self._resized or (cols, rows) != last_size) else f"{ESC}H"
                self._resized = False
                last_size = (cols, rows)

                sys.stdout.write(f"{clear_prefix}{frame}{ESC}J")
                sys.stdout.flush()

                key = self._read_key(timeout=0.065)
                if self._stop_requested:
                    break
                if not key:
                    continue

                if not self.handle_key(key, snap):
                    break
        except (KeyboardInterrupt, _TUITerminate):
            pass
        finally:
            self._in_run_loop = False
            self._leave_raw()
            try:
                self.engine.stop()
            finally:
                self._live_lock.release()
                if installed_sigterm:
                    signal.signal(signal.SIGTERM, prev_sigterm)
                if installed_sigwinch and hasattr(signal, "SIGWINCH"):
                    signal.signal(signal.SIGWINCH, prev_sigwinch)
