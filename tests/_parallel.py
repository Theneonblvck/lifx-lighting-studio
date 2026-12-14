"""
Stdlib-only dynamic work-stealing multi-process test pre-runner for independent unittest legs.

Runs independent unittest methods across persistent isolated
`/usr/bin/python3 -W error::ResourceWarning` child worker processes (avoiding both
per-method interpreter startup overhead and multiprocessing semaphore
ResourceWarnings) while preserving every individual test method name,
assertion, and failure traceback verbatim.

Strict wire-jitter tests (`test_net06_and_net07`, `test_ipc01_ipc02`, and
`test_e2e01_boot_delayed_daemon_lifecycle_status_ctl_optical_shift_and_stop`)
are intentionally excluded so they always run solo with zero background worker
contention. Dynamic work-stealing eliminates lane-straggler tails while capping
concurrent multi-subprocess tests (1 at t=0, max 2 steady-state) to prevent
fork thundering herds on 4-core hosts.
"""

import gc
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIRECT_ENV_VAR = "LIFX_TEST_DIRECT"
_JSON_MARKER = "__PARALLEL_BATCH_JSON__:"

# Fork-heavy multi-subprocess tests: staggered (1 at t=0, max 2 concurrent) so
# macOS cold-start forks never saturate 4-core hosts simultaneously.
_FORK_HEAVY_TARGETS = frozenset((
    "tests.test_sprint03_ownership_ipc.TestSprint03ProcessOwnership.test_own02_and_own04_escalation_pid_reuse_dead_cleanup_and_isolated_deploy",
    "tests.test_sprint04_terminal_craft.TestSprint04RealPTYAndWizardSuite.test_pty_parallel_tui_resize_fuzz_restore_daemon_and_wizard_4_tracks",
    "tests.test_sprint05_e2e_docs.TestSprint05StandaloneAndCLISurface.test_e2e02_standalone_zero_dep_effects_and_cli_surface_smoke",
    "tests.test_sprint02_ports.TestSprint02ZeroDepAndCLI.test_dep02_and_dep04_isolated_imports_cli_defaults_and_variant_validation",
    "tests.test_sprint01_config_transport.TestSprint01ConfigAndConsolidation.test_arch04_isolated_python39_imports_and_standalone_cli",
))

# All 44 pooled targets ordered longest-first for optimal work-stealing packing.
# Excludes all 3 timing-sensitive solo wire-gap tests:
#   - test_net06_and_net07_nonblocking_refresh_and_readback
#   - test_ipc01_ipc02_long_path_live_control_smoothness_stalled_client_and_shutdown
#   - test_e2e01_boot_delayed_daemon_lifecycle_status_ctl_optical_shift_and_stop
DISCOVER_SUITE_TARGETS: Tuple[str, ...] = (
    # Longest multi-subprocess & heavy optical tests first
    "tests.test_sprint03_ownership_ipc.TestSprint03ProcessOwnership.test_own02_and_own04_escalation_pid_reuse_dead_cleanup_and_isolated_deploy",
    "tests.test_sprint04_terminal_craft.TestSprint04RealPTYAndWizardSuite.test_pty_parallel_tui_resize_fuzz_restore_daemon_and_wizard_4_tracks",
    "tests.test_sprint05_e2e_docs.TestSprint05StandaloneAndCLISurface.test_e2e02_standalone_zero_dep_effects_and_cli_surface_smoke",
    "tests.test_sprint02_ports.TestSprint02ZeroDepAndCLI.test_dep02_and_dep04_isolated_imports_cli_defaults_and_variant_validation",
    "tests.test_sprint01_config_transport.TestSprint01ConfigAndConsolidation.test_arch04_isolated_python39_imports_and_standalone_cli",
    "tests.test_sprint01_synthesis.TestSprint01SynthesisCraft.test_opt07_all_7_presets_and_variants_30s_continuity_and_bounds",
    "tests.test_sprint02_ports.TestSprint02AfterglowOptics.test_ag03_per_variant_palettes_smoothness_and_swell_lifecycle",
    "tests.test_sprint05_e2e_docs.TestSprint05OpticalAndModifierMatrix.test_opt01_all_16_configs_bounds_smoothness_t0_motion_pause_and_modifiers",
    "tests.test_sprint05_e2e_docs.TestSprint05OpticalAndModifierMatrix.test_opt02_full_9_preset_chain_and_mid_xfade_retarget_continuity",
    "tests.test_sprint01_synthesis.TestSprint01SynthesisCraft.test_opt03_mid_crossfade_single_chained_zero_tick_refresh_and_wire",
    "tests.test_sprint02_ports.TestSprint02NightSkyOptics.test_ns02_zero_step_pops_and_zero_muddy_green_across_speeds",
    "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net09_immediate_oserror_and_os_eperm_reconnect_and_safe_teardown",
    "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net04_delayed_boot_auto_attach_wire_packets_and_settle",
    "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net05_truthful_wait_live_and_reconnect_logging",
    "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net08_virtual_purge_auto_join_dhcp_move_and_empty_refresh",
    "tests.test_sprint01_synthesis.TestSprint01SynthesisCraft.test_opt06_monsoon_glass_bokeh_bridge_full_stop_pair_sweep",
    "tests.test_sprint03_ownership_ipc.TestSprint03ProcessOwnership.test_own03_wizard_from_live_tui_safe_handoff_all_tracks",
    "tests.test_sprint02_ports.TestSprint02StudioIntegrationAndLoopbackWire.test_net01_loopback_udp_wire_standalone_subprocesses_and_lowtide_floor",
    "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net02_multi_fixture_discovery_port_tracking_and_cli_status",
    "tests.test_sprint01_synthesis.TestSprint01SynthesisCraft.test_opt01_pause_freeze_all_presets_mid_xfade_and_zero_dt",
    "tests.test_sprint02_ports.TestSprint02AfterglowOptics.test_ag02_lowtide_5h_arc_dimming_slowdown_violet_and_c1_boundary",
    "tests.test_sprint02_ports.TestSprint02AfterglowOptics.test_ag04_pause_freeze_speed_decoupled_damping_and_crossfade",
    "tests.test_sprint02_ports.TestSprint02NightSkyOptics.test_ns03_pause_freeze_wall_dt_damping_and_crossfade",
    "tests.test_sprint02_ports.TestSprint02NightSkyOptics.test_ns01_twilight_base_star_contrast_startup_unsynced_and_zone_counts",
    "tests.test_sprint05_e2e_docs.TestSprint05DocCodeConsistency.test_doc02_links_anchors_presets_cli_parser_and_exact_11_env_vars",
    "tests.test_sprint03_ownership_ipc.TestSprint03CLIIntegrity.test_cli03_identifier_validation_and_legacy_read_compat",
    "tests.test_sprint03_ownership_ipc.TestSprint03CLIIntegrity.test_cli04_corrupt_and_partial_json_recovery_and_path_precedence",
    "tests.test_sprint03_ownership_ipc.TestSprint03CLIIntegrity.test_cli01_and_cli02_add_cue_modifier_preservation_and_boolean_negation",
    "tests.test_sprint03_ownership_ipc.TestSprint03ProcessOwnership.test_own01_command_classification_and_bidirectional_live_owner_lock",
    "tests.test_sprint01_synthesis.TestSprint01SynthesisCraft.test_opt04_phase_continuous_vertical_lag_and_crossing_continuity",
    "tests.test_sprint02_ports.TestSprint02StudioIntegrationAndLoopbackWire.test_int01_int02_int03_int04_full_studio_integration",
    "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net03_nonblocking_offline_start_and_set_live_mode_false",
    "tests.test_sprint01_synthesis.TestSprint01SynthesisCraft.test_opt05_speed_decoupled_output_damping_all_7_presets",
    "tests.test_sprint02_ports.TestSprint02ZeroDepAndCLI.test_dep01_zero_lifxlan_or_third_party_imports",
    "tests.test_sprint01_config_transport.TestSprint01ConfigAndConsolidation.test_cfg02_dynamic_config_propagation_and_label_precedence",
    "tests.test_sprint01_config_transport.TestSprint01ConfigAndConsolidation.test_arch02_solstice_backward_compat_and_arch03_studio_validation",
    "tests.test_sprint04_terminal_craft.TestSprint04RealPTYAndWizardSuite.test_safe01_sprint04_zero_third_party_ast",
    "tests.test_sprint04_terminal_craft.TestSprint04LayoutAndWidth.test_tui02_responsive_bounds_all_sizes_states_32z_and_80x24_legibility",
    "tests.test_sprint04_terminal_craft.TestSprint04CrashProofOpsAndDaemonAwareness.test_tui04_inproc_pty_exception_and_signal_handler_restoration",
    "tests.test_sprint03_ownership_ipc.TestSprint03DaemonIPC.test_safe01_daemon_ipc_zero_third_party_ast",
    "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net10_fast_shutdown_under_long_timeouts_no_resource_warnings",
    "tests.test_sprint03_ownership_ipc.TestSprint03DaemonIPC.test_ipc03_collision_guard_stale_cleanup_and_inode_safe_unlink",
    "tests.test_sprint04_terminal_craft.TestSprint04CrashProofOpsAndDaemonAwareness.test_ops01_atomic_broken_playlist_corrupt_json_modals_and_commands",
    "tests.test_sprint02_ports.TestSprint02AfterglowOptics.test_ag01_unsynced_top_bottom_t0_motion_and_zone_counts",
)

_GLOBAL_RESULTS: Dict[str, Optional[str]] = {}
_DISCOVER_RAN: bool = False


def is_direct_worker() -> bool:
    return os.environ.get(DIRECT_ENV_VAR) == "1"


def _qualified_module(mod_name: str) -> str:
    if mod_name.startswith("tests."):
        return mod_name
    return f"tests.{mod_name}"


def is_full_discover_run() -> bool:
    """Return True when running unfiltered `python3 -m unittest discover ...`."""
    if is_direct_worker():
        return False
    args = sys.argv[1:]
    if "discover" not in args:
        return False
    for a in args:
        if a in ("-p", "--pattern") or a.startswith("--pattern="):
            return False
    return True


def should_pre_run(cls) -> bool:
    """Return True when running as a suite/class (not a single direct method target)."""
    if is_direct_worker():
        return False
    prefixes = (
        f"{cls.__module__}.{cls.__name__}.",
        f"{_qualified_module(cls.__module__)}.{cls.__name__}.",
    )
    for arg in sys.argv[1:]:
        if any(arg.startswith(p) for p in prefixes):
            return False
    return True


def should_pre_run_module(module_name: str) -> bool:
    """Return True when running discover or the full module (not a single class/method target)."""
    if is_direct_worker():
        return False
    prefixes = (f"{module_name}.", f"{_qualified_module(module_name)}.")
    for arg in sys.argv[1:]:
        if any(arg.startswith(p) for p in prefixes):
            return False
    return True


def run_targets_parallel(
    targets: Iterable[str],
    max_workers: int = 5,
    timeout: float = 55.0,
) -> Dict[str, Optional[str]]:
    """Run full dotted unittest targets using dynamic work-stealing across persistent child workers.

    Returns dict mapping target -> None on pass, or error output string on failure.
    """
    target_list = list(targets)
    if not target_list:
        return {}

    env = os.environ.copy()
    env[DIRECT_ENV_VAR] = "1"
    env.setdefault("LIFX_LOOPBACK_ONLY", "1")

    num_workers = max(1, min(int(max_workers), len(target_list)))
    fork_pending = [t for t in target_list if t in _FORK_HEAVY_TARGETS]
    light_pending = [t for t in target_list if t not in _FORK_HEAVY_TARGETS]
    active_fork = [0]
    t_pool_start = time.monotonic()

    results: Dict[str, Optional[str]] = {}
    lock = threading.Lock()
    deadline = t_pool_start + timeout

    def _pop_next() -> Optional[str]:
        with lock:
            now = time.monotonic()
            # At t=0..0.6s allow at most 1 fork-heavy multi-subprocess test;
            # steady-state allow at most 2 concurrently to avoid fork storms on 4-core hosts.
            fork_cap = 1 if (now - t_pool_start) < 0.6 else 2
            if fork_pending and active_fork[0] < fork_cap:
                active_fork[0] += 1
                return fork_pending.pop(0)
            if light_pending:
                return light_pending.pop(0)
            if fork_pending:
                active_fork[0] += 1
                return fork_pending.pop(0)
            return None

    def _finish_flag(target: str) -> None:
        if target in _FORK_HEAVY_TARGETS:
            with lock:
                active_fork[0] = max(0, active_fork[0] - 1)

    def _worker_thread() -> None:
        proc = subprocess.Popen(
            [sys.executable, "-W", "error::ResourceWarning", "-u", "-m", "tests._parallel", "--worker"],
            cwd=ROOT_DIR,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        current_target: Optional[str] = None
        try:
            while True:
                if time.monotonic() > deadline:
                    break
                target = _pop_next()
                if target is None:
                    break
                current_target = target
                try:
                    proc.stdin.write(target + "\n")
                    proc.stdin.flush()
                except OSError as exc:
                    with lock:
                        results[target] = f"Worker stdin write failed for {target}: {exc}"
                    _finish_flag(target)
                    current_target = None
                    break

                noise: List[str] = []
                got_result = False
                while True:
                    line = proc.stdout.readline()
                    if not line:
                        break
                    if line.startswith(_JSON_MARKER):
                        payload = json.loads(line[len(_JSON_MARKER):])
                        with lock:
                            results[target] = payload.get("error")
                        got_result = True
                        break
                    noise.append(line.rstrip("\n"))

                _finish_flag(target)
                current_target = None
                if not got_result:
                    tail = "\n".join(noise[-20:]).strip()
                    with lock:
                        results[target] = f"Parallel worker exited unexpectedly on {target}:\n{tail}".strip()
                    break
        except Exception as exc:
            if current_target is not None:
                with lock:
                    results[current_target] = f"Parallel worker error on {current_target}: {exc}"
                _finish_flag(current_target)
        finally:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except OSError:
                pass
            try:
                proc.wait(timeout=4.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    pass
            try:
                if proc.stdout:
                    proc.stdout.close()
            except OSError:
                pass

    threads = [threading.Thread(target=_worker_thread, daemon=True) for _ in range(num_workers)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=timeout + 5.0)

    for t in target_list:
        if t not in results:
            results[t] = f"Parallel pool did not produce result for {t}"
    return results


def pre_run_module(module_name: str, module_targets: Iterable[str], max_workers: int = 4) -> None:
    """Populate `_GLOBAL_RESULTS` via the full-discover dynamic pool once, or this module's pool."""
    global _DISCOVER_RAN
    if is_direct_worker():
        return
    if is_full_discover_run():
        if not _DISCOVER_RAN:
            _DISCOVER_RAN = True
            _GLOBAL_RESULTS.update(run_targets_parallel(DISCOVER_SUITE_TARGETS, max_workers=5))
        return
    if should_pre_run_module(module_name):
        pending = [t for t in module_targets if t not in _GLOBAL_RESULTS]
        if pending:
            _GLOBAL_RESULTS.update(run_targets_parallel(pending, max_workers=max_workers))


def consume_pre_run(case: unittest.TestCase) -> bool:
    """If `case` was pre-run in the parallel pool, assert its outcome and return True."""
    if is_direct_worker() or not _GLOBAL_RESULTS:
        return False
    key = f"{_qualified_module(case.__class__.__module__)}.{case.__class__.__name__}.{case._testMethodName}"
    if key not in _GLOBAL_RESULTS:
        return False
    err = _GLOBAL_RESULTS[key]
    if err is not None:
        case.fail(err)
    return True


def _run_single_target(loader: unittest.TestLoader, target: str) -> Optional[str]:
    try:
        suite = loader.loadTestsFromName(target)
        result = unittest.TestResult()
        suite.run(result)
        gc.collect()
        if result.wasSuccessful():
            return None
        parts = [tb for _tc, tb in result.failures] + [tb for _tc, tb in result.errors]
        return "\n".join(parts).strip() or f"Test {target} failed"
    except Exception as exc:
        return f"Failed to execute {target}: {exc}"


def _worker_stream_main() -> int:
    if ROOT_DIR not in sys.path:
        sys.path.insert(0, ROOT_DIR)
    loader = unittest.TestLoader()
    for raw in sys.stdin:
        target = raw.strip()
        if not target:
            continue
        err = _run_single_target(loader, target)
        sys.stdout.write("\n" + _JSON_MARKER + json.dumps({"target": target, "error": err}) + "\n")
        sys.stdout.flush()
    return 0


def _worker_main(argv: List[str]) -> int:
    if argv and argv[0] == "--worker":
        return _worker_stream_main()
    if ROOT_DIR not in sys.path:
        sys.path.insert(0, ROOT_DIR)
    loader = unittest.TestLoader()
    outcomes: Dict[str, Optional[str]] = {}
    any_fail = False
    for target in argv:
        err = _run_single_target(loader, target)
        outcomes[target] = err
        if err is not None:
            any_fail = True
    sys.stdout.write("\n" + _JSON_MARKER + json.dumps(outcomes) + "\n")
    sys.stdout.flush()
    return 1 if any_fail else 0


if __name__ == "__main__":
    raise SystemExit(_worker_main(sys.argv[1:]))
