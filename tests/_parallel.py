"""
Stdlib-only multi-process test pre-runner for heavy independent unittest legs.

Runs independent unittest methods in batched isolated
`/usr/bin/python3 -W error::ResourceWarning` child processes (avoiding both
per-method interpreter startup overhead and multiprocessing semaphore
ResourceWarnings) while preserving every individual test method name,
assertion, and failure traceback verbatim.

Strict wire-jitter tests (`test_net06_and_net07`, `test_ipc01_ipc02`) are
intentionally excluded so they always run solo with zero background worker
contention. Full-discover execution uses 5 explicitly staggered lanes so heavy
multi-subprocess tests never trigger a `t=0` fork thundering herd.
"""

import gc
import json
import os
import subprocess
import sys
import threading
import unittest
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIRECT_ENV_VAR = "LIFX_TEST_DIRECT"
_JSON_MARKER = "__PARALLEL_BATCH_JSON__:"

# Explicitly balanced 5-lane schedule for full `unittest discover`:
# - At t=0.0s ONLY Lane 0 spawns multi-subprocess workers (`test_own02_and_own04`),
#   while Lanes 1-4 all start with zero-fork in-process tests (`opt03`, `opt01`, `ns02`, `net09`).
# - Multi-subprocess tests (`own02_04` -> `dep02_04` in Lane 0; `pty_parallel` -> `own03` -> `int01`
#   in Lane 1; `net01` at tail of Lane 3) are staggered sequentially so no simultaneous fork storm occurs.
# - Pure CPU optical synthesis is split across Lanes 2 & 3 to prevent tail-straggler imbalance.
# - Excludes timing-sensitive wire-gap tests (`test_net06_and_net07`, `test_ipc01_ipc02`).
DISCOVER_WORKER_BATCHES: Tuple[Tuple[str, ...], ...] = (
    # Lane 0: Subprocess Lane A (starts at t=0 with own02_04, then dep02_04 sequentially)
    (
        "tests.test_sprint03_ownership_ipc.TestSprint03ProcessOwnership.test_own02_and_own04_escalation_pid_reuse_dead_cleanup_and_isolated_deploy",
        "tests.test_sprint02_ports.TestSprint02ZeroDepAndCLI.test_dep02_and_dep04_isolated_imports_cli_defaults_and_variant_validation",
        "tests.test_sprint01_config_transport.TestSprint01ConfigAndConsolidation.test_arch04_isolated_python39_imports_and_standalone_cli",
        "tests.test_sprint03_ownership_ipc.TestSprint03CLIIntegrity.test_cli01_and_cli02_add_cue_modifier_preservation_and_boolean_negation",
    ),
    # Lane 1: Staggered Subprocess Lane B (starts with zero-fork opt03, then pty_parallel/own03/int01)
    (
        "tests.test_sprint01_synthesis.TestSprint01SynthesisCraft.test_opt03_mid_crossfade_single_chained_zero_tick_refresh_and_wire",
        "tests.test_sprint04_terminal_craft.TestSprint04RealPTYAndWizardSuite.test_pty_parallel_tui_resize_fuzz_restore_daemon_and_wizard_4_tracks",
        "tests.test_sprint03_ownership_ipc.TestSprint03ProcessOwnership.test_own03_wizard_from_live_tui_safe_handoff_all_tracks",
        "tests.test_sprint02_ports.TestSprint02StudioIntegrationAndLoopbackWire.test_int01_int02_int03_int04_full_studio_integration",
    ),
    # Lane 2: Pure in-process CPU optical synthesis A + lightweight config/IPC checks
    (
        "tests.test_sprint01_synthesis.TestSprint01SynthesisCraft.test_opt01_pause_freeze_all_presets_mid_xfade_and_zero_dt",
        "tests.test_sprint02_ports.TestSprint02AfterglowOptics.test_ag02_lowtide_5h_arc_dimming_slowdown_violet_and_c1_boundary",
        "tests.test_sprint01_synthesis.TestSprint01SynthesisCraft.test_opt06_monsoon_glass_bokeh_bridge_full_stop_pair_sweep",
        "tests.test_sprint02_ports.TestSprint02AfterglowOptics.test_ag04_pause_freeze_speed_decoupled_damping_and_crossfade",
        "tests.test_sprint01_synthesis.TestSprint01SynthesisCraft.test_opt05_speed_decoupled_output_damping_all_7_presets",
        "tests.test_sprint02_ports.TestSprint02AfterglowOptics.test_ag01_unsynced_top_bottom_t0_motion_and_zone_counts",
        "tests.test_sprint01_config_transport.TestSprint01ConfigAndConsolidation.test_cfg02_dynamic_config_propagation_and_label_precedence",
        "tests.test_sprint03_ownership_ipc.TestSprint03CLIIntegrity.test_cli03_identifier_validation_and_legacy_read_compat",
        "tests.test_sprint03_ownership_ipc.TestSprint03DaemonIPC.test_ipc03_collision_guard_stale_cleanup_and_inode_safe_unlink",
    ),
    # Lane 3: Pure in-process CPU optical synthesis B + tail loopback subprocess wire test
    (
        "tests.test_sprint02_ports.TestSprint02NightSkyOptics.test_ns02_zero_step_pops_and_zero_muddy_green_across_speeds",
        "tests.test_sprint02_ports.TestSprint02AfterglowOptics.test_ag03_per_variant_palettes_smoothness_and_swell_lifecycle",
        "tests.test_sprint01_synthesis.TestSprint01SynthesisCraft.test_opt07_all_7_presets_and_variants_30s_continuity_and_bounds",
        "tests.test_sprint02_ports.TestSprint02NightSkyOptics.test_ns03_pause_freeze_wall_dt_damping_and_crossfade",
        "tests.test_sprint01_synthesis.TestSprint01SynthesisCraft.test_opt04_phase_continuous_vertical_lag_and_crossing_continuity",
        "tests.test_sprint02_ports.TestSprint02NightSkyOptics.test_ns01_twilight_base_star_contrast_startup_unsynced_and_zone_counts",
        "tests.test_sprint02_ports.TestSprint02StudioIntegrationAndLoopbackWire.test_net01_loopback_udp_wire_standalone_subprocesses_and_lowtide_floor",
        "tests.test_sprint01_config_transport.TestSprint01ConfigAndConsolidation.test_arch02_solstice_backward_compat_and_arch03_studio_validation",
    ),
    # Lane 4: In-process loopback transport & lightweight process/CLI tests
    (
        "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net09_immediate_oserror_and_os_eperm_reconnect_and_safe_teardown",
        "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net08_virtual_purge_auto_join_dhcp_move_and_empty_refresh",
        "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net05_truthful_wait_live_and_reconnect_logging",
        "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net04_delayed_boot_auto_attach_wire_packets_and_settle",
        "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net03_nonblocking_offline_start_and_set_live_mode_false",
        "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net02_multi_fixture_discovery_port_tracking_and_cli_status",
        "tests.test_sprint03_ownership_ipc.TestSprint03ProcessOwnership.test_own01_command_classification_and_bidirectional_live_owner_lock",
        "tests.test_sprint03_ownership_ipc.TestSprint03CLIIntegrity.test_cli04_corrupt_and_partial_json_recovery_and_path_precedence",
        "tests.test_sprint01_config_transport.TestSprint01ResilientLoopbackTransport.test_net10_fast_shutdown_under_long_timeouts_no_resource_warnings",
    ),
)

DISCOVER_SUITE_TARGETS: Tuple[str, ...] = tuple(
    t for batch in DISCOVER_WORKER_BATCHES for t in batch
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


def _partition_snake(items: List[str], num_buckets: int) -> List[List[str]]:
    """Distribute longest-first sorted items in snake order across num_buckets."""
    k = max(1, min(num_buckets, len(items)))
    buckets: List[List[str]] = [[] for _ in range(k)]
    for idx, item in enumerate(items):
        cycle = idx // k
        pos = idx % k
        bucket_idx = pos if (cycle % 2 == 0) else (k - 1 - pos)
        buckets[bucket_idx].append(item)
    return [b for b in buckets if b]


def run_batches_parallel(
    batches: Sequence[Sequence[str]],
    timeout: float = 55.0,
) -> Dict[str, Optional[str]]:
    """Run pre-grouped target batches concurrently in isolated python3 workers."""
    non_empty = [list(b) for b in batches if b]
    results: Dict[str, Optional[str]] = {}
    if not non_empty:
        return results

    env = os.environ.copy()
    env[DIRECT_ENV_VAR] = "1"
    env.setdefault("LIFX_LOOPBACK_ONLY", "1")
    lock = threading.Lock()

    def _run_batch(batch: List[str]) -> None:
        batch_out: Dict[str, Optional[str]] = {}
        try:
            res = subprocess.run(
                [sys.executable, "-W", "error::ResourceWarning", "-m", "tests._parallel"] + batch,
                cwd=ROOT_DIR,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=timeout,
            )
            parsed = None
            for line in reversed(res.stdout.splitlines()):
                if line.startswith(_JSON_MARKER):
                    parsed = json.loads(line[len(_JSON_MARKER):])
                    break
            if isinstance(parsed, dict):
                for t in batch:
                    batch_out[t] = parsed.get(t, f"Worker omitted result for {t}\n{res.stderr}".strip())
            else:
                msg = (
                    f"Parallel batch worker exited {res.returncode} without summary:\n"
                    f"{res.stdout}\n{res.stderr}"
                ).strip()
                for t in batch:
                    batch_out[t] = msg
        except Exception as exc:
            for t in batch:
                batch_out[t] = f"Parallel batch worker failed for {t}: {exc}"
        with lock:
            results.update(batch_out)

    threads = [threading.Thread(target=_run_batch, args=(b,), daemon=True) for b in non_empty]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=timeout + 5.0)
    return results


def run_targets_parallel(
    targets: Iterable[str],
    max_workers: int = 4,
    timeout: float = 55.0,
) -> Dict[str, Optional[str]]:
    """Run full dotted unittest targets in batched parallel child python3 processes.

    Returns dict mapping target -> None on pass, or error output string on failure.
    """
    target_list = list(targets)
    if not target_list:
        return {}
    batches = _partition_snake(target_list, max(1, int(max_workers)))
    return run_batches_parallel(batches, timeout=timeout)


def pre_run_module(module_name: str, module_targets: Iterable[str], max_workers: int = 4) -> None:
    """Populate `_GLOBAL_RESULTS` via the full-discover 5-lane pool once, or this module's pool."""
    global _DISCOVER_RAN
    if is_direct_worker():
        return
    if is_full_discover_run():
        if not _DISCOVER_RAN:
            _DISCOVER_RAN = True
            _GLOBAL_RESULTS.update(run_batches_parallel(DISCOVER_WORKER_BATCHES))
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


def _worker_main(argv: List[str]) -> int:
    if ROOT_DIR not in sys.path:
        sys.path.insert(0, ROOT_DIR)
    loader = unittest.TestLoader()
    outcomes: Dict[str, Optional[str]] = {}
    any_fail = False
    for target in argv:
        try:
            suite = loader.loadTestsFromName(target)
            result = unittest.TestResult()
            suite.run(result)
            gc.collect()
            if result.wasSuccessful():
                outcomes[target] = None
            else:
                any_fail = True
                parts = [tb for _tc, tb in result.failures] + [tb for _tc, tb in result.errors]
                outcomes[target] = "\n".join(parts).strip() or f"Test {target} failed"
        except Exception as exc:
            any_fail = True
            outcomes[target] = f"Failed to execute {target}: {exc}"
    sys.stdout.write("\n" + _JSON_MARKER + json.dumps(outcomes) + "\n")
    sys.stdout.flush()
    return 1 if any_fail else 0


if __name__ == "__main__":
    raise SystemExit(_worker_main(sys.argv[1:]))
