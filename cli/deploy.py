"""
Deployment & Process Orchestration Manager for LIFX Lighting Studio (L4).

Handles:
  - Detecting active LIFX LAN streamers (live TUIs, CLI play/orchestrate,
    detached daemons, standalone scripts, `-m` module invocations, LaunchAgents)
  - Bidirectional flock-backed live ownership markers + cross-process UDP 56700 mutex
  - Verified-PID batched SIGTERM -> SIGKILL stop escalation & accurate state cleanup
  - Self-owned daemon runtime state (LaunchAgent & KeepAlive parity) with IPC readiness poll
  - Generating, atomically installing, and uninstalling persistent macOS LaunchAgents
"""

import fcntl
import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import time
from typing import Dict, List, Optional, Set, Tuple

from lib.runtime_io import (
    LiveOwnershipError,
    ROOT_DIR,
    RUNTIME_DIR,
    UdpMutexLock,
    atomic_write_bytes as _atomic_write_bytes,
    atomic_write_json as _atomic_write_json,
    atomic_write_text as _atomic_write_text,
    get_live_owners_dir,
    get_log_file,
    get_pid_file,
    get_runtime_dir,
    get_sock_pointer_file,
    get_state_file,
    is_isolated_runtime,
    resolve_ipc_socket_path,
    resolve_isolated_flag,
)

PID_FILE = os.path.join(RUNTIME_DIR, "studio.pid")
STATE_FILE = os.path.join(RUNTIME_DIR, "studio.state.json")
LOG_FILE = os.path.join(RUNTIME_DIR, "studio.log")
CLI_ENTRY = os.path.join(ROOT_DIR, "cli", "studio_cli.py")

STUDIO_AGENT_LABEL = "com.lifx-lighting-studio.fx"
LEGACY_AGENT_LABEL = "com.theneonblvck.ragga-dub-streamer"
LAUNCH_AGENTS_DIR = os.path.expanduser("~/Library/LaunchAgents")
STUDIO_PLIST_PATH = os.path.join(LAUNCH_AGENTS_DIR, f"{STUDIO_AGENT_LABEL}.plist")
LEGACY_PLIST_PATH = os.path.join(LAUNCH_AGENTS_DIR, f"{LEGACY_AGENT_LABEL}.plist")
AGENT_LOG_PATH = os.path.expanduser("~/Library/Logs/lifx-lighting-studio.log")

_SCRIPT_STREAMER_SUFFIXES = (
    "effects/solstice.py",
    "effects/bioluminescence.py",
    "effects/aurora_curtain.py",
    "effects/pendulum_loom.py",
    "effects/monsoon_glass.py",
    "effects/stained_prism.py",
    "effects/zen_tide.py",
    "effects/studio.py",
    "effects/afterglow.py",
    "effects/morning.py",
    "effects/night_sky.py",
    "effects/night-sky.py",
)

STREAMER_SIGNATURES = _SCRIPT_STREAMER_SUFFIXES + (
    "ragga_dub_daemon.py",
    "cli/studio_cli.py play",
    "cli/studio_cli.py orchestrate",
    "cli/studio_cli.py _daemon",
)

_STUDIO_GLOBAL_VALUE_FLAGS = {"--preset", "--variant", "--playlist", "--fps", "--device"}
_STUDIO_GLOBAL_BOOL_FLAGS = {"--live", "--preview", "--takeover"}
_NON_STREAMING_SUBCOMMANDS = {
    "list",
    "status",
    "preset",
    "playlist",
    "deploy",
    "wizard",
    "ctl",
    "control",
}
_PYTHON_VALUE_FLAGS = {"-W", "-X"}
_SHELL_WRAPPERS = {"env", "bash", "sh", "zsh"}
_SUBPROC_TIMEOUT = 3.0
_DETACHED_PROCS: List[subprocess.Popen] = []


def _reap_detached_procs(target_pids: Optional[set] = None):
    """Reap finished detached Popen children so neither zombies nor ResourceWarnings linger."""
    alive = []
    for p in _DETACHED_PROCS:
        if target_pids is not None and p.pid in target_pids:
            try:
                p.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                pass
        if p.poll() is None:
            alive.append(p)
    _DETACHED_PROCS[:] = alive


def _current_uid() -> int:
    return os.getuid()


def _pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    try:
        st = subprocess.check_output(
            ["/bin/ps", "-p", str(pid), "-o", "stat="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=_SUBPROC_TIMEOUT,
        ).strip()
        if not st or st.startswith("Z"):
            return False
    except Exception:
        pass
    return True


def _alive_pids_batch(pids: List[int]) -> Set[int]:
    """Check liveness of multiple PIDs in a single /bin/ps call (excluding zombies)."""
    candidates: List[int] = []
    for pid in pids:
        if not isinstance(pid, int) or pid <= 0:
            continue
        try:
            os.kill(pid, 0)
            candidates.append(pid)
        except PermissionError:
            candidates.append(pid)
        except OSError:
            pass
    if not candidates:
        return set()
    try:
        out = subprocess.check_output(
            ["/bin/ps", "-p", ",".join(str(p) for p in candidates), "-o", "pid=,stat="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=_SUBPROC_TIMEOUT,
        )
        alive: Set[int] = set()
        for line in out.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) < 2:
                continue
            try:
                pid_val = int(parts[0])
            except ValueError:
                continue
            stat_str = parts[1].strip()
            if stat_str and not stat_str.startswith("Z"):
                alive.add(pid_val)
        return alive
    except Exception:
        return set(candidates)


def _read_pid_command(pid: int) -> Optional[str]:
    if not _pid_alive(pid):
        return None
    try:
        out = subprocess.check_output(
            ["/bin/ps", "-p", str(pid), "-o", "command="],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=_SUBPROC_TIMEOUT,
        ).strip()
        return out if out else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Flock-Backed Live Ownership Markers + Cross-Process UDP 56700 Mutex
# ---------------------------------------------------------------------------


class LiveOwnerLock:
    """Per-process ownership marker + exclusive cross-process UDP 56700 flock mutex."""

    def __init__(
        self,
        kind: str = "studio-tui",
        runtime_dir: Optional[str] = None,
        command: Optional[str] = None,
        isolated: Optional[bool] = None,
    ):
        self.kind = kind
        self.runtime_dir = get_runtime_dir(runtime_dir)
        self.isolated = isolated
        self.pid = os.getpid()
        self.command = command or _read_pid_command(self.pid) or " ".join(sys.argv)
        self.path = os.path.join(get_live_owners_dir(self.runtime_dir), f"{self.pid}.json")
        self._fh = None
        self._udp_mutex = UdpMutexLock(kind=kind, runtime_dir=self.runtime_dir, isolated=isolated)
        self.live = False

    def set_live(self, live: bool):
        want_live = bool(live)
        if want_live:
            self._udp_mutex.acquire()

        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        if self._fh is None:
            fd_open = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
            fh = os.fdopen(fd_open, "r+b", buffering=0)
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                fh.close()
                if want_live:
                    self._udp_mutex.release()
                raise
            self._fh = fh

        self.live = want_live
        payload = {
            "pid": self.pid,
            "kind": self.kind,
            "live": self.live,
            "command": self.command,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        # Write full bytes before ftruncate so concurrent readers never observe an empty file
        raw = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        fd = self._fh.fileno()
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, raw)
        os.ftruncate(fd, len(raw))

        if not want_live:
            self._udp_mutex.release()

    def release(self):
        self._udp_mutex.release()
        fh = self._fh
        self._fh = None
        self.live = False
        if fh is not None:
            try:
                try:
                    os.unlink(self.path)
                except OSError:
                    pass
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
            finally:
                try:
                    fh.close()
                except OSError:
                    pass

    def __enter__(self) -> "LiveOwnerLock":
        return self

    def __exit__(self, _exc_type, _exc, _tb):
        self.release()


def _read_live_owner_records(runtime_dir: Optional[str] = None, prune_stale: bool = True) -> Dict[int, dict]:
    """Read active flock-held live owner markers; prune unlocked/dead stale markers."""
    owners_dir = get_live_owners_dir(runtime_dir)
    if not os.path.isdir(owners_dir):
        return {}
    records: Dict[int, dict] = {}
    try:
        entries = os.listdir(owners_dir)
    except OSError:
        return {}

    for fname in entries:
        if not fname.endswith(".json"):
            continue
        full = os.path.join(owners_dir, fname)
        raw = ""
        try:
            with open(full, "rb") as probe:
                try:
                    fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    try:
                        fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
                    if prune_stale:
                        try:
                            os.unlink(full)
                        except OSError:
                            pass
                    continue
                except BlockingIOError:
                    pass
                raw = probe.read().decode("utf-8", errors="replace").strip()
                if not raw:
                    time.sleep(0.005)
                    probe.seek(0)
                    raw = probe.read().decode("utf-8", errors="replace").strip()
        except OSError:
            continue

        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        pid = data.get("pid")
        if not isinstance(pid, int) or not _pid_alive(pid):
            continue
        records[pid] = data
    return records


# ---------------------------------------------------------------------------
# Strict Process Command Classification & PID Identity Verification
# ---------------------------------------------------------------------------


def _is_python_executable(token: str) -> bool:
    base = os.path.basename(token).lower()
    return base == "python" or base.startswith("python3") or base.startswith("python2")


def _normalize_path_token(token: str) -> str:
    return token.replace("\\", "/")


def _classify_module_name(mod_name: str) -> Optional[str]:
    clean = mod_name.strip()
    if clean in ("cli.studio_cli", "studio_cli"):
        return "studio_cli"
    if clean == "ragga_dub_daemon":
        return "legacy_daemon"
    if clean.startswith("effects."):
        leaf = clean.split(".", 1)[1]
        if f"effects/{leaf}.py" in _SCRIPT_STREAMER_SUFFIXES:
            return "fx_script"
    return None


def classify_streamer_command(cmd: str) -> Optional[str]:
    """Classify a process command string as a live LIFX streamer kind or None.

    Returns one of: 'studio-daemon', 'studio-tui', 'legacy-daemon', 'fx-script', or None.
    Supports both script paths and `python3 -m <module>` invocations; excludes non-streaming
    CLI subcommands, '--preview', '--dry-run', '--list', and '--help'.
    """
    if not cmd or not cmd.strip():
        return None
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    if not tokens:
        return None

    idx = 0
    while idx < len(tokens):
        base = os.path.basename(tokens[idx]).lower()
        if base in _SHELL_WRAPPERS:
            idx += 1
            while idx < len(tokens) and (tokens[idx].startswith("-") or "=" in tokens[idx]):
                idx += 1
            continue
        break
    if idx >= len(tokens):
        return None

    exe = tokens[idx]
    exe_base = os.path.basename(exe).lower()
    is_launcher = exe_base == "lifx-studio"
    is_python = _is_python_executable(exe)
    if not is_launcher and not is_python:
        return None

    script_kind: Optional[str] = None
    if is_launcher:
        script_kind = "studio_cli"
        rest = tokens[idx + 1 :]
    else:
        i = idx + 1
        rest = []
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--":
                i += 1
                break
            if tok == "-c":
                return None
            if tok == "-m":
                if i + 1 >= len(tokens):
                    return None
                script_kind = _classify_module_name(tokens[i + 1])
                rest = tokens[i + 2 :]
                break
            if tok.startswith("-m") and len(tok) > 2:
                script_kind = _classify_module_name(tok[2:])
                rest = tokens[i + 1 :]
                break
            if tok in _PYTHON_VALUE_FLAGS:
                i += 2
                continue
            if tok.startswith("-W") or tok.startswith("-X"):
                i += 1
                continue
            if tok.startswith("-"):
                i += 1
                continue
            break

        if script_kind is None:
            if i >= len(tokens):
                return None
            script = _normalize_path_token(tokens[i])
            rest = tokens[i + 1 :]
            if script.endswith("cli/studio_cli.py") or script == "studio_cli.py":
                script_kind = "studio_cli"
            elif script.endswith("ragga_dub_daemon.py") or os.path.basename(script) == "ragga_dub_daemon.py":
                script_kind = "legacy_daemon"
            elif any(script.endswith(suf) for suf in _SCRIPT_STREAMER_SUFFIXES):
                script_kind = "fx_script"
            else:
                return None

    for tok in rest:
        if tok in ("--dry-run", "--list", "-h", "--help"):
            return None

    if script_kind == "legacy_daemon":
        return "legacy-daemon"
    if script_kind == "fx_script":
        return None if "--preview" in rest else "fx-script"

    has_preview = False
    subcmd = None
    j = 0
    while j < len(rest):
        tok = rest[j]
        if tok == "--":
            j += 1
            if j < len(rest):
                subcmd = rest[j]
            break
        if tok == "--preview":
            has_preview = True
            j += 1
            continue
        if tok in _STUDIO_GLOBAL_BOOL_FLAGS:
            j += 1
            continue
        if tok in _STUDIO_GLOBAL_VALUE_FLAGS:
            j += 2
            continue
        if "=" in tok and tok.split("=", 1)[0] in _STUDIO_GLOBAL_VALUE_FLAGS:
            j += 1
            continue
        if tok.startswith("-"):
            j += 1
            continue
        subcmd = tok
        break

    if subcmd == "_daemon":
        return "studio-daemon"
    if subcmd in ("play", "orchestrate"):
        return None if "--preview" in rest else "fx-script"
    if subcmd in _NON_STREAMING_SUBCOMMANDS:
        return None
    if subcmd is None:
        return None if has_preview else "studio-tui"
    return None


def verify_streamer_pid(
    pid: int,
    expected_kind: Optional[str] = None,
    runtime_dir: Optional[str] = None,
) -> Optional[str]:
    """Verify a PID is alive and genuinely represents a LIFX streamer (prevents PID-reuse kills)."""
    cmd = _read_pid_command(pid)
    if not cmd:
        return None

    kind = classify_streamer_command(cmd)
    if kind is not None:
        if expected_kind is None or kind == expected_kind:
            return cmd

    owners = _read_live_owner_records(runtime_dir=runtime_dir, prune_stale=False)
    rec = owners.get(pid)
    if rec and rec.get("live") is True:
        rec_cmd = str(rec.get("command") or "").strip()
        rec_kind = str(rec.get("kind") or "studio-tui")
        if rec_cmd and rec_cmd == cmd and (expected_kind is None or rec_kind == expected_kind):
            return cmd

    return None


def _read_tracked_pid(runtime_dir: Optional[str] = None) -> Optional[int]:
    pid_file = get_pid_file(runtime_dir)
    if not os.path.exists(pid_file):
        return None
    try:
        with open(pid_file, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
        return int(raw) if raw.isdigit() else None
    except OSError:
        return None


def scan_running_streamers(
    exclude_pid: Optional[int] = None,
    runtime_dir: Optional[str] = None,
    ps_lines: Optional[List[str]] = None,
    isolated: Optional[bool] = None,
) -> List[dict]:
    """Return active local processes streaming to LIFX LAN fixtures."""
    my_pid = os.getpid() if exclude_pid is None else exclude_pid
    eff_isolated = resolve_isolated_flag(runtime_dir, isolated) if ps_lines is None else False
    rdir = get_runtime_dir(runtime_dir)
    real_rdir = os.path.realpath(rdir)
    owners = _read_live_owner_records(runtime_dir=runtime_dir, prune_stale=True)

    tracked_pids = set(owners.keys())
    if eff_isolated:
        tpid = _read_tracked_pid(runtime_dir)
        if tpid is not None:
            tracked_pids.add(tpid)
        st = _read_raw_daemon_state(runtime_dir)
        if isinstance(st, dict) and isinstance(st.get("pid"), int):
            tracked_pids.add(st["pid"])

    if ps_lines is None:
        try:
            out = subprocess.check_output(
                ["/bin/ps", "-axo", "pid=,ppid=,etime=,command="],
                text=True,
                stderr=subprocess.DEVNULL,
                timeout=_SUBPROC_TIMEOUT,
            )
            lines = out.splitlines()
        except Exception:
            lines = []
    else:
        lines = list(ps_lines)

    found_by_pid: Dict[int, dict] = {}
    ps_info_by_pid: Dict[int, Tuple[int, str, str]] = {}

    for line in lines:
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        etime, cmd = parts[2], parts[3]
        ps_info_by_pid[pid] = (ppid, etime, cmd)
        if pid == my_pid:
            continue

        if eff_isolated:
            if pid not in tracked_pids and rdir not in cmd and real_rdir not in cmd:
                continue

        owner = owners.get(pid)
        if owner is not None:
            if owner.get("live") is False:
                continue
            if owner.get("live") is True:
                found_by_pid[pid] = {
                    "pid": pid,
                    "ppid": ppid,
                    "etime": etime,
                    "kind": str(owner.get("kind") or "studio-tui"),
                    "command": cmd,
                }
                continue

        kind = classify_streamer_command(cmd)
        if kind is not None:
            found_by_pid[pid] = {
                "pid": pid,
                "ppid": ppid,
                "etime": etime,
                "kind": kind,
                "command": cmd,
            }

    for pid, owner in owners.items():
        if pid == my_pid or pid in found_by_pid or owner.get("live") is not True:
            continue
        ppid, etime, cmd = ps_info_by_pid.get(pid, (0, "00:00", str(owner.get("command") or "")))
        found_by_pid[pid] = {
            "pid": pid,
            "ppid": ppid,
            "etime": etime,
            "kind": str(owner.get("kind") or "studio-tui"),
            "command": cmd,
        }

    return [found_by_pid[p] for p in sorted(found_by_pid.keys())]


# ---------------------------------------------------------------------------
# LaunchAgent & Self-Owned Daemon State Management
# ---------------------------------------------------------------------------


def launchagent_status() -> Dict[str, dict]:
    """Inspect loaded launchd jobs and plist files for studio and legacy LIFX agents."""
    loaded = {}
    try:
        out = subprocess.check_output(
            ["/bin/launchctl", "list"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=_SUBPROC_TIMEOUT,
        )
        for line in out.splitlines():
            cols = line.split("\t")
            if len(cols) >= 3:
                pid_s, exit_s, label = cols[0].strip(), cols[1].strip(), cols[2].strip()
                if label in (STUDIO_AGENT_LABEL, LEGACY_AGENT_LABEL):
                    loaded[label] = {
                        "loaded": True,
                        "pid": int(pid_s) if pid_s.isdigit() else None,
                        "last_exit": exit_s,
                    }
    except Exception:
        pass

    result = {}
    for label, path in ((STUDIO_AGENT_LABEL, STUDIO_PLIST_PATH), (LEGACY_AGENT_LABEL, LEGACY_PLIST_PATH)):
        info = loaded.get(label, {"loaded": False, "pid": None, "last_exit": None})
        info["plist_exists"] = os.path.exists(path)
        info["plist_path"] = path
        result[label] = info
    return result


def _read_raw_daemon_state(runtime_dir: Optional[str] = None) -> Optional[dict]:
    state_file = get_state_file(runtime_dir)
    if not os.path.exists(state_file):
        return None
    try:
        with open(state_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def read_daemon_state(runtime_dir: Optional[str] = None) -> Optional[dict]:
    state = _read_raw_daemon_state(runtime_dir)
    if state is None:
        return None
    pid = state.get("pid")
    alive = False
    if isinstance(pid, int) and pid > 0:
        alive = verify_streamer_pid(pid, expected_kind="studio-daemon", runtime_dir=runtime_dir) is not None
    state["alive"] = alive
    state["running"] = alive
    return state


def write_daemon_runtime_state(
    mode: str,
    target_name: str,
    variant: Optional[str] = None,
    modifiers: Optional[dict] = None,
    fps: float = 20.0,
    device: str = "all",
    loop: bool = True,
    runtime_dir: Optional[str] = None,
    sock_path: Optional[str] = None,
    pid: Optional[int] = None,
) -> dict:
    """Atomically write self-owned studio.pid + studio.state.json (parity for daemon & LaunchAgent)."""
    rdir = get_runtime_dir(runtime_dir)
    os.makedirs(rdir, exist_ok=True)
    eff_pid = os.getpid() if pid is None else int(pid)
    eff_sock = sock_path or resolve_ipc_socket_path(rdir)
    state = {
        "pid": eff_pid,
        "running": True,
        "alive": True,
        "mode": mode,
        "target": target_name,
        "variant": variant,
        "modifiers": modifiers or {},
        "fps": fps,
        "device": device,
        "loop": bool(loop),
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "log_file": get_log_file(rdir),
        "socket": eff_sock,
    }
    _atomic_write_json(get_state_file(rdir), state)
    _atomic_write_text(get_pid_file(rdir), f"{eff_pid}\n")
    return state


def _cleanup_dead_socket(runtime_dir: Optional[str] = None):
    candidates: List[str] = [resolve_ipc_socket_path(runtime_dir)]
    ptr = get_sock_pointer_file(runtime_dir)
    pointed = ""
    if os.path.exists(ptr):
        try:
            with open(ptr, "r", encoding="utf-8") as fh:
                pointed = fh.read().strip()
            if pointed and pointed not in candidates:
                candidates.append(pointed)
        except OSError:
            pass

    for sock_path in candidates:
        if not os.path.lexists(sock_path):
            continue
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.15)
        try:
            probe.connect(sock_path)
            return  # Active listener — leave socket and pointer alone
        except OSError:
            try:
                os.unlink(sock_path)
            except OSError:
                pass
        finally:
            try:
                probe.close()
            except OSError:
                pass

    if os.path.exists(ptr) and (not pointed or not os.path.exists(pointed)):
        try:
            os.unlink(ptr)
        except OSError:
            pass


def mark_daemon_stopped(runtime_dir: Optional[str] = None, only_if_pid: Optional[int] = None):
    """Clear stale studio.pid, remove dead socket/pointer, and update studio.state.json."""
    pid_file = get_pid_file(runtime_dir)
    state_file = get_state_file(runtime_dir)
    tracked_pid = _read_tracked_pid(runtime_dir)
    state = _read_raw_daemon_state(runtime_dir)
    state_pid = state.get("pid") if isinstance(state, dict) else None

    if only_if_pid is not None:
        if tracked_pid != only_if_pid and state_pid != only_if_pid:
            return

    if os.path.exists(pid_file):
        if only_if_pid is None or tracked_pid == only_if_pid:
            try:
                os.unlink(pid_file)
            except OSError:
                pass

    _cleanup_dead_socket(runtime_dir=runtime_dir)

    if isinstance(state, dict):
        if only_if_pid is None or state_pid == only_if_pid:
            state["pid"] = None
            state["running"] = False
            state["alive"] = False
            state["stopped_at"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            try:
                _atomic_write_json(state_file, state)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Conflict Stopping (Verified PIDs + Batched Poll + SIGTERM -> SIGKILL)
# ---------------------------------------------------------------------------


def _bootout_agent(label: str) -> bool:
    uid = _current_uid()
    try:
        res = subprocess.run(
            ["/bin/launchctl", "bootout", f"gui/{uid}/{label}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=_SUBPROC_TIMEOUT,
        )
        return res.returncode == 0
    except Exception:
        return False


def stop_conflicting_streamers(
    exclude_pid: Optional[int] = None,
    unload_agents: bool = True,
    runtime_dir: Optional[str] = None,
    grace_timeout: float = 1.5,
    kill_timeout: float = 0.6,
    isolated: Optional[bool] = None,
) -> List[str]:
    """Gracefully stop verified LIFX streamers, escalating stubborn PIDs to SIGKILL."""
    actions: List[str] = []
    eff_isolated = resolve_isolated_flag(runtime_dir, isolated)

    if unload_agents and not eff_isolated:
        agents = launchagent_status()
        for label in (STUDIO_AGENT_LABEL, LEGACY_AGENT_LABEL):
            if agents[label]["loaded"]:
                _bootout_agent(label)
                actions.append(f"Unloaded LaunchAgent {label}")

    streamers = scan_running_streamers(exclude_pid=exclude_pid, runtime_dir=runtime_dir, isolated=eff_isolated)
    targets: Dict[int, dict] = {}
    for proc in streamers:
        pid = proc["pid"]
        if verify_streamer_pid(pid, runtime_dir=runtime_dir) is None:
            continue
        try:
            os.kill(pid, signal.SIGTERM)
            targets[pid] = proc
            actions.append(f"Stopped PID {pid} ({proc['kind']})")
        except OSError:
            pass

    if targets:
        target_list = list(targets.keys())
        deadline = time.monotonic() + max(0.05, float(grace_timeout))
        while time.monotonic() < deadline:
            _reap_detached_procs()
            if not _alive_pids_batch(target_list):
                break
            time.sleep(0.05)

        _reap_detached_procs()
        survivors = _alive_pids_batch(target_list)
        killed_pids: List[int] = []
        for pid in sorted(survivors):
            if verify_streamer_pid(pid, runtime_dir=runtime_dir) is None:
                continue
            try:
                os.kill(pid, signal.SIGKILL)
                killed_pids.append(pid)
                actions.append(f"Force-killed PID {pid} ({targets[pid]['kind']}) via SIGKILL")
            except OSError:
                pass

        if killed_pids:
            k_deadline = time.monotonic() + max(0.05, float(kill_timeout))
            while time.monotonic() < k_deadline:
                _reap_detached_procs()
                if not _alive_pids_batch(killed_pids):
                    break
                time.sleep(0.03)

        _reap_detached_procs(set(targets.keys()))
    else:
        _reap_detached_procs()

    tracked_pid = _read_tracked_pid(runtime_dir)
    if tracked_pid is not None and verify_streamer_pid(tracked_pid, expected_kind="studio-daemon", runtime_dir=runtime_dir) is None:
        mark_daemon_stopped(runtime_dir=runtime_dir)
    else:
        st = _read_raw_daemon_state(runtime_dir)
        if isinstance(st, dict):
            spid = st.get("pid")
            if not isinstance(spid, int) or verify_streamer_pid(spid, expected_kind="studio-daemon", runtime_dir=runtime_dir) is None:
                mark_daemon_stopped(runtime_dir=runtime_dir)
        else:
            _cleanup_dead_socket(runtime_dir=runtime_dir)

    return actions


# ---------------------------------------------------------------------------
# Detached Daemon & macOS LaunchAgent Deployment
# ---------------------------------------------------------------------------


def build_daemon_argv(
    mode: str,
    target_name: str,
    variant: Optional[str] = None,
    modifiers: Optional[dict] = None,
    fps: float = 20.0,
    device: str = "all",
    loop: bool = True,
) -> List[str]:
    """Construct the python3 ProgramArguments array for daemon / LaunchAgent execution."""
    argv = ["/usr/bin/python3", "-u", CLI_ENTRY, "_daemon", "--mode", mode, "--target", target_name]
    if variant:
        argv += ["--variant", str(variant)]
    if modifiers:
        argv += ["--modifiers-json", json.dumps(modifiers, separators=(",", ":"), allow_nan=False)]
    argv += ["--fps", str(fps), "--device", device]
    if not loop:
        argv.append("--once")
    return argv


def deploy_background_daemon(
    mode: str,
    target_name: str,
    variant: Optional[str] = None,
    modifiers: Optional[dict] = None,
    fps: float = 20.0,
    device: str = "all",
    loop: bool = True,
    stop_existing: bool = True,
    exclude_pid: Optional[int] = None,
    runtime_dir: Optional[str] = None,
    config_dir: Optional[str] = None,
    isolated: Optional[bool] = None,
    readiness_timeout: float = 4.0,
) -> Tuple[bool, str, Optional[int]]:
    """Launch a detached background FX streamer and poll IPC readiness until online."""
    from lib.daemon_ipc import query_daemon_telemetry

    rdir = get_runtime_dir(runtime_dir)
    os.makedirs(rdir, exist_ok=True)
    my_exclude = os.getpid() if exclude_pid is None else exclude_pid
    stopped = (
        stop_conflicting_streamers(exclude_pid=my_exclude, unload_agents=True, runtime_dir=rdir, isolated=isolated)
        if stop_existing
        else []
    )

    argv = build_daemon_argv(mode, target_name, variant=variant, modifiers=modifiers, fps=fps, device=device, loop=loop)
    log_file = get_log_file(rdir)
    pid_file = get_pid_file(rdir)
    state_file = get_state_file(rdir)

    child_env = os.environ.copy()
    if runtime_dir is not None or is_isolated_runtime(rdir):
        child_env["LIFX_RUNTIME_DIR"] = rdir
    if config_dir is not None:
        child_env["LIFX_CONFIG_DIR"] = os.path.abspath(config_dir)

    with open(log_file, "a", encoding="utf-8") as log_fh:
        log_fh.write(f"\n=== [{time.strftime('%Y-%m-%d %H:%M:%S')}] Starting daemon: {' '.join(argv)} ===\n")
        log_fh.flush()
        proc = subprocess.Popen(
            argv,
            cwd=ROOT_DIR,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=log_fh,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )

    deadline = time.monotonic() + max(0.5, float(readiness_timeout))
    ready = False
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False, f"Daemon exited immediately with code {proc.returncode}; inspect {log_file}", None
        telem = query_daemon_telemetry(runtime_dir=rdir, timeout=0.15)
        if telem and telem.get("pid") == proc.pid and os.path.exists(pid_file) and os.path.exists(state_file):
            ready = True
            break
        time.sleep(0.02)

    if proc.poll() is not None:
        return False, f"Daemon exited immediately with code {proc.returncode}; inspect {log_file}", None

    _reap_detached_procs()
    _DETACHED_PROCS.append(proc)

    if not ready:
        return False, f"Daemon PID {proc.pid} started but IPC did not become ready within {readiness_timeout:.1f}s; inspect {log_file}", None

    note = f" (cleared {len(stopped)} prior streamer)" if stopped else ""
    return True, f"Deployed background daemon PID {proc.pid} -> {mode}:{target_name}{note}", proc.pid


def build_launchagent_plist(
    mode: str,
    target_name: str,
    variant: Optional[str] = None,
    modifiers: Optional[dict] = None,
    fps: float = 20.0,
    device: str = "all",
    loop: bool = True,
) -> bytes:
    """Serialize a clean macOS LaunchAgent XML plist for persistent boot/keepalive streaming."""
    import plistlib

    plist_obj = {
        "Label": STUDIO_AGENT_LABEL,
        "ProgramArguments": build_daemon_argv(mode, target_name, variant=variant, modifiers=modifiers, fps=fps, device=device, loop=loop),
        "WorkingDirectory": ROOT_DIR,
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 3,
        "ProcessType": "Interactive",
        "StandardOutPath": AGENT_LOG_PATH,
        "StandardErrorPath": AGENT_LOG_PATH,
    }
    return plistlib.dumps(plist_obj, fmt=plistlib.FMT_XML)


def install_launchagent(
    mode: str,
    target_name: str,
    variant: Optional[str] = None,
    modifiers: Optional[dict] = None,
    fps: float = 20.0,
    device: str = "all",
    loop: bool = True,
    dry_run: bool = False,
    exclude_pid: Optional[int] = None,
    runtime_dir: Optional[str] = None,
    isolated: Optional[bool] = None,
) -> Tuple[bool, str]:
    """Atomically write and bootstrap ~/Library/LaunchAgents/com.lifx-lighting-studio.fx.plist."""
    plist_bytes = build_launchagent_plist(mode, target_name, variant=variant, modifiers=modifiers, fps=fps, device=device, loop=loop)
    if dry_run:
        return True, plist_bytes.decode("utf-8")

    my_exclude = os.getpid() if exclude_pid is None else exclude_pid
    stop_conflicting_streamers(exclude_pid=my_exclude, unload_agents=True, runtime_dir=runtime_dir, isolated=isolated)
    os.makedirs(LAUNCH_AGENTS_DIR, exist_ok=True)
    _atomic_write_bytes(STUDIO_PLIST_PATH, plist_bytes)

    uid = _current_uid()
    last_err = ""
    for attempt in range(3):
        try:
            res = subprocess.run(
                ["/bin/launchctl", "bootstrap", f"gui/{uid}", STUDIO_PLIST_PATH],
                capture_output=True,
                text=True,
                timeout=_SUBPROC_TIMEOUT,
            )
            if res.returncode == 0:
                return True, f"Installed & started LaunchAgent {STUDIO_AGENT_LABEL} -> {mode}:{target_name}"
            last_err = f"({res.returncode}): {res.stderr.strip()}"
        except Exception as exc:
            last_err = str(exc)
        if attempt < 2:
            time.sleep(0.1)
    return False, f"launchctl bootstrap failed {last_err}"


def uninstall_launchagent(remove_plist: bool = True) -> Tuple[bool, str]:
    _bootout_agent(STUDIO_AGENT_LABEL)
    if remove_plist and os.path.exists(STUDIO_PLIST_PATH):
        os.unlink(STUDIO_PLIST_PATH)
        return True, f"Unloaded and removed {STUDIO_PLIST_PATH}"
    return True, f"Unloaded {STUDIO_AGENT_LABEL}"
