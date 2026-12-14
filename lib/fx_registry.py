"""
Unified FX Preset Registry, Live Modifier Pipeline, and Cross-Dissolve Orchestrator.

Wraps all zero-dependency LAN effects (Solstice + 8 generative presets) plus
user-saved modified presets and timed multi-cue playlists behind a single
thread-safe real-time synthesis & seamless cross-dissolve engine.
"""

from dataclasses import asdict, dataclass
import json
import math
import os
import re
import socket
import sys
import tempfile
import threading
import time
from typing import Dict, List, Optional, Tuple

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EFFECTS_DIR = os.path.join(ROOT_DIR, "effects")
CONFIG_DIR = os.path.join(ROOT_DIR, "config")
CUSTOM_PRESETS_PATH = os.path.join(CONFIG_DIR, "custom_presets.json")
PLAYLISTS_PATH = os.path.join(CONFIG_DIR, "playlists.json")

if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)
if EFFECTS_DIR not in sys.path:
    sys.path.insert(0, EFFECTS_DIR)

from lib.lan_engine import (
    LoopbackPolicyError,
    TransportConfig,
    clamp,
    discover_multizone_fixtures,
    encode_extended_color_zones_packets,
    get_virtual_fixtures,
    hsb_to_rgb,
    resolve_transport,
    rgb_to_hsbk,
    safe_sendto,
    send_fixture_prep_packets,
    smootherstep,
    to_lan_hsbk,
    verify_live_readback,
)

import afterglow
import aurora_curtain
import bioluminescence
import monsoon_glass
import night_sky
import pendulum_loom
import solstice
import stained_prism
import zen_tide


# ---------------------------------------------------------------------------
# Live Modifier Pipeline
# ---------------------------------------------------------------------------


def _require_finite_float(name: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"'{name}' must be a finite number (got {type(value).__name__}: {value!r})")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"'{name}' must be a finite number (got {value!r})")
    return fval


def _require_bool(name: str, value) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"'{name}' must be a boolean true/false (got {type(value).__name__}: {value!r})")
    return value


def _reject_non_finite_json(token: str):
    raise ValueError(f"Non-standard JSON constant {token!r} is not allowed")


@dataclass
class ModifierSpec:
    brightness: float = 1.0          # 0.15 .. 2.0
    speed: float = 1.0               # 0.20 .. 3.0
    hue_shift: float = 0.0           # -180.0 .. +180.0 deg
    sat_scale: float = 1.0           # 0.0 .. 1.5
    kelvin_offset: float = 0.0       # -1500 .. +2000 K
    flip_vertical: bool = False      # swap top <-> bottom fixture roles
    mirror_horizontal: bool = False  # reverse zone order 0..23 <-> 23..0

    def clamped(self) -> "ModifierSpec":
        bri = _require_finite_float("brightness", self.brightness)
        spd = _require_finite_float("speed", self.speed)
        hue = _require_finite_float("hue_shift", self.hue_shift)
        sat = _require_finite_float("sat_scale", self.sat_scale)
        kel = _require_finite_float("kelvin_offset", self.kelvin_offset)
        flip = _require_bool("flip_vertical", self.flip_vertical)
        mir = _require_bool("mirror_horizontal", self.mirror_horizontal)
        return ModifierSpec(
            brightness=round(clamp(bri, 0.15, 2.0), 3),
            speed=round(clamp(spd, 0.20, 3.0), 3),
            hue_shift=round(((hue + 180.0) % 360.0) - 180.0, 1),
            sat_scale=round(clamp(sat, 0.0, 1.5), 3),
            kelvin_offset=round(clamp(kel, -1500.0, 2000.0), 0),
            flip_vertical=flip,
            mirror_horizontal=mir,
        )

    def to_dict(self) -> dict:
        return asdict(self.clamped())

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "ModifierSpec":
        if data is None:
            return cls()
        if not isinstance(data, dict):
            raise ValueError(f"Modifiers must be a JSON object (got {type(data).__name__})")
        if not data:
            return cls()
        return cls(
            brightness=_require_finite_float("brightness", data["brightness"]) if "brightness" in data else 1.0,
            speed=_require_finite_float("speed", data["speed"]) if "speed" in data else 1.0,
            hue_shift=_require_finite_float("hue_shift", data["hue_shift"]) if "hue_shift" in data else 0.0,
            sat_scale=_require_finite_float("sat_scale", data["sat_scale"]) if "sat_scale" in data else 1.0,
            kelvin_offset=_require_finite_float("kelvin_offset", data["kelvin_offset"]) if "kelvin_offset" in data else 0.0,
            flip_vertical=_require_bool("flip_vertical", data["flip_vertical"]) if "flip_vertical" in data else False,
            mirror_horizontal=_require_bool("mirror_horizontal", data["mirror_horizontal"]) if "mirror_horizontal" in data else False,
        ).clamped()

    def apply_zones(self, zones: List[Tuple[float, float, float, float]]) -> List[Tuple[float, float, float, float]]:
        """Apply non-destructive post-render color/spatial modifiers to HSBK zones."""
        src = list(reversed(zones)) if self.mirror_horizontal else zones
        hue_shift = self.hue_shift
        sat_scale = self.sat_scale
        brightness = self.brightness
        kelvin_offset = self.kelvin_offset
        out = []
        for h, s, b, k in src:
            nh = (h + hue_shift) % 360.0
            ns = s * sat_scale
            ns = 0.0 if ns < 0.0 else (1.0 if ns > 1.0 else ns)
            nb = b * brightness
            nb = 0.008 if nb < 0.008 else (0.96 if nb > 0.96 else nb)
            nk = k + kelvin_offset
            nk = 1500.0 if nk < 1500.0 else (9000.0 if nk > 9000.0 else nk)
            out.append((nh, ns, nb, nk))
        return out


# ---------------------------------------------------------------------------
# Solstice Adapter & Built-in Registry
# ---------------------------------------------------------------------------


class SolsticeRendererAdapter:
    """Adapts SolsticeCompositor directly to float HSBK (deg, 0..1, 0..1, K)."""

    def __init__(self, zone_count: int, role: str, fixture_index: int, brightness: float = 1.0, speed: float = 1.0, variant: str = "hearth"):
        pal_key = variant if variant in solstice.PALETTES else "hearth"
        self.variant = pal_key
        self.comp = solstice.SolsticeCompositor(
            zone_count=zone_count,
            palette=solstice.PALETTES[pal_key],
            role=role,
            fixture_index=fixture_index,
            brightness_scale=brightness,
            speed_scale=speed,
        )
        self.damper = self.comp.damper

    def render_hsbk(self, elapsed: float, dt: float, sim_dt: Optional[float] = None) -> List[Tuple[float, float, float, float]]:
        return self.comp.render_hsbk(elapsed, dt=dt, sim_dt=sim_dt)


BUILTIN_PRESETS = {
    "solstice": {
        "title": "Solstice",
        "category": "Warm Thermal",
        "description": "5-layer warm thermal drift with opposing convection ribbons, ember blooms & vertical buoyancy",
        "variants": list(solstice.PALETTES.keys()),
        "default_variant": "hearth",
        "fade_factor": 6.4,
        "factory": lambda zone_count, role, fixture_index, variant="hearth", brightness=1.0, speed=1.0: SolsticeRendererAdapter(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=brightness, speed=speed, variant=variant or "hearth"
        ),
    },
    "bioluminescence": {
        "title": "Abyssal Bioluminescence",
        "category": "Organic Ocean",
        "description": bioluminescence.DESCRIPTION,
        "variants": [],
        "default_variant": None,
        "fade_factor": 5.2,
        "factory": lambda zone_count, role, fixture_index, variant=None, brightness=1.0, speed=1.0: bioluminescence.BioluminescenceRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=brightness, speed=speed
        ),
    },
    "aurora_curtain": {
        "title": "Boreal Curtain",
        "category": "Atmospheric",
        "description": aurora_curtain.DESCRIPTION,
        "variants": [],
        "default_variant": None,
        "fade_factor": 6.0,
        "factory": lambda zone_count, role, fixture_index, variant=None, brightness=1.0, speed=1.0: aurora_curtain.AuroraCurtainRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=brightness, speed=speed
        ),
    },
    "pendulum_loom": {
        "title": "Harmonic Pendulum Loom",
        "category": "Kinetic Phase",
        "description": pendulum_loom.DESCRIPTION,
        "variants": [],
        "default_variant": None,
        "fade_factor": 5.4,
        "factory": lambda zone_count, role, fixture_index, variant=None, brightness=1.0, speed=1.0: pendulum_loom.PendulumLoomRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=brightness, speed=speed
        ),
    },
    "monsoon_glass": {
        "title": "Petrichor & Rain on Glass",
        "category": "Neo-Noir Weather",
        "description": monsoon_glass.DESCRIPTION,
        "variants": [],
        "default_variant": None,
        "fade_factor": 5.0,
        "factory": lambda zone_count, role, fixture_index, variant=None, brightness=1.0, speed=1.0: monsoon_glass.MonsoonGlassRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=brightness, speed=speed
        ),
    },
    "stained_prism": {
        "title": "Cathedral Prism",
        "category": "Optical Caustics",
        "description": stained_prism.DESCRIPTION,
        "variants": [],
        "default_variant": None,
        "fade_factor": 6.0,
        "factory": lambda zone_count, role, fixture_index, variant=None, brightness=1.0, speed=1.0: stained_prism.StainedPrismRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=brightness, speed=speed
        ),
    },
    "zen_tide": {
        "title": "Karesansui Tidal Sand",
        "category": "Architectural",
        "description": zen_tide.DESCRIPTION,
        "variants": [],
        "default_variant": None,
        "fade_factor": 6.6,
        "factory": lambda zone_count, role, fixture_index, variant=None, brightness=1.0, speed=1.0: zen_tide.ZenTideRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=brightness, speed=speed
        ),
    },
    "afterglow": {
        "title": "Afterglow",
        "category": "Late-Night",
        "description": afterglow.DESCRIPTION,
        "variants": list(afterglow.PALETTES.keys()),
        "default_variant": "afterglow",
        "fade_factor": 5.6,
        "factory": lambda zone_count, role, fixture_index, variant="afterglow", brightness=1.0, speed=1.0: afterglow.AfterglowRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=brightness, speed=speed, variant=variant or "afterglow"
        ),
    },
    "night_sky": {
        "title": "Night Sky",
        "category": "Celestial",
        "description": night_sky.DESCRIPTION,
        "variants": [],
        "default_variant": None,
        "fade_factor": 4.6,
        "factory": lambda zone_count, role, fixture_index, variant=None, brightness=1.0, speed=1.0: night_sky.NightSkyRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=brightness, speed=speed
        ),
    },
}


# ---------------------------------------------------------------------------
# JSON Persistence (Atomic Writes, Identifier Validation & Corrupt Recovery)
# ---------------------------------------------------------------------------


class ConfigLoadError(RuntimeError):
    """Raised when a user JSON config file is malformed or schema-broken."""

    def __init__(self, path: str, reason: str):
        self.path = path
        self.reason = reason
        super().__init__(
            f"Config file '{path}' is invalid ({reason}). Fix or back up the file before modifying it."
        )


def get_config_dir(config_dir: Optional[str] = None) -> str:
    """Resolve config directory: explicit arg -> LIFX_CONFIG_DIR -> repo config/."""
    if config_dir:
        return os.path.abspath(config_dir)
    env_dir = os.environ.get("LIFX_CONFIG_DIR", "").strip()
    if env_dir:
        return os.path.abspath(env_dir)
    return CONFIG_DIR


def get_custom_presets_path(config_dir: Optional[str] = None) -> str:
    """Resolve custom_presets.json path (preserving CUSTOM_PRESETS_PATH monkeypatch compat)."""
    if config_dir:
        return os.path.join(os.path.abspath(config_dir), "custom_presets.json")
    env_dir = os.environ.get("LIFX_CONFIG_DIR", "").strip()
    if env_dir:
        return os.path.join(os.path.abspath(env_dir), "custom_presets.json")
    return CUSTOM_PRESETS_PATH


def get_playlists_path(config_dir: Optional[str] = None) -> str:
    """Resolve playlists.json path (preserving PLAYLISTS_PATH monkeypatch compat)."""
    if config_dir:
        return os.path.join(os.path.abspath(config_dir), "playlists.json")
    env_dir = os.environ.get("LIFX_CONFIG_DIR", "").strip()
    if env_dir:
        return os.path.join(os.path.abspath(env_dir), "playlists.json")
    return PLAYLISTS_PATH


def validate_identifier(name: str, kind: str = "preset") -> str:
    """Validate and normalize a preset or playlist identifier for creation/saving."""
    label = kind.capitalize()
    if not isinstance(name, str):
        raise ValueError(f"{label} name must be a string")
    raw = name.strip()
    if not raw:
        raise ValueError(f"{label} name cannot be empty or whitespace-only")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError(f"{label} name contains invalid control characters")
    low_raw = raw.lower()
    if low_raw.startswith(("playlist:", "preset:")):
        raise ValueError(f"{label} name '{raw}' cannot use reserved prefix ('playlist:' or 'preset:')")
    if any(ch in raw for ch in (":", "@", "/", "\\")):
        raise ValueError(f"{label} name '{raw}' cannot contain ':', '@', '/', or '\\'")
    if raw.startswith((".", "-")):
        raise ValueError(f"{label} name '{raw}' cannot start with '.' or '-'")
    clean = re.sub(r"\s+", "_", low_raw)
    if clean.isdigit():
        raise ValueError(
            f"{label} name '{clean}' cannot be a bare number (collides with TUI 1-9 jump hotkeys)"
        )
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", clean):
        raise ValueError(
            f"{label} name '{raw}' must contain only letters, digits, '_' or '-' (1-64 chars)"
        )
    return clean


def _emit_config_warning(msg: str, warnings_out: Optional[List[str]] = None, emit_stderr: bool = True):
    if warnings_out is not None:
        warnings_out.append(msg)
    if emit_stderr:
        sys.stderr.write(f"[WARN] {msg}\n")
        sys.stderr.flush()


def _validate_preset_entry(entry) -> Optional[str]:
    if not isinstance(entry, dict):
        return "entry must be a JSON object"
    base = entry.get("base")
    if not isinstance(base, str) or not base.strip():
        return "missing or invalid 'base' preset string"
    var = entry.get("variant")
    if var is not None and not isinstance(var, str):
        return "'variant' must be a string or null"
    mods = entry.get("modifiers")
    if mods is not None:
        if not isinstance(mods, dict):
            return "'modifiers' must be a JSON object"
        try:
            ModifierSpec.from_dict(mods)
        except ValueError as exc:
            return f"invalid 'modifiers': {exc}"
    return None


def _validate_playlist_entry(entry) -> Optional[str]:
    if not isinstance(entry, dict):
        return "entry must be a JSON object"
    cues = entry.get("cues")
    if not isinstance(cues, list):
        return "missing or invalid 'cues' list"
    for idx, cue in enumerate(cues):
        if not isinstance(cue, dict):
            return f"cue #{idx + 1} must be a JSON object"
        preset = cue.get("preset")
        if not isinstance(preset, str) or not preset.strip():
            return f"cue #{idx + 1} missing valid 'preset' string"
        for field_name in ("duration_sec", "transition_sec"):
            if field_name in cue and cue[field_name] is not None:
                try:
                    val = _require_finite_float(field_name, cue[field_name])
                except ValueError as exc:
                    return f"cue #{idx + 1} invalid {exc}"
                if field_name == "duration_sec" and val <= 0.0:
                    return f"cue #{idx + 1} 'duration_sec' must be > 0"
                if field_name == "transition_sec" and val < 0.0:
                    return f"cue #{idx + 1} 'transition_sec' must be >= 0"
        if "modifiers" in cue and cue["modifiers"] is not None:
            try:
                ModifierSpec.from_dict(cue["modifiers"])
            except ValueError as exc:
                return f"cue #{idx + 1} invalid 'modifiers': {exc}"
    return None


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


def load_custom_presets(
    strict: bool = False,
    config_dir: Optional[str] = None,
    warnings_out: Optional[List[str]] = None,
    emit_stderr: bool = True,
) -> Dict[str, dict]:
    path = get_custom_presets_path(config_dir)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh, parse_constant=_reject_non_finite_json)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        if strict:
            raise ConfigLoadError(path, f"malformed JSON: {exc}") from exc
        _emit_config_warning(f"Ignoring malformed custom presets file '{path}': {exc}", warnings_out, emit_stderr=emit_stderr)
        return {}

    if not isinstance(data, dict) or not isinstance(data.get("presets"), dict):
        reason = "expected top-level JSON object with a 'presets' object"
        if strict:
            raise ConfigLoadError(path, reason)
        _emit_config_warning(f"Ignoring schema-broken custom presets file '{path}': {reason}", warnings_out, emit_stderr=emit_stderr)
        return {}

    out: Dict[str, dict] = {}
    for key, entry in data["presets"].items():
        err = _validate_preset_entry(entry)
        if err:
            if strict:
                raise ConfigLoadError(path, f"malformed preset entry '{key}': {err}")
            _emit_config_warning(f"Skipping malformed custom preset '{key}' in '{path}': {err}", warnings_out, emit_stderr=emit_stderr)
            continue
        out[key] = entry
    return out


def save_custom_preset(
    name: str,
    base: str,
    variant: Optional[str],
    modifiers: ModifierSpec,
    description: str = "",
    config_dir: Optional[str] = None,
) -> dict:
    clean_name = validate_identifier(name, kind="preset")
    if clean_name in BUILTIN_PRESETS:
        raise ValueError(f"'{clean_name}' is a built-in preset name; choose a unique custom name")
    if base not in BUILTIN_PRESETS:
        raise ValueError(f"Unknown base preset '{base}'")
    _validate_variant_for_meta(base, BUILTIN_PRESETS[base], variant)
    presets = load_custom_presets(strict=True, config_dir=config_dir)
    entry = {
        "base": base,
        "variant": variant or BUILTIN_PRESETS[base]["default_variant"],
        "description": description.strip() or f"Custom {BUILTIN_PRESETS[base]['title']} variation",
        "modifiers": modifiers.to_dict(),
    }
    presets[clean_name] = entry
    _atomic_write_json(get_custom_presets_path(config_dir), {"version": 1, "presets": presets})
    return entry


def delete_custom_preset(name: str, config_dir: Optional[str] = None) -> bool:
    presets = load_custom_presets(strict=True, config_dir=config_dir)
    if name not in presets:
        return False
    del presets[name]
    _atomic_write_json(get_custom_presets_path(config_dir), {"version": 1, "presets": presets})
    return True


def _validate_variant_for_meta(preset_name: str, meta: dict, variant: Optional[str]):
    if variant is None:
        return
    valid_variants = meta.get("variants") or []
    if not valid_variants:
        raise ValueError(f"Preset '{preset_name}' does not support variants (got '{variant}')")
    if variant not in valid_variants:
        raise ValueError(f"Unknown variant '{variant}' for preset '{preset_name}'. Available: {', '.join(valid_variants)}")


def resolve_preset(
    name: str,
    variant_override: Optional[str] = None,
    mod_override: Optional[ModifierSpec] = None,
    config_dir: Optional[str] = None,
    emit_stderr: bool = True,
):
    """Resolve either a built-in or custom preset into (base_key, variant, modifiers, meta)."""
    if name in BUILTIN_PRESETS:
        meta = BUILTIN_PRESETS[name]
        _validate_variant_for_meta(name, meta, variant_override)
        variant = variant_override if variant_override is not None else meta["default_variant"]
        mods = mod_override.clamped() if mod_override else ModifierSpec()
        return name, variant, mods, {
            "name": name,
            "title": meta["title"],
            "description": meta["description"],
            "custom": False,
            "variants": meta["variants"],
            "fade_factor": meta["fade_factor"],
        }

    customs = load_custom_presets(strict=False, config_dir=config_dir, emit_stderr=emit_stderr)
    if name in customs:
        c = customs[name]
        base = c["base"]
        if base not in BUILTIN_PRESETS:
            raise ValueError(f"Custom preset '{name}' references unknown base '{base}'")
        meta = BUILTIN_PRESETS[base]
        _validate_variant_for_meta(name, meta, variant_override)
        variant = variant_override if variant_override is not None else (c.get("variant") or meta["default_variant"])
        mods = mod_override.clamped() if mod_override else ModifierSpec.from_dict(c.get("modifiers"))
        return base, variant, mods, {
            "name": name,
            "title": f"{name} ({meta['title']})",
            "description": c.get("description", meta["description"]),
            "custom": True,
            "base": base,
            "variants": meta["variants"],
            "fade_factor": meta["fade_factor"],
        }

    raise ValueError(f"Unknown preset '{name}'. Available: {', '.join(list_all_preset_names(config_dir=config_dir, emit_stderr=emit_stderr))}")


def list_all_preset_names(config_dir: Optional[str] = None, emit_stderr: bool = True) -> List[str]:
    return list(BUILTIN_PRESETS.keys()) + sorted(
        load_custom_presets(strict=False, config_dir=config_dir, emit_stderr=emit_stderr).keys()
    )


def load_playlists(
    strict: bool = False,
    config_dir: Optional[str] = None,
    warnings_out: Optional[List[str]] = None,
    emit_stderr: bool = True,
) -> Dict[str, dict]:
    path = get_playlists_path(config_dir)
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh, parse_constant=_reject_non_finite_json)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        if strict:
            raise ConfigLoadError(path, f"malformed JSON: {exc}") from exc
        _emit_config_warning(f"Ignoring malformed playlists file '{path}': {exc}", warnings_out, emit_stderr=emit_stderr)
        return {}

    if not isinstance(data, dict) or not isinstance(data.get("playlists"), dict):
        reason = "expected top-level JSON object with a 'playlists' object"
        if strict:
            raise ConfigLoadError(path, reason)
        _emit_config_warning(f"Ignoring schema-broken playlists file '{path}': {reason}", warnings_out, emit_stderr=emit_stderr)
        return {}

    out: Dict[str, dict] = {}
    for key, entry in data["playlists"].items():
        err = _validate_playlist_entry(entry)
        if err:
            if strict:
                raise ConfigLoadError(path, f"malformed playlist entry '{key}': {err}")
            _emit_config_warning(f"Skipping malformed playlist '{key}' in '{path}': {err}", warnings_out, emit_stderr=emit_stderr)
            continue
        out[key] = entry
    return out


def save_playlist(
    name: str,
    description: str,
    cues: List[dict],
    loop: bool = True,
    config_dir: Optional[str] = None,
) -> dict:
    clean_name = validate_identifier(name, kind="playlist")
    if not cues:
        raise ValueError("Playlist must contain at least one cue")
    playlists = load_playlists(strict=True, config_dir=config_dir)
    entry = {
        "description": description.strip() or "Custom FX orchestration playlist",
        "loop": _require_bool("loop", loop),
        "cues": cues,
    }
    entry_err = _validate_playlist_entry(entry)
    if entry_err:
        raise ValueError(f"Invalid playlist '{clean_name}': {entry_err}")
    playlists[clean_name] = entry
    _atomic_write_json(get_playlists_path(config_dir), {"version": 1, "playlists": playlists})
    return entry


def delete_playlist(name: str, config_dir: Optional[str] = None) -> bool:
    playlists = load_playlists(strict=True, config_dir=config_dir)
    if name not in playlists:
        return False
    del playlists[name]
    _atomic_write_json(get_playlists_path(config_dir), {"version": 1, "playlists": playlists})
    return True


# ---------------------------------------------------------------------------
# Optical Cross-Dissolve Blending (Linear RGB + Kelvin)
# ---------------------------------------------------------------------------


def cross_dissolve_zones(
    zones_a: List[Tuple[float, float, float, float]],
    zones_b: List[Tuple[float, float, float, float]],
    progress: float,
) -> List[Tuple[float, float, float, float]]:
    """C2-smooth RGB + Kelvin cross-dissolve between two 24-zone HSBK frames."""
    u = smootherstep(0.0 if progress < 0.0 else (1.0 if progress > 1.0 else progress))
    if u <= 1e-4:
        return zones_a
    if u >= 1.0 - 1e-4:
        return zones_b
    _h2r = hsb_to_rgb
    _r2h = rgb_to_hsbk
    out = []
    for (h0, s0, b0, k0), (h1, s1, b1, k1) in zip(zones_a, zones_b):
        r0, g0, bl0 = _h2r(h0, s0, b0)
        r1, g1, bl1 = _h2r(h1, s1, b1)
        out.append(_r2h(r0 + (r1 - r0) * u, g0 + (g1 - g0) * u, bl0 + (bl1 - bl0) * u, k0 + (k1 - k0) * u))
    return out


# ---------------------------------------------------------------------------
# Thread-Safe Real-Time Orchestrator Engine
# ---------------------------------------------------------------------------


VIRTUAL_FIXTURES = get_virtual_fixtures()


class _SlotState:
    def __init__(self, preset_name: str, base_key: str, variant: Optional[str], modifiers: ModifierSpec, fixtures: List[dict]):
        self.preset_name = preset_name
        self.base_key = base_key
        self.variant = variant
        self.modifiers = modifiers.clamped()
        self.fade_factor = BUILTIN_PRESETS[base_key]["fade_factor"]
        self.sim_time = 0.0
        self.renderers: Dict[str, object] = {}
        self._renderer_meta: Dict[str, Tuple[int, str]] = {}
        self.last_raw_zones: Dict[str, List[Tuple[float, float, float, float]]] = {}
        self.rebuild_renderers(fixtures, force=True)

    def _effective_role(self, role: str) -> str:
        if self.modifiers.flip_vertical and role in ("top", "bottom"):
            return "bottom" if role == "top" else "top"
        return role

    def rebuild_renderers(self, fixtures: List[dict], force: bool = False):
        factory = BUILTIN_PRESETS[self.base_key]["factory"]
        new_renderers: Dict[str, object] = {}
        new_meta: Dict[str, Tuple[int, str]] = {}
        new_raw: Dict[str, List[Tuple[float, float, float, float]]] = {}
        for idx, f in enumerate(fixtures):
            ser = f["serial"]
            eff_role = self._effective_role(f["role"])
            zc = int(f["zones_count"])
            if not force and ser in self.renderers and self._renderer_meta.get(ser) == (zc, eff_role):
                new_renderers[ser] = self.renderers[ser]
                new_meta[ser] = (zc, eff_role)
                if ser in self.last_raw_zones:
                    new_raw[ser] = self.last_raw_zones[ser]
            else:
                new_renderers[ser] = factory(
                    zone_count=zc,
                    role=eff_role,
                    fixture_index=idx,
                    variant=self.variant,
                    brightness=1.0,
                    speed=1.0,
                )
                new_meta[ser] = (zc, eff_role)
        self.renderers = new_renderers
        self._renderer_meta = new_meta
        self.last_raw_zones = new_raw

    def render_for(self, serial: str, wall_dt: float, paused: bool = False) -> List[Tuple[float, float, float, float]]:
        if paused:
            raw = self.last_raw_zones.get(serial)
            if raw is None:
                r = self.renderers[serial]
                raw = list(r.render_hsbk(self.sim_time, 0.0, sim_dt=0.0))
                self.last_raw_zones[serial] = raw
            return self.modifiers.apply_zones(raw)

        r = self.renderers[serial]
        sim_dt = wall_dt * self.modifiers.speed
        raw = list(r.render_hsbk(self.sim_time, wall_dt, sim_dt=sim_dt))
        self.last_raw_zones[serial] = raw
        return self.modifiers.apply_zones(raw)


class _FrozenFrameSlot:
    """Immutable snapshot of live blended frames for seamless mid-crossfade retargeting."""

    def __init__(
        self,
        frames: Dict[str, List[Tuple[float, float, float, float]]],
        source_slot: Optional[_SlotState],
    ):
        self.preset_name = source_slot.preset_name if source_slot else "frozen"
        self.base_key = source_slot.base_key if source_slot else "solstice"
        self.variant = source_slot.variant if source_slot else None
        self.modifiers = source_slot.modifiers.clamped() if source_slot else ModifierSpec()
        self.fade_factor = source_slot.fade_factor if source_slot else 5.8
        self.sim_time = source_slot.sim_time if source_slot else 0.0
        self._frames: Dict[str, List[Tuple[float, float, float, float]]] = {
            ser: list(zs) for ser, zs in frames.items()
        }
        self.renderers: Dict[str, object] = {ser: self for ser in self._frames}

    def rebuild_renderers(self, fixtures: List[dict], force: bool = False):
        updated: Dict[str, List[Tuple[float, float, float, float]]] = {}
        for f in fixtures:
            ser = f["serial"]
            zc = int(f["zones_count"])
            prev_zs = self._frames.get(ser)
            if prev_zs is not None:
                if len(prev_zs) == zc:
                    updated[ser] = prev_zs
                elif prev_zs:
                    n_prev = len(prev_zs)
                    updated[ser] = [
                        prev_zs[min(n_prev - 1, int(round(i * (n_prev - 1) / max(1, zc - 1))))]
                        for i in range(zc)
                    ]
        self._frames = updated
        self.renderers = {ser: self for ser in self._frames}

    def render_for(self, serial: str, wall_dt: float, paused: bool = False) -> List[Tuple[float, float, float, float]]:
        return list(self._frames[serial])


class OrchestratorEngine:
    """Real-time multi-preset synthesizer, live modifier host, and cue orchestrator.

    Supports both:
      - Resilient Live LAN UDP 56700 streaming (`live=True`) with non-blocking
        background discovery, auto-attach, DHCP/auto-join refresh, async readback,
        and immediate reconnect on send errors
      - Safe virtual preview mode (`live=False`, zero UDP packets)
    """

    def __init__(
        self,
        fps: float = 20.0,
        target: str = "all",
        live: bool = False,
        transport: Optional[TransportConfig] = None,
    ):
        self.fps = clamp(fps, 5.0, 40.0)
        self.target = target
        self.transport = resolve_transport(transport)
        self.live = bool(live)
        self._lock = threading.RLock()
        self._live_io_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._live_cancel_event = threading.Event()
        if not self.live:
            self._live_cancel_event.set()
        self._live_generation = 0
        self._discovery_wakeup = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._discovery_thread: Optional[threading.Thread] = None
        self._tx_sock: Optional[socket.socket] = None
        self._seq = 10

        self.fixtures: List[dict] = get_virtual_fixtures(config_path=self.transport.devices_config_path)
        self.live_connected = False
        self._has_ever_connected = False
        self.connection_state = "waiting" if self.live else "preview"
        self.reconnect_count = 0
        self.send_errors = 0
        self._consecutive_send_errors = 0
        self.readback_verified = 0
        self._needs_readback = False
        self._connected_at = 0.0

        self.paused = False
        self.emit_config_stderr = True
        self.packets_sent = 0
        self.last_status_msg = (
            "Waiting for LAN fixtures (auto-retrying)..." if self.live else "Preview mode (zero UDP egress)"
        )

        self.active_slot: Optional[_SlotState] = None
        self.prev_slot: Optional[object] = None
        self.xfade_elapsed = 0.0
        self.xfade_duration = 0.0

        # Active playlist orchestration state
        self.playlist_name: Optional[str] = None
        self.playlist_cues: List[dict] = []
        self.playlist_loop = True
        self.cue_index = 0
        self.cue_elapsed = 0.0
        self.cue_duration = 0.0

        # Latest rendered float HSBK frame per fixture serial (for TUI / seamless retarget)
        self.latest_frames: Dict[str, List[Tuple[float, float, float, float]]] = {}

        # Initialize with Solstice (hearth) ready immediately
        self.load_preset("solstice", variant="hearth", transition_sec=0.0)

    # ── Fixture Discovery & Live Switching ───────────────────────────────────

    def _create_tx_socket(self, fixtures: List[dict]) -> socket.socket:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setblocking(False)
        if self.transport.loopback_only:
            try:
                sock.bind(("127.0.0.1", 0))
            except OSError:
                pass
        else:
            local_ips = {f["local_ip"] for f in fixtures if f.get("local_ip") and f.get("interface") != "virtual"}
            if len(local_ips) == 1:
                try:
                    sock.bind((next(iter(local_ips)), 0))
                except OSError:
                    pass
        return sock

    def _attach_new_session(self, found: List[dict], expected_gen: Optional[int] = None) -> bool:
        """Prepare hardware socket under live_io_lock and attach atomically if still live."""
        sorted_found = sorted(found, key=lambda x: (0 if x["role"] == "bottom" else 1, x["serial"]))
        with self._live_io_lock:
            with self._lock:
                if not self.live or self._stop_event.is_set() or self._live_cancel_event.is_set():
                    return False
                if expected_gen is not None and self._live_generation != expected_gen:
                    return False
                start_seq = self._seq

            sock = self._create_tx_socket(sorted_found)
            try:
                end_seq = send_fixture_prep_packets(
                    sock,
                    sorted_found,
                    seq=start_seq,
                    transport=self.transport,
                    duration_ms=450,
                    rounds=2,
                    cancel_event=self._live_cancel_event,
                )
            except Exception:
                try:
                    sock.close()
                except OSError:
                    pass
                raise

            with self._lock:
                if not self.live or self._stop_event.is_set() or self._live_cancel_event.is_set():
                    try:
                        sock.close()
                    except OSError:
                        pass
                    return False
                if expected_gen is not None and self._live_generation != expected_gen:
                    try:
                        sock.close()
                    except OSError:
                        pass
                    return False
                self._close_socket()
                self._tx_sock = sock
                self._seq = end_seq
                self.fixtures = sorted_found
                if self.active_slot:
                    self.active_slot.rebuild_renderers(self.fixtures, force=False)
                if self.prev_slot:
                    self.prev_slot.rebuild_renderers(self.fixtures, force=False)
                self.live_connected = True
                self._has_ever_connected = True
                self.connection_state = "live"
                self._consecutive_send_errors = 0
                self._connected_at = time.monotonic()
                self._needs_readback = True
                self.readback_verified = 0
                self.last_status_msg = f"LIVE on {len(self.fixtures)} fixture(s) @ {self.fps:.0f} Hz"
                return True

    def _merge_refreshed_fixtures(self, refreshed: List[dict], expected_gen: Optional[int] = None):
        """Merge background periodic refresh into live fixtures without stalling or losing state."""
        if not refreshed:
            return
        with self._live_io_lock:
            prep_needed: List[dict] = []
            with self._lock:
                if not self.live or not self.live_connected or self._stop_event.is_set() or self._live_cancel_event.is_set():
                    return
                if expected_gen is not None and self._live_generation != expected_gen:
                    return
                is_virtual = all(f.get("interface") == "virtual" for f in self.fixtures)
                known = {} if is_virtual else {f["serial"]: f for f in self.fixtures}
                for rf in refreshed:
                    ser = rf["serial"]
                    prev = known.get(ser)
                    if prev is None:
                        prep_needed.append(rf)
                    elif prev["ip"] != rf["ip"] or int(prev.get("port", self.transport.port)) != int(rf.get("port", self.transport.port)):
                        prep_needed.append(rf)
                    known[ser] = rf
                self.fixtures = sorted(known.values(), key=lambda x: (0 if x["role"] == "bottom" else 1, x["serial"]))
                if self.active_slot:
                    self.active_slot.rebuild_renderers(self.fixtures, force=False)
                if self.prev_slot:
                    self.prev_slot.rebuild_renderers(self.fixtures, force=False)
                start_seq = self._seq

            if prep_needed:
                prep_sock = self._create_tx_socket(prep_needed)
                try:
                    end_seq = send_fixture_prep_packets(
                        prep_sock,
                        prep_needed,
                        seq=start_seq,
                        transport=self.transport,
                        duration_ms=450,
                        rounds=2,
                        cancel_event=self._live_cancel_event,
                    )
                    with self._lock:
                        self._seq = end_seq
                finally:
                    try:
                        prep_sock.close()
                    except OSError:
                        pass

    def discover_fixtures(self) -> List[dict]:
        found = discover_multizone_fixtures(
            target_filter=self.target,
            transport=self.transport,
            stop_event=self._stop_event,
        )
        with self._lock:
            if found:
                if self.live and self.live_connected:
                    pass  # merged below
                else:
                    self.fixtures = sorted(found, key=lambda x: (0 if x["role"] == "bottom" else 1, x["serial"]))
                    if self.active_slot:
                        self.active_slot.rebuild_renderers(self.fixtures, force=False)
                    if self.prev_slot:
                        self.prev_slot.rebuild_renderers(self.fixtures, force=False)
                    self.last_status_msg = f"Discovered {len(found)} live fixture(s)"
            else:
                if not self.live_connected:
                    self.last_status_msg = "No LAN fixtures found; keeping virtual fixtures"
        if found and self.live and self.live_connected:
            self._merge_refreshed_fixtures(found)
        return found

    def set_live_mode(self, enable: bool, allow_wait: bool = False) -> Tuple[bool, str]:
        if not enable:
            with self._lock:
                self._live_generation += 1
                self._live_cancel_event.set()
                self.live = False
                self.live_connected = False
                self.connection_state = "preview"
                self._consecutive_send_errors = 0
                self._needs_readback = False
                self._close_socket()
                self.last_status_msg = "Switched to safe virtual preview mode"
                msg = self.last_status_msg
                self._discovery_wakeup.set()
            # Fence until any in-flight prep I/O finishes so zero UDP packets leak after return
            with self._live_io_lock:
                pass
            return True, msg

        with self._lock:
            if self.live and self.live_connected and self._tx_sock is not None:
                return True, "Already in requested mode"

            if allow_wait:
                self._live_generation += 1
                self._live_cancel_event.clear()
                self.live = True
                if not self.live_connected:
                    self.connection_state = "reconnecting" if self._has_ever_connected else "waiting"
                    self.last_status_msg = "Waiting for LAN fixtures (auto-retrying)..."
                self._discovery_wakeup.set()
                return True, self.last_status_msg

            self._live_generation += 1
            self._live_cancel_event.clear()
            gen = self._live_generation

        found = discover_multizone_fixtures(
            target_filter=self.target,
            transport=self.transport,
            stop_event=self._live_cancel_event,
        )
        if not found:
            with self._lock:
                if self._live_generation == gen:
                    self._live_cancel_event.set()
                    self.live = False
                    self.live_connected = False
                    self.connection_state = "preview"
                    self.last_status_msg = "Live takeover failed: no LAN multizone fixtures reachable"
                msg = self.last_status_msg
            return False, msg

        with self._lock:
            if self._live_generation != gen or self._stop_event.is_set():
                return False, self.last_status_msg
            self.live = True
        attached = self._attach_new_session(found, expected_gen=gen)
        self._discovery_wakeup.set()
        with self._lock:
            if attached:
                return True, self.last_status_msg
            return False, self.last_status_msg

    def _close_socket(self):
        if self._tx_sock is not None:
            try:
                self._tx_sock.close()
            except OSError:
                pass
            self._tx_sock = None

    # ── Preset Switching & Live Modifier Mutation ────────────────────────────

    def load_preset(
        self,
        preset_name: str,
        variant: Optional[str] = None,
        modifiers: Optional[ModifierSpec] = None,
        transition_sec: float = 3.5,
        clear_playlist: bool = True,
        emit_stderr: Optional[bool] = None,
    ):
        transition_sec = _require_finite_float("transition_sec", transition_sec)
        if transition_sec < 0.0:
            raise ValueError("'transition_sec' must be >= 0")
        eff_stderr = self.emit_config_stderr if emit_stderr is None else bool(emit_stderr)
        base_key, res_variant, res_mods, _meta = resolve_preset(
            preset_name, variant_override=variant, mod_override=modifiers, emit_stderr=eff_stderr
        )
        with self._lock:
            if clear_playlist:
                self.playlist_name = None
                self.playlist_cues = []
                self.cue_index = 0
                self.cue_elapsed = 0.0
                self.cue_duration = 0.0

            new_slot = _SlotState(preset_name, base_key, res_variant, res_mods, self.fixtures)
            if self.active_slot is not None and transition_sec > 0.05:
                if self.prev_slot is not None:
                    # Mid-crossfade (or rapid chained 0-tick retarget): freeze live blended frame
                    if self.latest_frames:
                        self.prev_slot = _FrozenFrameSlot(self.latest_frames, self.active_slot)
                    # Else keep existing prev_slot if no frame has rendered yet
                else:
                    self.prev_slot = self.active_slot
                self.xfade_elapsed = 0.0
                self.xfade_duration = float(transition_sec)
            else:
                self.prev_slot = None
                self.xfade_elapsed = 0.0
                self.xfade_duration = 0.0

            self.active_slot = new_slot
            var_txt = f" [{res_variant}]" if res_variant else ""
            xf_txt = f" (xfade {transition_sec:.1f}s)" if self.prev_slot else ""
            self.last_status_msg = f"Loaded {preset_name}{var_txt}{xf_txt}"

    def update_modifiers(self, **kwargs):
        """Hot-modify live parameters with zero restart or stutter."""
        with self._lock:
            if not self.active_slot:
                return
            cur = self.active_slot.modifiers
            prev_flip = cur.flip_vertical
            d = cur.to_dict()
            for k, v in kwargs.items():
                if k in d:
                    d[k] = v
            self.active_slot.modifiers = ModifierSpec.from_dict(d)
            if self.active_slot.modifiers.flip_vertical != prev_flip:
                self.active_slot.rebuild_renderers(self.fixtures, force=False)

    def adjust_modifier(self, field_name: str, delta: float):
        delta = _require_finite_float("delta", delta)
        with self._lock:
            if not self.active_slot:
                return
            d = self.active_slot.modifiers.to_dict()
            if field_name not in d:
                return
            d[field_name] = float(d[field_name]) + delta
            self.active_slot.modifiers = ModifierSpec.from_dict(d)

    def cycle_variant(self, transition_sec: float = 2.5, emit_stderr: Optional[bool] = None):
        with self._lock:
            if not self.active_slot:
                return None
            variants = BUILTIN_PRESETS[self.active_slot.base_key]["variants"]
            if not variants:
                return None
            cur_v = self.active_slot.variant or variants[0]
            idx = (variants.index(cur_v) + 1) % len(variants) if cur_v in variants else 0
            nxt_v = variants[idx]
            mods = self.active_slot.modifiers
            pname = self.active_slot.base_key
        self.load_preset(
            pname,
            variant=nxt_v,
            modifiers=mods,
            transition_sec=transition_sec,
            clear_playlist=False,
            emit_stderr=emit_stderr,
        )
        return nxt_v

    def reset_modifiers(self):
        self.update_modifiers(
            brightness=1.0, speed=1.0, hue_shift=0.0, sat_scale=1.0,
            kelvin_offset=0.0, flip_vertical=False, mirror_horizontal=False,
        )

    # ── Playlist Orchestration ───────────────────────────────────────────────

    def start_playlist(
        self,
        playlist_name: str,
        loop_override: Optional[bool] = None,
        emit_stderr: Optional[bool] = None,
    ):
        eff_stderr = self.emit_config_stderr if emit_stderr is None else bool(emit_stderr)
        playlists = load_playlists(emit_stderr=eff_stderr)
        if playlist_name not in playlists:
            raise ValueError(f"Unknown playlist '{playlist_name}'")
        pl = playlists[playlist_name]
        cues = list(pl.get("cues", []))
        if not cues:
            raise ValueError(f"Playlist '{playlist_name}' has no cues")
        loop_val = pl.get("loop", True) if loop_override is None else bool(loop_override)
        with self._lock:
            self._apply_cue(
                0,
                transition_override=2.5,
                cues_override=cues,
                playlist_name_override=playlist_name,
                loop_override=loop_val,
                emit_stderr=eff_stderr,
            )

    def _apply_cue(
        self,
        idx: int,
        transition_override: Optional[float] = None,
        cues_override: Optional[List[dict]] = None,
        playlist_name_override: Optional[str] = None,
        loop_override: Optional[bool] = None,
        emit_stderr: Optional[bool] = None,
    ):
        cues = cues_override if cues_override is not None else self.playlist_cues
        pl_name = playlist_name_override if playlist_name_override is not None else self.playlist_name
        cue = cues[idx]
        preset = cue.get("preset")
        if not isinstance(preset, str) or not preset.strip():
            raise ValueError(f"Playlist '{pl_name}' cue #{idx + 1} is missing a valid preset name")
        variant = cue.get("variant")
        mods = ModifierSpec.from_dict(cue.get("modifiers")) if cue.get("modifiers") else None
        trans = _require_finite_float(
            "transition_sec",
            transition_override if transition_override is not None else cue.get("transition_sec", 6.0),
        )
        dur = _require_finite_float("duration_sec", cue.get("duration_sec", 60.0))
        if dur <= 0.0:
            raise ValueError(f"Playlist '{pl_name}' cue #{idx + 1} 'duration_sec' must be > 0")
        eff_stderr = self.emit_config_stderr if emit_stderr is None else bool(emit_stderr)
        # Validate and load target preset BEFORE mutating playlist cursor/metadata
        self.load_preset(
            preset,
            variant=variant,
            modifiers=mods,
            transition_sec=trans,
            clear_playlist=False,
            emit_stderr=eff_stderr,
        )
        if cues_override is not None:
            self.playlist_cues = list(cues_override)
        if playlist_name_override is not None:
            self.playlist_name = playlist_name_override
        if loop_override is not None:
            self.playlist_loop = bool(loop_override)
        self.cue_index = idx
        self.cue_elapsed = 0.0
        self.cue_duration = max(3.0, dur)
        self.last_status_msg = f"Orchestrating [{self.playlist_name}] cue {idx + 1}/{len(self.playlist_cues)}: {preset}"

    def next_cue(self, emit_stderr: Optional[bool] = None):
        with self._lock:
            if not self.playlist_cues:
                return
            nxt = self.cue_index + 1
            if nxt >= len(self.playlist_cues):
                if self.playlist_loop:
                    nxt = 0
                else:
                    self.playlist_name = None
                    self.playlist_cues = []
                    self.last_status_msg = "Playlist completed"
                    return
            self._apply_cue(nxt, emit_stderr=emit_stderr)

    def prev_cue(self, emit_stderr: Optional[bool] = None):
        with self._lock:
            if not self.playlist_cues:
                return
            prv = (self.cue_index - 1) % len(self.playlist_cues)
            self._apply_cue(prv, emit_stderr=emit_stderr)

    def set_paused(self, paused: bool) -> bool:
        with self._lock:
            self.paused = bool(paused)
            self.last_status_msg = "Paused" if self.paused else "Resumed"
            return self.paused

    def toggle_pause(self) -> bool:
        with self._lock:
            self.paused = not self.paused
            self.last_status_msg = "Paused" if self.paused else "Resumed"
            return self.paused

    # ── Frame Stepping & Streaming Threads ───────────────────────────────────

    def step_frame(self, dt: float) -> Dict[str, List[Tuple[float, float, float, float]]]:
        """Advance clocks, synthesize active + crossfade slots, and optionally transmit UDP."""
        with self._lock:
            if not self.active_slot:
                return {}

            if not self.paused:
                self.active_slot.sim_time += dt * self.active_slot.modifiers.speed
                if self.prev_slot is not None:
                    self.prev_slot.sim_time += dt * self.prev_slot.modifiers.speed
                    self.xfade_elapsed += dt
                    if self.xfade_elapsed >= self.xfade_duration:
                        self.prev_slot = None

                if self.playlist_cues:
                    self.cue_elapsed += dt
                    if self.cue_elapsed >= self.cue_duration:
                        try:
                            self.next_cue()
                        except (ValueError, KeyError, ConfigLoadError) as exc:
                            # Auto-advance hit a broken/deleted cue preset: try skipping to next valid cue
                            recovered = False
                            n_cues = len(self.playlist_cues)
                            for offset in range(2, n_cues + 1):
                                cand = self.cue_index + offset
                                if cand >= n_cues:
                                    if not self.playlist_loop:
                                        break
                                    cand %= n_cues
                                try:
                                    self._apply_cue(cand)
                                    recovered = True
                                    break
                                except (ValueError, KeyError, ConfigLoadError):
                                    continue
                            if not recovered:
                                self.playlist_name = None
                                self.playlist_cues = []
                                self.cue_index = 0
                                self.cue_elapsed = 0.0
                                self.cue_duration = 0.0
                                self.last_status_msg = f"Playlist stopped (cue error): {exc}"

            xfade_p = (
                clamp(self.xfade_elapsed / max(0.001, self.xfade_duration))
                if self.prev_slot is not None
                else 1.0
            )

            frames: Dict[str, List[Tuple[float, float, float, float]]] = {}
            for f in self.fixtures:
                serial = f["serial"]
                if serial not in self.active_slot.renderers:
                    continue
                cur_z = self.active_slot.render_for(serial, dt, paused=self.paused)
                if self.prev_slot is not None and serial in self.prev_slot.renderers:
                    prev_z = self.prev_slot.render_for(serial, dt, paused=self.paused)
                    blended = cross_dissolve_zones(prev_z, cur_z, xfade_p)
                else:
                    blended = cur_z
                frames[serial] = blended
            self.latest_frames = frames

            if self.live and self.live_connected and self._tx_sock is not None:
                fade_ms = max(180, int(round((1000.0 / self.fps) * self.active_slot.fade_factor)))
                trigger_reconnect = False
                for f in self.fixtures:
                    serial = f["serial"]
                    if serial not in frames:
                        continue
                    lan_colors = [to_lan_hsbk(c) for c in frames[serial]]
                    pkts = encode_extended_color_zones_packets(serial, self._seq, lan_colors, duration_ms=fade_ms)
                    self._seq = (self._seq + len(pkts)) & 0xFF
                    addr = (f["ip"], int(f.get("port", self.transport.port)))
                    for pkt in pkts:
                        try:
                            safe_sendto(self._tx_sock, pkt, addr, self.transport)
                            self.packets_sent += 1
                            self._consecutive_send_errors = 0
                        except LoopbackPolicyError:
                            raise
                        except OSError:
                            self.send_errors += 1
                            self._consecutive_send_errors += 1
                            if self._consecutive_send_errors >= self.transport.reconnect_error_threshold:
                                trigger_reconnect = True
                if trigger_reconnect:
                    self._close_socket()
                    self.live_connected = False
                    self.connection_state = "reconnecting"
                    self.reconnect_count += 1
                    self._consecutive_send_errors = 0
                    self.last_status_msg = "Send error threshold reached; reconnecting to LAN fixtures..."
                    self._discovery_wakeup.set()
            return frames

    def get_snapshot(self) -> dict:
        with self._lock:
            slot = self.active_slot
            return {
                "live": self.live,
                "live_connected": self.live_connected,
                "connection_state": self.connection_state,
                "reconnect_count": self.reconnect_count,
                "send_errors": self.send_errors,
                "readback_verified": self.readback_verified,
                "paused": self.paused,
                "fps": self.fps,
                "packets_sent": self.packets_sent,
                "status_msg": self.last_status_msg,
                "preset": slot.preset_name if slot else None,
                "base": slot.base_key if slot else None,
                "variant": slot.variant if slot else None,
                "modifiers": slot.modifiers.to_dict() if slot else ModifierSpec().to_dict(),
                "xfading": self.prev_slot is not None,
                "xfade_progress": clamp(self.xfade_elapsed / max(0.001, self.xfade_duration)) if self.prev_slot else 1.0,
                "playlist": self.playlist_name,
                "cue_index": self.cue_index,
                "cue_total": len(self.playlist_cues),
                "cue_elapsed": self.cue_elapsed,
                "cue_duration": self.cue_duration,
                "fixtures": [dict(f) for f in self.fixtures],
                "frames": {k: list(v) for k, v in self.latest_frames.items()},
            }

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        with self._lock:
            if self.live:
                self._live_cancel_event.clear()
                if not self.live_connected:
                    self.connection_state = "reconnecting" if self._has_ever_connected else "waiting"
                    self.last_status_msg = "Waiting for LAN fixtures (auto-retrying)..."
                    self._discovery_wakeup.set()
            else:
                self._live_cancel_event.set()
                self.connection_state = "preview"
        self._thread = threading.Thread(target=self._loop, name="lifx-orchestrator", daemon=True)
        self._discovery_thread = threading.Thread(target=self._discovery_loop, name="lifx-discovery", daemon=True)
        self._thread.start()
        self._discovery_thread.start()

    def _loop(self):
        interval = 1.0 / self.fps
        max_dt = min(0.10, interval * 2.0)
        last = time.monotonic()
        while not self._stop_event.is_set():
            now = time.monotonic()
            dt = clamp(now - last, 0.005, max_dt)
            last = now
            self.step_frame(dt)
            rem = interval - (time.monotonic() - now)
            if rem > 0:
                self._stop_event.wait(rem)

    def _discovery_loop(self):
        next_refresh = 0.0
        while not self._stop_event.is_set():
            self._discovery_wakeup.clear()
            with self._lock:
                want_live = self.live
                connected = self.live_connected
                needs_readback = self._needs_readback
                connected_at = self._connected_at
                live_gen = self._live_generation
                fx_copy = [dict(f) for f in self.fixtures] if connected else []

            if not want_live:
                self._discovery_wakeup.wait(timeout=0.5)
                continue

            if not connected:
                try:
                    found = discover_multizone_fixtures(
                        target_filter=self.target,
                        transport=self.transport,
                        stop_event=self._live_cancel_event,
                    )
                except LoopbackPolicyError:
                    raise
                except OSError:
                    found = []
                if self._stop_event.is_set():
                    break
                if self._live_cancel_event.is_set():
                    continue
                if found:
                    try:
                        attached = self._attach_new_session(found, expected_gen=live_gen)
                    except LoopbackPolicyError:
                        raise
                    except OSError:
                        attached = False
                    if attached:
                        next_refresh = time.monotonic() + self.transport.refresh_interval
                else:
                    with self._lock:
                        if self.live and not self.live_connected and self._live_generation == live_gen:
                            self.connection_state = "reconnecting" if self._has_ever_connected else "waiting"
                            self.last_status_msg = "Waiting for LAN fixtures (auto-retrying)..."
                    self._discovery_wakeup.wait(timeout=self.transport.retry_interval)
                continue

            # Connected and live: run async readback on a dedicated socket and periodic refresh
            now = time.monotonic()
            readback_delay = min(1.0, max(0.2, self.transport.refresh_interval * 0.6))
            if needs_readback and (now - connected_at) >= readback_delay:
                try:
                    ver = verify_live_readback(
                        None,
                        fx_copy,
                        transport=self.transport,
                        timeout=0.5,
                        stop_event=self._live_cancel_event,
                    )
                except LoopbackPolicyError:
                    raise
                except OSError:
                    ver = []
                with self._lock:
                    if self._live_generation == live_gen:
                        self._needs_readback = False
                        if self.live and self.live_connected:
                            self.readback_verified = len(ver)
                            if ver:
                                self.last_status_msg = f"LIVE verified on {len(ver)}/{len(self.fixtures)} fixture(s)"

            now = time.monotonic()
            if now >= next_refresh:
                try:
                    refreshed = discover_multizone_fixtures(
                        target_filter=self.target,
                        transport=self.transport,
                        stop_event=self._live_cancel_event,
                    )
                except LoopbackPolicyError:
                    raise
                except OSError:
                    refreshed = []
                if self._stop_event.is_set():
                    break
                if self._live_cancel_event.is_set():
                    continue
                if refreshed:
                    try:
                        self._merge_refreshed_fixtures(refreshed, expected_gen=live_gen)
                    except LoopbackPolicyError:
                        raise
                    except OSError:
                        pass
                next_refresh = time.monotonic() + self.transport.refresh_interval
                continue

            next_due = next_refresh
            if needs_readback:
                rb_due = connected_at + readback_delay
                if rb_due < next_due:
                    next_due = rb_due
            wait_s = max(0.02, min(0.25, next_due - time.monotonic()))
            self._discovery_wakeup.wait(timeout=wait_s)

    def stop(self, settle_ms: int = 1200):
        self._stop_event.set()
        self._live_cancel_event.set()
        self._discovery_wakeup.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        if self._discovery_thread and self._discovery_thread.is_alive():
            self._discovery_thread.join(timeout=2.0)
        with self._lock:
            try:
                if self.live and self.live_connected and self._tx_sock is not None and self.latest_frames:
                    for f in self.fixtures:
                        zones = self.latest_frames.get(f["serial"])
                        if zones:
                            lan_colors = [to_lan_hsbk(c) for c in zones]
                            addr = (f["ip"], int(f.get("port", self.transport.port)))
                            try:
                                for pkt in encode_extended_color_zones_packets(f["serial"], self._seq, lan_colors, duration_ms=settle_ms):
                                    safe_sendto(self._tx_sock, pkt, addr, self.transport)
                                self._seq = (self._seq + 1) & 0xFF
                            except LoopbackPolicyError:
                                raise
                            except OSError:
                                pass
            finally:
                self._close_socket()
                self.live_connected = False
