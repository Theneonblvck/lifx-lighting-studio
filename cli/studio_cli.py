#!/usr/bin/env python3
"""
LIFX Lighting Studio — Interactive CLI for Deploying, Modifying & Orchestrating FX.

Zero-dependency Python 3 stdlib CLI offering:
  - Interactive 24-bit TrueColor live TUI dashboard (default when run with no subcommand)
  - Scriptable subcommands for listing, live status, foreground streaming,
    custom preset CRUD, multi-cue playlist orchestration, detached daemon deployment,
    and macOS LaunchAgent installation/management.
"""

import argparse
import json
import math
import os
import signal
import socket
import struct
import sys
import threading
import time
from typing import Optional

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from cli import deploy
from lib.daemon_ipc import (
    DaemonIPCError,
    DaemonIPCServer,
    query_daemon_telemetry,
    send_daemon_command,
)

_ENGINE_LOADED = False


def _ensure_engine_imports():
    """Lazily import fx_registry & lan_engine so fast `ctl`/`deploy stop` commands skip loading all 9 effects."""
    global _ENGINE_LOADED
    if _ENGINE_LOADED:
        return
    global BUILTIN_PRESETS, ConfigLoadError, ModifierSpec, OrchestratorEngine
    global delete_custom_preset, delete_playlist, load_custom_presets, load_playlists
    global resolve_preset, save_custom_preset, save_playlist
    global LoopbackPolicyError, TransportConfig, discover_multizone_fixtures
    global encode_lifx_header, resolve_transport, safe_sendto
    from lib.fx_registry import (
        BUILTIN_PRESETS,
        ConfigLoadError,
        ModifierSpec,
        OrchestratorEngine,
        delete_custom_preset,
        delete_playlist,
        load_custom_presets,
        load_playlists,
        resolve_preset,
        save_custom_preset,
        save_playlist,
    )
    from lib.lan_engine import (
        LoopbackPolicyError,
        TransportConfig,
        discover_multizone_fixtures,
        encode_lifx_header,
        resolve_transport,
        safe_sendto,
    )
    _ENGINE_LOADED = True

RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"
FG_AMBER = "\x1b[38;2;245;176;86m"
FG_CYAN = "\x1b[38;2;98;214;236m"
FG_GREEN = "\x1b[38;2;114;232;152m"
FG_MUTED = "\x1b[38;2;130;138;154m"
FG_WHITE = "\x1b[38;2;238;241;246m"


def _finite_float(raw: str) -> float:
    try:
        val = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {raw!r}") from exc
    if not math.isfinite(val):
        raise argparse.ArgumentTypeError(f"must be a finite number (got {raw!r})")
    return val


def _reject_non_finite_json(token: str):
    raise ValueError(f"Non-standard JSON constant {token!r} is not allowed")


def _add_modifier_args(parser: argparse.ArgumentParser, use_none_defaults: bool = False, include_variant: bool = True):
    if include_variant:
        parser.add_argument("--variant", default=None, help="Preset variant (e.g. hearth, golden_hour, velvet, lowtide)")
    parser.add_argument("--brightness", type=_finite_float, default=None if use_none_defaults else 1.0, help="Brightness scale (0.15–2.0)")
    parser.add_argument("--speed", type=_finite_float, default=None if use_none_defaults else 1.0, help="Speed scale (0.20–3.0)")
    parser.add_argument("--hue-shift", type=_finite_float, default=None if use_none_defaults else 0.0, help="Hue rotation in degrees (-180..+180)")
    parser.add_argument("--sat-scale", type=_finite_float, default=None if use_none_defaults else 1.0, help="Saturation multiplier (0.0–1.5)")
    parser.add_argument("--kelvin-offset", type=_finite_float, default=None if use_none_defaults else 0.0, help="Kelvin shift (-1500..+2000)")

    flip_grp = parser.add_mutually_exclusive_group()
    flip_grp.add_argument("--flip-vertical", dest="flip_vertical", action="store_true", default=argparse.SUPPRESS, help="Swap Top and Bottom fixture roles")
    flip_grp.add_argument("--no-flip-vertical", dest="flip_vertical", action="store_false", default=argparse.SUPPRESS, help="Disable Top/Bottom vertical role swap")

    mir_grp = parser.add_mutually_exclusive_group()
    mir_grp.add_argument("--mirror-horizontal", dest="mirror_horizontal", action="store_true", default=argparse.SUPPRESS, help="Reverse left-to-right zone order")
    mir_grp.add_argument("--no-mirror-horizontal", dest="mirror_horizontal", action="store_false", default=argparse.SUPPRESS, help="Disable left-to-right horizontal mirroring")

    parser.set_defaults(
        flip_vertical=None if use_none_defaults else False,
        mirror_horizontal=None if use_none_defaults else False,
    )


def _mods_from_args(args, base_mods=None):
    _ensure_engine_imports()
    d = base_mods.to_dict() if base_mods else ModifierSpec().to_dict()
    for field_name in ("brightness", "speed", "hue_shift", "sat_scale", "kelvin_offset", "flip_vertical", "mirror_horizontal"):
        val = getattr(args, field_name, None)
        if val is not None:
            d[field_name] = val
    return ModifierSpec.from_dict(d)


def _probe_fixture_zones_live(fixtures: list, transport=None) -> dict:
    """Read live 24-zone HSBK snapshot directly from fixtures via GetExtendedColorZones (511)."""
    _ensure_engine_imports()
    if not fixtures:
        return {}
    cfg = resolve_transport(transport)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.6)
    out = {}
    try:
        if cfg.loopback_only:
            sock.bind(("127.0.0.1", 0))
        for idx, f in enumerate(fixtures):
            addr = (f["ip"], int(f.get("port", cfg.port)))
            try:
                safe_sendto(sock, encode_lifx_header(36, f["serial"], 90 + idx, 511, res_req=True), addr, cfg)
            except LoopbackPolicyError:
                raise
            except OSError:
                pass
        deadline = time.monotonic() + 0.9
        while time.monotonic() < deadline and len(out) < len(fixtures):
            try:
                data, _ = sock.recvfrom(2048)
            except socket.timeout:
                break
            if len(data) >= 49:
                _, _, _, tb, _, _, _, _, pt, _ = struct.unpack("<HHI8s6sBBQHH", data[:36])
                ser = tb[:6].hex()
                if pt == 512 and ser not in out:
                    cnt = struct.unpack("<H", data[36:38])[0]
                    zs = []
                    for i in range(min(cnt, 24)):
                        h, s, b, k = struct.unpack("<HHHH", data[41 + i * 8 : 49 + i * 8])
                        zs.append(((h / 65535.0) * 360.0, s / 65535.0, b / 65535.0, float(k)))
                    out[ser] = zs
    finally:
        sock.close()
    return out


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------


def cmd_list(_args):
    print(f"{BOLD}{FG_AMBER}Built-in FX Presets{RESET}")
    for key, meta in BUILTIN_PRESETS.items():
        vars_s = f" {FG_CYAN}[variants: {', '.join(meta['variants'])}]{RESET}" if meta["variants"] else ""
        print(f"  {BOLD}{FG_WHITE}{key:<18}{RESET} {FG_MUTED}{meta['category']:<16}{RESET} {meta['description']}{vars_s}")

    customs = load_custom_presets()
    print(f"\n{BOLD}{FG_AMBER}Custom Modified Presets{RESET} ({len(customs)})")
    if customs:
        for name, entry in sorted(customs.items()):
            m = entry.get("modifiers", {})
            v = f"[{entry['variant']}] " if entry.get("variant") else ""
            print(
                f"  {BOLD}{FG_WHITE}{name:<18}{RESET} {FG_CYAN}base:{entry['base']}{RESET} {v}"
                f"{DIM}bri={m.get('brightness', 1.0)} spd={m.get('speed', 1.0)} hue={m.get('hue_shift', 0):+.0f}°{RESET} — {entry.get('description', '')}"
            )
    else:
        print(f"  {DIM}(none yet — use 'preset save' or press [w] inside the interactive TUI){RESET}")

    playlists = load_playlists()
    print(f"\n{BOLD}{FG_AMBER}Orchestration Playlists{RESET} ({len(playlists)})")
    if playlists:
        for name, pl in sorted(playlists.items()):
            cues = pl.get("cues", [])
            seq = " -> ".join(c["preset"] for c in cues)
            print(f"  {BOLD}{FG_WHITE}{name:<18}{RESET} {FG_GREEN}{len(cues)} cues{RESET}  {DIM}{seq}{RESET}")
            print(f"                     {FG_MUTED}{pl.get('description', '')}{RESET}")
    else:
        print(f"  {DIM}(none){RESET}")


def cmd_status(args):
    from cli.tui import render_tube_bar

    print(f"{BOLD}{FG_AMBER}LIFX Lighting Studio — Live Status{RESET}\n")

    if not args.no_lan:
        cfg = resolve_transport(None)
        disc_timeout = None if os.environ.get("LIFX_DISCOVERY_TIMEOUT") else 2.0
        fixtures = discover_multizone_fixtures(timeout=disc_timeout, transport=cfg)
        zone_map = _probe_fixture_zones_live(fixtures, transport=cfg)
        print(f"{BOLD}LAN Fixtures ({len(fixtures)}):{RESET}")
        if fixtures:
            for f in sorted(fixtures, key=lambda x: 0 if x["role"] == "top" else 1):
                zs = zone_map.get(f["serial"], [])
                bar = render_tube_bar(zs, cells_per_zone=1) if zs else f"{DIM}(readback unavailable){RESET}"
                print(f"  {BOLD}{f['label']:<18}{RESET} ({f['role']:<6}) id:{f['serial']} @ {f['ip']} [{f['zones_count']}z]")
                print(f"    {bar}")
        else:
            print(f"  {DIM}No LAN fixtures responded (check Wi-Fi/sandbox permissions).{RESET}")
        print()

    streamers = deploy.scan_running_streamers()
    print(f"{BOLD}Active Local Streamers ({len(streamers)}):{RESET}")
    if streamers:
        for s in streamers:
            print(f"  PID {FG_GREEN}{s['pid']}{RESET} [{s['kind']}, up {s['etime']}]  {DIM}{s['command']}{RESET}")
    else:
        print(f"  {DIM}(none running){RESET}")

    telem = query_daemon_telemetry()
    dstate = deploy.read_daemon_state()
    if telem:
        cstate = str(telem.get("connection_state") or "waiting").upper()
        paused_s = f" {FG_AMBER}[PAUSED]{RESET}" if telem.get("paused") else ""
        var_s = f" [{telem['variant']}]" if telem.get("variant") else ""
        mods = telem.get("modifiers") or {}
        print(
            f"\n{BOLD}Detached Daemon (Live IPC):{RESET} {FG_GREEN}{cstate}{RESET}{paused_s} "
            f"(PID {telem.get('pid')}, up {telem.get('uptime_sec', 0.0):.1f}s, "
            f"{telem.get('fixtures_count', 0)} fixtures, {telem.get('packets_sent', 0)} pkts)"
        )
        print(
            f"  Active : {BOLD}{FG_WHITE}{telem.get('preset')}{RESET}{FG_CYAN}{var_s}{RESET}  "
            f"{DIM}bri={mods.get('brightness', 1.0)} spd={mods.get('speed', 1.0)} "
            f"hue={mods.get('hue_shift', 0):+.0f}° sat={mods.get('sat_scale', 1.0)} "
            f"K={mods.get('kelvin_offset', 0):+.0f} flip={mods.get('flip_vertical', False)} "
            f"mirror={mods.get('mirror_horizontal', False)}{RESET}"
        )
        if telem.get("playlist"):
            print(
                f"  Cue    : {FG_CYAN}{telem['playlist']}{RESET} "
                f"{telem.get('cue_index', 0) + 1}/{telem.get('cue_total', 0)} "
                f"({telem.get('cue_remaining_sec', 0.0):.1f}s remaining)"
            )
    elif dstate:
        alive_s = f"{FG_GREEN}RUNNING{RESET}" if dstate["alive"] else f"{FG_MUTED}stopped{RESET}"
        pid_txt = f"PID {dstate.get('pid')}, " if dstate.get("pid") else ""
        print(f"\n{BOLD}Detached Daemon:{RESET} {alive_s} ({pid_txt}{dstate.get('mode')}:{dstate.get('target')})")

    agents = deploy.launchagent_status()
    print(f"\n{BOLD}macOS LaunchAgents:{RESET}")
    for label, info in agents.items():
        st = f"{FG_GREEN}LOADED (PID {info['pid']}){RESET}" if info["loaded"] else f"{DIM}unloaded{RESET}"
        pf = "plist present" if info["plist_exists"] else "no plist"
        print(f"  {label:<40} {st}  {DIM}({pf}){RESET}")


def _run_foreground_engine(
    engine,
    label: str,
    dry_run: bool,
    dry_seconds: float,
    stop_event: Optional[threading.Event] = None,
):
    if dry_run:
        dt = 1.0 / engine.fps
        steps = int(round(dry_seconds * engine.fps))
        print(f"[DRY-RUN] {label} ({steps} frames @ {engine.fps:.0f}Hz, zero UDP egress)", flush=True)
        for i in range(steps):
            frames = engine.step_frame(dt)
            if i in (0, steps // 2, steps - 1):
                snap = engine.get_snapshot()
                parts = []
                for f in snap["fixtures"]:
                    zs = frames.get(f["serial"], [])
                    if zs:
                        bris = [z[2] for z in zs]
                        parts.append(f"{f['role']}:bri=[{min(bris):.2f}..{max(bris):.2f}]")
                pl_s = f" cue {snap['cue_index']+1}/{snap['cue_total']}" if snap["playlist"] else ""
                xf_s = f" xfade={snap['xfade_progress']:.2f}" if snap["xfading"] else ""
                print(f"  t={i*dt:5.1f}s | {snap['preset']}{pl_s}{xf_s} | {' '.join(parts)}", flush=True)
        print(f"[OK] {label} dry-run verified.", flush=True)
        return

    local_stop = stop_event if stop_event is not None else threading.Event()
    prev_sigterm = None
    prev_sigint = None
    installed_signals = False
    if threading.current_thread() is threading.main_thread() and stop_event is None:
        def _sig(_s, _f):
            local_stop.set()

        prev_sigterm = signal.signal(signal.SIGTERM, _sig)
        prev_sigint = signal.signal(signal.SIGINT, _sig)
        installed_signals = True

    engine.start()
    last_state = None

    def _emit_state(snap: dict):
        nonlocal last_state
        st = snap.get("connection_state") or ("live" if snap.get("live_connected") else "waiting")
        if st == last_state:
            return
        if st == "live":
            fx_summary = ", ".join(
                f"{f['label']} ({f['role']}) [{f['ip']}:{f.get('port', engine.transport.port)}]"
                for f in snap.get("fixtures", [])
            )
            print(f"[LIVE] {label} -> {fx_summary} — Ctrl+C to stop", flush=True)
        elif st == "reconnecting":
            print(f"[RECONNECT] {label}: {snap.get('status_msg', 'reconnecting to LAN fixtures...')}", flush=True)
        elif st == "waiting":
            print(f"[WAIT] {label}: {snap.get('status_msg', 'waiting for LAN fixtures...')}", flush=True)
        else:
            print(f"[PREVIEW] {label}: {snap.get('status_msg', 'virtual preview mode')}", flush=True)
        last_state = st

    _emit_state(engine.get_snapshot())
    try:
        while not local_stop.is_set():
            _emit_state(engine.get_snapshot())
            local_stop.wait(0.08)
    finally:
        engine.stop()
        if installed_signals:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)
        print(f"Stopped {label}.", flush=True)


def cmd_play(args):
    _base, res_var, saved_mods, _meta = resolve_preset(args.preset, variant_override=args.variant)
    mods = _mods_from_args(args, base_mods=saved_mods)
    if args.takeover and not args.dry_run:
        stopped = deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), unload_agents=True)
        if stopped:
            print("Takeover cleared:", ", ".join(stopped), flush=True)
    engine = OrchestratorEngine(fps=args.fps, target=args.device, live=not args.dry_run)
    engine.load_preset(args.preset, variant=res_var, modifiers=mods, transition_sec=0.0)
    owner_lock = None
    if not args.dry_run:
        owner_lock = deploy.LiveOwnerLock(kind="fx-script")
        owner_lock.set_live(True)
    try:
        _run_foreground_engine(engine, f"preset:{args.preset}", dry_run=args.dry_run, dry_seconds=args.dry_seconds)
    finally:
        if owner_lock is not None:
            owner_lock.release()


def cmd_orchestrate(args):
    if args.takeover and not args.dry_run:
        stopped = deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), unload_agents=True)
        if stopped:
            print("Takeover cleared:", ", ".join(stopped), flush=True)
    engine = OrchestratorEngine(fps=args.fps, target=args.device, live=not args.dry_run)
    engine.start_playlist(args.playlist, loop_override=not args.once)
    owner_lock = None
    if not args.dry_run:
        owner_lock = deploy.LiveOwnerLock(kind="fx-script")
        owner_lock.set_live(True)
    try:
        _run_foreground_engine(engine, f"playlist:{args.playlist}", dry_run=args.dry_run, dry_seconds=args.dry_seconds)
    finally:
        if owner_lock is not None:
            owner_lock.release()


def cmd_daemon_internal(args):
    mods = (
        ModifierSpec.from_dict(json.loads(args.modifiers_json, parse_constant=_reject_non_finite_json))
        if args.modifiers_json
        else None
    )
    engine = OrchestratorEngine(fps=args.fps, target=args.device, live=True)
    if args.mode == "playlist":
        engine.start_playlist(args.target, loop_override=not args.once)
    else:
        engine.load_preset(args.target, variant=args.variant, modifiers=mods, transition_sec=0.0)
    owner_lock = deploy.LiveOwnerLock(kind="studio-daemon")
    owner_lock.set_live(True)
    ipc_server = DaemonIPCServer(
        engine=engine,
        sock_path=deploy.resolve_ipc_socket_path(),
        mode=args.mode,
        target=args.target,
        runtime_dir=deploy.get_runtime_dir(),
    )
    try:
        ipc_server.start()
        _run_foreground_engine(engine, f"daemon({args.mode}:{args.target})", dry_run=False, dry_seconds=0.0)
    finally:
        ipc_server.stop()
        owner_lock.release()
        deploy.mark_daemon_stopped(only_if_pid=os.getpid())


def cmd_preset(args):
    if args.action == "save":
        mods = _mods_from_args(args)
        entry = save_custom_preset(args.name, args.base, args.variant, mods, description=args.description)
        print(f"Saved custom preset '{args.name}': {json.dumps(entry, indent=2)}")
    elif args.action == "show":
        base, variant, mods, meta = resolve_preset(args.name)
        print(json.dumps({"name": args.name, "base": base, "variant": variant, "meta": meta, "modifiers": mods.to_dict()}, indent=2))
    elif args.action == "delete":
        ok = delete_custom_preset(args.name)
        print(f"Deleted custom preset '{args.name}'." if ok else f"Custom preset '{args.name}' not found.")


def cmd_playlist(args):
    if args.action == "show":
        pls = load_playlists()
        if args.name not in pls:
            sys.exit(f"Playlist '{args.name}' not found.")
        print(json.dumps(pls[args.name], indent=2))
    elif args.action == "delete":
        ok = delete_playlist(args.name)
        print(f"Deleted playlist '{args.name}'." if ok else f"Playlist '{args.name}' not found.")
    elif args.action == "create":
        cues = []
        for spec in args.cues:
            # Format: preset[:variant][@duration[:transition]]
            p_part, *t_part = spec.split("@")
            pname, *v_part = p_part.split(":")
            resolve_preset(pname, variant_override=v_part[0] if v_part else None)
            dur, xf = 60.0, 6.0
            if t_part:
                bits = t_part[0].split(":")
                dur = float(bits[0])
                if not math.isfinite(dur) or dur <= 0.0:
                    raise ValueError(f"Cue duration must be a finite positive number (got {bits[0]!r})")
                if len(bits) > 1:
                    xf = float(bits[1])
                    if not math.isfinite(xf) or xf < 0.0:
                        raise ValueError(f"Cue transition must be a finite number >= 0 (got {bits[1]!r})")
            cue = {"preset": pname, "duration_sec": dur, "transition_sec": xf}
            if v_part:
                cue["variant"] = v_part[0]
            cues.append(cue)
        entry = save_playlist(args.name, args.description, cues, loop=not args.once)
        print(f"Saved playlist '{args.name}' ({len(cues)} cues): {json.dumps(entry, indent=2)}")
    elif args.action == "add-cue":
        pls = load_playlists(strict=True)
        if args.name not in pls:
            sys.exit(f"Playlist '{args.name}' not found.")
        _base, res_var, saved_mods, _meta = resolve_preset(args.preset, variant_override=args.variant)
        merged_mods = _mods_from_args(args, base_mods=saved_mods)
        cue = {
            "preset": args.preset,
            "duration_sec": args.duration,
            "transition_sec": args.transition,
            "modifiers": merged_mods.to_dict(),
        }
        if res_var:
            cue["variant"] = res_var
        pl = pls[args.name]
        cues = list(pl.get("cues", [])) + [cue]
        save_playlist(args.name, pl.get("description", ""), cues, loop=pl.get("loop", True))
        print(f"Added cue #{len(cues)} ({args.preset}) to playlist '{args.name}'.")


def cmd_ctl(args):
    action = args.action
    payload = {}
    if action == "status":
        payload = {"cmd": "status"}
    elif action == "preset":
        payload = {"cmd": "preset", "preset": args.preset, "transition_sec": args.transition}
        if args.variant is not None:
            payload["variant"] = args.variant
    elif action == "playlist":
        payload = {"cmd": "playlist", "playlist": args.playlist}
        if args.once:
            payload["loop"] = False
    elif action == "next-cue":
        payload = {"cmd": "next_cue"}
    elif action == "prev-cue":
        payload = {"cmd": "prev_cue"}
    elif action == "pause":
        payload = {"cmd": "pause"}
    elif action == "resume":
        payload = {"cmd": "resume"}
    elif action == "toggle-pause":
        payload = {"cmd": "toggle_pause"}
    elif action == "reset":
        payload = {"cmd": "reset_modifiers"}
    elif action == "cycle-variant":
        payload = {"cmd": "cycle_variant", "transition_sec": args.transition}
    elif action == "tune":
        mods = {}
        for field_name in ("brightness", "speed", "hue_shift", "sat_scale", "kelvin_offset", "flip_vertical", "mirror_horizontal"):
            val = getattr(args, field_name, None)
            if val is not None:
                mods[field_name] = val
        if not mods:
            raise ValueError("Specify at least one modifier flag to tune (e.g. --brightness, --speed, --flip-vertical)")
        payload = {"cmd": "modifiers", "modifiers": mods}
    else:
        raise ValueError(f"Unknown ctl action '{action}'")

    resp = send_daemon_command(payload)
    if not resp.get("ok"):
        err_msg = resp.get("error") or "Daemon command rejected"
        sys.stderr.write(f"Error: {err_msg}\n")
        sys.exit(1)

    if getattr(args, "json_out", False):
        print(json.dumps(resp, indent=2))
        return

    telem = resp.get("telemetry") or {}
    if action == "status":
        var_s = f" [{telem['variant']}]" if telem.get("variant") else ""
        pl_s = (
            f" | playlist={telem['playlist']} cue {telem.get('cue_index', 0) + 1}/{telem.get('cue_total', 0)} ({telem.get('cue_remaining_sec', 0.0):.1f}s left)"
            if telem.get("playlist")
            else ""
        )
        print(
            f"Daemon PID {telem.get('pid')} [{str(telem.get('connection_state', '')).upper()}] "
            f"preset={telem.get('preset')}{var_s} paused={telem.get('paused')} "
            f"fixtures={telem.get('fixtures_count')} pkts={telem.get('packets_sent')}{pl_s}"
        )
    else:
        print(resp.get("message") or "OK")


def cmd_deploy(args):
    if args.action == "stop":
        actions = deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), unload_agents=True)
        if args.uninstall_agent:
            _, umsg = deploy.uninstall_launchagent(remove_plist=True)
            actions.append(umsg)
        print("\n".join(actions) if actions else "No running streamers or LaunchAgents found.")
        return

    mode = "playlist" if args.target.startswith("playlist:") else "preset"
    target_name = args.target.split(":", 1)[1] if ":" in args.target else args.target
    resolved_var = args.variant
    if mode == "preset":
        _base, resolved_var, saved_mods, _meta = resolve_preset(target_name, variant_override=args.variant)
        mods = _mods_from_args(args, base_mods=saved_mods).to_dict()
    else:
        if target_name not in load_playlists():
            sys.exit(f"Unknown playlist '{target_name}'")
        mods = None

    if args.action == "daemon":
        if args.dry_run:
            argv = deploy.build_daemon_argv(mode, target_name, variant=resolved_var, modifiers=mods, fps=args.fps, device=args.device, loop=not args.once)
            print("[DRY-RUN] Would spawn detached daemon:\n ", " ".join(argv))
            return
        ok, msg, _pid = deploy.deploy_background_daemon(
            mode, target_name, variant=resolved_var, modifiers=mods, fps=args.fps, device=args.device, loop=not args.once
        )
        print(msg)
        if not ok:
            sys.exit(1)
    elif args.action == "launchagent":
        ok, msg = deploy.install_launchagent(
            mode, target_name, variant=resolved_var, modifiers=mods, fps=args.fps, device=args.device, loop=not args.once, dry_run=args.dry_run
        )
        print(msg)
        if not ok:
            sys.exit(1)


def cmd_wizard(args):
    from cli import wizard

    wizard.run_wizard(track=args.track, skip_lan_probe=args.no_lan)


def cmd_tui(args):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("Interactive TUI requires a TTY. Use subcommands (list, status, play, orchestrate, preset, playlist, deploy) in non-interactive shells.")

    external = deploy.scan_running_streamers(exclude_pid=os.getpid())
    want_live = False
    if args.preview:
        want_live = False
    elif args.takeover:
        deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), unload_agents=True)
        external = []
        want_live = True
    elif args.live or not external:
        want_live = True
    else:
        # External streamer already owns the wall -> open in safe preview mode until user presses [d] -> 1
        want_live = False

    engine = OrchestratorEngine(fps=args.fps, target=args.device, live=want_live)
    if args.preset:
        engine.load_preset(args.preset, variant=args.variant, transition_sec=0.0)
    elif args.playlist:
        engine.start_playlist(args.playlist)

    from cli.tui import InteractiveStudioTUI

    tui = InteractiveStudioTUI(engine, external_streamers=external)
    tui.run()


def _add_ctl_subcommands(ctl_sub):
    c_stat = ctl_sub.add_parser("status", help="Query live daemon telemetry")
    c_stat.add_argument("--json", dest="json_out", action="store_true", help="Print raw JSON response")

    c_pre = ctl_sub.add_parser("preset", help="Hot-switch active preset with smooth cross-dissolve")
    c_pre.add_argument("preset", help="Preset name (built-in or custom)")
    c_pre.add_argument("--variant", default=None, help="Optional variant override")
    c_pre.add_argument("--transition", type=_finite_float, default=3.5, help="Crossfade seconds (default: 3.5)")
    c_pre.add_argument("--json", dest="json_out", action="store_true")

    c_pl = ctl_sub.add_parser("playlist", help="Start a multi-cue playlist on the running daemon")
    c_pl.add_argument("playlist", help="Playlist name")
    c_pl.add_argument("--once", action="store_true", help="Play once instead of looping")
    c_pl.add_argument("--json", dest="json_out", action="store_true")

    for simple_cmd, simple_help in (
        ("next-cue", "Advance to the next cue in the active playlist"),
        ("prev-cue", "Rewind to the previous cue in the active playlist"),
        ("pause", "Pause live frame rendering (freeze current frame)"),
        ("resume", "Resume live frame rendering"),
        ("toggle-pause", "Toggle paused state"),
        ("reset", "Reset all live modifiers to defaults"),
    ):
        cp = ctl_sub.add_parser(simple_cmd, help=simple_help)
        cp.add_argument("--json", dest="json_out", action="store_true")

    c_var = ctl_sub.add_parser("cycle-variant", help="Cycle variant of active multi-variant preset")
    c_var.add_argument("--transition", type=_finite_float, default=2.5, help="Crossfade seconds (default: 2.5)")
    c_var.add_argument("--json", dest="json_out", action="store_true")

    c_tune = ctl_sub.add_parser("tune", help="Hot-update live modifiers on the running daemon")
    _add_modifier_args(c_tune, use_none_defaults=True, include_variant=False)
    c_tune.add_argument("--json", dest="json_out", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    _ensure_engine_imports()
    parser = argparse.ArgumentParser(
        prog="lifx-studio",
        description="Interactive CLI for deploying, modifying, and orchestrating LIFX Lighting Studio FX presets",
    )
    parser.add_argument("--live", action="store_true", help="Launch TUI in live LAN streaming mode")
    parser.add_argument("--preview", action="store_true", help="Launch TUI in safe virtual preview mode (zero UDP)")
    parser.add_argument("--takeover", action="store_true", help="Stop conflicting streamers and take over live LAN on startup")
    parser.add_argument("--preset", default=None, help="Initial preset to load in TUI")
    parser.add_argument("--variant", default=None, help="Initial preset variant in TUI")
    parser.add_argument("--playlist", default=None, help="Initial orchestration playlist to start in TUI")
    parser.add_argument("--fps", type=_finite_float, default=20.0, help="Frame rate in Hz (default: 20)")
    parser.add_argument("--device", default="all", help="Target selector (default: all)")

    sub = parser.add_subparsers(dest="subcommand")

    # list
    p_list = sub.add_parser("list", help="List built-in presets, custom presets, and playlists")
    p_list.set_defaults(func=cmd_list)

    # status
    p_status = sub.add_parser("status", help="Inspect live LAN fixtures, running streamers, daemon, and LaunchAgents")
    p_status.add_argument("--no-lan", action="store_true", help="Skip LAN UDP discovery")
    p_status.set_defaults(func=cmd_status)

    # play
    p_play = sub.add_parser("play", help="Stream a built-in or custom preset in the foreground")
    p_play.add_argument("preset", help="Preset name (built-in or custom)")
    _add_modifier_args(p_play, use_none_defaults=True)
    p_play.add_argument("--fps", type=_finite_float, default=20.0)
    p_play.add_argument("--device", default="all")
    p_play.add_argument("--takeover", action="store_true", help="Stop conflicting streamers first")
    p_play.add_argument("--dry-run", action="store_true", help="Simulate locally without UDP packets")
    p_play.add_argument("--dry-seconds", type=_finite_float, default=12.0, help="Duration for --dry-run (default: 12s)")
    p_play.set_defaults(func=cmd_play)

    # orchestrate
    p_orch = sub.add_parser("orchestrate", help="Run a multi-cue playlist with smooth cross-dissolves")
    p_orch.add_argument("playlist", help="Playlist name from config/playlists.json")
    p_orch.add_argument("--once", action="store_true", help="Play once instead of looping")
    p_orch.add_argument("--fps", type=_finite_float, default=20.0)
    p_orch.add_argument("--device", default="all")
    p_orch.add_argument("--takeover", action="store_true", help="Stop conflicting streamers first")
    p_orch.add_argument("--dry-run", action="store_true")
    p_orch.add_argument("--dry-seconds", type=_finite_float, default=20.0)
    p_orch.set_defaults(func=cmd_orchestrate)

    # preset CRUD
    p_pre = sub.add_parser("preset", help="Create, inspect, or delete custom modified presets")
    pre_sub = p_pre.add_subparsers(dest="action", required=True)
    pre_save = pre_sub.add_parser("save", help="Save a custom modified preset")
    pre_save.add_argument("name", help="New custom preset name")
    pre_save.add_argument("--base", required=True, choices=list(BUILTIN_PRESETS.keys()))
    pre_save.add_argument("--description", default="")
    _add_modifier_args(pre_save)
    pre_show = pre_sub.add_parser("show", help="Show preset details & modifiers")
    pre_show.add_argument("name")
    pre_del = pre_sub.add_parser("delete", help="Delete a custom preset")
    pre_del.add_argument("name")
    p_pre.set_defaults(func=cmd_preset)

    # playlist CRUD
    p_pl = sub.add_parser("playlist", help="Create, inspect, append cues to, or delete playlists")
    pl_sub = p_pl.add_subparsers(dest="action", required=True)
    pl_show = pl_sub.add_parser("show", help="Show playlist JSON")
    pl_show.add_argument("name")
    pl_del = pl_sub.add_parser("delete", help="Delete playlist")
    pl_del.add_argument("name")
    pl_create = pl_sub.add_parser("create", help="Create playlist from cue specs: preset[:variant][@hold[:fade]]")
    pl_create.add_argument("name")
    pl_create.add_argument("cues", nargs="+", help="Cue specs, e.g. solstice:hearth@90:8 aurora_curtain@60:6")
    pl_create.add_argument("--description", default="")
    pl_create.add_argument("--once", action="store_true")
    pl_add = pl_sub.add_parser("add-cue", help="Append a cue with optional modifiers to an existing playlist")
    pl_add.add_argument("name")
    pl_add.add_argument("--preset", required=True)
    pl_add.add_argument("--duration", type=_finite_float, default=60.0)
    pl_add.add_argument("--transition", type=_finite_float, default=6.0)
    _add_modifier_args(pl_add, use_none_defaults=True)
    p_pl.set_defaults(func=cmd_playlist)

    # ctl / control (live daemon IPC control)
    p_ctl = sub.add_parser("ctl", aliases=["control"], help="Inspect or hot-control a running local studio daemon over Unix IPC")
    ctl_sub = p_ctl.add_subparsers(dest="action", required=True)
    _add_ctl_subcommands(ctl_sub)
    p_ctl.set_defaults(func=cmd_ctl)

    # deploy
    p_dep = sub.add_parser("deploy", help="Deploy preset/playlist as background daemon or macOS LaunchAgent, or stop")
    dep_sub = p_dep.add_subparsers(dest="action", required=True)
    for act in ("daemon", "launchagent"):
        dp = dep_sub.add_parser(act, help=f"Deploy as {act} (target: <preset> or playlist:<name>)")
        dp.add_argument("target", help="Preset name or 'playlist:<name>'")
        _add_modifier_args(dp, use_none_defaults=True)
        dp.add_argument("--fps", type=_finite_float, default=20.0)
        dp.add_argument("--device", default="all")
        dp.add_argument("--once", action="store_true")
        dp.add_argument("--dry-run", action="store_true", help="Preview daemon command or LaunchAgent XML without installing")
    dep_stop = dep_sub.add_parser("stop", help="Stop running studio daemon, LaunchAgent, and conflicting streamers")
    dep_stop.add_argument("--uninstall-agent", action="store_true", help="Also remove LaunchAgent plist file")
    p_dep.set_defaults(func=cmd_deploy)

    # wizard
    p_wiz = sub.add_parser("wizard", help="Guided interactive wizard (mood, fx, show, deploy)")
    p_wiz.add_argument(
        "track",
        nargs="?",
        default=None,
        choices=("mood", "fx", "show", "deploy"),
        help="Optional track to jump into directly (omit for Wizard Hub)",
    )
    p_wiz.add_argument("--no-lan", action="store_true", help="Skip live LAN discovery probe during deploy wizard")
    p_wiz.set_defaults(func=cmd_wizard)

    # internal daemon runner
    p_int = sub.add_parser("_daemon", help=argparse.SUPPRESS)
    p_int.add_argument("--mode", choices=("preset", "playlist"), required=True)
    p_int.add_argument("--target", required=True)
    p_int.add_argument("--variant", default=None)
    p_int.add_argument("--modifiers-json", default=None)
    p_int.add_argument("--fps", type=_finite_float, default=20.0)
    p_int.add_argument("--device", default="all")
    p_int.add_argument("--once", action="store_true")
    p_int.set_defaults(func=cmd_daemon_internal)

    return parser


def main():
    argv = sys.argv[1:]
    # Fast-path for IPC control and `deploy stop` (avoids importing all 9 effect modules)
    if argv and argv[0] in ("ctl", "control"):
        fast = argparse.ArgumentParser(prog=f"lifx-studio {argv[0]}")
        ctl_sub = fast.add_subparsers(dest="action", required=True)
        _add_ctl_subcommands(ctl_sub)
        args = fast.parse_args(argv[1:])
        try:
            cmd_ctl(args)
        except (ValueError, DaemonIPCError) as exc:
            sys.stderr.write(f"Error: {exc}\n")
            sys.exit(1)
        return

    if len(argv) >= 2 and argv[0] == "deploy" and argv[1] == "stop":
        fast = argparse.ArgumentParser(prog="lifx-studio deploy stop")
        fast.add_argument("--uninstall-agent", action="store_true", help="Also remove LaunchAgent plist file")
        args = fast.parse_args(argv[2:])
        args.action = "stop"
        try:
            cmd_deploy(args)
        except (ValueError, DaemonIPCError) as exc:
            sys.stderr.write(f"Error: {exc}\n")
            sys.exit(1)
        return

    _ensure_engine_imports()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if getattr(args, "func", None):
            args.func(args)
        else:
            cmd_tui(args)
    except (ValueError, ConfigLoadError, DaemonIPCError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
