"""
24-bit TrueColor Live Interactive TUI for LIFX Lighting Studio.

Features:
  - Real-time 24-zone TrueColor tube monitors for Top and Bottom fixtures
  - Instant hot-key modification of brightness, speed, hue, saturation, Kelvin, flip, mirror
  - Seamless C2 RGB+Kelvin cross-dissolves when switching presets or stepping cues
  - Built-in Preset Saver [w], Playlist Cue Builder [e], Deployment Center [d], and :Command Bar
  - Safe non-destructive startup when an external streamer is already running
"""

import math
import os
import select
import shutil
import sys
import termios
import time
import tty
from typing import List, Optional, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from cli import deploy
from lib.fx_registry import (
    BUILTIN_PRESETS,
    ModifierSpec,
    OrchestratorEngine,
    delete_custom_preset,
    delete_playlist,
    load_custom_presets,
    load_playlists,
    save_custom_preset,
    save_playlist,
)
from lib.lan_engine import clamp, hsb_to_rgb

# ANSI helpers
ESC = "\x1b["
RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
FG_WHITE = "\x1b[38;2;242;244;248m"
FG_MUTED = "\x1b[38;2;148;163;184m"
FG_AMBER = "\x1b[38;2;245;180;98m"
FG_CYAN = "\x1b[38;2;115;215;250m"
FG_GREEN = "\x1b[38;2;110;231;160m"
FG_ROSE = "\x1b[38;2;251;113;133m"
BG_SEL = "\x1b[48;2;36;44;60m"


def _kelvin_tint_rgb(kelvin: float) -> Tuple[float, float, float]:
    t = clamp((kelvin - 1700.0) / (6000.0 - 1700.0))
    return (1.0 - 0.14 * t, 0.72 + 0.24 * t, 0.44 + 0.56 * t)


def hsbk_to_ansi_rgb(h: float, s: float, b: float, k: float) -> Tuple[int, int, int]:
    """Map physical fixture HSBK to vivid terminal 24-bit RGB."""
    v = clamp((max(0.0, b) ** 0.70) * 1.38, 0.08, 1.0)
    cr, cg, cb = hsb_to_rgb(h, s, 1.0)
    kr, kg, kb = _kelvin_tint_rgb(k)
    mix_k = clamp(1.0 - s * 1.15, 0.0, 1.0)
    r = int(round(clamp((cr * (1.0 - mix_k) + kr * mix_k) * v) * 255))
    g = int(round(clamp((cg * (1.0 - mix_k) + kg * mix_k) * v) * 255))
    bl = int(round(clamp((cb * (1.0 - mix_k) + kb * mix_k) * v) * 255))
    return r, g, bl


def render_tube_bar(zones: List[Tuple[float, float, float, float]], cells_per_zone: int = 2) -> str:
    if not zones:
        return f"{DIM}(no frames yet){RESET}"
    glyph = "█" * max(1, cells_per_zone)
    parts = []
    for h, s, b, k in zones:
        r, g, bl = hsbk_to_ansi_rgb(h, s, b, k)
        parts.append(f"\x1b[38;2;{r};{g};{bl}m{glyph}")
    return "".join(parts) + RESET


def render_slider(val: float, lo: float, hi: float, width: int = 16) -> str:
    frac = clamp((val - lo) / max(1e-6, hi - lo))
    pos = int(round(frac * (width - 1)))
    chars = []
    for i in range(width):
        if i == pos:
            chars.append(f"{FG_AMBER}●{RESET}")
        elif i < pos:
            chars.append(f"{FG_CYAN}━{RESET}")
        else:
            chars.append(f"{DIM}─{RESET}")
    return "".join(chars)


def _visible_pad(text: str, width: int) -> str:
    """Right-pad ANSI string to exact visible column width."""
    vis = 0
    in_esc = False
    for ch in text:
        if ch == "\x1b":
            in_esc = True
        elif in_esc:
            if ch == "m":
                in_esc = False
        else:
            vis += 1
    if vis >= width:
        return text
    return text + (" " * (width - vis))


class StudioUIState:
    def __init__(self):
        self.tab = "presets"  # "presets" | "playlists"
        self.cursor = 0
        self.fade_sec = 4.0
        self.show_help = False
        self.notice = ""
        self.external_streamers: List[dict] = []

    def catalog_items(self) -> List[dict]:
        if self.tab == "presets":
            items = []
            for idx, (key, meta) in enumerate(BUILTIN_PRESETS.items(), start=1):
                items.append({
                    "kind": "builtin",
                    "hotkey": str(idx),
                    "name": key,
                    "title": meta["title"],
                    "tag": meta["category"],
                })
            for name, entry in sorted(load_custom_presets().items()):
                items.append({
                    "kind": "custom",
                    "hotkey": "★",
                    "name": name,
                    "title": name,
                    "tag": f"custom/{entry['base']}",
                })
            return items

        items = []
        for name, pl in sorted(load_playlists().items()):
            items.append({
                "kind": "playlist",
                "hotkey": "♫",
                "name": name,
                "title": name,
                "tag": f"{len(pl.get('cues', []))} cues" + (" · loop" if pl.get("loop", True) else ""),
                "description": pl.get("description", ""),
                "cues": pl.get("cues", []),
            })
        return items

    def clamp_cursor(self):
        items = self.catalog_items()
        if not items:
            self.cursor = 0
        else:
            self.cursor = max(0, min(self.cursor, len(items) - 1))


def render_dashboard_frame(snap: dict, ui: StudioUIState, cols: int, rows: int) -> str:
    """Render full TrueColor ANSI dashboard frame string (pure, testable)."""
    width = max(72, min(cols, 132))
    rule = f"{DIM}{'─' * width}{RESET}"
    lines: List[str] = []

    # 1. Header Bar
    if snap["paused"]:
        badge = f"{FG_AMBER}{BOLD}⏸ PAUSED{RESET}"
    elif snap["live"]:
        badge = f"{FG_GREEN}{BOLD}● LIVE {snap['fps']:.0f}Hz{RESET}"
    else:
        badge = f"{FG_CYAN}{BOLD}◎ PREVIEW (DRY-RUN){RESET}"

    active_txt = f"{BOLD}{FG_WHITE}{snap['preset']}{RESET}"
    if snap["variant"]:
        active_txt += f" {FG_AMBER}[{snap['variant']}]{RESET}"
    if snap["xfading"]:
        pct = int(round(snap["xfade_progress"] * 100))
        active_txt += f" {FG_CYAN}↝ xfade {pct}%{RESET}"

    lines.append(f"{BOLD}{FG_AMBER}LIFX LIGHTING STUDIO{RESET}  {badge}  {DIM}│{RESET}  {active_txt}")

    if ui.external_streamers and not snap["live"]:
        pids = ", ".join(str(p["pid"]) for p in ui.external_streamers[:3])
        lines.append(
            f"{FG_AMBER}! External LIFX streamer active (PID {pids}) — safe preview mode. Press [d] -> 1 to take over live LAN.{RESET}"
        )
    else:
        fx_summary = ", ".join(
            f"{f['label']} ({f['role']} @ {f['ip']})" for f in snap["fixtures"]
        )
        lines.append(f"{FG_MUTED}Fixtures: {fx_summary}  ·  {snap['status_msg']}{RESET}")

    lines.append(rule)

    # 2. Live Dual-Tube 24-Zone TrueColor Monitor
    cells = 2 if width >= 82 else 1
    ordered_fx = sorted(snap["fixtures"], key=lambda f: 0 if f["role"] == "top" else 1)
    for f in ordered_fx:
        zones = snap["frames"].get(f["serial"], [])
        bar = render_tube_bar(zones, cells_per_zone=cells)
        if zones:
            avg_b = int(round((sum(z[2] for z in zones) / len(zones)) * 100))
            avg_k = int(round(sum(z[3] for z in zones) / len(zones)))
            stat = f"{FG_MUTED}{avg_b:2d}% · {avg_k:4d}K{RESET}"
        else:
            stat = f"{DIM}--{RESET}"
        lbl = "TOP" if f["role"] == "top" else ("BOT" if f["role"] == "bottom" else "FX ")
        lines.append(f"  {BOLD}{FG_WHITE}{lbl}{RESET} {bar}  {stat}")

    # Playlist progress bar if orchestrating
    if snap["playlist"]:
        rem = max(0, int(round(snap["cue_duration"] - snap["cue_elapsed"])))
        frac = clamp(snap["cue_elapsed"] / max(1.0, snap["cue_duration"]))
        pbar_w = min(28, max(12, width - 56))
        filled = int(round(frac * pbar_w))
        pbar = f"{FG_AMBER}{'━' * filled}{DIM}{'─' * (pbar_w - filled)}{RESET}"
        lines.append(
            f"  {FG_CYAN}♫ {snap['playlist']}{RESET}  Cue {snap['cue_index'] + 1}/{snap['cue_total']}  "
            f"[{pbar}]  {FG_MUTED}{rem:3d}s left  ([n] next · [N] prev){RESET}"
        )

    lines.append(rule)

    # 3. Two-Column Body: Catalog (Left) + Live Modifiers / Cue Inspector (Right)
    ui.clamp_cursor()
    items = ui.catalog_items()
    left_w = max(36, int(width * 0.48))
    right_w = width - left_w - 3

    tab_p = f"{BOLD}{FG_AMBER}[1] Presets{RESET}" if ui.tab == "presets" else f"{DIM}Presets{RESET}"
    tab_o = f"{BOLD}{FG_AMBER}[2] Orchestrations{RESET}" if ui.tab == "playlists" else f"{DIM}Orchestrations{RESET}"
    left_lines = [f"{tab_p}  {DIM}/{RESET}  {tab_o}  {DIM}(Tab){RESET}"]

    max_list_rows = max(8, min(14, rows - 16))
    scroll = max(0, ui.cursor - max_list_rows + 3)
    for idx, item in enumerate(items[scroll : scroll + max_list_rows], start=scroll):
        selected = idx == ui.cursor
        is_active = (
            (ui.tab == "presets" and snap["preset"] == item["name"] and not snap["playlist"])
            or (ui.tab == "playlists" and snap["playlist"] == item["name"])
        )
        ptr = f"{FG_AMBER}▸{RESET}" if selected else " "
        dot = f"{FG_GREEN}●{RESET}" if is_active else " "
        hk = f"{FG_CYAN}{item['hotkey']}{RESET}"
        name_s = f"{BOLD}{FG_WHITE}{item['name']}{RESET}" if selected else f"{FG_WHITE}{item['name']}{RESET}"
        tag_s = f"{DIM}{item['tag']}{RESET}"
        row_s = f"{ptr}{dot} {hk} {name_s}  {tag_s}"
        if selected:
            row_s = f"{BG_SEL}{_visible_pad(row_s, left_w)}{RESET}"
        left_lines.append(row_s)

    if not items:
        left_lines.append(f"  {DIM}(empty — press [e] to create){RESET}")

    # Right panel: Live Modifiers + Playlist Cue Preview
    m = snap["modifiers"]
    right_lines = [f"{BOLD}{FG_WHITE}Live Modifiers{RESET}  {DIM}(zero-restart hot tuning){RESET}"]
    right_lines.append(f"  Brightness  {render_slider(m['brightness'], 0.15, 2.0)}  {FG_WHITE}{m['brightness']:4.2f}x{RESET} {DIM}[b/B]{RESET}")
    right_lines.append(f"  Speed       {render_slider(m['speed'], 0.20, 3.0)}  {FG_WHITE}{m['speed']:4.2f}x{RESET} {DIM}[s/S]{RESET}")
    right_lines.append(f"  Hue Shift   {render_slider(m['hue_shift'], -180.0, 180.0)}  {FG_WHITE}{m['hue_shift']:+5.0f}°{RESET} {DIM}[h/H]{RESET}")
    right_lines.append(f"  Saturation  {render_slider(m['sat_scale'], 0.0, 1.5)}  {FG_WHITE}{m['sat_scale']:4.2f}x{RESET} {DIM}[c/C]{RESET}")
    right_lines.append(f"  Kelvin Off  {render_slider(m['kelvin_offset'], -1500.0, 2000.0)}  {FG_WHITE}{m['kelvin_offset']:+5.0f}K{RESET} {DIM}[k/K]{RESET}")
    right_lines.append(f"  Crossfade   {render_slider(ui.fade_sec, 0.5, 15.0)}  {FG_WHITE}{ui.fade_sec:4.1f}s{RESET} {DIM}[[/]]{RESET}")

    flip_tag = f"{FG_GREEN}ON{RESET}" if m["flip_vertical"] else f"{DIM}off{RESET}"
    mir_tag = f"{FG_GREEN}ON{RESET}" if m["mirror_horizontal"] else f"{DIM}off{RESET}"
    var_tag = f"{FG_AMBER}{snap['variant']}{RESET}" if snap["variant"] else f"{DIM}n/a{RESET}"
    right_lines.append(f"  Variant: {var_tag} {DIM}[v]{RESET}  Flip: {flip_tag} {DIM}[f]{RESET}  Mirror: {mir_tag} {DIM}[m]{RESET}")

    # Show highlighted playlist cues on the right when in playlists tab
    if ui.tab == "playlists" and items and ui.cursor < len(items):
        pl_item = items[ui.cursor]
        right_lines.append("")
        right_lines.append(f"{BOLD}{FG_CYAN}Cues in '{pl_item['name']}':{RESET}")
        for ci, cue in enumerate(pl_item.get("cues", [])[:5], start=1):
            v_s = f"[{cue['variant']}]" if cue.get("variant") else ""
            right_lines.append(
                f"  {DIM}{ci}.{RESET} {cue['preset']}{v_s}  {FG_MUTED}{cue.get('duration_sec', 60)}s / xfade {cue.get('transition_sec', 6)}s{RESET}"
            )
    elif ui.show_help:
        right_lines.append("")
        right_lines.append(f"{BOLD}{FG_AMBER}Actions:{RESET} [w] Save custom  [e] Add cue  [x] Delete  [d] Deploy  [:] Cmd")

    body_rows = max(len(left_lines), len(right_lines))
    for i in range(body_rows):
        l_txt = left_lines[i] if i < len(left_lines) else ""
        r_txt = right_lines[i] if i < len(right_lines) else ""
        lines.append(f"{_visible_pad(l_txt, left_w)} {DIM}│{RESET} {r_txt}")

    lines.append(rule)
    if ui.notice:
        lines.append(f"{FG_AMBER}› {ui.notice}{RESET}")
    lines.append(
        f"{DIM}↑↓ Nav  ⏎ Crossfade  1-9 Jump  Tab View  b/B s/S h/H c/C k/K Tune  "
        f"v Var  f Flip  m Mir  0 Reset  Space Pause  w Save  W Wizard  e Cue  d Deploy  : Cmd  q Quit{RESET}"
    )

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Interactive Terminal Controller (Raw Hotkeys + Cooked Modal Wizards)
# ---------------------------------------------------------------------------


class InteractiveStudioTUI:
    def __init__(
        self,
        engine: OrchestratorEngine,
        external_streamers: Optional[List[dict]] = None,
        runtime_dir: Optional[str] = None,
    ):
        self.engine = engine
        self.runtime_dir = runtime_dir
        self.ui = StudioUIState()
        self.ui.external_streamers = external_streamers or []
        self._orig_termios = None
        self._live_lock = deploy.LiveOwnerLock(kind="studio-tui", runtime_dir=runtime_dir)

    def _sync_live_owner_lock(self):
        try:
            self._live_lock.set_live(bool(self.engine.live))
        except OSError:
            pass

    def _release_live_for_deploy(self):
        """Release UDP 56700 ownership cleanly BEFORE a daemon/LaunchAgent spawns."""
        self.engine.set_live_mode(False)
        self._sync_live_owner_lock()

    def close_live_lock(self):
        self._live_lock.release()

    def _enter_raw(self):
        fd = sys.stdin.fileno()
        self._orig_termios = termios.tcgetattr(fd)
        tty.setcbreak(fd)
        sys.stdout.write(f"{ESC}?1049h{ESC}?25l")
        sys.stdout.flush()

    def _leave_raw(self):
        sys.stdout.write(f"{ESC}?25h{ESC}?1049l{RESET}")
        sys.stdout.flush()
        if self._orig_termios is not None:
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._orig_termios)
            self._orig_termios = None

    def _prompt_line(self, prompt_label: str, default: str = "") -> Optional[str]:
        """Temporarily switch to cooked input at bottom bar to read a user string."""
        fd = sys.stdin.fileno()
        saved = termios.tcgetattr(fd)
        try:
            termios.tcsetattr(fd, termios.TCSADRAIN, self._orig_termios)
            sys.stdout.write(f"\n{ESC}?25h{FG_AMBER}{BOLD}{prompt_label}{RESET}")
            if default:
                sys.stdout.write(f" {DIM}[{default}]{RESET}")
            sys.stdout.write(": ")
            sys.stdout.flush()
            val = sys.stdin.readline()
            if not val:
                return None
            val = val.strip()
            return val if val else default
        except (KeyboardInterrupt, EOFError):
            return None
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
            sys.stdout.write(f"{ESC}?25l")
            sys.stdout.flush()

    def _read_key(self, timeout: float = 0.065) -> Optional[str]:
        rlist, _, _ = select.select([sys.stdin], [], [], timeout)
        if not rlist:
            return None
        ch = os.read(sys.stdin.fileno(), 1).decode("utf-8", errors="ignore")
        if ch == "\x1b":
            # Read escape sequence for arrow keys
            r2, _, _ = select.select([sys.stdin], [], [], 0.015)
            if r2:
                seq = os.read(sys.stdin.fileno(), 2).decode("utf-8", errors="ignore")
                if seq == "[A":
                    return "UP"
                if seq == "[B":
                    return "DOWN"
                if seq == "[C":
                    return "RIGHT"
                if seq == "[D":
                    return "LEFT"
            return "ESC"
        return ch

    def _wizard_save_custom(self):
        snap = self.engine.get_snapshot()
        name = self._prompt_line("Save current tuned look as custom preset name")
        if not name:
            self.ui.notice = "Save cancelled."
            return
        desc = self._prompt_line("Short description", default=f"Tuned {snap['preset']}")
        try:
            save_custom_preset(
                name=name,
                base=snap["base"],
                variant=snap["variant"],
                modifiers=ModifierSpec.from_dict(snap["modifiers"]),
                description=desc or "",
            )
            self.ui.notice = f"Saved custom preset '{name}' -> config/custom_presets.json"
        except Exception as exc:
            self.ui.notice = f"Save failed: {exc}"

    def _wizard_add_cue(self):
        snap = self.engine.get_snapshot()
        playlists = load_playlists()
        existing = ", ".join(sorted(playlists.keys())) or "none"
        pname = self._prompt_line(f"Target playlist name (existing: {existing})", default="custom_show")
        if not pname:
            self.ui.notice = "Cue builder cancelled."
            return
        hold_s = self._prompt_line("Cue hold duration seconds", default="60")
        fade_s = self._prompt_line("Crossfade transition seconds", default=f"{self.ui.fade_sec:.0f}")
        try:
            dur = max(5.0, float(hold_s or 60))
            xf = max(1.0, float(fade_s or 6))
        except ValueError:
            self.ui.notice = "Invalid duration number."
            return

        cue = {
            "preset": snap["preset"],
            "duration_sec": dur,
            "transition_sec": xf,
            "modifiers": snap["modifiers"],
        }
        if snap["variant"]:
            cue["variant"] = snap["variant"]

        if pname in playlists:
            pl = playlists[pname]
            cues = list(pl.get("cues", [])) + [cue]
            save_playlist(pname, pl.get("description", ""), cues, loop=pl.get("loop", True))
            self.ui.notice = f"Appended cue #{len(cues)} ({snap['preset']}) to playlist '{pname}'"
        else:
            desc = self._prompt_line("New playlist description", default="Custom orchestrated show")
            save_playlist(pname, desc or "", [cue], loop=True)
            self.ui.notice = f"Created playlist '{pname}' with 1st cue ({snap['preset']})"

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
            if item["kind"] == "custom":
                delete_custom_preset(item["name"])
            else:
                delete_playlist(item["name"])
            self.ui.clamp_cursor()
            self.ui.notice = f"Deleted {item['kind']} '{item['name']}'"
        else:
            self.ui.notice = "Delete cancelled."

    def _wizard_deploy(self):
        snap = self.engine.get_snapshot()
        mode = "playlist" if snap["playlist"] else "preset"
        target_name = snap["playlist"] if snap["playlist"] else snap["preset"]
        choice = self._prompt_line(
            "Deploy [1:Takeover Live LAN | 2:Detach Daemon | 3:Install LaunchAgent | 4:Stop All External | 5:Preview Mode]",
            default="1",
        )
        if not choice:
            return
        if choice == "1":
            stopped = deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), unload_agents=True, runtime_dir=self.runtime_dir)
            self.ui.external_streamers = []
            ok, msg = self.engine.set_live_mode(True)
            self._sync_live_owner_lock()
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
            self.ui.external_streamers = deploy.scan_running_streamers(exclude_pid=os.getpid(), runtime_dir=self.runtime_dir)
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
            self.ui.external_streamers = deploy.scan_running_streamers(exclude_pid=os.getpid(), runtime_dir=self.runtime_dir)
            self.ui.notice = msg if ok else f"LaunchAgent failed: {msg}"
        elif choice == "4":
            self._release_live_for_deploy()
            actions = deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), unload_agents=True, runtime_dir=self.runtime_dir)
            self.ui.external_streamers = []
            self.ui.notice = "; ".join(actions) if actions else "No external streamers or LaunchAgents running."
        elif choice == "5":
            self._release_live_for_deploy()
            self.ui.notice = "Switched to safe virtual preview mode (zero UDP packets)."

    def _launch_wizard(self, track: Optional[str] = None):
        """Temporarily exit raw alternate-screen TUI, run guided wizard, and load result smoothly."""
        from cli import wizard as wizard_mod

        was_raw = self._orig_termios is not None
        if was_raw:
            self._leave_raw()
        result = None
        try:
            result = wizard_mod.run_wizard(
                track=track,
                skip_lan_probe=not self.engine.live,
                before_deploy=self._release_live_for_deploy,
            )
        finally:
            if was_raw:
                self._enter_raw()

        self.ui.external_streamers = deploy.scan_running_streamers(exclude_pid=os.getpid(), runtime_dir=self.runtime_dir)
        if not result:
            self._sync_live_owner_lock()
            self.ui.notice = "Returned from wizard."
            return

        if result.get("stopped_all"):
            self._release_live_for_deploy()
            self.ui.notice = "Stopped all streamers — TUI in safe preview mode."
            return

        deployed = result.get("deployed")
        if deployed:
            # Never re-claim live streaming after handing ownership to daemon/LaunchAgent
            self._release_live_for_deploy()

        if result.get("kind") == "playlist" and result.get("playlist"):
            self.engine.start_playlist(result["playlist"])
            self.ui.tab = "playlists"
            if deployed:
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
            )
            self.ui.tab = "presets"
            if deployed:
                self.ui.notice = f"Deployed {deployed} for '{result['preset']}' — TUI in safe preview mode"
            else:
                self.ui.notice = f"Wizard applied '{result['preset']}' ({self.ui.fade_sec:.1f}s xfade)"
        elif deployed:
            self.ui.notice = f"Deployed {deployed} — TUI in safe preview mode"
        self._sync_live_owner_lock()

    def _run_command_bar(self):
        raw = self._prompt_line(":")
        if not raw:
            return
        parts = raw.split()
        cmd = parts[0].lower()
        arg = parts[1] if len(parts) > 1 else None
        try:
            if cmd in ("play", "load") and arg:
                self.engine.load_preset(arg, transition_sec=self.ui.fade_sec)
                self.ui.notice = f"Crossfading to '{arg}'"
            elif cmd in ("playlist", "orch", "orchestrate") and arg:
                self.engine.start_playlist(arg)
                self.ui.notice = f"Started orchestration '{arg}'"
            elif cmd == "variant" and arg:
                snap = self.engine.get_snapshot()
                self.engine.load_preset(snap["base"], variant=arg, modifiers=ModifierSpec.from_dict(snap["modifiers"]), transition_sec=self.ui.fade_sec)
                self.ui.notice = f"Variant -> {arg}"
            elif cmd in ("bri", "brightness") and arg:
                self.engine.update_modifiers(brightness=float(arg))
                self.ui.notice = f"Brightness -> {float(arg):.2f}x"
            elif cmd in ("spd", "speed") and arg:
                self.engine.update_modifiers(speed=float(arg))
                self.ui.notice = f"Speed -> {float(arg):.2f}x"
            elif cmd in ("hue", "hue_shift") and arg:
                self.engine.update_modifiers(hue_shift=float(arg))
                self.ui.notice = f"Hue shift -> {float(arg):+.0f}°"
            elif cmd in ("sat", "sat_scale") and arg:
                self.engine.update_modifiers(sat_scale=float(arg))
                self.ui.notice = f"Saturation -> {float(arg):.2f}x"
            elif cmd in ("kelvin", "temp") and arg:
                self.engine.update_modifiers(kelvin_offset=float(arg))
                self.ui.notice = f"Kelvin offset -> {float(arg):+.0f}K"
            elif cmd == "fade" and arg:
                self.ui.fade_sec = clamp(float(arg), 0.5, 15.0)
                self.ui.notice = f"Crossfade -> {self.ui.fade_sec:.1f}s"
            elif cmd == "save" and arg:
                snap = self.engine.get_snapshot()
                save_custom_preset(arg, snap["base"], snap["variant"], ModifierSpec.from_dict(snap["modifiers"]))
                self.ui.notice = f"Saved custom preset '{arg}'"
            elif cmd == "wizard":
                trk = arg if arg in ("mood", "fx", "show", "deploy") else None
                self._launch_wizard(track=trk)
            elif cmd == "discover":
                found = self.engine.discover_fixtures()
                self.ui.notice = f"Discovered {len(found)} live LAN fixture(s)"
            elif cmd == "reset":
                self.engine.reset_modifiers()
                self.ui.notice = "Reset all live modifiers to defaults"
            else:
                self.ui.notice = f"Unknown command '{raw}'. Try: play <p>, playlist <pl>, bri <n>, speed <n>, hue <deg>, fade <s>, save <name>, reset"
        except Exception as exc:
            self.ui.notice = f"Command error: {exc}"

    def handle_key(self, key: str, snap: Optional[dict] = None) -> bool:
        """Dispatch a single decoded hotkey. Returns False on quit, True otherwise."""
        if not key:
            return True
        if snap is None:
            snap = self.engine.get_snapshot()

        if key in ("q", "\x03"):
            return False
        elif key == "\t":
            self.ui.tab = "playlists" if self.ui.tab == "presets" else "presets"
            self.ui.cursor = 0
        elif key == "UP":
            self.ui.cursor = max(0, self.ui.cursor - 1)
        elif key == "DOWN":
            items = self.ui.catalog_items()
            self.ui.cursor = min(max(0, len(items) - 1), self.ui.cursor + 1)
        elif key in ("\r", "\n"):
            items = self.ui.catalog_items()
            if items and self.ui.cursor < len(items):
                item = items[self.ui.cursor]
                if item["kind"] == "playlist":
                    self.engine.start_playlist(item["name"])
                    self.ui.notice = f"Orchestrating '{item['name']}'"
                else:
                    self.engine.load_preset(item["name"], transition_sec=self.ui.fade_sec)
                    self.ui.notice = f"Crossfading -> {item['name']} ({self.ui.fade_sec:.1f}s)"
        elif key in "123456789":
            keys = list(BUILTIN_PRESETS.keys())
            idx = int(key) - 1
            if idx < len(keys):
                self.engine.load_preset(keys[idx], transition_sec=self.ui.fade_sec)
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
            nv = self.engine.cycle_variant(transition_sec=min(self.ui.fade_sec, 3.0))
            self.ui.notice = f"Variant -> {nv}" if nv else "Active preset has no sub-variants."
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
        elif key == "n":
            self.engine.next_cue()
        elif key == "N":
            self.engine.prev_cue()
        elif key == "r":
            found = self.engine.discover_fixtures()
            self.ui.notice = f"Rediscovered {len(found)} live fixture(s)."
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
        return True

    def run(self):
        self.engine.start()
        self._sync_live_owner_lock()
        self._enter_raw()
        try:
            while True:
                cols, rows = shutil.get_terminal_size((100, 28))
                snap = self.engine.get_snapshot()
                frame = render_dashboard_frame(snap, self.ui, cols, rows)
                sys.stdout.write(f"{ESC}H{frame}{ESC}J")
                sys.stdout.flush()

                key = self._read_key(timeout=0.065)
                if not key:
                    continue

                if not self.handle_key(key, snap):
                    break
        finally:
            self._leave_raw()
            self.engine.stop()
            self._live_lock.release()
