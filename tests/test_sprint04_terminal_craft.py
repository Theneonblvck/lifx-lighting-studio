"""
Sprint 04 Verification Suite — Responsive 80x24+ TrueColor TUI, Hardened Raw
Key Decoder, Crash-Proof Actions/Modals, Live Daemon Telemetry, and Hardened
4-Track Guided Wizard.

All tests execute hermetically on stock macOS /usr/bin/python3 (3.9.6) stdlib
with LIFX_LOOPBACK_ONLY=1, isolated temporary LIFX_RUNTIME_DIR / LIFX_CONFIG_DIR,
zero LAN egress to 10.0.0.117/10.0.0.179, zero LaunchAgent mutations, and zero
mutations to user config/ or repo .runtime/.
"""

import ast
import fcntl
import io
import json
import os
import pty
import select
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from cli import deploy, tui, wizard
from lib import daemon_ipc, fx_registry, lan_engine
from tests.mock_lifx import MockLifxFixture
from tests._parallel import consume_pre_run, fork_heavy, pre_run_module

PYTHON = sys.executable


def _copy_seed_configs(cfg_dir: str):
    os.makedirs(cfg_dir, exist_ok=True)
    for fname in ("custom_presets.json", "playlists.json"):
        src = os.path.join(ROOT_DIR, "config", fname)
        if os.path.exists(src):
            shutil.copy2(src, os.path.join(cfg_dir, fname))


def _set_pty_winsize(fd: int, rows: int, cols: int):
    winsize = struct.pack("HHHH", rows, cols, 0, 0)
    fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)


def _drain_pty(master_fd: int, duration: float = 0.25) -> bytes:
    buf = bytearray()
    deadline = time.monotonic() + duration
    while time.monotonic() < deadline:
        rem = max(0.01, deadline - time.monotonic())
        r, _, _ = select.select([master_fd], [], [], min(0.04, rem))
        if not r:
            continue
        try:
            chunk = os.read(master_fd, 16384)
        except OSError:
            break
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def _wait_pty_until(master_fd: int, predicate, timeout: float = 4.0) -> bytes:
    buf = bytearray()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r, _, _ = select.select([master_fd], [], [], 0.04)
        if r:
            try:
                chunk = os.read(master_fd, 16384)
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
        if predicate(bytes(buf)):
            return bytes(buf)
    return bytes(buf)


def _extract_complete_frames(raw_bytes: bytes):
    """Extract rendered alt-screen frames framed by ESC[H ... ESC[J] (normalizing PTY ONLCR)."""
    txt = raw_bytes.decode("utf-8", errors="replace").replace("\r\n", "\n")
    frames = []
    start_marker = "\x1b[H"
    end_marker = "\x1b[J"
    pos = 0
    while True:
        s = txt.find(start_marker, pos)
        if s < 0:
            break
        e = txt.find(end_marker, s + len(start_marker))
        if e < 0:
            break
        frames.append(txt[s + len(start_marker) : e])
        pos = e + len(end_marker)
    return frames


def _loopback_cfg(targets=()):
    return lan_engine.TransportConfig(
        loopback_only=True,
        allow_broadcast=False,
        unicast_targets=tuple(targets),
        discovery_timeout=0.15,
    )


class TestSprint04LayoutAndWidth(unittest.TestCase):
    """S4-TUI-01 & S4-TUI-02: ANSI/Unicode width primitives & responsive frame bounds."""

    def test_tui01_ansi_unicode_width_truncation_and_sanitization(self):
        # CSI SGR & non-SGR escapes measure as 0 display width
        styled = f"{tui.FG_AMBER}{tui.BOLD}Hello{tui.RESET}\x1b[K"
        self.assertEqual(tui.visible_width(styled), 5)

        # Combining mark = width 0; wide CJK & Emoji = width 2
        self.assertEqual(tui.visible_width("e\u0301"), 1)
        self.assertEqual(tui.visible_width("夜の灯🔥"), 8)
        self.assertEqual(tui.visible_width(f"{tui.FG_CYAN}夜の灯🔥{tui.RESET}"), 8)

        # Never split a 2-column wide char at an odd/even truncation boundary
        tr4 = tui.visible_truncate("夜の灯", 4)
        self.assertLessEqual(tui.visible_width(tr4), 4)
        self.assertEqual(tr4, "夜…")
        self.assertEqual(tui.visible_width(tr4), 3)

        # Truncating styled text appends RESET so styling never bleeds
        tr_styled = tui.visible_truncate(f"{tui.FG_AMBER}夜の灯🔥extra{tui.RESET}", 5)
        self.assertLessEqual(tui.visible_width(tr_styled), 5)
        self.assertTrue(tr_styled.endswith(tui.RESET))

        # Exact padding with wide chars
        padded = tui.visible_pad(f"{tui.FG_WHITE}夜の灯{tui.RESET}", 10)
        self.assertEqual(tui.visible_width(padded), 10)

        # Sanitization strips ANSI escapes & raw C0/DEL control bytes
        dirty = "\x1b[2Jevil\r\n\t\x07\x1b[31mname\x7f"
        clean = tui.sanitize_display_text(dirty)
        self.assertNotIn("\x1b", clean)
        self.assertNotIn("\r", clean)
        self.assertNotIn("\n", clean)
        self.assertNotIn("\x07", clean)
        self.assertEqual(clean, "evil   name")

    def test_tui02_responsive_bounds_all_sizes_states_32z_and_80x24_legibility(self):
        if consume_pre_run(self):
            return
        with tempfile.TemporaryDirectory() as td:
            _copy_seed_configs(td)
            # Add a custom preset with wide Unicode + long description
            with open(os.path.join(td, "custom_presets.json"), "r", encoding="utf-8") as fh:
                cdata = json.load(fh)
            cdata["presets"]["夜の灯🔥_long_custom_variation_alpha"] = {
                "base": "solstice",
                "variant": "ember_lounge",
                "description": "Wide Unicode \x1b[31mcontrol\nattempt",
                "modifiers": fx_registry.ModifierSpec().to_dict(),
            }
            with open(os.path.join(td, "custom_presets.json"), "w", encoding="utf-8") as fh:
                json.dump(cdata, fh)

            saved_cfg = os.environ.get("LIFX_CONFIG_DIR")
            os.environ["LIFX_CONFIG_DIR"] = td
            try:
                eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
                eng.load_preset("solstice", variant="ember_lounge", transition_sec=0.0)
                eng.update_modifiers(kelvin_offset=-1500.0, hue_shift=-180.0, brightness=2.0)
                eng.step_frame(0.05)
                base_snap = eng.get_snapshot()

                # Build 32-zone variant snapshot as well
                snap_32 = dict(base_snap)
                snap_32["fixtures"] = [dict(f, zones_count=32) for f in base_snap["fixtures"]]
                snap_32["frames"] = {
                    ser: (zs + zs[:8])[:32] for ser, zs in base_snap["frames"].items()
                }

                sizes = [(80, 24), (96, 28), (120, 34), (132, 36), (70, 20), (50, 14), (40, 10)]
                scenarios = [
                    ("default_24z", base_snap, "presets", False, "", None, []),
                    (
                        "playlist_notice_daemon_24z",
                        dict(
                            base_snap,
                            playlist="evening_winddown_very_long_playlist_name",
                            cue_index=1,
                            cue_total=4,
                            cue_elapsed=32.0,
                            cue_duration=120.0,
                            xfading=True,
                            xfade_progress=0.47,
                        ),
                        "playlists",
                        False,
                        "Very long notice with 夜の灯🔥 wide chars and \x1b[31mANSI\nnewlines " * 3,
                        {"pid": 4242, "connection_state": "live", "playlist": "showcase_loop", "cue_index": 2, "cue_total": 5, "paused": False},
                        [],
                    ),
                    (
                        "help_external_32z",
                        dict(snap_32, paused=False),
                        "presets",
                        True,
                        "Saved custom look with long status message",
                        None,
                        [{"pid": 9991, "kind": "studio-daemon", "command": "python3 cli/studio_cli.py _daemon"}],
                    ),
                ]

                for label, snap, tab, show_help, notice, d_telem, ext in scenarios:
                    ui = tui.StudioUIState()
                    ui.tab = tab
                    ui.show_help = show_help
                    ui.notice = notice
                    ui.daemon_telemetry = d_telem
                    ui.external_streamers = ext
                    for cols, rows in sizes:
                        frame = tui.render_dashboard_frame(snap, ui, cols, rows)
                        self.assertFalse(frame.endswith("\n"), f"Trailing newline for {label} @ {cols}x{rows}")
                        lines = frame.split("\n")
                        self.assertLessEqual(len(lines), rows, f"Row overflow {len(lines)}>{rows} for {label} @ {cols}x{rows}")
                        for ln_idx, line in enumerate(lines):
                            self.assertTrue(line.endswith("\x1b[K"), f"Missing \\x1b[K line {ln_idx} for {label} @ {cols}x{rows}")
                            vw = tui.visible_width(line)
                            self.assertLessEqual(
                                vw, cols, f"Col overflow {vw}>{cols} on line {ln_idx} ({label} @ {cols}x{rows}): {line!r}"
                            )

                # Anti-gutting 80x24 legibility verification
                ui80 = tui.StudioUIState()
                frame80 = tui.render_dashboard_frame(base_snap, ui80, 80, 24)
                plain80 = tui._ANSI_RE.sub("", frame80)
                self.assertIn("LIFX STUDIO", plain80)
                self.assertIn("PREVIEW", plain80)
                self.assertIn("TOP", plain80)
                self.assertIn("BOT", plain80)
                # Rich 2-cell-per-zone 24z bar fits at 80x24 (48 full block glyphs per tube)
                self.assertIn("█" * 48, plain80)
                self.assertIn("\x1b[38;2;", frame80)
                for preset_name in fx_registry.BUILTIN_PRESETS.keys():
                    self.assertIn(preset_name, plain80, f"Built-in '{preset_name}' not visible at 80x24")
                for ctl in ("Brightness", "Speed", "Hue Shift", "Saturation", "Kelvin Off", "Crossfade", "Variant:", "Flip:", "Mirror:", "[b/B]", "[k/K]", "1-9"):
                    self.assertIn(ctl, plain80, f"Control '{ctl}' missing at 80x24")

                # Truthful connection badges (LIVE / WAIT / RECONN / PAUSED)
                for st_name, expect_tok in (("live", "LIVE"), ("waiting", "WAIT"), ("reconnecting", "RECONN")):
                    s_live = dict(base_snap, live=True, live_connected=(st_name == "live"), connection_state=st_name)
                    p_txt = tui._ANSI_RE.sub("", tui.render_dashboard_frame(s_live, ui80, 80, 24))
                    self.assertIn(expect_tok, p_txt)
                p_pause = tui._ANSI_RE.sub("", tui.render_dashboard_frame(dict(base_snap, paused=True), ui80, 80, 24))
                self.assertIn("PAUSED", p_pause)
            finally:
                if saved_cfg is None:
                    os.environ.pop("LIFX_CONFIG_DIR", None)
                else:
                    os.environ["LIFX_CONFIG_DIR"] = saved_cfg


class TestSprint04KeyDecoderAndNavigation(unittest.TestCase):
    """S4-KEY-01 & S4-KEY-02: Hardened raw escape/UTF-8 decoder & full catalog navigation."""

    def test_key01_decoder_burst_split_byte_utf8_and_unterminated_recovery(self):
        cases = [
            (b"\x1b[A", ["UP"]),
            (b"\x1b[B", ["DOWN"]),
            (b"\x1b[C", ["RIGHT"]),
            (b"\x1b[D", ["LEFT"]),
            (b"\x1bOA", ["UP"]),
            (b"\x1bOB", ["DOWN"]),
            (b"\x1bOH", ["HOME"]),
            (b"\x1bOF", ["END"]),
            (b"\x1b[H", ["HOME"]),
            (b"\x1b[F", ["END"]),
            (b"\x1b[1~", ["HOME"]),
            (b"\x1b[4~", ["END"]),
            (b"\x1b[7~", ["HOME"]),
            (b"\x1b[8~", ["END"]),
            (b"\x1b[5~", ["PGUP"]),
            (b"\x1b[6~", ["PGDN"]),
            (b"\x1b[3~", ["DELETE"]),
            (b"\x1b[2~", ["INSERT"]),
            (b"\x1b[Z", ["BACKTAB"]),
            # Modified CSI & function keys: zero digit/~ leakage
            (b"\x1b[1;2A", ["IGNORE"]),
            (b"\x1b[1;5C", ["IGNORE"]),
            (b"\x1bOP\x1bOQ\x1bOR\x1bOS", ["IGNORE", "IGNORE", "IGNORE", "IGNORE"]),
            (b"\x1b[15~\x1b[24~", ["IGNORE", "IGNORE"]),
            # SGR mouse & X10 mouse containing hotkeys 'q', 'd', '1'
            (b"\x1b[<0;12;5M\x1b[<64;40;10m", ["IGNORE", "IGNORE"]),
            (b"\x1b[M q1\x1b[Md1q", ["IGNORE", "IGNORE"]),
            # Bracketed paste containing hotkeys -> single IGNORE, zero leaked chars
            (b"\x1b[200~q123d0x\x1b[201~", ["IGNORE"]),
            # Alt+key & Alt+UTF8
            (b"\x1bq\x1b1\x1b" + "🔥".encode("utf-8"), ["IGNORE", "IGNORE", "IGNORE"]),
            # Multi-byte UTF-8 (2-, 3-, 4-byte)
            ("é—🔥".encode("utf-8"), ["é", "—", "🔥"]),
            # Truncated UTF-8 followed immediately by valid hotkey 'q'
            (b"\xe2\x80q", ["q"]),
        ]

        # 1. Burst delivery
        for raw, expected in cases:
            dec = tui.KeyDecoder()
            out = dec.feed(raw, now=1.0)
            out.extend(dec.flush_timeouts(now=2.0))
            self.assertEqual(out, expected, f"Burst mismatch for {raw!r}: {out}")

        # 2. 1-byte-at-a-time split delivery (explicitly covering \x1b[3~, SGR mouse, paste, 4B UTF-8)
        for raw, expected in cases:
            dec = tui.KeyDecoder()
            out = []
            t = 1.0
            for byte_val in raw:
                out.extend(dec.feed(bytes([byte_val]), now=t))
                t += 0.002
            out.extend(dec.flush_timeouts(now=t + 0.5))
            self.assertEqual(out, expected, f"Split-byte mismatch for {raw!r}: {out}")

        # 3. Standalone ESC resolves cleanly on esc_timeout
        dec_esc = tui.KeyDecoder(esc_timeout=0.025)
        self.assertEqual(dec_esc.feed(b"\x1b", now=1.0), [])
        self.assertEqual(dec_esc.flush_timeouts(now=1.03), ["ESC"])

        # 4. Orphaned/unterminated bracketed paste recovers via idle_timeout AND max_seq_bytes
        dec_orphan = tui.KeyDecoder(idle_timeout=0.10, max_seq_bytes=128)
        self.assertEqual(dec_orphan.feed(b"\x1b[200~q123d", now=1.0), [])
        self.assertTrue(dec_orphan.in_sequence)
        self.assertEqual(dec_orphan.flush_timeouts(now=1.15), ["IGNORE"])
        self.assertFalse(dec_orphan.in_sequence)
        self.assertEqual(dec_orphan.feed(b"q", now=1.16), ["q"])

        # Buffer-cap recovery on runaway paste without end marker
        dec_cap = tui.KeyDecoder(idle_timeout=0.10, max_seq_bytes=64)
        out_cap = dec_cap.feed(b"\x1b[200~" + (b"x" * 64) + b"q", now=1.0)
        self.assertEqual(out_cap, ["IGNORE", "q"])

        # Orphaned truncated CSI recovers cleanly
        dec_csi = tui.KeyDecoder(idle_timeout=0.10)
        self.assertEqual(dec_csi.feed(b"\x1b[1;2", now=1.0), [])
        self.assertEqual(dec_csi.flush_timeouts(now=1.15), ["IGNORE"])
        self.assertEqual(dec_csi.feed(b"q", now=1.16), ["q"])

    def test_key02_catalog_navigation_and_viewport_scroll(self):
        with tempfile.TemporaryDirectory() as td:
            _copy_seed_configs(td)
            # Seed enough custom presets so list exceeds 80x24 viewport
            for i in range(10):
                fx_registry.save_custom_preset(
                    f"nav_fx_{i:02d}", "solstice", "hearth", fx_registry.ModifierSpec(), config_dir=td
                )
            saved_cfg = os.environ.get("LIFX_CONFIG_DIR")
            os.environ["LIFX_CONFIG_DIR"] = td
            try:
                eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
                eng.load_preset("solstice", variant="hearth", transition_sec=0.0)
                ctrl = tui.InteractiveStudioTUI(eng, runtime_dir=td)
                try:
                    items = ctrl.ui.catalog_items()
                    self.assertGreaterEqual(len(items), 19)
                    ctrl.ui.last_page_size = 6

                    # END, HOME, PGDN, PGUP, UP, DOWN
                    ctrl.handle_key("END")
                    self.assertEqual(ctrl.ui.cursor, len(items) - 1)
                    # Render at 80x24 -> highlighted bottom item must appear in viewport
                    plain_end = tui._ANSI_RE.sub("", tui.render_dashboard_frame(eng.get_snapshot(), ctrl.ui, 80, 24))
                    self.assertIn(items[-1]["name"], plain_end)

                    ctrl.handle_key("HOME")
                    self.assertEqual(ctrl.ui.cursor, 0)
                    ctrl.handle_key("PGDN")
                    self.assertGreater(ctrl.ui.cursor, 0)
                    pos_after_pgdn = ctrl.ui.cursor
                    ctrl.handle_key("PGUP")
                    self.assertLess(ctrl.ui.cursor, pos_after_pgdn)

                    # Tab & BACKTAB toggle Presets <-> Playlists
                    ctrl.handle_key("\t")
                    self.assertEqual(ctrl.ui.tab, "playlists")
                    ctrl.handle_key("BACKTAB")
                    self.assertEqual(ctrl.ui.tab, "presets")

                    # 1..9 jump directly to all 9 built-in presets
                    keys = list(fx_registry.BUILTIN_PRESETS.keys())
                    self.assertEqual(len(keys), 9)
                    for idx, pname in enumerate(keys, start=1):
                        ctrl.handle_key(str(idx))
                        self.assertEqual(eng.get_snapshot()["preset"], pname)
                        self.assertEqual(ctrl.ui.cursor, idx - 1)

                    # Enter loads selected custom preset cleanly
                    ctrl.handle_key("END")
                    target_custom = items[-1]["name"]
                    ctrl.handle_key("\r")
                    self.assertEqual(eng.get_snapshot()["preset"], target_custom)
                finally:
                    ctrl.close_live_lock()
            finally:
                if saved_cfg is None:
                    os.environ.pop("LIFX_CONFIG_DIR", None)
                else:
                    os.environ["LIFX_CONFIG_DIR"] = saved_cfg


class TestSprint04CrashProofOpsAndDaemonAwareness(unittest.TestCase):
    """S4-OPS-01 & S4-TUI-04 (#4): Atomic playlists, corrupt JSON isolation & exception restore."""

    def test_ops01_atomic_broken_playlist_corrupt_json_modals_and_commands(self):
        if consume_pre_run(self):
            return
        with tempfile.TemporaryDirectory() as td:
            cdir = os.path.join(td, "cfg")
            rdir = os.path.join(td, "rt")
            _copy_seed_configs(cdir)
            # Add a playlist with broken cue #0 and another with valid cue #0 + broken cue #1
            fx_registry.save_playlist(
                "broken_head",
                "Broken first cue",
                [{"preset": "deleted_ghost_fx", "duration_sec": 30, "transition_sec": 2}],
                loop=True,
                config_dir=cdir,
            )
            fx_registry.save_playlist(
                "broken_second",
                "Broken second cue",
                [
                    {"preset": "solstice", "variant": "hearth", "duration_sec": 3.0, "transition_sec": 1.0},
                    {"preset": "deleted_ghost_fx", "duration_sec": 30, "transition_sec": 2},
                ],
                loop=True,
                config_dir=cdir,
            )

            saved_cfg = os.environ.get("LIFX_CONFIG_DIR")
            os.environ["LIFX_CONFIG_DIR"] = cdir
            try:
                eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
                eng.load_preset("afterglow", variant="lowtide", transition_sec=0.0)
                eng.step_frame(0.05)

                # 1. Atomic start_playlist failure leaves active_slot & playlist state untouched
                with self.assertRaises(ValueError):
                    eng.start_playlist("broken_head")
                snap_after = eng.get_snapshot()
                self.assertEqual(snap_after["preset"], "afterglow")
                self.assertEqual(snap_after["variant"], "lowtide")
                self.assertIsNone(snap_after["playlist"])
                self.assertEqual(snap_after["cue_total"], 0)
                # Subsequent step_frame continues cleanly
                self.assertTrue(eng.step_frame(0.05))

                # 2. Valid cue #0 -> broken cue #1: next_cue raises without corrupting cue_index;
                # auto-advance in step_frame recovers cleanly without crashing!
                eng.start_playlist("broken_second")
                self.assertEqual(eng.get_snapshot()["cue_index"], 0)
                with self.assertRaises(ValueError):
                    eng.next_cue()
                self.assertEqual(eng.get_snapshot()["cue_index"], 0)
                self.assertEqual(eng.get_snapshot()["preset"], "solstice")

                # Force cue auto-advance over broken cue #1 -> skips cleanly back to valid cue #0
                eng.cue_elapsed = eng.cue_duration + 0.1
                frames = eng.step_frame(0.05)
                self.assertTrue(frames)
                self.assertEqual(eng.get_snapshot()["preset"], "solstice")

                # 3. TUI handle_key on broken playlist / broken cue never crashes
                ctrl = tui.InteractiveStudioTUI(eng, runtime_dir=rdir)
                try:
                    ctrl.ui.tab = "playlists"
                    pl_items = ctrl.ui.catalog_items()
                    bh_idx = next(i for i, it in enumerate(pl_items) if it["name"] == "broken_head")
                    ctrl.ui.cursor = bh_idx
                    self.assertTrue(ctrl.handle_key("\r"))
                    self.assertIn("Error:", ctrl.ui.notice)

                    self.assertTrue(ctrl.handle_key("n"))
                    self.assertIn("Error:", ctrl.ui.notice)

                    # 4. Command bar rejects NaN/Inf/unknowns cleanly without corrupting modifiers
                    for bad_cmd in (
                        "bri nan",
                        "spd inf",
                        "hue nan",
                        "sat inf",
                        "kelvin nan",
                        "fade nan",
                        "fade inf",
                        "play nonexistent_fx",
                        "playlist nonexistent_pl",
                        "variant bogus_var",
                        "save 123",
                    ):
                        ctrl._run_command_bar(raw_override=bad_cmd)
                        self.assertIn("error", ctrl.ui.notice.lower(), f"Expected error for :{bad_cmd}")
                    mods = eng.get_snapshot()["modifiers"]
                    self.assertAlmostEqual(mods["brightness"], 1.0, places=3)
                    self.assertGreaterEqual(ctrl.ui.fade_sec, 0.5)

                    # 5. [w] save & [e] add-cue upfront validation (invalid IDs & non-finite timings)
                    with mock.patch.object(ctrl, "_prompt_line", side_effect=["123"]):
                        ctrl._wizard_save_custom()
                    self.assertIn("failed", ctrl.ui.notice.lower())

                    with mock.patch.object(ctrl, "_prompt_line", side_effect=["bad:name"]):
                        ctrl._wizard_add_cue()
                    self.assertIn("invalid", ctrl.ui.notice.lower())

                    with mock.patch.object(ctrl, "_prompt_line", side_effect=["good_pl", "nan", "6"]):
                        ctrl._wizard_add_cue()
                    self.assertIn("invalid", ctrl.ui.notice.lower())

                    with mock.patch.object(ctrl, "_prompt_line", side_effect=["good_pl", "60", "inf"]):
                        ctrl._wizard_add_cue()
                    self.assertIn("invalid", ctrl.ui.notice.lower())

                    # 6. Corrupt custom_presets.json & playlists.json -> ZERO stderr spam in render loop
                    # and non-clobbering refusal on [w], [e], [x]!
                    cp_path = os.path.join(cdir, "custom_presets.json")
                    pl_path = os.path.join(cdir, "playlists.json")
                    corrupt_bytes = b"{broken json !!"
                    with open(cp_path, "wb") as fh:
                        fh.write(corrupt_bytes)
                    with open(pl_path, "wb") as fh:
                        fh.write(corrupt_bytes)

                    err_buf = io.StringIO()
                    with redirect_stderr(err_buf):
                        ctrl.ui.tab = "presets"
                        frame_c = tui.render_dashboard_frame(eng.get_snapshot(), ctrl.ui, 80, 24)
                        ctrl.ui.tab = "playlists"
                        tui.render_dashboard_frame(eng.get_snapshot(), ctrl.ui, 80, 24)
                        # Finding 2 regression: n/N cue stepping, v variant cycling & step_frame auto-advance
                        # under corrupt custom_presets.json must emit ZERO stderr over alt-screen!
                        ctrl.handle_key("n")
                        ctrl.handle_key("N")
                        ctrl.handle_key("v")
                        eng.cue_elapsed = eng.cue_duration + 0.1
                        eng.step_frame(0.05)
                    self.assertEqual(err_buf.getvalue(), "", "Corrupt JSON leaked stderr onto alt-screen!")
                    self.assertIn("solstice", tui._ANSI_RE.sub("", frame_c))
                    self.assertTrue(ctrl.ui.notice)

                    with mock.patch.object(ctrl, "_prompt_line", side_effect=["valid_save_fx", "desc"]):
                        ctrl._wizard_save_custom()
                    self.assertIn("failed", ctrl.ui.notice.lower())
                    with open(cp_path, "rb") as fh:
                        self.assertEqual(fh.read(), corrupt_bytes)

                    with mock.patch.object(ctrl, "_prompt_line", side_effect=["valid_pl", "60", "6", "desc"]):
                        ctrl._wizard_add_cue()
                    self.assertIn("failed", ctrl.ui.notice.lower())
                    with open(pl_path, "rb") as fh:
                        self.assertEqual(fh.read(), corrupt_bytes)
                finally:
                    ctrl.close_live_lock()
            finally:
                if saved_cfg is None:
                    os.environ.pop("LIFX_CONFIG_DIR", None)
                else:
                    os.environ["LIFX_CONFIG_DIR"] = saved_cfg

    def test_tui04_inproc_pty_exception_and_signal_handler_restoration(self):
        if consume_pre_run(self):
            return
        with tempfile.TemporaryDirectory() as td:
            master_fd, slave_fd = pty.openpty()
            _set_pty_winsize(slave_fd, 24, 80)
            orig_termios = termios.tcgetattr(slave_fd)
            orig_sigterm = signal.getsignal(signal.SIGTERM)
            orig_sigwinch = signal.getsignal(signal.SIGWINCH) if hasattr(signal, "SIGWINCH") else None

            eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
            eng.load_preset("solstice", variant="hearth", transition_sec=0.0)
            ctrl = tui.InteractiveStudioTUI(eng, runtime_dir=td)

            slave_in = os.fdopen(os.dup(slave_fd), "r", encoding="utf-8", closefd=True)
            slave_out = os.fdopen(os.dup(slave_fd), "w", encoding="utf-8", closefd=True)
            captured = bytearray()
            drain_stop = threading.Event()

            def _drain_master():
                while not drain_stop.is_set():
                    r, _, _ = select.select([master_fd], [], [], 0.02)
                    if not r:
                        continue
                    try:
                        chunk = os.read(master_fd, 16384)
                    except OSError:
                        break
                    if not chunk:
                        break
                    captured.extend(chunk)

            drainer = threading.Thread(target=_drain_master, daemon=True)
            drainer.start()
            try:
                call_n = {"n": 0}
                real_render = tui.render_dashboard_frame

                def _boom_on_second(snap, ui, cols, rows):
                    call_n["n"] += 1
                    if call_n["n"] >= 2:
                        raise RuntimeError("simulated render crash")
                    return real_render(snap, ui, cols, rows)

                with mock.patch.object(sys, "stdin", slave_in), \
                     mock.patch.object(sys, "stdout", slave_out), \
                     mock.patch.object(tui, "render_dashboard_frame", side_effect=_boom_on_second), \
                     mock.patch.object(ctrl, "_read_key", return_value="b"):
                    with self.assertRaises(RuntimeError):
                        ctrl.run()

                # Verify idempotent second _leave_raw() does not raise
                ctrl._leave_raw()

                # Allow drainer to collect final restore bytes
                deadline = time.monotonic() + 1.0
                while time.monotonic() < deadline and b"\x1b[?1049l" not in captured:
                    time.sleep(0.02)
                drain_stop.set()
                drainer.join(timeout=1.0)
                out_bytes = bytes(captured) + _drain_pty(master_fd, duration=0.05)
                self.assertIn(b"\x1b[?25h", out_bytes)
                self.assertIn(b"\x1b[?1049l", out_bytes)
                after_termios = termios.tcgetattr(slave_fd)
                pendin = getattr(termios, "PENDIN", 0)
                self.assertEqual(after_termios[:3], orig_termios[:3])
                self.assertEqual(after_termios[3] & ~pendin, orig_termios[3] & ~pendin)
                self.assertEqual(after_termios[6], orig_termios[6])
                self.assertIs(signal.getsignal(signal.SIGTERM), orig_sigterm)
                if hasattr(signal, "SIGWINCH"):
                    self.assertIs(signal.getsignal(signal.SIGWINCH), orig_sigwinch)
                self.assertFalse(os.path.exists(ctrl._live_lock.path))
                self.assertFalse(eng._thread.is_alive())

                # Also verify unexpected exception inside _prompt_line restores terminal cleanly
                captured.clear()
                drain_stop.clear()
                drainer2 = threading.Thread(target=_drain_master, daemon=True)
                drainer2.start()
                try:
                    with mock.patch.object(sys, "stdin", slave_in), \
                         mock.patch.object(sys, "stdout", slave_out), \
                         mock.patch.object(ctrl, "_read_cooked_line", side_effect=RuntimeError("prompt crash")):
                        ctrl._enter_raw()
                        try:
                            with self.assertRaises(RuntimeError):
                                ctrl._prompt_line("Crash prompt")
                        finally:
                            ctrl._leave_raw()
                    deadline2 = time.monotonic() + 1.0
                    while time.monotonic() < deadline2 and b"\x1b[?1049l" not in captured:
                        time.sleep(0.02)
                finally:
                    drain_stop.set()
                    drainer2.join(timeout=1.0)
                self.assertIn(b"\x1b[?25h", bytes(captured))
                self.assertIn(b"\x1b[?1049l", bytes(captured))
                after_p = termios.tcgetattr(slave_fd)
                self.assertEqual(after_p[3] & ~pendin, orig_termios[3] & ~pendin)
            finally:
                drain_stop.set()
                drainer.join(timeout=1.0)
                slave_in.close()
                slave_out.close()
                os.close(slave_fd)
                os.close(master_fd)
                ctrl.close_live_lock()
                eng.stop()


def setUpModule():
    pre_run_module(__name__, max_workers=2)


class TestSprint04RealPTYAndWizardSuite(unittest.TestCase):
    """Parallelized real-PTY TUI, hostile fuzz, restore, live daemon IPC & 4-track Wizard."""

    @fork_heavy(priority=115)
    def test_pty_parallel_tui_resize_fuzz_restore_daemon_and_wizard_4_tracks(self):
        if consume_pre_run(self):
            return
        errors = []

        # Worker 1: Real 80x24 PTY + TIOCSWINSZ/SIGWINCH resize + hostile fuzz + normal quit
        def _worker_pty_resize_and_fuzz():
            try:
                with tempfile.TemporaryDirectory() as td:
                    rdir = os.path.join(td, "rt")
                    cdir = os.path.join(td, "cfg")
                    _copy_seed_configs(cdir)
                    env = os.environ.copy()
                    env["LIFX_RUNTIME_DIR"] = rdir
                    env["LIFX_CONFIG_DIR"] = cdir
                    env["LIFX_LOOPBACK_ONLY"] = "1"
                    env["TERM"] = "xterm-256color"

                    master_fd, slave_fd = pty.openpty()
                    _set_pty_winsize(slave_fd, 24, 80)
                    orig_attr = termios.tcgetattr(slave_fd)
                    proc = subprocess.Popen(
                        [PYTHON, os.path.join(ROOT_DIR, "cli/studio_cli.py"), "--preview", "--preset", "solstice"],
                        cwd=ROOT_DIR,
                        env=env,
                        stdin=slave_fd,
                        stdout=slave_fd,
                        stderr=slave_fd,
                        close_fds=True,
                    )
                    try:
                        raw80 = _wait_pty_until(
                            master_fd,
                            lambda b: len(_extract_complete_frames(b)) >= 1,
                            timeout=7.0,
                        )
                        frames80 = _extract_complete_frames(raw80)
                        self.assertGreaterEqual(len(frames80), 1, "No complete 80x24 PTY frame captured")
                        f80 = frames80[-1]
                        self.assertFalse(f80.endswith("\n"))
                        lines80 = f80.split("\n")
                        self.assertLessEqual(len(lines80), 24)
                        self.assertTrue(all(l.endswith("\x1b[K") for l in lines80))
                        self.assertLessEqual(max(tui.visible_width(l) for l in lines80), 80)
                        plain80 = tui._ANSI_RE.sub("", f80)
                        self.assertIn("TOP", plain80)
                        self.assertIn("BOT", plain80)

                        # Live TIOCSWINSZ + SIGWINCH resizes: 80x24 -> 120x34 -> 60x18 -> 80x24
                        for r_rows, r_cols in ((34, 120), (18, 60), (24, 80)):
                            _drain_pty(master_fd, duration=0.05)
                            _set_pty_winsize(slave_fd, r_rows, r_cols)
                            proc.send_signal(signal.SIGWINCH)
                            expected_rule = "─" * min(r_cols, 132)
                            raw_r = _wait_pty_until(
                                master_fd,
                                lambda b, er=expected_rule: any(
                                    any(ln == er for ln in tui._ANSI_RE.sub("", f).split("\n"))
                                    for f in _extract_complete_frames(b)
                                ),
                                timeout=4.0,
                            )
                            rframes = _extract_complete_frames(raw_r)
                            self.assertTrue(rframes, f"No frame after resize to {r_cols}x{r_rows}")
                            fr = rframes[-1]
                            flines = fr.split("\n")
                            self.assertLessEqual(len(flines), r_rows, f"Resize {r_cols}x{r_rows} row overflow")
                            self.assertLessEqual(
                                max(tui.visible_width(l) for l in flines),
                                r_cols,
                                f"Resize {r_cols}x{r_rows} col overflow",
                            )
                            self.assertTrue(all(l.endswith("\x1b[K") for l in flines))

                        # Hostile escape/mouse/paste/UTF-8 fuzz burst (must NOT quit or switch preset!)
                        fuzz = (
                            b"\x1b[3~"
                            b"\x1b[5~"
                            b"\x1b[6~"
                            b"\x1b[H"
                            b"\x1b[F"
                            b"\x1b[15~"
                            b"\x1b[24~"
                            b"\x1b[<0;12;5M"
                            b"\x1b[M q1"
                            b"\x1b[200~q123d0x\x1b[201~"
                            + "é—🔥".encode("utf-8")
                        )
                        os.write(master_fd, fuzz)
                        raw_fuzz = _wait_pty_until(
                            master_fd,
                            lambda b: b"velvet_hearth" in b and len(_extract_complete_frames(b)) >= 2,
                            timeout=4.0,
                        )
                        self.assertIsNone(proc.poll(), "TUI exited prematurely during hostile escape fuzz!")
                        fuzz_frames = _extract_complete_frames(raw_fuzz)
                        if fuzz_frames:
                            # Still on solstice (stray digits 1-9 inside F5/F12/mouse/paste did NOT fire)
                            hdr_line = tui._ANSI_RE.sub("", fuzz_frames[-1].split("\n")[0])
                            self.assertIn("solstice", hdr_line)

                        # Finding 1 regression: coalesced modal command burst `b":bri 0.8\r"` must NOT be
                        # stolen by _read_key() or hang _prompt_line(); updates brightness to 0.80x cleanly!
                        os.write(master_fd, b":bri 0.8\r")
                        out_cmd = _wait_pty_until(master_fd, lambda b: b"0.80x" in b, timeout=4.0)
                        self.assertIn(b"0.80x", out_cmd, "Coalesced ':bri 0.8\\r' modal burst failed or hung")

                        # Orphaned/unterminated paste (no \x1b[201~) recovers cleanly after idle_timeout=0.12s
                        os.write(master_fd, b"\x1b[200~q999")
                        _drain_pty(master_fd, duration=0.30)
                        self.assertIsNone(proc.poll(), "Orphaned paste caused premature TUI exit!")

                        # Real 'q' now exits cleanly and restores terminal (proving orphaned paste didn't wedge!)
                        os.write(master_fd, b"q")
                        tail = _wait_pty_until(master_fd, lambda b: b"\x1b[?1049l" in b, timeout=3.0)
                        proc.wait(timeout=3.0)
                        self.assertEqual(proc.returncode, 0)
                        self.assertIn(b"\x1b[?25h", tail)
                        self.assertIn(b"\x1b[?1049l", tail)
                        after_attr = termios.tcgetattr(slave_fd)
                        self.assertEqual(bool(after_attr[3] & termios.ICANON), bool(orig_attr[3] & termios.ICANON))
                        self.assertEqual(bool(after_attr[3] & termios.ECHO), bool(orig_attr[3] & termios.ECHO))
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=2.0)
                        os.close(slave_fd)
                        os.close(master_fd)
            except Exception as exc:
                errors.append(("pty_resize_and_fuzz", exc))

        # Worker 2a & 2b: Ctrl+C and SIGTERM-in-modal terminal restoration (run concurrently!)
        def _run_pty_exit_mode(mode: str):
            try:
                with tempfile.TemporaryDirectory() as td:
                    rdir = os.path.join(td, "rt")
                    cdir = os.path.join(td, "cfg")
                    _copy_seed_configs(cdir)
                    env = os.environ.copy()
                    env["LIFX_RUNTIME_DIR"] = rdir
                    env["LIFX_CONFIG_DIR"] = cdir
                    env["LIFX_LOOPBACK_ONLY"] = "1"
                    env["TERM"] = "xterm-256color"

                    master_fd, slave_fd = pty.openpty()
                    _set_pty_winsize(slave_fd, 24, 80)
                    orig_attr = termios.tcgetattr(slave_fd)
                    proc = subprocess.Popen(
                        [PYTHON, os.path.join(ROOT_DIR, "cli/studio_cli.py"), "--preview"],
                        cwd=ROOT_DIR,
                        env=env,
                        stdin=slave_fd,
                        stdout=slave_fd,
                        stderr=slave_fd,
                        close_fds=True,
                    )
                    try:
                        _wait_pty_until(master_fd, lambda b: len(_extract_complete_frames(b)) >= 1, timeout=7.0)
                        if mode == "ctrl_c":
                            os.write(master_fd, b"\x03")
                        else:
                            # Enter ':' modal prompt, wait for cursor show, then send SIGTERM
                            os.write(master_fd, b":")
                            _wait_pty_until(master_fd, lambda b: b"\x1b[?25h" in b, timeout=2.0)
                            proc.send_signal(signal.SIGTERM)
                        tail = _wait_pty_until(
                            master_fd,
                            lambda b: b"\x1b[?1049l" in b and proc.poll() is not None,
                            timeout=3.0,
                        )
                        proc.wait(timeout=2.0)
                        self.assertEqual(proc.returncode, 0, f"{mode} exit={proc.returncode}")
                        self.assertIn(b"\x1b[?25h", tail, f"{mode} missing cursor show")
                        self.assertIn(b"\x1b[?1049l", tail, f"{mode} missing alt-screen exit")
                        after_attr = termios.tcgetattr(slave_fd)
                        self.assertEqual(bool(after_attr[3] & termios.ICANON), bool(orig_attr[3] & termios.ICANON))
                        self.assertEqual(bool(after_attr[3] & termios.ECHO), bool(orig_attr[3] & termios.ECHO))
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=2.0)
                        os.close(slave_fd)
                        os.close(master_fd)
            except Exception as exc:
                errors.append((f"pty_{mode}", exc))

        # Worker 3: Live loopback daemon IPC in TUI banner + Track 4 Wizard deploy on real 80x24 PTY
        def _worker_daemon_ipc_tui_and_wizard_deploy():
            try:
                with tempfile.TemporaryDirectory() as td, \
                     MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx, \
                     MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
                    rdir = os.path.join(td, "rt")
                    cdir = os.path.join(td, "cfg")
                    _copy_seed_configs(cdir)
                    env = os.environ.copy()
                    env["LIFX_RUNTIME_DIR"] = rdir
                    env["LIFX_CONFIG_DIR"] = cdir
                    env["LIFX_LOOPBACK_ONLY"] = "1"
                    env["LIFX_DISCOVERY_TARGETS"] = f"127.0.0.1:{top_fx.port},127.0.0.1:{bot_fx.port}"
                    env["LIFX_DISCOVERY_TIMEOUT"] = "0.15"

                    dproc = subprocess.Popen(
                        [PYTHON, "-u", os.path.join(ROOT_DIR, "cli/studio_cli.py"), "_daemon", "--mode", "preset", "--target", "solstice", "--variant", "hearth", "--fps", "20"],
                        cwd=ROOT_DIR,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    try:
                        deadline = time.monotonic() + 7.0
                        telem = None
                        while time.monotonic() < deadline:
                            telem = daemon_ipc.query_daemon_telemetry(runtime_dir=rdir, timeout=0.25)
                            if telem and telem.get("live_connected"):
                                break
                            time.sleep(0.05)
                        self.assertIsNotNone(telem, "Loopback daemon IPC did not come online")

                        # 1. TUI live daemon telemetry awareness with explicit runtime_dir (no env needed)
                        eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
                        eng.load_preset("afterglow", variant="lowtide", transition_sec=0.0)
                        eng.step_frame(0.05)
                        ctrl = tui.InteractiveStudioTUI(eng, runtime_dir=rdir)
                        try:
                            self.assertIsNotNone(ctrl.ui.daemon_telemetry)
                            self.assertEqual(ctrl.ui.daemon_telemetry["pid"], dproc.pid)
                            frame = tui.render_dashboard_frame(eng.get_snapshot(), ctrl.ui, 80, 24)
                            plain = tui._ANSI_RE.sub("", frame)
                            self.assertIn(f"PID {dproc.pid}", plain)
                            self.assertIn("solstice[hearth]", plain)
                            self.assertLessEqual(max(tui.visible_width(l) for l in frame.split("\n")), 80)
                        finally:
                            ctrl.close_live_lock()

                        # 2. Real 80x24 PTY Track 4 `wizard deploy --no-lan` displaying live daemon IPC
                        master_fd, slave_fd = pty.openpty()
                        _set_pty_winsize(slave_fd, 24, 80)
                        wproc = subprocess.Popen(
                            [PYTHON, os.path.join(ROOT_DIR, "cli/studio_cli.py"), "wizard", "deploy", "--no-lan"],
                            cwd=ROOT_DIR,
                            env=env,
                            stdin=slave_fd,
                            stdout=slave_fd,
                            stderr=slave_fd,
                            close_fds=True,
                        )
                        try:
                            # Step 1 -> next(1), Step 2 -> preset(1), solstice(1), hearth(1), Step 3 -> dry_run(1)
                            out1 = _wait_pty_until(master_fd, lambda b: b"Proceed to select" in b, timeout=7.0)
                            plain1 = tui._ANSI_RE.sub("", out1.decode("utf-8", errors="replace"))
                            self.assertIn("Detached Daemon (Live IPC)", plain1)
                            self.assertIn(str(dproc.pid), plain1)
                            self.assertIn("solstice", plain1)
                            # Check banner/streamer/daemon/option lines stay <= 80 cols
                            for ln in plain1.replace("\r\n", "\n").split("\n"):
                                if ln.strip().startswith(("─", "✦", "•", "[1]", "[2]", "Detached Daemon", "Active:", "Loaded LaunchAgents")):
                                    self.assertLessEqual(tui.visible_width(ln), 80, f"Wizard deploy overflow: {ln!r}")
                            os.write(master_fd, b"1\n1\n1\n1\n1\n")
                            out_rest = _wait_pty_until(
                                master_fd,
                                lambda b: b"</plist>" in b and wproc.poll() is not None,
                                timeout=7.0,
                            )
                            wproc.wait(timeout=2.0)
                            self.assertEqual(wproc.returncode, 0)
                            self.assertIn(b"Daemon Command:", out_rest)
                            self.assertIn(b"LaunchAgent XML", out_rest)
                        finally:
                            if wproc.poll() is None:
                                wproc.kill()
                                wproc.wait(timeout=2.0)
                            os.close(slave_fd)
                            os.close(master_fd)
                    finally:
                        deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), runtime_dir=rdir)
                        if dproc.poll() is None:
                            dproc.kill()
                        dproc.wait(timeout=3.0)
                        if dproc.stdout:
                            dproc.stdout.close()
                        if dproc.stderr:
                            dproc.stderr.close()
            except Exception as exc:
                errors.append(("daemon_ipc_tui_and_wizard_deploy", exc))

        # Worker 4: Wizard Tracks 1-3 on 80x24 (width checks, upfront validation, corrupt JSON & runtime_dir handoff)
        def _worker_wizard_tracks_and_validation():
            try:
                with tempfile.TemporaryDirectory() as td:
                    cdir = os.path.join(td, "cfg")
                    rdir = os.path.join(td, "rt")
                    _copy_seed_configs(cdir)
                    saved_cfg = os.environ.get("LIFX_CONFIG_DIR")
                    os.environ["LIFX_CONFIG_DIR"] = cdir
                    try:
                        def _assert_lines_le_80(text: str, ctx: str):
                            for ln in text.splitlines():
                                vw = tui.visible_width(ln)
                                self.assertLessEqual(vw, 80, f"{ctx} exceeded 80 cols ({vw}): {tui._ANSI_RE.sub('', ln)!r}")

                        with mock.patch.object(shutil, "get_terminal_size", return_value=os.terminal_size((80, 24))):
                            # Track 1: wizard_mood with invalid name retries ("123", "solstice", "bad:name" -> "mood_ok_fx")
                            mood_inputs = iter([
                                "1",          # hearth
                                "3",          # 1.00x
                                "2",          # 0.85x
                                "1",          # pure
                                "1",          # save_only
                                "123",        # rejected upfront (bare digit)
                                "solstice",   # rejected upfront (built-in)
                                "bad:name",   # rejected upfront (colon)
                                "mood_ok_fx", # accepted!
                                "Cozy mood",
                            ])
                            buf1 = io.StringIO()
                            with mock.patch("builtins.input", side_effect=lambda _p="": next(mood_inputs)), \
                                 redirect_stdout(buf1):
                                res_m = wizard.wizard_mood(runtime_dir=rdir)
                            self.assertIsNotNone(res_m)
                            self.assertEqual(res_m["preset"], "mood_ok_fx")
                            self.assertIn("mood_ok_fx", fx_registry.load_custom_presets(config_dir=cdir))
                            _assert_lines_le_80(buf1.getvalue(), "wizard_mood@80x24")

                            # Track 2: wizard_fx with NaN/Inf float retries + upfront invalid name retry
                            fx_inputs = iter([
                                "8",             # afterglow
                                "5",             # lowtide
                                "nan", "inf", "0.9",  # brightness
                                "1.0",           # speed
                                "0",             # hue
                                "1.0",           # sat
                                "0",             # kelvin
                                "n",             # flip
                                "n",             # mirror
                                "1",             # save
                                "999",           # rejected upfront (bare digit)
                                "fx_ok_lowtide", # accepted!
                                "Night lowtide",
                                "1",             # done
                            ])
                            buf2 = io.StringIO()
                            with mock.patch("builtins.input", side_effect=lambda _p="": next(fx_inputs)), \
                                 redirect_stdout(buf2):
                                res_fx = wizard.wizard_fx(runtime_dir=rdir)
                            self.assertIsNotNone(res_fx)
                            self.assertEqual(res_fx["preset"], "fx_ok_lowtide")
                            self.assertIn("fx_ok_lowtide", fx_registry.load_custom_presets(config_dir=cdir))
                            _assert_lines_le_80(buf2.getvalue(), "wizard_fx@80x24")

                            # Track 3: wizard_show with upfront Step-1 invalid playlist name retry + midnight arc
                            show_inputs = iter([
                                "123",           # rejected upfront at Step 1!
                                "playlist:bad",  # rejected upfront at Step 1!
                                "show_ok_pl",    # accepted!
                                "Midnight show",
                                "y",             # loop
                                "5",             # midnight starter arc
                                "3",             # finish
                                "1",             # done
                            ])
                            buf3 = io.StringIO()
                            with mock.patch("builtins.input", side_effect=lambda _p="": next(show_inputs)), \
                                 redirect_stdout(buf3):
                                res_sh = wizard.wizard_show(runtime_dir=rdir)
                            self.assertIsNotNone(res_sh)
                            self.assertEqual(res_sh["playlist"], "show_ok_pl")
                            self.assertIn("show_ok_pl", fx_registry.load_playlists(config_dir=cdir))
                            _assert_lines_le_80(buf3.getvalue(), "wizard_show@80x24")

                            # Verify 32-zone dual-tube preview adapts to cells=1 cleanly on 80 cols
                            buf32 = io.StringIO()
                            z32 = [(30.0, 0.7, 0.5, 2700.0)] * 32
                            with mock.patch.object(wizard, "synthesize_preview_snapshots", return_value=[(3.0, z32, z32)]), \
                                 redirect_stdout(buf32):
                                wizard.print_dual_tube_preview("Wide 32z Tube", "solstice")
                            _assert_lines_le_80(buf32.getvalue(), "preview_32z@80x24")

                            # Corrupt JSON protection in wizard_mood, wizard_fx, wizard_show (zero clobber!)
                            corrupt = b"{corrupt_json"
                            cp_file = os.path.join(cdir, "custom_presets.json")
                            pl_file = os.path.join(cdir, "playlists.json")
                            with open(cp_file, "wb") as fh:
                                fh.write(corrupt)
                            with open(pl_file, "wb") as fh:
                                fh.write(corrupt)

                            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                                m_in = iter(["1", "3", "2", "1", "1", "safe_m", "desc"])
                                with mock.patch("builtins.input", side_effect=lambda _p="": next(m_in)):
                                    self.assertIsNone(wizard.wizard_mood(runtime_dir=rdir))

                                f_in = iter(["1", "1", "1.0", "1.0", "0", "1.0", "0", "n", "n", "1", "safe_f", "desc"])
                                with mock.patch("builtins.input", side_effect=lambda _p="": next(f_in)):
                                    self.assertIsNone(wizard.wizard_fx(runtime_dir=rdir))

                                s_in = iter(["safe_s", "desc", "y", "5", "3"])
                                with mock.patch("builtins.input", side_effect=lambda _p="": next(s_in)):
                                    self.assertIsNone(wizard.wizard_show(runtime_dir=rdir))

                            with open(cp_file, "rb") as fh:
                                self.assertEqual(fh.read(), corrupt)
                            with open(pl_file, "rb") as fh:
                                self.assertEqual(fh.read(), corrupt)

                        # Explicit runtime_dir propagation from TUI -> wizard_deploy WITHOUT LIFX_RUNTIME_DIR env
                        saved_rt_env = os.environ.pop("LIFX_RUNTIME_DIR", None)
                        try:
                            eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
                            eng.load_preset("solstice", variant="hearth", transition_sec=0.0)
                            ctrl = tui.InteractiveStudioTUI(eng, runtime_dir=rdir)
                            seen_calls = []
                            try:
                                d_inputs = iter(["1", "1", "1", "1", "2", "y"])
                                with mock.patch("builtins.input", side_effect=lambda _p="": next(d_inputs)), \
                                     mock.patch.object(deploy, "scan_running_streamers", side_effect=lambda **kw: (seen_calls.append(("scan", kw.get("runtime_dir"))), [])[1]), \
                                     mock.patch.object(deploy, "launchagent_status", return_value={}), \
                                     mock.patch.object(wizard, "query_daemon_telemetry", side_effect=lambda **kw: (seen_calls.append(("telem", kw.get("runtime_dir"))), None)[1]), \
                                     mock.patch.object(deploy, "deploy_background_daemon", side_effect=lambda *a, **kw: (seen_calls.append(("deploy", kw.get("runtime_dir"), kw.get("exclude_pid"))), (True, "ok", 123))[1]), \
                                     redirect_stdout(io.StringIO()):
                                    ctrl._launch_wizard(track="deploy")
                                self.assertIn(("scan", rdir), seen_calls)
                                self.assertIn(("telem", rdir), seen_calls)
                                self.assertIn(("deploy", rdir, os.getpid()), seen_calls)
                            finally:
                                ctrl.close_live_lock()
                        finally:
                            if saved_rt_env is not None:
                                os.environ["LIFX_RUNTIME_DIR"] = saved_rt_env
                    finally:
                        if saved_cfg is None:
                            os.environ.pop("LIFX_CONFIG_DIR", None)
                        else:
                            os.environ["LIFX_CONFIG_DIR"] = saved_cfg
            except Exception as exc:
                errors.append(("wizard_tracks_and_validation", exc))

        workers = [
            threading.Thread(target=_worker_pty_resize_and_fuzz, daemon=True),
            threading.Thread(target=_run_pty_exit_mode, args=("ctrl_c",), daemon=True),
            threading.Thread(target=_run_pty_exit_mode, args=("sigterm_in_modal",), daemon=True),
            threading.Thread(target=_worker_daemon_ipc_tui_and_wizard_deploy, daemon=True),
        ]
        for w in workers:
            w.start()
        for w in workers:
            w.join(timeout=18.0)
            self.assertFalse(w.is_alive(), "Sprint 04 PTY/Wizard worker timed out")
        if errors:
            label, exc = errors[0]
            raise AssertionError(f"Worker '{label}' failed: {exc}") from exc

        # Run in-process wizard Tracks 1-3 + explicit runtime_dir tests cleanly outside threaded os.environ mutation
        _worker_wizard_tracks_and_validation()
        if errors:
            label, exc = errors[0]
            raise AssertionError(f"Worker '{label}' failed: {exc}") from exc

    def test_safe01_sprint04_zero_third_party_ast(self):
        if consume_pre_run(self):
            return
        stdlib_extra = {
            "cli", "lib", "effects", "tests",
        }
        forbidden = {"lifxlan", "yaml", "numpy", "sounddevice", "rich", "pytest", "click", "prompt_toolkit"}
        rel_files = (
            "lib/lan_engine.py",
            "lib/fx_registry.py",
            "lib/daemon_ipc.py",
            "cli/deploy.py",
            "cli/tui.py",
            "cli/wizard.py",
            "cli/studio_cli.py",
            "effects/solstice.py",
            "effects/afterglow.py",
            "effects/night_sky.py",
            "effects/night-sky.py",
            "effects/studio.py",
            "tests/test_sprint04_terminal_craft.py",
        )
        for rel in rel_files:
            full = os.path.join(ROOT_DIR, rel)
            with open(full, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=full)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertNotIn(top, forbidden, f"Forbidden import {top} in {rel}")
                elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    top = node.module.split(".")[0]
                    if top not in stdlib_extra:
                        self.assertNotIn(top, forbidden, f"Forbidden import {top} in {rel}")


if __name__ == "__main__":
    unittest.main()
