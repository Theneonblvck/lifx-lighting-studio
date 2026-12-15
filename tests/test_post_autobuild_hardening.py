"""
Post-Autobuild Hardening & Consolidation Regression Suite.

Covers all converged P0/P1/P2 fixes from the post-autobuild-hardening debate:
  - Bounded monotonic FramePacer (~20.0 Hz sustained live wire rate + stall resync)
  - Cross-process UDP 56700 flock mutex & stricter `--live` conflict policy
  - Two-stage 2-miss stale fixture eviction, partial-outage backoff & same-IP power-off re-prep
  - Per-fixture send-error isolation & bounds-checked >24-zone 511/512 readback
  - DaemonIPCServer monotonic slow-drip deadline, <=0.4s bounded stop, partial modifier merge,
    --once mode reset, 0700 per-UID /tmp fallback dir & `-m` module classification
  - TUI/Wizard/CLI UX fixes (cancel-no-save, KeyboardInterrupt & deploy_ok=False survival,
    80x24 2-row ? help, n/N notice, :variant detach, wizard_show Step-2 back cue preservation,
    cmd_deploy colon parsing, cmd_tui conflicting flags, normalized lookup, and `-k` discover filter)
"""

import io
import json
import os
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from cli import deploy, studio_cli, tui, wizard
from lib import daemon_ipc, fx_registry, lan_color, lan_engine, lan_protocol, runtime_io
from tests._helpers import PYTHON, copy_seed_configs, loopback_cfg, reserve_loopback_ports, run_cli_inproc
from tests._parallel import consume_pre_run, is_full_discover_run, parallel_priority, pre_run_module, solo_timing
from tests.mock_lifx import MockLifxFixture, encode_mock_header


def setUpModule():
    pre_run_module(__name__, max_workers=4)


class TestPostAutobuildHardening(unittest.TestCase):
    """Converged P0/P1/P2 reliability, IPC, ownership, and CLI/TUI/Wizard regression tests."""

    @solo_timing
    def test_p0_sustained_20hz_pacing_and_stall_resync(self):
        # 1. FramePacer unit check: post-stall resync never produces back-to-back zero-wait bursts
        pacer = lan_engine.FramePacer(20.0)
        t0 = time.monotonic()
        pacer.reset(t0 - 0.085)  # Simulate 85 ms stall (> 1.5x interval)
        pacer.sleep_until_next()
        t_after_stall = time.monotonic()
        # Next tick MUST wait a full ~50ms instead of bursting immediately
        pacer.sleep_until_next()
        gap = time.monotonic() - t_after_stall
        self.assertGreaterEqual(gap, 0.035, f"Post-stall resync bursted too quickly: {gap:.4f}s")

        # 2 & 3. OrchestratorEngine + run_live_effect sustained 20.0 Hz wire rate (disjoint ports)
        with MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx, \
             MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx:
            cfg_eng = loopback_cfg([(bot_fx.ip, bot_fx.port)], discovery_timeout=0.06, refresh_interval=30.0)
            cfg_rl = loopback_cfg([(top_fx.ip, top_fx.port)], discovery_timeout=0.06, refresh_interval=30.0)
            eng = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg_eng)
            stop_ev = threading.Event()
            from effects import afterglow

            th = threading.Thread(
                target=afterglow.run_live,
                args=("lowtide", 1.0, 1.0, 20.0, "all"),
                kwargs={"transport": cfg_rl, "stop_event": stop_ev},
                daemon=True,
            )
            eng.start()
            th.start()
            try:
                self.assertTrue(bot_fx.wait_for(lambda fx: len(fx.frames_510()) >= 2, timeout=2.5))
                self.assertTrue(top_fx.wait_for(lambda fx: len(fx.frames_510()) >= 2, timeout=2.5))
                t_start = time.monotonic()
                time.sleep(0.90)
                for label, fx in (("OrchestratorEngine", bot_fx), ("run_live_effect", top_fx)):
                    pkts = fx.frames_510(since_ts=t_start)
                    self.assertGreaterEqual(len(pkts), 15, f"{label} sent too few packets: {len(pkts)}")
                    span = pkts[-1]["ts"] - pkts[0]["ts"]
                    hz = (len(pkts) - 1) / max(0.001, span)
                    self.assertTrue(
                        19.2 <= hz <= 20.8,
                        f"{label} live rate drifted outside 19.2..20.8 Hz: {hz:.2f} Hz ({len(pkts)} pkts / {span:.3f}s)",
                    )
            finally:
                stop_ev.set()
                eng.stop()
                th.join(timeout=3.0)

    def test_p0_cross_process_udp56700_mutex_and_stricter_live_policy(self):
        if consume_pre_run(self):
            return
        with tempfile.TemporaryDirectory() as td:
            rdir = os.path.join(td, "rt")
            cdir = os.path.join(td, "cfg")
            copy_seed_configs(cdir)
            os.makedirs(rdir, exist_ok=True)

            # Verify 3-mode get_udp_mutex_path policy without touching host LAN mutex
            saved_lb = os.environ.get("LIFX_LOOPBACK_ONLY")
            try:
                os.environ["LIFX_LOOPBACK_ONLY"] = "1"
                self.assertIsNone(runtime_io.get_udp_mutex_path(runtime_dir=None, isolated=None))
                self.assertEqual(
                    runtime_io.get_udp_mutex_path(runtime_dir=rdir, isolated=None),
                    os.path.join(os.path.abspath(rdir), "udp56700.lock"),
                )
                os.environ.pop("LIFX_LOOPBACK_ONLY", None)
                self.assertEqual(
                    runtime_io.get_udp_mutex_path(runtime_dir=rdir, isolated=None),
                    os.path.join(runtime_io.secure_tmp_dir_path(), "udp56700.lock"),
                )
                self.assertEqual(
                    runtime_io.get_udp_mutex_path(runtime_dir=rdir, isolated=True),
                    os.path.join(os.path.abspath(rdir), "udp56700.lock"),
                )
            finally:
                if saved_lb is None:
                    os.environ.pop("LIFX_LOOPBACK_ONLY", None)
                else:
                    os.environ["LIFX_LOOPBACK_ONLY"] = saved_lb

            # Hold mutex in a child process scoped strictly to isolated temp rdir
            env = os.environ.copy()
            env["LIFX_LOOPBACK_ONLY"] = "1"
            env["LIFX_RUNTIME_DIR"] = rdir
            env["LIFX_CONFIG_DIR"] = cdir
            holder_code = (
                "import sys, time\n"
                "sys.path.insert(0, '.')\n"
                "from cli import deploy\n"
                "lk = deploy.LiveOwnerLock(kind='studio-daemon', runtime_dir=sys.argv[1], isolated=True)\n"
                "lk.set_live(True)\n"
                "print('LOCKED', flush=True)\n"
                "time.sleep(15)\n"
            )
            holder = subprocess.Popen(
                [PYTHON, "-u", "-c", holder_code, rdir],
                cwd=ROOT_DIR,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertEqual(holder.stdout.readline().strip(), "LOCKED")
                # Concurrent play + standalone effect subprocesses MUST fail fast cleanly via kernel flock
                refusal_argvs = (
                    [PYTHON, os.path.join(ROOT_DIR, "cli/studio_cli.py"), "play", "solstice"],
                    [PYTHON, os.path.join(ROOT_DIR, "effects/solstice.py")],
                )
                refusal_procs = [
                    (
                        argv,
                        subprocess.Popen(
                            argv,
                            cwd=ROOT_DIR,
                            env=env,
                            stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE,
                            text=True,
                        ),
                    )
                    for argv in refusal_argvs
                ]
                try:
                    for argv, rproc in refusal_procs:
                        _out_r, err_r = rproc.communicate(timeout=6.0)
                        self.assertNotEqual(rproc.returncode, 0, f"Expected mutex refusal for {argv}")
                        self.assertIn("Error:", err_r)
                        self.assertNotIn("Traceback", err_r)
                finally:
                    for _argv, rproc in refusal_procs:
                        if rproc.poll() is None:
                            rproc.kill()
                            rproc.wait(timeout=2.0)
                        if rproc.stdout:
                            rproc.stdout.close()
                        if rproc.stderr:
                            rproc.stderr.close()

                # Cross-process flock refusal across orchestrate, _daemon, and standalone afterglow/night_sky
                for cli_args in (
                    ["orchestrate", "showcase_loop"],
                    ["_daemon", "--mode", "preset", "--target", "solstice"],
                ):
                    rc_ref, _o_ref, err_ref = run_cli_inproc(cli_args, env=env)
                    self.assertNotEqual(rc_ref, 0, f"Expected mutex refusal for {cli_args}")
                    self.assertIn("Error:", err_ref)
                    self.assertNotIn("Traceback", err_ref)

                saved_fx_env = {k: os.environ.get(k) for k in ("LIFX_LOOPBACK_ONLY", "LIFX_RUNTIME_DIR", "LIFX_CONFIG_DIR")}
                os.environ["LIFX_LOOPBACK_ONLY"] = "1"
                os.environ["LIFX_RUNTIME_DIR"] = rdir
                os.environ["LIFX_CONFIG_DIR"] = cdir
                try:
                    from effects import afterglow as fx_afterglow, night_sky as fx_night_sky
                    for mod_name, fn in (("afterglow", fx_afterglow.main), ("night_sky", fx_night_sky.main)):
                        err_fx = io.StringIO()
                        rc_fx = 0
                        with mock.patch.object(sys, "argv", [f"effects/{mod_name}.py"]), \
                             mock.patch.object(sys, "stderr", err_fx):
                            try:
                                fn()
                            except SystemExit as exc:
                                code = exc.code
                                if isinstance(code, int):
                                    rc_fx = code
                                elif code is not None:
                                    rc_fx = 1
                                    err_fx.write(str(code) + "\n")
                        self.assertNotEqual(rc_fx, 0, f"Expected mutex refusal for {mod_name}")
                        self.assertIn("Error:", err_fx.getvalue())
                finally:
                    for k, v in saved_fx_env.items():
                        if v is None:
                            os.environ.pop(k, None)
                        else:
                            os.environ[k] = v

                # Stricter --live policy in cmd_tui refuses conflict cleanly with --takeover hint
                class _TTYBuf(io.StringIO):
                    def isatty(self):
                        return True

                saved_live_env = {k: os.environ.get(k) for k in ("LIFX_LOOPBACK_ONLY", "LIFX_RUNTIME_DIR", "LIFX_CONFIG_DIR")}
                os.environ["LIFX_LOOPBACK_ONLY"] = "1"
                os.environ["LIFX_RUNTIME_DIR"] = rdir
                os.environ["LIFX_CONFIG_DIR"] = cdir
                out_tty = _TTYBuf()
                err_tty = _TTYBuf()
                rc_live = 0
                try:
                    with mock.patch.object(sys, "argv", ["lifx-studio", "--live"]), \
                         mock.patch.object(sys, "stdin", _TTYBuf()), \
                         mock.patch.object(sys, "stdout", out_tty), \
                         mock.patch.object(sys, "stderr", err_tty):
                        try:
                            studio_cli.main()
                        except SystemExit as exc:
                            code = exc.code
                            if isinstance(code, int):
                                rc_live = code
                            elif code is None:
                                rc_live = 0
                            else:
                                rc_live = 1
                                err_tty.write(str(code) + "\n")
                finally:
                    for k, v in saved_live_env.items():
                        if v is None:
                            os.environ.pop(k, None)
                        else:
                            os.environ[k] = v
                err_live = err_tty.getvalue()
                self.assertNotEqual(rc_live, 0)
                self.assertIn("--takeover", err_live)
            finally:
                holder.terminate()
                try:
                    holder.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    holder.kill()
                    holder.wait(timeout=2.0)
                if holder.stdout:
                    holder.stdout.close()
                if holder.stderr:
                    holder.stderr.close()

    @parallel_priority(75)
    def test_p0_two_miss_eviction_same_ip_power_reprep_per_fixture_errors_and_readback_bounds(self):
        if consume_pre_run(self):
            return
        errors = []

        def _check_per_fixture_send_errors():
            try:
                # 2. Per-fixture send errors: healthy fixture #2 never clears fixture #1's failure count
                with MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx2, \
                     MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx2:
                    cfg2 = loopback_cfg(
                        [(top_fx2.ip, top_fx2.port), (bot_fx2.ip, bot_fx2.port)],
                        discovery_timeout=0.08,
                        refresh_interval=30.0,
                        reconnect_error_threshold=3,
                    )
                    eng2 = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg2)
                    fail_port = top_fx2.port

                    class _OneFailSock:
                        def __init__(self, inner):
                            self.inner = inner

                        def sendto(self, data, addr):
                            if addr[1] == fail_port:
                                raise OSError("single fixture unreachable")
                            return self.inner.sendto(data, addr)

                        def close(self):
                            self.inner.close()

                    try:
                        eng2.start()
                        self.assertTrue(top_fx2.wait_for(lambda _: eng2.live_connected and len(eng2.fixtures) == 2, timeout=2.5))
                        with eng2._lock:
                            eng2._tx_sock = _OneFailSock(eng2._tx_sock)
                        saw_degraded = bot_fx2.wait_for(
                            lambda _: "1/2" in eng2.get_snapshot(include_frames=False)["status_msg"] or eng2.send_errors >= 3,
                            timeout=2.0,
                        )
                        self.assertTrue(saw_degraded)
                        self.assertGreaterEqual(eng2.send_errors, 3)
                        self.assertEqual(eng2.connection_state, "live")
                    finally:
                        eng2.stop()
            except Exception as exc:
                errors.append(exc)

        err_thread = threading.Thread(target=_check_per_fixture_send_errors, daemon=True)
        err_thread.start()

        try:
            # 1. Two-stage 2-miss eviction + partial outage keeps live + total outage transitions to reconnecting
            with MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx, \
                 MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
                cfg = loopback_cfg(
                    [(top_fx.ip, top_fx.port), (bot_fx.ip, bot_fx.port)],
                    discovery_timeout=0.08,
                    retry_interval=0.06,
                    refresh_interval=0.12,
                )
                eng = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg)
                try:
                    eng.start()
                    self.assertTrue(top_fx.wait_for(lambda _: len(eng.get_snapshot()["fixtures"]) == 2 and eng.live_connected, timeout=2.5))

                    # Same-IP power==off triggers 117/508 re-prep on next refresh
                    before_117 = len(top_fx.packets(117))
                    with top_fx._lock:
                        top_fx.power = 0
                    self.assertTrue(
                        top_fx.wait_for(lambda fx: len(fx.packets(117)) > before_117 and fx.power == 65535, timeout=2.0),
                        "Same-IP power==off fixture was not re-prepped with 117 ON",
                    )

                    # Drop top_fx -> after 2 misses evicted while bot_fx remains LIVE (1/2 reachable)
                    top_fx.stop()
                    evicted_one = bot_fx.wait_for(
                        lambda _: len(eng.get_snapshot(include_frames=False)["fixtures"]) == 1,
                        timeout=3.0,
                    )
                    self.assertTrue(evicted_one, f"Dead fixture was not evicted: {eng.get_snapshot(include_frames=False)}")
                    snap_partial = eng.get_snapshot(include_frames=False)
                    self.assertEqual(snap_partial["connection_state"], "live")
                    self.assertIn("1/2", snap_partial["status_msg"])

                    # Drop bot_fx too -> total outage flips to reconnecting
                    bot_fx.stop()
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline and eng.live_connected:
                        time.sleep(0.04)
                    self.assertFalse(eng.live_connected)
                    self.assertEqual(eng.connection_state, "reconnecting")
                finally:
                    eng.stop()
        finally:
            err_thread.join(timeout=5.0)
        if errors:
            raise errors[0]

        # 3. Bounds-checked, serial-filtered readback_fixture_zones (>24 zones + truncated packet safety)
        with MockLifxFixture("d073d577e61e", label="Wide 32z", zones_count=32) as wide_fx:
            wide_fx.zones = [(i * 1000, 50000, 30000, 3500) for i in range(32)]
            cfg_rb = loopback_cfg([(wide_fx.ip, wide_fx.port)])
            fx_list = [{"serial": wide_fx.serial, "ip": wide_fx.ip, "port": wide_fx.port}]
            rb = lan_protocol.readback_fixture_zones(None, fx_list, transport=cfg_rb, timeout=0.4)
            self.assertIn(wide_fx.serial, rb)
            self.assertEqual(len(rb[wide_fx.serial]["zones"]), 32)

        # Truncated 512 packet & foreign serial must never raise struct.error
        srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        srv.bind(("127.0.0.1", 0))
        srv_port = srv.getsockname()[1]
        stop_bad = threading.Event()

        def _bad_responder():
            srv.settimeout(0.05)
            while not stop_bad.is_set():
                try:
                    _d, addr = srv.recvfrom(2048)
                except OSError:
                    continue
                # Send truncated 512 claiming 24 colors with only 4 bytes of color data + foreign serial
                bad_trunc = encode_mock_header(45, "d073d577e61e", 1, 512) + struct.pack("<HHB", 24, 0, 24) + b"\x00\x00\x00\x00"
                bad_foreign = encode_mock_header(49, "aabbccddeeff", 2, 512) + struct.pack("<HHBHHHH", 24, 0, 1, 0, 0, 0, 3500)
                srv.sendto(bad_trunc, addr)
                srv.sendto(bad_foreign, addr)

        t_bad = threading.Thread(target=_bad_responder, daemon=True)
        t_bad.start()
        try:
            rb_bad = lan_protocol.readback_fixture_zones(
                None,
                [{"serial": "d073d577e61e", "ip": "127.0.0.1", "port": srv_port}],
                transport=loopback_cfg([("127.0.0.1", srv_port)]),
                timeout=0.15,
            )
            self.assertEqual(rb_bad, {})
        finally:
            stop_bad.set()
            t_bad.join(timeout=1.5)
            srv.close()

    def test_p1_ipc_monotonic_slow_drip_bounded_stop_partial_merge_and_0700_tmp(self):
        if consume_pre_run(self):
            return
        with tempfile.TemporaryDirectory() as td:
            rdir = os.path.join(td, "rt")
            cdir = os.path.join(td, "cfg")
            copy_seed_configs(cdir)
            os.makedirs(rdir, exist_ok=True)

            # Verify 0700 per-UID /tmp fallback socket dir on >98-byte runtime dir
            long_rt = os.path.join(td, "deep_" + ("x" * 96))
            os.makedirs(long_rt, exist_ok=True)
            sock_p = runtime_io.resolve_ipc_socket_path(long_rt, ensure_dir=True)
            self.assertLessEqual(len(sock_p.encode("utf-8")), 98)
            tmp_dir = os.path.dirname(sock_p)
            st = os.lstat(tmp_dir)
            self.assertTrue(stat.S_ISDIR(st.st_mode))
            self.assertEqual(st.st_uid, os.getuid())
            self.assertEqual(st.st_mode & 0o777, 0o700)

            # Verify `-m` module classification
            self.assertEqual(deploy.classify_streamer_command("/usr/bin/python3 -m cli.studio_cli play solstice"), "fx-script")
            self.assertEqual(deploy.classify_streamer_command("/usr/bin/python3 -m cli.studio_cli _daemon"), "studio-daemon")
            self.assertEqual(deploy.classify_streamer_command("/usr/bin/python3 -m effects.afterglow"), "fx-script")
            self.assertIsNone(deploy.classify_streamer_command("/usr/bin/python3 -m cli.studio_cli status"))

            # Start IPC server with fast 0.25s timeout
            saved_cfg = os.environ.get("LIFX_CONFIG_DIR")
            os.environ["LIFX_CONFIG_DIR"] = cdir
            try:
                fx_registry.save_custom_preset(
                    "warm_test",
                    "solstice",
                    "hearth",
                    fx_registry.ModifierSpec(brightness=1.1, speed=1.4, hue_shift=25.0, kelvin_offset=-300.0),
                    description="partial merge test",
                    config_dir=cdir,
                )
                eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=loopback_cfg())
                srv = daemon_ipc.DaemonIPCServer(eng, runtime_dir=rdir, client_timeout=0.25)
                srv.start()
                try:
                    # 1. Partial custom-preset modifier merge preserves saved hue_shift/speed/kelvin
                    resp = daemon_ipc.send_daemon_command(
                        {"cmd": "preset", "preset": "warm_test", "modifiers": {"brightness": 0.6}},
                        runtime_dir=rdir,
                    )
                    self.assertTrue(resp["ok"], msg=resp)
                    mods = resp["telemetry"]["modifiers"]
                    self.assertAlmostEqual(mods["brightness"], 0.6, places=2)
                    self.assertAlmostEqual(mods["speed"], 1.4, places=2)
                    self.assertAlmostEqual(mods["hue_shift"], 25.0, places=1)
                    self.assertAlmostEqual(mods["kelvin_offset"], -300.0, places=0)

                    # 2. --once playlist completion resets telemetry mode back to 'preset'
                    fx_registry.save_playlist(
                        "one_shot",
                        "single cue",
                        [{"preset": "night_sky", "duration_sec": 3.0, "transition_sec": 0.0}],
                        loop=False,
                        config_dir=cdir,
                    )
                    r_pl = daemon_ipc.send_daemon_command(
                        {"cmd": "playlist", "playlist": "one_shot", "loop": False},
                        runtime_dir=rdir,
                    )
                    self.assertTrue(r_pl["ok"])
                    self.assertEqual(r_pl["telemetry"]["mode"], "playlist")
                    eng.next_cue()  # Completes non-looping playlist
                    telem_done = daemon_ipc.query_daemon_telemetry(runtime_dir=rdir)
                    self.assertIsNone(telem_done["playlist"])
                    self.assertEqual(telem_done["mode"], "preset")

                    # 3. Monotonic slow-drip DoS client timed out within <= 0.6s despite continuous byte drips
                    drip = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    drip.settimeout(1.2)
                    drip.connect(srv.sock_path)
                    t_drip = time.monotonic()
                    try:
                        drip.sendall(b"{")
                        reply_buf = b""
                        for _ in range(8):
                            time.sleep(0.08)
                            try:
                                drip.sendall(b" ")
                            except OSError:
                                break
                        reply_buf = drip.recv(4096)
                    except OSError:
                        reply_buf = b""
                    finally:
                        drip.close()
                    elapsed_drip = time.monotonic() - t_drip
                    self.assertLess(elapsed_drip, 1.0)
                    if reply_buf:
                        self.assertIn(b"timed out", reply_buf.lower())

                    # 4. Bounded <=0.4s stop() even with 4 stalled open clients
                    stalled = []
                    for _ in range(4):
                        cs = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        cs.connect(srv.sock_path)
                        stalled.append(cs)
                    t_stop = time.monotonic()
                    srv.stop()
                    stop_dt = time.monotonic() - t_stop
                    for cs in stalled:
                        cs.close()
                    self.assertLess(stop_dt, 0.55, f"DaemonIPCServer.stop() took {stop_dt:.2f}s (>0.4s budget)")
                finally:
                    srv.stop()
            finally:
                if saved_cfg is None:
                    os.environ.pop("LIFX_CONFIG_DIR", None)
                else:
                    os.environ["LIFX_CONFIG_DIR"] = saved_cfg

    def test_p2_tui_wizard_cli_ux_fixes_and_parallel_k_filter(self):
        if consume_pre_run(self):
            return
        with tempfile.TemporaryDirectory() as td:
            rdir = os.path.join(td, "rt")
            cdir = os.path.join(td, "cfg")
            copy_seed_configs(cdir)
            env = {"LIFX_CONFIG_DIR": cdir, "LIFX_RUNTIME_DIR": rdir, "LIFX_LOOPBACK_ONLY": "1"}

            saved_cfg = os.environ.get("LIFX_CONFIG_DIR")
            os.environ["LIFX_CONFIG_DIR"] = cdir
            try:
                eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=loopback_cfg())
                ctrl = tui.InteractiveStudioTUI(eng, runtime_dir=rdir)
                try:
                    # 1. Ctrl+C/None on description cancels _wizard_save_custom and _wizard_add_cue WITHOUT saving
                    with mock.patch.object(ctrl, "_prompt_line", side_effect=["cancel_me", None]):
                        ctrl._wizard_save_custom()
                    self.assertNotIn("cancel_me", fx_registry.load_custom_presets(config_dir=cdir))
                    self.assertIn("cancelled", ctrl.ui.notice.lower())

                    with mock.patch.object(ctrl, "_prompt_line", side_effect=["cancel_pl", "60", "6", None]):
                        ctrl._wizard_add_cue()
                    self.assertNotIn("cancel_pl", fx_registry.load_playlists(config_dir=cdir))
                    self.assertIn("cancelled", ctrl.ui.notice.lower())

                    # 2. _launch_wizard survives KeyboardInterrupt & surfaces deploy_ok=False error
                    with mock.patch.object(wizard, "run_wizard", side_effect=KeyboardInterrupt()):
                        ctrl._launch_wizard(track="mood")
                    self.assertIn("cancelled", ctrl.ui.notice.lower())

                    with mock.patch.object(
                        wizard,
                        "run_wizard",
                        return_value={"kind": "preset", "preset": "solstice", "deploy_ok": False, "deploy_msg": "boom"},
                    ):
                        ctrl._launch_wizard(track="mood")
                    self.assertIn("Deploy failed: boom", ctrl.ui.notice)

                    # 3. ? help at 80x24 shows ALL actions cleanly without truncating [d]/[W]/[:]
                    ctrl.ui.show_help = True
                    frame_80 = tui.render_dashboard_frame(eng.get_snapshot(), ctrl.ui, 80, 24)
                    plain_80 = tui._ANSI_RE.sub("", frame_80)
                    for token in ("[w] Save", "[e] Cue", "[x] Del", "[d] Deploy", "[W] Wiz", "[:] Cmd"):
                        self.assertIn(token, plain_80, f"Missing {token!r} in 80x24 ? help")

                    # 4. n/N with no active playlist gives clear notice; :bri missing arg gives Usage
                    self.assertTrue(ctrl.handle_key("n"))
                    self.assertIn("No active playlist", ctrl.ui.notice)
                    ctrl._run_command_bar("bri")
                    self.assertIn("Usage: :bri", ctrl.ui.notice)

                    # 5. :variant on custom preset detaches to base_key with notice & keeps playlist
                    fx_registry.save_custom_preset("my_hearth", "solstice", "hearth", fx_registry.ModifierSpec(), config_dir=cdir)
                    eng.load_preset("my_hearth", transition_sec=0.0)
                    ctrl._run_command_bar("variant golden_hour")
                    self.assertEqual(eng.get_snapshot(include_frames=False)["preset"], "solstice")
                    self.assertEqual(eng.get_snapshot(include_frames=False)["variant"], "golden_hour")
                    self.assertIn("detached", ctrl.ui.notice.lower())
                finally:
                    ctrl.close_live_lock()
                    eng.stop()

                # 6. wizard_show Step-2 WizardBack inside 'Add a Cue' preserves cues instead of wiping at Step 1
                choices = iter(["blank", "add", "b", "add", "night_sky", "finish", "done"])
                texts = iter(["back_show", "desc"])
                def _fake_choice(prompt, opts, default_idx=1, allow_back=False):
                    nxt = next(choices)
                    if nxt == "b":
                        raise wizard.WizardBack()
                    return nxt

                with mock.patch.object(wizard, "_ask_choice", side_effect=_fake_choice), \
                     mock.patch.object(wizard, "_ask_text", side_effect=lambda *a, **kw: next(texts)), \
                     mock.patch.object(wizard, "_ask_bool", return_value=True), \
                     mock.patch.object(wizard, "_ask_float", side_effect=lambda _p, d, *a, **kw: d), \
                     mock.patch.object(wizard, "_print_cue_timeline"), \
                     mock.patch.object(wizard, "mini_swatch", return_value="████"), \
                     redirect_stdout(io.StringIO()):
                    res_sh = wizard.wizard_show(runtime_dir=rdir)
                self.assertEqual(res_sh["playlist"], "back_show")
                self.assertEqual(len(fx_registry.load_playlists(config_dir=cdir)["back_show"]["cues"]), 1)

                # 7. cmd_deploy colon parsing (`solstice:hearth`, `afterglow:lowtide`) & conflict rejection
                rc_col, out_col, err_col = run_cli_inproc(["deploy", "daemon", "solstice:golden_hour", "--dry-run"], env=env)
                self.assertEqual(rc_col, 0, msg=err_col)
                self.assertIn("--target solstice", out_col)
                self.assertIn("--variant golden_hour", out_col)

                rc_bad_col, _, err_bad_col = run_cli_inproc(
                    ["deploy", "daemon", "solstice:hearth", "--variant", "desert_dusk", "--dry-run"], env=env
                )
                self.assertNotEqual(rc_bad_col, 0)
                self.assertIn("Conflicting variants", err_bad_col)

                # 8. cmd_tui conflicting flags rejected cleanly
                for bad_flags in (
                    ["--preview", "--live"],
                    ["--preview", "--takeover"],
                    ["--preset", "solstice", "--playlist", "showcase_loop"],
                    ["--variant", "hearth", "--playlist", "showcase_loop"],
                ):
                    rc_f, _, err_f = run_cli_inproc(bad_flags, env=env)
                    self.assertNotEqual(rc_f, 0, f"Expected error for {bad_flags}")
                    self.assertIn("Error:", err_f)

                # 9. Canonical save echo & normalized lookup fallback ("Warm Glow" -> "warm_glow")
                rc_sv, out_sv, err_sv = run_cli_inproc(["preset", "save", "Warm Glow", "--base", "solstice"], env=env)
                self.assertEqual(rc_sv, 0, msg=err_sv)
                self.assertIn("Saved custom preset 'warm_glow'", out_sv)
                rc_sh, out_sh, err_sh = run_cli_inproc(["preset", "show", "Warm Glow"], env=env)
                self.assertEqual(rc_sh, 0, msg=err_sh)
                self.assertIn('"name": "warm_glow"', out_sh)

                # 10. tests._parallel.is_full_discover_run honors -k filter
                with mock.patch.object(sys, "argv", ["unittest", "discover", "-s", "tests", "-k", "test_foo"]):
                    self.assertFalse(is_full_discover_run())
                with mock.patch.object(sys, "argv", ["unittest", "discover", "-s", "tests", "-ktest_foo"]):
                    self.assertFalse(is_full_discover_run())

                # 11. BUILTIN_PRESET_META stays 100% synced with effect palettes & descriptions
                from effects import afterglow as eff_ag, solstice as eff_sol
                self.assertEqual(lan_color.BUILTIN_PRESET_META["solstice"]["variants"], list(eff_sol.PALETTES.keys()))
                self.assertEqual(lan_color.BUILTIN_PRESET_META["afterglow"]["variants"], list(eff_ag.PALETTES.keys()))
                self.assertEqual(list(fx_registry.BUILTIN_PRESETS.keys()), list(lan_color.BUILTIN_PRESET_NAMES))
            finally:
                if saved_cfg is None:
                    os.environ.pop("LIFX_CONFIG_DIR", None)
                else:
                    os.environ["LIFX_CONFIG_DIR"] = saved_cfg


if __name__ == "__main__":
    unittest.main()
