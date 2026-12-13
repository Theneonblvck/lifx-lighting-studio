"""
Deployment & Process Orchestration Manager for LIFX Lighting Studio.

Handles:
  - Detecting active LIFX LAN streamers (including live TUIs, CLI play/orchestrate,
    detached daemons, standalone scripts, and macOS LaunchAgents) without false positives
  - Bidirectional flock-backed live ownership markers for safe preview vs live TUIs
  - Verified-PID graceful SIGTERM -> SIGKILL stop escalation and accurate state cleanup
  - Isolated runtime directory overrides (LIFX_RUNTIME_DIR) and macOS-safe AF_UNIX paths
  - Deploying detached background daemons (.runtime/studio.pid + studio.state.json + IPC)
  - Generating, installing, and uninstalling persistent macOS LaunchAgents
"""

import fcntl
import hashlib
import json
import os
import plistlib
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import time
from typing import Dict, List, Optional, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNTIME_DIR = os.path.join(ROOT_DIR, ".runtime")
PID_FILE = os.path.join(RUNTIME_DIR, "studio.pid")
STATE_FILE = os.path.join(RUNTIME_DIR, "studio.state.json")
LOG_FILE = os.path.join(RUNTIME_DIR, "studio.log")
SOCK_FILE = os.path.join(RUNTIME_DIR, "studio.sock")
CLI_ENTRY = os.path.join(ROOT_DIR, "cli", "studio_cli.py")

STUDIO_AGENT_LABEL = "com.lifx-lighting-studio.fx"
LEGACY_AGENT_LABEL = "com.theneonblvck.ragga-dub-streamer"
LAUNCH_AGENTS_DIR = os.path.expanduser("~/Library/LaunchAgents")
STUDIO_PLIST_PATH = os.path.join(LAUNCH_AGENTS_DIR, f"{STUDIO_AGENT_LABEL}.plist")
LEGACY_PLIST_PATH = os.path.join(LAUNCH_AGENTS_DIR, f"{LEGACY_AGENT_LABEL}.plist")
AGENT_LOG_PATH = os.path.expanduser("~/Library/Logs/lifx-lighting-studio.log")

STREAMER_SIGNATURES = (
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
    "ragga_dub_daemon.py",
    "cli/studio_cli.py play",
    "cli/studio_cli.py orchestrate",
    "cli/studio_cli.py _daemon",
)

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
_PYTHON_VALUE_FLAGS = {"-W", "-X", "-m"}
_SHELL_WRAPPERS = {"env", "bash", "sh", "zsh"}
_MAX_UNIX_SOCK_BYTES = 98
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


# ---------------------------------------------------------------------------
# Dynamic Runtime Paths & Isolation Helpers
# ---------------------------------------------------------------------------


def get_runtime_dir(runtime_dir: Optional[str] = None) -> str:
    """Resolve active runtime dir: explicit arg -> LIFX_RUNTIME_DIR -> repo .runtime/."""
    if runtime_dir:
        return os.path.abspath(runtime_dir)
    env_dir = os.environ.get("LIFX_RUNTIME_DIR", "").strip()
    if env_dir:
        return os.path.abspath(env_dir)
    return RUNTIME_DIR


def is_isolated_runtime(runtime_dir: Optional[str] = None) -> bool:
    """Return True when operating in a non-default isolated runtime directory."""
    resolved = os.path.realpath(get_runtime_dir(runtime_dir))
    default_real = os.path.realpath(RUNTIME_DIR)
    return resolved != default_real


def get_pid_file(runtime_dir: Optional[str] = None) -> str:
    return os.path.join(get_runtime_dir(runtime_dir), "studio.pid")


def get_state_file(runtime_dir: Optional[str] = None) -> str:
    return os.path.join(get_runtime_dir(runtime_dir), "studio.state.json")


def get_log_file(runtime_dir: Optional[str] = None) -> str:
    return os.path.join(get_runtime_dir(runtime_dir), "studio.log")


def get_live_owners_dir(runtime_dir: Optional[str] = None) -> str:
    return os.path.join(get_runtime_dir(runtime_dir), "live_owners")


def get_sock_pointer_file(runtime_dir: Optional[str] = None) -> str:
    return os.path.join(get_runtime_dir(runtime_dir), "studio.sock.path")


def resolve_ipc_socket_path(runtime_dir: Optional[str] = None) -> str:
    """Return a deterministic macOS-safe (<= 98 byte) AF_UNIX socket path."""
    if runtime_dir is None:
        env_sock = os.environ.get("LIFX_DAEMON_SOCK", "").strip()
        if env_sock:
            return env_sock
    rdir = get_runtime_dir(runtime_dir)
    real_dir = os.path.realpath(rdir)
    candidate = os.path.join(real_dir, "studio.sock")
    if len(candidate.encode("utf-8")) <= _MAX_UNIX_SOCK_BYTES:
        return candidate
    digest = hashlib.sha256(real_dir.encode("utf-8")).hexdigest()[:16]
    return f"/tmp/lifx-studio-{digest}.sock"


def _atomic_write_json(path: str, payload: dict):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, allow_nan=False)
            fh.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def _atomic_write_text(path: str, text: str):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".txt", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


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
    # Guard against unreaped zombies (state 'Z' in ps) without stealing caller waitpid status
    try:
        st = subprocess.check_output(
            ["/bin/ps", "-p", str(pid), "-o", "stat="],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        if not st or st.startswith("Z"):
            return False
    except Exception:
        pass
    return True


def _read_pid_command(pid: int) -> Optional[str]:
    if not _pid_alive(pid):
        return None
    try:
        out = subprocess.check_output(
            ["/bin/ps", "-p", str(pid), "-o", "command="],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return out if out else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Flock-Backed Live Ownership Markers (Bidirectional Preview <-> Live TUI)
# ---------------------------------------------------------------------------


class LiveOwnerLock:
    """Per-process flock-backed marker recording whether this process owns live UDP 56700."""

    def __init__(
        self,
        kind: str = "studio-tui",
        runtime_dir: Optional[str] = None,
        command: Optional[str] = None,
    ):
        self.kind = kind
        self.runtime_dir = get_runtime_dir(runtime_dir)
        self.pid = os.getpid()
        self.command = command or _read_pid_command(self.pid) or " ".join(sys.argv)
        self.path = os.path.join(get_live_owners_dir(self.runtime_dir), f"{self.pid}.json")
        self._fh = None
        self.live = False

    def set_live(self, live: bool):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        if self._fh is None:
            fh = open(self.path, "a+", encoding="utf-8")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                fh.close()
                raise
            self._fh = fh
        self.live = bool(live)
        payload = {
            "pid": self.pid,
            "kind": self.kind,
            "live": self.live,
            "command": self.command,
            "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        self._fh.seek(0)
        self._fh.truncate()
        json.dump(payload, self._fh)
        self._fh.write("\n")
        self._fh.flush()

    def release(self):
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
        try:
            with open(full, "rb") as probe:
                try:
                    fcntl.flock(probe.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    # Acquired lock => owning process is dead or released; stale file!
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


def classify_streamer_command(cmd: str) -> Optional[str]:
    """Classify a process command string as a live LIFX streamer kind or None.

    Returns one of: 'studio-daemon', 'studio-tui', 'legacy-daemon', 'fx-script', or None.
    Handles both '--flag value' and '--flag=value', rejects non-Python editors/tools,
    excludes non-streaming CLI subcommands, '--preview', '--dry-run', '--list', and '--help'.
    """
    if not cmd or not cmd.strip():
        return None
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        tokens = cmd.split()
    if not tokens:
        return None

    # Unwrap shell/env wrappers (e.g., `/usr/bin/env python3 ...`, `/bin/bash .../lifx-studio ...`)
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

    if is_launcher:
        script_kind = "studio_cli"
        rest = tokens[idx + 1 :]
    else:
        # Advance past Python interpreter options to find the executed script path
        i = idx + 1
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--":
                i += 1
                break
            if tok == "-c":
                # Inline python one-liner (not a script streamer)
                return None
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

    # Universal non-streaming flags across all scripts
    for tok in rest:
        if tok in ("--dry-run", "--list", "-h", "--help"):
            return None

    if script_kind == "legacy_daemon":
        return "legacy-daemon"
    if script_kind == "fx_script":
        if "--preview" in rest:
            return None
        return "fx-script"

    # Parse cli/studio_cli.py global options + optional subcommand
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
        if "--preview" in rest:
            return None
        return "fx-script"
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
    """Verify a PID is alive and genuinely represents a LIFX streamer (prevents PID-reuse kills).

    Returns the verified live command string, or None if dead / unrelated process.
    """
    cmd = _read_pid_command(pid)
    if not cmd:
        return None

    kind = classify_streamer_command(cmd)
    if kind is not None:
        if expected_kind is None or kind == expected_kind:
            return cmd

    # Also check active flock-held LiveOwnerLock(live=True) with matching command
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
) -> List[dict]:
    """Return active local processes streaming to LIFX LAN fixtures."""
    my_pid = os.getpid() if exclude_pid is None else exclude_pid
    isolated = is_isolated_runtime(runtime_dir) if ps_lines is None else False
    rdir = get_runtime_dir(runtime_dir)
    real_rdir = os.path.realpath(rdir)
    owners = _read_live_owner_records(runtime_dir=runtime_dir, prune_stale=True)

    tracked_pids = set(owners.keys())
    if isolated:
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

        # In isolated test mode, strictly scope to tracked PIDs or commands referencing runtime_dir
        if isolated:
            if pid not in tracked_pids and rdir not in cmd and real_rdir not in cmd:
                continue

        owner = owners.get(pid)
        if owner is not None:
            if owner.get("live") is False:
                # Explicitly stepped down to safe preview mode -> exclude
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

    # Include any flock-held LiveOwnerLock(live=True) not already present in ps_lines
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
# LaunchAgent & Daemon State Inspection
# ---------------------------------------------------------------------------


def launchagent_status() -> Dict[str, dict]:
    """Inspect loaded launchd jobs and plist files for studio and legacy LIFX agents."""
    loaded = {}
    try:
        out = subprocess.check_output(["/bin/launchctl", "list"], text=True, stderr=subprocess.DEVNULL)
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


def _cleanup_dead_socket(runtime_dir: Optional[str] = None):
    sock_path = resolve_ipc_socket_path(runtime_dir)
    if os.path.lexists(sock_path):
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.15)
        try:
            probe.connect(sock_path)
            # Active listener — leave socket alone!
            return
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
    ptr = get_sock_pointer_file(runtime_dir)
    if os.path.exists(ptr) and not os.path.exists(sock_path):
        try:
            os.unlink(ptr)
        except OSError:
            pass


def mark_daemon_stopped(runtime_dir: Optional[str] = None, only_if_pid: Optional[int] = None):
    """Clear stale studio.pid, remove dead socket, and update studio.state.json accurately."""
    pid_file = get_pid_file(runtime_dir)
    state_file = get_state_file(runtime_dir)
    tracked_pid = _read_tracked_pid(runtime_dir)
    state = _read_raw_daemon_state(runtime_dir)
    state_pid = state.get("pid") if isinstance(state, dict) else None

    if only_if_pid is not None:
        matches_pid = (tracked_pid == only_if_pid) or (state_pid == only_if_pid)
        if not matches_pid:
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
# Conflict Stopping (Verified PIDs + SIGTERM -> SIGKILL Escalation)
# ---------------------------------------------------------------------------


def _bootout_agent(label: str) -> bool:
    uid = _current_uid()
    res = subprocess.run(
        ["/bin/launchctl", "bootout", f"gui/{uid}/{label}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return res.returncode == 0


def stop_conflicting_streamers(
    exclude_pid: Optional[int] = None,
    unload_agents: bool = True,
    runtime_dir: Optional[str] = None,
    grace_timeout: float = 1.5,
    kill_timeout: float = 0.6,
) -> List[str]:
    """Gracefully stop verified LIFX streamers, escalating stubborn PIDs to SIGKILL."""
    actions: List[str] = []
    isolated = is_isolated_runtime(runtime_dir)

    if unload_agents and not isolated:
        agents = launchagent_status()
        for label in (STUDIO_AGENT_LABEL, LEGACY_AGENT_LABEL):
            if agents[label]["loaded"]:
                _bootout_agent(label)
                actions.append(f"Unloaded LaunchAgent {label}")

    streamers = scan_running_streamers(exclude_pid=exclude_pid, runtime_dir=runtime_dir)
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

    # Phase 1: bounded SIGTERM settle wait so streamers can send final resting frames
    if targets:
        deadline = time.monotonic() + max(0.05, float(grace_timeout))
        while time.monotonic() < deadline:
            _reap_detached_procs()
            survivors = [p for p in targets if _pid_alive(p)]
            if not survivors:
                break
            time.sleep(0.05)

        # Phase 2: re-verify any stubborn survivors and escalate to SIGKILL
        _reap_detached_procs()
        survivors = [p for p in targets if _pid_alive(p)]
        killed_pids = []
        for pid in survivors:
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
                if not any(_pid_alive(p) for p in killed_pids):
                    break
                time.sleep(0.03)

        _reap_detached_procs(set(targets.keys()))
    else:
        _reap_detached_procs()

    # Always clean up stale/dead daemon metadata (even if daemon previously died via SIGKILL)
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
) -> Tuple[bool, str, Optional[int]]:
    """Launch a detached background FX streamer and verify it stays alive."""
    rdir = get_runtime_dir(runtime_dir)
    os.makedirs(rdir, exist_ok=True)
    my_exclude = os.getpid() if exclude_pid is None else exclude_pid
    stopped = (
        stop_conflicting_streamers(exclude_pid=my_exclude, unload_agents=True, runtime_dir=rdir)
        if stop_existing
        else []
    )

    argv = build_daemon_argv(mode, target_name, variant=variant, modifiers=modifiers, fps=fps, device=device, loop=loop)
    log_file = get_log_file(rdir)
    pid_file = get_pid_file(rdir)
    state_file = get_state_file(rdir)
    sock_path = resolve_ipc_socket_path(rdir)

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

    time.sleep(0.35)
    if proc.poll() is not None:
        return False, f"Daemon exited immediately with code {proc.returncode}; inspect {log_file}", None

    _reap_detached_procs()
    _DETACHED_PROCS.append(proc)

    _atomic_write_text(pid_file, f"{proc.pid}\n")
    state = {
        "pid": proc.pid,
        "running": True,
        "alive": True,
        "mode": mode,
        "target": target_name,
        "variant": variant,
        "modifiers": modifiers or {},
        "fps": fps,
        "device": device,
        "loop": loop,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "log_file": log_file,
        "socket": sock_path,
    }
    _atomic_write_json(state_file, state)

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
) -> Tuple[bool, str]:
    """Write and bootstrap ~/Library/LaunchAgents/com.lifx-lighting-studio.fx.plist."""
    plist_bytes = build_launchagent_plist(mode, target_name, variant=variant, modifiers=modifiers, fps=fps, device=device, loop=loop)
    if dry_run:
        return True, plist_bytes.decode("utf-8")

    my_exclude = os.getpid() if exclude_pid is None else exclude_pid
    stop_conflicting_streamers(exclude_pid=my_exclude, unload_agents=True, runtime_dir=runtime_dir)
    os.makedirs(LAUNCH_AGENTS_DIR, exist_ok=True)
    with open(STUDIO_PLIST_PATH, "wb") as fh:
        fh.write(plist_bytes)

    uid = _current_uid()
    res = subprocess.run(
        ["/bin/launchctl", "bootstrap", f"gui/{uid}", STUDIO_PLIST_PATH],
        capture_output=True,
        text=True,
    )
    if res.returncode != 0:
        return False, f"launchctl bootstrap failed ({res.returncode}): {res.stderr.strip()}"
    return True, f"Installed & started LaunchAgent {STUDIO_AGENT_LABEL} -> {mode}:{target_name}"


def uninstall_launchagent(remove_plist: bool = True) -> Tuple[bool, str]:
    _bootout_agent(STUDIO_AGENT_LABEL)
    if remove_plist and os.path.exists(STUDIO_PLIST_PATH):
        os.unlink(STUDIO_PLIST_PATH)
        return True, f"Unloaded and removed {STUDIO_PLIST_PATH}"
    return True, f"Unloaded {STUDIO_AGENT_LABEL}"
