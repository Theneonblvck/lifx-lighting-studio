"""
Sprint 01 Verification Suite — Group A (Config), Group B (Consolidation/Zero-Dep),
Group C (Resilient Non-Blocking Loopback Transport), and Group E (Safety Isolation).

All network tests run strictly on loopback (127.0.0.1:<ephemeral_port>) with
loopback_only=True / LIFX_LOOPBACK_ONLY=1 and zero real-LAN egress.
"""

import ast
import errno
import io
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from contextlib import redirect_stderr, redirect_stdout

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from lib import fx_registry, lan_engine
from effects import solstice, studio as effects_studio
from cli import studio_cli
from tests.mock_lifx import MockLifxFixture, assert_valid_lifx_header
from tests._parallel import consume_pre_run, pre_run_module


PYTHON = "/usr/bin/python3"


def _loopback_transport(targets, **kwargs) -> lan_engine.TransportConfig:
    return lan_engine.TransportConfig(
        unicast_targets=targets,
        loopback_only=True,
        discovery_timeout=kwargs.pop("discovery_timeout", 0.25),
        retry_interval=kwargs.pop("retry_interval", 0.15),
        refresh_interval=kwargs.pop("refresh_interval", 30.0),
        reconnect_error_threshold=kwargs.pop("reconnect_error_threshold", 5),
        **kwargs,
    )


_MOD_PREFIX = "tests.test_sprint01_config_transport."
_MODULE_PARALLEL_TARGETS = (
    "TestSprint01ResilientLoopbackTransport.test_net09_immediate_oserror_and_os_eperm_reconnect_and_safe_teardown",
    "TestSprint01ResilientLoopbackTransport.test_net05_truthful_wait_live_and_reconnect_logging",
    "TestSprint01ResilientLoopbackTransport.test_net08_virtual_purge_auto_join_dhcp_move_and_empty_refresh",
    "TestSprint01ResilientLoopbackTransport.test_net04_delayed_boot_auto_attach_wire_packets_and_settle",
    "TestSprint01ResilientLoopbackTransport.test_net03_nonblocking_offline_start_and_set_live_mode_false",
    "TestSprint01ResilientLoopbackTransport.test_net02_multi_fixture_discovery_port_tracking_and_cli_status",
    "TestSprint01ConfigAndConsolidation.test_arch04_isolated_python39_imports_and_standalone_cli",
    "TestSprint01ConfigAndConsolidation.test_arch02_solstice_backward_compat_and_arch03_studio_validation",
    "TestSprint01ConfigAndConsolidation.test_cfg02_dynamic_config_propagation_and_label_precedence",
    "TestSprint01ResilientLoopbackTransport.test_net10_fast_shutdown_under_long_timeouts_no_resource_warnings",
)
def setUpModule():
    pre_run_module(__name__, [_MOD_PREFIX + s for s in _MODULE_PARALLEL_TARGETS], max_workers=4)


class TestSprint01ConfigAndConsolidation(unittest.TestCase):
    """Groups A & B: Single-source devices.yaml, de-duplication, and Python 3.9 zero-dep."""

    def test_cfg01_default_devices_yaml_and_quote_aware_comments(self):
        self.assertNotIn("yaml", sys.modules)
        devs = lan_engine.load_device_config(lan_engine.DEFAULT_DEVICES_CONFIG_PATH)
        self.assertEqual(len(devs), 2)
        by_ser = {d["serial"]: d for d in devs}
        self.assertEqual(by_ser["d073d5780708"]["role"], "top")
        self.assertEqual(by_ser["d073d5780708"]["ip"], "10.0.0.117")
        self.assertEqual(by_ser["d073d5780708"]["zones_count"], 24)
        self.assertEqual(by_ser["d073d5780708"]["label"], "LightLines #1 (T)")
        self.assertEqual(by_ser["d073d577e61e"]["role"], "bottom")
        self.assertEqual(by_ser["d073d577e61e"]["ip"], "10.0.0.179")
        self.assertEqual(by_ser["d073d577e61e"]["zones_count"], 24)
        self.assertEqual(by_ser["d073d577e61e"]["label"], "LightLines #2 (B)")

        # Quote-aware '#' preservation and trailing inline comment stripping
        sample_yaml = (
            "# top comment\n"
            "lights:\n"
            "  - label: \"LightLines #1 (T)\" # inline after double quotes\n"
            "    mac: \"AA:BB:CC:DD:EE:01\" # mac comment\n"
            "    ip: 127.0.0.1 # ip comment\n"
            "    zones: 16 # zones comment\n"
            "    position: top # role comment\n"
            "  - label: 'Tube #2 (B)' # inline after single quotes\n"
            "    mac: AA-BB-CC-DD-EE-02\n"
            "    ip: '127.0.0.1'\n"
            "    zones: 32\n"
            "    position: BOTTOM\n"
            "audio:\n"
            "  device: 5 # ignored section\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "devices.yaml")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(sample_yaml)
            parsed = lan_engine.load_device_config(p)
        self.assertEqual(len(parsed), 2)
        self.assertEqual(parsed[0]["label"], "LightLines #1 (T)")
        self.assertEqual(parsed[0]["serial"], "aabbccddee01")
        self.assertEqual(parsed[0]["zones_count"], 16)
        self.assertEqual(parsed[0]["role"], "top")
        self.assertEqual(parsed[1]["label"], "Tube #2 (B)")
        self.assertEqual(parsed[1]["serial"], "aabbccddee02")
        self.assertEqual(parsed[1]["zones_count"], 32)
        self.assertEqual(parsed[1]["role"], "bottom")

    def test_cfg02_dynamic_config_propagation_and_label_precedence(self):
        if consume_pre_run(self):
            return
        custom_yaml = (
            "lights:\n"
            "  - label: \"Custom Top #9\"\n"
            "    mac: \"D0-73-D5-77-E6-1E\"\n"
            "    ip: \"127.0.0.1\"\n"
            "    zones: 16\n"
            "    position: top\n"
            "  - label: 'Custom Bot #8'\n"
            "    mac: d073d5780708\n"
            "    ip: \"127.0.0.1\"\n"
            "    zones: 32\n"
            "    position: bottom\n"
        )
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "custom_devices.yaml")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(custom_yaml)

            # Virtual fixtures + OrchestratorEngine.__init__ dynamically pick up swapped roles/zones/labels
            vfx = lan_engine.get_virtual_fixtures(config_path=p)
            self.assertEqual([f["serial"] for f in vfx], ["d073d5780708", "d073d577e61e"])
            self.assertEqual(vfx[0]["role"], "bottom")
            self.assertEqual(vfx[0]["zones_count"], 32)
            self.assertEqual(vfx[0]["label"], "Custom Bot #8")
            self.assertEqual(vfx[1]["role"], "top")
            self.assertEqual(vfx[1]["zones_count"], 16)
            self.assertEqual(vfx[1]["label"], "Custom Top #9")

            cfg_engine = _loopback_transport([], devices_config_path=p)
            eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=cfg_engine)
            self.assertEqual([f["serial"] for f in eng.fixtures], ["d073d5780708", "d073d577e61e"])
            self.assertEqual(eng.fixtures[0]["zones_count"], 32)
            self.assertEqual(eng.fixtures[1]["zones_count"], 16)

            # Label precedence in discovery:
            # fx1 omits StateLabel -> retains config label "Custom Top #9"
            # fx2 sends empty StateLabel "" -> retains config label "Custom Bot #8"
            # fx3 unknown serial sends non-empty StateLabel -> uses StateLabel and role "peer"
            with MockLifxFixture("d073d577e61e", label="", zones_count=16, omit_label=True) as fx1, \
                 MockLifxFixture("d073d5780708", label="", zones_count=32, omit_label=False) as fx2, \
                 MockLifxFixture("112233445566", label="Live Peer Tube", zones_count=24) as fx3:
                tcfg = _loopback_transport(
                    [(fx1.ip, fx1.port), (fx2.ip, fx2.port), (fx3.ip, fx3.port)],
                    devices_config_path=p,
                    discovery_timeout=0.15,
                )
                found = lan_engine.discover_multizone_fixtures(transport=tcfg)
                by_ser = {d["serial"]: d for d in found}
                self.assertEqual(set(by_ser.keys()), {"d073d577e61e", "d073d5780708", "112233445566"})
                self.assertEqual(by_ser["d073d577e61e"]["label"], "Custom Top #9")
                self.assertEqual(by_ser["d073d577e61e"]["role"], "top")
                self.assertEqual(by_ser["d073d5780708"]["label"], "Custom Bot #8")
                self.assertEqual(by_ser["d073d5780708"]["role"], "bottom")
                self.assertEqual(by_ser["112233445566"]["label"], "Live Peer Tube")
                self.assertEqual(by_ser["112233445566"]["role"], "peer")

            # Also verify non-empty StateLabel overrides config label while role stays config-mapped
            with MockLifxFixture("d073d577e61e", label="Hardware Label Override", zones_count=16) as fx1:
                tcfg = _loopback_transport([(fx1.ip, fx1.port)], devices_config_path=p, discovery_timeout=0.15)
                found = lan_engine.discover_multizone_fixtures(transport=tcfg)
                self.assertEqual(len(found), 1)
                self.assertEqual(found[0]["label"], "Hardware Label Override")
                self.assertEqual(found[0]["role"], "top")

    def test_cfg03_partial_corrupt_and_missing_fallback(self):
        # Missing file -> DEFAULT_DEVICES
        missing = lan_engine.load_device_config("/nonexistent/path/devices.yaml")
        self.assertEqual(len(missing), len(lan_engine.DEFAULT_DEVICES))
        self.assertEqual(missing[0]["serial"], "d073d5780708")

        with tempfile.TemporaryDirectory() as td:
            # Empty file -> DEFAULT_DEVICES
            empty_p = os.path.join(td, "empty.yaml")
            with open(empty_p, "w", encoding="utf-8") as fh:
                fh.write("")
            self.assertEqual(len(lan_engine.load_device_config(empty_p)), len(lan_engine.DEFAULT_DEVICES))

            # Partially corrupt: 1 valid + 4 invalid entries -> preserves the 1 valid entry
            partial_p = os.path.join(td, "partial.yaml")
            with open(partial_p, "w", encoding="utf-8") as fh:
                fh.write(
                    "lights:\n"
                    "  - label: Bad MAC\n"
                    "    mac: zz:zz:zz\n"
                    "    ip: 127.0.0.1\n"
                    "    zones: 24\n"
                    "  - label: Zero Zones\n"
                    "    mac: aabbccddeeff\n"
                    "    ip: 127.0.0.1\n"
                    "    zones: 0\n"
                    "  - label: Bad Zones\n"
                    "    mac: aabbccddee11\n"
                    "    ip: 127.0.0.1\n"
                    "    zones: nope\n"
                    "  - label: Missing IP\n"
                    "    mac: aabbccddee22\n"
                    "    zones: 24\n"
                    "  - label: \"Survivor #1\"\n"
                    "    mac: 01:23:45:67:89:ab\n"
                    "    ip: 127.0.0.1\n"
                    "    zones: 20\n"
                    "    position: bottom\n"
                )
            devs = lan_engine.load_device_config(partial_p)
            self.assertEqual(len(devs), 1)
            self.assertEqual(devs[0]["serial"], "0123456789ab")
            self.assertEqual(devs[0]["label"], "Survivor #1")
            self.assertEqual(devs[0]["zones_count"], 20)

            # All invalid -> DEFAULT_DEVICES
            all_bad_p = os.path.join(td, "all_bad.yaml")
            with open(all_bad_p, "w", encoding="utf-8") as fh:
                fh.write("lights:\n  - label: Bad\n    mac: invalid\n    ip: not-an-ip\n")
            self.assertEqual(len(lan_engine.load_device_config(all_bad_p)), len(lan_engine.DEFAULT_DEVICES))

    def test_cfg04_and_arch01_no_duplicated_config_or_transport(self):
        def _top_level_defs(rel_path: str):
            full = os.path.join(ROOT_DIR, rel_path)
            with open(full, "r", encoding="utf-8") as fh:
                tree = ast.parse(fh.read(), filename=full)
            funcs = {n.name for n in tree.body if isinstance(n, ast.FunctionDef)}
            assigns = set()
            for n in tree.body:
                if isinstance(n, ast.Assign):
                    for t in n.targets:
                        if isinstance(t, ast.Name):
                            assigns.add(t.id)
                elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                    assigns.add(n.target.id)
            return funcs, assigns

        sol_funcs, sol_assigns = _top_level_defs("effects/solstice.py")
        forbidden_sol = {
            "encode_lifx_header",
            "encode_set_light_power",
            "encode_clear_multizone_effect",
            "encode_extended_color_zones_packets",
            "active_ipv4_interfaces",
            "discover_multizone_fixtures",
            "verify_live_readback",
            "clamp",
            "smootherstep",
            "det_hash",
            "shortest_hue_delta",
            "interp_hsbk",
            "sample_palette",
            "to_lan_hsbk",
        }
        self.assertEqual(sol_funcs & forbidden_sol, set())
        self.assertNotIn("FIXTURE_ROLES", sol_assigns)
        self.assertNotIn("FALLBACK_HINTS", sol_assigns)

        stu_funcs, stu_assigns = _top_level_defs("effects/studio.py")
        self.assertNotIn("PRESETS", stu_assigns)

        # fx_registry must not hardcode literal fixture IP strings or duplicate FIXTURE_ROLES/FALLBACK_HINTS
        fx_funcs, fx_assigns = _top_level_defs("lib/fx_registry.py")
        self.assertNotIn("FIXTURE_ROLES", fx_assigns)
        self.assertNotIn("FALLBACK_HINTS", fx_assigns)
        with open(os.path.join(ROOT_DIR, "lib/fx_registry.py"), "r", encoding="utf-8") as fh:
            fx_src = fh.read()
        self.assertNotIn("10.0.0.117", fx_src)
        self.assertNotIn("10.0.0.179", fx_src)

    def test_arch02_solstice_backward_compat_and_arch03_studio_validation(self):
        if consume_pre_run(self):
            return
        # Solstice backward compatibility
        comp = solstice.SolsticeCompositor(24, solstice.PALETTES["hearth"], role="bottom")
        f_float = comp.render_hsbk(1.0, dt=0.05)
        f_lan = comp.render_frame(1.05, dt=0.05)
        self.assertEqual(len(f_float), 24)
        self.assertEqual(len(f_lan), 24)
        self.assertIsInstance(f_lan[0][0], int)

        # studio.py --list & variant validation via effects_studio.main() (same parser/handlers, zero extra forks)
        orig_argv = list(sys.argv)
        try:
            buf_list = io.StringIO()
            sys.argv = ["effects/studio.py", "--list"]
            with redirect_stdout(buf_list):
                try:
                    effects_studio.main()
                except SystemExit as exc:
                    self.assertIn(exc.code, (None, 0))
            list_out = buf_list.getvalue()
            for key in fx_registry.BUILTIN_PRESETS:
                self.assertIn(key, list_out)

            for bad_argv in (
                ["effects/studio.py", "solstice", "--variant", "bogus", "--dry-run"],
                ["effects/studio.py", "bioluminescence", "--variant", "bogus", "--dry-run"],
            ):
                sys.argv = bad_argv
                bo, be = io.StringIO(), io.StringIO()
                with redirect_stdout(bo), redirect_stderr(be):
                    with self.assertRaises(SystemExit) as cm:
                        effects_studio.main()
                self.assertNotIn(cm.exception.code, (None, 0))
        finally:
            sys.argv = orig_argv

        # Verify --brightness and --speed propagate in effects/studio.py including solstice
        _title, _desc, _fade, factory = effects_studio.build_renderer_factory("solstice", variant="golden_hour")
        r_dim = factory(zone_count=24, role="bottom", fixture_index=0, brightness=0.4, speed=2.0)
        r_bright = factory(zone_count=24, role="bottom", fixture_index=0, brightness=1.5, speed=0.5)
        self.assertAlmostEqual(r_dim.comp.brightness_scale, 0.4, places=4)
        self.assertAlmostEqual(r_bright.comp.brightness_scale, 1.5, places=4)
        self.assertGreater(r_dim.comp.speed_scale, r_bright.comp.speed_scale)

        # Verify OrchestratorEngine does NOT double-apply brightness/speed
        eng = fx_registry.OrchestratorEngine(fps=20.0, live=False, transport=_loopback_transport([]))
        eng.load_preset("solstice", variant="hearth", modifiers=fx_registry.ModifierSpec(brightness=0.5, speed=2.0), transition_sec=0.0)
        rend = next(iter(eng.active_slot.renderers.values()))
        self.assertAlmostEqual(rend.comp.brightness_scale, 1.0, places=4)
        self.assertAlmostEqual(rend.comp.speed_scale, solstice.PALETTES["hearth"]["tempo"], places=4)

    def test_arch04_isolated_python39_imports_and_standalone_cli(self):
        if consume_pre_run(self):
            return
        cmd_import = [
            PYTHON,
            "-I",
            "-c",
            (
                "import sys; sys.path.insert(0, '.'); "
                "import lib.lan_engine, lib.fx_registry, cli.studio_cli, effects.studio, "
                "effects.solstice, effects.aurora_curtain, effects.bioluminescence, "
                "effects.monsoon_glass, effects.pendulum_loom, effects.stained_prism, effects.zen_tide"
            ),
        ]
        p_imp = subprocess.Popen(cmd_import, cwd=ROOT_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        p_sol = subprocess.Popen(
            [PYTHON, "-I", os.path.join(ROOT_DIR, "effects/solstice.py"), "hearth", "--dry-run"],
            cwd=ROOT_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        p_stu = subprocess.Popen(
            [PYTHON, "-I", os.path.join(ROOT_DIR, "effects/studio.py"), "--list"],
            cwd=ROOT_DIR,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        _, imp_err = p_imp.communicate(timeout=15)
        _, sol_err = p_sol.communicate(timeout=15)
        _, stu_err = p_stu.communicate(timeout=15)
        self.assertEqual(p_imp.returncode, 0, msg=imp_err)
        self.assertEqual(p_sol.returncode, 0, msg=sol_err)
        self.assertEqual(p_stu.returncode, 0, msg=stu_err)


class TestSprint01ResilientLoopbackTransport(unittest.TestCase):
    """Group C & E: Loopback safety, discovery, non-blocking refresh/readback, DHCP, OSError reconnect, teardown."""

    def test_net01_loopback_guard_and_permission_error_propagation(self):
        self.assertTrue(lan_engine.is_loopback_host("127.0.0.1"))
        self.assertTrue(lan_engine.is_loopback_host("127.0.1.5"))
        self.assertTrue(lan_engine.is_loopback_host("::1"))
        self.assertFalse(lan_engine.is_loopback_host("127.evil.com"))
        self.assertFalse(lan_engine.is_loopback_host("0.0.0.0"))
        self.assertFalse(lan_engine.is_loopback_host("10.0.0.117"))
        self.assertFalse(lan_engine.is_loopback_host("255.255.255.255"))

        # Setting only loopback_only=True auto-disables broadcast and fallback hints
        cfg_auto = lan_engine.TransportConfig(loopback_only=True)
        self.assertFalse(cfg_auto.allow_broadcast)
        self.assertFalse(cfg_auto.use_fallback_hints)

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            for bad_host in ("10.0.0.117", "255.255.255.255", "0.0.0.0", "127.evil.com"):
                with self.assertRaises(PermissionError):
                    lan_engine.safe_sendto(sock, b"test", (bad_host, 56700), cfg_auto)
        finally:
            sock.close()

        # Non-loopback unicast_targets raises LoopbackPolicyError (PermissionError subclass) in __post_init__
        with self.assertRaises(PermissionError) as ctx:
            lan_engine.TransportConfig(loopback_only=True, unicast_targets=[("10.0.0.117", 56700)])
        self.assertIsInstance(ctx.exception, lan_engine.LoopbackPolicyError)

        # Also rejected in discover_multizone_fixtures if mutated post-init (zero packets sent)
        bad_cfg = lan_engine.TransportConfig(loopback_only=True, unicast_targets=[("127.0.0.1", 56700)])
        bad_cfg.unicast_targets = [("10.0.0.117", 56700)]
        with self.assertRaises(PermissionError):
            lan_engine.discover_multizone_fixtures(transport=bad_cfg)

        # Env resolution works when transport=None
        old_env = {k: os.environ.get(k) for k in ("LIFX_LOOPBACK_ONLY", "LIFX_DISCOVERY_TARGETS")}
        try:
            os.environ["LIFX_LOOPBACK_ONLY"] = "1"
            os.environ["LIFX_DISCOVERY_TARGETS"] = "10.0.0.117:56700"
            with self.assertRaises(PermissionError):
                lan_engine.discover_multizone_fixtures()
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_net02_multi_fixture_discovery_port_tracking_and_cli_status(self):
        if consume_pre_run(self):
            return
        with MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx, \
             MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
            # Launch read-only status subprocess concurrently with in-process discovery + zone probe
            env = dict(os.environ)
            env["LIFX_LOOPBACK_ONLY"] = "1"
            env["LIFX_DISCOVERY_TARGETS"] = f"127.0.0.1:{top_fx.port},127.0.0.1:{bot_fx.port}"
            env["LIFX_DISCOVERY_TIMEOUT"] = "0.15"
            status_proc = subprocess.Popen(
                [PYTHON, os.path.join(ROOT_DIR, "cli/studio_cli.py"), "status"],
                cwd=ROOT_DIR,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                cfg = _loopback_transport([(top_fx.ip, top_fx.port), (bot_fx.ip, bot_fx.port)], discovery_timeout=0.15)
                found = lan_engine.discover_multizone_fixtures(transport=cfg)
                self.assertEqual(len(found), 2)
                self.assertEqual(found[0]["serial"], "d073d577e61e")
                self.assertEqual(found[0]["role"], "bottom")
                self.assertEqual(found[0]["port"], bot_fx.port)
                self.assertEqual(found[1]["serial"], "d073d5780708")
                self.assertEqual(found[1]["role"], "top")
                self.assertEqual(found[1]["port"], top_fx.port)

                zmap = studio_cli._probe_fixture_zones_live(found, transport=cfg)
                self.assertEqual(set(zmap.keys()), {"d073d577e61e", "d073d5780708"})
                self.assertEqual(len(zmap["d073d577e61e"]), 24)
                self.assertEqual(len(zmap["d073d5780708"]), 24)

                status_out, status_err = status_proc.communicate(timeout=10)
            finally:
                if status_proc.poll() is None:
                    status_proc.kill()
                    status_proc.wait(timeout=2.0)
                if status_proc.stdout:
                    status_proc.stdout.close()
                if status_proc.stderr:
                    status_proc.stderr.close()

            self.assertEqual(status_proc.returncode, 0, msg=status_err)
            self.assertIn("LAN Fixtures (2)", status_out)
            self.assertIn("d073d5780708", status_out)
            self.assertIn("d073d577e61e", status_out)
            self.assertNotIn("(readback unavailable)", status_out)

    def test_net03_nonblocking_offline_start_and_set_live_mode_false(self):
        if consume_pre_run(self):
            return
        # Run basic offline start + in-flight discovery cancellation race concurrently on disjoint ports
        race_errors = []

        def _check_inflight_race():
            s_tmp2 = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s_tmp2.bind(("127.0.0.1", 0))
            race_port = s_tmp2.getsockname()[1]
            s_tmp2.close()

            cfg_race = _loopback_transport([("127.0.0.1", race_port)], discovery_timeout=0.35, retry_interval=0.1)
            eng_race = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg_race)
            fx_race = None
            try:
                eng_race.start()
                time.sleep(0.05)
                fx_race = MockLifxFixture("d073d577e61e", label="Race Bot", zones_count=24, port=race_port).start()
                fx_race.wait_for(lambda fx: len(fx.packets(2)) >= 1, timeout=0.3)
                ok_off, _msg = eng_race.set_live_mode(False)
                t_disabled = time.monotonic()
                self.assertTrue(ok_off)
                self.assertEqual(eng_race.get_snapshot()["connection_state"], "preview")
                time.sleep(0.40)
                self.assertEqual(fx_race.packets(117, since_ts=t_disabled), [])
                self.assertEqual(fx_race.packets(508, since_ts=t_disabled), [])
                self.assertEqual(fx_race.packets(510, since_ts=t_disabled), [])
                self.assertEqual(fx_race.packets(117), [])
                self.assertEqual(fx_race.packets(508), [])
                self.assertEqual(fx_race.packets(510), [])
            except Exception as exc:
                race_errors.append(exc)
            finally:
                eng_race.stop()
                if fx_race:
                    fx_race.stop()

        race_th = threading.Thread(target=_check_inflight_race, daemon=True)
        race_th.start()

        s_tmp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s_tmp.bind(("127.0.0.1", 0))
        unused_port = s_tmp.getsockname()[1]
        s_tmp.close()

        cfg = _loopback_transport([("127.0.0.1", unused_port)], discovery_timeout=2.0, retry_interval=0.2)
        eng = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg)
        try:
            t0 = time.monotonic()
            eng.start()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.25, "OrchestratorEngine.start() blocked for discovery_timeout")
            snap = eng.get_snapshot()
            self.assertTrue(eng.live)
            self.assertTrue(snap["live"])
            self.assertFalse(snap["live_connected"])
            self.assertEqual(snap["connection_state"], "waiting")

            ok, _msg = eng.set_live_mode(False)
            self.assertTrue(ok)
            snap2 = eng.get_snapshot()
            self.assertFalse(snap2["live"])
            self.assertFalse(snap2["live_connected"])
            self.assertEqual(snap2["connection_state"], "preview")
            self.assertIsNone(eng._tx_sock)

            with MockLifxFixture("d073d577e61e", port=unused_port) as fx:
                time.sleep(0.25)
                snap3 = eng.get_snapshot()
                self.assertFalse(snap3["live"])
                self.assertFalse(snap3["live_connected"])
                self.assertEqual(snap3["connection_state"], "preview")
                self.assertEqual(len(fx.frames_510()), 0)
        finally:
            eng.stop()
            race_th.join(timeout=3.0)
        if race_errors:
            raise race_errors[0]

    def test_net04_delayed_boot_auto_attach_wire_packets_and_settle(self):
        if consume_pre_run(self):
            return
        # Reserve 2 ephemeral ports, release them, start engine offline, then bind fixtures 0.4s later
        ports = []
        for _ in range(2):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("127.0.0.1", 0))
            ports.append(s.getsockname()[1])
            s.close()

        cfg = _loopback_transport(
            [("127.0.0.1", ports[0]), ("127.0.0.1", ports[1])],
            discovery_timeout=0.15,
            retry_interval=0.08,
            refresh_interval=0.35,
        )
        eng = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg)
        top_fx = None
        bot_fx = None
        try:
            eng.start()
            self.assertTrue(eng.live)
            self.assertEqual(eng.get_snapshot()["connection_state"], "waiting")

            time.sleep(0.4)
            top_fx = MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24, port=ports[0])
            bot_fx = MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24, port=ports[1])
            top_fx.start()
            bot_fx.start()

            attached = top_fx.wait_for(lambda _: eng.get_snapshot()["live_connected"], timeout=2.0)
            self.assertTrue(attached, f"Engine failed to auto-attach: {eng.get_snapshot()}")
            self.assertEqual(eng.get_snapshot()["connection_state"], "live")

            # Wait for readback verification and streaming frames
            got_frames = top_fx.wait_for(
                lambda _: len(top_fx.frames_510()) >= 5 and len(bot_fx.frames_510()) >= 5 and eng.get_snapshot()["readback_verified"] == 2,
                timeout=2.5,
            )
            self.assertTrue(got_frames, f"Missing frames or readback: snap={eng.get_snapshot()}")

            for fx in (top_fx, bot_fx):
                p117 = fx.packets(117)
                p508 = fx.packets(508)
                p510 = fx.frames_510()
                p511 = fx.packets(511)
                self.assertGreaterEqual(len(p117), 1)
                self.assertGreaterEqual(len(p508), 1)
                self.assertGreaterEqual(len(p510), 5)
                self.assertGreaterEqual(len(p511), 1)

                # Validate LIFX header + payload invariants
                assert_valid_lifx_header(p117[0]["raw"], expected_type=117, expected_serial=fx.serial)
                self.assertEqual(len(p117[0]["raw"]), 42)
                self.assertEqual(p117[0]["parsed"]["level"], 65535)

                assert_valid_lifx_header(p508[0]["raw"], expected_type=508, expected_serial=fx.serial)
                self.assertEqual(len(p508[0]["raw"]), 95)
                self.assertEqual(p508[0]["parsed"]["effect_type"], 0)

                assert_valid_lifx_header(p510[-1]["raw"], expected_type=510, expected_serial=fx.serial)
                self.assertEqual(len(p510[-1]["raw"]), 700)
                self.assertGreater(p510[-1]["parsed"]["duration_ms"], 0)
                self.assertEqual(p510[-1]["parsed"]["apply"], 1)
                self.assertEqual(p510[-1]["parsed"]["index"], 0)
                self.assertEqual(p510[-1]["parsed"]["count"], 24)
                for h, s, b, k in p510[-1]["parsed"]["colors"]:
                    self.assertTrue(0 <= h <= 65535 and 0 <= s <= 65535 and 0 <= b <= 65535 and 1500 <= k <= 9000)

            eng.stop(settle_ms=1234)
            time.sleep(0.08)
            for fx in (top_fx, bot_fx):
                last_510 = fx.frames_510()[-1]
                self.assertEqual(last_510["parsed"]["duration_ms"], 1234)
        finally:
            eng.stop()
            if top_fx:
                top_fx.stop()
            if bot_fx:
                bot_fx.stop()

    def test_net05_truthful_wait_live_and_reconnect_logging(self):
        if consume_pre_run(self):
            return
        # Part A & Part B run concurrently on independent loopback ports
        errors = []

        def _part_b():
            try:
                class _FailSock:
                    def sendto(self, _data, _addr):
                        raise OSError("simulated route down")

                    def close(self):
                        pass

                with MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx2:
                    cfg2 = _loopback_transport(
                        [(bot_fx2.ip, bot_fx2.port)],
                        discovery_timeout=0.12,
                        retry_interval=0.08,
                        refresh_interval=30.0,
                        reconnect_error_threshold=3,
                    )
                    eng2 = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg2)
                    stop_ev = threading.Event()
                    buf = io.StringIO()

                    def _runner():
                        with redirect_stdout(buf):
                            studio_cli._run_foreground_engine(eng2, "test-rec", dry_run=False, dry_seconds=0.0, stop_event=stop_ev)

                    th = threading.Thread(target=_runner, daemon=True)
                    th.start()
                    try:
                        self.assertTrue(bot_fx2.wait_for(lambda _: eng2.get_snapshot()["live_connected"], timeout=2.0))
                        time.sleep(0.12)
                        with eng2._lock:
                            old_sock = eng2._tx_sock
                            eng2._tx_sock = _FailSock()
                        if old_sock is not None:
                            old_sock.close()
                        self.assertTrue(bot_fx2.wait_for(lambda _: eng2.get_snapshot()["reconnect_count"] >= 1, timeout=1.5))
                        self.assertTrue(bot_fx2.wait_for(lambda _: eng2.get_snapshot()["live_connected"], timeout=2.0))
                        time.sleep(0.12)
                    finally:
                        stop_ev.set()
                        th.join(timeout=3.0)

                    logs = buf.getvalue()
                    self.assertIn("[LIVE]", logs)
                    self.assertIn("[RECONNECT]", logs)
                    self.assertGreaterEqual(logs.count("[LIVE]"), 2, f"Expected [LIVE] before and after reconnect:\n{logs}")
            except Exception as exc:
                errors.append(exc)

        part_b_thread = threading.Thread(target=_part_b, daemon=True)
        part_b_thread.start()

        ports = []
        for _ in range(2):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("127.0.0.1", 0))
            ports.append(s.getsockname()[1])
            s.close()

        rt_tmp = tempfile.TemporaryDirectory()
        env = dict(os.environ)
        env["LIFX_RUNTIME_DIR"] = rt_tmp.name
        env["LIFX_LOOPBACK_ONLY"] = "1"
        env["LIFX_DISCOVERY_TARGETS"] = f"127.0.0.1:{ports[0]},127.0.0.1:{ports[1]}"
        env["LIFX_DISCOVERY_TIMEOUT"] = "0.12"
        env["LIFX_RETRY_INTERVAL"] = "0.08"
        env["LIFX_REFRESH_INTERVAL"] = "0.35"

        proc = subprocess.Popen(
            [
                PYTHON,
                "-u",
                os.path.join(ROOT_DIR, "cli/studio_cli.py"),
                "_daemon",
                "--mode",
                "preset",
                "--target",
                "solstice",
                "--variant",
                "hearth",
                "--fps",
                "20",
            ],
            cwd=ROOT_DIR,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        top_fx = None
        bot_fx = None
        try:
            first_line = proc.stdout.readline()
            self.assertIn("[WAIT]", first_line)
            self.assertNotIn("[LIVE]", first_line)

            time.sleep(0.25)
            top_fx = MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24, port=ports[0])
            bot_fx = MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24, port=ports[1])
            top_fx.start()
            bot_fx.start()

            ok = top_fx.wait_for(lambda _: len(top_fx.frames_510()) >= 4 and len(bot_fx.frames_510()) >= 4, timeout=3.0)
            self.assertTrue(ok, "Daemon subprocess did not attach and stream frames")
            self.assertGreaterEqual(len(top_fx.packets(117)), 1)
            self.assertGreaterEqual(len(top_fx.packets(508)), 1)
            self.assertGreaterEqual(len(bot_fx.packets(117)), 1)
            self.assertGreaterEqual(len(bot_fx.packets(508)), 1)

            proc.send_signal(signal.SIGTERM)
            out_rest, _ = proc.communicate(timeout=4.0)
            self.assertEqual(proc.returncode, 0)
            self.assertIn("[LIVE]", out_rest)
            self.assertEqual(top_fx.frames_510()[-1]["parsed"]["duration_ms"], 1200)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
            if proc.stdout:
                proc.stdout.close()
            if top_fx:
                top_fx.stop()
            if bot_fx:
                bot_fx.stop()
            rt_tmp.cleanup()
            part_b_thread.join(timeout=5.0)
        if errors:
            raise errors[0]

    def test_net06_and_net07_nonblocking_refresh_and_readback(self):
        """Run S1-NET-06 (OrchestratorEngine) & S1-NET-07 (run_live_effect/solstice) concurrently on disjoint ports."""
        errors = []

        def _check_run_live():
            try:
                with MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx, \
                     MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
                    cfg = _loopback_transport(
                        [(top_fx.ip, top_fx.port), (bot_fx.ip, bot_fx.port)],
                        discovery_timeout=0.60,
                        retry_interval=0.2,
                        refresh_interval=0.35,
                    )
                    stop_ev = threading.Event()
                    th = threading.Thread(
                        target=solstice.run_live,
                        args=("hearth", 1.0, 1.0, 20.0, "all"),
                        kwargs={"transport": cfg, "stop_event": stop_ev},
                        daemon=True,
                    )
                    th.start()
                    try:
                        self.assertTrue(top_fx.wait_for(lambda _: len(top_fx.frames_510()) >= 2, timeout=2.5))
                        t_attached = time.monotonic()
                        time.sleep(2.2)

                        for fx in (top_fx, bot_fx):
                            frames = fx.frames_510(since_ts=t_attached)
                            self.assertGreaterEqual(len(frames), 30, f"run_live_effect too few 510 frames: {len(frames)}")
                            gaps = [frames[i]["ts"] - frames[i - 1]["ts"] for i in range(1, len(frames))]
                            self.assertLess(max(gaps), 0.22, f"run_live_effect stalled: max_gap={max(gaps):.3f}s")

                            waves = fx.probe_waves(since_ts=t_attached)
                            self.assertGreaterEqual(len(waves), 2, f"run_live_effect expected >=2 refresh waves, got {len(waves)}")

                            tx_ports = {f["addr"][1] for f in frames}
                            post_511 = fx.packets(pkt_type=511, since_ts=t_attached)
                            self.assertGreaterEqual(len(post_511), 1)
                            self.assertTrue(any(p["addr"][1] not in tx_ports for p in post_511))
                    finally:
                        stop_ev.set()
                        th.join(timeout=3.0)
                        self.assertFalse(th.is_alive())
            except Exception as exc:
                errors.append(exc)

        rl_checker = threading.Thread(target=_check_run_live, daemon=True)
        rl_checker.start()
        try:
            with MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24) as top_fx, \
                 MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
                cfg = _loopback_transport(
                    [(top_fx.ip, top_fx.port), (bot_fx.ip, bot_fx.port)],
                    discovery_timeout=0.60,
                    retry_interval=0.2,
                    refresh_interval=0.35,
                )
                eng = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg)
                try:
                    eng.start()
                    self.assertTrue(top_fx.wait_for(lambda _: eng.get_snapshot()["live_connected"], timeout=2.5))
                    t_attached = time.monotonic()
                    time.sleep(2.2)
                    snap = eng.get_snapshot()

                    for fx in (top_fx, bot_fx):
                        frames = fx.frames_510(since_ts=t_attached)
                        self.assertGreaterEqual(len(frames), 30, f"Orchestrator too few 510 frames: {len(frames)}")
                        gaps = [frames[i]["ts"] - frames[i - 1]["ts"] for i in range(1, len(frames))]
                        max_gap = max(gaps)
                        self.assertLess(max_gap, 0.22, f"20Hz loop stalled during refresh/readback: max_gap={max_gap:.3f}s")

                        waves = fx.probe_waves(since_ts=t_attached)
                        self.assertGreaterEqual(len(waves), 2, f"Expected >=2 post-attach refresh waves, got {len(waves)}")

                        tx_ports = {f["addr"][1] for f in frames}
                        post_511 = fx.packets(pkt_type=511, since_ts=t_attached)
                        self.assertGreaterEqual(len(post_511), 1, "Expected post-attach 511 readback query")
                        rb_ports = {p["addr"][1] for p in post_511}
                        self.assertTrue(
                            any(rp not in tx_ports for rp in rb_ports),
                            f"Readback 511 did not use dedicated socket separate from tx_sock (tx={tx_ports}, rb={rb_ports})",
                        )

                    self.assertGreaterEqual(snap["readback_verified"], 1)
                finally:
                    eng.stop()
        finally:
            rl_checker.join(timeout=6.0)
        if errors:
            raise errors[0]

    def test_net08_virtual_purge_auto_join_dhcp_move_and_empty_refresh(self):
        if consume_pre_run(self):
            return
        errors = []

        def _check_run_live_dhcp():
            try:
                ports2 = []
                for _ in range(3):
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    s.bind(("127.0.0.1", 0))
                    ports2.append(s.getsockname()[1])
                    s.close()

                cfg_rl = _loopback_transport(
                    [("127.0.0.1", ports2[0]), ("127.0.0.1", ports2[1]), ("127.0.0.1", ports2[2])],
                    discovery_timeout=0.12,
                    retry_interval=0.08,
                    refresh_interval=0.15,
                )
                rl_stop = threading.Event()
                rl_bot1 = MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24, port=ports2[0]).start()
                rl_top2 = None
                rl_bot3 = None
                rl_thread = threading.Thread(
                    target=solstice.run_live,
                    args=("hearth", 1.0, 1.0, 20.0, "all"),
                    kwargs={"transport": cfg_rl, "stop_event": rl_stop},
                    daemon=True,
                )
                rl_thread.start()
                try:
                    self.assertTrue(rl_bot1.wait_for(lambda fx: len(fx.frames_510()) >= 2, timeout=2.0))
                    rl_top2 = MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24, port=ports2[1]).start()
                    self.assertTrue(rl_top2.wait_for(lambda fx: len(fx.frames_510()) >= 2, timeout=2.0))
                    self.assertGreaterEqual(len(rl_top2.packets(117)), 1)
                    self.assertGreaterEqual(len(rl_top2.packets(508)), 1)

                    rl_bot1.stop()
                    rl_bot1 = None
                    rl_bot3 = MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24, port=ports2[2]).start()
                    self.assertTrue(rl_bot3.wait_for(lambda fx: len(fx.frames_510()) >= 2, timeout=2.0))
                    self.assertGreaterEqual(len(rl_bot3.packets(117)), 1)
                    self.assertGreaterEqual(len(rl_bot3.packets(508)), 1)
                finally:
                    rl_stop.set()
                    rl_thread.join(timeout=2.5)
                    for fx in (rl_bot1, rl_top2, rl_bot3):
                        if fx:
                            fx.stop()
            except Exception as exc:
                errors.append(exc)

        rl_checker = threading.Thread(target=_check_run_live_dhcp, daemon=True)
        rl_checker.start()

        # Reserve 3 ports: p1 (initial Bottom), p2 (later Top), p3 (DHCP-moved Bottom)
        ports = []
        for _ in range(3):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.bind(("127.0.0.1", 0))
            ports.append(s.getsockname()[1])
            s.close()

        cfg = _loopback_transport(
            [("127.0.0.1", ports[0]), ("127.0.0.1", ports[1]), ("127.0.0.1", ports[2])],
            discovery_timeout=0.12,
            retry_interval=0.08,
            refresh_interval=0.15,
        )
        eng = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg)
        bot_p1 = None
        top_p2 = None
        bot_p3 = None
        try:
            eng.start()
            bot_p1 = MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24, port=ports[0]).start()
            self.assertTrue(bot_p1.wait_for(lambda _: eng.get_snapshot()["live_connected"], timeout=2.0))

            snap = eng.get_snapshot()
            self.assertEqual(len(snap["fixtures"]), 1)
            self.assertEqual(snap["fixtures"][0]["serial"], "d073d577e61e")
            self.assertTrue(all(f["interface"] != "virtual" and f["ip"] != "10.0.0.117" for f in snap["fixtures"]))

            self.assertTrue(bot_p1.wait_for(lambda fx: len(fx.packets(117)) >= 2, timeout=0.5))
            bot_renderer_id = id(eng.active_slot.renderers["d073d577e61e"])
            bot_117_before = len(bot_p1.packets(117))

            top_p2 = MockLifxFixture("d073d5780708", label="LightLines #1 (T)", zones_count=24, port=ports[1]).start()
            self.assertTrue(top_p2.wait_for(lambda _: len(top_p2.frames_510()) >= 3, timeout=2.0))
            self.assertGreaterEqual(len(top_p2.packets(117)), 1)
            self.assertGreaterEqual(len(top_p2.packets(508)), 1)
            self.assertEqual(id(eng.active_slot.renderers["d073d577e61e"]), bot_renderer_id)
            self.assertEqual(len(bot_p1.packets(117)), bot_117_before, "Unchanged Bottom should not be spammed with 117 on refresh")

            bot_p1.stop()
            bot_p1 = None
            bot_p3 = MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24, port=ports[2]).start()
            self.assertTrue(bot_p3.wait_for(lambda _: len(bot_p3.frames_510()) >= 3, timeout=2.0))
            self.assertGreaterEqual(len(bot_p3.packets(117)), 1)
            self.assertGreaterEqual(len(bot_p3.packets(508)), 1)
            self.assertEqual(id(eng.active_slot.renderers["d073d577e61e"]), bot_renderer_id)

            eng._merge_refreshed_fixtures([])
            self.assertEqual(len(eng.get_snapshot()["fixtures"]), 2)
            self.assertTrue(eng.get_snapshot()["live_connected"])
        finally:
            eng.stop()
            for fx in (bot_p1, top_p2, bot_p3):
                if fx:
                    fx.stop()
            rl_checker.join(timeout=5.0)
        if errors:
            raise errors[0]

    def test_net09_immediate_oserror_and_os_eperm_reconnect_and_safe_teardown(self):
        if consume_pre_run(self):
            return
        class _FailingEpermSock:
            def __init__(self):
                self.closed = False

            def sendto(self, _data, _addr):
                raise PermissionError(errno.EPERM, "Operation not permitted")

            def close(self):
                self.closed = True

        # Part A: Streaming OS PermissionError(EPERM) triggers reconnect without killing _loop,
        # AND stop() under OS EPERM still closes _tx_sock and resets live_connected cleanly.
        with MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx:
            cfg = _loopback_transport(
                [(bot_fx.ip, bot_fx.port)],
                discovery_timeout=0.12,
                retry_interval=0.10,
                refresh_interval=30.0,
                reconnect_error_threshold=5,
            )
            eng = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg)
            try:
                eng.start()
                self.assertTrue(bot_fx.wait_for(lambda _: eng.get_snapshot()["live_connected"], timeout=2.0))

                t_drop = time.monotonic()
                failing1 = _FailingEpermSock()
                with eng._lock:
                    real_sock = eng._tx_sock
                    eng._tx_sock = failing1
                if real_sock is not None:
                    real_sock.close()

                # Must keep _loop alive, wake immediately (NOT wait 30s refresh_interval), and recover in < 2.0s
                reconnected = bot_fx.wait_for(
                    lambda _: eng.get_snapshot()["reconnect_count"] >= 1 and eng.get_snapshot()["live_connected"],
                    timeout=2.0,
                )
                recovery_s = time.monotonic() - t_drop
                self.assertTrue(reconnected, f"Did not recover promptly from OS EPERM: {eng.get_snapshot()}")
                self.assertLess(recovery_s, 2.0)
                self.assertTrue(eng._thread.is_alive())
                self.assertTrue(eng._discovery_thread.is_alive())
                self.assertTrue(eng.live)
                self.assertEqual(eng.get_snapshot()["connection_state"], "live")
                self.assertTrue(failing1.closed)

                # Verify stop() under OS PermissionError(EPERM) does not crash or leak socket
                failing_stop = _FailingEpermSock()
                with eng._lock:
                    real_sock2 = eng._tx_sock
                    eng._tx_sock = failing_stop
                if real_sock2 is not None:
                    real_sock2.close()
                eng.stop(settle_ms=900)
                self.assertTrue(failing_stop.closed)
                self.assertIsNone(eng._tx_sock)
                self.assertFalse(eng.live_connected)
            finally:
                eng.stop()

        # Part B: Transient OS PermissionError(EPERM) during discovery does not kill _discovery_thread
        with MockLifxFixture("d073d577e61e", label="LightLines #2 (B)", zones_count=24) as bot_fx2:
            cfg2 = _loopback_transport(
                [(bot_fx2.ip, bot_fx2.port)],
                discovery_timeout=0.12,
                retry_interval=0.08,
                refresh_interval=30.0,
            )
            orig_safe_sendto = lan_engine.safe_sendto
            eperm_budget = [3]

            def _flaky_sendto(sock, data, addr, transport=None):
                if eperm_budget[0] > 0:
                    eperm_budget[0] -= 1
                    raise PermissionError(errno.EPERM, "Operation not permitted")
                return orig_safe_sendto(sock, data, addr, transport)

            lan_engine.safe_sendto = _flaky_sendto
            fx_registry.safe_sendto = _flaky_sendto
            eng2 = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg2)
            try:
                eng2.start()
                attached = bot_fx2.wait_for(lambda _: eng2.get_snapshot()["live_connected"], timeout=2.0)
                self.assertTrue(attached, f"Discovery thread died on transient EPERM: {eng2.get_snapshot()}")
                self.assertTrue(eng2._discovery_thread.is_alive())
                self.assertEqual(eng2.get_snapshot()["connection_state"], "live")
            finally:
                eng2.stop()
                lan_engine.safe_sendto = orig_safe_sendto
                fx_registry.safe_sendto = orig_safe_sendto

    def test_net10_fast_shutdown_under_long_timeouts_no_resource_warnings(self):
        if consume_pre_run(self):
            return
        s_tmp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s_tmp.bind(("127.0.0.1", 0))
        unused_port = s_tmp.getsockname()[1]
        s_tmp.close()

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            cfg = _loopback_transport(
                [("127.0.0.1", unused_port)],
                discovery_timeout=5.0,
                retry_interval=10.0,
            )
            eng = fx_registry.OrchestratorEngine(fps=20.0, live=True, transport=cfg)
            eng.start()
            time.sleep(0.15)
            t0 = time.monotonic()
            eng.stop()
            stop_elapsed = time.monotonic() - t0
            self.assertLess(stop_elapsed, 1.0, f"stop() took too long: {stop_elapsed:.2f}s")
            self.assertFalse(eng._thread.is_alive())
            self.assertFalse(eng._discovery_thread.is_alive())
            # Trigger GC to surface any unclosed socket ResourceWarnings
            import gc
            gc.collect()
            res_warns = [w for w in caught if issubclass(w.category, ResourceWarning)]
            self.assertEqual(res_warns, [], f"Leaked sockets/resources: {res_warns}")


if __name__ == "__main__":
    unittest.main()
