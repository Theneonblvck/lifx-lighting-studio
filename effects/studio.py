#!/usr/bin/env python3
"""
LIFX Lighting Studio — Unified FX Preset Launcher.

List, dry-run validate, or stream any zero-dependency UDP 56700 preset to live
LIFX MultiZone fixtures from one command. Delegates all preset definitions and
validation directly to lib/fx_registry.py and transport to lib/lan_engine.py.

Usage:
    python3 effects/studio.py --list
    python3 effects/studio.py <preset> [--variant ...] [--brightness 1.0] [--speed 1.0] [--dry-run]
"""

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from lib.fx_registry import BUILTIN_PRESETS, resolve_preset
from lib.lan_engine import LiveOwnershipError, UdpMutexLock, run_dry_check, run_live_effect


def build_renderer_factory(preset_name: str, variant: str = None):
    """Resolve preset via lib/fx_registry and return (title, description, fade_factor, factory)."""
    base_key, res_variant, _mods, meta = resolve_preset(preset_name, variant_override=variant)
    builtin = BUILTIN_PRESETS[base_key]
    title = f"{meta['title']} [{res_variant}]" if res_variant else meta["title"]

    def _factory(zone_count: int, role: str, fixture_index: int, brightness: float = 1.0, speed: float = 1.0):
        return builtin["factory"](
            zone_count=zone_count,
            role=role,
            fixture_index=fixture_index,
            variant=res_variant,
            brightness=brightness,
            speed=speed,
        )

    return title, meta["description"], meta["fade_factor"], _factory


def main():
    parser = argparse.ArgumentParser(description="LIFX Lighting Studio — FX Preset Launcher")
    parser.add_argument("preset", nargs="?", choices=list(BUILTIN_PRESETS.keys()), help="Preset name to launch")
    parser.add_argument("--list", action="store_true", help="List available presets and exit")
    parser.add_argument("--variant", default=None, help="Optional variant for multi-variant presets (e.g. solstice, afterglow)")
    parser.add_argument("--brightness", type=float, default=1.0, help="Global brightness scale (0.15–2.0)")
    parser.add_argument("--speed", type=float, default=1.0, help="Tempo scale (0.2–3.0)")
    parser.add_argument("--fps", type=float, default=20.0, help="Frame rate in Hz (default: 20)")
    parser.add_argument("--device", type=str, default="all", help="Target selector (default: all)")
    parser.add_argument("--dry-run", action="store_true", help="Validate 30s locally without sending packets")
    args = parser.parse_args()

    if args.list or not args.preset:
        print("Available LIFX Lighting Studio FX Presets:\n")
        for key, meta in BUILTIN_PRESETS.items():
            var_s = f" [variants: {', '.join(meta['variants'])}]" if meta["variants"] else ""
            print(f"  {key:<18} {meta['title']} — {meta['description']}{var_s}")
        print("\nRun: python3 effects/studio.py <preset> [--brightness 1.0] [--speed 1.0]")
        return

    try:
        title, description, fade_factor, factory = build_renderer_factory(args.preset, variant=args.variant)
    except ValueError as exc:
        sys.exit(f"Error: {exc}")

    if args.dry_run:
        run_dry_check(title, description, factory, brightness=args.brightness, speed=args.speed, fps=args.fps)
    else:
        mutex = UdpMutexLock(kind="fx-script")
        try:
            mutex.acquire()
        except LiveOwnershipError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            sys.exit(1)
        try:
            run_live_effect(
                title,
                factory,
                brightness=args.brightness,
                speed=args.speed,
                fps=args.fps,
                fade_factor=fade_factor,
                target=args.device,
            )
        finally:
            mutex.release()


if __name__ == "__main__":
    main()
