"""
Sprint 02 Verification Suite — Zero-Dep Port of `afterglow` & `night_sky`
and Full 9-Preset Studio Integration.

All network tests run strictly on loopback (127.0.0.1:<ephemeral_port>) with
loopback_only=True / LIFX_LOOPBACK_ONLY=1 and zero real-LAN egress.
"""

import ast
import colorsys
import importlib.util
import io
import json
import math
import os
import signal
import statistics
import subprocess
import sys
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from cli import deploy, studio_cli, tui, wizard
from effects import afterglow, night_sky, studio as effects_studio
from lib import fx_registry, lan_engine
from tests.mock_lifx import MockLifxFixture, assert_valid_lifx_header
from tests._parallel import consume_pre_run, pre_run_module

PYTHON = "/usr/bin/python3"

ALLOWED_TOP_LEVEL_IMPORTS = {
    # Python 3.9 stdlib modules used across repo & tests
    "argparse",
    "ast",
    "colorsys",
    "contextlib",
    "dataclasses",
    "errno",
    "fcntl",
    "gc",
    "hashlib",
    "importlib",
    "io",
    "ipaddress",
    "json",
    "math",
    "os",
    "pty",
    "plistlib",
    "random",
    "re",
    "select",
    "shlex",
    "shutil",
    "signal",
    "socket",
    "stat",
    "statistics",
    "struct",
    "subprocess",
    "sys",
    "tempfile",
    "termios",
    "threading",
    "time",
    "tty",
    "typing",
    "textwrap",
    "unicodedata",
    "unittest",
    "warnings",
    # Local repo packages & modules
    "cli",
    "effects",
    "lib",
    "tests",
    "afterglow",
    "aurora_curtain",
    "bioluminescence",
    "monsoon_glass",
    "night_sky",
    "pendulum_loom",
    "solstice",
    "stained_prism",
    "zen_tide",
}


def _loopback_cfg(targets=None, **kwargs) -> lan_engine.TransportConfig:
    return lan_engine.TransportConfig(
        unicast_targets=list(targets or []),
        loopback_only=True,
        discovery_timeout=kwargs.pop("discovery_timeout", 0.15),
        retry_interval=kwargs.pop("retry_interval", 0.15),
        refresh_interval=kwargs.pop("refresh_interval", 30.0),
        reconnect_error_threshold=kwargs.pop("reconnect_error_threshold", 5),
        **kwargs,
    )


def _frame_deltas(a, b):
    hsv_to_rgb = colorsys.hsv_to_rgb
    max_drgb = 0.0
    max_db = 0.0
    for (h0, s0, b0, _k0), (h1, s1, b1, _k1) in zip(a, b):
        r0, g0, bl0 = hsv_to_rgb((h0 % 360.0) / 360.0, s0, b0)
        r1, g1, bl1 = hsv_to_rgb((h1 % 360.0) / 360.0, s1, b1)
        dr = math.sqrt((r1 - r0) ** 2 + (g1 - g0) ** 2 + (bl1 - bl0) ** 2)
        if dr > max_drgb:
            max_drgb = dr
        db = abs(b1 - b0)
        if db > max_db:
            max_db = db
    return max_drgb, max_db


def _run_concurrent_subprocesses(specs, timeout=20):
    """Launch (label, argv, env) specs concurrently and return dict label -> (rc, out, err)."""
    procs = []
    results = {}
    try:
        for label, argv, env in specs:
            p = subprocess.Popen(
                argv,
                cwd=ROOT_DIR,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            procs.append((label, p))
        for label, p in procs:
            out, err = p.communicate(timeout=timeout)
            results[label] = (p.returncode, out, err)
    finally:
        for _label, p in procs:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=3)
            if p.stdout:
                p.stdout.close()
            if p.stderr:
                p.stderr.close()
    return results


_MOD_PREFIX = "tests.test_sprint02_ports."
_MODULE_PARALLEL_TARGETS = (
    "TestSprint02ZeroDepAndCLI.test_dep02_and_dep04_isolated_imports_cli_defaults_and_variant_validation",
    "TestSprint02StudioIntegrationAndLoopbackWire.test_int01_int02_int03_int04_full_studio_integration",
    "TestSprint02StudioIntegrationAndLoopbackWire.test_net01_loopback_udp_wire_standalone_subprocesses_and_lowtide_floor",
    "TestSprint02AfterglowOptics.test_ag02_lowtide_5h_arc_dimming_slowdown_violet_and_c1_boundary",
    "TestSprint02NightSkyOptics.test_ns02_zero_step_pops_and_zero_muddy_green_across_speeds",
    "TestSprint02AfterglowOptics.test_ag03_per_variant_palettes_smoothness_and_swell_lifecycle",
    "TestSprint02AfterglowOptics.test_ag04_pause_freeze_speed_decoupled_damping_and_crossfade",
    "TestSprint02NightSkyOptics.test_ns03_pause_freeze_wall_dt_damping_and_crossfade",
    "TestSprint02NightSkyOptics.test_ns01_twilight_base_star_contrast_startup_unsynced_and_zone_counts",
    "TestSprint02AfterglowOptics.test_ag01_unsynced_top_bottom_t0_motion_and_zone_counts",
)
def setUpModule():
    pre_run_module(__name__, [_MOD_PREFIX + s for s in _MODULE_PARALLEL_TARGETS], max_workers=4)


class TestSprint02ZeroDepAndCLI(unittest.TestCase):
    """Group A: Zero-dep discipline, import safety & CLI compatibility."""

    def test_dep01_zero_lifxlan_or_third_party_imports(self):
        if consume_pre_run(self):
            return
        files_to_check = [
            "effects/afterglow.py",
            "effects/night_sky.py",
            "effects/night-sky.py",
            "lib/fx_registry.py",
            "effects/studio.py",
            "cli/deploy.py",
            "cli/tui.py",
            "cli/wizard.py",
        ]
        tests_dir = os.path.join(ROOT_DIR, "tests")
        for fn in sorted(os.listdir(tests_dir)):
            if fn.endswith(".py"):
                files_to_check.append(os.path.join("tests", fn))

        for rel in files_to_check:
            full = os.path.join(ROOT_DIR, rel)
            with open(full, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=full)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".")[0]
                        self.assertNotEqual(top, "lifxlan", f"Forbidden lifxlan import in {rel}")
                        self.assertIn(top, ALLOWED_TOP_LEVEL_IMPORTS, f"Unexpected non-stdlib import '{top}' in {rel}")
                elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    top = node.module.split(".")[0]
                    self.assertNotEqual(top, "lifxlan", f"Forbidden lifxlan import in {rel}")
                    self.assertIn(top, ALLOWED_TOP_LEVEL_IMPORTS, f"Unexpected non-stdlib import '{top}' in {rel}")

        # Legacy effects/morning.py remains untouched
        morning_path = os.path.join(ROOT_DIR, "effects/morning.py")
        self.assertTrue(os.path.exists(morning_path))
        diff = subprocess.run(
            ["git", "diff", "--", "effects/morning.py"],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(diff.returncode, 0)
        self.assertEqual(diff.stdout.strip(), "", "effects/morning.py must remain untouched")

    def test_dep02_and_dep04_isolated_imports_cli_defaults_and_variant_validation(self):
        if consume_pre_run(self):
            return
        base_env = os.environ.copy()
        iso_batch_code = "\n".join([
            "import io, json, os, runpy, sys",
            "from contextlib import redirect_stdout",
            "orig_path = list(sys.path)",
            "tasks = json.loads(sys.argv[1])",
            "outs = {}",
            "for label, rel, args in tasks:",
            "    sys.path[:] = list(orig_path)",
            "    if rel is None:",
            "        sys.path.insert(0, '.')",
            "        import lib.lan_engine, lib.fx_registry, cli.studio_cli, cli.deploy, cli.tui, cli.wizard, effects.studio, effects.afterglow, effects.night_sky",
            "        outs[label] = 'OK'",
            "        continue",
            "    sys.argv = [rel] + args",
            "    buf = io.StringIO()",
            "    try:",
            "        with redirect_stdout(buf):",
            "            runpy.run_path(os.path.abspath(rel), run_name='__main__')",
            "    except SystemExit as exc:",
            "        if exc.code not in (None, 0):",
            "            raise",
            "    outs[label] = buf.getvalue()",
            "forbidden = {'lifxlan', 'yaml', 'numpy', 'sounddevice', 'rich', 'pytest'} & set(sys.modules)",
            "assert not forbidden, f'Forbidden imports loaded: {forbidden}'",
            "print('__ISO_JSON__:' + json.dumps(outs))",
        ])
        specs = [
            (
                "iso_a",
                [
                    PYTHON, "-I", "-c", iso_batch_code,
                    json.dumps([
                        ["isolated_imports", None, []],
                        ["ag_default", "effects/afterglow.py", ["--dry-run"]],
                        ["ag_afterglow", "effects/afterglow.py", ["afterglow", "--fps", "6", "--dry-run"]],
                    ]),
                ],
                base_env,
            ),
            (
                "iso_b",
                [
                    PYTHON, "-I", "-c", iso_batch_code,
                    json.dumps([
                        ["ag_lowtide", "effects/afterglow.py", ["lowtide", "--fps", "6", "--dry-run"]],
                        ["ns_iso", "effects/night_sky.py", ["--fps", "6", "--dry-run"]],
                        ["ns_hyphen_iso", "effects/night-sky.py", ["--fps", "6", "--dry-run"]],
                    ]),
                ],
                base_env,
            ),
        ]
        res = {}
        res_lock = threading.Lock()

        def _run_spec(label, argv, env):
            p = subprocess.Popen(
                argv,
                cwd=ROOT_DIR,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                out, err = p.communicate(timeout=25)
                rc = p.returncode
            finally:
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=3)
                if p.stdout:
                    p.stdout.close()
                if p.stderr:
                    p.stderr.close()
            with res_lock:
                res[label] = (rc, out, err)

        threads = [threading.Thread(target=_run_spec, args=sp, daemon=True) for sp in specs]
        for th in threads:
            th.start()

        # Exercise all 5 afterglow variants + night_sky + invalid-variant exits through main()
        orig_argv = list(sys.argv)
        try:
            for v in afterglow.PALETTES:
                buf1 = io.StringIO()
                sys.argv = ["effects/afterglow.py", v, "--fps", "4", "--dry-run"]
                with redirect_stdout(buf1):
                    afterglow.main()
                self.assertIn(f"[{v}]", buf1.getvalue())

                buf2 = io.StringIO()
                sys.argv = ["effects/studio.py", "afterglow", "--variant", v, "--fps", "4", "--dry-run"]
                with redirect_stdout(buf2):
                    effects_studio.main()
                self.assertIn(f"[{v}]", buf2.getvalue())

            buf3 = io.StringIO()
            sys.argv = ["effects/studio.py", "night_sky", "--fps", "4", "--dry-run"]
            with redirect_stdout(buf3):
                effects_studio.main()
            self.assertIn("Night Sky", buf3.getvalue())

            for bad_fn, bad_argv in (
                (afterglow.main, ["effects/afterglow.py", "bogus", "--dry-run"]),
                (effects_studio.main, ["effects/studio.py", "afterglow", "--variant", "bogus", "--dry-run"]),
                (effects_studio.main, ["effects/studio.py", "night_sky", "--variant", "bogus", "--dry-run"]),
            ):
                sys.argv = bad_argv
                b_out, b_err = io.StringIO(), io.StringIO()
                with redirect_stdout(b_out), redirect_stderr(b_err):
                    with self.assertRaises(SystemExit) as cm:
                        bad_fn()
                self.assertNotIn(cm.exception.code, (None, 0), f"{bad_argv} unexpectedly succeeded")
        finally:
            sys.argv = orig_argv

        for th in threads:
            th.join(timeout=30.0)
            self.assertFalse(th.is_alive(), "test_dep02_and_dep04 subprocess worker timed out")

        merged_outs = {}
        for batch_key in ("iso_a", "iso_b"):
            rc, out, err = res[batch_key]
            self.assertEqual(rc, 0, f"{batch_key} failed (rc={rc}): out={out} err={err}")
            marker_line = next((ln for ln in reversed(out.splitlines()) if ln.startswith("__ISO_JSON__:")), None)
            self.assertIsNotNone(marker_line, f"{batch_key} missing JSON summary")
            merged_outs.update(json.loads(marker_line[len("__ISO_JSON__:"):]))

        for ok_key in ("isolated_imports", "ag_default", "ag_afterglow", "ag_lowtide", "ns_iso", "ns_hyphen_iso"):
            self.assertIn(ok_key, merged_outs)
            self.assertTrue(merged_outs[ok_key].strip(), f"{ok_key} produced empty output")
        self.assertIn("[afterglow]", merged_outs["ag_default"])

        # Verify studio.py propagates --brightness and --speed to afterglow & night_sky
        # while OrchestratorEngine does NOT double-apply them.
        for preset, variant in (("afterglow", "velvet"), ("night_sky", None)):
            _t, _d, _ff, factory = effects_studio.build_renderer_factory(preset, variant=variant)
            r_dim = factory(zone_count=24, role="bottom", fixture_index=0, brightness=0.45, speed=2.2)
            self.assertAlmostEqual(r_dim.brightness, 0.45, places=5)
            self.assertAlmostEqual(r_dim.speed, 2.2, places=5)

            eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
            eng.load_preset(
                preset,
                variant=variant,
                modifiers=fx_registry.ModifierSpec(brightness=0.5, speed=2.5),
                transition_sec=0.0,
            )
            rend = next(iter(eng.active_slot.renderers.values()))
            self.assertAlmostEqual(rend.brightness, 1.0, places=5)
            self.assertAlmostEqual(rend.speed, 1.0, places=5)

    def test_dep03_hyphenated_night_sky_import_safety(self):
        hyphen_path = os.path.join(ROOT_DIR, "effects/night-sky.py")
        threads_before = threading.active_count()
        buf = io.StringIO()
        spec = importlib.util.spec_from_file_location("night_sky_hyphen_test", hyphen_path)
        mod = importlib.util.module_from_spec(spec)
        with redirect_stdout(buf):
            spec.loader.exec_module(mod)

        self.assertEqual(buf.getvalue(), "", "Importing effects/night-sky.py must emit zero stdout")
        self.assertEqual(threading.active_count(), threads_before, "Importing effects/night-sky.py spawned threads")
        self.assertNotIn("lifxlan", sys.modules)
        self.assertIs(mod.NightSkyRenderer, night_sky.NightSkyRenderer)
        self.assertIs(mod.run_live, night_sky.run_live)
        self.assertIs(mod.main, night_sky.main)


class TestSprint02AfterglowOptics(unittest.TestCase):
    """Group B: afterglow optical & behavioral fidelity across all 5 variants."""

    def test_ag01_unsynced_top_bottom_t0_motion_and_zone_counts(self):
        if consume_pre_run(self):
            return
        for variant in afterglow.PALETTES:
            bot = afterglow.AfterglowRenderer(24, "bottom", 0, variant=variant)
            top = afterglow.AfterglowRenderer(24, "top", 1, variant=variant)
            self.assertNotAlmostEqual(bot.phase, top.phase, places=2)

            fb0 = bot.render_hsbk(0.0, 0.05)
            ft0 = top.render_hsbk(0.0, 0.05)
            max_tb, _ = _frame_deltas(fb0, ft0)
            self.assertGreater(max_tb, 0.005, f"{variant} Top/Bottom too synced at t=0: {max_tb}")

            fb_end, ft_end = fb0, ft0
            for step in range(1, 41):
                t = step * 0.05
                fb_end = bot.render_hsbk(t, 0.05)
                ft_end = top.render_hsbk(t, 0.05)
            self.assertGreater(_frame_deltas(fb0, fb_end)[0], 0.001, f"{variant} bottom frozen over [0, 2s]")
            self.assertGreater(_frame_deltas(ft0, ft_end)[0], 0.001, f"{variant} top frozen over [0, 2s]")

        for zc in (1, 16, 24, 32):
            r = afterglow.AfterglowRenderer(zc, "bottom", 0, variant="lowtide")
            f = r.render_hsbk(0.5, 0.05)
            self.assertEqual(len(f), zc)

    def test_ag02_lowtide_5h_arc_dimming_slowdown_violet_and_c1_boundary(self):
        if consume_pre_run(self):
            return
        self.assertEqual(afterglow.PALETTES["lowtide"]["arc_hours"], 5.0)
        lt = afterglow.AfterglowRenderer(24, "bottom", 0, variant="lowtide")
        self.assertAlmostEqual(lt.arc_progress(0.0), 0.0, places=6)
        self.assertAlmostEqual(lt.arc_progress(2.5 * 3600.0), 0.5, places=6)
        self.assertAlmostEqual(lt.arc_progress(5.0 * 3600.0), 1.0, places=6)
        self.assertAlmostEqual(lt.arc_progress(6.0 * 3600.0), 1.0, places=6)

        # Non-lowtide variants have zero arc progress
        for v in ("afterglow", "velvet", "candlelight", "noir"):
            rv = afterglow.AfterglowRenderer(24, "bottom", 0, variant=v)
            self.assertEqual(rv.arc_progress(5.0 * 3600.0), 0.0)

        # 60s window averages at 0h, 2.5h, 5.0h, 6.0h (direct renderer)
        stats = {}
        hue_b = afterglow.PALETTES["lowtide"]["hue_b"]
        for hrs in (0.0, 2.5, 5.0, 6.0):
            r = afterglow.AfterglowRenderer(24, "bottom", 0, variant="lowtide")
            t0 = hrs * 3600.0
            bri_sum = 0.0
            dist_sum = 0.0
            min_b = 1.0
            count = 0
            # Sample 60s at 5 Hz (300 steps)
            for step in range(300):
                f = r.render_hsbk(t0 + step * 0.20, 0.20)
                for h, _s, b, _k in f:
                    bri_sum += b
                    dist_sum += abs(lan_engine.shortest_hue_delta(h, hue_b))
                    if b < min_b:
                        min_b = b
                    count += 1
            stats[hrs] = (bri_sum / count, dist_sum / count, min_b)

        b0, d0, _ = stats[0.0]
        b25, d25, _ = stats[2.5]
        b5, d5, min_b5 = stats[5.0]
        b6, _d6, _ = stats[6.0]
        self.assertGreater(b0, b25)
        self.assertGreater(b25, b5)
        ratio = b5 / b0
        self.assertTrue(0.35 <= ratio <= 0.55, f"lowtide 5h dim ratio out of range: {ratio:.4f}")
        self.assertLessEqual(abs(b6 - b5) / b0, 0.08)
        self.assertGreater(d0, d25)
        self.assertGreater(d25, d5)
        self.assertLess(min_b5, 0.03)
        self.assertGreaterEqual(min_b5, 0.008)

        # Verify through OrchestratorEngine with default ModifierSpec (no 0.03 floor clipping; full 60s window)
        eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
        eng.load_preset("afterglow", variant="lowtide", transition_sec=0.0)
        b_eng_0 = []
        for _ in range(300):
            frames = eng.step_frame(0.2)
            for zs in frames.values():
                b_eng_0.extend(z[2] for z in zs)
        eng.active_slot.sim_time = 5.0 * 3600.0
        b_eng_5 = []
        for _ in range(300):
            frames = eng.step_frame(0.2)
            for zs in frames.values():
                b_eng_5.extend(z[2] for z in zs)
        self.assertLess(min(b_eng_5), 0.03, "ModifierSpec clipped lowtide trough brightness at 0.03!")
        self.assertGreaterEqual(min(b_eng_5), 0.008)
        eng_ratio = (sum(b_eng_5) / len(b_eng_5)) / (sum(b_eng_0) / len(b_eng_0))
        self.assertTrue(0.35 <= eng_ratio <= 0.55, f"Engine lowtide ratio={eng_ratio:.4f}")

        # Breath cadence slowdown (1.0 -> 1.5x) over 120s window + exact analytical derivative
        def _mean_crossings(hrs):
            r = afterglow.AfterglowRenderer(24, "bottom", 0, variant="lowtide")
            t0 = hrs * 3600.0
            vals = []
            for step in range(600):  # 120s @ 5Hz
                f = r.render_hsbk(t0 + step * 0.20, 0.20)
                vals.append(sum(z[2] for z in f) / len(f))
            mu = sum(vals) / len(vals)
            return sum(1 for i in range(1, len(vals)) if (vals[i - 1] - mu) * (vals[i] - mu) < 0.0)

        c0 = _mean_crossings(0.0)
        c5 = _mean_crossings(5.0)
        cadence_ratio = c0 / max(1, c5)
        self.assertTrue(1.35 <= cadence_ratio <= 1.65, f"lowtide cadence ratio={cadence_ratio:.3f} (c0={c0}, c5={c5})")

        eps = 0.01
        d_0 = (lt.breath_time(eps) - lt.breath_time(0.0)) / eps
        d_5_lo = (lt.breath_time(18000.0) - lt.breath_time(18000.0 - eps)) / eps
        d_5_hi = (lt.breath_time(18000.0 + eps) - lt.breath_time(18000.0)) / eps
        d_6 = (lt.breath_time(21600.0 + eps) - lt.breath_time(21600.0)) / eps
        self.assertAlmostEqual(d_0, 1.0, places=3)
        self.assertAlmostEqual(d_5_lo, 1.0 / 1.5, places=3)
        self.assertAlmostEqual(d_5_hi, 1.0 / 1.5, places=3)
        self.assertAlmostEqual(d_6, 1.0 / 1.5, places=3)

        # C1 boundary continuity across t = 17999..18001s at dt=0.05s
        rb = afterglow.AfterglowRenderer(24, "bottom", 0, variant="lowtide")
        rb.render_hsbk(17998.95, 0.05)
        prev = rb.render_hsbk(17999.0, 0.05)
        for step in range(1, 41):
            cur = rb.render_hsbk(17999.0 + step * 0.05, 0.05)
            drgb, db = _frame_deltas(prev, cur)
            self.assertLessEqual(drgb, 0.02, f"5h boundary dRGB={drgb:.5f}")
            self.assertLessEqual(db, 0.015, f"5h boundary dBri={db:.5f}")
            prev = cur

    def test_ag03_per_variant_palettes_smoothness_and_swell_lifecycle(self):
        if consume_pre_run(self):
            return
        hsb_to_rgb = lan_engine.hsb_to_rgb
        rep_frames = {v: [] for v in afterglow.PALETTES}

        for v in afterglow.PALETTES:
            bot = afterglow.AfterglowRenderer(24, "bottom", 0, variant=v)
            top = afterglow.AfterglowRenderer(24, "top", 1, variant=v)
            pb_rgb = pt_rgb = pb_b = pt_b = None
            sat_sum = k_sum = n_samples = 0.0

            for step in range(600):  # 30s at 20Hz
                t = step * 0.05
                fb = bot.render_hsbk(t, 0.05)
                ft = top.render_hsbk(t, 0.05)
                if step % 20 == 0:
                    rep_frames[v].append(fb)
                for frame in (fb, ft):
                    for h, s, b, k in frame:
                        if not (0.0 <= h <= 360.0 and 0.0 <= s <= 1.0 and 0.008 <= b <= 0.92 and 1500.0 <= k <= 9000.0):
                            self.fail(f"{v} out-of-bounds HSBK {(h, s, b, k)}")
                        if v == "afterglow":
                            if not (h >= 335.0 or h <= 45.0):
                                self.fail(f"afterglow non-warm hue {h:.1f}")
                        elif v == "lowtide":
                            if not (165.0 <= h <= 285.0):
                                self.fail(f"lowtide hue out of arc: {h:.1f}")
                        sat_sum += s
                        k_sum += k
                        n_samples += 1

                cb_b = [z[2] for z in fb]
                ct_b = [z[2] for z in ft]
                cb_rgb = [hsb_to_rgb(z[0], z[1], z[2]) for z in fb]
                ct_rgb = [hsb_to_rgb(z[0], z[1], z[2]) for z in ft]
                if pb_b is not None:
                    max_db = max(
                        max(abs(a - b) for a, b in zip(cb_b, pb_b)),
                        max(abs(a - b) for a, b in zip(ct_b, pt_b)),
                    )
                    max_dr_sq = max(
                        max((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2 for a, b in zip(cb_rgb, pb_rgb)),
                        max((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2 for a, b in zip(ct_rgb, pt_rgb)),
                    )
                    if max_db > 0.04:
                        self.fail(f"{v} max_dBri={max_db:.5f}")
                    if max_dr_sq > 0.06 * 0.06:
                        self.fail(f"{v} max_dRGB={math.sqrt(max_dr_sq):.5f}")
                pb_b, pt_b, pb_rgb, pt_rgb = cb_b, ct_b, cb_rgb, ct_rgb

            mean_sat = sat_sum / n_samples
            mean_k = k_sum / n_samples
            if v == "velvet":
                self.assertGreaterEqual(mean_sat, 0.80)
            elif v == "candlelight":
                self.assertTrue(1850.0 <= mean_k <= 1950.0)
            elif v == "noir":
                self.assertTrue(2650.0 <= mean_k <= 2750.0)

        # All 5 variants mutually distinct across the 30s window
        vlist = list(afterglow.PALETTES.keys())
        for i in range(len(vlist)):
            for j in range(i + 1, len(vlist)):
                dr = max(
                    _frame_deltas(fa, fb)[0]
                    for fa, fb in zip(rep_frames[vlist[i]], rep_frames[vlist[j]])
                )
                self.assertGreater(dr, 0.02, f"{vlist[i]} vs {vlist[j]} too similar: dRGB={dr:.4f}")

        # Swell lifecycle: clean activation, brightness boost, clean expiration, zero discontinuity
        rs = afterglow.AfterglowRenderer(24, "bottom", 0, variant="afterglow", seed=77)
        r_ctrl = afterglow.AfterglowRenderer(24, "bottom", 0, variant="afterglow", seed=77)
        sw = afterglow.Swell(24, afterglow.PALETTES["afterglow"]["swell_gain"], rs.rng)
        rs.swell = sw
        r_ctrl.swell = None
        # Prevent ctrl from spawning a random swell during comparison
        max_boost = 0.0
        prev = None
        expired = False
        for step in range(220):  # 11s covers full swell [5..9s]
            t = step * 0.05
            f_sw = rs.render_hsbk(t, 0.05)
            r_ctrl.swell = None
            f_no = r_ctrl.render_hsbk(t, 0.05)
            max_boost = max(max_boost, max(a[2] - b[2] for a, b in zip(f_sw, f_no)))
            if prev is not None:
                dr, db = _frame_deltas(prev, f_sw)
                self.assertLessEqual(db, 0.04)
                self.assertLessEqual(dr, 0.06)
            prev = f_sw
            if sw.done():
                expired = True
        self.assertTrue(expired, "Swell never expired cleanly")
        self.assertGreater(max_boost, 0.005, "Swell did not boost brightness")

    def test_ag04_pause_freeze_speed_decoupled_damping_and_crossfade(self):
        if consume_pre_run(self):
            return
        eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
        for v in afterglow.PALETTES:
            if eng.paused:
                eng.toggle_pause()
            eng.load_preset("afterglow", variant=v, transition_sec=0.0)
            for _ in range(30):
                eng.step_frame(0.05)
            eng.toggle_pause()
            ref = eng.step_frame(0.05)
            for _ in range(150):
                cur = eng.step_frame(0.05)
                for ser in ref:
                    if cur[ser] != ref[ser]:
                        dr, db = _frame_deltas(ref[ser], cur[ser])
                        self.assertLessEqual(dr, 1e-4)
                        self.assertLessEqual(db, 1e-4)

        # Direct renderer zero-dt freeze leaves shimmer, active Swell.elapsed, and rng untouched
        r = afterglow.AfterglowRenderer(24, "bottom", 0, variant="afterglow")
        r.swell = afterglow.Swell(24, 0.35, r.rng)
        for step in range(20):
            r.render_hsbk(step * 0.05, 0.05)
        sh_before = list(r.shimmer)
        sw_before = r.swell.elapsed
        rng_before = r.rng.getstate()
        ref_f = r.render_hsbk(1.0, 0.0, sim_dt=0.0)
        for _ in range(20):
            self.assertEqual(r.render_hsbk(1.0, 0.0, sim_dt=0.0), ref_f)
        self.assertEqual(r.shimmer, sh_before)
        self.assertEqual(r.swell.elapsed, sw_before)
        self.assertEqual(r.rng.getstate(), rng_before)

        # Speed-decoupled wall-dt damper + sim_dt scaling
        alphas = {}
        for spd in (0.2, 1.0, 3.0):
            e = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
            e.load_preset("afterglow", variant="lowtide", modifiers=fx_registry.ModifierSpec(speed=spd), transition_sec=0.0)
            rend = next(iter(e.active_slot.renderers.values()))
            seen = []
            orig = rend.damper.smooth

            def _spy(raw, dt, _o=orig, _s=seen):
                _s.append(dt)
                return _o(raw, dt)

            rend.damper.smooth = _spy
            for _ in range(10):
                e.step_frame(0.05)
            alphas[spd] = 1.0 - math.exp(-seen[-1] / rend.damper.tau)
        self.assertLessEqual(abs(alphas[0.2] - alphas[3.0]), 1e-6)

        # Stateful swell/shimmer scales with sim_dt
        r_slow = afterglow.AfterglowRenderer(24, "bottom", 0, variant="afterglow", seed=99)
        r_fast = afterglow.AfterglowRenderer(24, "bottom", 0, variant="afterglow", seed=99)
        r_slow.swell = afterglow.Swell(24, 0.35, r_slow.rng)
        r_fast.swell = afterglow.Swell(24, 0.35, r_fast.rng)
        for step in range(20):
            r_slow.render_hsbk(step * 0.05, 0.05, sim_dt=0.05 * 0.2)
            r_fast.render_hsbk(step * 0.05, 0.05, sim_dt=0.05 * 3.0)
        self.assertAlmostEqual(r_fast.swell.elapsed / r_slow.swell.elapsed, 15.0, places=5)

        # Crossfade solstice -> afterglow:lowtide + mid-crossfade retarget -> night_sky
        ex = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
        ex.load_preset("solstice", variant="hearth", transition_sec=0.0)
        prev = None
        for _ in range(25):
            prev = ex.step_frame(0.05)
        ex.load_preset("afterglow", variant="lowtide", transition_sec=4.0)
        for _ in range(40):
            cur = ex.step_frame(0.05)
            for ser in prev:
                dr, db = _frame_deltas(prev[ser], cur[ser])
                self.assertLessEqual(dr, 0.03)
                self.assertLessEqual(db, 0.025)
            prev = cur
        ex.load_preset("night_sky", transition_sec=4.0)
        self.assertIsInstance(ex.prev_slot, fx_registry._FrozenFrameSlot)
        for step in range(85):
            cur = ex.step_frame(0.05)
            for ser in prev:
                dr, db = _frame_deltas(prev[ser], cur[ser])
                if step < 15:
                    self.assertLessEqual(dr, 0.03, f"mid-xfade retarget step {step} dRGB={dr:.4f}")
                    self.assertLessEqual(db, 0.025, f"mid-xfade retarget step {step} dBri={db:.4f}")
                else:
                    self.assertLessEqual(dr, 0.08, f"xfade->night_sky step {step} dRGB={dr:.4f}")
                    self.assertLessEqual(db, 0.05, f"xfade->night_sky step {step} dBri={db:.4f}")
            prev = cur


class TestSprint02NightSkyOptics(unittest.TestCase):
    """Group C: night_sky twilight base, starlight contrast, smoothness & pause/xfade."""

    def test_ns01_twilight_base_star_contrast_startup_unsynced_and_zone_counts(self):
        if consume_pre_run(self):
            return
        # Resting non-twinkling zones stay in deep twilight blue-violet
        r_rest = night_sky.NightSkyRenderer(24, "bottom", 0)
        r_rest.twinkles = [None] * 24
        f_rest = r_rest.render_hsbk(0.0, 0.05, sim_dt=0.0)
        for h, s, b, k in f_rest:
            self.assertTrue(265.0 <= h <= 290.0, f"Resting hue={h}")
            self.assertGreaterEqual(s, 0.75)
            self.assertTrue(0.020 <= b <= 0.055, f"Resting bri={b}")
            self.assertTrue(2300.0 <= k <= 2700.0, f"Resting kelvin={k}")

        # Startup twinkles alive at t=0, independent Top/Bottom starfields, localized contrast
        bot = night_sky.NightSkyRenderer(24, "bottom", 0)
        top = night_sky.NightSkyRenderer(24, "top", 1)
        self.assertTrue(any(tw is not None for tw in bot.twinkles))
        self.assertTrue(any(tw is not None for tw in top.twinkles))

        fb0 = bot.render_hsbk(0.0, 0.05)
        ft0 = top.render_hsbk(0.0, 0.05)
        max_tb_diff = _frame_deltas(fb0, ft0)[0]
        max_bri = max_k = max_contrast = 0.0
        min_sat = 1.0
        for step in range(1, 600):  # 30s at 20Hz
            t = step * 0.05
            fb = bot.render_hsbk(t, 0.05)
            ft = top.render_hsbk(t, 0.05)
            if step % 10 == 0:
                dr_tb, _ = _frame_deltas(fb, ft)
                if dr_tb > max_tb_diff:
                    max_tb_diff = dr_tb
            for frame in (fb, ft):
                bs = [z[2] for z in frame]
                contrast = max(bs) - statistics.median(bs)
                if contrast > max_contrast:
                    max_contrast = contrast
                for _h, s, b, k in frame:
                    if b > max_bri:
                        max_bri = b
                    if s < min_sat:
                        min_sat = s
                    if k > max_k:
                        max_k = k

        self.assertGreaterEqual(max_bri, 0.25)
        self.assertLessEqual(min_sat, 0.35)
        self.assertGreaterEqual(max_k, 4500.0)
        self.assertGreaterEqual(max_contrast, 0.20)
        self.assertGreater(max_tb_diff, 0.05)

        for zc in (1, 16, 24, 32):
            rz = night_sky.NightSkyRenderer(zc, "bottom", 0)
            self.assertEqual(len(rz.render_hsbk(0.5, 0.05)), zc)

    def test_ns02_zero_step_pops_and_zero_muddy_green_across_speeds(self):
        if consume_pre_run(self):
            return
        hsb_to_rgb = lan_engine.hsb_to_rgb
        for spd, bri_lim, rgb_lim in ((0.2, 0.05, 0.08), (1.0, 0.05, 0.08), (3.0, 0.10, 0.16)):
            bot = night_sky.NightSkyRenderer(24, "bottom", 0, speed=spd)
            top = night_sky.NightSkyRenderer(24, "top", 1, speed=spd)
            pb_b = pt_b = pb_rgb = pt_rgb = None
            for step in range(600):
                t = step * 0.05
                fb = bot.render_hsbk(t, 0.05)
                ft = top.render_hsbk(t, 0.05)
                for frame in (fb, ft):
                    for h, s, b, k in frame:
                        if not (0.0 <= h <= 360.0 and 0.0 <= s <= 1.0 and 0.0 <= b <= 1.0 and 1500.0 <= k <= 9000.0):
                            self.fail(f"night_sky out-of-bounds HSBK {(h, s, b, k)}")
                        if s > 0.05 and 65.0 < h < 175.0:
                            self.fail(f"Muddy green hue={h:.1f} sat={s:.2f} spd={spd}")
                cb_b = [z[2] for z in fb]
                ct_b = [z[2] for z in ft]
                cb_rgb = [hsb_to_rgb(z[0], z[1], z[2]) for z in fb]
                ct_rgb = [hsb_to_rgb(z[0], z[1], z[2]) for z in ft]
                if pb_b is not None:
                    max_db = max(
                        max(abs(a - b) for a, b in zip(cb_b, pb_b)),
                        max(abs(a - b) for a, b in zip(ct_b, pt_b)),
                    )
                    max_dr_sq = max(
                        max((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2 for a, b in zip(cb_rgb, pb_rgb)),
                        max((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 + (a[2] - b[2]) ** 2 for a, b in zip(ct_rgb, pt_rgb)),
                    )
                    if max_db > bri_lim:
                        self.fail(f"night_sky spd={spd} dBri={max_db:.5f}")
                    if max_dr_sq > rgb_lim * rgb_lim:
                        self.fail(f"night_sky spd={spd} dRGB={math.sqrt(max_dr_sq):.5f}")
                pb_b, pt_b, pb_rgb, pt_rgb = cb_b, ct_b, cb_rgb, ct_rgb

    def test_ns03_pause_freeze_wall_dt_damping_and_crossfade(self):
        if consume_pre_run(self):
            return
        eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
        eng.load_preset("night_sky", transition_sec=0.0)
        for _ in range(30):
            eng.step_frame(0.05)
        eng.toggle_pause()
        ref = eng.step_frame(0.05)
        for _ in range(150):
            cur = eng.step_frame(0.05)
            for ser in ref:
                if cur[ser] != ref[ser]:
                    dr, db = _frame_deltas(ref[ser], cur[ser])
                    self.assertLessEqual(dr, 1e-4)
                    self.assertLessEqual(db, 1e-4)

        # Direct renderer zero-dt freeze leaves twinkle ages, slots, rng, and RGBZoneDamper untouched
        r = night_sky.NightSkyRenderer(24, "bottom", 0)
        for step in range(15):
            r.render_hsbk(step * 0.05, 0.05)
        tw_state = [(i, tw.elapsed) for i, tw in enumerate(r.twinkles) if tw is not None]
        rng_before = r.rng.getstate()
        f0 = r.render_hsbk(0.75, 0.0, sim_dt=0.0)
        for _ in range(25):
            self.assertEqual(r.render_hsbk(0.75, 0.0, sim_dt=0.0), f0)
        self.assertEqual([(i, tw.elapsed) for i, tw in enumerate(r.twinkles) if tw is not None], tw_state)
        self.assertEqual(r.rng.getstate(), rng_before)

        # Wall-dt damper invariance + sim_dt scaling
        alphas = {}
        for spd in (0.2, 1.0, 3.0):
            e = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
            e.load_preset("night_sky", modifiers=fx_registry.ModifierSpec(speed=spd), transition_sec=0.0)
            rend = next(iter(e.active_slot.renderers.values()))
            seen = []
            orig = rend.damper.smooth

            def _spy(raw, dt, _o=orig, _s=seen):
                _s.append(dt)
                return _o(raw, dt)

            rend.damper.smooth = _spy
            for _ in range(10):
                e.step_frame(0.05)
            alphas[spd] = 1.0 - math.exp(-seen[-1] / rend.damper.tau)
        self.assertLessEqual(abs(alphas[0.2] - alphas[3.0]), 1e-6)

        r_slow = night_sky.NightSkyRenderer(24, "bottom", 0, seed=55)
        r_fast = night_sky.NightSkyRenderer(24, "bottom", 0, seed=55)
        idx = next(i for i, tw in enumerate(r_slow.twinkles) if tw is not None)
        e0 = r_slow.twinkles[idx].elapsed
        r_slow.render_hsbk(0.05, 0.05, sim_dt=0.05 * 0.2)
        r_fast.render_hsbk(0.05, 0.05, sim_dt=0.05 * 3.0)
        self.assertAlmostEqual(r_slow.twinkles[idx].elapsed - e0, 0.01, places=6)
        self.assertAlmostEqual(r_fast.twinkles[idx].elapsed - e0, 0.15, places=6)

        # Crossfade night_sky -> aurora_curtain and mid-crossfade retarget -> afterglow:velvet
        ex = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
        ex.load_preset("night_sky", transition_sec=0.0)
        prev = None
        for _ in range(25):
            prev = ex.step_frame(0.05)
        ex.load_preset("aurora_curtain", transition_sec=4.0)
        for _ in range(40):
            cur = ex.step_frame(0.05)
            for ser in prev:
                dr, db = _frame_deltas(prev[ser], cur[ser])
                self.assertLessEqual(dr, 0.08)
                self.assertLessEqual(db, 0.05)
            prev = cur
        ex.load_preset("afterglow", variant="velvet", transition_sec=4.0)
        self.assertIsInstance(ex.prev_slot, fx_registry._FrozenFrameSlot)
        for step in range(85):
            cur = ex.step_frame(0.05)
            for ser in prev:
                dr, db = _frame_deltas(prev[ser], cur[ser])
                self.assertLessEqual(dr, 0.03, f"retarget->velvet step {step} dRGB={dr:.4f}")
                self.assertLessEqual(db, 0.025, f"retarget->velvet step {step} dBri={db:.4f}")
            prev = cur


class TestSprint02StudioIntegrationAndLoopbackWire(unittest.TestCase):
    """Group D: 9-preset registry, deploy, TUI hotkeys, wizard, and loopback UDP wire tests."""

    def test_int01_int02_int03_int04_full_studio_integration(self):
        if consume_pre_run(self):
            return
        # Run read-only studio_cli checks in-process (same parser/handlers, zero extra forks)
        cli_specs = [
            ("cli_list", ["list"]),
            ("cli_play_ag", ["play", "afterglow", "--variant", "lowtide", "--dry-run", "--dry-seconds", "4"]),
            ("cli_play_ns", ["play", "night_sky", "--dry-run", "--dry-seconds", "4"]),
            ("cli_dep_daemon", ["deploy", "daemon", "afterglow", "--variant", "velvet", "--dry-run"]),
            ("cli_dep_agent", ["deploy", "launchagent", "night_sky", "--dry-run"]),
        ]
        res = {}
        orig_argv = list(sys.argv)
        old_lb = os.environ.get("LIFX_LOOPBACK_ONLY")
        os.environ["LIFX_LOOPBACK_ONLY"] = "1"
        try:
            for label, argv in cli_specs:
                sys.argv = ["cli/studio_cli.py"] + argv
                buf_o, buf_e = io.StringIO(), io.StringIO()
                rc = 0
                try:
                    with redirect_stdout(buf_o), redirect_stderr(buf_e):
                        studio_cli.main()
                except SystemExit as exc:
                    rc = 0 if exc.code in (None, 0) else (exc.code if isinstance(exc.code, int) else 1)
                res[label] = (rc, buf_o.getvalue(), buf_e.getvalue())
        finally:
            sys.argv = orig_argv
            if old_lb is None:
                os.environ.pop("LIFX_LOOPBACK_ONLY", None)
            else:
                os.environ["LIFX_LOOPBACK_ONLY"] = old_lb

        # S2-INT-01: 9 built-in presets + 5-variant cycle_variant
        keys = list(fx_registry.BUILTIN_PRESETS.keys())
        self.assertEqual(len(keys), 9)
        self.assertIn("afterglow", keys)
        self.assertIn("night_sky", keys)
        self.assertEqual(
            fx_registry.BUILTIN_PRESETS["afterglow"]["variants"],
            ["afterglow", "velvet", "candlelight", "noir", "lowtide"],
        )
        self.assertEqual(fx_registry.BUILTIN_PRESETS["afterglow"]["default_variant"], "afterglow")
        self.assertEqual(fx_registry.BUILTIN_PRESETS["night_sky"]["variants"], [])

        eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
        eng.load_preset("afterglow", variant="afterglow", transition_sec=0.0)
        seen_cycle = [eng.active_slot.variant]
        for _ in range(5):
            seen_cycle.append(eng.cycle_variant(transition_sec=0.0))
        self.assertEqual(seen_cycle, ["afterglow", "velvet", "candlelight", "noir", "lowtide", "afterglow"])

        # S2-INT-02: deploy.STREAMER_SIGNATURES
        self.assertIn("effects/afterglow.py", deploy.STREAMER_SIGNATURES)
        self.assertIn("effects/night_sky.py", deploy.STREAMER_SIGNATURES)
        self.assertIn("effects/night-sky.py", deploy.STREAMER_SIGNATURES)

        # S2-INT-03: TUI 9-preset catalog, footer hint, and real handle_key("8")/("9") dispatch
        ui_state = tui.StudioUIState()
        builtins = [it for it in ui_state.catalog_items() if it["kind"] == "builtin"]
        self.assertEqual(len(builtins), 9)
        self.assertEqual([it["hotkey"] for it in builtins], [str(i) for i in range(1, 10)])
        self.assertEqual(builtins[7]["name"], "afterglow")
        self.assertEqual(builtins[8]["name"], "night_sky")

        eng_tui = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
        eng_tui.step_frame(0.05)
        frame = tui.render_dashboard_frame(eng_tui.get_snapshot(), ui_state, 108, 30)
        self.assertIn("1-9 Jump", frame)
        self.assertIn("afterglow", frame)
        self.assertIn("night_sky", frame)

        controller = tui.InteractiveStudioTUI(eng_tui)
        self.assertTrue(controller.handle_key("8"))
        self.assertEqual(eng_tui.get_snapshot()["preset"], "afterglow")
        self.assertTrue(controller.handle_key("9"))
        self.assertEqual(eng_tui.get_snapshot()["preset"], "night_sky")
        self.assertFalse(controller.handle_key("q"))

        # S2-INT-04: wizard MOOD_MAP, MOOD_OPTIONS, STARTER_ARCS, swatches & midnight arc stepping
        option_keys = [opt[0] for opt in wizard.MOOD_OPTIONS]
        self.assertEqual(set(option_keys), set(wizard.MOOD_MAP.keys()))
        for required_mood in ("afterglow", "overnight", "starlight"):
            self.assertIn(required_mood, wizard.MOOD_MAP)
            self.assertIn(required_mood, option_keys)
        for mood_key, (base_p, var_p, _desc) in wizard.MOOD_MAP.items():
            resolved_base, resolved_var, _mods, _meta = fx_registry.resolve_preset(base_p, variant_override=var_p)
            self.assertEqual(resolved_base, base_p, f"Mood '{mood_key}' failed resolve")
            self.assertEqual(resolved_var, var_p)

        self.assertIn("midnight", wizard.STARTER_ARCS)
        for arc_key, (_lbl, cues) in wizard.STARTER_ARCS.items():
            for cue in cues:
                fx_registry.resolve_preset(cue["preset"], variant_override=cue.get("variant"))

        eng_arc = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
        for cue in wizard.STARTER_ARCS["midnight"][1]:
            eng_arc.load_preset(cue["preset"], variant=cue.get("variant"), transition_sec=1.0)
            for _ in range(5):
                frames = eng_arc.step_frame(0.05)
                self.assertEqual(len(frames), 2)

        for p in keys:
            sw = wizard.mini_swatch(p, variant=fx_registry.BUILTIN_PRESETS[p]["default_variant"])
            self.assertIn("\x1b[38;2;", sw)
        for v in afterglow.PALETTES:
            snaps = wizard.synthesize_preview_snapshots("afterglow", variant=v, sample_times=(2.0,))
            self.assertEqual(len(snaps), 1)
            self.assertEqual(len(snaps[0][1]), 24)
            self.assertEqual(len(snaps[0][2]), 24)

        for k, (rc, out, err) in res.items():
            self.assertEqual(rc, 0, f"{k} failed (rc={rc}): out={out} err={err}")
        list_out = res["cli_list"][1]
        for p in keys:
            self.assertIn(p, list_out)
        for v in afterglow.PALETTES:
            self.assertIn(v, list_out)

    def test_net01_loopback_udp_wire_standalone_subprocesses_and_lowtide_floor(self):
        if consume_pre_run(self):
            return
        # LoopbackPolicyError guard rejects non-loopback target
        with self.assertRaises(lan_engine.LoopbackPolicyError):
            lan_engine.TransportConfig(unicast_targets=[("10.0.0.117", 56700)], loopback_only=True)

        errors = []

        def _assert_wire_session(top_fx, bot_fx, label, check_readback=True):
            for fx in (top_fx, bot_fx):
                fx.wait_for(
                    lambda f: len(f.frames_510()) > 0 and f.frames_510()[-1]["parsed"]["duration_ms"] == 1500,
                    timeout=1.5,
                )
                p117 = fx.packets(117)
                p508 = fx.packets(508)
                p510 = fx.frames_510()
                self.assertGreaterEqual(len(p117), 1, f"{label} missing 117 on {fx.label}")
                self.assertEqual(len(p117[0]["raw"]), 42)
                self.assertEqual(p117[0]["parsed"]["level"], 65535)
                assert_valid_lifx_header(p117[0]["raw"], 117)

                self.assertGreaterEqual(len(p508), 1, f"{label} missing 508 on {fx.label}")
                self.assertEqual(len(p508[0]["raw"]), 95)
                self.assertEqual(p508[0]["parsed"]["effect_type"], 0)
                assert_valid_lifx_header(p508[0]["raw"], 508)

                self.assertGreaterEqual(len(p510), 4, f"{label} too few 510 frames on {fx.label}: {len(p510)}")
                for pkt in p510:
                    self.assertEqual(len(pkt["raw"]), 700)
                    assert_valid_lifx_header(pkt["raw"], 510)
                    self.assertEqual(pkt["parsed"]["apply"], 1)
                    self.assertEqual(pkt["parsed"]["count"], 24)
                    self.assertGreater(pkt["parsed"]["duration_ms"], 0)
                self.assertEqual(
                    p510[-1]["parsed"]["duration_ms"],
                    1500,
                    f"{label} missing 1500ms settle frame on {fx.label} (last={p510[-1]['parsed']['duration_ms']})",
                )
                if check_readback:
                    self.assertGreaterEqual(len(fx.packets(511)), 1, f"{label} missing 511 readback on {fx.label}")

        def _run_inproc_afterglow():
            try:
                with MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx, \
                     MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
                    cfg = _loopback_cfg([(top_fx.ip, top_fx.port), (bot_fx.ip, bot_fx.port)], discovery_timeout=0.15)
                    stop_ev = threading.Event()
                    t = threading.Thread(
                        target=afterglow.run_live,
                        kwargs={"variant": "lowtide", "fps": 20.0, "transport": cfg, "stop_event": stop_ev},
                        daemon=True,
                    )
                    t.start()
                    try:
                        self.assertTrue(top_fx.wait_for(lambda f: len(f.frames_510()) >= 6 and len(f.packets(511)) >= 1, timeout=3.0))
                        self.assertTrue(bot_fx.wait_for(lambda f: len(f.frames_510()) >= 6 and len(f.packets(511)) >= 1, timeout=3.0))
                    finally:
                        stop_ev.set()
                        t.join(timeout=3.0)
                    self.assertFalse(t.is_alive())
                    _assert_wire_session(top_fx, bot_fx, "afterglow.run_live")
            except Exception as exc:
                errors.append(("inproc_afterglow", exc))

        def _run_inproc_night_sky():
            try:
                with MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx, \
                     MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
                    cfg = _loopback_cfg([(top_fx.ip, top_fx.port), (bot_fx.ip, bot_fx.port)], discovery_timeout=0.15)
                    stop_ev = threading.Event()
                    t = threading.Thread(
                        target=night_sky.run_live,
                        kwargs={"fps": 20.0, "transport": cfg, "stop_event": stop_ev},
                        daemon=True,
                    )
                    t.start()
                    try:
                        self.assertTrue(top_fx.wait_for(lambda f: len(f.frames_510()) >= 6 and len(f.packets(511)) >= 1, timeout=3.0))
                        self.assertTrue(bot_fx.wait_for(lambda f: len(f.frames_510()) >= 6 and len(f.packets(511)) >= 1, timeout=3.0))
                    finally:
                        stop_ev.set()
                        t.join(timeout=3.0)
                    self.assertFalse(t.is_alive())
                    _assert_wire_session(top_fx, bot_fx, "night_sky.run_live")
            except Exception as exc:
                errors.append(("inproc_night_sky", exc))

        def _run_subproc_script(name, argv):
            try:
                with MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx, \
                     MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
                    env = os.environ.copy()
                    env["LIFX_LOOPBACK_ONLY"] = "1"
                    env["LIFX_DISCOVERY_TARGETS"] = f"{top_fx.ip}:{top_fx.port},{bot_fx.ip}:{bot_fx.port}"
                    env["LIFX_DISCOVERY_TIMEOUT"] = "0.18"
                    proc = subprocess.Popen(
                        argv,
                        cwd=ROOT_DIR,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    try:
                        self.assertTrue(top_fx.wait_for(lambda f: len(f.frames_510()) >= 6, timeout=4.0))
                        self.assertTrue(bot_fx.wait_for(lambda f: len(f.frames_510()) >= 6, timeout=4.0))
                        proc.send_signal(signal.SIGTERM)
                        out, err = proc.communicate(timeout=4.0)
                        self.assertEqual(proc.returncode, 0, f"{name} exited {proc.returncode}: out={out} err={err}")
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=3)
                        if proc.stdout:
                            proc.stdout.close()
                        if proc.stderr:
                            proc.stderr.close()
                    _assert_wire_session(top_fx, bot_fx, name, check_readback=False)
            except Exception as exc:
                errors.append((name, exc))

        def _run_engine_lowtide_floor():
            try:
                with MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx, \
                     MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
                    cfg = _loopback_cfg([(top_fx.ip, top_fx.port), (bot_fx.ip, bot_fx.port)], discovery_timeout=0.15)
                    eng = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg)
                    eng.load_preset("afterglow", variant="lowtide", transition_sec=0.0)
                    eng.active_slot.sim_time = 5.0 * 3600.0
                    try:
                        eng.start()
                        self.assertTrue(top_fx.wait_for(lambda f: len(f.frames_510()) >= 8, timeout=3.0))
                        self.assertTrue(bot_fx.wait_for(lambda f: len(f.frames_510()) >= 8, timeout=3.0))
                        # Collect trough brightness across transmitted 510 frames
                        min_b_16 = 65535
                        for fx in (top_fx, bot_fx):
                            for pkt in fx.frames_510():
                                for _h, _s, b16, _k in pkt["parsed"]["colors"]:
                                    if b16 < min_b_16:
                                        min_b_16 = b16
                        self.assertLess(
                            min_b_16,
                            int(0.03 * 65535),
                            f"Engine wire 510 clipped lowtide arc=1.0 brightness (min_b_16={min_b_16})",
                        )
                        self.assertGreaterEqual(min_b_16, int(0.008 * 65535) - 2)
                    finally:
                        eng.stop()
            except Exception as exc:
                errors.append(("engine_lowtide_floor", exc))

        workers = [
            threading.Thread(target=_run_inproc_afterglow, daemon=True),
            threading.Thread(target=_run_inproc_night_sky, daemon=True),
            threading.Thread(
                target=_run_subproc_script,
                args=("subproc_afterglow", [PYTHON, "-u", "effects/afterglow.py", "lowtide", "--fps", "20"]),
                daemon=True,
            ),
            threading.Thread(
                target=_run_subproc_script,
                args=("subproc_night_sky_hyphen", [PYTHON, "-u", "effects/night-sky.py", "--fps", "20"]),
                daemon=True,
            ),
            threading.Thread(target=_run_engine_lowtide_floor, daemon=True),
        ]
        for w in workers:
            w.start()
        for w in workers:
            w.join(timeout=8.0)
            self.assertFalse(w.is_alive(), "Loopback wire worker thread timed out")
        if errors:
            label, exc = errors[0]
            raise AssertionError(f"Wire test '{label}' failed: {exc}") from exc


if __name__ == "__main__":
    unittest.main()
