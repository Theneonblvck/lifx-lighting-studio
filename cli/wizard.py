"""
Guided Interactive Wizard for LIFX Lighting Studio.

Provides four visual, step-by-step interactive flows with live 24-bit TrueColor
dual-tube previews right in the terminal (zero external dependencies):
  1. mood   — Smart Mood-to-FX Designer (4 taste questions -> live preview -> save/deploy)
  2. fx     — Custom FX Preset Builder (pick engine + variant + live modifiers -> save)
  3. show   — Multi-Cue Playlist Orchestrator Builder (compose timeline + crossfades)
  4. deploy — Live Fixture Discovery, Conflict Check & Daemon/LaunchAgent Setup
"""

import math
import os
import shutil
import sys
import textwrap
from typing import Callable, Dict, List, Optional, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from cli import deploy
from cli.tui import (
    BOLD,
    DIM,
    FG_AMBER,
    FG_CYAN,
    FG_GREEN,
    FG_MUTED,
    FG_ROSE,
    FG_WHITE,
    RESET,
    render_tube_bar,
    sanitize_display_text,
    visible_truncate,
    visible_width,
)
from lib.daemon_ipc import query_daemon_telemetry
from lib.fx_registry import (
    BUILTIN_PRESETS,
    ConfigLoadError,
    ModifierSpec,
    OrchestratorEngine,
    load_custom_presets,
    load_playlists,
    resolve_preset,
    save_custom_preset,
    save_playlist,
    validate_identifier,
)
from lib.lan_engine import clamp, discover_multizone_fixtures


def _term_cols() -> int:
    return max(40, shutil.get_terminal_size((80, 24)).columns)


def _print_wrapped(text: str, cols: Optional[int] = None, indent: str = "  ", color: str = ""):
    width = _term_cols() if cols is None else max(24, int(cols))
    clean = sanitize_display_text(text)
    if not clean:
        return
    wrapped = textwrap.wrap(
        clean,
        width=max(12, width - len(indent)),
        break_long_words=True,
        break_on_hyphens=False,
    )
    for line in wrapped:
        if color:
            print(f"{indent}{color}{line}{RESET}")
        else:
            print(f"{indent}{line}")


class WizardCancelled(Exception):
    """Raised when the user quits a wizard cleanly."""


class WizardBack(Exception):
    """Raised when the user asks to go back one step."""


# ---------------------------------------------------------------------------
# TrueColor Preview Synthesis Helpers
# ---------------------------------------------------------------------------


def synthesize_preview_snapshots(
    preset_name: str,
    variant: Optional[str] = None,
    modifiers: Optional[ModifierSpec] = None,
    sample_times: Tuple[float, ...] = (2.0, 12.0, 24.0),
) -> List[Tuple[float, List[tuple], List[tuple]]]:
    """Render deterministic Top + Bottom 24-zone HSBK frames at chosen timestamps (zero UDP)."""
    engine = OrchestratorEngine(fps=10.0, live=False)
    engine.load_preset(preset_name, variant=variant, modifiers=modifiers, transition_sec=0.0)
    top_serial = next((f["serial"] for f in engine.fixtures if f["role"] == "top"), engine.fixtures[0]["serial"])
    bot_serial = next((f["serial"] for f in engine.fixtures if f["role"] == "bottom"), engine.fixtures[-1]["serial"])

    dt = 0.2
    max_t = max(sample_times) if sample_times else 2.0
    targets = sorted(set(sample_times))
    target_idx = 0
    snapshots = []
    t = 0.0
    steps = int(round(max_t / dt)) + 1
    for _ in range(steps):
        frames = engine.step_frame(dt)
        t += dt
        while target_idx < len(targets) and t >= targets[target_idx] - 1e-6:
            snapshots.append((targets[target_idx], frames.get(top_serial, []), frames.get(bot_serial, [])))
            target_idx += 1
        if target_idx >= len(targets):
            break
    return snapshots


_SWATCH_CACHE: Dict[tuple, str] = {}


def mini_swatch(
    preset_name: str,
    variant: Optional[str] = None,
    modifiers: Optional[ModifierSpec] = None,
    cells: int = 12,
) -> str:
    """Compact TrueColor swatch representing a preset's visual signature."""
    n_cells = max(4, int(cells))
    cache_key = None
    if preset_name in BUILTIN_PRESETS:
        mod_key = tuple(sorted(modifiers.to_dict().items())) if modifiers is not None else None
        cache_key = (preset_name, variant, mod_key, n_cells)
        cached = _SWATCH_CACHE.get(cache_key)
        if cached is not None:
            return cached
    snaps = synthesize_preview_snapshots(preset_name, variant=variant, modifiers=modifiers, sample_times=(2.0,))
    if not snaps:
        return ""
    _t, top_z, _bot_z = snaps[0]
    bar = render_tube_bar(top_z, cells_per_zone=1, max_cells=n_cells)
    if cache_key is not None:
        _SWATCH_CACHE[cache_key] = bar
    return bar


def print_dual_tube_preview(
    title: str,
    preset_name: str,
    variant: Optional[str] = None,
    modifiers: Optional[ModifierSpec] = None,
    sample_times: Tuple[float, ...] = (3.0, 14.0),
):
    cols = _term_cols()
    snaps = synthesize_preview_snapshots(preset_name, variant=variant, modifiers=modifiers, sample_times=sample_times)
    v_str = f" [{sanitize_display_text(variant)}]" if variant else ""
    hdr = f"  {BOLD}{FG_AMBER}Live Preview:{RESET} {BOLD}{FG_WHITE}{sanitize_display_text(title)}{RESET}{FG_CYAN}{v_str}{RESET}"
    print()
    print(visible_truncate(hdr, cols))
    for ts, top_z, bot_z in snaps:
        max_z = max(len(top_z), len(bot_z), 1)
        max_bar_cells = max(8, cols - 23)
        cells = 2 if (max_z * 2 <= max_bar_cells) else 1
        top_bar = render_tube_bar(top_z, cells_per_zone=cells, max_cells=max_bar_cells)
        bot_bar = render_tube_bar(bot_z, cells_per_zone=cells, max_cells=max_bar_cells)
        avg_tb = int(round(sum(z[2] for z in top_z) / max(1, len(top_z)) * 100))
        avg_tk = int(round(sum(z[3] for z in top_z) / max(1, len(top_z))))
        avg_bb = int(round(sum(z[2] for z in bot_z) / max(1, len(bot_z)) * 100))
        avg_bk = int(round(sum(z[3] for z in bot_z) / max(1, len(bot_z))))
        print(f"  {DIM}t={ts:4.1f}s{RESET}")
        print(visible_truncate(f"    {BOLD}TOP{RESET} {top_bar}  {FG_MUTED}{avg_tb:2d}% · {avg_tk:4d}K{RESET}", cols))
        print(visible_truncate(f"    {BOLD}BOT{RESET} {bot_bar}  {FG_MUTED}{avg_bb:2d}% · {avg_bk:4d}K{RESET}", cols))


# ---------------------------------------------------------------------------
# Styled Terminal Prompt Primitives
# ---------------------------------------------------------------------------


def _banner(title: str, step: int = 0, total: int = 0, subtitle: str = ""):
    cols = _term_cols()
    print()
    rule = f"{DIM}{'─' * min(68, cols)}{RESET}"
    print(rule)
    if step and total:
        dots = "".join(f"{FG_AMBER}●{RESET}" if i < step else f"{DIM}○{RESET}" for i in range(total))
        prog = f"  {FG_CYAN}Step {step}/{total}{RESET} {dots}"
    else:
        prog = ""
    print(visible_truncate(f"{BOLD}{FG_AMBER}✦ {sanitize_display_text(title)}{RESET}{prog}", cols))
    if subtitle:
        _print_wrapped(subtitle, cols=cols, indent="  ", color=FG_MUTED)
    print(rule)


def _ask_text(prompt: str, default: str = "", allow_back: bool = False) -> str:
    hint = f" {DIM}[{default}]{RESET}" if default != "" else ""
    nav = f" {DIM}(b=back, q=quit){RESET}" if allow_back else f" {DIM}(q=quit){RESET}"
    try:
        raw = input(f"\n{FG_AMBER}›{RESET} {BOLD}{prompt}{RESET}{hint}{nav}: ").strip()
    except (KeyboardInterrupt, EOFError):
        raise WizardCancelled()
    if raw.lower() in ("q", "quit", "exit"):
        raise WizardCancelled()
    if allow_back and raw.lower() in ("b", "back"):
        raise WizardBack()
    return raw if raw else default


def _ask_valid_identifier(
    prompt: str,
    default: str,
    kind: str = "preset",
    allow_back: bool = True,
    forbid_builtins: bool = False,
) -> str:
    """Prompt for a preset or playlist identifier and validate upfront with retry."""
    while True:
        raw = _ask_text(prompt, default=default, allow_back=allow_back)
        try:
            clean = validate_identifier(raw, kind=kind)
            if forbid_builtins and clean in BUILTIN_PRESETS:
                raise ValueError(f"'{clean}' is a built-in preset name; choose a unique custom name")
            return clean
        except ValueError as exc:
            _print_wrapped(str(exc), indent="  ", color=FG_ROSE)


def _ask_float(prompt: str, default: float, lo: float, hi: float, allow_back: bool = False) -> float:
    while True:
        raw = _ask_text(f"{prompt} ({lo}..{hi})", default=f"{default:g}", allow_back=allow_back)
        try:
            val = float(raw)
            if not math.isfinite(val):
                raise ValueError("non-finite")
            return clamp(val, lo, hi)
        except ValueError:
            print(f"  {FG_ROSE}Please enter a finite number between {lo} and {hi}.{RESET}")


def _ask_bool(prompt: str, default: bool = False, allow_back: bool = False) -> bool:
    d_str = "y" if default else "n"
    while True:
        raw = _ask_text(f"{prompt} (y/n)", default=d_str, allow_back=allow_back).lower()
        if raw in ("y", "yes", "true", "1"):
            return True
        if raw in ("n", "no", "false", "0"):
            return False
        print(f"  {FG_ROSE}Please enter y or n.{RESET}")


def _ask_choice(
    prompt: str,
    options: List[Tuple[str, str, str]],
    default_idx: int = 1,
    allow_back: bool = False,
) -> str:
    """Display width-safe numbered menu options `(key, label, detail)` and return selected `key`."""
    cols = _term_cols()
    print()
    for idx, (_key, label, detail) in enumerate(options, start=1):
        prefix = f"  {FG_CYAN}[{idx}]{RESET} "
        rec = f" {FG_GREEN}(default){RESET}" if idx == default_idx else ""
        avail = max(12, cols - visible_width(prefix) - visible_width(rec))
        fitted_lbl = visible_truncate(f"{BOLD}{FG_WHITE}{label}{RESET}", avail)
        print(f"{prefix}{fitted_lbl}{rec}")
        if detail:
            _print_wrapped(detail, cols=cols, indent="      ", color=FG_MUTED)

    while True:
        raw = _ask_text(prompt, default=str(default_idx), allow_back=allow_back)
        if raw.isdigit():
            num = int(raw)
            if 1 <= num <= len(options):
                return options[num - 1][0]
        # Also accept typing the key directly
        for key, _lbl, _det in options:
            if raw.lower() == key.lower():
                return key
        print(f"  {FG_ROSE}Enter 1–{len(options)} (or a valid option name).{RESET}")


# ---------------------------------------------------------------------------
# Track 1: Smart Mood-to-FX Guided Designer
# ---------------------------------------------------------------------------


MOOD_MAP: Dict[str, Tuple[str, Optional[str], str]] = {
    "hearth": ("solstice", "hearth", "Warm layered ember garnet, copper & honey buoyancy"),
    "lounge": ("solstice", "ember_lounge", "Deep late-night mahogany, smoked ruby & taper candle glow"),
    "afterglow": ("afterglow", "afterglow", "Sensual rose-crimson melting into warm amber embers"),
    "overnight": ("afterglow", "lowtide", "Overnight smoky teal -> indigo -> deep violet 5h dimming & slowing arc"),
    "starlight": ("night_sky", None, "Deep twilight blue-violet sky with localized twinkling starlight"),
    "ocean": ("bioluminescence", None, "Pelagic darkness with glowing dinoflagellate teal wakes"),
    "aurora": ("aurora_curtain", None, "Vertical folding emerald & violet polar curtain"),
    "rain": ("monsoon_glass", None, "Rain-washed storm indigo with warm amber droplet bokeh"),
    "prism": ("stained_prism", None, "Slanted solar caustics with physical prismatic fringes"),
    "zen": ("zen_tide", None, "James Turrell architectural Kelvin tide & raked-sand ribs"),
    "kinetic": ("pendulum_loom", None, "Polyrhythmic phasing pendulums & hourglass geometry"),
}

MOOD_OPTIONS: List[Tuple[str, str, str]] = [
    ("hearth", "Cozy Hearth & Warm Ember", "Multi-layered terracotta, molten copper, honey & candlelight"),
    ("lounge", "Deep Late-Night Smolder", "Intimate low-luminance mahogany, ruby & aged amber"),
    ("afterglow", "Late-Night Afterglow", "Sensual low-luminance rose-crimson melting into warm amber embers"),
    ("overnight", "Overnight Lowtide Drift", "Smoky teal -> indigo -> deep violet 5h sleep sink (dims & slows)"),
    ("starlight", "Starlight Night Sky", "Deep twilight blue-violet canopy with localized twinkling stars"),
    ("aurora", "Ethereal Boreal Sky", "Emerald bottom drapery rising into violet/rose upper corona"),
    ("rain", "Neo-Noir Rainy Window", "Storm indigo glass with gliding warm streetlamp bokeh"),
    ("ocean", "Abyssal Bioluminescence", "Living teal-aqua swimmers with decaying phosphor trails"),
    ("prism", "Cathedral Solar Prism", "Slow slanted sunlight shafts with real spectral edges"),
    ("zen", "Minimalist Architectural Zen", "Ultra-low-sat 1750K–5800K Kelvin sculpture & sand ribs"),
    ("kinetic", "Hypnotic Kinetic Weave", "Polyrhythmic pendulums drifting in & out of sync"),
]


def wizard_mood(
    on_apply: Optional[Callable] = None,
    before_deploy: Optional[Callable[[], None]] = None,
    runtime_dir: Optional[str] = None,
) -> Optional[dict]:
    """4-step mood-driven FX recommender with live TrueColor preview, save, and deploy."""
    state = {
        "vibe": "hearth",
        "brightness": 0.95,
        "speed": 0.90,
        "twist": "pure",
    }
    step = 1
    while True:
        try:
            if step == 1:
                _banner("Mood-to-FX Designer", 1, 5, "Pick the atmosphere you want the room to feel like.")
                state["vibe"] = _ask_choice("Choose mood", MOOD_OPTIONS, default_idx=1, allow_back=False)
                step = 2

            elif step == 2:
                _banner("Mood-to-FX Designer", 2, 5, "Dial the overall room luminance.")
                bri_opts = [
                    ("0.55", "Whisper-Dim Sleep (0.55x)", "Gentle nightlight floor — very easy on dark-adapted eyes"),
                    ("0.80", "Intimate Night Lounge (0.80x)", "Rich depth for late-night listening or winding down"),
                    ("1.00", "Balanced Ambient (1.00x)", "Signature studio calibration across both tubes"),
                    ("1.30", "Luminous Showcase (1.30x)", "Vibrant evening wall presence with brighter blooms"),
                ]
                state["brightness"] = float(_ask_choice("Choose brightness", bri_opts, default_idx=3, allow_back=True))
                step = 3

            elif step == 3:
                _banner("Mood-to-FX Designer", 3, 5, "Choose how fast the layers evolve.")
                spd_opts = [
                    ("0.60", "Glacial Stillness (0.60x)", "Meditative, barely-perceptible thermal drift"),
                    ("0.85", "Unhurried Breathing (0.85x)", "Relaxed conversational room tempo"),
                    ("1.00", "Natural Studio Flow (1.00x)", "Balanced default multi-layer cadence"),
                    ("1.45", "Lively Kinetic Energy (1.45x)", "Noticeably more active waves, crossings & blooms"),
                ]
                state["speed"] = float(_ask_choice("Choose motion pace", spd_opts, default_idx=2, allow_back=True))
                step = 4

            elif step == 4:
                _banner("Mood-to-FX Designer", 4, 5, "Apply an optional tonal or spatial twist.")
                twist_opts = [
                    ("pure", "Keep Signature Palette", "Zero hue or Kelvin shift — pure preset tuning"),
                    ("warmer", "Warmer & Candlelit", "-450K Kelvin shift, -8° warmer hue bias"),
                    ("cooler", "Airy & Crisp", "+550K Kelvin shift, +12° cooler tint"),
                    ("pastel", "Soft Architectural Pastel", "0.70x saturation for gentler diffused wall wash"),
                    ("invert", "Invert Vertical Strata", "Flip Top ↔ Bottom choreography"),
                ]
                state["twist"] = _ask_choice("Choose tonal/spatial twist", twist_opts, default_idx=1, allow_back=True)
                step = 5

            elif step == 5:
                base_key, variant, mood_desc = MOOD_MAP[state["vibe"]]
                mods = ModifierSpec(brightness=state["brightness"], speed=state["speed"])
                if state["twist"] == "warmer":
                    mods.kelvin_offset = -450.0
                    mods.hue_shift = -8.0
                elif state["twist"] == "cooler":
                    mods.kelvin_offset = 550.0
                    mods.hue_shift = 12.0
                elif state["twist"] == "pastel":
                    mods.sat_scale = 0.70
                elif state["twist"] == "invert":
                    mods.flip_vertical = True
                mods = mods.clamped()

                _banner("Mood-to-FX Designer — Preview & Launch", 5, 5, mood_desc)
                print_dual_tube_preview(BUILTIN_PRESETS[base_key]["title"], base_key, variant=variant, modifiers=mods)
                print()
                cfg_line = (
                    f"Config: base={base_key}"
                    f"{f' [{variant}]' if variant else ''} · bri={mods.brightness}x · spd={mods.speed}x · "
                    f"hue={mods.hue_shift:+.0f}° · sat={mods.sat_scale}x · K={mods.kelvin_offset:+.0f} · "
                    f"flip={'on' if mods.flip_vertical else 'off'}"
                )
                _print_wrapped(cfg_line, indent="  ", color=FG_MUTED)

                act_opts = [
                    ("save_only", "Save as Custom Preset", "Persist to config/custom_presets.json for anytime reuse"),
                    ("deploy_daemon", "Save & Deploy as Background Daemon", "Persist preset and stream live detached to fixtures"),
                    ("deploy_agent", "Save & Install Persistent LaunchAgent", "Persist preset and auto-run on macOS login"),
                    ("apply", "Load Into Studio Session", "Return this tuned look to the live studio / preview without saving"),
                    ("tweak", "Fine-Tune Every Slider", "Jump into the Custom FX Builder pre-loaded with this look"),
                ]
                action = _ask_choice("What would you like to do with this FX?", act_opts, default_idx=1, allow_back=True)
                result = {"kind": "preset", "preset": base_key, "base": base_key, "variant": variant, "modifiers": mods}

                if action == "tweak":
                    return wizard_fx(
                        initial_base=base_key,
                        initial_variant=variant,
                        initial_mods=mods,
                        on_apply=on_apply,
                        before_deploy=before_deploy,
                        runtime_dir=runtime_dir,
                    )

                if action in ("save_only", "deploy_daemon", "deploy_agent"):
                    default_name = f"{state['vibe']}_{state['twist']}" if state["twist"] != "pure" else f"my_{state['vibe']}"
                    cname = _ask_valid_identifier(
                        "Custom preset name",
                        default=default_name,
                        kind="preset",
                        allow_back=True,
                        forbid_builtins=True,
                    )
                    cdesc = _ask_text("Description", default=mood_desc, allow_back=True)
                    try:
                        save_custom_preset(cname, base_key, variant, mods, description=cdesc)
                    except ConfigLoadError as exc:
                        print()
                        _print_wrapped(f"Cannot save custom preset: {exc}", indent="  ", color=FG_ROSE)
                        return None
                    except ValueError as exc:
                        _print_wrapped(str(exc), indent="  ", color=FG_ROSE)
                        continue
                    result["preset"] = cname
                    print(f"\n  {FG_GREEN}✓ Saved custom preset '{cname}' -> config/custom_presets.json{RESET}")

                    if action == "deploy_daemon":
                        if before_deploy:
                            before_deploy()
                        ok, msg, _pid = deploy.deploy_background_daemon(
                            "preset",
                            cname,
                            variant=variant,
                            modifiers=mods.to_dict(),
                            exclude_pid=os.getpid(),
                            runtime_dir=runtime_dir,
                        )
                        print(f"  {FG_GREEN if ok else FG_ROSE}{msg}{RESET}")
                        if ok:
                            result["deployed"] = "daemon"
                        result["deploy_ok"] = ok
                        result["deploy_msg"] = msg
                    elif action == "deploy_agent":
                        if before_deploy:
                            before_deploy()
                        ok, msg = deploy.install_launchagent(
                            "preset",
                            cname,
                            variant=variant,
                            modifiers=mods.to_dict(),
                            dry_run=False,
                            exclude_pid=os.getpid(),
                            runtime_dir=runtime_dir,
                        )
                        print(f"  {FG_GREEN if ok else FG_ROSE}{msg}{RESET}")
                        if ok:
                            result["deployed"] = "launchagent"
                        result["deploy_ok"] = ok
                        result["deploy_msg"] = msg

                if on_apply:
                    on_apply(result)
                return result
        except WizardBack:
            step = max(1, step - 1)


# ---------------------------------------------------------------------------
# Track 2: Custom FX Preset Builder (Full Parameter Sculpting)
# ---------------------------------------------------------------------------


def wizard_fx(
    initial_base: Optional[str] = None,
    initial_variant: Optional[str] = None,
    initial_mods: Optional[ModifierSpec] = None,
    on_apply: Optional[Callable] = None,
    before_deploy: Optional[Callable[[], None]] = None,
    runtime_dir: Optional[str] = None,
) -> Optional[dict]:
    """Guided step-by-step custom FX preset sculptor with TrueColor swatch catalog."""
    base_key = initial_base or "solstice"
    variant = initial_variant
    mods = initial_mods.clamped() if initial_mods else ModifierSpec()
    step = 2 if initial_base else 1

    while True:
        try:
            if step == 1:
                _banner("Custom FX Preset Builder", 1, 4, "Select a generative base engine (live TrueColor previews).")
                opts = []
                for key, meta in BUILTIN_PRESETS.items():
                    sw = mini_swatch(key, variant=meta["default_variant"])
                    opts.append((key, f"{meta['title']} ({key})  {sw}", meta["description"]))
                base_key = _ask_choice("Choose base engine", opts, default_idx=1, allow_back=False)
                variants = BUILTIN_PRESETS[base_key]["variants"]
                if variants:
                    v_opts = [(v, f"{v}  {mini_swatch(base_key, variant=v)}", f"{base_key} palette variant") for v in variants]
                    variant = _ask_choice(f"Choose {base_key} palette variant", v_opts, default_idx=1, allow_back=True)
                else:
                    variant = None
                step = 2

            elif step == 2:
                _banner("Custom FX Preset Builder", 2, 4, f"Sculpt modifiers for {base_key}{f' [{variant}]' if variant else ''}.")
                mods = ModifierSpec(
                    brightness=_ask_float("Brightness scale", mods.brightness, 0.15, 2.0, allow_back=True),
                    speed=_ask_float("Speed scale", mods.speed, 0.20, 3.0, allow_back=True),
                    hue_shift=_ask_float("Hue rotation degrees", mods.hue_shift, -180.0, 180.0, allow_back=True),
                    sat_scale=_ask_float("Saturation multiplier", mods.sat_scale, 0.0, 1.5, allow_back=True),
                    kelvin_offset=_ask_float("Kelvin shift", mods.kelvin_offset, -1500.0, 2000.0, allow_back=True),
                    flip_vertical=_ask_bool("Flip Top ↔ Bottom vertical roles?", mods.flip_vertical, allow_back=True),
                    mirror_horizontal=_ask_bool("Mirror horizontal Left ↔ Right flow?", mods.mirror_horizontal, allow_back=True),
                ).clamped()
                step = 3

            elif step == 3:
                _banner("Custom FX Preset Builder — Preview & Save", 3, 4, "Verify your custom look before saving.")
                print_dual_tube_preview(f"Custom {BUILTIN_PRESETS[base_key]['title']}", base_key, variant=variant, modifiers=mods)
                keep = _ask_choice(
                    "Happy with this preview?",
                    [
                        ("save", "Yes — Name & Save Custom Preset", "Write to config/custom_presets.json"),
                        ("retune", "Adjust Modifiers Again", "Re-enter brightness, speed, hue, sat & Kelvin"),
                        ("apply_unsaved", "Use Now Without Saving", "Return to studio session directly"),
                    ],
                    default_idx=1,
                    allow_back=True,
                )
                if keep == "retune":
                    step = 2
                    continue
                if keep == "apply_unsaved":
                    res = {"kind": "preset", "preset": base_key, "base": base_key, "variant": variant, "modifiers": mods}
                    if on_apply:
                        on_apply(res)
                    return res
                step = 4

            elif step == 4:
                _banner("Custom FX Preset Builder — Save & Deploy", 4, 4, "Give your custom preset a memorable name.")
                while True:
                    cname = _ask_valid_identifier(
                        "Preset name (e.g. midnight_amber)",
                        default=f"custom_{base_key}",
                        kind="preset",
                        allow_back=True,
                        forbid_builtins=True,
                    )
                    cdesc = _ask_text("Short description", default=f"Custom tuned {BUILTIN_PRESETS[base_key]['title']}", allow_back=True)
                    try:
                        save_custom_preset(cname, base_key, variant, mods, description=cdesc)
                        break
                    except ConfigLoadError as exc:
                        print()
                        _print_wrapped(f"Cannot save custom preset: {exc}", indent="  ", color=FG_ROSE)
                        return None
                    except ValueError as exc:
                        _print_wrapped(str(exc), indent="  ", color=FG_ROSE)

                print(f"\n  {FG_GREEN}✓ Saved '{cname}' to config/custom_presets.json{RESET}")
                next_act = _ask_choice(
                    "Next step",
                    [
                        ("done", "Done — Return (keep current live fixtures untouched)", ""),
                        ("daemon", "Deploy Live as Detached Background Daemon", "Stops conflicting streamers & streams immediately"),
                        ("agent", "Install as Persistent macOS LaunchAgent", "Streams live and auto-starts on login"),
                    ],
                    default_idx=1,
                    allow_back=False,
                )
                res = {"kind": "preset", "preset": cname, "base": base_key, "variant": variant, "modifiers": mods}
                if next_act == "daemon":
                    if before_deploy:
                        before_deploy()
                    ok, msg, _pid = deploy.deploy_background_daemon(
                        "preset",
                        cname,
                        variant=variant,
                        modifiers=mods.to_dict(),
                        exclude_pid=os.getpid(),
                        runtime_dir=runtime_dir,
                    )
                    print(f"  {FG_GREEN if ok else FG_ROSE}{msg}{RESET}")
                    if ok:
                        res["deployed"] = "daemon"
                    res["deploy_ok"] = ok
                    res["deploy_msg"] = msg
                elif next_act == "agent":
                    if before_deploy:
                        before_deploy()
                    ok, msg = deploy.install_launchagent(
                        "preset",
                        cname,
                        variant=variant,
                        modifiers=mods.to_dict(),
                        dry_run=False,
                        exclude_pid=os.getpid(),
                        runtime_dir=runtime_dir,
                    )
                    print(f"  {FG_GREEN if ok else FG_ROSE}{msg}{RESET}")
                    if ok:
                        res["deployed"] = "launchagent"
                    res["deploy_ok"] = ok
                    res["deploy_msg"] = msg

                if on_apply:
                    on_apply(res)
                return res
        except WizardBack:
            step = max(1, step - 1)


# ---------------------------------------------------------------------------
# Track 3: Multi-Cue Show / Playlist Orchestrator Builder
# ---------------------------------------------------------------------------


STARTER_ARCS = {
    "blank": ("Start from Blank Cue List", []),
    "evening": (
        "Evening Wind-Down Arc (Golden Hour -> Hearth -> Rain Glass -> Deep Ember)",
        [
            {"preset": "solstice", "variant": "golden_hour", "duration_sec": 120, "transition_sec": 8},
            {"preset": "solstice", "variant": "hearth", "duration_sec": 150, "transition_sec": 8},
            {"preset": "monsoon_glass", "duration_sec": 120, "transition_sec": 8},
            {"preset": "solstice", "variant": "ember_lounge", "duration_sec": 180, "transition_sec": 10},
        ],
    ),
    "gallery": (
        "Modern Gallery Cycle (Zen Tide -> Cathedral Prism -> Pendulum Loom)",
        [
            {"preset": "zen_tide", "duration_sec": 120, "transition_sec": 10},
            {"preset": "stained_prism", "duration_sec": 90, "transition_sec": 8},
            {"preset": "pendulum_loom", "duration_sec": 90, "transition_sec": 8},
        ],
    ),
    "cosmos": (
        "Cosmic & Deep Ocean (Boreal Curtain -> Abyssal Bioluminescence -> Pendulum Loom)",
        [
            {"preset": "aurora_curtain", "duration_sec": 120, "transition_sec": 9},
            {"preset": "bioluminescence", "duration_sec": 120, "transition_sec": 9},
            {"preset": "pendulum_loom", "duration_sec": 90, "transition_sec": 8},
        ],
    ),
    "midnight": (
        "Midnight Unwind (Afterglow -> Night Sky -> Lowtide Overnight)",
        [
            {"preset": "afterglow", "variant": "afterglow", "duration_sec": 150, "transition_sec": 10},
            {"preset": "night_sky", "duration_sec": 180, "transition_sec": 10},
            {"preset": "afterglow", "variant": "lowtide", "duration_sec": 300, "transition_sec": 12},
        ],
    ),
}


def _print_cue_timeline(cues: List[dict]):
    cols = _term_cols()
    if not cues:
        print(f"  {DIM}(no cues yet){RESET}")
        return
    total_s = sum(float(c.get("duration_sec", 60)) for c in cues)
    hdr = f"  {BOLD}{FG_CYAN}Cue Timeline{RESET} ({len(cues)} cues · ~{int(total_s // 60)}m {int(total_s % 60)}s cycle):"
    print()
    print(visible_truncate(hdr, cols))
    sw_cells = 8 if cols <= 84 else 12
    for idx, c in enumerate(cues, start=1):
        try:
            sw = mini_swatch(
                c["preset"],
                variant=c.get("variant"),
                modifiers=ModifierSpec.from_dict(c.get("modifiers")),
                cells=sw_cells,
            )
        except Exception:
            sw = f"{FG_ROSE}(missing){RESET}"
        v_s = f"[{sanitize_display_text(c['variant'])}]" if c.get("variant") else ""
        line = (
            f"    {FG_AMBER}{idx}.{RESET} {sw}  {BOLD}{sanitize_display_text(c['preset'])}{RESET}{FG_CYAN}{v_s}{RESET}  "
            f"{FG_MUTED}hold {c.get('duration_sec', 60):g}s ↝ xfade {c.get('transition_sec', 6):g}s{RESET}"
        )
        print(visible_truncate(line, cols))


def wizard_show(
    on_apply: Optional[Callable] = None,
    before_deploy: Optional[Callable[[], None]] = None,
    runtime_dir: Optional[str] = None,
) -> Optional[dict]:
    """Guided multi-cue playlist orchestration builder with visual timeline."""
    pl_name = "my_show"
    pl_desc = "Custom orchestrated FX show"
    loop = True
    cues: List[dict] = []
    step = 1

    while True:
        try:
            if step == 1:
                _banner("Show / Playlist Orchestrator Wizard", 1, 3, "Name your show and optionally start from a curated arc.")
                pl_name = _ask_valid_identifier(
                    "Playlist name (e.g. friday_lounge)",
                    default=pl_name,
                    kind="playlist",
                    allow_back=False,
                )
                pl_desc = _ask_text("Short description", default=pl_desc, allow_back=True)
                loop = _ask_bool("Loop playlist continuously?", default=True, allow_back=True)
                arc_opts = [(k, lbl, f"{len(arc)} starter cues" if arc else "Build every cue yourself") for k, (lbl, arc) in STARTER_ARCS.items()]
                arc_key = _ask_choice("Starter template", arc_opts, default_idx=2, allow_back=True)
                cues = [dict(c) for c in STARTER_ARCS[arc_key][1]]
                step = 2

            elif step == 2:
                _banner("Show / Playlist Orchestrator Wizard", 2, 3, f"Compose cues for '{pl_name}'.")
                _print_cue_timeline(cues)
                act = _ask_choice(
                    "Cue editor action",
                    [
                        ("add", "Add a Cue", "Pick any built-in or custom preset + hold & crossfade timing"),
                        ("remove", "Remove Last Cue", "Pop the final cue from the timeline"),
                        ("finish", "Review & Save Playlist", "Proceed to dry-run check & deployment options"),
                    ],
                    default_idx=1 if not cues else 3,
                    allow_back=True,
                )
                if act == "remove":
                    if cues:
                        removed = cues.pop()
                        print(f"  {FG_MUTED}Removed cue '{removed['preset']}'.{RESET}")
                    continue
                if act == "finish":
                    if not cues:
                        print(f"  {FG_ROSE}Add at least one cue before saving.{RESET}")
                        continue
                    step = 3
                    continue

                # Add a cue
                all_opts = []
                for key, meta in BUILTIN_PRESETS.items():
                    all_opts.append((key, f"{meta['title']} ({key})  {mini_swatch(key, meta['default_variant'])}", meta["category"]))
                for cname, entry in sorted(load_custom_presets().items()):
                    mods_c = ModifierSpec.from_dict(entry.get("modifiers"))
                    all_opts.append((cname, f"★ {cname}  {mini_swatch(cname, entry.get('variant'), mods_c)}", f"custom/{entry['base']}"))
                chosen = _ask_choice("Select preset for this cue", all_opts, default_idx=1, allow_back=True)
                base_k, res_var, res_mods, meta = resolve_preset(chosen)
                if meta["variants"] and not meta["custom"]:
                    v_opts = [(v, v, "") for v in meta["variants"]]
                    res_var = _ask_choice(f"Select {chosen} variant", v_opts, default_idx=1, allow_back=True)
                hold = _ask_float("Hold duration (seconds)", 90.0, 5.0, 3600.0, allow_back=True)
                xfade = _ask_float("Smooth cross-dissolve duration (seconds)", 8.0, 1.0, 30.0, allow_back=True)
                cue_bri = _ask_float("Cue brightness scale", res_mods.brightness, 0.15, 2.0, allow_back=True)
                cue = {
                    "preset": chosen,
                    "duration_sec": hold,
                    "transition_sec": xfade,
                    "modifiers": ModifierSpec(
                        brightness=cue_bri,
                        speed=res_mods.speed,
                        hue_shift=res_mods.hue_shift,
                        sat_scale=res_mods.sat_scale,
                        kelvin_offset=res_mods.kelvin_offset,
                        flip_vertical=res_mods.flip_vertical,
                        mirror_horizontal=res_mods.mirror_horizontal,
                    ).to_dict(),
                }
                if res_var:
                    cue["variant"] = res_var
                cues.append(cue)

            elif step == 3:
                _banner("Show / Playlist Orchestrator — Save & Deploy", 3, 3, f"Final review for '{pl_name}'.")
                _print_cue_timeline(cues)
                try:
                    save_playlist(pl_name, pl_desc, cues, loop=loop)
                except ConfigLoadError as exc:
                    print()
                    _print_wrapped(f"Cannot save playlist: {exc}", indent="  ", color=FG_ROSE)
                    return None
                except ValueError as exc:
                    _print_wrapped(str(exc), indent="  ", color=FG_ROSE)
                    step = 1
                    continue
                print(f"\n  {FG_GREEN}✓ Saved playlist '{pl_name}' ({len(cues)} cues) -> config/playlists.json{RESET}")

                next_act = _ask_choice(
                    "Deploy or return?",
                    [
                        ("done", "Done — Save Only (keep current live fixtures untouched)", ""),
                        ("daemon", "Deploy Playlist Live as Detached Daemon", "Runs smoothly in background across all cues"),
                        ("agent", "Install Playlist as Persistent macOS LaunchAgent", "Auto-runs on login with KeepAlive"),
                    ],
                    default_idx=1,
                    allow_back=False,
                )
                res = {"kind": "playlist", "playlist": pl_name}
                if next_act == "daemon":
                    if before_deploy:
                        before_deploy()
                    ok, msg, _pid = deploy.deploy_background_daemon(
                        "playlist", pl_name, loop=loop, exclude_pid=os.getpid(), runtime_dir=runtime_dir
                    )
                    print(f"  {FG_GREEN if ok else FG_ROSE}{msg}{RESET}")
                    if ok:
                        res["deployed"] = "daemon"
                    res["deploy_ok"] = ok
                    res["deploy_msg"] = msg
                elif next_act == "agent":
                    if before_deploy:
                        before_deploy()
                    ok, msg = deploy.install_launchagent(
                        "playlist", pl_name, loop=loop, dry_run=False, exclude_pid=os.getpid(), runtime_dir=runtime_dir
                    )
                    print(f"  {FG_GREEN if ok else FG_ROSE}{msg}{RESET}")
                    if ok:
                        res["deployed"] = "launchagent"
                    res["deploy_ok"] = ok
                    res["deploy_msg"] = msg

                if on_apply:
                    on_apply(res)
                return res
        except WizardBack:
            step = max(1, step - 1)


# ---------------------------------------------------------------------------
# Track 4: Live Fixture Discovery & Deployment Setup Wizard
# ---------------------------------------------------------------------------


def wizard_deploy(
    on_apply: Optional[Callable] = None,
    skip_lan_probe: bool = False,
    before_deploy: Optional[Callable[[], None]] = None,
    runtime_dir: Optional[str] = None,
) -> Optional[dict]:
    """Guided deployment wizard: inspects fixtures/conflicts/daemon IPC, picks target & runtime mode."""
    target_mode = "preset"
    target_name = "solstice"
    variant = "hearth"
    deploy_mode = "dry_run"
    step = 1

    while True:
        try:
            if step == 1:
                cols = _term_cols()
                _banner("Live Deployment Wizard", 1, 4, "Scanning environment, active streamers, daemon IPC & LAN fixtures.")
                streamers = deploy.scan_running_streamers(exclude_pid=os.getpid(), runtime_dir=runtime_dir)
                agents = deploy.launchagent_status()
                telem = query_daemon_telemetry(runtime_dir=runtime_dir, timeout=0.25)
                if not skip_lan_probe:
                    fixtures = discover_multizone_fixtures(timeout=1.6)
                    print(f"  {BOLD}LAN Fixtures Found:{RESET} {len(fixtures)}")
                    for f in fixtures:
                        fx_line = f"    • {sanitize_display_text(f['label'])} ({f['role']}) id:{f['serial']} @ {f['ip']} [{f['zones_count']}z]"
                        print(visible_truncate(fx_line, cols))
                else:
                    print(f"  {DIM}LAN probe skipped (--preview mode).{RESET}")

                print(f"  {BOLD}Active Local Streamers:{RESET} {len(streamers)}")
                for s in streamers:
                    prefix_s = f"    • PID {s['pid']} [{s['kind']}] "
                    cmd_budget = max(12, cols - visible_width(prefix_s))
                    cmd_clean = visible_truncate(sanitize_display_text(s["command"]), cmd_budget)
                    print(f"{prefix_s}{DIM}{cmd_clean}{RESET}")

                if telem:
                    cstate = str(telem.get("connection_state") or "waiting").upper()
                    paused_s = f" {FG_AMBER}[PAUSED]{RESET}" if telem.get("paused") else ""
                    var_s = f" [{sanitize_display_text(telem['variant'])}]" if telem.get("variant") else ""
                    d_hdr = (
                        f"  {BOLD}Detached Daemon (Live IPC):{RESET} {FG_GREEN}{cstate}{RESET}{paused_s} "
                        f"(PID {telem.get('pid')}, {telem.get('fixtures_count', 0)} fx, {telem.get('packets_sent', 0)} pkts)"
                    )
                    print(visible_truncate(d_hdr, cols))
                    if telem.get("playlist"):
                        d_act = (
                            f"    Active: {FG_CYAN}{sanitize_display_text(telem['playlist'])}{RESET} "
                            f"cue {telem.get('cue_index', 0) + 1}/{telem.get('cue_total', 0)} "
                            f"({telem.get('cue_remaining_sec', 0.0):.1f}s left)"
                        )
                    else:
                        d_act = f"    Active: {BOLD}{sanitize_display_text(telem.get('preset'))}{RESET}{FG_CYAN}{var_s}{RESET}"
                    print(visible_truncate(d_act, cols))
                else:
                    dstate = deploy.read_daemon_state(runtime_dir=runtime_dir)
                    if dstate:
                        alive_s = f"{FG_GREEN}RUNNING{RESET}" if dstate.get("alive") else f"{FG_MUTED}stopped{RESET}"
                        print(
                            visible_truncate(
                                f"  {BOLD}Detached Daemon:{RESET} {alive_s} ({dstate.get('mode')}:{dstate.get('target')})",
                                cols,
                            )
                        )

                loaded_agents = [lbl for lbl, info in agents.items() if info["loaded"]]
                print(visible_truncate(f"  {BOLD}Loaded LaunchAgents:{RESET} {', '.join(loaded_agents) if loaded_agents else 'none'}", cols))

                cont = _ask_choice(
                    "Proceed to select deployment target?",
                    [
                        ("next", "Continue to Target Selection", "Choose preset or playlist to deploy"),
                        ("stop_all", "Stop All Running Streamers & Unload LaunchAgents", "Clears UDP 56700 cleanly"),
                    ],
                    default_idx=1,
                    allow_back=False,
                )
                if cont == "stop_all":
                    if before_deploy:
                        before_deploy()
                    actions = deploy.stop_conflicting_streamers(
                        exclude_pid=os.getpid(), unload_agents=True, runtime_dir=runtime_dir
                    )
                    print(f"  {FG_GREEN}{'; '.join(actions) if actions else 'Nothing active to stop.'}{RESET}")
                    return {"kind": "stopped_all", "stopped_all": True, "actions": actions}
                step = 2

            elif step == 2:
                _banner("Live Deployment Wizard", 2, 4, "Choose what to deploy onto your fixtures.")
                kind = _ask_choice(
                    "Deploy a single preset or an orchestrated playlist?",
                    [
                        ("preset", "Single FX Preset (Built-in or Custom)", "Continuous generative preset"),
                        ("playlist", "Orchestrated Playlist (Multi-Cue Show)", "Timed cross-dissolves across multiple FX"),
                    ],
                    default_idx=1,
                    allow_back=True,
                )
                target_mode = kind
                if kind == "preset":
                    opts = [(k, f"{m['title']} ({k})", m["category"]) for k, m in BUILTIN_PRESETS.items()]
                    for cname, entry in sorted(load_custom_presets().items()):
                        opts.append((cname, f"★ {cname}", f"custom/{entry['base']}"))
                    target_name = _ask_choice("Select preset", opts, default_idx=1, allow_back=True)
                    _b, res_var, _m, meta = resolve_preset(target_name)
                    if meta["variants"] and not meta["custom"]:
                        variant = _ask_choice("Select variant", [(v, v, "") for v in meta["variants"]], default_idx=1, allow_back=True)
                    else:
                        variant = res_var
                else:
                    pls = load_playlists()
                    if not pls:
                        print(f"  {FG_ROSE}No playlists exist yet; create one with 'wizard show'.{RESET}")
                        step = 1
                        continue
                    opts = [(k, f"♫ {k}", f"{len(v.get('cues', []))} cues — {v.get('description', '')}") for k, v in sorted(pls.items())]
                    target_name = _ask_choice("Select playlist", opts, default_idx=1, allow_back=True)
                    variant = None
                step = 3

            elif step == 3:
                _banner("Live Deployment Wizard", 3, 4, f"Choose how to run {target_mode}:{target_name}.")
                deploy_mode = _ask_choice(
                    "Deployment runtime",
                    [
                        ("dry_run", "Preview Deployment Plan Only (Dry-Run)", "Prints exact daemon command & LaunchAgent XML without executing"),
                        ("daemon", "Detached Background Daemon", "Survives closing terminal; managed via .runtime/studio.pid"),
                        ("launchagent", "Persistent macOS LaunchAgent", "Installs ~/Library/LaunchAgents/com.lifx-lighting-studio.fx.plist (KeepAlive)"),
                    ],
                    default_idx=1,
                    allow_back=True,
                )
                step = 4

            elif step == 4:
                _banner("Live Deployment Wizard — Confirm", 4, 4, "Review before applying.")
                mods = None
                if target_mode == "preset":
                    _b, variant, smods, _meta = resolve_preset(target_name, variant_override=variant)
                    mods = smods.to_dict()
                print(f"  Target : {BOLD}{target_mode}:{target_name}{RESET}{f' [{variant}]' if variant else ''}")
                print(f"  Runtime: {BOLD}{deploy_mode}{RESET}")

                if deploy_mode == "dry_run":
                    argv = deploy.build_daemon_argv(target_mode, target_name, variant=variant, modifiers=mods)
                    plist_xml = deploy.build_launchagent_plist(target_mode, target_name, variant=variant, modifiers=mods).decode("utf-8")
                    print(f"\n  {FG_CYAN}Daemon Command:{RESET}\n    {' '.join(argv)}")
                    print(f"\n  {FG_CYAN}LaunchAgent XML ({deploy.STUDIO_PLIST_PATH}):{RESET}\n{DIM}{plist_xml}{RESET}")
                    return {"kind": "deploy_preview", "mode": target_mode, "target": target_name}

                if not _ask_bool("Confirm deployment? (Existing LIFX streamers will be stopped cleanly)", default=True, allow_back=True):
                    raise WizardCancelled()

                if before_deploy:
                    before_deploy()
                if deploy_mode == "daemon":
                    ok, msg, _pid = deploy.deploy_background_daemon(
                        target_mode,
                        target_name,
                        variant=variant,
                        modifiers=mods,
                        exclude_pid=os.getpid(),
                        runtime_dir=runtime_dir,
                    )
                else:
                    ok, msg = deploy.install_launchagent(
                        target_mode,
                        target_name,
                        variant=variant,
                        modifiers=mods,
                        dry_run=False,
                        exclude_pid=os.getpid(),
                        runtime_dir=runtime_dir,
                    )
                print(f"\n  {FG_GREEN if ok else FG_ROSE}{msg}{RESET}")
                res = {"kind": target_mode, target_mode: target_name, "variant": variant, "deploy_ok": ok, "deploy_msg": msg}
                if ok:
                    res["deployed"] = deploy_mode
                if on_apply:
                    on_apply(res)
                return res
        except WizardBack:
            step = max(1, step - 1)


# ---------------------------------------------------------------------------
# Wizard Hub Entrypoint
# ---------------------------------------------------------------------------


def run_wizard(
    track: Optional[str] = None,
    on_apply: Optional[Callable] = None,
    skip_lan_probe: bool = False,
    before_deploy: Optional[Callable[[], None]] = None,
    runtime_dir: Optional[str] = None,
) -> Optional[dict]:
    """Run either a specific wizard track (`mood|fx|show|deploy`) or the top-level Wizard Hub."""
    try:
        chosen = track
        if not chosen:
            _banner("LIFX Lighting Studio — Interactive Wizard", subtitle="Guided creation, orchestration, and deployment with live TrueColor previews.")
            chosen = _ask_choice(
                "Select a wizard track",
                [
                    ("mood", "Mood-to-FX Designer", "Answer 4 atmosphere questions -> live TrueColor preview -> save or deploy"),
                    ("fx", "Custom FX Preset Builder", "Pick any engine + fine-tune brightness, speed, hue, sat, Kelvin & spatial flip"),
                    ("show", "Show / Playlist Orchestrator", "Compose a multi-cue cross-dissolving show timeline from scratch or starter arcs"),
                    ("deploy", "Live Deployment & LaunchAgent Setup", "Inspect fixtures & conflicts, preview or deploy daemon / LaunchAgent"),
                ],
                default_idx=1,
                allow_back=False,
            )

        if chosen == "mood":
            return wizard_mood(on_apply=on_apply, before_deploy=before_deploy, runtime_dir=runtime_dir)
        if chosen == "fx":
            return wizard_fx(on_apply=on_apply, before_deploy=before_deploy, runtime_dir=runtime_dir)
        if chosen == "show":
            return wizard_show(on_apply=on_apply, before_deploy=before_deploy, runtime_dir=runtime_dir)
        if chosen == "deploy":
            return wizard_deploy(
                on_apply=on_apply,
                skip_lan_probe=skip_lan_probe,
                before_deploy=before_deploy,
                runtime_dir=runtime_dir,
            )
        raise ValueError(f"Unknown wizard track '{chosen}'")
    except WizardCancelled:
        print(f"\n{DIM}Wizard exited cleanly.{RESET}")
        return None
