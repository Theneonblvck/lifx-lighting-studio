#!/usr/bin/env python3
"""
LIFX Lighting Studio — Interactive CLI for Deploying, Modifying & Orchestrating FX (L5).

Zero-dependency Python 3 stdlib CLI offering a single unified parser built on
static BUILTIN_PRESET_NAMES (sub-20 ms startup for `ctl` and `deploy stop`),
strict single-owner UDP 56700 mutex enforcement, self-owned daemon runtime state,
and local handler imports.
"""

import argparse
import json
import math
import os
import signal
import sys
import threading
from typing import Optional

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from lib.daemon_ipc import (
    DaemonIPCError,
    DaemonIPCServer,
    query_daemon_telemetry,
    send_daemon_command,
)
from lib.fx_store import (
    ConfigLoadError,
    delete_custom_preset,
    delete_playlist,
    load_custom_presets,
    load_playlists,
    lookup_key,
    resolve_preset,
    save_custom_preset,
    save_playlist,
    validate_identifier,
)
from lib.lan_color import BUILTIN_PRESET_META, BUILTIN_PRESET_NAMES, ModifierSpec
from lib.runtime_io import LiveOwnershipError, reject_non_finite_json


def _probe_fixture_zones_live(fixtures: list, transport=None) -> dict:
    """Read live fixture zones via unified bounds-checked readback_fixture_zones()."""
    from lib.lan_protocol import readback_fixture_zones

    rb = readback_fixture_zones(None, fixtures, transport=transport, timeout=0.6)
    return {ser: info["zones"] for ser, info in rb.items()}


def _finite_float(raw: str) -> float:
    try:
        val = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid float value: {raw!r}") from exc
    if not math.isfinite(val):
        raise argparse.ArgumentTypeError(f"must be a finite number (got {raw!r})")
    return val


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


def _mods_from_args(args, base_mods: Optional[ModifierSpec] = None) -> ModifierSpec:
    d = base_mods.to_dict() if base_mods else ModifierSpec().to_dict()
    for field_name in ("brightness", "speed", "hue_shift", "sat_scale", "kelvin_offset", "flip_vertical", "mirror_horizontal"):
        val = getattr(args, field_name, None)
        if val is not None:
            d[field_name] = val
    return ModifierSpec.from_dict(d)


# ---------------------------------------------------------------------------
# Subcommand Handlers
# ---------------------------------------------------------------------------


def cmd_list(_args):
    from cli.term import BOLD, DIM, FG_AMBER, FG_CYAN, FG_GREEN, FG_MUTED, FG_WHITE, RESET

    print(f"{BOLD}{FG_AMBER}Built-in FX Presets{RESET}")
    for key, meta in BUILTIN_PRESET_META.items():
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
    from cli import deploy
    from cli.term import (
        BOLD,
        DIM,
        FG_AMBER,
        FG_GREEN,
        FG_MUTED,
        RESET,
        format_daemon_telemetry_lines,
        render_tube_bar,
    )
    from lib.lan_protocol import discover_multizone_fixtures, resolve_transport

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
        print()
        for ln in format_daemon_telemetry_lines(telem, include_modifiers=True):
            print(ln)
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
                snap = engine.get_snapshot(include_frames=False)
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
    last_reconn = 0

    def _emit_state(snap: dict):
        nonlocal last_state, last_reconn
        st = snap.get("connection_state") or ("live" if snap.get("live_connected") else "waiting")
        rc = int(snap.get("reconnect_count", 0))
        if rc > last_reconn and last_state == "live" and st == "live":
            print(f"[RECONNECT] {label}: reconnected to LAN fixtures", flush=True)
            last_state = "reconnecting"
        last_reconn = rc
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

    _emit_state(engine.get_snapshot(include_frames=False))
    try:
        while not local_stop.is_set():
            engine.check_health()
            _emit_state(engine.get_snapshot(include_frames=False))
            local_stop.wait(0.08)
    finally:
        engine.stop()
        if installed_signals:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)
        print(f"Stopped {label}.", flush=True)


def _preflight_live_ownership(kind: str, takeover: bool):
    """Stop conflicting streamers if takeover=True, else reject conflicts & acquire UDP mutex."""
    from cli import deploy

    if takeover:
        stopped = deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), unload_agents=True)
        if stopped:
            print("Takeover cleared:", ", ".join(stopped), flush=True)
    else:
        existing = deploy.scan_running_streamers(exclude_pid=os.getpid())
        if existing:
            pids = ", ".join(f"{p['pid']} ({p['kind']})" for p in existing[:3])
            raise LiveOwnershipError(
                f"Live UDP 56700 is already owned by PID {pids}. "
                "Pass --takeover or run 'lifx-studio deploy stop' first."
            )
    owner_lock = deploy.LiveOwnerLock(kind=kind)
    owner_lock.set_live(True)
    return owner_lock


def cmd_play(args):
    from lib.fx_registry import OrchestratorEngine

    _base, res_var, saved_mods, meta = resolve_preset(args.preset, variant_override=args.variant)
    mods = _mods_from_args(args, base_mods=saved_mods)
    owner_lock = None
    if not args.dry_run:
        owner_lock = _preflight_live_ownership(kind="fx-script", takeover=bool(args.takeover))
    try:
        engine = OrchestratorEngine(fps=args.fps, target=args.device, live=not args.dry_run)
        engine.load_preset(meta["name"], variant=res_var, modifiers=mods, transition_sec=0.0)
        _run_foreground_engine(engine, f"preset:{meta['name']}", dry_run=args.dry_run, dry_seconds=args.dry_seconds)
    finally:
        if owner_lock is not None:
            owner_lock.release()


def cmd_orchestrate(args):
    from lib.fx_registry import OrchestratorEngine

    playlists = load_playlists()
    matched = lookup_key(args.playlist, playlists)
    if matched is None:
        raise ValueError(f"Unknown playlist '{args.playlist}'")
    owner_lock = None
    if not args.dry_run:
        owner_lock = _preflight_live_ownership(kind="fx-script", takeover=bool(args.takeover))
    try:
        engine = OrchestratorEngine(fps=args.fps, target=args.device, live=not args.dry_run)
        engine.start_playlist(matched, loop_override=not args.once)
        _run_foreground_engine(engine, f"playlist:{matched}", dry_run=args.dry_run, dry_seconds=args.dry_seconds)
    finally:
        if owner_lock is not None:
            owner_lock.release()


def cmd_daemon_internal(args):
    from cli import deploy
    from lib.fx_registry import OrchestratorEngine

    mods = (
        ModifierSpec.from_dict(json.loads(args.modifiers_json, parse_constant=reject_non_finite_json))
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
    rdir = deploy.get_runtime_dir()
    sock_path = deploy.resolve_ipc_socket_path(rdir)
    ipc_server = DaemonIPCServer(
        engine=engine,
        sock_path=sock_path,
        mode=args.mode,
        target=args.target,
        runtime_dir=rdir,
    )
    try:
        ipc_server.start()
        # Self-owned PID & runtime state right after IPC binds (LaunchAgent & KeepAlive parity)
        deploy.write_daemon_runtime_state(
            mode=args.mode,
            target_name=args.target,
            variant=args.variant,
            modifiers=mods.to_dict() if mods else {},
            fps=args.fps,
            device=args.device,
            loop=not args.once,
            runtime_dir=rdir,
            sock_path=ipc_server.sock_path,
            pid=os.getpid(),
        )
        _run_foreground_engine(engine, f"daemon({args.mode}:{args.target})", dry_run=False, dry_seconds=0.0)
    finally:
        ipc_server.stop()
        owner_lock.release()
        deploy.mark_daemon_stopped(runtime_dir=rdir, only_if_pid=os.getpid())


def cmd_preset(args):
    if args.action == "save":
        clean_name = validate_identifier(args.name, kind="preset")
        mods = _mods_from_args(args)
        entry = save_custom_preset(clean_name, args.base, args.variant, mods, description=args.description)
        print(f"Saved custom preset '{clean_name}': {json.dumps(entry, indent=2)}")
    elif args.action == "show":
        base, variant, mods, meta = resolve_preset(args.name)
        print(json.dumps({"name": meta["name"], "base": base, "variant": variant, "meta": meta, "modifiers": mods.to_dict()}, indent=2))
    elif args.action == "delete":
        ok = delete_custom_preset(args.name)
        print(f"Deleted custom preset '{args.name}'." if ok else f"Custom preset '{args.name}' not found.")


def cmd_playlist(args):
    if args.action == "show":
        pls = load_playlists()
        matched = lookup_key(args.name, pls)
        if matched is None:
            sys.exit(f"Playlist '{args.name}' not found.")
        print(json.dumps(pls[matched], indent=2))
    elif args.action == "delete":
        ok = delete_playlist(args.name)
        print(f"Deleted playlist '{args.name}'." if ok else f"Playlist '{args.name}' not found.")
    elif args.action == "create":
        clean_name = validate_identifier(args.name, kind="playlist")
        cues = []
        for spec in args.cues:
            p_part, *t_part = spec.split("@")
            pname, *v_part = p_part.split(":")
            _b, _v, _m, meta = resolve_preset(pname, variant_override=v_part[0] if v_part else None)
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
            cue = {"preset": meta["name"], "duration_sec": dur, "transition_sec": xf}
            if v_part:
                cue["variant"] = v_part[0]
            cues.append(cue)
        entry = save_playlist(clean_name, args.description, cues, loop=not args.once)
        print(f"Saved playlist '{clean_name}' ({len(cues)} cues): {json.dumps(entry, indent=2)}")
    elif args.action == "add-cue":
        pls = load_playlists(strict=True)
        matched = lookup_key(args.name, pls)
        if matched is None:
            sys.exit(f"Playlist '{args.name}' not found.")
        _base, res_var, saved_mods, meta = resolve_preset(args.preset, variant_override=args.variant)
        merged_mods = _mods_from_args(args, base_mods=saved_mods)
        cue = {
            "preset": meta["name"],
            "duration_sec": args.duration,
            "transition_sec": args.transition,
            "modifiers": merged_mods.to_dict(),
        }
        if res_var:
            cue["variant"] = res_var
        pl = pls[matched]
        cues = list(pl.get("cues", [])) + [cue]
        save_playlist(matched, pl.get("description", ""), cues, loop=pl.get("loop", True))
        print(f"Added cue #{len(cues)} ({meta['name']}) to playlist '{matched}'.")


def cmd_ctl(args):
    action = args.action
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


def _parse_deploy_target(raw_target: str, explicit_variant: Optional[str]):
    """Parse 'playlist:<name>', 'preset:<name>', '<preset>:<variant>', or '<preset>' cleanly."""
    if raw_target.startswith("playlist:"):
        name = raw_target.split(":", 1)[1].strip()
        if not name:
            raise ValueError("Missing playlist name after 'playlist:'")
        if explicit_variant is not None:
            raise ValueError("--variant cannot be combined with a playlist target")
        return "playlist", name, None
    if raw_target.startswith("preset:"):
        rest = raw_target.split(":", 1)[1].strip()
        if not rest:
            raise ValueError("Missing preset name after 'preset:'")
        raw_target = rest

    inline_var = None
    target_name = raw_target
    if ":" in raw_target:
        target_name, inline_var = [p.strip() for p in raw_target.split(":", 1)]
        if not target_name or not inline_var:
            raise ValueError(f"Invalid target '{raw_target}' (expected '<preset>:<variant>' or 'playlist:<name>')")
        if explicit_variant is not None and explicit_variant != inline_var:
            raise ValueError(f"Conflicting variants: inline '{inline_var}' vs --variant '{explicit_variant}'")
    return "preset", target_name, explicit_variant if explicit_variant is not None else inline_var


def cmd_deploy(args):
    from cli import deploy

    if args.action == "stop":
        actions = deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), unload_agents=True)
        if args.uninstall_agent:
            _, umsg = deploy.uninstall_launchagent(remove_plist=True)
            actions.append(umsg)
        print("\n".join(actions) if actions else "No running streamers or LaunchAgents found.")
        return

    mode, target_name, variant_req = _parse_deploy_target(args.target, args.variant)
    if mode == "preset":
        _base, resolved_var, saved_mods, meta = resolve_preset(target_name, variant_override=variant_req)
        target_name = meta["name"]
        mods = _mods_from_args(args, base_mods=saved_mods).to_dict()
    else:
        pls = load_playlists()
        matched = lookup_key(target_name, pls)
        if matched is None:
            sys.exit(f"Unknown playlist '{target_name}'")
        target_name = matched
        resolved_var = None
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


def _validate_tui_flags(args):
    if args.preview and args.live:
        raise ValueError("--preview cannot be combined with --live")
    if args.preview and args.takeover:
        raise ValueError("--preview cannot be combined with --takeover")
    if args.preset and args.playlist:
        raise ValueError("--preset and --playlist are mutually exclusive")
    if args.variant and args.playlist:
        raise ValueError("--variant cannot be combined with --playlist")


def cmd_tui(args):
    from cli import deploy

    _validate_tui_flags(args)

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("Interactive TUI requires a TTY. Use subcommands (list, status, play, orchestrate, preset, playlist, deploy) in non-interactive shells.")

    external = deploy.scan_running_streamers(exclude_pid=os.getpid())
    if args.preview:
        want_live = False
    elif args.takeover:
        deploy.stop_conflicting_streamers(exclude_pid=os.getpid(), unload_agents=True)
        external = []
        want_live = True
    elif args.live:
        if external:
            pids = ", ".join(f"{p['pid']} ({p['kind']})" for p in external[:3])
            raise LiveOwnershipError(
                f"Cannot start --live TUI while UDP 56700 is owned by PID {pids}. "
                "Use --takeover to replace it, or omit --live to open in safe preview mode."
            )
        want_live = True
    else:
        # Default launch: live when clear, graceful safe preview when another streamer owns UDP 56700
        want_live = not bool(external)

    from lib.fx_registry import OrchestratorEngine

    engine = OrchestratorEngine(fps=args.fps, target=args.device, live=want_live)
    if args.preset:
        engine.load_preset(args.preset, variant=args.variant, transition_sec=0.0)
    elif args.variant:
        engine.load_preset("solstice", variant=args.variant, transition_sec=0.0)
    elif args.playlist:
        engine.start_playlist(args.playlist)

    from cli.tui import InteractiveStudioTUI

    tui = InteractiveStudioTUI(engine, external_streamers=external)
    if args.live:
        # Enforce mutex upfront before entering alt-screen if --live was explicitly requested
        tui._live_lock.set_live(True)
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
    parser = argparse.ArgumentParser(
        prog="lifx-studio",
        description="Interactive CLI for deploying, modifying, and orchestrating LIFX Lighting Studio FX presets",
    )
    parser.add_argument("--live", action="store_true", help="Require live LAN streaming mode (exits non-zero if occupied; use --takeover to replace)")
    parser.add_argument("--preview", action="store_true", help="Launch TUI in safe virtual preview mode (zero UDP)")
    parser.add_argument("--takeover", action="store_true", help="Stop conflicting streamers and take over live LAN on startup")
    parser.add_argument("--preset", default=None, help="Initial preset to load in TUI")
    parser.add_argument("--variant", default=None, help="Initial preset variant in TUI")
    parser.add_argument("--playlist", default=None, help="Initial orchestration playlist to start in TUI")
    parser.add_argument("--fps", type=_finite_float, default=20.0, help="Frame rate in Hz (default: 20)")
    parser.add_argument("--device", default="all", help="Target selector (default: all)")

    sub = parser.add_subparsers(dest="subcommand")

    p_list = sub.add_parser("list", help="List built-in presets, custom presets, and playlists")
    p_list.set_defaults(func=cmd_list)

    p_status = sub.add_parser("status", help="Inspect live LAN fixtures, running streamers, daemon, and LaunchAgents")
    p_status.add_argument("--no-lan", action="store_true", help="Skip LAN UDP discovery")
    p_status.set_defaults(func=cmd_status)

    p_play = sub.add_parser("play", help="Stream a built-in or custom preset in the foreground")
    p_play.add_argument("preset", help="Preset name (built-in or custom)")
    _add_modifier_args(p_play, use_none_defaults=True)
    p_play.add_argument("--fps", type=_finite_float, default=20.0)
    p_play.add_argument("--device", default="all")
    p_play.add_argument("--takeover", action="store_true", help="Stop conflicting streamers first")
    p_play.add_argument("--dry-run", action="store_true", help="Simulate locally without UDP packets")
    p_play.add_argument("--dry-seconds", type=_finite_float, default=12.0, help="Duration for --dry-run (default: 12s)")
    p_play.set_defaults(func=cmd_play)

    p_orch = sub.add_parser("orchestrate", help="Run a multi-cue playlist with smooth cross-dissolves")
    p_orch.add_argument("playlist", help="Playlist name from config/playlists.json")
    p_orch.add_argument("--once", action="store_true", help="Play once instead of looping")
    p_orch.add_argument("--fps", type=_finite_float, default=20.0)
    p_orch.add_argument("--device", default="all")
    p_orch.add_argument("--takeover", action="store_true", help="Stop conflicting streamers first")
    p_orch.add_argument("--dry-run", action="store_true")
    p_orch.add_argument("--dry-seconds", type=_finite_float, default=20.0)
    p_orch.set_defaults(func=cmd_orchestrate)

    p_pre = sub.add_parser("preset", help="Create, inspect, or delete custom modified presets")
    pre_sub = p_pre.add_subparsers(dest="action", required=True)
    pre_save = pre_sub.add_parser("save", help="Save a custom modified preset")
    pre_save.add_argument("name", help="New custom preset name")
    pre_save.add_argument("--base", required=True, choices=list(BUILTIN_PRESET_NAMES))
    pre_save.add_argument("--description", default="")
    _add_modifier_args(pre_save)
    pre_show = pre_sub.add_parser("show", help="Show preset details & modifiers")
    pre_show.add_argument("name")
    pre_del = pre_sub.add_parser("delete", help="Delete a custom preset")
    pre_del.add_argument("name")
    p_pre.set_defaults(func=cmd_preset)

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

    p_ctl = sub.add_parser("ctl", aliases=["control"], help="Inspect or hot-control a running local studio daemon over Unix IPC")
    ctl_sub = p_ctl.add_subparsers(dest="action", required=True)
    _add_ctl_subcommands(ctl_sub)
    p_ctl.set_defaults(func=cmd_ctl)

    p_dep = sub.add_parser("deploy", help="Deploy preset/playlist as background daemon or macOS LaunchAgent, or stop")
    dep_sub = p_dep.add_subparsers(dest="action", required=True)
    for act in ("daemon", "launchagent"):
        dp = dep_sub.add_parser(act, help=f"Deploy as {act} (target: <preset>, <preset>:<variant>, or playlist:<name>)")
        dp.add_argument("target", help="Preset name, '<preset>:<variant>', or 'playlist:<name>'")
        _add_modifier_args(dp, use_none_defaults=True)
        dp.add_argument("--fps", type=_finite_float, default=20.0)
        dp.add_argument("--device", default="all")
        dp.add_argument("--once", action="store_true")
        dp.add_argument("--dry-run", action="store_true", help="Preview daemon command or LaunchAgent XML without installing")
    dep_stop = dep_sub.add_parser("stop", help="Stop running studio daemon, LaunchAgent, and conflicting streamers")
    dep_stop.add_argument("--uninstall-agent", action="store_true", help="Also remove LaunchAgent plist file")
    p_dep.set_defaults(func=cmd_deploy)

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
    parser = build_parser()
    args = parser.parse_args(sys.argv[1:])
    try:
        if getattr(args, "func", None):
            args.func(args)
        else:
            cmd_tui(args)
    except (ValueError, ConfigLoadError, DaemonIPCError, LiveOwnershipError) as exc:
        sys.stderr.write(f"Error: {exc}\n")
        sys.exit(1)


if __name__ == "__main__":
    main()
