"""
Sprint 05 End-to-End Verification Suite — Full 9-Preset × All-Variants Optical
& Modifier Matrix, Boot-Delayed Loopback Daemon Lifecycle via `./lifx-studio`,
Standalone Zero-Dep CLI Smoke, and Automated Doc-vs-Code Consistency.

All tests execute hermetically on stock macOS /usr/bin/python3 (3.9.6) stdlib
with LIFX_LOOPBACK_ONLY=1, isolated temporary LIFX_RUNTIME_DIR / LIFX_CONFIG_DIR,
zero LAN egress to 10.0.0.117/10.0.0.179, zero LaunchAgent mutations, and zero
mutations to user config/ or repo .runtime/.
"""

import ast
import colorsys
import io
import json
import math
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from typing import Dict, List, Set, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from cli import deploy, studio_cli
from lib import daemon_ipc, fx_registry, lan_engine
from tests._parallel import consume_pre_run, pre_run_module
from tests.mock_lifx import MockLifxFixture, assert_valid_lifx_header

PYTHON = "/usr/bin/python3"
LIFX_STUDIO_BIN = os.path.join(ROOT_DIR, "lifx-studio")

ALLOWED_STDLIB_AND_LOCAL = {
    "argparse", "ast", "colorsys", "contextlib", "dataclasses", "errno",
    "fcntl", "gc", "hashlib", "importlib", "io", "ipaddress", "json",
    "math", "os", "plistlib", "pty", "random", "re", "select", "shlex",
    "shutil", "signal", "socket", "stat", "statistics", "struct",
    "subprocess", "sys", "tempfile", "termios", "textwrap", "threading",
    "time", "tty", "typing", "unicodedata", "unittest", "warnings",
    # Local repo packages/modules
    "cli", "effects", "lib", "tests",
    "afterglow", "aurora_curtain", "bioluminescence", "monsoon_glass",
    "night_sky", "pendulum_loom", "solstice", "stained_prism", "zen_tide",
}

_MOD_PREFIX = "tests.test_sprint05_e2e_docs."
# S5-E2E-01 is intentionally excluded so its live max_gap < 0.25s check always runs solo.
_MODULE_PARALLEL_TARGETS = (
    "TestSprint05StandaloneAndCLISurface.test_e2e02_standalone_zero_dep_effects_and_cli_surface_smoke",
    "TestSprint05OpticalAndModifierMatrix.test_opt01_all_16_configs_bounds_smoothness_t0_motion_pause_and_modifiers",
    "TestSprint05OpticalAndModifierMatrix.test_opt02_full_9_preset_chain_and_mid_xfade_retarget_continuity",
    "TestSprint05DocCodeConsistency.test_doc02_links_anchors_presets_cli_parser_and_exact_11_env_vars",
)


def setUpModule():
    pre_run_module(__name__, [_MOD_PREFIX + s for s in _MODULE_PARALLEL_TARGETS], max_workers=4)


def _loopback_cfg(targets=None, **kwargs) -> lan_engine.TransportConfig:
    return lan_engine.TransportConfig(
        unicast_targets=list(targets or []),
        loopback_only=True,
        discovery_timeout=kwargs.pop("discovery_timeout", 0.12),
        retry_interval=kwargs.pop("retry_interval", 0.08),
        refresh_interval=kwargs.pop("refresh_interval", 30.0),
        reconnect_error_threshold=kwargs.pop("reconnect_error_threshold", 5),
        **kwargs,
    )


def _copy_seed_configs(cfg_dir: str) -> None:
    os.makedirs(cfg_dir, exist_ok=True)
    for fn in ("custom_presets.json", "playlists.json"):
        shutil.copy2(os.path.join(ROOT_DIR, "config", fn), os.path.join(cfg_dir, fn))


def _lan_colors_to_hsbk(colors) -> List[Tuple[float, float, float, float]]:
    return [((h / 65535.0) * 360.0, s / 65535.0, b / 65535.0, float(k)) for (h, s, b, k) in colors]


def _frame_to_rgb(frame) -> List[Tuple[float, float, float]]:
    hsv_to_rgb = colorsys.hsv_to_rgb
    return [hsv_to_rgb((h % 360.0) / 360.0, s, b) for (h, s, b, _k) in frame]


def _rgb_max_dist(rgb_a, rgb_b) -> float:
    return max(
        math.sqrt((c1[0] - c0[0]) ** 2 + (c1[1] - c0[1]) ** 2 + (c1[2] - c0[2]) ** 2)
        for c0, c1 in zip(rgb_a, rgb_b)
    )


def _frame_max_deltas_hsbk(frame_a, frame_b) -> Tuple[float, float, float, float, float]:
    hsv_to_rgb = colorsys.hsv_to_rgb
    max_drgb = max_db = max_dh = max_ds = max_dk = 0.0
    for (h0, s0, b0, k0), (h1, s1, b1, k1) in zip(frame_a, frame_b):
        r0, g0, bl0 = hsv_to_rgb((h0 % 360.0) / 360.0, s0, b0)
        r1, g1, bl1 = hsv_to_rgb((h1 % 360.0) / 360.0, s1, b1)
        dr = math.sqrt((r1 - r0) ** 2 + (g1 - g0) ** 2 + (bl1 - bl0) ** 2)
        if dr > max_drgb:
            max_drgb = dr
        db = abs(b1 - b0)
        if db > max_db:
            max_db = db
        dh = abs(lan_engine.shortest_hue_delta(h0, h1))
        if dh > max_dh:
            max_dh = dh
        ds = abs(s1 - s0)
        if ds > max_ds:
            max_ds = ds
        dk = abs(k1 - k0)
        if dk > max_dk:
            max_dk = dk
    return max_drgb, max_db, max_dh, max_ds, max_dk


def _wire_optical_signature(frames_510) -> Tuple[Tuple[float, float, float], float, float, float, float, List[Tuple[float, float, float]]]:
    """Compute mean RGB, circular hue, mean bri, mean Kelvin, Kelvin span, and last-frame RGB."""
    rs = gs = bs = bris = kelvs = 0.0
    sin_h = cos_h = 0.0
    n = 0
    hsv_to_rgb = colorsys.hsv_to_rgb
    last_rgb: List[Tuple[float, float, float]] = []
    last_ks: List[float] = []
    for pkt in frames_510:
        cur_rgb = []
        cur_ks = []
        for h, s, b, k in _lan_colors_to_hsbk(pkt["parsed"]["colors"]):
            r, g, bl = hsv_to_rgb((h % 360.0) / 360.0, s, b)
            cur_rgb.append((r, g, bl))
            cur_ks.append(k)
            rs += r
            gs += g
            bs += bl
            bris += b
            kelvs += k
            rad = math.radians(h)
            w = max(0.05, s * b)
            sin_h += math.sin(rad) * w
            cos_h += math.cos(rad) * w
            n += 1
        last_rgb = cur_rgb
        last_ks = cur_ks
    denom = float(max(1, n))
    mean_rgb = (rs / denom, gs / denom, bs / denom)
    mean_hue = math.degrees(math.atan2(sin_h, cos_h)) % 360.0
    k_span = (max(last_ks) - min(last_ks)) if last_ks else 0.0
    return mean_rgb, mean_hue, bris / denom, kelvs / denom, k_span, last_rgb


def _run_cmd(argv: List[str], env=None, timeout: float = 15.0) -> Tuple[int, str, str]:
    res = subprocess.run(
        argv,
        cwd=ROOT_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )
    return res.returncode, res.stdout, res.stderr


def _run_cli_inproc(argv: List[str], env_overrides: Dict[str, str]) -> Tuple[int, str, str]:
    """Run studio_cli.main() with exact argv/env over the live daemon AF_UNIX socket."""
    saved_argv = list(sys.argv)
    saved_env = {k: os.environ.get(k) for k in env_overrides}
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    rc = 0
    try:
        for k, v in env_overrides.items():
            os.environ[k] = v
        sys.argv = [LIFX_STUDIO_BIN] + list(argv)
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            try:
                studio_cli.main()
            except SystemExit as exc:
                code = exc.code
                if code is None:
                    rc = 0
                elif isinstance(code, int):
                    rc = code
                else:
                    err_buf.write(str(code) + "\n")
                    rc = 1
    finally:
        sys.argv = saved_argv
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    return rc, out_buf.getvalue(), err_buf.getvalue()


def _gfm_slug(heading: str) -> str:
    """Compute GitHub Flavored Markdown anchor slug matching GitHub's rules."""
    text = heading.strip().lower()
    # Remove inline markdown formatting (backticks, bold/italic markers)
    text = text.replace("`", "")
    # Keep word chars, spaces, hyphens (Unicode letters/digits + ASCII)
    out = []
    for ch in text:
        if ch.isalnum() or ch in (" ", "-", "_"):
            out.append(ch)
    slug = "".join(out).replace(" ", "-")
    return slug


def _strip_fenced_code(md_text: str) -> str:
    lines = []
    in_fence = False
    for line in md_text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if not in_fence:
            lines.append(line)
    return "\n".join(lines)


class TestSprint05OpticalAndModifierMatrix(unittest.TestCase):
    """Group A: All 16 built-in preset/variant configs, modifiers, and 9-preset crossfade chain."""

    def test_opt01_all_16_configs_bounds_smoothness_t0_motion_pause_and_modifiers(self):
        if consume_pre_run(self):
            return
        pairs = []
        for key, meta in fx_registry.BUILTIN_PRESETS.items():
            variants = meta.get("variants") or []
            if variants:
                for v in variants:
                    pairs.append((key, v))
            else:
                pairs.append((key, None))
        self.assertEqual(len(pairs), 16, f"Expected 16 (preset, variant) configs, got {len(pairs)}")

        lagged_presets = {"solstice", "aurora_curtain", "bioluminescence", "monsoon_glass"}
        isfinite = math.isfinite
        eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
        top_ser = next(f["serial"] for f in eng.fixtures if f["role"] == "top")
        bot_ser = next(f["serial"] for f in eng.fixtures if f["role"] == "bottom")

        for preset, variant in pairs:
            if eng.paused:
                eng.toggle_pause()
            eng.load_preset(preset, variant=variant, modifiers=fx_registry.ModifierSpec(), transition_sec=0.0)

            f_t0_top = f_t0_bot = None
            f_t2_top = f_t2_bot = None
            prev_rgb = {}
            prev_bri = {}

            # (a) 41 ticks (2.05s) finite HSBK bounds & smoothness + (b) t=0..2.0s progression
            for step in range(41):
                frames = eng.step_frame(0.05)
                for ser in (bot_ser, top_ser):
                    zs = frames[ser]
                    self.assertEqual(len(zs), 24)
                    for h, s, b, k in zs:
                        if not (isfinite(h) and isfinite(s) and isfinite(b) and isfinite(k)):
                            self.fail(f"{preset}:{variant} non-finite HSBK {(h, s, b, k)}")
                        if not (0.0 <= h <= 360.0):
                            self.fail(f"{preset}:{variant} h={h}")
                        if not (0.0 <= s <= 1.0):
                            self.fail(f"{preset}:{variant} s={s}")
                        if not (0.008 <= b <= 0.96):
                            self.fail(f"{preset}:{variant} b={b}")
                        if not (1500.0 <= k <= 9000.0):
                            self.fail(f"{preset}:{variant} k={k}")
                    cur_rgb = _frame_to_rgb(zs)
                    cur_bri = [z[2] for z in zs]
                    if ser in prev_rgb:
                        md_rgb = _rgb_max_dist(prev_rgb[ser], cur_rgb)
                        md_bri = max(abs(b1 - b0) for b0, b1 in zip(prev_bri[ser], cur_bri))
                        if md_bri > 0.05:
                            self.fail(f"{preset}:{variant} step {step} dBri={md_bri:.4f}")
                        if md_rgb > 0.08:
                            self.fail(f"{preset}:{variant} step {step} dRGB={md_rgb:.4f}")
                    prev_rgb[ser] = cur_rgb
                    prev_bri[ser] = cur_bri

                if step == 0:
                    f_t0_top = list(frames[top_ser])
                    f_t0_bot = list(frames[bot_ser])
                elif step == 39:  # 2.0s
                    f_t2_top = list(frames[top_ser])
                    f_t2_bot = list(frames[bot_ser])

            # (b) Non-frozen t=0 progression on BOTH Top and Bottom for every one of the 16 configs
            top_motion = _rgb_max_dist(_frame_to_rgb(f_t0_top), _frame_to_rgb(f_t2_top))
            bot_motion = _rgb_max_dist(_frame_to_rgb(f_t0_bot), _frame_to_rgb(f_t2_bot))
            self.assertGreater(top_motion, 0.002, f"{preset}:{variant} Top frozen over [0..2s]: {top_motion:.5f}")
            self.assertGreater(bot_motion, 0.002, f"{preset}:{variant} Bot frozen over [0..2s]: {bot_motion:.5f}")

            if preset in lagged_presets:
                def _norm_prof(zs):
                    bs = [z[2] for z in zs]
                    mean_b = sum(bs) / len(bs)
                    return [b / max(1e-6, mean_b) for b in bs]

                prof_diff = max(abs(a - b) for a, b in zip(_norm_prof(f_t0_top), _norm_prof(f_t2_top)))
                self.assertGreater(
                    prof_diff,
                    0.01,
                    f"{preset}:{variant} vertically lagged Top spatial profile frozen over [0..2s]: {prof_diff:.5f}",
                )

            # (c) Exact pause freeze over 80 ticks (<= 1e-4 RGB/Bri/Hue/Sat/Kelvin drift, sim_time frozen)
            eng.toggle_pause()
            sim_t0 = eng.active_slot.sim_time
            frozen_ref = eng.step_frame(0.05)
            for _ in range(80):
                cur = eng.step_frame(0.05)
                for ser in (bot_ser, top_ser):
                    if cur[ser] == frozen_ref[ser]:
                        continue
                    drgb, db, dh, ds, dk = _frame_max_deltas_hsbk(frozen_ref[ser], cur[ser])
                    self.assertLessEqual(drgb, 1e-4, f"{preset}:{variant} paused RGB drift={drgb}")
                    self.assertLessEqual(db, 1e-4, f"{preset}:{variant} paused bri drift={db}")
                    self.assertLessEqual(dh, 1e-4, f"{preset}:{variant} paused hue drift={dh}")
                    self.assertLessEqual(ds, 1e-4, f"{preset}:{variant} paused sat drift={ds}")
                    self.assertLessEqual(dk, 1e-4, f"{preset}:{variant} paused kelvin drift={dk}")
            self.assertEqual(eng.active_slot.sim_time, sim_t0)

            # (d) ModifierSpec matrix (mirror_horizontal exact reversal + sat=0 monochrome + full modifier bounds)
            eng.update_modifiers(mirror_horizontal=True)
            mirrored = eng.step_frame(0.05)
            for ser in (bot_ser, top_ser):
                self.assertEqual(
                    mirrored[ser],
                    list(reversed(frozen_ref[ser])),
                    f"{preset}:{variant} mirror_horizontal did not exactly reverse zones",
                )
            eng.update_modifiers(mirror_horizontal=False)

            eng.update_modifiers(sat_scale=0.0)
            mono = eng.step_frame(0.05)
            for ser in (bot_ser, top_ser):
                self.assertLessEqual(max(z[1] for z in mono[ser]), 1e-6)

            eng.toggle_pause()
            for mod_kwargs in (
                {"brightness": 0.65, "speed": 0.5, "hue_shift": 45.0, "sat_scale": 1.3, "kelvin_offset": -500.0},
                {"brightness": 1.4, "speed": 2.0, "hue_shift": -30.0, "sat_scale": 1.0, "kelvin_offset": 400.0},
            ):
                eng.update_modifiers(**mod_kwargs)
                mf = eng.step_frame(0.05)
                for ser in (bot_ser, top_ser):
                    for h, s, b, k in mf[ser]:
                        self.assertTrue(isfinite(h) and isfinite(s) and isfinite(b) and isfinite(k))
                        self.assertTrue(0.0 <= h <= 360.0 and 0.0 <= s <= 1.0 and 0.008 <= b <= 0.96 and 1500.0 <= k <= 9000.0)

        # (d2) Explicit flip_vertical=True/False Top<->Bottom choreography swap proof on asymmetric presets
        for asym_preset, asym_var in (("aurora_curtain", None), ("solstice", "hearth")):
            eng_norm = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
            eng_flip = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
            top_ser = next(f["serial"] for f in eng_norm.fixtures if f["role"] == "top")
            bot_ser = next(f["serial"] for f in eng_norm.fixtures if f["role"] == "bottom")
            eng_norm.load_preset(asym_preset, variant=asym_var, modifiers=fx_registry.ModifierSpec(flip_vertical=False), transition_sec=0.0)
            eng_flip.load_preset(asym_preset, variant=asym_var, modifiers=fx_registry.ModifierSpec(flip_vertical=True), transition_sec=0.0)
            for _ in range(40):
                fn = eng_norm.step_frame(0.05)
                ff = eng_flip.step_frame(0.05)
            # Confirm Top and Bottom differ cleanly and flip_vertical swaps their vertical roles
            d_top_vs_bot_norm = _rgb_max_dist(_frame_to_rgb(fn[top_ser]), _frame_to_rgb(fn[bot_ser]))
            d_top_flip_vs_top_norm = _rgb_max_dist(_frame_to_rgb(ff[top_ser]), _frame_to_rgb(fn[top_ser]))
            d_top_flip_vs_bot_norm = _rgb_max_dist(_frame_to_rgb(ff[top_ser]), _frame_to_rgb(fn[bot_ser]))
            self.assertGreater(d_top_vs_bot_norm, 0.02, f"{asym_preset} Top/Bot not distinct")
            self.assertGreater(d_top_flip_vs_top_norm, 0.02, f"{asym_preset} flip_vertical did not alter Top")
            self.assertLess(
                d_top_flip_vs_bot_norm,
                d_top_flip_vs_top_norm,
                f"{asym_preset} flipped Top should match unflipped Bottom closer than unflipped Top",
            )
            # Flipping back to False restores unflipped orientation
            eng_flip.update_modifiers(flip_vertical=False)
            for _ in range(25):
                fn2 = eng_norm.step_frame(0.05)
                ff2 = eng_flip.step_frame(0.05)
            self.assertLess(
                _rgb_max_dist(_frame_to_rgb(ff2[top_ser]), _frame_to_rgb(fn2[top_ser])),
                _rgb_max_dist(_frame_to_rgb(ff2[top_ser]), _frame_to_rgb(fn2[bot_ser])),
                f"{asym_preset} flip_vertical=False did not restore unflipped Top orientation",
            )

    def test_opt02_full_9_preset_chain_and_mid_xfade_retarget_continuity(self):
        if consume_pre_run(self):
            return
        chain = [
            ("solstice", "hearth"),
            ("afterglow", "lowtide"),
            ("night_sky", None),
            ("bioluminescence", None),
            ("aurora_curtain", None),
            ("pendulum_loom", None),
            ("monsoon_glass", None),
            ("stained_prism", None),
            ("zen_tide", None),
            ("solstice", "golden_hour"),
        ]
        self.assertEqual(len({p for p, _ in chain}), 9)

        eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
        eng.load_preset(chain[0][0], variant=chain[0][1], transition_sec=0.0)
        prev_frames = None
        for _ in range(15):
            prev_frames = eng.step_frame(0.05)
        prev_rgb = {ser: _frame_to_rgb(zs) for ser, zs in prev_frames.items()}
        prev_bri = {ser: [z[2] for z in zs] for ser, zs in prev_frames.items()}

        isfinite = math.isfinite
        prev_preset = chain[0][0]
        for nxt_preset, nxt_var in chain[1:]:
            t_sec = 2.5
            n_ticks = int(round(t_sec / 0.05)) + 1
            eng.load_preset(nxt_preset, variant=nxt_var, transition_sec=t_sec)
            touches_ns = (prev_preset == "night_sky" or nxt_preset == "night_sky")
            rgb_lim = 0.08 if touches_ns else 0.035
            bri_lim = 0.05 if touches_ns else 0.03
            for step in range(n_ticks):
                cur = eng.step_frame(0.05)
                for ser, zs in cur.items():
                    for h, s, b, k in zs:
                        if not (isfinite(h) and isfinite(s) and isfinite(b) and isfinite(k)):
                            self.fail(f"{prev_preset}->{nxt_preset} non-finite HSBK {(h, s, b, k)}")
                        if not (0.0 <= h <= 360.0 and 0.0 <= s <= 1.0 and 0.008 <= b <= 0.96 and 1500.0 <= k <= 9000.0):
                            self.fail(f"{prev_preset}->{nxt_preset} out-of-bounds HSBK {(h, s, b, k)}")
                    crgb = _frame_to_rgb(zs)
                    cbri = [z[2] for z in zs]
                    drgb = _rgb_max_dist(prev_rgb[ser], crgb)
                    dbri = max(abs(b1 - b0) for b0, b1 in zip(prev_bri[ser], cbri))
                    if drgb > rgb_lim:
                        self.fail(f"{prev_preset}->{nxt_preset} step {step} dRGB={drgb:.4f}")
                    if dbri > bri_lim:
                        self.fail(f"{prev_preset}->{nxt_preset} step {step} dBri={dbri:.4f}")
                    prev_rgb[ser] = crgb
                    prev_bri[ser] = cbri
            prev_preset = nxt_preset

        # Mid-crossfade retarget: afterglow:lowtide -> night_sky -> (at 40% blend) aurora_curtain
        eng.load_preset("afterglow", variant="lowtide", transition_sec=0.0)
        for _ in range(15):
            cur = eng.step_frame(0.05)
        prev_rgb = {ser: _frame_to_rgb(zs) for ser, zs in cur.items()}
        prev_bri = {ser: [z[2] for z in zs] for ser, zs in cur.items()}

        eng.load_preset("night_sky", transition_sec=2.5)
        for step in range(20):  # 1.0s = 40% blend
            cur = eng.step_frame(0.05)
            for ser, zs in cur.items():
                crgb = _frame_to_rgb(zs)
                cbri = [z[2] for z in zs]
                self.assertLessEqual(_rgb_max_dist(prev_rgb[ser], crgb), 0.08)
                self.assertLessEqual(max(abs(b1 - b0) for b0, b1 in zip(prev_bri[ser], cbri)), 0.05)
                prev_rgb[ser] = crgb
                prev_bri[ser] = cbri

        eng.load_preset("aurora_curtain", transition_sec=2.5)
        self.assertIsInstance(eng.prev_slot, fx_registry._FrozenFrameSlot)
        for step in range(52):
            cur = eng.step_frame(0.05)
            for ser, zs in cur.items():
                crgb = _frame_to_rgb(zs)
                cbri = [z[2] for z in zs]
                self.assertLessEqual(_rgb_max_dist(prev_rgb[ser], crgb), 0.08, f"retarget step {step}")
                self.assertLessEqual(max(abs(b1 - b0) for b0, b1 in zip(prev_bri[ser], cbri)), 0.05, f"retarget step {step}")
                prev_rgb[ser] = crgb
                prev_bri[ser] = cbri


class TestSprint05StandaloneAndCLISurface(unittest.TestCase):
    """Group B2: Standalone zero-dep effect CLIs (-I) & ./lifx-studio subcommand smoke."""

    def test_e2e02_standalone_zero_dep_effects_and_cli_surface_smoke(self):
        if consume_pre_run(self):
            return
        with tempfile.TemporaryDirectory() as td:
            rdir = os.path.join(td, "rt")
            cdir = os.path.join(td, "cfg")
            _copy_seed_configs(cdir)
            iso_env = os.environ.copy()
            iso_env["LIFX_LOOPBACK_ONLY"] = "1"
            iso_env["LIFX_RUNTIME_DIR"] = rdir
            iso_env["LIFX_CONFIG_DIR"] = cdir

            batch_1 = [
                "effects/solstice.py",
                "effects/aurora_curtain.py",
                "effects/pendulum_loom.py",
                "effects/zen_tide.py",
                "effects/night_sky.py",
            ]
            batch_2 = [
                "effects/bioluminescence.py",
                "effects/monsoon_glass.py",
                "effects/stained_prism.py",
                "effects/afterglow.py",
                "effects/night-sky.py",
            ]
            iso_runner_code = "\n".join([
                "import io, os, runpy, sys",
                "from contextlib import redirect_stdout",
                "orig_path = list(sys.path)",
                "args = sys.argv[1:]",
                "check_list = False",
                "if args and args[-1] == '--with-studio-list':",
                "    check_list = True",
                "    args = args[:-1]",
                "def _run_one(rel, argv, capture=True):",
                "    sys.path[:] = list(orig_path)",
                "    sys.argv = [rel] + argv",
                "    buf = io.StringIO()",
                "    try:",
                "        if capture:",
                "            with redirect_stdout(buf):",
                "                runpy.run_path(os.path.abspath(rel), run_name='__main__')",
                "        else:",
                "            runpy.run_path(os.path.abspath(rel), run_name='__main__')",
                "    except SystemExit as exc:",
                "        if exc.code not in (None, 0):",
                "            raise",
                "    if capture:",
                "        assert buf.getvalue().strip(), f'{rel} produced empty dry-run output'",
                "for rel in args:",
                "    _run_one(rel, ['--fps', '6', '--dry-run'], capture=True)",
                "if check_list:",
                "    _run_one('effects/studio.py', ['--list'], capture=False)",
                "forbidden = {'lifxlan', 'yaml', 'numpy', 'sounddevice', 'rich', 'pytest'} & set(sys.modules)",
                "assert not forbidden, f'Forbidden imports loaded: {forbidden}'",
            ])

            specs = [
                ("eff:iso_batch_1", [PYTHON, "-I", "-c", iso_runner_code] + batch_1, iso_env),
                ("eff:iso_batch_2_and_studio", [PYTHON, "-I", "-c", iso_runner_code] + batch_2 + ["--with-studio-list"], iso_env),
                ("cli:list", [LIFX_STUDIO_BIN, "list"], iso_env),
                ("cli:orchestrate", [LIFX_STUDIO_BIN, "orchestrate", "showcase_loop", "--dry-run", "--dry-seconds", "2"], iso_env),
                ("cli:deploy_daemon", [LIFX_STUDIO_BIN, "deploy", "daemon", "afterglow", "--variant", "lowtide", "--no-flip-vertical", "--dry-run"], iso_env),
                ("cli:deploy_agent", [LIFX_STUDIO_BIN, "deploy", "launchagent", "night_sky", "--dry-run"], iso_env),
            ]

            sem = threading.Semaphore(3)
            results: Dict[str, Tuple[int, str, str]] = {}
            lock = threading.Lock()

            def _worker(label, argv, env):
                with sem:
                    rc, out, err = _run_cmd(argv, env=env, timeout=25.0)
                with lock:
                    results[label] = (rc, out, err)

            threads = [threading.Thread(target=_worker, args=s, daemon=True) for s in specs]
            for th in threads:
                th.start()

            # Overlap fast in-process studio_cli.main() smoke checks while -I subprocesses run
            inproc_env = {
                "LIFX_LOOPBACK_ONLY": "1",
                "LIFX_RUNTIME_DIR": rdir,
                "LIFX_CONFIG_DIR": cdir,
            }
            for lbl, argv in (
                ("cli:help", ["--help"]),
                ("cli:ctl_help", ["ctl", "--help"]),
                ("cli:play_lowtide", ["play", "afterglow", "--variant", "lowtide", "--dry-run", "--dry-seconds", "1"]),
                ("cli:play_night_sky", ["play", "night_sky", "--dry-run", "--dry-seconds", "1"]),
            ):
                rc_i, out_i, err_i = _run_cli_inproc(argv, inproc_env)
                self.assertEqual(rc_i, 0, f"{lbl} failed (rc={rc_i}):\n{out_i}\n{err_i}")
                self.assertNotIn("Traceback", err_i)

            for th in threads:
                th.join(timeout=30.0)
                self.assertFalse(th.is_alive(), "CLI smoke worker timed out")

            for label, _argv, _env in specs:
                self.assertIn(label, results)
                rc, out, err = results[label]
                self.assertEqual(rc, 0, f"{label} failed (rc={rc}):\nSTDOUT:\n{out}\nSTDERR:\n{err}")
                self.assertNotIn("Traceback", err, f"{label} emitted traceback:\n{err}")

            # Verify effects/studio.py --list and ./lifx-studio list both show all 9 built-in presets
            for key in fx_registry.BUILTIN_PRESETS:
                self.assertIn(key, results["eff:iso_batch_2_and_studio"][1])
                self.assertIn(key, results["cli:list"][1])
            self.assertIn('"flip_vertical":false', results["cli:deploy_daemon"][1])
            self.assertIn("</plist>", results["cli:deploy_agent"][1])


class TestSprint05DocCodeConsistency(unittest.TestCase):
    """Group C & D: Automated doc-vs-code consistency + full repo zero-dep AST audit."""

    def test_doc02_links_anchors_presets_cli_parser_and_exact_11_env_vars(self):
        if consume_pre_run(self):
            return
        doc_paths = {
            "README.md": os.path.join(ROOT_DIR, "README.md"),
            "CLAUDE.md": os.path.join(ROOT_DIR, "CLAUDE.md"),
            "docs/CLI-MANUAL.md": os.path.join(ROOT_DIR, "docs/CLI-MANUAL.md"),
        }
        docs: Dict[str, str] = {}
        for rel, full in doc_paths.items():
            self.assertTrue(os.path.isfile(full), f"Missing doc {rel}")
            with open(full, "r", encoding="utf-8") as fh:
                docs[rel] = fh.read()

        # (a) Every local markdown file link resolves to an existing file on disk,
        # and every #anchor link in docs/CLI-MANUAL.md resolves to an actual heading slug.
        link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
        for rel, raw in docs.items():
            stripped = _strip_fenced_code(raw)
            base_dir = os.path.dirname(doc_paths[rel])
            heading_slugs: Set[str] = set()
            for ln in stripped.splitlines():
                m_h = re.match(r"^(#{1,6})\s+(.+?)\s*$", ln)
                if m_h:
                    heading_slugs.add(_gfm_slug(m_h.group(2)))

            for target in link_re.findall(stripped):
                target = target.strip()
                if not target or target.startswith(("http://", "https://", "mailto:")):
                    continue
                if target.startswith("#"):
                    anchor = target[1:]
                    self.assertIn(
                        anchor,
                        heading_slugs,
                        f"Broken anchor '#{anchor}' in {rel} (available: {sorted(heading_slugs)})",
                    )
                else:
                    path_part = target.split("#", 1)[0]
                    resolved = os.path.normpath(os.path.join(base_dir, path_part))
                    self.assertTrue(
                        os.path.exists(resolved),
                        f"Broken relative link '{target}' in {rel} -> {resolved}",
                    )

        # (b) All 9 BUILTIN_PRESETS keys and all 4 solstice + 5 afterglow variants appear in all 3 docs
        self.assertEqual(len(fx_registry.BUILTIN_PRESETS), 9)
        for rel, text in docs.items():
            for preset, meta in fx_registry.BUILTIN_PRESETS.items():
                self.assertIn(preset, text, f"Preset '{preset}' missing from {rel}")
                for var in meta.get("variants") or []:
                    self.assertIn(var, text, f"Variant '{var}' of '{preset}' missing from {rel}")

        # (c) Zero stale contradictory claims across the 3 docs
        stale_by_doc = {
            "README.md": [
                "7 Conceptually Distinct",
                "PRESETS in [`effects/studio.py`]",
                "optionally PRESETS",
            ],
            "CLAUDE.md": [
                "All effects use **lifxlan**",
                "for `solstice` and all 6 presets",
            ],
            "docs/CLI-MANUAL.md": [
                "all 7 built-in engines",
                "1-7 Jump",
                "`1` – `7`",
                "0.03–0.96",
                "falling back to virtual preview if no fixtures respond",
                "| `--variant <name>` | `hearth`",
                "8 atmospheric vibes",
            ],
        }
        for rel, bad_phrases in stale_by_doc.items():
            for phrase in bad_phrases:
                self.assertNotIn(phrase, docs[rel], f"Stale claim {phrase!r} still present in {rel}")

        # Verify afterglow.py and night-sky.py are NOT listed under legacy lifxlan sections
        readme_legacy = docs["README.md"].split("### Legacy Standalone", 1)[1].split("\n---\n", 1)[0]
        self.assertIn("effects/morning.py", readme_legacy)
        self.assertNotIn("effects/afterglow.py", readme_legacy)
        self.assertNotIn("effects/night-sky.py", readme_legacy)

        claude_legacy = docs["CLAUDE.md"].split("### Legacy Audio-Reactive", 1)[1].split("## ", 1)[0]
        self.assertIn("effects/morning.py", claude_legacy)
        self.assertNotIn("effects/afterglow.py", claude_legacy)
        self.assertNotIn("effects/night-sky.py", claude_legacy)

        # (d) Dynamically inspect studio_cli.build_parser() for all public subcommands, ctl verbs & key flags
        parser = studio_cli.build_parser()
        sub_actions = [a for a in parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict)]
        self.assertTrue(sub_actions)
        top_choices = {k: v for k, v in sub_actions[0].choices.items() if not k.startswith("_")}
        manual = docs["docs/CLI-MANUAL.md"]
        for cmd in top_choices:
            self.assertIn(f"`{cmd}`", manual, f"Top-level CLI subcommand '{cmd}' missing from docs/CLI-MANUAL.md")

        ctl_parser = top_choices["ctl"]
        ctl_sub = [a for a in ctl_parser._actions if hasattr(a, "choices") and isinstance(a.choices, dict)][0]
        self.assertEqual(len(ctl_sub.choices), 11, f"Expected 11 ctl verbs, got {sorted(ctl_sub.choices)}")
        for verb in ctl_sub.choices:
            self.assertIn(f"ctl {verb}", manual, f"`ctl {verb}` missing from docs/CLI-MANUAL.md")
        for flag in ("--json", "--transition", "--no-flip-vertical", "--no-mirror-horizontal"):
            self.assertIn(flag, manual, f"Flag '{flag}' missing from docs/CLI-MANUAL.md")

        # (e) & (f) Single-pass AST audit: extract exact runtime LIFX_* env vars AND verify zero third-party imports
        runtime_env_vars: Set[str] = set()
        for folder in ("lib", "cli", "effects", "tests"):
            for fn in sorted(os.listdir(os.path.join(ROOT_DIR, folder))):
                if not fn.endswith(".py"):
                    continue
                if folder == "effects" and fn == "morning.py":
                    continue
                if folder == "lib" and fn == "lights.py":
                    continue
                rel = os.path.join(folder, fn)
                full = os.path.join(ROOT_DIR, rel)
                with open(full, "r", encoding="utf-8") as fh:
                    tree = ast.parse(fh.read(), filename=full)
                collect_env = folder in ("lib", "cli", "effects")
                for node in ast.walk(tree):
                    if collect_env and isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("LIFX_"):
                        runtime_env_vars.add(node.value)
                    elif isinstance(node, ast.Import):
                        for alias in node.names:
                            top = alias.name.split(".")[0]
                            self.assertIn(top, ALLOWED_STDLIB_AND_LOCAL, f"Forbidden import '{top}' in {rel}")
                    elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                        top = node.module.split(".")[0]
                        self.assertIn(top, ALLOWED_STDLIB_AND_LOCAL, f"Forbidden import '{top}' in {rel}")

        expected_11 = {
            "LIFX_CONFIG_DIR",
            "LIFX_DAEMON_SOCK",
            "LIFX_DEVICES_CONFIG",
            "LIFX_DISCOVERY_TARGETS",
            "LIFX_DISCOVERY_TIMEOUT",
            "LIFX_LAN_PORT",
            "LIFX_LOOPBACK_ONLY",
            "LIFX_RECONNECT_ERRORS",
            "LIFX_REFRESH_INTERVAL",
            "LIFX_RETRY_INTERVAL",
            "LIFX_RUNTIME_DIR",
        }
        self.assertEqual(runtime_env_vars, expected_11)

        for rel in ("CLAUDE.md", "docs/CLI-MANUAL.md"):
            for var in sorted(runtime_env_vars):
                self.assertIn(var, docs[rel], f"Runtime env var '{var}' missing from {rel}")

        # Assert ZERO nonexistent LIFX_* env var names appear in ANY of the 3 docs
        env_token_re = re.compile(r"\bLIFX_[A-Z0-9_]+\b")
        for rel, text in docs.items():
            found_vars = set(env_token_re.findall(text))
            bogus = found_vars - runtime_env_vars
            self.assertEqual(bogus, set(), f"Nonexistent LIFX_* env var(s) {sorted(bogus)} found in {rel}")


class TestSprint05EndToEndLoopbackDaemon(unittest.TestCase):
    """Group B1 (SOLO): Full boot-delayed loopback daemon lifecycle via `./lifx-studio`."""

    def test_e2e01_boot_delayed_daemon_lifecycle_status_ctl_optical_shift_and_stop(self):
        # Reserve 2 ephemeral loopback ports so fixtures start offline ([WAIT])
        ports = []
        for _ in range(2):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("127.0.0.1", 0))
            ports.append(s.getsockname()[1])
            s.close()

        with tempfile.TemporaryDirectory() as td:
            rdir = os.path.join(td, "rt")
            cdir = os.path.join(td, "cfg")
            _copy_seed_configs(cdir)
            fx_registry.save_playlist(
                "e2e_show",
                "Sprint 05 E2E show",
                [
                    {"preset": "solstice", "variant": "hearth", "duration_sec": 60, "transition_sec": 0.4},
                    {"preset": "afterglow", "variant": "velvet", "duration_sec": 60, "transition_sec": 0.4},
                ],
                loop=True,
                config_dir=cdir,
            )

            env = os.environ.copy()
            env["LIFX_RUNTIME_DIR"] = rdir
            env["LIFX_CONFIG_DIR"] = cdir
            env["LIFX_LOOPBACK_ONLY"] = "1"
            env["LIFX_DISCOVERY_TARGETS"] = f"127.0.0.1:{ports[0]},127.0.0.1:{ports[1]}"
            env["LIFX_DISCOVERY_TIMEOUT"] = "0.12"
            env["LIFX_RETRY_INTERVAL"] = "0.08"
            env["LIFX_REFRESH_INTERVAL"] = "30.0"

            top_fx = None
            bot_fx = None
            try:
                # 1. Boot-delayed deploy daemon BEFORE mock fixtures bind ([WAIT])
                rc_dep, out_dep, err_dep = _run_cmd(
                    [LIFX_STUDIO_BIN, "deploy", "daemon", "solstice", "--variant", "hearth", "--fps", "20"],
                    env=env,
                )
                self.assertEqual(rc_dep, 0, msg=f"deploy daemon failed:\n{out_dep}\n{err_dep}")
                self.assertTrue(os.path.exists(deploy.get_pid_file(rdir)))
                self.assertTrue(os.path.exists(deploy.get_state_file(rdir)))
                self.assertTrue(os.path.exists(deploy.get_log_file(rdir)))
                st0 = deploy.read_daemon_state(runtime_dir=rdir)
                self.assertTrue(st0["alive"])
                dpid = st0["pid"]
                self.assertIsInstance(dpid, int)

                # Confirm daemon stays alive in [WAIT] while fixtures are offline
                time.sleep(0.12)
                telem_wait = daemon_ipc.query_daemon_telemetry(runtime_dir=rdir, timeout=0.4)
                if telem_wait is not None:
                    self.assertEqual(telem_wait["pid"], dpid)
                    self.assertFalse(telem_wait["live_connected"])

                # 2. Bind 24-zone Top+Bottom mock fixtures -> auto-attaches [LIVE]
                top_fx = MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24, port=ports[0]).start()
                bot_fx = MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24, port=ports[1]).start()

                for fx in (top_fx, bot_fx):
                    self.assertTrue(
                        fx.wait_for(
                            lambda f: len(f.frames_510()) >= 4 and len(f.packets(511)) >= 1,
                            timeout=6.0,
                        ),
                        f"{fx.label} did not receive live 510 + 511 readback after delayed boot",
                    )
                    p117 = fx.packets(117)
                    p508 = fx.packets(508)
                    p510 = fx.frames_510()
                    self.assertGreaterEqual(len(p117), 1)
                    self.assertEqual(len(p117[0]["raw"]), 42)
                    self.assertEqual(p117[0]["parsed"]["level"], 65535)
                    assert_valid_lifx_header(p117[0]["raw"], 117)

                    self.assertGreaterEqual(len(p508), 1)
                    self.assertEqual(len(p508[0]["raw"]), 95)
                    self.assertEqual(p508[0]["parsed"]["effect_type"], 0)
                    assert_valid_lifx_header(p508[0]["raw"], 508)

                    self.assertEqual(len(p510[0]["raw"]), 700)
                    assert_valid_lifx_header(p510[0]["raw"], 510)
                    self.assertEqual(p510[0]["parsed"]["apply"], 1)
                    self.assertEqual(p510[0]["parsed"]["count"], 24)
                    self.assertGreater(p510[0]["parsed"]["duration_ms"], 0)
                    self.assertGreaterEqual(len(fx.packets(511)), 1)

                hearth_rgb, hearth_hue, hearth_bri, hearth_k, _hk_span, _hearth_frame = _wire_optical_signature(bot_fx.frames_510()[-3:])

                # 3. Real `./lifx-studio status` & `./lifx-studio ctl status --json` concurrently (both read-only)
                status_res = {}
                def _run_ctl_status():
                    status_res["ctl"] = _run_cmd([LIFX_STUDIO_BIN, "ctl", "status", "--json"], env=env)
                t_cs = threading.Thread(target=_run_ctl_status, daemon=True)
                t_cs.start()
                rc_st, out_st, err_st = _run_cmd([LIFX_STUDIO_BIN, "status"], env=env)
                t_cs.join(timeout=15.0)
                self.assertEqual(rc_st, 0, msg=f"status failed:\n{out_st}\n{err_st}")
                self.assertIn("LAN Fixtures (2)", out_st)
                self.assertNotIn("(readback unavailable)", out_st)
                self.assertIn("Live IPC", out_st)
                self.assertIn(str(dpid), out_st)
                self.assertIn("solstice", out_st)
                self.assertGreaterEqual(len(top_fx.packets(511)), 1)
                self.assertGreaterEqual(len(bot_fx.packets(511)), 1)

                rc_cs, out_cs, err_cs = status_res["ctl"]
                self.assertEqual(rc_cs, 0, msg=err_cs)
                cs_t = json.loads(out_cs)["telemetry"]
                self.assertEqual(cs_t["pid"], dpid)
                self.assertTrue(cs_t["live_connected"])
                self.assertEqual(cs_t["fixtures_count"], 2)

                # 4. Hot-control via `./lifx-studio ctl` (identical PID, max_gap < 0.25s, actual wire optical shifts)
                t_ctl_start = time.monotonic()

                rc_lt, out_lt, err_lt = _run_cmd(
                    [LIFX_STUDIO_BIN, "ctl", "preset", "afterglow", "--variant", "lowtide", "--transition", "0.4", "--json"],
                    env=env,
                )
                self.assertEqual(rc_lt, 0, msg=err_lt)
                lt_t = json.loads(out_lt)["telemetry"]
                self.assertEqual(lt_t["pid"], dpid)
                self.assertEqual(lt_t["preset"], "afterglow")
                self.assertEqual(lt_t["variant"], "lowtide")

                def _settled_lowtide(f):
                    frames = f.frames_510()
                    if len(frames) < 3:
                        return False
                    sig = _wire_optical_signature(frames[-3:])
                    return (
                        abs(lan_engine.shortest_hue_delta(hearth_hue, sig[1])) > 60.0
                        and sig[3] - hearth_k > 180.0
                        and hearth_bri - sig[2] > 0.10
                        and sig[4] < 60.0
                    )

                self.assertTrue(bot_fx.wait_for(_settled_lowtide, timeout=2.5), "Timed out waiting for lowtide optical shift")
                lowtide_rgb, lowtide_hue, lowtide_bri, lowtide_k, lowtide_k_span, lowtide_frame = _wire_optical_signature(bot_fx.frames_510()[-3:])
                self.assertGreater(
                    abs(lan_engine.shortest_hue_delta(hearth_hue, lowtide_hue)),
                    60.0,
                    f"Wire 510 did not shift optically solstice:hearth ({hearth_hue:.1f}°) -> afterglow:lowtide ({lowtide_hue:.1f}°)",
                )
                self.assertGreater(lowtide_k - hearth_k, 180.0, f"Expected Kelvin rise hearth ({hearth_k:.0f}K) -> lowtide ({lowtide_k:.0f}K)")
                self.assertGreater(hearth_bri - lowtide_bri, 0.10, f"Expected luminance drop hearth ({hearth_bri:.3f}) -> lowtide ({lowtide_bri:.3f})")
                self.assertLess(lowtide_k_span, 60.0, f"Expected uniform lowtide Kelvin span, got {lowtide_k_span:.1f}K")

                rc_ns, out_ns, err_ns = _run_cmd(
                    [LIFX_STUDIO_BIN, "ctl", "preset", "night_sky", "--transition", "0.4", "--json"],
                    env=env,
                )
                self.assertEqual(rc_ns, 0, msg=err_ns)
                ns_t = json.loads(out_ns)["telemetry"]
                self.assertEqual(ns_t["pid"], dpid)
                self.assertEqual(ns_t["preset"], "night_sky")

                def _settled_night_sky(f):
                    frames = f.frames_510()
                    if len(frames) < 3:
                        return False
                    sig = _wire_optical_signature(frames[-3:])
                    return (
                        abs(lan_engine.shortest_hue_delta(hearth_hue, sig[1])) > 60.0
                        and (abs(sig[3] - lowtide_k) > 100.0 or sig[4] > 150.0)
                        and _rgb_max_dist(lowtide_frame, sig[5]) > 0.05
                    )

                self.assertTrue(bot_fx.wait_for(_settled_night_sky, timeout=2.5), "Timed out waiting for night_sky optical shift")
                ns_rgb, ns_hue, _ns_bri, ns_k, ns_k_span, ns_frame = _wire_optical_signature(bot_fx.frames_510()[-3:])
                self.assertGreater(
                    abs(lan_engine.shortest_hue_delta(hearth_hue, ns_hue)),
                    60.0,
                    f"Wire 510 did not shift optically to night_sky ({ns_hue:.1f}° vs hearth {hearth_hue:.1f}°)",
                )
                self.assertTrue(
                    abs(ns_k - lowtide_k) > 100.0 or ns_k_span > 150.0,
                    f"Wire 510 did not show night_sky Kelvin/starlight shift (lowtide={lowtide_k:.0f}K, ns={ns_k:.0f}K span={ns_k_span:.0f}K)",
                )
                self.assertGreater(
                    _rgb_max_dist(lowtide_frame, ns_frame),
                    0.05,
                    "Wire 510 RGB frame did not shift optically lowtide -> night_sky",
                )
                self.assertNotEqual(hearth_rgb, lowtide_rgb)
                self.assertNotEqual(lowtide_rgb, ns_rgb)

                # Playlist, next-cue, tune, reset, pause (wire freeze <= 1e-4), resume via studio_cli ctl over live AF_UNIX IPC
                inproc_env = {
                    "LIFX_RUNTIME_DIR": rdir,
                    "LIFX_CONFIG_DIR": cdir,
                    "LIFX_LOOPBACK_ONLY": "1",
                }
                rc_pl, out_pl, err_pl = _run_cli_inproc(["ctl", "playlist", "e2e_show", "--json"], inproc_env)
                self.assertEqual(rc_pl, 0, msg=err_pl)
                self.assertEqual(json.loads(out_pl)["telemetry"]["pid"], dpid)
                self.assertEqual(json.loads(out_pl)["telemetry"]["cue_index"], 0)

                rc_nx, out_nx, err_nx = _run_cli_inproc(["ctl", "next-cue", "--json"], inproc_env)
                self.assertEqual(rc_nx, 0, msg=err_nx)
                self.assertEqual(json.loads(out_nx)["telemetry"]["cue_index"], 1)

                rc_tu, out_tu, err_tu = _run_cli_inproc(
                    ["ctl", "tune", "--brightness", "0.75", "--no-flip-vertical", "--json"],
                    inproc_env,
                )
                self.assertEqual(rc_tu, 0, msg=err_tu)
                tu_m = json.loads(out_tu)["telemetry"]["modifiers"]
                self.assertAlmostEqual(tu_m["brightness"], 0.75, places=2)
                self.assertIs(tu_m["flip_vertical"], False)

                rc_rs, out_rs, err_rs = _run_cli_inproc(["ctl", "reset", "--json"], inproc_env)
                self.assertEqual(rc_rs, 0, msg=err_rs)
                rs_m = json.loads(out_rs)["telemetry"]["modifiers"]
                self.assertAlmostEqual(rs_m["brightness"], 1.0, places=2)
                self.assertAlmostEqual(rs_m["speed"], 1.0, places=2)

                rc_pa, out_pa, err_pa = _run_cli_inproc(["ctl", "pause", "--json"], inproc_env)
                self.assertEqual(rc_pa, 0, msg=err_pa)
                self.assertIs(json.loads(out_pa)["telemetry"]["paused"], True)
                time.sleep(0.08)
                t_pause = time.monotonic()
                for fx in (top_fx, bot_fx):
                    self.assertTrue(fx.wait_for(lambda f: len(f.frames_510(since_ts=t_pause)) >= 3, timeout=1.5))
                    pfs = fx.frames_510(since_ts=t_pause)
                    ref_rgb = _frame_to_rgb(_lan_colors_to_hsbk(pfs[0]["parsed"]["colors"]))
                    for pf in pfs[1:]:
                        cur_rgb = _frame_to_rgb(_lan_colors_to_hsbk(pf["parsed"]["colors"]))
                        self.assertLessEqual(_rgb_max_dist(ref_rgb, cur_rgb), 1e-4, "Wire frames drifted while paused")

                rc_re, out_re, err_re = _run_cli_inproc(["ctl", "resume", "--json"], inproc_env)
                self.assertEqual(rc_re, 0, msg=err_re)
                self.assertIs(json.loads(out_re)["telemetry"]["paused"], False)
                self.assertEqual(json.loads(out_re)["telemetry"]["pid"], dpid)

                # Confirm continuous wire 510 cadence throughout hot switches (max_gap < 0.25s)
                for fx in (top_fx, bot_fx):
                    ctl_frames = fx.frames_510(since_ts=t_ctl_start)
                    self.assertGreaterEqual(len(ctl_frames), 12)
                    max_gap = max(ctl_frames[i]["ts"] - ctl_frames[i - 1]["ts"] for i in range(1, len(ctl_frames)))
                    self.assertLess(max_gap, 0.25, f"{fx.label} wire stutter during ctl hot switches: max_gap={max_gap:.3f}s")

                # 5. Stop via `./lifx-studio deploy stop` -> 1200ms settle, clean state/PID/socket teardown
                rc_stop, out_stop, err_stop = _run_cmd([LIFX_STUDIO_BIN, "deploy", "stop"], env=env)
                self.assertEqual(rc_stop, 0, msg=f"deploy stop failed:\n{out_stop}\n{err_stop}")
                for fx in (top_fx, bot_fx):
                    fx.wait_for(
                        lambda f: len(f.frames_510()) > 0 and f.frames_510()[-1]["parsed"]["duration_ms"] == 1200,
                        timeout=2.0,
                    )
                    self.assertEqual(fx.frames_510()[-1]["parsed"]["duration_ms"], 1200)

                self.assertFalse(os.path.exists(deploy.get_pid_file(rdir)))
                st_end = deploy.read_daemon_state(runtime_dir=rdir)
                self.assertFalse(st_end["running"])
                self.assertFalse(st_end["alive"])
                self.assertIsNone(st_end["pid"])
                self.assertIn("stopped_at", st_end)
                self.assertIsNone(daemon_ipc.query_daemon_telemetry(runtime_dir=rdir, timeout=0.25))
                sock_p = deploy.resolve_ipc_socket_path(runtime_dir=rdir)
                self.assertFalse(os.path.exists(sock_p), f"IPC socket remained after stop: {sock_p}")
            finally:
                deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), runtime_dir=rdir)
                if top_fx:
                    top_fx.stop()
                if bot_fx:
                    bot_fx.stop()


if __name__ == "__main__":
    unittest.main()
