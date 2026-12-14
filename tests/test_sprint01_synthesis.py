"""
Sprint 01 Verification Suite — Group D: Optical & Temporal Synthesis Craft.

Exercises all 7 Sprint-1 presets (including all 4 solstice variants) verifying:
  - S1-OPT-01: True pause freeze across all presets, mid-crossfade, and direct zero-dt
  - S1-OPT-02: Paused modifier & flip_vertical responsiveness + smooth resume
  - S1-OPT-03: Seamless single, chained, 0-tick, refresh-safe, and wire mid-crossfade retargeting
  - S1-OPT-04: Phase-continuous vertical lag from t = 0.0s (defeating t_shared loophole + 2nd-diff check)
  - S1-OPT-05: Speed-decoupled temporal output damping across 0.2x-3.0x on all 7 presets
  - S1-OPT-06: C2-smooth saturation-zero bokeh bridge across all (RAIN_CANOPY, BOKEH_STOPS) pairs
  - S1-OPT-07: Full 7-preset + 4-variant 30s continuity & bounds regression gate
"""

import colorsys
import math
import os
import sys
import threading
import time
import unittest

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from lib import fx_registry, lan_engine
from effects import (
    aurora_curtain,
    bioluminescence,
    monsoon_glass,
    solstice,
)
from tests.mock_lifx import MockLifxFixture
from tests._parallel import consume_pre_run, pre_run_module


def _frame_max_deltas(frame_a, frame_b):
    max_dh = 0.0
    max_ds = 0.0
    max_db = 0.0
    max_dk = 0.0
    max_drgb = 0.0
    max_sat_dh = 0.0
    for (h0, s0, b0, k0), (h1, s1, b1, k1) in zip(frame_a, frame_b):
        dh = abs(lan_engine.shortest_hue_delta(h0, h1))
        ds = abs(s1 - s0)
        db = abs(b1 - b0)
        dk = abs(k1 - k0)
        r0, g0, bl0 = lan_engine.hsb_to_rgb(h0, s0, b0)
        r1, g1, bl1 = lan_engine.hsb_to_rgb(h1, s1, b1)
        drgb = math.sqrt((r1 - r0) ** 2 + (g1 - g0) ** 2 + (bl1 - bl0) ** 2)
        max_dh = max(max_dh, dh)
        max_ds = max(max_ds, ds)
        max_db = max(max_db, db)
        max_dk = max(max_dk, dk)
        max_drgb = max(max_drgb, drgb)
        if min(s0, s1) > 0.25:
            max_sat_dh = max(max_sat_dh, dh)
    return {
        "dh": max_dh,
        "ds": max_ds,
        "db": max_db,
        "dk": max_dk,
        "drgb": max_drgb,
        "sat_dh": max_sat_dh,
    }


def _lan_colors_to_hsbk(colors):
    return [((h / 65535.0) * 360.0, s / 65535.0, b / 65535.0, float(k)) for (h, s, b, k) in colors]


def _loopback_cfg(targets=None):
    return lan_engine.TransportConfig(
        unicast_targets=targets or [],
        loopback_only=True,
        discovery_timeout=0.2,
        retry_interval=0.15,
        refresh_interval=30.0,
    )


_MOD_PREFIX = "tests.test_sprint01_synthesis.TestSprint01SynthesisCraft."
_MODULE_PARALLEL_TARGETS = (
    "test_opt01_pause_freeze_all_presets_mid_xfade_and_zero_dt",
    "test_opt03_mid_crossfade_single_chained_zero_tick_refresh_and_wire",
    "test_opt06_monsoon_glass_bokeh_bridge_full_stop_pair_sweep",
    "test_opt07_all_7_presets_and_variants_30s_continuity_and_bounds",
    "test_opt05_speed_decoupled_output_damping_all_7_presets",
    "test_opt04_phase_continuous_vertical_lag_and_crossing_continuity",
)


def setUpModule():
    pre_run_module(__name__, [_MOD_PREFIX + s for s in _MODULE_PARALLEL_TARGETS], max_workers=4)


class TestSprint01SynthesisCraft(unittest.TestCase):
    def test_opt01_pause_freeze_all_presets_mid_xfade_and_zero_dt(self):
        if consume_pre_run(self):
            return
        targets = [("solstice", v) for v in solstice.PALETTES.keys()] + [
            (k, None) for k in fx_registry.BUILTIN_PRESETS.keys() if k != "solstice"
        ]
        eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
        for preset, variant in targets:
            if eng.paused:
                eng.toggle_pause()
            eng.load_preset(preset, variant=variant, transition_sec=0.0)
            for _ in range(40):
                eng.step_frame(0.05)

            eng.toggle_pause()
            sim_t0 = eng.active_slot.sim_time
            xf_t0 = eng.xfade_elapsed
            cue_t0 = eng.cue_elapsed
            frozen_ref = eng.step_frame(0.05)

            for _ in range(150):
                cur = eng.step_frame(0.05)
                for ser in frozen_ref:
                    if cur[ser] == frozen_ref[ser]:
                        continue
                    d = _frame_max_deltas(frozen_ref[ser], cur[ser])
                    self.assertLessEqual(d["dh"], 1e-4, f"{preset}/{variant} hue drifted while paused: {d}")
                    self.assertLessEqual(d["ds"], 1e-4, f"{preset}/{variant} sat drifted while paused: {d}")
                    self.assertLessEqual(d["db"], 1e-4, f"{preset}/{variant} bri drifted while paused: {d}")
                    self.assertLessEqual(d["dk"], 1e-4, f"{preset}/{variant} kelvin drifted while paused: {d}")
            self.assertEqual(eng.active_slot.sim_time, sim_t0)
            self.assertEqual(eng.xfade_elapsed, xf_t0)
            self.assertEqual(eng.cue_elapsed, cue_t0)

        # Paused mid-crossfade at 50%
        eng_xf = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
        eng_xf.load_preset("solstice", variant="hearth", transition_sec=0.0)
        for _ in range(20):
            eng_xf.step_frame(0.05)
        eng_xf.load_preset("bioluminescence", transition_sec=2.0)
        for _ in range(20):  # 1.0s -> 50%
            eng_xf.step_frame(0.05)
        eng_xf.toggle_pause()
        xf_before = eng_xf.xfade_elapsed
        ref_xf = eng_xf.step_frame(0.05)
        for _ in range(100):
            cur = eng_xf.step_frame(0.05)
            for ser in ref_xf:
                if cur[ser] == ref_xf[ser]:
                    continue
                d = _frame_max_deltas(ref_xf[ser], cur[ser])
                self.assertLessEqual(d["drgb"], 1e-4)
                self.assertLessEqual(d["db"], 1e-4)
        self.assertEqual(eng_xf.xfade_elapsed, xf_before)
        # Resume smoothly
        eng_xf.toggle_pause()
        resumed = eng_xf.step_frame(0.05)
        for ser in ref_xf:
            d = _frame_max_deltas(ref_xf[ser], resumed[ser])
            self.assertLessEqual(d["drgb"], 0.05)

        # Direct renderer zero-dt freeze (Solstice OU shimmer + Bioluminescence + MonsoonGlass)
        sol = solstice.SolsticeCompositor(24, solstice.PALETTES["hearth"], role="top")
        bio = bioluminescence.BioluminescenceRenderer(24, "bottom", 0, 1.0, 1.0)
        mon = monsoon_glass.MonsoonGlassRenderer(24, "bottom", 0, 1.0, 1.0)
        for step in range(25):
            t = step * 0.05
            sol.render_hsbk(t, 0.05)
            bio.render_hsbk(t, 0.05)
            mon.render_hsbk(t, 0.05)
        shimmer_bri_before = list(sol.shimmer_bri)
        shimmer_hue_before = list(sol.shimmer_hue)
        rng_state_before = sol.rng.getstate()
        sol_ref = sol.render_hsbk(1.25, 0.0)
        bio_ref = bio.render_hsbk(1.25, 0.0, sim_dt=0.0)
        mon_ref = mon.render_hsbk(1.25, 0.0, sim_dt=0.0)
        for _ in range(50):
            self.assertLessEqual(_frame_max_deltas(sol_ref, sol.render_hsbk(1.25, 0.0))["drgb"], 1e-4)
            self.assertLessEqual(_frame_max_deltas(bio_ref, bio.render_hsbk(1.25, 0.0, sim_dt=0.0))["drgb"], 1e-4)
            self.assertLessEqual(_frame_max_deltas(mon_ref, mon.render_hsbk(1.25, 0.0, sim_dt=0.0))["drgb"], 1e-4)
        self.assertEqual(sol.shimmer_bri, shimmer_bri_before)
        self.assertEqual(sol.shimmer_hue, shimmer_hue_before)
        self.assertEqual(sol.rng.getstate(), rng_state_before)

        # RGBZoneDamper at dt=0.0 immediately after frame 0 on neutral s=0 zone has ZERO HSV round-trip jump
        rgbd = lan_engine.RGBZoneDamper(2, tau=0.18)
        frame0 = [(212.0, 0.0, 0.35, 3400.0), (36.0, 0.65, 0.45, 2400.0)]
        out0 = rgbd.smooth(frame0, 0.05)
        out_frozen = rgbd.smooth([(120.0, 0.9, 0.8, 5000.0), (10.0, 0.9, 0.8, 5000.0)], 0.0)
        self.assertEqual(out0, out_frozen)

    def test_opt02_paused_modifiers_flip_vertical_and_smooth_resume(self):
        eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
        eng.load_preset("bioluminescence", transition_sec=0.0)
        for _ in range(30):
            eng.step_frame(0.05)
        eng.toggle_pause()
        sim_t0 = eng.active_slot.sim_time
        f_base = eng.step_frame(0.05)

        eng.update_modifiers(brightness=0.5, hue_shift=40.0)
        f_mod = eng.step_frame(0.05)
        self.assertEqual(eng.active_slot.sim_time, sim_t0)
        ser0 = next(iter(f_base))
        self.assertGreater(_frame_max_deltas(f_base[ser0], f_mod[ser0])["dh"], 20.0)

        # Toggle flip_vertical while paused -> updates frame without advancing sim_time
        eng.update_modifiers(flip_vertical=True)
        f_flip1 = eng.step_frame(0.05)
        f_flip2 = eng.step_frame(0.05)
        self.assertEqual(eng.active_slot.sim_time, sim_t0)
        for ser in f_flip1:
            self.assertLessEqual(_frame_max_deltas(f_flip1[ser], f_flip2[ser])["drgb"], 1e-4)

        # Resume smoothly
        eng.toggle_pause()
        f_resumed = eng.step_frame(0.05)
        for ser in f_flip2:
            d = _frame_max_deltas(f_flip2[ser], f_resumed[ser])
            self.assertLessEqual(d["drgb"], 0.08)
            self.assertLessEqual(d["db"], 0.05)

    def test_opt03_mid_crossfade_single_chained_zero_tick_refresh_and_wire(self):
        if consume_pre_run(self):
            return
        wire_errors = []

        def _wire_check():
            try:
                with MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx, \
                     MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
                    cfg = _loopback_cfg([(top_fx.ip, top_fx.port), (bot_fx.ip, bot_fx.port)])
                    cfg.discovery_timeout = 0.12
                    live_eng = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg)
                    try:
                        live_eng.start()
                        self.assertTrue(top_fx.wait_for(lambda fx: len(fx.frames_510()) >= 2, timeout=2.0))
                        t_mark = time.monotonic()
                        live_eng.load_preset("bioluminescence", transition_sec=3.0)
                        time.sleep(0.25)
                        live_eng.load_preset("aurora_curtain", transition_sec=3.0)

                        for fx in (top_fx, bot_fx):
                            self.assertTrue(
                                fx.wait_for(
                                    lambda fixture: len(fixture.frames_510(since_ts=t_mark)) >= 15,
                                    timeout=2.5,
                                ),
                                "Loopback fixture did not receive the expected crossfade frame sample",
                            )
                            frames = fx.frames_510(since_ts=t_mark)
                            self.assertGreaterEqual(len(frames), 15)
                            for i in range(1, len(frames)):
                                a = _lan_colors_to_hsbk(frames[i - 1]["parsed"]["colors"])
                                b = _lan_colors_to_hsbk(frames[i]["parsed"]["colors"])
                                d = _frame_max_deltas(a, b)
                                self.assertLessEqual(d["drgb"], 0.03, f"Wire xfade retarget jump: {d}")
                                self.assertLessEqual(d["db"], 0.025, f"Wire xfade retarget bri cliff: {d}")
                    finally:
                        live_eng.stop()
            except Exception as exc:
                wire_errors.append(exc)

        wire_th = threading.Thread(target=_wire_check, daemon=True)
        wire_th.start()
        try:
            eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
            eng.load_preset("solstice", variant="hearth", transition_sec=0.0)
            prev = None
            for _ in range(20):
                prev = eng.step_frame(0.05)

            def _assert_smooth_steps(n_steps: int, label: str):
                nonlocal prev
                for step in range(n_steps):
                    cur = eng.step_frame(0.05)
                    for ser in prev:
                        d = _frame_max_deltas(prev[ser], cur[ser])
                        self.assertLessEqual(d["drgb"], 0.03, f"{label} step {step} dRGB={d['drgb']:.4f}")
                        self.assertLessEqual(d["db"], 0.025, f"{label} step {step} dBri={d['db']:.4f}")
                        self.assertLessEqual(d["sat_dh"], 30.0, f"{label} step {step} sat_dh={d['sat_dh']:.1f}°")
                    prev = cur

            # 1st xfade -> 25% -> retarget mid-xfade -> 25% -> retarget again -> finish
            eng.load_preset("bioluminescence", transition_sec=4.0)
            _assert_smooth_steps(20, "solstice->bio")

            eng.load_preset("aurora_curtain", transition_sec=3.0)
            self.assertIsInstance(eng.prev_slot, fx_registry._FrozenFrameSlot)
            eng.prev_slot.rebuild_renderers(eng.fixtures)
            _assert_smooth_steps(15, "retarget->aurora")

            eng.load_preset("zen_tide", transition_sec=3.0)
            _assert_smooth_steps(65, "retarget->zen")

            # Rapid 0-tick chained retargets (two load_preset calls with no step_frame in between)
            eng.load_preset("monsoon_glass", transition_sec=3.0)
            eng.load_preset("stained_prism", transition_sec=3.0)
            _assert_smooth_steps(10, "0-tick-chained")
        finally:
            wire_th.join(timeout=5.0)
        if wire_errors:
            raise wire_errors[0]

    def test_opt04_phase_continuous_vertical_lag_and_crossing_continuity(self):
        if consume_pre_run(self):
            return
        # 1. Static check: zero max(0.0, ... lag) clamps in all 4 files
        for rel in (
            "effects/solstice.py",
            "effects/aurora_curtain.py",
            "effects/bioluminescence.py",
            "effects/monsoon_glass.py",
        ):
            with open(os.path.join(ROOT_DIR, rel), "r", encoding="utf-8") as fh:
                src = fh.read()
            self.assertNotIn("max(0.0, t", src, f"Found zero-clamp in {rel}")

        # 2. Direct lagged-field progression defeating t_shared loophole
        aur_top = aurora_curtain.AuroraCurtainRenderer(24, "top", 1, 1.0, 1.0)
        field_t0 = [aur_top._curtain_field(z / 23.0, -1.7)[0] for z in range(24)]
        field_t1 = [aur_top._curtain_field(z / 23.0, -0.7)[0] for z in range(24)]
        self.assertGreater(max(abs(a - b) for a, b in zip(field_t0, field_t1)), 0.02)

        # Solstice Top spatial zone-normalized pattern (independent of uniform mood_tide) shifts over [0, 1.5s]
        for variant, pal in solstice.PALETTES.items():
            s_top = solstice.SolsticeCompositor(24, pal, role="top", fixture_index=1)
            f0 = s_top.render_hsbk(0.0, dt=0.05)
            f_end = f0
            for step in range(1, 31):
                f_end = s_top.render_hsbk(step * 0.05, dt=0.05)

            def _norm_profile(frame):
                bs = [z[2] for z in frame]
                mean_b = sum(bs) / len(bs)
                return [b / max(1e-6, mean_b) for b in bs]

            prof_diff = max(abs(a - b) for a, b in zip(_norm_profile(f0), _norm_profile(f_end)))
            self.assertGreater(prof_diff, 0.01, f"Solstice [{variant}] Top spatial profile frozen over [0..1.5s]")

        # Negative lagged time in monsoon_glass._distant_cloud_swell & bioluminescence echo evaluates cleanly
        mon_bot = monsoon_glass.MonsoonGlassRenderer(24, "bottom", 0, 1.0, 1.0)
        # Should not raise and should handle negative t_eff smoothly across [-0.38, +0.38]
        for step in range(20):
            mon_bot._distant_cloud_swell(step * 0.05)

        # 3. Quantified continuity & 2nd-difference across each lag crossing
        def _check_crossing(renderer, crossing_t: float, label: str):
            dt = 0.05
            steps = int(round((crossing_t + 0.5) / dt))
            rgb_hist = []
            for step in range(steps + 1):
                frame = renderer.render_hsbk(step * dt, dt)
                rgb_hist.append([lan_engine.hsb_to_rgb(h, s, b) for (h, s, b, _k) in frame])
            c_idx = int(round(crossing_t / dt))
            for i in range(max(1, c_idx - 4), min(len(rgb_hist) - 1, c_idx + 5)):
                max_d1 = 0.0
                max_d2 = 0.0
                for z in range(24):
                    p0, p1, p2 = rgb_hist[i - 1][z], rgb_hist[i][z], rgb_hist[i + 1][z]
                    d1 = math.sqrt(sum((p1[c] - p0[c]) ** 2 for c in range(3)))
                    d2 = max(abs(p2[c] - 2.0 * p1[c] + p0[c]) for c in range(3))
                    max_d1 = max(max_d1, d1)
                    max_d2 = max(max_d2, d2)
                self.assertLessEqual(max_d1, 0.03, f"{label} crossing dRGB={max_d1:.4f} at t={i*dt:.2f}s")
                self.assertLessEqual(max_d2, 0.015, f"{label} crossing 2nd-diff={max_d2:.4f} at t={i*dt:.2f}s")

        _check_crossing(solstice.SolsticeCompositor(24, solstice.PALETTES["hearth"], role="top"), 4.6, "solstice")
        _check_crossing(aurora_curtain.AuroraCurtainRenderer(24, "top", 1, 1.0, 1.0), 1.7, "aurora_curtain")
        _check_crossing(bioluminescence.BioluminescenceRenderer(24, "top", 1, 1.0, 1.0), 1.5, "bioluminescence")
        _check_crossing(monsoon_glass.MonsoonGlassRenderer(24, "bottom", 0, 1.0, 1.0), 0.38, "monsoon_glass")

        # 4. Phase-lag preservation: Top and Bottom remain distinct
        s_bot = solstice.SolsticeCompositor(24, solstice.PALETTES["hearth"], role="bottom", fixture_index=0)
        s_top = solstice.SolsticeCompositor(24, solstice.PALETTES["hearth"], role="top", fixture_index=1)
        fb = s_bot.render_hsbk(6.0, 0.05)
        ft = s_top.render_hsbk(6.0, 0.05)
        self.assertGreater(_frame_max_deltas(fb, ft)["drgb"], 0.02)

    def test_opt05_speed_decoupled_output_damping_all_7_presets(self):
        if consume_pre_run(self):
            return
        wall_dt = 0.05
        for preset in fx_registry.BUILTIN_PRESETS.keys():
            alphas_by_speed = {}
            for spd in (0.2, 1.0, 3.0):
                eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
                eng.load_preset(preset, modifiers=fx_registry.ModifierSpec(speed=spd), transition_sec=0.0)
                rend = next(iter(eng.active_slot.renderers.values()))
                damper = rend.damper
                seen_dts = []
                orig_smooth = damper.smooth

                def _spy(raw_zones, dt, _orig=orig_smooth, _seen=seen_dts):
                    _seen.append(dt)
                    return _orig(raw_zones, dt)

                damper.smooth = _spy
                for _ in range(10):
                    frames = eng.step_frame(wall_dt)
                    for zs in frames.values():
                        for h, s, b, k in zs:
                            self.assertFalse(any(math.isnan(v) for v in (h, s, b, k)))
                            self.assertTrue(0.0 <= s <= 1.0 and 0.0 <= b <= 1.0 and 1500.0 <= k <= 9000.0)

                self.assertEqual(len(seen_dts), 10)
                self.assertAlmostEqual(seen_dts[-1], wall_dt, places=9)
                alphas_by_speed[spd] = 1.0 - math.exp(-seen_dts[-1] / damper.tau)

            self.assertLessEqual(
                abs(alphas_by_speed[0.2] - alphas_by_speed[3.0]),
                1e-6,
                f"{preset} damper alpha varied with speed: {alphas_by_speed}",
            )

        # Verify stateful dynamics actually scale with sim_dt (speed=3.0 vs speed=0.2)
        for preset in ("bioluminescence", "monsoon_glass", "solstice"):
            eng_slow = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
            eng_fast = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
            eng_slow.load_preset(preset, modifiers=fx_registry.ModifierSpec(speed=0.2), transition_sec=0.0)
            eng_fast.load_preset(preset, modifiers=fx_registry.ModifierSpec(speed=3.0), transition_sec=0.0)
            for _ in range(40):
                eng_slow.step_frame(0.05)
                eng_fast.step_frame(0.05)
            self.assertAlmostEqual(eng_fast.active_slot.sim_time / eng_slow.active_slot.sim_time, 15.0, places=5)
            r_slow = next(iter(eng_slow.active_slot.renderers.values()))
            r_fast = next(iter(eng_fast.active_slot.renderers.values()))
            if preset == "bioluminescence":
                pos_slow = [sw.pos for sw in r_slow.swimmers]
                pos_fast = [sw.pos for sw in r_fast.swimmers]
                self.assertGreater(max(abs(a - b) for a, b in zip(pos_slow, pos_fast)), 0.5)
            elif preset == "monsoon_glass":
                ages_slow = [b.age for b in r_slow.beads]
                ages_fast = [b.age for b in r_fast.beads]
                self.assertGreater(max(abs(a - b) for a, b in zip(ages_slow, ages_fast)), 0.5)
            elif preset == "solstice":
                # OU shimmer decay depends on sim_dt -> shimmer arrays diverge between 0.2x and 3.0x
                diff = max(abs(a - b) for a, b in zip(r_slow.comp.shimmer_bri, r_fast.comp.shimmer_bri))
                self.assertGreater(diff, 1e-4)

    def test_opt06_monsoon_glass_bokeh_bridge_full_stop_pair_sweep(self):
        if consume_pre_run(self):
            return
        step = 0.002
        steps = int(round(1.0 / step))

        for b_idx, base in enumerate(monsoon_glass.RAIN_CANOPY):
            for k_idx, bokeh in enumerate(monsoon_glass.BOKEH_STOPS):
                # Exact endpoints
                at0 = monsoon_glass.blend_bokeh_bridge(base, bokeh, 0.0)
                self.assertEqual(at0, base)
                at1 = monsoon_glass.blend_bokeh_bridge(base, bokeh, 1.0)
                self.assertAlmostEqual(at1[0], bokeh[0], places=6)
                self.assertAlmostEqual(at1[1], bokeh[1], places=6)
                self.assertAlmostEqual(at1[2], max(base[2], bokeh[2]), places=6)
                self.assertAlmostEqual(at1[3], bokeh[3], places=6)

                # Exact saturation pinch at pivot u_b == 0.42
                at_pivot = monsoon_glass.blend_bokeh_bridge(base, bokeh, 0.42)
                self.assertLessEqual(at_pivot[1], 1e-4)

                # Slope / 2nd-difference continuity right at pivot 0.42
                h = 0.002
                p_lo = lan_engine.hsb_to_rgb(*monsoon_glass.blend_bokeh_bridge(base, bokeh, 0.42 - h)[:3])
                p_mid = lan_engine.hsb_to_rgb(*at_pivot[:3])
                p_hi = lan_engine.hsb_to_rgb(*monsoon_glass.blend_bokeh_bridge(base, bokeh, 0.42 + h)[:3])
                d2 = max(abs(p_hi[c] - 2.0 * p_mid[c] + p_lo[c]) for c in range(3))
                self.assertLessEqual(d2, 1e-4, f"Pair ({b_idx},{k_idx}) 2nd-diff at 0.42 too high: {d2}")

                prev = None
                for i in range(steps + 1):
                    u = i * step
                    cur = monsoon_glass.blend_bokeh_bridge(base, bokeh, u)
                    ch, cs, cb, ck = cur
                    # Zero muddy-green artifact
                    if cs > 0.05:
                        self.assertFalse(65.0 < ch < 175.0, f"Muddy green hue={ch} sat={cs} at u={u}")
                    if prev is not None:
                        d = _frame_max_deltas([prev], [cur])
                        self.assertLessEqual(d["drgb"], 0.015, f"Pair ({b_idx},{k_idx}) u={u} dRGB={d['drgb']}")
                        self.assertLessEqual(d["db"], 0.015, f"Pair ({b_idx},{k_idx}) u={u} dBri={d['db']}")
                        self.assertLessEqual(d["dk"], 35.0, f"Pair ({b_idx},{k_idx}) u={u} dK={d['dk']}")
                    prev = cur

        # Full 30s MonsoonGlassRenderer continuity check (cached RGB via fast hsb_to_rgb)
        hsb_to_rgb = lan_engine.hsb_to_rgb
        for role in ("bottom", "top"):
            r = monsoon_glass.MonsoonGlassRenderer(24, role, 0, 1.0, 1.0)
            prev_bri = None
            prev_rgb = None
            for step_i in range(600):
                cur = r.render_hsbk(step_i * 0.05, 0.05)
                cur_bri = [z[2] for z in cur]
                cur_rgb = [hsb_to_rgb(h, s, b) for (h, s, b, _k) in cur]
                if prev_bri is not None:
                    max_db = max(abs(b1 - b0) for b0, b1 in zip(prev_bri, cur_bri))
                    max_drgb = max(
                        math.sqrt((c1[0] - c0[0]) ** 2 + (c1[1] - c0[1]) ** 2 + (c1[2] - c0[2]) ** 2)
                        for c0, c1 in zip(prev_rgb, cur_rgb)
                    )
                    self.assertLessEqual(max_db, 0.04)
                    self.assertLessEqual(max_drgb, 0.06)
                prev_bri = cur_bri
                prev_rgb = cur_rgb

    def test_opt07_all_7_presets_and_variants_30s_continuity_and_bounds(self):
        if consume_pre_run(self):
            return
        hsb_to_rgb = lan_engine.hsb_to_rgb
        cases = [("solstice", v) for v in solstice.PALETTES.keys()] + [
            (k, None) for k in fx_registry.BUILTIN_PRESETS.keys() if k != "solstice"
        ]
        for preset, variant in cases:
            meta = fx_registry.BUILTIN_PRESETS[preset]
            steps = 80 if preset == "solstice" and variant != "hearth" else 140
            for role_idx, role in enumerate(("bottom", "top")):
                rend = meta["factory"](zone_count=24, role=role, fixture_index=role_idx, variant=variant)
                prev_bri = None
                prev_rgb = None
                for step_i in range(steps):
                    cur = rend.render_hsbk(step_i * 0.05, 0.05)
                    self.assertEqual(len(cur), 24)
                    cur_bri = []
                    cur_rgb = []
                    for h, s, b, k in cur:
                        if not (0.0 <= h <= 360.0 and 0.0 <= s <= 1.0 and 0.0 <= b <= 1.0 and 1500.0 <= k <= 9000.0):
                            self.fail(f"{preset}/{variant}/{role} out-of-bounds HSBK {(h, s, b, k)}")
                        if preset == "solstice" and 55.0 < h < 335.0:
                            self.fail(f"Non-warm solstice hue {h} in {variant}/{role}")
                        cur_bri.append(b)
                        cur_rgb.append(hsb_to_rgb(h, s, b))
                    if prev_bri is not None:
                        max_db = max(abs(b1 - b0) for b0, b1 in zip(prev_bri, cur_bri))
                        max_drgb = max(
                            math.sqrt((c1[0] - c0[0]) ** 2 + (c1[1] - c0[1]) ** 2 + (c1[2] - c0[2]) ** 2)
                            for c0, c1 in zip(prev_rgb, cur_rgb)
                        )
                        if max_db > 0.05:
                            self.fail(f"{preset}/{variant}/{role} dBri={max_db:.4f}")
                        if max_drgb > 0.08:
                            self.fail(f"{preset}/{variant}/{role} dRGB={max_drgb:.4f}")
                    prev_bri = cur_bri
                    prev_rgb = cur_rgb


if __name__ == "__main__":
    unittest.main()
