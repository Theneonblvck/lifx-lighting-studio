"""
JSON persistence, identifier validation, and stat-cached CRUD for custom presets & playlists (L2).

Preserves monkeypatch compatibility with fx_registry.CUSTOM_PRESETS_PATH and
fx_registry.PLAYLISTS_PATH, caches clean reads by (mtime_ns, size, ino) so hot
paths incur zero redundant disk parsing, and supports exact-first lookup with
normalized-whitespace fallback (keeping legacy numeric presets readable/playable).
"""

import json
import os
import re
import sys
import threading
from typing import Dict, List, Optional, Tuple

from lib.lan_color import BUILTIN_PRESET_META, ModifierSpec
from lib.runtime_io import (
    CONFIG_DIR,
    atomic_write_json,
    reject_non_finite_json,
    require_bool,
    require_finite_float,
)

DEFAULT_CUSTOM_PRESETS_PATH = os.path.join(CONFIG_DIR, "custom_presets.json")
DEFAULT_PLAYLISTS_PATH = os.path.join(CONFIG_DIR, "playlists.json")

_CACHE_LOCK = threading.Lock()
_JSON_CACHE: Dict[str, Tuple[int, int, int, Dict[str, dict]]] = {}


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
    """Resolve custom_presets.json path (preserving fx_registry.CUSTOM_PRESETS_PATH monkeypatch compat)."""
    if config_dir:
        return os.path.join(os.path.abspath(config_dir), "custom_presets.json")
    env_dir = os.environ.get("LIFX_CONFIG_DIR", "").strip()
    if env_dir:
        return os.path.join(os.path.abspath(env_dir), "custom_presets.json")
    fx_mod = sys.modules.get("lib.fx_registry")
    if fx_mod is not None and hasattr(fx_mod, "CUSTOM_PRESETS_PATH"):
        return fx_mod.CUSTOM_PRESETS_PATH
    return DEFAULT_CUSTOM_PRESETS_PATH


def get_playlists_path(config_dir: Optional[str] = None) -> str:
    """Resolve playlists.json path (preserving fx_registry.PLAYLISTS_PATH monkeypatch compat)."""
    if config_dir:
        return os.path.join(os.path.abspath(config_dir), "playlists.json")
    env_dir = os.environ.get("LIFX_CONFIG_DIR", "").strip()
    if env_dir:
        return os.path.join(os.path.abspath(env_dir), "playlists.json")
    fx_mod = sys.modules.get("lib.fx_registry")
    if fx_mod is not None and hasattr(fx_mod, "PLAYLISTS_PATH"):
        return fx_mod.PLAYLISTS_PATH
    return DEFAULT_PLAYLISTS_PATH


def _invalidate_cache(path: str):
    with _CACHE_LOCK:
        _JSON_CACHE.pop(os.path.abspath(path), None)


def _clone_entries(entries: Dict[str, dict]) -> Dict[str, dict]:
    out: Dict[str, dict] = {}
    for k, v in entries.items():
        if isinstance(v, dict):
            item = dict(v)
            if isinstance(item.get("modifiers"), dict):
                item["modifiers"] = dict(item["modifiers"])
            if isinstance(item.get("cues"), list):
                item["cues"] = [
                    {**c, "modifiers": dict(c["modifiers"])} if isinstance(c, dict) and isinstance(c.get("modifiers"), dict) else (dict(c) if isinstance(c, dict) else c)
                    for c in item["cues"]
                ]
            out[k] = item
        else:
            out[k] = v
    return out


def normalize_lookup_key(name: str) -> str:
    """Normalize a user-entered identifier for fallback matching ('Warm Glow' -> 'warm_glow')."""
    if not isinstance(name, str):
        return ""
    return re.sub(r"\s+", "_", name.strip().lower())


def lookup_key(name: str, mapping: Dict[str, dict]) -> Optional[str]:
    """Exact-first lookup with normalized whitespace/case fallback (preserves legacy keys like '2')."""
    if name in mapping:
        return name
    stripped = name.strip() if isinstance(name, str) else ""
    if stripped in mapping:
        return stripped
    norm = normalize_lookup_key(stripped)
    if norm and norm in mapping:
        return norm
    return None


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
                    val = require_finite_float(field_name, cue[field_name])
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


def _validate_variant_for_meta(preset_name: str, meta: dict, variant: Optional[str]):
    if variant is None:
        return
    valid_variants = meta.get("variants") or []
    if not valid_variants:
        raise ValueError(f"Preset '{preset_name}' does not support variants (got '{variant}')")
    if variant not in valid_variants:
        raise ValueError(
            f"Unknown variant '{variant}' for preset '{preset_name}'. Available: {', '.join(valid_variants)}"
        )


def load_custom_presets(
    strict: bool = False,
    config_dir: Optional[str] = None,
    warnings_out: Optional[List[str]] = None,
    emit_stderr: bool = True,
) -> Dict[str, dict]:
    path = get_custom_presets_path(config_dir)
    if not os.path.exists(path):
        return {}
    abs_path = os.path.abspath(path)
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        sig = None

    if sig is not None:
        with _CACHE_LOCK:
            cached = _JSON_CACHE.get(abs_path)
            if cached is not None and cached[:3] == sig:
                return _clone_entries(cached[3])

    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh, parse_constant=reject_non_finite_json)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        if strict:
            raise ConfigLoadError(path, f"malformed JSON: {exc}") from exc
        _emit_config_warning(
            f"Ignoring malformed custom presets file '{path}': {exc}",
            warnings_out,
            emit_stderr=emit_stderr,
        )
        return {}

    if not isinstance(data, dict) or not isinstance(data.get("presets"), dict):
        reason = "expected top-level JSON object with a 'presets' object"
        if strict:
            raise ConfigLoadError(path, reason)
        _emit_config_warning(
            f"Ignoring schema-broken custom presets file '{path}': {reason}",
            warnings_out,
            emit_stderr=emit_stderr,
        )
        return {}

    out: Dict[str, dict] = {}
    had_bad = False
    for key, entry in data["presets"].items():
        err = _validate_preset_entry(entry)
        if err:
            had_bad = True
            if strict:
                raise ConfigLoadError(path, f"malformed preset entry '{key}': {err}")
            _emit_config_warning(
                f"Skipping malformed custom preset '{key}' in '{path}': {err}",
                warnings_out,
                emit_stderr=emit_stderr,
            )
            continue
        out[key] = entry

    if not had_bad and sig is not None:
        with _CACHE_LOCK:
            _JSON_CACHE[abs_path] = (sig[0], sig[1], sig[2], _clone_entries(out))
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
    if clean_name in BUILTIN_PRESET_META:
        raise ValueError(f"'{clean_name}' is a built-in preset name; choose a unique custom name")
    if base not in BUILTIN_PRESET_META:
        raise ValueError(f"Unknown base preset '{base}'")
    _validate_variant_for_meta(base, BUILTIN_PRESET_META[base], variant)
    presets = load_custom_presets(strict=True, config_dir=config_dir)
    entry = {
        "base": base,
        "variant": variant or BUILTIN_PRESET_META[base]["default_variant"],
        "description": description.strip() or f"Custom {BUILTIN_PRESET_META[base]['title']} variation",
        "modifiers": modifiers.to_dict(),
    }
    presets[clean_name] = entry
    path = get_custom_presets_path(config_dir)
    atomic_write_json(path, {"version": 1, "presets": presets})
    _invalidate_cache(path)
    return entry


def delete_custom_preset(name: str, config_dir: Optional[str] = None) -> bool:
    presets = load_custom_presets(strict=True, config_dir=config_dir)
    matched = lookup_key(name, presets)
    if matched is None:
        return False
    del presets[matched]
    path = get_custom_presets_path(config_dir)
    atomic_write_json(path, {"version": 1, "presets": presets})
    _invalidate_cache(path)
    return True


def resolve_preset(
    name: str,
    variant_override: Optional[str] = None,
    mod_override: Optional[ModifierSpec] = None,
    config_dir: Optional[str] = None,
    emit_stderr: bool = True,
):
    """Resolve a built-in or custom preset into (base_key, variant, modifiers, meta)."""
    builtin_match = lookup_key(name, BUILTIN_PRESET_META)
    if builtin_match is not None:
        meta = BUILTIN_PRESET_META[builtin_match]
        _validate_variant_for_meta(builtin_match, meta, variant_override)
        variant = variant_override if variant_override is not None else meta["default_variant"]
        mods = mod_override.clamped() if mod_override else ModifierSpec()
        return builtin_match, variant, mods, {
            "name": builtin_match,
            "title": meta["title"],
            "description": meta["description"],
            "custom": False,
            "variants": list(meta["variants"]),
            "fade_factor": meta["fade_factor"],
        }

    customs = load_custom_presets(strict=False, config_dir=config_dir, emit_stderr=emit_stderr)
    custom_match = lookup_key(name, customs)
    if custom_match is not None:
        c = customs[custom_match]
        base = c["base"]
        if base not in BUILTIN_PRESET_META:
            raise ValueError(f"Custom preset '{custom_match}' references unknown base '{base}'")
        meta = BUILTIN_PRESET_META[base]
        _validate_variant_for_meta(custom_match, meta, variant_override)
        variant = variant_override if variant_override is not None else (c.get("variant") or meta["default_variant"])
        mods = mod_override.clamped() if mod_override else ModifierSpec.from_dict(c.get("modifiers"))
        return base, variant, mods, {
            "name": custom_match,
            "title": f"{custom_match} ({meta['title']})",
            "description": c.get("description", meta["description"]),
            "custom": True,
            "base": base,
            "variants": list(meta["variants"]),
            "fade_factor": meta["fade_factor"],
        }

    raise ValueError(
        f"Unknown preset '{name}'. Available: {', '.join(list_all_preset_names(config_dir=config_dir, emit_stderr=emit_stderr))}"
    )


def list_all_preset_names(config_dir: Optional[str] = None, emit_stderr: bool = True) -> List[str]:
    return list(BUILTIN_PRESET_META.keys()) + sorted(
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
    abs_path = os.path.abspath(path)
    try:
        st = os.stat(path)
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        sig = None

    if sig is not None:
        with _CACHE_LOCK:
            cached = _JSON_CACHE.get(abs_path)
            if cached is not None and cached[:3] == sig:
                return _clone_entries(cached[3])

    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh, parse_constant=reject_non_finite_json)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        if strict:
            raise ConfigLoadError(path, f"malformed JSON: {exc}") from exc
        _emit_config_warning(
            f"Ignoring malformed playlists file '{path}': {exc}",
            warnings_out,
            emit_stderr=emit_stderr,
        )
        return {}

    if not isinstance(data, dict) or not isinstance(data.get("playlists"), dict):
        reason = "expected top-level JSON object with a 'playlists' object"
        if strict:
            raise ConfigLoadError(path, reason)
        _emit_config_warning(
            f"Ignoring schema-broken playlists file '{path}': {reason}",
            warnings_out,
            emit_stderr=emit_stderr,
        )
        return {}

    out: Dict[str, dict] = {}
    had_bad = False
    for key, entry in data["playlists"].items():
        err = _validate_playlist_entry(entry)
        if err:
            had_bad = True
            if strict:
                raise ConfigLoadError(path, f"malformed playlist entry '{key}': {err}")
            _emit_config_warning(
                f"Skipping malformed playlist '{key}' in '{path}': {err}",
                warnings_out,
                emit_stderr=emit_stderr,
            )
            continue
        out[key] = entry

    if not had_bad and sig is not None:
        with _CACHE_LOCK:
            _JSON_CACHE[abs_path] = (sig[0], sig[1], sig[2], _clone_entries(out))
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
        "loop": require_bool("loop", loop),
        "cues": cues,
    }
    entry_err = _validate_playlist_entry(entry)
    if entry_err:
        raise ValueError(f"Invalid playlist '{clean_name}': {entry_err}")
    playlists[clean_name] = entry
    path = get_playlists_path(config_dir)
    atomic_write_json(path, {"version": 1, "playlists": playlists})
    _invalidate_cache(path)
    return entry


def delete_playlist(name: str, config_dir: Optional[str] = None) -> bool:
    playlists = load_playlists(strict=True, config_dir=config_dir)
    matched = lookup_key(name, playlists)
    if matched is None:
        return False
    del playlists[matched]
    path = get_playlists_path(config_dir)
    atomic_write_json(path, {"version": 1, "playlists": playlists})
    _invalidate_cache(path)
    return True
