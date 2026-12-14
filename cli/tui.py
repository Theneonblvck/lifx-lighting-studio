"""
24-bit TrueColor Live Interactive TUI for LIFX Lighting Studio.

Features:
  - Responsive, flicker-free 24-bit TrueColor layout from 80x24 through 132x36+
    with graceful narrow-terminal degradation and per-line erase (\\x1b[K)
  - Hardened incremental raw key decoder (CSI, SS3, SGR/X10 mouse, bracketed
    paste, Alt+key, multi-byte UTF-8) with zero stray-byte leakage
  - Real-time 24-zone TrueColor tube monitors for Top and Bottom fixtures
  - Instant hot-key modification of brightness, speed, hue, saturation, Kelvin,
    flip, mirror, and seamless C2 RGB+Kelvin cross-dissolves
  - Live local daemon IPC telemetry awareness, crash-proof modals & :Command Bar,
    and guaranteed terminal/signal restoration across all exit paths
"""

import math
import os
import re
import select
import shutil
import signal
import sys
import termios
import threading
import time
import unicodedata
from typing import List, Optional, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from cli import deploy
from lib import daemon_ipc
from lib.fx_registry import (
    BUILTIN_PRESETS,
    ConfigLoadError,
    ModifierSpec,
    OrchestratorEngine,
    delete_custom_preset,
    delete_playlist,
    get_custom_presets_path,
    get_playlists_path,
    load_custom_presets,
    load_playlists,
    save_custom_preset,
    save_playlist,
    validate_identifier,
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

_ANSI_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|[@-Z\\-_])")


# ---------------------------------------------------------------------------
# ANSI- & Unicode-Width-Aware Terminal Text Primitives
# ---------------------------------------------------------------------------


def char_display_width(ch: str) -> int:
    """Return terminal column display width (0, 1, or 2) for a single Unicode char."""
    if not ch:
        return 0
    code = ord(ch)
    if code < 32 or code == 127:
        return 0
    if unicodedata.combining(ch):
        return 0
    cat = unicodedata.category(ch)
    if cat in ("Mn", "Me", "Cf", "Cc"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def sanitize_display_text(text: object) -> str:
    """Strip ANSI escape sequences and raw C0/DEL control chars from untrusted text."""
    if text is None:
        return ""
    raw = _ANSI_RE.sub("", str(text))
    out: List[str] = []
    for ch in raw:
        code = ord(ch)
        if ch in ("\r", "\n", "\t"):
            out.append(" ")
        elif code < 32 or code == 127:
            continue
        else:
            out.append(ch)
    return "".join(out)


def visible_width(text: str) -> int:
    """Compute visible terminal column width of a string containing ANSI escapes."""
    if not text:
        return 0
    width = 0
    idx = 0
    n = len(text)
    while idx < n:
        if text[idx] == "\x1b":
            m = _ANSI_RE.match(text, idx)
            if m:
                idx = m.end()
                continue
            idx += 1
            continue
        width += char_display_width(text[idx])
        idx += 1
    return width


def visible_truncate(text: str, max_width: int, ellipsis: str = "…") -> str:
    """Truncate an ANSI-styled string to <= max_width visible columns cleanly.

    Never splits a 2-column wide character and always appends RESET when truncating
    styled text so color attributes cannot bleed across columns or lines.
    """
    if max_width <= 0 or not text:
        return ""
    if visible_width(text) <= max_width:
        return text

    ell_w = visible_width(ellipsis) if ellipsis else 0
    use_ellipsis = bool(ellipsis) and ell_w > 0 and max_width >= ell_w
    budget = max_width - ell_w if use_ellipsis else max_width

    out: List[str] = []
    acc = 0
    has_ansi = False
    idx = 0
    n = len(text)
    stopped = False

    while idx < n:
        if text[idx] == "\x1b":
            m = _ANSI_RE.match(text, idx)
            if m:
                out.append(m.group(0))
                has_ansi = True
                idx = m.end()
                continue
            idx += 1
            continue

        ch = text[idx]
        cw = char_display_width(ch)
        if cw == 0:
            if not stopped:
                out.append(ch)
            idx += 1
            continue
        if acc + cw > budget:
            stopped = True
            break
        out.append(ch)
        acc += cw
        idx += 1

    if use_ellipsis:
        out.append(ellipsis)
    if has_ansi:
        out.append(RESET)
    return "".join(out)


def visible_pad(text: str, width: int) -> str:
    """Truncate or right-pad an ANSI-styled string to exact visible column width."""
    if width <= 0:
        return ""
    fitted = visible_truncate(text, width)
    vis = visible_width(fitted)
    if vis >= width:
        return fitted
    return fitted + (" " * (width - vis))


# Backward-compatible alias
_visible_pad = visible_pad


# ---------------------------------------------------------------------------
# Color & Widget Renderers
# ---------------------------------------------------------------------------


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


def render_tube_bar(
    zones: List[Tuple[float, float, float, float]],
    cells_per_zone: int = 2,
    max_cells: Optional[int] = None,
) -> str:
    """Render a 24-bit TrueColor zone bar, dynamically fitting max_cells when set."""
    if not zones:
        msg = f"{DIM}(no frames yet){RESET}"
        return visible_truncate(msg, max_cells) if max_cells is not None else msg

    cells = max(1, int(cells_per_zone))
    sampled = zones
    if max_cells is not None and max_cells > 0:
        if len(zones) * cells > max_cells:
            if len(zones) <= max_cells:
                cells = 1
            else:
                cells = 1
                total = len(zones)
                sampled = [zones[min(total - 1, int(i * total / max_cells))] for i in range(max_cells)]

    glyph = "█" * cells
    parts = []
    for h, s, b, k in sampled:
        r, g, bl = hsbk_to_ansi_rgb(h, s, b, k)
        parts.append(f"\x1b[38;2;{r};{g};{bl}m{glyph}")
    return "".join(parts) + RESET


def render_slider(val: float, lo: float, hi: float, width: int = 16) -> str:
    width = max(3, int(width))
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


# ---------------------------------------------------------------------------
# Hardened Incremental Raw Key / Escape Sequence Decoder
# ---------------------------------------------------------------------------


class KeyDecoder:
    """Incremental terminal byte-stream decoder with zero stray-byte leakage.

    Cleanly consumes complete CSI, SS3, SGR mouse, X10 mouse, bracketed paste,
    Alt+key, and multi-byte UTF-8 sequences across both burst and 1-byte split
    reads, with bounded timeout & buffer recovery for unterminated sequences.
    """

    _NORMAL = 0
    _ESC_START = 1
    _CSI = 2
    _SS3 = 3
    _X10_MOUSE = 4
    _PASTE = 5
    _UTF8 = 6
    _ALT_UTF8 = 7

    _CSI_SIMPLE = {
        "A": "UP",
        "B": "DOWN",
        "C": "RIGHT",
        "D": "LEFT",
        "H": "HOME",
        "F": "END",
        "Z": "BACKTAB",
    }
    _CSI_TILDE = {
        "1": "HOME",
        "2": "INSERT",
        "3": "DELETE",
        "4": "END",
        "5": "PGUP",
        "6": "PGDN",
        "7": "HOME",
        "8": "END",
    }
    _SS3_MAP = {
        "A": "UP",
        "B": "DOWN",
        "C": "RIGHT",
        "D": "LEFT",
        "H": "HOME",
        "F": "END",
    }
    _PASTE_END = b"\x1b[201~"

    def __init__(
        self,
        esc_timeout: float = 0.025,
        idle_timeout: float = 0.12,
        max_seq_bytes: int = 4096,
    ):
        self.esc_timeout = max(0.005, float(esc_timeout))
        self.idle_timeout = max(0.02, float(idle_timeout))
        self.max_seq_bytes = max(64, int(max_seq_bytes))

        self._state = self._NORMAL
        self._state_ts = 0.0
        self._buf = bytearray()
        self._expected_len = 0

    @property
    def in_sequence(self) -> bool:
        return self._state != self._NORMAL

    def _reset(self):
        self._state = self._NORMAL
        self._buf.clear()
        self._expected_len = 0

    def _utf8_expected_len(self, lead: int) -> int:
        if 0xC2 <= lead <= 0xDF:
            return 2
        if 0xE0 <= lead <= 0xEF:
            return 3
        if 0xF0 <= lead <= 0xF4:
            return 4
        return 0

    def flush_timeouts(self, now: Optional[float] = None) -> List[str]:
        """Resolve standalone ESC or recover from unterminated CSI/paste/UTF-8."""
        if self._state == self._NORMAL:
            return []
        ts = time.monotonic() if now is None else float(now)
        elapsed = ts - self._state_ts
        if self._state == self._ESC_START:
            if elapsed >= self.esc_timeout:
                self._reset()
                return ["ESC"]
            return []
        if elapsed >= self.idle_timeout:
            self._reset()
            return ["IGNORE"]
        return []

    def _decode_csi(self, params: str, final: str) -> str:
        if params.startswith("<") and final in ("M", "m"):
            return "IGNORE"  # SGR mouse packet
        if final == "~":
            if params == "200":
                return "__PASTE_START__"
            return self._CSI_TILDE.get(params, "IGNORE")
        if params == "" and final in self._CSI_SIMPLE:
            return self._CSI_SIMPLE[final]
        return "IGNORE"

    def feed(self, data: bytes, now: Optional[float] = None) -> List[str]:
        """Feed raw bytes (1 byte or arbitrary burst) and return decoded key tokens."""
        ts = time.monotonic() if now is None else float(now)
        keys = self.flush_timeouts(ts)
        if not data:
            return keys

        idx = 0
        n = len(data)
        while idx < n:
            b = data[idx]
            idx += 1

            if self._state == self._NORMAL:
                if b == 0x1B:
                    self._state = self._ESC_START
                    self._state_ts = ts
                    self._buf.clear()
                elif b < 0x80:
                    keys.append(chr(b))
                else:
                    exp = self._utf8_expected_len(b)
                    if exp > 0:
                        self._state = self._UTF8
                        self._state_ts = ts
                        self._buf = bytearray([b])
                        self._expected_len = exp
                    # Else stray invalid UTF-8 byte -> ignore cleanly

            elif self._state == self._UTF8:
                if 0x80 <= b <= 0xBF:
                    self._buf.append(b)
                    self._state_ts = ts
                    if len(self._buf) >= self._expected_len:
                        try:
                            keys.append(bytes(self._buf).decode("utf-8"))
                        except UnicodeDecodeError:
                            keys.append("IGNORE")
                        self._reset()
                else:
                    # Truncated/invalid UTF-8 followed by a new byte -> reprocess new byte
                    self._reset()
                    idx -= 1

            elif self._state == self._ALT_UTF8:
                if 0x80 <= b <= 0xBF:
                    self._buf.append(b)
                    self._state_ts = ts
                    if len(self._buf) >= self._expected_len:
                        self._reset()
                        keys.append("IGNORE")
                else:
                    self._reset()
                    keys.append("IGNORE")
                    idx -= 1

            elif self._state == self._ESC_START:
                if b == ord("["):
                    self._state = self._CSI
                    self._state_ts = ts
                    self._buf.clear()
                elif b == ord("O"):
                    self._state = self._SS3
                    self._state_ts = ts
                    self._buf.clear()
                elif b == 0x1B:
                    # Double ESC: emit first ESC, start fresh ESC
                    keys.append("ESC")
                    self._state_ts = ts
                elif b < 0x80:
                    # Alt+ASCII -> consume without leaking bare hotkey
                    self._reset()
                    keys.append("IGNORE")
                else:
                    exp = self._utf8_expected_len(b)
                    if exp > 0:
                        self._state = self._ALT_UTF8
                        self._state_ts = ts
                        self._buf = bytearray([b])
                        self._expected_len = exp
                    else:
                        self._reset()
                        keys.append("IGNORE")

            elif self._state == self._SS3:
                ch = chr(b) if b < 0x80 else ""
                keys.append(self._SS3_MAP.get(ch, "IGNORE"))
                self._reset()

            elif self._state == self._CSI:
                if not self._buf and b == ord("M"):
                    # X10 legacy mouse report: ESC [ M Cb Cx Cy (3 raw bytes)
                    self._state = self._X10_MOUSE
                    self._state_ts = ts
                    self._buf.clear()
                    self._expected_len = 3
                    continue
                if 0x20 <= b <= 0x3F:
                    self._buf.append(b)
                    self._state_ts = ts
                    if len(self._buf) > 64:
                        self._reset()
                        keys.append("IGNORE")
                elif 0x40 <= b <= 0x7E:
                    params = bytes(self._buf).decode("ascii", errors="ignore")
                    final = chr(b)
                    decoded = self._decode_csi(params, final)
                    if decoded == "__PASTE_START__":
                        self._state = self._PASTE
                        self._state_ts = ts
                        self._buf.clear()
                    else:
                        self._reset()
                        keys.append(decoded)
                else:
                    # Malformed CSI terminated by unexpected byte
                    self._reset()
                    keys.append("IGNORE")
                    if b == 0x1B:
                        idx -= 1

            elif self._state == self._X10_MOUSE:
                self._buf.append(b)
                self._state_ts = ts
                if len(self._buf) >= self._expected_len:
                    self._reset()
                    keys.append("IGNORE")

            elif self._state == self._PASTE:
                self._buf.append(b)
                self._state_ts = ts
                if len(self._buf) >= len(self._PASTE_END) and bytes(self._buf[-len(self._PASTE_END) :]) == self._PASTE_END:
                    self._reset()
                    keys.append("IGNORE")
                elif len(self._buf) >= self.max_seq_bytes:
                    self._reset()
                    keys.append("IGNORE")

        return keys


# ---------------------------------------------------------------------------
# UI State & Responsive Dashboard Frame Renderer
# ---------------------------------------------------------------------------


class StudioUIState:
    def __init__(self):
        self.tab = "presets"  # "presets" | "playlists"
        self.cursor = 0
        self.fade_sec = 4.0
        self.show_help = False
        self.notice = ""
        self.external_streamers: List[dict] = []
        self.daemon_telemetry: Optional[dict] = None
        self.last_page_size: int = 8
        self._last_config_warn: str = ""
        self._catalog_cache_key: Optional[tuple] = None
        self._catalog_cache_items: Optional[List[dict]] = None

    @staticmethod
    def _file_sig(path: str) -> tuple:
        try:
            st = os.stat(path)
            return (path, st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            return (path, None, None, None)

    def catalog_items(self) -> List[dict]:
        cfg_path = get_custom_presets_path() if self.tab == "presets" else get_playlists_path()
        cache_key = (self.tab, self._file_sig(cfg_path))
        if cache_key == self._catalog_cache_key and self._catalog_cache_items is not None:
            return self._catalog_cache_items

        warns: List[str] = []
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
            for name, entry in sorted(load_custom_presets(warnings_out=warns, emit_stderr=False).items()):
                items.append({
                    "kind": "custom",
                    "hotkey": "★",
                    "name": name,
                    "title": name,
                    "tag": f"custom/{entry['base']}",
                })
        else:
            items = []
            for name, pl in sorted(load_playlists(warnings_out=warns, emit_stderr=False).items()):
                items.append({
                    "kind": "playlist",
                    "hotkey": "♫",
                    "name": name,
                    "title": name,
                    "tag": f"{len(pl.get('cues', []))} cues" + (" · loop" if pl.get("loop", True) else ""),
                    "description": pl.get("description", ""),
                    "cues": pl.get("cues", []),
                })

        if warns:
            first_w = sanitize_display_text(warns[0])
            if first_w != self._last_config_warn:
                self._last_config_warn = first_w
                self.notice = first_w
        else:
            self._last_config_warn = ""
        self._catalog_cache_key = cache_key
        self._catalog_cache_items = items
        return items

    def clamp_cursor(self, items: Optional[List[dict]] = None):
        if items is None:
            items = self.catalog_items()
        if not items:
            self.cursor = 0
        else:
            self.cursor = max(0, min(self.cursor, len(items) - 1))


def _format_daemon_banner(telem: dict, width: int) -> str:
    pid = telem.get("pid")
    cstate = sanitize_display_text(str(telem.get("connection_state") or "live").upper())
    paused = " PAUSED" if telem.get("paused") else ""
    if telem.get("playlist"):
        pl_n = sanitize_display_text(telem["playlist"])
        ci = int(telem.get("cue_index", 0)) + 1
        ct = int(telem.get("cue_total", 0))
        target_s = f"{pl_n} ({ci}/{ct})"
    else:
        pre = sanitize_display_text(telem.get("preset") or telem.get("target") or "")
        var = sanitize_display_text(telem.get("variant") or "")
        target_s = f"{pre}[{var}]" if var else pre
    if width >= 96:
        return (
            f"{FG_AMBER}! Live Daemon PID {pid} [{cstate}{paused}]: {target_s} "
            f"— safe preview mode ([d] -> 1 takeover){RESET}"
        )
    return f"{FG_AMBER}! Daemon PID {pid} [{cstate}{paused}]: {target_s} — preview ([d]→1){RESET}"


def _format_footer(width: int) -> str:
    if width >= 124:
        txt = (
            "↑↓ Nav  ⏎ Crossfade  1-9 Jump  Tab View  b/B s/S h/H c/C k/K Tune  "
            "v Var  f Flip  m Mir  0 Reset  Space Pause  w Save  W Wizard  e Cue  d Deploy  : Cmd  ? Help  q Quit"
        )
    elif width >= 96:
        txt = (
            "↑↓ ⏎ 1-9 Jump  Tab View  b/B s/S h/H c/C k/K  v f m 0  "
            "Spc:Pause w:Save W:Wiz e:Cue d:Dep :Cmd ? q"
        )
    elif width >= 72:
        txt = "↑↓ ⏎ 1-9 Tab │ b/s/h/c/k v f m 0 │ Spc:Pause w W:Wiz e d:Dep :Cmd ? q"
    else:
        txt = "↑↓ ⏎ 1-9 Tab b/s/h v f m Spc w W d : q"
    return f"{DIM}{txt}{RESET}"


def render_dashboard_frame(snap: dict, ui: StudioUIState, cols: int, rows: int) -> str:
    """Render full TrueColor ANSI dashboard frame string (pure, width/height bounded).

    Guarantees:
      - No trailing newline (prevents bottom-row alt-screen scroll).
      - len(lines) <= max(1, rows).
      - Every line ends with \\x1b[K and has visible_width(line) <= max(1, cols).
    """
    cols = max(1, int(cols))
    rows = max(1, int(rows))
    width = min(cols, 132)
    rule = f"{DIM}{'─' * width}{RESET}"

    # 1. Header & Status Banner
    if snap.get("paused"):
        badge = f"{FG_AMBER}{BOLD}⏸ PAUSED{RESET}"
    elif snap.get("live"):
        cstate = str(snap.get("connection_state") or ("live" if snap.get("live_connected") else "waiting"))
        fps_v = float(snap.get("fps") or 20.0)
        if cstate == "live":
            badge = f"{FG_GREEN}{BOLD}● LIVE {fps_v:.0f}Hz{RESET}"
        elif cstate == "reconnecting":
            badge = f"{FG_AMBER}{BOLD}↻ RECONN {fps_v:.0f}Hz{RESET}"
        else:
            badge = f"{FG_AMBER}{BOLD}◌ WAIT {fps_v:.0f}Hz{RESET}"
    else:
        badge = (
            f"{FG_CYAN}{BOLD}◎ PREVIEW (DRY-RUN){RESET}"
            if width >= 94
            else f"{FG_CYAN}{BOLD}◎ PREVIEW{RESET}"
        )

    preset_s = sanitize_display_text(snap.get("preset") or "")
    active_txt = f"{BOLD}{FG_WHITE}{preset_s}{RESET}"
    if snap.get("variant"):
        active_txt += f" {FG_AMBER}[{sanitize_display_text(snap['variant'])}]{RESET}"
    if snap.get("xfading"):
        pct = int(round(float(snap.get("xfade_progress", 0.0)) * 100))
        active_txt += f" {FG_CYAN}↝ {pct}%{RESET}" if width < 92 else f" {FG_CYAN}↝ xfade {pct}%{RESET}"

    title_s = "LIFX LIGHTING STUDIO" if width >= 90 else ("LIFX STUDIO" if width >= 54 else "LIFX")
    top_lines: List[str] = [
        f"{BOLD}{FG_AMBER}{title_s}{RESET}  {badge}  {DIM}│{RESET}  {active_txt}"
    ]

    if rows >= 12:
        if not snap.get("live") and ui.daemon_telemetry:
            top_lines.append(_format_daemon_banner(ui.daemon_telemetry, width))
        elif not snap.get("live") and ui.external_streamers:
            pids = ", ".join(str(p.get("pid", "?")) for p in ui.external_streamers[:3])
            if width >= 98:
                top_lines.append(
                    f"{FG_AMBER}! External LIFX streamer active (PID {pids}) — safe preview mode. Press [d] -> 1 to take over live LAN.{RESET}"
                )
            else:
                top_lines.append(
                    f"{FG_AMBER}! External streamer PID {pids} — safe preview ([d]→1 takeover){RESET}"
                )
        else:
            fxs = snap.get("fixtures", [])
            if width >= 96:
                fx_summary = ", ".join(
                    f"{sanitize_display_text(f.get('label', ''))} ({f.get('role', '')} @ {f.get('ip', '')})"
                    for f in fxs
                )
            else:
                fx_summary = ", ".join(
                    f"{str(f.get('role', 'fx')).upper()} {f.get('ip', '')}" for f in fxs
                )
            st_msg = sanitize_display_text(snap.get("status_msg", ""))
            sep = " · " if (fx_summary and st_msg) else ""
            top_lines.append(f"{FG_MUTED}Fixtures: {fx_summary}{sep}{st_msg}{RESET}")

    if rows >= 15:
        top_lines.append(rule)

    # 2. Live Dual-Tube Monitor (+ optional Playlist Progress Bar)
    mon_lines: List[str] = []
    ordered_fx = sorted(snap.get("fixtures", []), key=lambda f: 0 if f.get("role") == "top" else 1)
    max_fx_rows = len(ordered_fx) if rows >= 18 else (min(2, len(ordered_fx)) if rows >= 10 else min(1, len(ordered_fx)))
    compact_tube = width < 58
    chrome_cols = 10 if compact_tube else 20
    max_bar_cells = max(6, width - chrome_cols)
    for f in ordered_fx[:max_fx_rows]:
        zones = snap.get("frames", {}).get(f.get("serial"), [])
        cells_pref = 2 if (len(zones) * 2 <= max_bar_cells) else 1
        bar = render_tube_bar(zones, cells_per_zone=cells_pref, max_cells=max_bar_cells)
        if zones:
            avg_b = int(round((sum(z[2] for z in zones) / len(zones)) * 100))
            avg_k = int(round(sum(z[3] for z in zones) / len(zones)))
            stat = f"{FG_MUTED}{avg_b:2d}%{RESET}" if compact_tube else f"{FG_MUTED}{avg_b:2d}% · {avg_k:4d}K{RESET}"
        else:
            stat = f"{DIM}--{RESET}"
        lbl = "TOP" if f.get("role") == "top" else ("BOT" if f.get("role") == "bottom" else "FX ")
        if compact_tube:
            mon_lines.append(f"{BOLD}{FG_WHITE}{lbl}{RESET} {bar} {stat}")
        else:
            mon_lines.append(f"  {BOLD}{FG_WHITE}{lbl}{RESET} {bar}  {stat}")

    if snap.get("playlist") and rows >= 13:
        rem = max(0, int(round(float(snap.get("cue_duration", 0.0)) - float(snap.get("cue_elapsed", 0.0)))))
        frac = clamp(float(snap.get("cue_elapsed", 0.0)) / max(1.0, float(snap.get("cue_duration", 1.0))))
        pl_title = sanitize_display_text(snap["playlist"])
        cue_s = f"Cue {int(snap.get('cue_index', 0)) + 1}/{int(snap.get('cue_total', 0))}"
        tail_s = f"{rem:3d}s left ([n/N])" if width >= 88 else f"{rem:3d}s [n/N]"
        max_pl_name = max(8, width - 44)
        pl_disp = visible_truncate(pl_title, max_pl_name)
        fixed_pl_w = 4 + visible_width(pl_disp) + 2 + len(cue_s) + 4 + len(tail_s) + 2
        pbar_w = max(6, min(28, width - fixed_pl_w))
        filled = int(round(frac * pbar_w))
        pbar = f"{FG_AMBER}{'━' * filled}{DIM}{'─' * (pbar_w - filled)}{RESET}"
        mon_lines.append(
            f"  {FG_CYAN}♫ {pl_disp}{RESET}  {cue_s}  [{pbar}]  {FG_MUTED}{tail_s}{RESET}"
        )

    if rows >= 16:
        mon_lines.append(rule)

    # 3. Bottom Chrome (Rule + Optional Notice + Footer)
    bot_lines: List[str] = []
    if rows >= 14:
        bot_lines.append(rule)
    notice_clean = sanitize_display_text(ui.notice)
    if notice_clean and rows >= 11:
        bot_lines.append(f"{FG_AMBER}› {notice_clean}{RESET}")
    if rows >= 6:
        bot_lines.append(_format_footer(width))

    # 4. Dynamic Body Layout (Strictly budgeted to remaining rows)
    body_budget = max(0, rows - len(top_lines) - len(mon_lines) - len(bot_lines))
    items = ui.catalog_items()
    ui.clamp_cursor(items)

    body_lines: List[str] = []
    m = snap.get("modifiers", {})
    bri = float(m.get("brightness", 1.0))
    spd = float(m.get("speed", 1.0))
    hue = float(m.get("hue_shift", 0.0))
    sat = float(m.get("sat_scale", 1.0))
    kel = float(m.get("kelvin_offset", 0.0))
    flip_v = bool(m.get("flip_vertical", False))
    mir_h = bool(m.get("mirror_horizontal", False))

    if body_budget >= 2 and width >= 66:
        # Responsive two-column split: keeps all 6 sliders crisp at 80 cols (34 | 43)
        right_min = 43 if width >= 78 else max(30, width - 33)
        left_w = max(28, min(width - right_min - 3, int(width * 0.45)))
        right_w = max(24, width - left_w - 3)

        list_rows = max(1, body_budget - 1)
        ui.last_page_size = list_rows

        if len(items) <= list_rows:
            scroll = 0
        else:
            scroll = max(0, min(ui.cursor - list_rows + 2, len(items) - list_rows))
            if ui.cursor < scroll:
                scroll = ui.cursor

        scroll_tag = ""
        if len(items) > list_rows:
            scroll_tag = f" {DIM}{scroll + 1}-{min(len(items), scroll + list_rows)}/{len(items)}{RESET}"

        if left_w >= 40:
            tab_p = f"{BOLD}{FG_AMBER}[1] Presets{RESET}" if ui.tab == "presets" else f"{DIM}Presets{RESET}"
            tab_o = f"{BOLD}{FG_AMBER}[2] Orchestrations{RESET}" if ui.tab == "playlists" else f"{DIM}Orchestrations{RESET}"
            left_hdr = f"{tab_p} {DIM}/{RESET} {tab_o} {DIM}(Tab){RESET}{scroll_tag}"
        else:
            tab_p = f"{BOLD}{FG_AMBER}Presets{RESET}" if ui.tab == "presets" else f"{DIM}Presets{RESET}"
            tab_o = f"{BOLD}{FG_AMBER}Shows{RESET}" if ui.tab == "playlists" else f"{DIM}Shows{RESET}"
            left_hdr = f"{tab_p}{DIM}/{RESET}{tab_o} {DIM}[Tab]{RESET}{scroll_tag}"

        left_lines: List[str] = [left_hdr]
        for idx, item in enumerate(items[scroll : scroll + list_rows], start=scroll):
            selected = idx == ui.cursor
            is_active = (
                (ui.tab == "presets" and snap.get("preset") == item["name"] and not snap.get("playlist"))
                or (ui.tab == "playlists" and snap.get("playlist") == item["name"])
            )
            ptr = f"{FG_AMBER}▸{RESET}" if selected else " "
            dot = f"{FG_GREEN}●{RESET}" if is_active else " "
            hk = f"{FG_CYAN}{item['hotkey']}{RESET}"
            clean_name = sanitize_display_text(item["name"])
            clean_tag = sanitize_display_text(item["tag"])
            name_s = f"{BOLD}{FG_WHITE}{clean_name}{RESET}" if selected else f"{FG_WHITE}{clean_name}{RESET}"
            tag_s = f"{DIM}{clean_tag}{RESET}"
            row_s = f"{ptr}{dot} {hk} {name_s}  {tag_s}"
            row_fit = visible_pad(row_s, left_w)
            if selected:
                # Re-apply selection background across padded row cleanly
                row_fit = f"{BG_SEL}{row_fit.replace(RESET, RESET + BG_SEL)}{RESET}"
            left_lines.append(row_fit)

        if not items:
            left_lines.append(f"  {DIM}(empty — press [e] to create){RESET}")

        # Right panel: adaptive sliders + toggles + optional cue preview / help
        compact_lbl = right_w < 38
        lbl_w = 5 if compact_lbl else 11
        slider_w = max(5, min(16, right_w - (lbl_w + 17)))
        r_hdr = (
            f"{BOLD}{FG_WHITE}Live Modifiers{RESET}  {DIM}(zero-restart hot tuning){RESET}"
            if right_w >= 46
            else f"{BOLD}{FG_WHITE}Live Modifiers{RESET} {DIM}(hot tune){RESET}"
        )
        right_lines: List[str] = [r_hdr]

        slider_rows = (
            ("Bri" if compact_lbl else "Brightness", bri, 0.15, 2.0, f"{bri:4.2f}x", "[b/B]"),
            ("Spd" if compact_lbl else "Speed", spd, 0.20, 3.0, f"{spd:4.2f}x", "[s/S]"),
            ("Hue" if compact_lbl else "Hue Shift", hue, -180.0, 180.0, f"{hue:+5.0f}°", "[h/H]"),
            ("Sat" if compact_lbl else "Saturation", sat, 0.0, 1.5, f"{sat:4.2f}x", "[c/C]"),
            ("Kel" if compact_lbl else "Kelvin Off", kel, -1500.0, 2000.0, f"{kel:+5.0f}K", "[k/K]"),
            ("Fade" if compact_lbl else "Crossfade", ui.fade_sec, 0.5, 15.0, f"{ui.fade_sec:4.1f}s", "[[/]]"),
        )
        for sl_lbl, sl_val, sl_lo, sl_hi, sl_fmt, sl_key in slider_rows:
            right_lines.append(
                f"  {sl_lbl:<{lbl_w}} {render_slider(sl_val, sl_lo, sl_hi, width=slider_w)} "
                f"{FG_WHITE}{sl_fmt}{RESET} {DIM}{sl_key}{RESET}"
            )

        flip_tag = f"{FG_GREEN}ON{RESET}" if flip_v else f"{DIM}off{RESET}"
        mir_tag = f"{FG_GREEN}ON{RESET}" if mir_h else f"{DIM}off{RESET}"
        var_clean = sanitize_display_text(snap.get("variant") or "")
        var_tag = f"{FG_AMBER}{var_clean}{RESET}" if var_clean else f"{DIM}n/a{RESET}"
        if right_w >= 55:
            right_lines.append(
                f"  Variant: {var_tag} {DIM}[v]{RESET}  Flip: {flip_tag} {DIM}[f]{RESET}  Mirror: {mir_tag} {DIM}[m]{RESET}"
            )
        else:
            right_lines.append(f"  Variant: {var_tag} {DIM}[v]{RESET}")
            right_lines.append(f"  Flip: {flip_tag} {DIM}[f]{RESET}   Mirror: {mir_tag} {DIM}[m]{RESET}")

        rem_right = body_budget - len(right_lines)
        if ui.tab == "playlists" and items and ui.cursor < len(items) and rem_right >= 2:
            pl_item = items[ui.cursor]
            if rem_right >= 3:
                right_lines.append("")
                rem_right -= 1
            right_lines.append(f"{BOLD}{FG_CYAN}Cues in '{sanitize_display_text(pl_item['name'])}':{RESET}")
            rem_right -= 1
            for ci, cue in enumerate(pl_item.get("cues", [])[: max(0, rem_right)], start=1):
                c_pre = sanitize_display_text(cue.get("preset", "?"))
                c_var = f"[{sanitize_display_text(cue['variant'])}]" if cue.get("variant") else ""
                right_lines.append(
                    f"  {DIM}{ci}.{RESET} {c_pre}{c_var} {FG_MUTED}{cue.get('duration_sec', 60):g}s/{cue.get('transition_sec', 6):g}s{RESET}"
                )
        elif ui.show_help and rem_right >= 1:
            if rem_right >= 2:
                right_lines.append("")
            right_lines.append(
                f"{BOLD}{FG_AMBER}Actions:{RESET} [w] Save [e] Cue [x] Del [d] Deploy [W] Wiz [:] Cmd"
            )

        body_rows = min(body_budget, max(len(left_lines), len(right_lines)))
        for i in range(body_rows):
            l_txt = left_lines[i] if i < len(left_lines) else ""
            r_txt = right_lines[i] if i < len(right_lines) else ""
            body_lines.append(
                f"{visible_pad(l_txt, left_w)} {DIM}│{RESET} {visible_truncate(r_txt, right_w)}"
            )
    elif body_budget >= 1:
        # Graceful narrow-terminal (<66 cols) single-column stack
        mod_line = (
            f"{DIM}Bri:{RESET}{bri:.2f} {DIM}Spd:{RESET}{spd:.2f} "
            f"{DIM}Hue:{RESET}{hue:+.0f}° {DIM}Sat:{RESET}{sat:.2f} {DIM}K:{RESET}{kel:+.0f}"
        )
        list_rows = max(1, body_budget - 1) if body_budget >= 2 else 1
        ui.last_page_size = list_rows
        scroll = max(0, min(ui.cursor - list_rows + 1, max(0, len(items) - list_rows)))
        for idx, item in enumerate(items[scroll : scroll + list_rows], start=scroll):
            selected = idx == ui.cursor
            ptr = f"{FG_AMBER}▸{RESET}" if selected else " "
            clean_name = sanitize_display_text(item["name"])
            body_lines.append(f"{ptr} {FG_CYAN}{item['hotkey']}{RESET} {clean_name}")
        if body_budget >= 2:
            body_lines.append(mod_line)

    all_lines = (top_lines + mon_lines + body_lines + bot_lines)[:rows]
    out_lines = [f"{visible_truncate(line, cols)}{RESET}\x1b[K" for line in all_lines]
    return "\n".join(out_lines)


# ---------------------------------------------------------------------------
# Interactive Terminal Controller (Raw Hotkeys + Cooked Modal Wizards)
# ---------------------------------------------------------------------------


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
        self.ui.external_streamers = external_streamers or []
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
        except OSError:
            pass

    def _refresh_daemon_telemetry(self, force: bool = False):
        """Query local daemon IPC non-blockingly when a daemon socket exists."""
        now = time.monotonic()
        if not force and (now - self._last_telem_poll) < 1.5:
            return
        self._last_telem_poll = now
        # O(1) stat short-circuit when no daemon socket or pointer exists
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
        # cbreak with ISIG cleared so Ctrl+C (0x03) cleanly exits even on non-controlling PTYs
        # while OPOST remains active and external SIGINT still exits cleanly via KeyboardInterrupt.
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

    def _prompt_line(self, prompt_label: str, default: str = "") -> Optional[str]:
        """Temporarily switch to cooked input on bottom row to read a user string."""
        fd = sys.stdin.fileno()
        saved = None
        try:
            saved = termios.tcgetattr(fd)
        except (termios.error, OSError, ValueError):
            pass

        cols, rows = shutil.get_terminal_size((80, 24))
        try:
            if self._orig_termios is not None:
                try:
                    termios.tcsetattr(fd, termios.TCSANOW, self._orig_termios)
                except (termios.error, OSError, ValueError):
                    pass
            # Position explicitly on bottom row and erase line (zero alt-screen scroll)
            prompt_core = sanitize_display_text(prompt_label)
            def_txt = f" [{sanitize_display_text(default)}]" if default else ""
            prompt_full = visible_truncate(f"{prompt_core}{def_txt}", max(10, cols - 4))
            sys.stdout.write(
                f"{ESC}{rows};1H{ESC}K{ESC}?25h{FG_AMBER}{BOLD}{prompt_full}{RESET}: "
            )
            sys.stdout.flush()
            val = sys.stdin.readline()
            if self._stop_requested or not val:
                return None
            val = val.strip()
            return val if val else default
        except (KeyboardInterrupt, EOFError, OSError):
            return None
        finally:
            if not self._stop_requested and saved is not None and self._orig_termios is not None:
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
                # Read 1 byte at a time so bytes following modal/wizard hotkeys (e.g. ':bri 0.8\r')
                # remain untouched in the kernel PTY buffer for _prompt_line() / readline().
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
            # Partial escape/UTF-8/paste sequence: extend deadline so remaining bytes complete cleanly
            deadline = max(deadline, time.monotonic() + self._key_decoder.esc_timeout)
        return None

    def _wizard_save_custom(self):
        snap = self.engine.get_snapshot()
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
        try:
            save_custom_preset(
                name=clean_name,
                base=snap["base"],
                variant=snap["variant"],
                modifiers=ModifierSpec.from_dict(snap["modifiers"]),
                description=desc or "",
            )
            self.ui.notice = f"Saved custom preset '{clean_name}' -> config/custom_presets.json"
        except (ValueError, ConfigLoadError, OSError) as exc:
            self.ui.notice = f"Save failed: {exc}"

    def _wizard_add_cue(self):
        snap = self.engine.get_snapshot()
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
                save_playlist(pname, desc or "", [cue], loop=True)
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
        snap = self.engine.get_snapshot()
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
        try:
            try:
                result = wizard_mod.run_wizard(
                    track=track,
                    skip_lan_probe=not self.engine.live,
                    before_deploy=self._release_live_for_deploy,
                    runtime_dir=self.runtime_dir,
                )
            except TypeError:
                # Compatibility with monkeypatched mocks that don't accept runtime_dir
                result = wizard_mod.run_wizard(
                    track=track,
                    skip_lan_probe=not self.engine.live,
                    before_deploy=self._release_live_for_deploy,
                )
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
        if deployed:
            # Never re-claim live streaming after handing ownership to daemon/LaunchAgent
            self._release_live_for_deploy()

        try:
            if result.get("kind") == "playlist" and result.get("playlist"):
                self.engine.start_playlist(result["playlist"], emit_stderr=False)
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
                    emit_stderr=False,
                )
                self.ui.tab = "presets"
                if deployed:
                    self.ui.notice = f"Deployed {deployed} for '{result['preset']}' — TUI in safe preview mode"
                else:
                    self.ui.notice = f"Wizard applied '{result['preset']}' ({self.ui.fade_sec:.1f}s xfade)"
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
        try:
            if cmd in ("play", "load") and arg:
                self.engine.load_preset(arg, transition_sec=self.ui.fade_sec, emit_stderr=False)
                self.ui.notice = f"Crossfading to '{arg}'"
            elif cmd in ("playlist", "orch", "orchestrate") and arg:
                self.engine.start_playlist(arg, emit_stderr=False)
                self.ui.notice = f"Started orchestration '{arg}'"
            elif cmd == "variant" and arg:
                snap = self.engine.get_snapshot()
                self.engine.load_preset(
                    snap["base"],
                    variant=arg,
                    modifiers=ModifierSpec.from_dict(snap["modifiers"]),
                    transition_sec=self.ui.fade_sec,
                    emit_stderr=False,
                )
                self.ui.notice = f"Variant -> {arg}"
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
                snap = self.engine.get_snapshot()
                clean_name = validate_identifier(arg, kind="preset")
                save_custom_preset(clean_name, snap["base"], snap["variant"], ModifierSpec.from_dict(snap["modifiers"]))
                self.ui.notice = f"Saved custom preset '{clean_name}'"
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
            snap = self.engine.get_snapshot()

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
                self.engine.next_cue(emit_stderr=False)
            elif key == "N":
                self.engine.prev_cue(emit_stderr=False)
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
