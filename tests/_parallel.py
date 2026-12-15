"""
Stdlib-only decorator-driven 2-phase work-stealing test pre-runner.

Phase 1 discovers all pooled unittest methods dynamically (any test invoking
`consume_pre_run` without `@solo_timing`), packs `@fork_heavy` tests first with
bounded concurrency (1 at t=0..0.6s, max 2 steady-state), and joins all child
workers strictly before Phase 2 lets unittest execute `@solo_timing` wire-rate
and jitter tests completely solo.
"""

import gc
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from typing import Dict, Iterable, List, Optional, Set, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DIRECT_ENV_VAR = "LIFX_TEST_DIRECT"
_JSON_MARKER = "__PARALLEL_BATCH_JSON__:"

_GLOBAL_RESULTS: Dict[str, Optional[str]] = {}
_DISCOVER_RAN: bool = False


def solo_timing(fn):
    """Mark a test method as timing/wire-jitter sensitive (always runs solo in Phase 2)."""
    fn._solo_timing = True
    return fn


def fork_heavy(fn=None, *, priority: int = 100):
    """Mark a multi-subprocess test for staggered concurrency and earliest scheduling."""
    def _wrap(func):
        func._fork_heavy = True
        func._parallel_priority = int(priority)
        return func
    return _wrap(fn) if fn is not None else _wrap


def parallel_priority(priority: int = 50):
    """Hint scheduling order (higher values start earlier for optimal work-stealing packing)."""
    def _wrap(func):
        func._parallel_priority = int(priority)
        return func
    return _wrap


def is_direct_worker() -> bool:
    return os.environ.get(DIRECT_ENV_VAR) == "1"


def _qualified_module(mod_name: str) -> str:
    return mod_name if mod_name.startswith("tests.") else f"tests.{mod_name}"


def is_full_discover_run() -> bool:
    """Return True only for unfiltered `python3 -m unittest discover ...` (honors -p and -k)."""
    if is_direct_worker():
        return False
    args = sys.argv[1:]
    if "discover" not in args:
        return False
    for a in args:
        if a in ("-p", "--pattern", "-k") or a.startswith("--pattern=") or a.startswith("-k"):
            return False
    return True


def should_pre_run_module(module_name: str) -> bool:
    """Return True when running the full module (not a single class/method or -k filter)."""
    if is_direct_worker():
        return False
    for a in sys.argv[1:]:
        if a == "-k" or a.startswith("-k"):
            return False
    prefixes = (f"{module_name}.", f"{_qualified_module(module_name)}.")
    for arg in sys.argv[1:]:
        if any(arg.startswith(p) for p in prefixes):
            return False
    return True


def _iter_test_cases(suite) -> Iterable[unittest.TestCase]:
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            for sub in _iter_test_cases(item):
                yield sub
        elif isinstance(item, unittest.TestCase):
            yield item


def discover_parallel_targets(module_name: Optional[str] = None) -> Tuple[List[str], Set[str]]:
    """Dynamically discover all pooled test targets and fork-heavy tags via unittest loader."""
    loader = unittest.TestLoader()
    if module_name is None:
        suite = loader.discover(os.path.join(ROOT_DIR, "tests"), top_level_dir=ROOT_DIR)
    else:
        suite = loader.loadTestsFromName(_qualified_module(module_name))

    scored: List[Tuple[int, str]] = []
    fork_set: Set[str] = set()
    seen: Set[str] = set()

    for case in _iter_test_cases(suite):
        method_name = getattr(case, "_testMethodName", "")
        fn = getattr(case.__class__, method_name, None)
        if fn is None:
            continue
        if getattr(fn, "_solo_timing", False):
            continue
        code = getattr(fn, "__code__", None)
        if code is None or "consume_pre_run" not in code.co_names:
            continue
        dotted = f"{_qualified_module(case.__class__.__module__)}.{case.__class__.__name__}.{method_name}"
        if dotted in seen:
            continue
        seen.add(dotted)
        is_fh = bool(getattr(fn, "_fork_heavy", False))
        prio = int(getattr(fn, "_parallel_priority", 100 if is_fh else 10))
        if is_fh:
            fork_set.add(dotted)
        scored.append((prio, dotted))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [t for _, t in scored], fork_set


def run_targets_parallel(
    targets: Iterable[str],
    max_workers: int = 5,
    timeout: float = 55.0,
    fork_heavy_targets: Optional[Set[str]] = None,
) -> Dict[str, Optional[str]]:
    """Run dotted unittest targets using dynamic work-stealing across persistent child workers."""
    target_list = list(targets)
    if not target_list:
        return {}
    fh_set = set(fork_heavy_targets or ())

    env = os.environ.copy()
    env[DIRECT_ENV_VAR] = "1"
    env.setdefault("LIFX_LOOPBACK_ONLY", "1")

    num_workers = max(1, min(int(max_workers), len(target_list)))
    fork_pending = [t for t in target_list if t in fh_set]
    light_pending = [t for t in target_list if t not in fh_set]
    active_fork = [0]
    t_pool_start = time.monotonic()

    results: Dict[str, Optional[str]] = {}
    lock = threading.Lock()
    deadline = t_pool_start + timeout

    def _pop_next() -> Optional[str]:
        with lock:
            elapsed = time.monotonic() - t_pool_start
            # Stagger fork-heavy multi-subprocess tests (1 at t<0.6s, max 2 steady-state)
            # to prevent cold-start fork saturation on 4-core hosts.
            fork_cap = 1 if elapsed < 0.6 else 2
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
        if target in fh_set:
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
    # Strict Phase 1 barrier: every parallel child worker exits before Phase 2 solo tests run
    for th in threads:
        th.join(timeout=timeout + 5.0)

    for t in target_list:
        if t not in results:
            results[t] = f"Parallel pool did not produce result for {t}"
    return results


def pre_run_module(
    module_name: str,
    module_targets: Optional[Iterable[str]] = None,
    max_workers: int = 4,
) -> None:
    """Run Phase 1 dynamic parallel pool once on full discover, or for a single module."""
    global _DISCOVER_RAN
    if is_direct_worker():
        return
    if is_full_discover_run():
        if not _DISCOVER_RAN:
            _DISCOVER_RAN = True
            targets, fh_set = discover_parallel_targets(module_name=None)
            _GLOBAL_RESULTS.update(
                run_targets_parallel(targets, max_workers=6, fork_heavy_targets=fh_set)
            )
        return
    if should_pre_run_module(module_name):
        if module_targets is None:
            targets, fh_set = discover_parallel_targets(module_name=module_name)
        else:
            targets, fh_set = list(module_targets), set()
        pending = [t for t in targets if t not in _GLOBAL_RESULTS]
        if pending:
            _GLOBAL_RESULTS.update(
                run_targets_parallel(pending, max_workers=max_workers, fork_heavy_targets=fh_set)
            )


def consume_pre_run(case: unittest.TestCase) -> bool:
    """If `case` was pre-run in Phase 1, assert its outcome and return True."""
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
