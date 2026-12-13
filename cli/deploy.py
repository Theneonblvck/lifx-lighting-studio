"""
Deployment & Process Orchestration Manager for LIFX Lighting Studio.

Handles:
  - Detecting active LIFX LAN streamers & macOS LaunchAgents (prevents UDP 56700 fights)
  - Cleanly stopping conflicting streamers before live takeover or deployment
  - Deploying detached background daemons (.runtime/studio.pid + studio.log)
  - Generating, installing, and uninstalling persistent macOS LaunchAgents
"""

import json
import os
import plistlib
import signal
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNTIME_DIR = os.path.join(ROOT_DIR, ".runtime")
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


def _current_uid() -> int:
    return os.getuid()


def scan_running_streamers(exclude_pid: Optional[int] = None) -> List[dict]:
    """Return active local processes streaming to LIFX LAN fixtures."""
    my_pid = os.getpid() if exclude_pid is None else exclude_pid
    found = []
    try:
        out = subprocess.check_output(
            ["/bin/ps", "-axo", "pid=,ppid=,etime=,command="],
            text=True,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        return found

    for line in out.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid = int(parts[0])
            ppid = int(parts[1])
        except ValueError:
            continue
        if pid == my_pid:
            continue
        etime, cmd = parts[2], parts[3]
        if "--dry-run" in cmd or "--preview" in cmd or "--list" in cmd:
            continue
        if any(sig in cmd for sig in STREAMER_SIGNATURES):
            kind = "legacy-daemon" if "ragga_dub_daemon" in cmd else (
                "studio-daemon" if "_daemon" in cmd else "fx-script"
            )
            found.append({
                "pid": pid,
                "ppid": ppid,
                "etime": etime,
                "kind": kind,
                "command": cmd,
            })
    return found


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


def read_daemon_state() -> Optional[dict]:
    if not os.path.exists(STATE_FILE):
        return None
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as fh:
            state = json.load(fh)
        pid = state.get("pid")
        alive = False
        if isinstance(pid, int):
            try:
                os.kill(pid, 0)
                alive = True
            except OSError:
                alive = False
        state["alive"] = alive
        return state
    except Exception:
        return None


def _bootout_agent(label: str) -> bool:
    uid = _current_uid()
    res = subprocess.run(
        ["/bin/launchctl", "bootout", f"gui/{uid}/{label}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return res.returncode == 0


def stop_conflicting_streamers(exclude_pid: Optional[int] = None, unload_agents: bool = True) -> List[str]:
    """Gracefully stop running LIFX LAN streamers and unload competing LaunchAgents."""
    actions = []
    if unload_agents:
        agents = launchagent_status()
        for label in (STUDIO_AGENT_LABEL, LEGACY_AGENT_LABEL):
            if agents[label]["loaded"]:
                _bootout_agent(label)
                actions.append(f"Unloaded LaunchAgent {label}")

    streamers = scan_running_streamers(exclude_pid=exclude_pid)
    for proc in streamers:
        pid = proc["pid"]
        try:
            os.kill(pid, signal.SIGTERM)
            actions.append(f"Stopped PID {pid} ({proc['kind']})")
        except OSError:
            pass

    if streamers:
        # Give scripts up to 1.2s to send their final resting gradient cleanly
        deadline = time.monotonic() + 1.2
        while time.monotonic() < deadline:
            still = [p for p in scan_running_streamers(exclude_pid=exclude_pid)]
            if not still:
                break
            time.sleep(0.08)

    if os.path.exists(PID_FILE):
        try:
            os.unlink(PID_FILE)
        except OSError:
            pass
    return actions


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
        argv += ["--modifiers-json", json.dumps(modifiers, separators=(",", ":"))]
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
) -> Tuple[bool, str, Optional[int]]:
    """Launch a detached background FX streamer and verify it stays alive."""
    os.makedirs(RUNTIME_DIR, exist_ok=True)
    stopped = stop_conflicting_streamers(unload_agents=True) if stop_existing else []

    argv = build_daemon_argv(mode, target_name, variant=variant, modifiers=modifiers, fps=fps, device=device, loop=loop)
    log_fh = open(LOG_FILE, "a", encoding="utf-8")
    log_fh.write(f"\n=== [{time.strftime('%Y-%m-%d %H:%M:%S')}] Starting daemon: {' '.join(argv)} ===\n")
    log_fh.flush()

    proc = subprocess.Popen(
        argv,
        cwd=ROOT_DIR,
        stdin=subprocess.DEVNULL,
        stdout=log_fh,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    log_fh.close()

    time.sleep(0.35)
    if proc.poll() is not None:
        return False, f"Daemon exited immediately with code {proc.returncode}; inspect {LOG_FILE}", None

    with open(PID_FILE, "w", encoding="utf-8") as fh:
        fh.write(f"{proc.pid}\n")
    state = {
        "pid": proc.pid,
        "mode": mode,
        "target": target_name,
        "variant": variant,
        "modifiers": modifiers or {},
        "fps": fps,
        "device": device,
        "loop": loop,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "log_file": LOG_FILE,
    }
    with open(STATE_FILE, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
        fh.write("\n")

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
) -> Tuple[bool, str]:
    """Write and bootstrap ~/Library/LaunchAgents/com.lifx-lighting-studio.fx.plist."""
    plist_bytes = build_launchagent_plist(mode, target_name, variant=variant, modifiers=modifiers, fps=fps, device=device, loop=loop)
    if dry_run:
        return True, plist_bytes.decode("utf-8")

    stop_conflicting_streamers(unload_agents=True)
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
