"""
Pure responsive TUI state and dashboard frame renderer (L5).

Zero termios or TTY I/O: maps an engine snapshot + `StudioUIState` + `(cols, rows)`
to a width- and height-bounded 24-bit TrueColor frame string with per-line erase
(\\x1b[K), zero trailing newline, and clean 2-row help wrapping at 80x24.
"""

import os
from typing import List, Optional

from cli.term import (
    BG_SEL,
    BOLD,
    DIM,
    FG_AMBER,
    FG_CYAN,
    FG_GREEN,
    FG_MUTED,
    FG_WHITE,
    RESET,
    render_slider,
    render_tube_bar,
    sanitize_display_text,
    visible_pad,
    visible_truncate,
    visible_width,
)
from lib.fx_registry import (
    BUILTIN_PRESETS,
    get_custom_presets_path,
    get_playlists_path,
    load_custom_presets,
    load_playlists,
)
from lib.lan_color import clamp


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
                row_fit = f"{BG_SEL}{row_fit.replace(RESET, RESET + BG_SEL)}{RESET}"
            left_lines.append(row_fit)

        if not items:
            left_lines.append(f"  {DIM}(empty — press [e] to create){RESET}")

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
            if right_w >= 60:
                if rem_right >= 2:
                    right_lines.append("")
                right_lines.append(
                    f"{BOLD}{FG_AMBER}Actions:{RESET} [w] Save [e] Cue [x] Del [d] Deploy [W] Wiz [:] Cmd"
                )
            elif rem_right >= 2:
                if rem_right >= 3:
                    right_lines.append("")
                right_lines.append(f"{BOLD}{FG_AMBER}Actions:{RESET} [w] Save  [e] Cue  [x] Del")
                right_lines.append(f"         [d] Deploy  [W] Wiz  [:] Cmd")
            else:
                right_lines.append(f"{BOLD}{FG_AMBER}Act:{RESET} [w][e][x] [d]Dep [W]Wiz [:]Cmd")

        body_rows = min(body_budget, max(len(left_lines), len(right_lines)))
        for i in range(body_rows):
            l_txt = left_lines[i] if i < len(left_lines) else ""
            r_txt = right_lines[i] if i < len(right_lines) else ""
            body_lines.append(
                f"{visible_pad(l_txt, left_w)} {DIM}│{RESET} {visible_truncate(r_txt, right_w)}"
            )
    elif body_budget >= 1:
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
