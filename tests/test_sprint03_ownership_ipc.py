"""
Sprint 03 Verification Suite — Conflict-Free UDP 56700 Ownership,
CLI & Config Integrity, and Local Daemon Unix Socket IPC Control.

All tests run hermetically in temporary LIFX_RUNTIME_DIR / LIFX_CONFIG_DIR
directories with LIFX_LOOPBACK_ONLY=1, zero LAN egress to 10.0.0.117/10.0.0.179,
zero LaunchAgent mutations, and zero impact on unrelated host streamers.
"""

import ast
import colorsys
import io
import json
import math
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from cli import deploy, studio_cli, tui, wizard
from lib import daemon_ipc, fx_registry, lan_engine
from tests.mock_lifx import MockLifxFixture
from tests._parallel import consume_pre_run, pre_run_module

PYTHON = "/usr/bin/python3"


def _loopback_cfg(targets=None, **kwargs) -> lan_engine.TransportConfig:
    return lan_engine.TransportConfig(
        unicast_targets=list(targets or []),
        loopback_only=True,
        discovery_timeout=kwargs.pop("discovery_timeout", 0.12),
        retry_interval=kwargs.pop("retry_interval", 0.12),
        refresh_interval=kwargs.pop("refresh_interval", 30.0),
        reconnect_error_threshold=kwargs.pop("reconnect_error_threshold", 5),
        **kwargs,
    )


def _lan_colors_to_hsbk(colors):
    return [((h / 65535.0) * 360.0, s / 65535.0, b / 65535.0, float(k)) for (h, s, b, k) in colors]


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


def _run_cli(argv, env=None, timeout=15):
    p = subprocess.Popen(
        [PYTHON, os.path.join(ROOT_DIR, "cli/studio_cli.py")] + list(argv),
        cwd=ROOT_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        out, err = p.communicate(timeout=timeout)
        return p.returncode, out, err
    finally:
        if p.poll() is None:
            p.kill()
            p.wait(timeout=3)
        if p.stdout:
            p.stdout.close()
        if p.stderr:
            p.stderr.close()


def _run_cli_inproc(argv, env_overrides=None):
    """Execute studio_cli.main() in-process with exact argv/env for fast real-parser + real-IPC tests."""
    saved_argv = list(sys.argv)
    saved_env = {}
    if env_overrides:
        for k, v in env_overrides.items():
            saved_env[k] = os.environ.get(k)
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    out_buf = io.StringIO()
    err_buf = io.StringIO()
    rc = 0
    try:
        sys.argv = ["cli/studio_cli.py"] + list(argv)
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


def _run_cli_batch(specs, timeout=15):
    """Run (label, argv, env) studio_cli subprocesses concurrently."""
    procs = []
    out_map = {}
    try:
        for label, argv, env in specs:
            p = subprocess.Popen(
                [PYTHON, os.path.join(ROOT_DIR, "cli/studio_cli.py")] + list(argv),
                cwd=ROOT_DIR,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            procs.append((label, p))
        for label, p in procs:
            out, err = p.communicate(timeout=timeout)
            out_map[label] = (p.returncode, out, err)
    finally:
        for _label, p in procs:
            if p.poll() is None:
                p.kill()
                p.wait(timeout=3)
            if p.stdout:
                p.stdout.close()
            if p.stderr:
                p.stderr.close()
    return out_map


def _read_bytes(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def _copy_seed_configs(cfg_dir: str):
    os.makedirs(cfg_dir, exist_ok=True)
    for fn in ("custom_presets.json", "playlists.json"):
        shutil.copy2(os.path.join(ROOT_DIR, "config", fn), os.path.join(cfg_dir, fn))


_MOD_PREFIX = "tests.test_sprint03_ownership_ipc."
_MODULE_PARALLEL_TARGETS = (
    "TestSprint03ProcessOwnership.test_own02_and_own04_escalation_pid_reuse_dead_cleanup_and_isolated_deploy",
    "TestSprint03ProcessOwnership.test_own03_wizard_from_live_tui_safe_handoff_all_tracks",
    "TestSprint03CLIIntegrity.test_cli01_and_cli02_add_cue_modifier_preservation_and_boolean_negation",
    "TestSprint03ProcessOwnership.test_own01_command_classification_and_bidirectional_live_owner_lock",
    "TestSprint03CLIIntegrity.test_cli04_corrupt_and_partial_json_recovery_and_path_precedence",
    "TestSprint03CLIIntegrity.test_cli03_identifier_validation_and_legacy_read_compat",
    "TestSprint03DaemonIPC.test_ipc03_collision_guard_stale_cleanup_and_inode_safe_unlink",
)
def setUpModule():
    pre_run_module(__name__, [_MOD_PREFIX + s for s in _MODULE_PARALLEL_TARGETS], max_workers=4)


class TestSprint03ProcessOwnership(unittest.TestCase):
    """Group A: Live TUI detection, escalation, PID verification, wizard handoff & isolation."""

    def test_own01_command_classification_and_bidirectional_live_owner_lock(self):
        if consume_pre_run(self):
            return
        # Positive classifications
        positives = [
            ("/usr/bin/python3 cli/studio_cli.py", "studio-tui"),
            ("/usr/bin/python3 -u /path/to/cli/studio_cli.py --live", "studio-tui"),
            ("/usr/bin/python3 cli/studio_cli.py --preset solstice", "studio-tui"),
            ("/usr/bin/python3 cli/studio_cli.py --preset=solstice", "studio-tui"),
            ("/usr/bin/python3 cli/studio_cli.py --fps=20 --device=all", "studio-tui"),
            ("./lifx-studio --live", "studio-tui"),
            ("/usr/bin/env python3 cli/studio_cli.py", "studio-tui"),
            ("/Library/Developer/CommandLineTools/Library/Frameworks/Python3.framework/Versions/3.9/Resources/Python.app/Contents/MacOS/Python -u /repo/cli/studio_cli.py _daemon --mode preset --target solstice", "studio-daemon"),
            ("/usr/bin/python3 cli/studio_cli.py play solstice", "fx-script"),
            ("/usr/bin/python3 cli/studio_cli.py orchestrate showcase_loop", "fx-script"),
            ("/usr/bin/python3 effects/afterglow.py lowtide", "fx-script"),
            ("/usr/bin/python3 effects/night_sky.py", "fx-script"),
            ("/usr/bin/python3 effects/night-sky.py", "fx-script"),
            ("/usr/bin/python3 /opt/ragga_dub_daemon.py", "legacy-daemon"),
        ]
        for cmd, expected in positives:
            self.assertEqual(deploy.classify_streamer_command(cmd), expected, f"Misclassified positive: {cmd}")

        # Negative classifications (safe-preview TUIs, non-streaming subcommands, dry-runs, editors/tools)
        negatives = [
            "/usr/bin/python3 cli/studio_cli.py --preview",
            "/usr/bin/python3 cli/studio_cli.py --preset=solstice --preview",
            "/usr/bin/python3 cli/studio_cli.py --fps=20 status",
            "/usr/bin/python3 cli/studio_cli.py list",
            "/usr/bin/python3 cli/studio_cli.py status --no-lan",
            "/usr/bin/python3 cli/studio_cli.py preset save foo --base solstice",
            "/usr/bin/python3 cli/studio_cli.py playlist show showcase_loop",
            "/usr/bin/python3 cli/studio_cli.py deploy stop",
            "/usr/bin/python3 cli/studio_cli.py wizard",
            "/usr/bin/python3 cli/studio_cli.py ctl status",
            "/usr/bin/python3 cli/studio_cli.py control pause",
            "/usr/bin/python3 cli/studio_cli.py play solstice --dry-run",
            "/usr/bin/python3 effects/afterglow.py --dry-run",
            "/usr/bin/python3 effects/studio.py --list",
            "/usr/bin/python3 cli/studio_cli.py --help",
            "vim effects/afterglow.py",
            "nvim cli/studio_cli.py",
            "grep cli/studio_cli.py README.md",
            "cat effects/night_sky.py",
            "less effects/night-sky.py",
            "/usr/bin/python3 -c 'print(\"effects/afterglow.py\")'",
        ]
        for cmd in negatives:
            self.assertIsNone(deploy.classify_streamer_command(cmd), f"False positive on: {cmd}")

        # Bidirectional LiveOwnerLock transitions with a real helper subprocess
        with tempfile.TemporaryDirectory() as td:
            helper_code = (
                "import os, sys, time; sys.path.insert(0, %r); "
                "from cli import deploy; "
                "lock = deploy.LiveOwnerLock(kind='studio-tui', runtime_dir=%r, command=sys.argv[1]); "
                "lock.set_live(True); print('LIVE', flush=True); "
                "sys.stdin.readline(); "
                "lock.set_live(False); print('PREVIEW', flush=True); "
                "sys.stdin.readline(); "
                "time.sleep(30)"
            ) % (ROOT_DIR, td)
            fake_preview_cmd = f"{PYTHON} {ROOT_DIR}/cli/studio_cli.py --preview"
            proc = subprocess.Popen(
                [PYTHON, "-u", "-c", helper_code, fake_preview_cmd],
                cwd=ROOT_DIR,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                self.assertEqual(proc.stdout.readline().strip(), "LIVE")
                # Case (a): --preview TUI that took over live IS detected via LiveOwnerLock(live=True)
                ps_preview = [f"{proc.pid} 1 00:01 {fake_preview_cmd}"]
                found_live = deploy.scan_running_streamers(exclude_pid=os.getpid(), runtime_dir=td, ps_lines=ps_preview)
                self.assertEqual([f["pid"] for f in found_live], [proc.pid])
                self.assertEqual(found_live[0]["kind"], "studio-tui")

                # Case (b): live/bare TUI that stepped down to preview IS excluded via LiveOwnerLock(live=False)
                proc.stdin.write("stepdown\n")
                proc.stdin.flush()
                self.assertEqual(proc.stdout.readline().strip(), "PREVIEW")
                ps_bare = [f"{proc.pid} 1 00:02 {PYTHON} {ROOT_DIR}/cli/studio_cli.py"]
                found_prev = deploy.scan_running_streamers(exclude_pid=os.getpid(), runtime_dir=td, ps_lines=ps_bare)
                self.assertEqual(found_prev, [])

                # Case (c): SIGKILL -> OS releases flock -> stale marker ignored and pruned
                proc.kill()
                proc.wait(timeout=3.0)
                lock_path = os.path.join(deploy.get_live_owners_dir(td), f"{proc.pid}.json")
                self.assertTrue(os.path.exists(lock_path))
                found_dead = deploy.scan_running_streamers(exclude_pid=os.getpid(), runtime_dir=td, ps_lines=[])
                self.assertEqual(found_dead, [])
                self.assertFalse(os.path.exists(lock_path), "Stale lock file was not pruned after SIGKILL")
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3.0)
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    if stream:
                        stream.close()

    def test_own02_and_own04_escalation_pid_reuse_dead_cleanup_and_isolated_deploy(self):
        if consume_pre_run(self):
            return
        errors = []

        def _check_stubborn_sigkill():
            try:
                with tempfile.TemporaryDirectory() as td:
                    eff_dir = os.path.join(td, "effects")
                    os.makedirs(eff_dir, exist_ok=True)
                    dummy_script = os.path.join(eff_dir, "solstice.py")
                    with open(dummy_script, "w", encoding="utf-8") as fh:
                        fh.write(
                            "import signal, time\n"
                            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                            "print('READY', flush=True)\n"
                            "time.sleep(30)\n"
                        )
                    proc = subprocess.Popen(
                        [PYTHON, "-u", dummy_script],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    try:
                        self.assertEqual(proc.stdout.readline().strip(), "READY")
                        found = deploy.scan_running_streamers(exclude_pid=os.getpid(), runtime_dir=td)
                        self.assertIn(proc.pid, [f["pid"] for f in found])
                        actions = deploy.stop_conflicting_streamers(
                            exclude_pid=os.getpid(),
                            unload_agents=True,
                            runtime_dir=td,
                            grace_timeout=0.35,
                            kill_timeout=0.6,
                        )
                        rc = proc.wait(timeout=2.0)
                        self.assertEqual(rc, -signal.SIGKILL)
                        self.assertTrue(any("SIGKILL" in a for a in actions), f"Expected SIGKILL in {actions}")
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=2.0)
                        if proc.stdout:
                            proc.stdout.close()
                        if proc.stderr:
                            proc.stderr.close()
            except Exception as exc:
                errors.append(("stubborn_sigkill", exc))

        def _check_pid_reuse_and_dead_daemon_cleanup():
            try:
                with tempfile.TemporaryDirectory() as td:
                    sleeper = subprocess.Popen(["/bin/sleep", "30"])
                    try:
                        # Write unrelated /bin/sleep PID into studio.pid & studio.state.json
                        deploy._atomic_write_text(deploy.get_pid_file(td), f"{sleeper.pid}\n")
                        deploy._atomic_write_json(
                            deploy.get_state_file(td),
                            {"pid": sleeper.pid, "running": True, "alive": True, "mode": "preset", "target": "solstice"},
                        )
                        st_before = deploy.read_daemon_state(runtime_dir=td)
                        self.assertFalse(st_before["alive"], "Reused /bin/sleep PID must not report alive=True")
                        self.assertIsNone(deploy.verify_streamer_pid(sleeper.pid, runtime_dir=td))

                        deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), runtime_dir=td)
                        # Unrelated /bin/sleep MUST still be alive!
                        self.assertIsNone(sleeper.poll(), "stop_conflicting_streamers killed unrelated /bin/sleep!")
                        os.kill(sleeper.pid, 0)
                        # Stale studio.pid removed & studio.state.json marked stopped
                        self.assertFalse(os.path.exists(deploy.get_pid_file(td)))
                        st_after = deploy.read_daemon_state(runtime_dir=td)
                        self.assertFalse(st_after["alive"])
                        self.assertFalse(st_after["running"])
                        self.assertIsNone(st_after["pid"])
                        self.assertIn("stopped_at", st_after)
                    finally:
                        if sleeper.poll() is None:
                            sleeper.terminate()
                            sleeper.wait(timeout=2.0)

                    # Also simulate prior SIGKILL'd daemon (dead PID + stale state + zero live streamers)
                    dead_pid = 999999
                    deploy._atomic_write_text(deploy.get_pid_file(td), f"{dead_pid}\n")
                    deploy._atomic_write_json(
                        deploy.get_state_file(td),
                        {"pid": dead_pid, "running": True, "alive": True, "mode": "preset", "target": "night_sky"},
                    )
                    deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), runtime_dir=td)
                    self.assertFalse(os.path.exists(deploy.get_pid_file(td)))
                    st_dead = deploy.read_daemon_state(runtime_dir=td)
                    self.assertFalse(st_dead["running"])
                    self.assertFalse(st_dead["alive"])
                    self.assertIsNone(st_dead["pid"])
                    self.assertIn("stopped_at", st_dead)
            except Exception as exc:
                errors.append(("pid_reuse_cleanup", exc))

        def _check_isolated_deploy_background_daemon():
            try:
                with tempfile.TemporaryDirectory() as td, \
                     MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx, \
                     MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
                    rdir = os.path.join(td, "rt")
                    cdir = os.path.join(td, "cfg")
                    _copy_seed_configs(cdir)
                    saved_env = {
                        k: os.environ.get(k)
                        for k in ("LIFX_LOOPBACK_ONLY", "LIFX_DISCOVERY_TARGETS", "LIFX_DISCOVERY_TIMEOUT")
                    }
                    os.environ["LIFX_LOOPBACK_ONLY"] = "1"
                    os.environ["LIFX_DISCOVERY_TARGETS"] = f"127.0.0.1:{top_fx.port},127.0.0.1:{bot_fx.port}"
                    os.environ["LIFX_DISCOVERY_TIMEOUT"] = "0.15"
                    try:
                        ok, msg, dpid = deploy.deploy_background_daemon(
                            mode="preset",
                            target_name="afterglow",
                            variant="lowtide",
                            fps=20.0,
                            runtime_dir=rdir,
                            config_dir=cdir,
                        )
                        self.assertTrue(ok, msg=msg)
                        self.assertIsInstance(dpid, int)
                        self.assertTrue(os.path.exists(deploy.get_pid_file(rdir)))
                        st = deploy.read_daemon_state(runtime_dir=rdir)
                        self.assertTrue(st["alive"])
                        self.assertEqual(st["pid"], dpid)

                        # Wait for live IPC telemetry + mock attachment
                        telem = None
                        deadline = time.monotonic() + 6.5
                        while time.monotonic() < deadline:
                            telem = daemon_ipc.query_daemon_telemetry(runtime_dir=rdir, timeout=0.3)
                            if telem and telem.get("live_connected") and telem.get("packets_sent", 0) >= 2:
                                break
                            time.sleep(0.06)
                        self.assertIsNotNone(telem, "Deployed daemon IPC did not respond")
                        self.assertEqual(telem["pid"], dpid)
                        self.assertEqual(telem["preset"], "afterglow")
                        self.assertEqual(telem["variant"], "lowtide")
                        self.assertEqual(telem["fixtures_count"], 2)

                        # Clean stop via stop_conflicting_streamers(runtime_dir=rdir)
                        actions = deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), runtime_dir=rdir)
                        self.assertTrue(any(str(dpid) in a for a in actions))
                        self.assertFalse(os.path.exists(deploy.get_pid_file(rdir)))
                        st_stopped = deploy.read_daemon_state(runtime_dir=rdir)
                        self.assertFalse(st_stopped["alive"])
                        self.assertIsNone(st_stopped["pid"])
                        self.assertIsNone(daemon_ipc.query_daemon_telemetry(runtime_dir=rdir, timeout=0.2))
                    finally:
                        deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), runtime_dir=rdir)
                        for k, v in saved_env.items():
                            if v is None:
                                os.environ.pop(k, None)
                            else:
                                os.environ[k] = v
            except Exception as exc:
                errors.append(("isolated_deploy_daemon", exc))

        def _check_direct_daemon_and_play_isolated_stop():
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

                    # 1. Direct `_daemon` without pre-written studio.pid -> visible & stoppable
                    dproc = subprocess.Popen(
                        [PYTHON, "-u", os.path.join(ROOT_DIR, "cli/studio_cli.py"), "_daemon", "--mode", "preset", "--target", "solstice", "--fps", "20"],
                        cwd=ROOT_DIR,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    try:
                        deadline = time.monotonic() + 6.5
                        telem = None
                        while time.monotonic() < deadline:
                            telem = daemon_ipc.query_daemon_telemetry(runtime_dir=rdir, timeout=0.25)
                            if telem and telem.get("live_connected"):
                                break
                            time.sleep(0.05)
                        self.assertIsNotNone(telem, "Direct _daemon IPC did not come online")
                        self.assertEqual(telem["pid"], dproc.pid)
                        self.assertFalse(os.path.exists(deploy.get_pid_file(rdir)))

                        found = deploy.scan_running_streamers(exclude_pid=os.getpid(), runtime_dir=rdir)
                        match = [s for s in found if s["pid"] == dproc.pid]
                        self.assertEqual(len(match), 1, f"Direct _daemon missing from scan: {found}")
                        self.assertEqual(match[0]["kind"], "studio-daemon")

                        # Duplicate `_daemon` exits non-zero cleanly without traceback & leaves original intact
                        dup = subprocess.run(
                            [PYTHON, "-u", os.path.join(ROOT_DIR, "cli/studio_cli.py"), "_daemon", "--mode", "preset", "--target", "solstice", "--fps", "20"],
                            cwd=ROOT_DIR,
                            env=env,
                            capture_output=True,
                            text=True,
                            timeout=5.0,
                        )
                        self.assertNotEqual(dup.returncode, 0)
                        self.assertIn("Error:", dup.stderr)
                        self.assertNotIn("Traceback", dup.stderr)
                        telem_after = daemon_ipc.query_daemon_telemetry(runtime_dir=rdir, timeout=0.3)
                        self.assertIsNotNone(telem_after)
                        self.assertEqual(telem_after["pid"], dproc.pid)

                        # `deploy stop` terminates direct `_daemon` cleanly
                        rc_stop, out_stop, err_stop = _run_cli(["deploy", "stop"], env=env)
                        self.assertEqual(rc_stop, 0, msg=err_stop)
                        self.assertIn(str(dproc.pid), out_stop)
                        dproc.wait(timeout=3.0)
                        self.assertEqual(deploy.scan_running_streamers(exclude_pid=os.getpid(), runtime_dir=rdir), [])
                    finally:
                        if dproc.poll() is None:
                            dproc.kill()
                            dproc.wait(timeout=2.0)
                        if dproc.stdout:
                            dproc.stdout.close()
                        if dproc.stderr:
                            dproc.stderr.close()
            except Exception as exc:
                errors.append(("direct_daemon_isolated_stop", exc))

        def _check_direct_play_isolated_stop():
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

                    # Direct live foreground `play` under isolated LIFX_RUNTIME_DIR -> visible & stoppable
                    pproc = subprocess.Popen(
                        [PYTHON, "-u", os.path.join(ROOT_DIR, "cli/studio_cli.py"), "play", "solstice", "--fps", "20"],
                        cwd=ROOT_DIR,
                        env=env,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    )
                    try:
                        t_mark = time.monotonic()
                        self.assertTrue(top_fx.wait_for(lambda f: len(f.frames_510(since_ts=t_mark)) >= 2, timeout=6.5))
                        found_p = deploy.scan_running_streamers(exclude_pid=os.getpid(), runtime_dir=rdir)
                        match_p = [s for s in found_p if s["pid"] == pproc.pid]
                        self.assertEqual(len(match_p), 1, f"Direct play missing from scan: {found_p}")
                        self.assertEqual(match_p[0]["kind"], "fx-script")

                        rc_sp, out_sp, err_sp = _run_cli(["deploy", "stop"], env=env)
                        self.assertEqual(rc_sp, 0, msg=err_sp)
                        self.assertIn(str(pproc.pid), out_sp)
                        pproc.wait(timeout=3.0)
                        self.assertEqual(deploy.scan_running_streamers(exclude_pid=os.getpid(), runtime_dir=rdir), [])
                    finally:
                        if pproc.poll() is None:
                            pproc.kill()
                            pproc.wait(timeout=2.0)
                        if pproc.stdout:
                            pproc.stdout.close()
                        if pproc.stderr:
                            pproc.stderr.close()
            except Exception as exc:
                errors.append(("direct_play_isolated_stop", exc))

        workers = [
            threading.Thread(target=_check_stubborn_sigkill, daemon=True),
            threading.Thread(target=_check_pid_reuse_and_dead_daemon_cleanup, daemon=True),
            threading.Thread(target=_check_isolated_deploy_background_daemon, daemon=True),
            threading.Thread(target=_check_direct_daemon_and_play_isolated_stop, daemon=True),
            threading.Thread(target=_check_direct_play_isolated_stop, daemon=True),
        ]
        for w in workers:
            w.start()
        for w in workers:
            w.join(timeout=16.0)
            self.assertFalse(w.is_alive(), "Ownership worker timed out")
        if errors:
            label, exc = errors[0]
            raise AssertionError(f"Worker '{label}' failed: {exc}") from exc

    def test_own03_wizard_from_live_tui_safe_handoff_all_tracks(self):
        if consume_pre_run(self):
            return
        with tempfile.TemporaryDirectory() as td, \
             MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx, \
             MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
            cfg = _loopback_cfg([(top_fx.ip, top_fx.port), (bot_fx.ip, bot_fx.port)])
            eng = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg)
            tui_ctrl = tui.InteractiveStudioTUI(eng, runtime_dir=td)
            try:
                eng.start()
                tui_ctrl._sync_live_owner_lock()
                self.assertTrue(top_fx.wait_for(lambda f: len(f.frames_510()) >= 3, timeout=2.0))
                self.assertTrue(eng.live)
                self.assertTrue(tui_ctrl._live_lock.live)

                # 1. End-to-end _launch_wizard -> before_deploy releases live BEFORE daemon deploy
                call_order = []
                pkt_count_at_deploy = {}

                def _fake_run_wizard(track=None, on_apply=None, skip_lan_probe=False, before_deploy=None):
                    self.assertIsNotNone(before_deploy)
                    before_deploy()
                    call_order.append(("before_deploy", eng.live, eng.connection_state, tui_ctrl._live_lock.live))
                    pkt_count_at_deploy["sent"] = eng.packets_sent
                    pkt_count_at_deploy["top"] = len(top_fx.packets())
                    pkt_count_at_deploy["bot"] = len(bot_fx.packets())
                    time.sleep(0.18)  # Verify ZERO UDP packets sent by live_engine after release
                    call_order.append(("deploy", eng.packets_sent))
                    return {"kind": "preset", "preset": "afterglow", "variant": "lowtide", "deployed": "daemon"}

                with mock.patch.object(wizard, "run_wizard", side_effect=_fake_run_wizard):
                    tui_ctrl._launch_wizard(track="mood")

                self.assertEqual(call_order[0], ("before_deploy", False, "preview", False))
                # Zero packets leaked from TUI engine after before_deploy returned
                self.assertEqual(call_order[1], ("deploy", pkt_count_at_deploy["sent"]))
                # The engine counter is synchronous with each send. UDP delivery to
                # the mock fixture can lag a pre-handoff datagram by one receive turn.
                # On return, TUI stays in safe preview mode (never re-claims UDP 56700)
                self.assertFalse(eng.live)
                self.assertFalse(eng.live_connected)
                self.assertEqual(eng.connection_state, "preview")
                self.assertFalse(tui_ctrl._live_lock.live)
                self.assertEqual(eng.get_snapshot()["preset"], "afterglow")
                self.assertIn("safe preview", tui_ctrl.ui.notice.lower())

                # 2. Verify ALL 4 wizard tracks (mood, mood->tweak->fx, fx, show, deploy + deploy:stop_all)
                # invoke before_deploy BEFORE deploy calls and pass exclude_pid=os.getpid().
                cdir = os.path.join(td, "cfg")
                _copy_seed_configs(cdir)
                saved_cdir = os.environ.get("LIFX_CONFIG_DIR")
                os.environ["LIFX_CONFIG_DIR"] = cdir
                try:
                    with redirect_stdout(io.StringIO()):
                        # 2a. wizard_mood -> deploy_daemon
                        order = []
                        choices = iter(["hearth", "1.00", "0.85", "pure", "deploy_daemon"])
                        texts = iter(["mood_test_fx", "desc"])
                        with mock.patch.object(wizard, "_ask_choice", side_effect=lambda *a, **kw: next(choices)), \
                             mock.patch.object(wizard, "_ask_text", side_effect=lambda *a, **kw: next(texts)), \
                             mock.patch.object(wizard, "print_dual_tube_preview"), \
                             mock.patch.object(deploy, "deploy_background_daemon", side_effect=lambda *a, **kw: (order.append(("deploy", kw.get("exclude_pid"))), (True, "ok", 999))[1]):
                            res_m = wizard.wizard_mood(before_deploy=lambda: order.append("before"))
                        self.assertEqual(order, ["before", ("deploy", os.getpid())])
                        self.assertEqual(res_m.get("deployed"), "daemon")

                        # 2b. wizard_mood -> "tweak" -> wizard_fx -> daemon (forwarding before_deploy!)
                        order.clear()
                        choices = iter(["hearth", "1.00", "0.85", "pure", "tweak", "save", "daemon"])
                        texts = iter(["tweaked_fx", "desc"])
                        with mock.patch.object(wizard, "_ask_choice", side_effect=lambda *a, **kw: next(choices)), \
                             mock.patch.object(wizard, "_ask_float", side_effect=lambda _p, d, *a, **kw: d), \
                             mock.patch.object(wizard, "_ask_bool", side_effect=lambda _p, d, *a, **kw: d), \
                             mock.patch.object(wizard, "_ask_text", side_effect=lambda *a, **kw: next(texts)), \
                             mock.patch.object(wizard, "print_dual_tube_preview"), \
                             mock.patch.object(deploy, "deploy_background_daemon", side_effect=lambda *a, **kw: (order.append(("deploy_fx", kw.get("exclude_pid"))), (True, "ok", 999))[1]):
                            res_t = wizard.wizard_mood(before_deploy=lambda: order.append("before"))
                        self.assertEqual(order, ["before", ("deploy_fx", os.getpid())])
                        self.assertEqual(res_t.get("deployed"), "daemon")

                        # 2c. wizard_show -> agent (LaunchAgent)
                        order.clear()
                        choices = iter(["midnight", "finish", "agent"])
                        texts = iter(["show_test_pl", "desc"])
                        with mock.patch.object(wizard, "_ask_choice", side_effect=lambda *a, **kw: next(choices)), \
                             mock.patch.object(wizard, "_ask_bool", return_value=True), \
                             mock.patch.object(wizard, "_ask_text", side_effect=lambda *a, **kw: next(texts)), \
                             mock.patch.object(wizard, "_print_cue_timeline"), \
                             mock.patch.object(deploy, "install_launchagent", side_effect=lambda *a, **kw: (order.append(("agent", kw.get("exclude_pid"))), (True, "ok"))[1]):
                            res_s = wizard.wizard_show(before_deploy=lambda: order.append("before"))
                        self.assertEqual(order, ["before", ("agent", os.getpid())])
                        self.assertEqual(res_s.get("deployed"), "launchagent")

                        # 2d. wizard_deploy -> stop_all invokes before_deploy + exclude_pid=os.getpid()
                        order.clear()
                        with mock.patch.object(deploy, "scan_running_streamers", return_value=[]), \
                             mock.patch.object(deploy, "launchagent_status", return_value={}), \
                             mock.patch.object(wizard, "_ask_choice", return_value="stop_all"), \
                             mock.patch.object(deploy, "stop_conflicting_streamers", side_effect=lambda *a, **kw: (order.append(("stop_all", kw.get("exclude_pid"))), [])[1]):
                            res_stop = wizard.wizard_deploy(skip_lan_probe=True, before_deploy=lambda: order.append("before"))
                        self.assertEqual(order, ["before", ("stop_all", os.getpid())])
                        self.assertTrue(res_stop.get("stopped_all"))

                        # 2e. wizard_deploy -> daemon
                        order.clear()
                        choices = iter(["next", "preset", "afterglow", "lowtide", "daemon"])
                        with mock.patch.object(deploy, "scan_running_streamers", return_value=[]), \
                             mock.patch.object(deploy, "launchagent_status", return_value={}), \
                             mock.patch.object(wizard, "_ask_choice", side_effect=lambda *a, **kw: next(choices)), \
                             mock.patch.object(wizard, "_ask_bool", return_value=True), \
                             mock.patch.object(deploy, "deploy_background_daemon", side_effect=lambda *a, **kw: (order.append(("deploy_w", kw.get("exclude_pid"))), (True, "ok", 999))[1]):
                            res_d = wizard.wizard_deploy(skip_lan_probe=True, before_deploy=lambda: order.append("before"))
                        self.assertEqual(order, ["before", ("deploy_w", os.getpid())])
                        self.assertEqual(res_d.get("deployed"), "daemon")
                finally:
                    if saved_cdir is None:
                        os.environ.pop("LIFX_CONFIG_DIR", None)
                    else:
                        os.environ["LIFX_CONFIG_DIR"] = saved_cdir
            finally:
                eng.stop()
                tui_ctrl.close_live_lock()


class TestSprint03CLIIntegrity(unittest.TestCase):
    """Group B: playlist add-cue preservation, boolean negation, identifiers & corrupt JSON recovery."""

    def test_cli01_and_cli02_add_cue_modifier_preservation_and_boolean_negation(self):
        if consume_pre_run(self):
            return
        with tempfile.TemporaryDirectory() as td:
            _copy_seed_configs(td)
            env = os.environ.copy()
            env["LIFX_CONFIG_DIR"] = td
            env["LIFX_LOOPBACK_ONLY"] = "1"

            # Create base playlist then add velvet_hearth preserving ALL saved modifiers + variant
            inproc_env = {"LIFX_CONFIG_DIR": td, "LIFX_LOOPBACK_ONLY": "1"}
            rc, out, err = _run_cli_inproc(["playlist", "create", "test_pl", "solstice:hearth@30:5"], inproc_env)
            self.assertEqual(rc, 0, msg=f"{out}\n{err}")

            rc, out, err = _run_cli_inproc(
                ["playlist", "add-cue", "test_pl", "--preset", "velvet_hearth", "--duration", "90", "--transition", "8"],
                inproc_env,
            )
            self.assertEqual(rc, 0, msg=f"{out}\n{err}")

            # Override ONLY brightness on velvet_hearth
            rc, out, err = _run_cli_inproc(
                ["playlist", "add-cue", "test_pl", "--preset", "velvet_hearth", "--brightness", "0.9"],
                inproc_env,
            )
            self.assertEqual(rc, 0, msg=f"{out}\n{err}")

            # Negate flip_vertical on rose_aurora (saved flip_vertical=True -> False) while preserving hue/kelvin
            rc, out, err = _run_cli_inproc(
                ["playlist", "add-cue", "test_pl", "--preset", "rose_aurora", "--no-flip-vertical"],
                inproc_env,
            )
            self.assertEqual(rc, 0, msg=f"{out}\n{err}")

            pls = fx_registry.load_playlists(config_dir=td)
            cues = pls["test_pl"]["cues"]
            self.assertEqual(len(cues), 4)

            c_vh = cues[1]
            self.assertEqual(c_vh["variant"], "ember_lounge")
            self.assertAlmostEqual(c_vh["modifiers"]["brightness"], 0.72, places=3)
            self.assertAlmostEqual(c_vh["modifiers"]["speed"], 0.7, places=3)
            self.assertAlmostEqual(c_vh["modifiers"]["hue_shift"], -4.0, places=1)
            self.assertAlmostEqual(c_vh["modifiers"]["sat_scale"], 1.05, places=3)
            self.assertAlmostEqual(c_vh["modifiers"]["kelvin_offset"], -150.0, places=1)

            c_vh_ovr = cues[2]
            self.assertAlmostEqual(c_vh_ovr["modifiers"]["brightness"], 0.9, places=3)
            self.assertAlmostEqual(c_vh_ovr["modifiers"]["speed"], 0.7, places=3)
            self.assertAlmostEqual(c_vh_ovr["modifiers"]["hue_shift"], -4.0, places=1)
            self.assertAlmostEqual(c_vh_ovr["modifiers"]["kelvin_offset"], -150.0, places=1)

            c_ra = cues[3]
            self.assertIs(c_ra["modifiers"]["flip_vertical"], False)
            self.assertAlmostEqual(c_ra["modifiers"]["hue_shift"], 62.0, places=1)
            self.assertAlmostEqual(c_ra["modifiers"]["kelvin_offset"], -600.0, places=1)

            # Verify --no-flip-vertical / --no-mirror-horizontal across deploy daemon, deploy launchagent,
            # play, preset save, and mutually-exclusive conflict rejection concurrently
            batch = _run_cli_batch([
                ("daemon", ["deploy", "daemon", "rose_aurora", "--no-flip-vertical", "--dry-run"], env),
                ("agent", ["deploy", "launchagent", "rose_aurora", "--no-flip-vertical", "--dry-run"], env),
                ("play", ["play", "rose_aurora", "--no-flip-vertical", "--no-mirror-horizontal", "--dry-run", "--dry-seconds", "1"], env),
                ("save", ["preset", "save", "clean_neg_fx", "--base", "solstice", "--no-flip-vertical", "--no-mirror-horizontal"], env),
                ("conflict", ["play", "rose_aurora", "--flip-vertical", "--no-flip-vertical", "--dry-run"], env),
            ])
            self.assertEqual(batch["daemon"][0], 0, msg=batch["daemon"][2])
            self.assertIn('"flip_vertical":false', batch["daemon"][1])
            self.assertIn('"hue_shift":62.0', batch["daemon"][1])

            self.assertEqual(batch["agent"][0], 0, msg=batch["agent"][2])
            self.assertIn('"flip_vertical":false', batch["agent"][1])

            self.assertEqual(batch["play"][0], 0, msg=batch["play"][2])
            self.assertEqual(batch["save"][0], 0, msg=batch["save"][2])
            saved_p = fx_registry.load_custom_presets(config_dir=td)["clean_neg_fx"]
            self.assertIs(saved_p["modifiers"]["flip_vertical"], False)
            self.assertIs(saved_p["modifiers"]["mirror_horizontal"], False)

            self.assertNotEqual(batch["conflict"][0], 0)
            self.assertNotIn("Traceback", batch["conflict"][2])

    def test_cli03_identifier_validation_and_legacy_read_compat(self):
        if consume_pre_run(self):
            return
        bad_names = ["", "   ", "2", "123", "playlist:foo", "preset:bar", "bad:name", "bad@60", "a/b", "a\\b", "..", "-flag"]
        with tempfile.TemporaryDirectory() as td:
            _copy_seed_configs(td)
            for bad in bad_names:
                with self.assertRaises(ValueError, msg=f"Preset accepted bad name {bad!r}"):
                    fx_registry.save_custom_preset(bad, "solstice", "hearth", fx_registry.ModifierSpec(), config_dir=td)
                with self.assertRaises(ValueError, msg=f"Playlist accepted bad name {bad!r}"):
                    fx_registry.save_playlist(bad, "desc", [{"preset": "solstice"}], config_dir=td)

            env = os.environ.copy()
            env["LIFX_CONFIG_DIR"] = td
            env["LIFX_LOOPBACK_ONLY"] = "1"

            # CLI rejects invalid names cleanly + reads/plays legacy "2" concurrently
            batch = _run_cli_batch([
                ("bad1", ["preset", "save", "2", "--base", "solstice"], env),
                ("bad2", ["preset", "save", "bad@name", "--base", "solstice"], env),
                ("bad3", ["playlist", "create", "playlist:bad", "solstice@30:5"], env),
                ("bad4", ["playlist", "create", "a/b", "solstice@30:5"], env),
                ("show2", ["preset", "show", "2"], env),
                ("play2", ["play", "2", "--dry-run", "--dry-seconds", "1"], env),
            ])
            for k in ("bad1", "bad2", "bad3", "bad4"):
                rc, _out, err = batch[k]
                self.assertNotEqual(rc, 0, msg=f"CLI accepted invalid identifier: {k}")
                self.assertNotIn("Traceback", err)
                self.assertIn("Error:", err)

            # Pre-existing legacy numeric preset "2" remains readable, resolvable, playable, and deletable
            customs = fx_registry.load_custom_presets(config_dir=td)
            self.assertIn("2", customs)
            base, _var, mods, _meta = fx_registry.resolve_preset("2", config_dir=td)
            self.assertEqual(base, "zen_tide")
            self.assertAlmostEqual(mods.brightness, 2.0, places=2)

            self.assertEqual(batch["show2"][0], 0, msg=batch["show2"][2])
            self.assertIn("zen_tide", batch["show2"][1])
            self.assertEqual(batch["play2"][0], 0, msg=batch["play2"][2])

            rc_del, _out_del, err_del = _run_cli_inproc(["preset", "delete", "2"], {"LIFX_CONFIG_DIR": td, "LIFX_LOOPBACK_ONLY": "1"})
            self.assertEqual(rc_del, 0, msg=err_del)
            self.assertNotIn("2", fx_registry.load_custom_presets(config_dir=td))

    def test_cli04_corrupt_and_partial_json_recovery_and_path_precedence(self):
        if consume_pre_run(self):
            return
        # 1. Config path precedence: explicit config_dir -> LIFX_CONFIG_DIR -> module globals
        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            mp_path = os.path.join(td1, "monkey_presets.json")
            saved_env = os.environ.get("LIFX_CONFIG_DIR")
            try:
                os.environ.pop("LIFX_CONFIG_DIR", None)
                with mock.patch.object(fx_registry, "CUSTOM_PRESETS_PATH", mp_path):
                    self.assertEqual(fx_registry.get_custom_presets_path(), mp_path)
                    os.environ["LIFX_CONFIG_DIR"] = td2
                    self.assertEqual(fx_registry.get_custom_presets_path(), os.path.join(os.path.abspath(td2), "custom_presets.json"))
                    self.assertEqual(fx_registry.get_custom_presets_path(config_dir=td1), os.path.join(os.path.abspath(td1), "custom_presets.json"))
            finally:
                if saved_env is None:
                    os.environ.pop("LIFX_CONFIG_DIR", None)
                else:
                    os.environ["LIFX_CONFIG_DIR"] = saved_env

        # 2. All 3 corruption shapes: syntax-corrupt, broken root schema, partial entry corruption
        corrupt_cases = [
            ("syntax_corrupt", "{broken json"),
            ("root_schema_broken", json.dumps({"version": 1, "presets": ["not_a_dict"]})),
            (
                "partial_entry_corrupt",
                json.dumps({
                    "version": 1,
                    "presets": {
                        "good_fx": {"base": "solstice", "variant": "hearth", "modifiers": {"brightness": 0.8}},
                        "broken_item": "not-a-dict",
                    },
                }),
            ),
        ]
        with tempfile.TemporaryDirectory() as td_root:
            cli_specs = []
            case_files = []
            for label, raw_text in corrupt_cases:
                td = os.path.join(td_root, label)
                os.makedirs(td, exist_ok=True)
                p_file = os.path.join(td, "custom_presets.json")
                with open(p_file, "w", encoding="utf-8") as fh:
                    fh.write(raw_text)
                before_bytes = _read_bytes(p_file)
                case_files.append((label, p_file, before_bytes))

                # strict=False warns and never clobbers; partial preserves good_fx
                warns = []
                err_buf = io.StringIO()
                with redirect_stderr(err_buf):
                    loaded = fx_registry.load_custom_presets(strict=False, config_dir=td, warnings_out=warns)
                self.assertTrue(warns, f"{label} produced no warning")
                if label == "partial_entry_corrupt":
                    self.assertIn("good_fx", loaded)
                    self.assertNotIn("broken_item", loaded)
                else:
                    self.assertEqual(loaded, {})
                self.assertEqual(_read_bytes(p_file), before_bytes)

                # strict=True mutators refuse to overwrite
                with self.assertRaises(fx_registry.ConfigLoadError, msg=f"{label} allowed save"):
                    fx_registry.save_custom_preset("new_valid", "solstice", "hearth", fx_registry.ModifierSpec(), config_dir=td)
                with self.assertRaises(fx_registry.ConfigLoadError, msg=f"{label} allowed delete"):
                    fx_registry.delete_custom_preset("good_fx", config_dir=td)
                self.assertEqual(_read_bytes(p_file), before_bytes)

                c_env = os.environ.copy()
                c_env["LIFX_CONFIG_DIR"] = td
                c_env["LIFX_LOOPBACK_ONLY"] = "1"
                cli_specs.append((f"{label}:list", ["list"], c_env))
                cli_specs.append((f"{label}:save", ["preset", "save", "safe_name", "--base", "solstice"], c_env))

            cb = _run_cli_batch(cli_specs)
            for label, p_file, before_bytes in case_files:
                rc_l, out_l, err_l = cb[f"{label}:list"]
                self.assertEqual(rc_l, 0, msg=err_l)
                self.assertIn("solstice", out_l)
                self.assertIn("WARN", err_l)

                rc_s, _out_s, err_s = cb[f"{label}:save"]
                self.assertNotEqual(rc_s, 0)
                self.assertNotIn("Traceback", err_s)
                self.assertEqual(_read_bytes(p_file), before_bytes)

        # Also check playlists.json partial corruption under strict=True vs strict=False
        with tempfile.TemporaryDirectory() as td:
            pl_file = os.path.join(td, "playlists.json")
            raw_pl = json.dumps({
                "version": 1,
                "playlists": {
                    "good_pl": {"description": "ok", "loop": True, "cues": [{"preset": "solstice"}]},
                    "bad_pl": {"cues": "not_a_list"},
                },
            })
            with open(pl_file, "w", encoding="utf-8") as fh:
                fh.write(raw_pl)
            before_pl = _read_bytes(pl_file)
            warns = []
            with redirect_stderr(io.StringIO()):
                loaded_pl = fx_registry.load_playlists(strict=False, config_dir=td, warnings_out=warns)
            self.assertIn("good_pl", loaded_pl)
            self.assertNotIn("bad_pl", loaded_pl)
            self.assertTrue(warns)
            with self.assertRaises(fx_registry.ConfigLoadError):
                fx_registry.save_playlist("other_pl", "desc", [{"preset": "solstice"}], config_dir=td)
            self.assertEqual(_read_bytes(pl_file), before_pl)


class TestSprint03DaemonIPC(unittest.TestCase):
    """Group C & D: Unix IPC guards, long-path binding, hot control, smoothness & zero-dep AST."""

    def test_ipc03_collision_guard_stale_cleanup_and_inode_safe_unlink(self):
        if consume_pre_run(self):
            return
        with tempfile.TemporaryDirectory() as td:
            sock_path = os.path.join(td, "test.sock")
            # 1. Pre-create a dead stale socket file -> replaced cleanly
            stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            stale.bind(sock_path)
            stale.close()
            self.assertTrue(os.path.exists(sock_path))

            eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_cfg())
            eng.load_preset("solstice", variant="hearth", transition_sec=0.0)
            srv1 = daemon_ipc.DaemonIPCServer(eng, sock_path=sock_path, runtime_dir=td)
            srv1.start()
            try:
                mode = stat.S_IMODE(os.stat(sock_path).st_mode)
                self.assertEqual(mode, 0o600)

                # 2. Second server on actively listening sock_path MUST fail WITHOUT unlinking active socket
                srv2 = daemon_ipc.DaemonIPCServer(eng, sock_path=sock_path, runtime_dir=td)
                with self.assertRaises(RuntimeError):
                    srv2.start()
                telem = daemon_ipc.query_daemon_telemetry(sock_path=sock_path)
                self.assertIsNotNone(telem)
                self.assertEqual(telem["preset"], "solstice")

                # 3. Inode-safe unlink: if sock_path is replaced with a different inode, srv1.stop() must NOT unlink it
                os.unlink(sock_path)
                with open(sock_path, "w", encoding="utf-8") as fh:
                    fh.write("replacement-inode")
                new_ino = os.stat(sock_path).st_ino
                srv1.stop()
                self.assertTrue(os.path.exists(sock_path))
                self.assertEqual(os.stat(sock_path).st_ino, new_ino)
            finally:
                srv1.stop()

    def test_ipc01_ipc02_long_path_live_control_smoothness_stalled_client_and_shutdown(self):
        with tempfile.TemporaryDirectory() as td, \
             MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx, \
             MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
            # Deeply nested >110-byte runtime dir proving macOS AF_UNIX 104-byte safety
            long_rt = os.path.join(td, "nested_runtime_" + ("x" * 95), "studio_rt")
            os.makedirs(long_rt, exist_ok=True)
            self.assertGreater(len(os.path.join(long_rt, "studio.sock").encode("utf-8")), 110)

            sock_path = deploy.resolve_ipc_socket_path(runtime_dir=long_rt)
            self.assertLessEqual(len(sock_path.encode("utf-8")), 98)

            cfg_dir = os.path.join(td, "cfg")
            _copy_seed_configs(cfg_dir)
            fx_registry.save_playlist(
                "test_show",
                "IPC test show",
                [
                    {"preset": "solstice", "variant": "hearth", "duration_sec": 60, "transition_sec": 1.0},
                    {"preset": "afterglow", "variant": "velvet", "duration_sec": 60, "transition_sec": 1.0},
                ],
                loop=True,
                config_dir=cfg_dir,
            )

            env = os.environ.copy()
            env["LIFX_RUNTIME_DIR"] = long_rt
            env["LIFX_CONFIG_DIR"] = cfg_dir
            env["LIFX_LOOPBACK_ONLY"] = "1"
            env["LIFX_DISCOVERY_TARGETS"] = f"127.0.0.1:{top_fx.port},127.0.0.1:{bot_fx.port}"
            env["LIFX_DISCOVERY_TIMEOUT"] = "0.15"

            # Offline ctl checks before daemon starts -> non-zero clean stderr (no traceback)
            inproc_env = {
                "LIFX_RUNTIME_DIR": long_rt,
                "LIFX_CONFIG_DIR": cfg_dir,
                "LIFX_LOOPBACK_ONLY": "1",
            }
            rc_off1, _o1, err_off1 = _run_cli_inproc(["ctl", "status"], inproc_env)
            rc_off2, _o2, err_off2 = _run_cli_inproc(["ctl", "pause"], inproc_env)
            self.assertNotEqual(rc_off1, 0)
            self.assertNotEqual(rc_off2, 0)
            self.assertNotIn("Traceback", err_off1)
            self.assertNotIn("Traceback", err_off2)

            # Launch real _daemon subprocess
            daemon_proc = subprocess.Popen(
                [PYTHON, "-u", os.path.join(ROOT_DIR, "cli/studio_cli.py"), "_daemon", "--mode", "preset", "--target", "solstice", "--variant", "hearth", "--fps", "20"],
                cwd=ROOT_DIR,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                # Record studio.pid & studio.state.json for clean teardown verification
                deploy._atomic_write_text(deploy.get_pid_file(long_rt), f"{daemon_proc.pid}\n")
                deploy._atomic_write_json(
                    deploy.get_state_file(long_rt),
                    {"pid": daemon_proc.pid, "running": True, "mode": "preset", "target": "solstice", "socket": sock_path},
                )

                telem = None
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    telem = daemon_ipc.query_daemon_telemetry(runtime_dir=long_rt, timeout=0.3)
                    if telem and telem.get("live_connected") and telem.get("packets_sent", 0) >= 6:
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(telem, "Daemon IPC did not come online")
                orig_pid = daemon_proc.pid
                self.assertEqual(telem["pid"], orig_pid)
                self.assertEqual(telem["connection_state"], "live")
                self.assertTrue(telem["live_connected"])
                self.assertEqual(telem["fixtures_count"], 2)
                self.assertGreater(telem["uptime_sec"], 0.0)
                self.assertEqual(stat.S_IMODE(os.stat(sock_path).st_mode), 0o600)

                # 1. Real subprocess `status --no-lan` surfaces live IPC telemetry
                rc_st, out_st, err_st = _run_cli(["status", "--no-lan"], env=env)
                self.assertEqual(rc_st, 0, msg=err_st)
                self.assertIn("Live IPC", out_st)
                self.assertIn("solstice", out_st)

                # 2. Hot-switch preset via real subprocess `ctl preset afterglow --variant lowtide --transition 1.5`
                # and verify continuous smooth 510 wire stream (no restart pop, max_gap < 0.25s)
                t_switch = time.monotonic()
                rc_sw, out_sw, err_sw = _run_cli(
                    ["ctl", "preset", "afterglow", "--variant", "lowtide", "--transition", "1.5", "--json"],
                    env=env,
                )
                self.assertEqual(rc_sw, 0, msg=err_sw)
                sw_resp = json.loads(out_sw)
                self.assertEqual(sw_resp["telemetry"]["pid"], orig_pid)
                self.assertEqual(sw_resp["telemetry"]["preset"], "afterglow")
                self.assertEqual(sw_resp["telemetry"]["variant"], "lowtide")

                time.sleep(0.30)
                for fx in (top_fx, bot_fx):
                    frames = fx.frames_510(since_ts=t_switch)
                    self.assertGreaterEqual(len(frames), 6)
                    for i in range(1, len(frames)):
                        gap = frames[i]["ts"] - frames[i - 1]["ts"]
                        self.assertLess(gap, 0.25, f"Wire gap {gap:.3f}s during hot preset switch")
                        a = _lan_colors_to_hsbk(frames[i - 1]["parsed"]["colors"])
                        b = _lan_colors_to_hsbk(frames[i]["parsed"]["colors"])
                        dr, db = _frame_deltas(a, b)
                        self.assertLessEqual(dr, 0.08, f"Wire dRGB={dr:.4f} during hot switch")
                        self.assertLessEqual(db, 0.06, f"Wire dBri={db:.4f} during hot switch")

                # 3. `ctl tune` (including --flip-vertical / --no-flip-vertical) + `ctl reset` over real Unix IPC
                rc_t1, out_t1, err_t1 = _run_cli_inproc(
                    ["ctl", "tune", "--brightness", "0.8", "--speed", "1.5", "--flip-vertical", "--json"],
                    inproc_env,
                )
                self.assertEqual(rc_t1, 0, msg=err_t1)
                m1 = json.loads(out_t1)["telemetry"]["modifiers"]
                self.assertAlmostEqual(m1["brightness"], 0.8, places=2)
                self.assertAlmostEqual(m1["speed"], 1.5, places=2)
                self.assertIs(m1["flip_vertical"], True)

                rc_t2, out_t2, err_t2 = _run_cli_inproc(["ctl", "tune", "--no-flip-vertical", "--json"], inproc_env)
                self.assertEqual(rc_t2, 0, msg=err_t2)
                self.assertIs(json.loads(out_t2)["telemetry"]["modifiers"]["flip_vertical"], False)

                rc_rs, out_rs, err_rs = _run_cli_inproc(["ctl", "reset", "--json"], inproc_env)
                self.assertEqual(rc_rs, 0, msg=err_rs)
                self.assertAlmostEqual(json.loads(out_rs)["telemetry"]["modifiers"]["brightness"], 1.0, places=2)

                # 4. `ctl pause` freezes wire 510 frames -> `ctl resume`
                rc_pa, out_pa, err_pa = _run_cli_inproc(["ctl", "pause", "--json"], inproc_env)
                self.assertEqual(rc_pa, 0, msg=err_pa)
                self.assertIs(json.loads(out_pa)["telemetry"]["paused"], True)
                time.sleep(0.08)
                t_pause_mark = time.monotonic()
                for fx in (top_fx, bot_fx):
                    self.assertTrue(
                        fx.wait_for(lambda f: len(f.frames_510(since_ts=t_pause_mark)) >= 3, timeout=1.5),
                        "Expected >= 3 paused wire 510 frames",
                    )
                    pframes = fx.frames_510(since_ts=t_pause_mark)
                    self.assertGreaterEqual(len(pframes), 3)
                    ref_c = _lan_colors_to_hsbk(pframes[0]["parsed"]["colors"])
                    for pf in pframes[1:]:
                        dr, _db = _frame_deltas(ref_c, _lan_colors_to_hsbk(pf["parsed"]["colors"]))
                        self.assertLessEqual(dr, 1e-4, f"Wire frames drifted while paused: dRGB={dr}")

                rc_re, out_re, err_re = _run_cli_inproc(["ctl", "resume", "--json"], inproc_env)
                self.assertEqual(rc_re, 0, msg=err_re)
                self.assertIs(json.loads(out_re)["telemetry"]["paused"], False)

                # 5. `ctl playlist` + `next-cue` + `prev-cue`
                rc_pl, out_pl, err_pl = _run_cli_inproc(["ctl", "playlist", "test_show", "--json"], inproc_env)
                self.assertEqual(rc_pl, 0, msg=err_pl)
                t_pl = json.loads(out_pl)["telemetry"]
                self.assertEqual(t_pl["playlist"], "test_show")
                self.assertEqual(t_pl["cue_index"], 0)
                self.assertEqual(t_pl["cue_total"], 2)
                self.assertGreater(t_pl["cue_remaining_sec"], 0.0)

                rc_nx, out_nx, err_nx = _run_cli_inproc(["ctl", "next-cue", "--json"], inproc_env)
                self.assertEqual(rc_nx, 0, msg=err_nx)
                self.assertEqual(json.loads(out_nx)["telemetry"]["cue_index"], 1)

                rc_pv, out_pv, err_pv = _run_cli_inproc(["ctl", "prev-cue", "--json"], inproc_env)
                self.assertEqual(rc_pv, 0, msg=err_pv)
                self.assertEqual(json.loads(out_pv)["telemetry"]["cue_index"], 0)

                # 6. Stalled half-open client + oversized payload + malformed JSON + unknown cmd + bad ctl preset
                t_stress = time.monotonic()
                stalled = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                stalled.settimeout(1.0)
                try:
                    stalled.connect(sock_path)
                    # While `stalled` is held open without sending newline, concurrent IPC + 20Hz loop stay smooth
                    concurrent_telem = daemon_ipc.query_daemon_telemetry(runtime_dir=long_rt, timeout=0.5)
                    self.assertIsNotNone(concurrent_telem)
                    self.assertEqual(concurrent_telem["pid"], orig_pid)

                    # Oversized payload (> 64 KiB)
                    big = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    big.settimeout(1.0)
                    try:
                        big.connect(sock_path)
                        try:
                            big.sendall(b"A" * 70000)
                        except OSError:
                            pass
                        big_resp = json.loads(big.recv(4096).decode("utf-8").splitlines()[0])
                        self.assertFalse(big_resp["ok"])
                    finally:
                        big.close()

                    # Malformed JSON over raw Unix socket
                    bad = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    bad.settimeout(1.0)
                    try:
                        bad.connect(sock_path)
                        bad.sendall(b"{not_json\n")
                        bad_resp = json.loads(bad.recv(4096).decode("utf-8").splitlines()[0])
                        self.assertFalse(bad_resp["ok"])
                    finally:
                        bad.close()

                    # Non-finite NaN/Infinity & strict JSON type rejection over raw Unix IPC
                    raw_bad_payloads = (
                        b'{"cmd":"modifiers","modifiers":{"brightness":NaN}}\n',
                        b'{"cmd":"modifiers","modifiers":{"speed":Infinity}}\n',
                        b'{"cmd":"modifiers","modifiers":{"hue_shift":-Infinity}}\n',
                        b'{"cmd":"preset","preset":"solstice","transition_sec":NaN}\n',
                        b'{"cmd":"preset","preset":"solstice","transition_sec":Infinity}\n',
                        b'{"cmd":"modifiers","modifiers":{"flip_vertical":"false"}}\n',
                        b'{"cmd":"modifiers","modifiers":{"brightness":true}}\n',
                        b'{"cmd":"playlist","playlist":"test_show","loop":"true"}\n',
                    )
                    for raw_msg in raw_bad_payloads:
                        cli_s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                        cli_s.settimeout(1.0)
                        try:
                            cli_s.connect(sock_path)
                            cli_s.sendall(raw_msg)
                            raw_resp = json.loads(cli_s.recv(4096).decode("utf-8").splitlines()[0])
                            self.assertFalse(raw_resp["ok"], f"Unexpected ok=True for {raw_msg!r}: {raw_resp}")
                        finally:
                            cli_s.close()

                    # Unknown command & bad ctl preset (all pure IPC over AF_UNIX — zero GIL starvation)
                    unk_resp = daemon_ipc.send_daemon_command({"cmd": "bogus_cmd"}, runtime_dir=long_rt)
                    self.assertFalse(unk_resp["ok"])

                    bad_pre_resp = daemon_ipc.send_daemon_command({"cmd": "preset", "preset": "nonexistent_fx"}, runtime_dir=long_rt)
                    self.assertFalse(bad_pre_resp["ok"])

                    # Keep half-open stalled client open across several 20Hz ticks & verify live 510 survives abuse
                    t_post_abuse = time.monotonic()
                    for fx in (top_fx, bot_fx):
                        self.assertTrue(
                            fx.wait_for(lambda f: len(f.frames_510(since_ts=t_post_abuse)) >= 4, timeout=1.5),
                            "Live 20Hz 510 stream stopped after IPC/NaN abuse",
                        )
                finally:
                    stalled.close()

                # Verify 20Hz wire stream never stalled or died during NaN/type/IPC abuse & PID stayed identical
                self.assertIsNone(daemon_proc.poll(), "Live daemon crashed during IPC/NaN abuse")
                after_telem = daemon_ipc.query_daemon_telemetry(runtime_dir=long_rt, timeout=0.5)
                self.assertEqual(after_telem["pid"], orig_pid)
                self.assertIs(after_telem["modifiers"]["flip_vertical"], False)
                for mf in ("brightness", "speed", "hue_shift", "sat_scale", "kelvin_offset"):
                    self.assertTrue(math.isfinite(after_telem["modifiers"][mf]))
                for fx in (top_fx, bot_fx):
                    pframes = fx.frames_510(since_ts=t_post_abuse)
                    self.assertGreaterEqual(len(pframes), 3, "Live 20Hz 510 stream stopped after IPC/NaN abuse")
                    sframes = fx.frames_510(since_ts=t_stress)
                    self.assertGreaterEqual(len(sframes), 4)
                    for i in range(1, len(sframes)):
                        self.assertLess(sframes[i]["ts"] - sframes[i - 1]["ts"], 0.22)

                # CLI rejection of NaN/Inf/invalid bounds & nonexistent preset (run outside t_stress window
                # so in-process argparse/JSON work does not starve MockLifxFixture receiver threads)
                for bad_argv in (
                    ["ctl", "tune", "--brightness", "nan"],
                    ["ctl", "tune", "--speed", "inf"],
                    ["ctl", "preset", "afterglow", "--transition", "nan"],
                    ["ctl", "preset", "afterglow", "--transition", "-1"],
                    ["ctl", "preset", "nonexistent_fx"],
                    ["play", "solstice", "--brightness", "nan", "--dry-run"],
                    ["preset", "save", "nan_test_fx", "--base", "solstice", "--brightness", "nan"],
                    ["playlist", "add-cue", "test_show", "--preset", "solstice", "--duration", "0"],
                ):
                    rc_nf, _onf, err_nf = _run_cli_inproc(bad_argv, inproc_env)
                    self.assertNotEqual(rc_nf, 0, f"Expected non-zero for {bad_argv}")
                    self.assertNotIn("Traceback", err_nf, f"Traceback on {bad_argv}: {err_nf}")
                self.assertNotIn("nan_test_fx", fx_registry.load_custom_presets(config_dir=cfg_dir))

                # Direct ModifierSpec validation rejects non-finite floats and wrong types
                for bad_spec in (
                    lambda: fx_registry.ModifierSpec(brightness=float("nan")).clamped(),
                    lambda: fx_registry.ModifierSpec.from_dict({"flip_vertical": "false"}),
                    lambda: fx_registry.ModifierSpec.from_dict({"brightness": True}),
                    lambda: fx_registry.ModifierSpec.from_dict({"speed": float("inf")}),
                ):
                    with self.assertRaises(ValueError):
                        bad_spec()

                # Confirm daemon STILL streams uninterrupted after CLI NaN/bad-preset invocations
                t_after_cli = time.monotonic()
                for fx in (top_fx, bot_fx):
                    self.assertTrue(
                        fx.wait_for(lambda f: len(f.frames_510(since_ts=t_after_cli)) >= 2, timeout=1.5),
                        "Live 20Hz 510 stream stopped after CLI NaN abuse",
                    )

                # 7. Clean SIGTERM shutdown removes socket/pointer/pid and updates studio.state.json
                daemon_proc.send_signal(signal.SIGTERM)
                out_d, err_d = daemon_proc.communicate(timeout=4.0)
                self.assertEqual(daemon_proc.returncode, 0, msg=f"Daemon exit={daemon_proc.returncode}: {out_d}\n{err_d}")
                self.assertFalse(os.path.exists(sock_path), "Daemon left Unix socket behind after SIGTERM")
                self.assertFalse(os.path.exists(deploy.get_sock_pointer_file(long_rt)))
                self.assertFalse(os.path.exists(deploy.get_pid_file(long_rt)))
                st_end = deploy.read_daemon_state(runtime_dir=long_rt)
                self.assertFalse(st_end["alive"])
                self.assertIsNone(st_end["pid"])

                # `status --no-lan` falls back gracefully when daemon stopped
                rc_fb, out_fb, err_fb = _run_cli_inproc(["status", "--no-lan"], inproc_env)
                self.assertEqual(rc_fb, 0, msg=err_fb)
                self.assertIn("stopped", out_fb)
            finally:
                if daemon_proc.poll() is None:
                    daemon_proc.kill()
                    daemon_proc.wait(timeout=3.0)
                if daemon_proc.stdout:
                    daemon_proc.stdout.close()
                if daemon_proc.stderr:
                    daemon_proc.stderr.close()
                if os.path.lexists(sock_path):
                    try:
                        os.unlink(sock_path)
                    except OSError:
                        pass

    def test_safe01_daemon_ipc_zero_third_party_ast(self):
        if consume_pre_run(self):
            return
        for rel in ("lib/daemon_ipc.py", "cli/deploy.py", "cli/studio_cli.py", "lib/fx_registry.py", "tests/test_sprint03_ownership_ipc.py"):
            full = os.path.join(ROOT_DIR, rel)
            with open(full, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=full)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertNotEqual(alias.name.split(".")[0], "lifxlan")
                elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    self.assertNotEqual(node.module.split(".")[0], "lifxlan")


if __name__ == "__main__":
    unittest.main()
