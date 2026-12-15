"""
Shared terminal ANSI palette, Unicode display-width primitives, widgets, and KeyDecoder (L4).

Single source of truth for terminal styling, ANSI/Unicode width calculation,
TrueColor tube/slider widgets, daemon telemetry formatting, and incremental raw
escape-sequence decoding — shared across cli/tui_view.py, cli/tui.py, cli/wizard.py,
and cli/studio_cli.py with zero circular imports.
"""

import re
import time
import unicodedata
from typing import List, Optional, Tuple

from lib.lan_color import clamp, hsb_to_rgb

# ANSI helpers & canonical Studio palette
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


_visible_pad = visible_pad


# ---------------------------------------------------------------------------
# Color, Widget & Telemetry Formatters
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


def format_daemon_telemetry_lines(
    telem: dict,
    cols: Optional[int] = None,
    indent: str = "",
    include_modifiers: bool = True,
) -> List[str]:
    """Format live daemon IPC telemetry consistently for both CLI status and Wizard Track 4."""
    cstate = sanitize_display_text(str(telem.get("connection_state") or "waiting").upper())
    paused_s = f" {FG_AMBER}[PAUSED]{RESET}" if telem.get("paused") else ""
    var_s = f" [{sanitize_display_text(telem['variant'])}]" if telem.get("variant") else ""
    mods = telem.get("modifiers") or {}
    lines = [
        f"{indent}{BOLD}Detached Daemon (Live IPC):{RESET} {FG_GREEN}{cstate}{RESET}{paused_s} "
        f"(PID {telem.get('pid')}, up {telem.get('uptime_sec', 0.0):.1f}s, "
        f"{telem.get('fixtures_count', 0)} fixtures, {telem.get('packets_sent', 0)} pkts)"
    ]
    if include_modifiers:
        lines.append(
            f"{indent}  Active : {BOLD}{FG_WHITE}{sanitize_display_text(telem.get('preset'))}{RESET}{FG_CYAN}{var_s}{RESET}  "
            f"{DIM}bri={mods.get('brightness', 1.0)} spd={mods.get('speed', 1.0)} "
            f"hue={mods.get('hue_shift', 0):+.0f}° sat={mods.get('sat_scale', 1.0)} "
            f"K={mods.get('kelvin_offset', 0):+.0f} flip={mods.get('flip_vertical', False)} "
            f"mirror={mods.get('mirror_horizontal', False)}{RESET}"
        )
        if telem.get("playlist"):
            lines.append(
                f"{indent}  Cue    : {FG_CYAN}{sanitize_display_text(telem['playlist'])}{RESET} "
                f"{telem.get('cue_index', 0) + 1}/{telem.get('cue_total', 0)} "
                f"({telem.get('cue_remaining_sec', 0.0):.1f}s remaining)"
            )
    else:
        if telem.get("playlist"):
            lines.append(
                f"{indent}  Active: {FG_CYAN}{sanitize_display_text(telem['playlist'])}{RESET} "
                f"cue {telem.get('cue_index', 0) + 1}/{telem.get('cue_total', 0)} "
                f"({telem.get('cue_remaining_sec', 0.0):.1f}s left)"
            )
        else:
            lines.append(
                f"{indent}  Active: {BOLD}{sanitize_display_text(telem.get('preset'))}{RESET}{FG_CYAN}{var_s}{RESET}"
            )
    if cols is not None:
        return [visible_truncate(ln, cols) for ln in lines]
    return lines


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
            return "IGNORE"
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
                    keys.append("ESC")
                    self._state_ts = ts
                elif b < 0x80:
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
