"""
Unified FX Preset Registry, Live Modifier Pipeline, and Cross-Dissolve Orchestrator.

Wraps all zero-dependency LAN effects (Solstice + 6 generative presets) plus
user-saved modified presets and timed multi-cue playlists behind a single
thread-safe real-time synthesis & seamless cross-dissolve engine.
"""

from dataclasses import asdict, dataclass, field
import json
import math
import os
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
    clamp,
    discover_multizone_fixtures,
    encode_clear_multizone_effect,
    encode_extended_color_zones_packets,
    encode_set_light_power,
    hsb_to_rgb,
    rgb_to_hsbk,
    smootherstep,
    to_lan_hsbk,
    verify_live_readback,
)

import aurora_curtain
import bioluminescence
import monsoon_glass
import pendulum_loom
import solstice
import stained_prism
import zen_tide


# ---------------------------------------------------------------------------
# Live Modifier Pipeline
# ---------------------------------------------------------------------------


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
        return ModifierSpec(
            brightness=round(clamp(self.brightness, 0.15, 2.0), 3),
            speed=round(clamp(self.speed, 0.20, 3.0), 3),
            hue_shift=round(((self.hue_shift + 180.0) % 360.0) - 180.0, 1),
            sat_scale=round(clamp(self.sat_scale, 0.0, 1.5), 3),
            kelvin_offset=round(clamp(self.kelvin_offset, -1500.0, 2000.0), 0),
            flip_vertical=bool(self.flip_vertical),
            mirror_horizontal=bool(self.mirror_horizontal),
        )

    def to_dict(self) -> dict:
        return asdict(self.clamped())

    @classmethod
    def from_dict(cls, data: Optional[dict]) -> "ModifierSpec":
        if not data:
            return cls()
        return cls(
            brightness=float(data.get("brightness", 1.0)),
            speed=float(data.get("speed", 1.0)),
            hue_shift=float(data.get("hue_shift", 0.0)),
            sat_scale=float(data.get("sat_scale", 1.0)),
            kelvin_offset=float(data.get("kelvin_offset", 0.0)),
            flip_vertical=bool(data.get("flip_vertical", False)),
            mirror_horizontal=bool(data.get("mirror_horizontal", False)),
        ).clamped()

    def apply_zones(self, zones: List[Tuple[float, float, float, float]]) -> List[Tuple[float, float, float, float]]:
        """Apply non-destructive post-render color/spatial modifiers to HSBK zones."""
        src = list(reversed(zones)) if self.mirror_horizontal else zones
        out = []
        for h, s, b, k in src:
            nh = (h + self.hue_shift) % 360.0
            ns = clamp(s * self.sat_scale, 0.0, 1.0)
            nb = clamp(b * self.brightness, 0.03, 0.96)
            nk = clamp(k + self.kelvin_offset, 1500.0, 9000.0)
            out.append((nh, ns, nb, nk))
        return out


# ---------------------------------------------------------------------------
# Solstice Adapter & Built-in Registry
# ---------------------------------------------------------------------------


class SolsticeRendererAdapter:
    """Adapts SolsticeCompositor (16-bit LAN output) to float HSBK (deg, 0..1, 0..1, K)."""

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

    def render_hsbk(self, elapsed: float, dt: float) -> List[Tuple[float, float, float, float]]:
        lan_zones = self.comp.render_frame(elapsed, dt=dt)
        return [
            ((h / 65535.0) * 360.0, s / 65535.0, b / 65535.0, float(k))
            for (h, s, b, k) in lan_zones
        ]


BUILTIN_PRESETS = {
    "solstice": {
        "title": "Solstice",
        "category": "Warm Thermal",
        "description": "5-layer warm thermal drift with opposing convection ribbons, ember blooms & vertical buoyancy",
        "variants": list(solstice.PALETTES.keys()),
        "default_variant": "hearth",
        "fade_factor": 6.4,
        "factory": lambda zone_count, role, fixture_index, variant="hearth": SolsticeRendererAdapter(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=1.0, speed=1.0, variant=variant
        ),
    },
    "bioluminescence": {
        "title": "Abyssal Bioluminescence",
        "category": "Organic Ocean",
        "description": bioluminescence.DESCRIPTION,
        "variants": [],
        "default_variant": None,
        "fade_factor": 5.2,
        "factory": lambda zone_count, role, fixture_index, variant=None: bioluminescence.BioluminescenceRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=1.0, speed=1.0
        ),
    },
    "aurora_curtain": {
        "title": "Boreal Curtain",
        "category": "Atmospheric",
        "description": aurora_curtain.DESCRIPTION,
        "variants": [],
        "default_variant": None,
        "fade_factor": 6.0,
        "factory": lambda zone_count, role, fixture_index, variant=None: aurora_curtain.AuroraCurtainRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=1.0, speed=1.0
        ),
    },
    "pendulum_loom": {
        "title": "Harmonic Pendulum Loom",
        "category": "Kinetic Phase",
        "description": pendulum_loom.DESCRIPTION,
        "variants": [],
        "default_variant": None,
        "fade_factor": 5.4,
        "factory": lambda zone_count, role, fixture_index, variant=None: pendulum_loom.PendulumLoomRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=1.0, speed=1.0
        ),
    },
    "monsoon_glass": {
        "title": "Petrichor & Rain on Glass",
        "category": "Neo-Noir Weather",
        "description": monsoon_glass.DESCRIPTION,
        "variants": [],
        "default_variant": None,
        "fade_factor": 5.0,
        "factory": lambda zone_count, role, fixture_index, variant=None: monsoon_glass.MonsoonGlassRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=1.0, speed=1.0
        ),
    },
    "stained_prism": {
        "title": "Cathedral Prism",
        "category": "Optical Caustics",
        "description": stained_prism.DESCRIPTION,
        "variants": [],
        "default_variant": None,
        "fade_factor": 6.0,
        "factory": lambda zone_count, role, fixture_index, variant=None: stained_prism.StainedPrismRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=1.0, speed=1.0
        ),
    },
    "zen_tide": {
        "title": "Karesansui Tidal Sand",
        "category": "Architectural",
        "description": zen_tide.DESCRIPTION,
        "variants": [],
        "default_variant": None,
        "fade_factor": 6.6,
        "factory": lambda zone_count, role, fixture_index, variant=None: zen_tide.ZenTideRenderer(
            zone_count=zone_count, role=role, fixture_index=fixture_index, brightness=1.0, speed=1.0
        ),
    },
}


# ---------------------------------------------------------------------------
# JSON Persistence (Atomic Writes)
# ---------------------------------------------------------------------------


def _atomic_write_json(path: str, payload: dict):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2)
            fh.write("\n")
        os.replace(tmp_path, path)
    except Exception:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
        raise


def load_custom_presets() -> Dict[str, dict]:
    if not os.path.exists(CUSTOM_PRESETS_PATH):
        return {}
    try:
        with open(CUSTOM_PRESETS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data.get("presets", {}) if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_custom_preset(name: str, base: str, variant: Optional[str], modifiers: ModifierSpec, description: str = "") -> dict:
    clean_name = name.strip().lower().replace(" ", "_")
    if not clean_name:
        raise ValueError("Preset name cannot be empty")
    if clean_name in BUILTIN_PRESETS:
        raise ValueError(f"'{clean_name}' is a built-in preset name; choose a unique custom name")
    if base not in BUILTIN_PRESETS:
        raise ValueError(f"Unknown base preset '{base}'")
    presets = load_custom_presets()
    entry = {
        "base": base,
        "variant": variant or BUILTIN_PRESETS[base]["default_variant"],
        "description": description.strip() or f"Custom {BUILTIN_PRESETS[base]['title']} variation",
        "modifiers": modifiers.to_dict(),
    }
    presets[clean_name] = entry
    _atomic_write_json(CUSTOM_PRESETS_PATH, {"version": 1, "presets": presets})
    return entry


def delete_custom_preset(name: str) -> bool:
    presets = load_custom_presets()
    if name not in presets:
        return False
    del presets[name]
    _atomic_write_json(CUSTOM_PRESETS_PATH, {"version": 1, "presets": presets})
    return True


def resolve_preset(name: str, variant_override: Optional[str] = None, mod_override: Optional[ModifierSpec] = None):
    """Resolve either a built-in or custom preset into (base_key, variant, modifiers, meta)."""
    if name in BUILTIN_PRESETS:
        meta = BUILTIN_PRESETS[name]
        variant = variant_override or meta["default_variant"]
        mods = mod_override.clamped() if mod_override else ModifierSpec()
        return name, variant, mods, {
            "name": name,
            "title": meta["title"],
            "description": meta["description"],
            "custom": False,
            "variants": meta["variants"],
            "fade_factor": meta["fade_factor"],
        }

    customs = load_custom_presets()
    if name in customs:
        c = customs[name]
        base = c["base"]
        if base not in BUILTIN_PRESETS:
            raise ValueError(f"Custom preset '{name}' references unknown base '{base}'")
        meta = BUILTIN_PRESETS[base]
        variant = variant_override or c.get("variant") or meta["default_variant"]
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

    raise ValueError(f"Unknown preset '{name}'. Available: {', '.join(list_all_preset_names())}")


def list_all_preset_names() -> List[str]:
    return list(BUILTIN_PRESETS.keys()) + sorted(load_custom_presets().keys())


def load_playlists() -> Dict[str, dict]:
    if not os.path.exists(PLAYLISTS_PATH):
        return {}
    try:
        with open(PLAYLISTS_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data.get("playlists", {}) if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_playlist(name: str, description: str, cues: List[dict], loop: bool = True) -> dict:
    clean_name = name.strip().lower().replace(" ", "_")
    if not clean_name:
        raise ValueError("Playlist name cannot be empty")
    if not cues:
        raise ValueError("Playlist must contain at least one cue")
    playlists = load_playlists()
    entry = {
        "description": description.strip() or "Custom FX orchestration playlist",
        "loop": bool(loop),
        "cues": cues,
    }
    playlists[clean_name] = entry
    _atomic_write_json(PLAYLISTS_PATH, {"version": 1, "playlists": playlists})
    return entry


def delete_playlist(name: str) -> bool:
    playlists = load_playlists()
    if name not in playlists:
        return False
    del playlists[name]
    _atomic_write_json(PLAYLISTS_PATH, {"version": 1, "playlists": playlists})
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
    u = smootherstep(clamp(progress))
    if u <= 1e-4:
        return zones_a
    if u >= 1.0 - 1e-4:
        return zones_b
    out = []
    for (h0, s0, b0, k0), (h1, s1, b1, k1) in zip(zones_a, zones_b):
        r0, g0, bl0 = hsb_to_rgb(h0, s0, b0)
        r1, g1, bl1 = hsb_to_rgb(h1, s1, b1)
        r = r0 + (r1 - r0) * u
        g = g0 + (g1 - g0) * u
        bl = bl0 + (bl1 - bl0) * u
        k = k0 + (k1 - k0) * u
        out.append(rgb_to_hsbk(r, g, bl, k))
    return out


# ---------------------------------------------------------------------------
# Thread-Safe Real-Time Orchestrator Engine
# ---------------------------------------------------------------------------


VIRTUAL_FIXTURES = [
    {"serial": "d073d577e61e", "ip": "10.0.0.179", "local_ip": "10.0.0.86", "interface": "virtual", "label": "LightLines #2 (B)", "zones_count": 24, "role": "bottom"},
    {"serial": "d073d5780708", "ip": "10.0.0.117", "local_ip": "10.0.0.86", "interface": "virtual", "label": "Neon Indoor2", "zones_count": 24, "role": "top"},
]


class _SlotState:
    def __init__(self, preset_name: str, base_key: str, variant: Optional[str], modifiers: ModifierSpec, fixtures: List[dict]):
        self.preset_name = preset_name
        self.base_key = base_key
        self.variant = variant
        self.modifiers = modifiers.clamped()
        self.fade_factor = BUILTIN_PRESETS[base_key]["fade_factor"]
        self.sim_time = 0.0
        self.renderers = {}
        self.rebuild_renderers(fixtures)

    def rebuild_renderers(self, fixtures: List[dict]):
        factory = BUILTIN_PRESETS[self.base_key]["factory"]
        self.renderers = {}
        for idx, f in enumerate(fixtures):
            role = f["role"]
            if self.modifiers.flip_vertical and role in ("top", "bottom"):
                role = "bottom" if role == "top" else "top"
            self.renderers[f["serial"]] = factory(
                zone_count=f["zones_count"],
                role=role,
                fixture_index=idx,
                variant=self.variant,
            )

    def render_for(self, serial: str, dt: float) -> List[Tuple[float, float, float, float]]:
        r = self.renderers[serial]
        zones = r.render_hsbk(self.sim_time, dt * self.modifiers.speed)
        return self.modifiers.apply_zones(zones)


class OrchestratorEngine:
    """Real-time multi-preset synthesizer, live modifier host, and cue orchestrator.

    Supports both:
      - Live LAN UDP 56700 streaming (`live=True`)
      - Safe virtual preview mode (`live=False`, zero UDP packets, full live rendering for TUI/tests)
    """

    def __init__(self, fps: float = 20.0, target: str = "all", live: bool = False):
        self.fps = clamp(fps, 5.0, 40.0)
        self.target = target
        self.live = live
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._tx_sock: Optional[socket.socket] = None
        self._seq = 10

        self.fixtures: List[dict] = list(VIRTUAL_FIXTURES)
        self.live_connected = False
        self.paused = False
        self.packets_sent = 0
        self.last_status_msg = "Preview mode (zero UDP egress)"

        self.active_slot: Optional[_SlotState] = None
        self.prev_slot: Optional[_SlotState] = None
        self.xfade_elapsed = 0.0
        self.xfade_duration = 0.0

        # Active playlist orchestration state
        self.playlist_name: Optional[str] = None
        self.playlist_cues: List[dict] = []
        self.playlist_loop = True
        self.cue_index = 0
        self.cue_elapsed = 0.0
        self.cue_duration = 0.0

        # Latest rendered float HSBK frame per fixture serial (for TUI truecolor display)
        self.latest_frames: Dict[str, List[Tuple[float, float, float, float]]] = {}

        # Initialize with Solstice (hearth) ready immediately
        self.load_preset("solstice", variant="hearth", transition_sec=0.0)

    # ── Fixture Discovery & Live Switching ───────────────────────────────────

    def discover_fixtures(self) -> List[dict]:
        found = discover_multizone_fixtures(target_filter=self.target, timeout=2.2)
        with self._lock:
            if found:
                self.fixtures = found
                self.live_connected = True
                if self.active_slot:
                    self.active_slot.rebuild_renderers(self.fixtures)
                if self.prev_slot:
                    self.prev_slot.rebuild_renderers(self.fixtures)
                self.last_status_msg = f"Discovered {len(found)} live fixture(s)"
            else:
                self.live_connected = False
                self.last_status_msg = "No LAN fixtures found; keeping virtual fixtures"
        return found

    def set_live_mode(self, enable: bool) -> Tuple[bool, str]:
        with self._lock:
            if enable == self.live and (not enable or self._tx_sock is not None):
                return True, "Already in requested mode"
            if not enable:
                self.live = False
                self._close_socket()
                self.last_status_msg = "Switched to safe virtual preview mode"
                return True, self.last_status_msg

        found = self.discover_fixtures()
        if not found:
            with self._lock:
                self.live = False
                self.last_status_msg = "Live takeover failed: no LAN multizone fixtures reachable"
            return False, self.last_status_msg

        with self._lock:
            self._open_socket_and_prep()
            self.live = True
            self.last_status_msg = f"LIVE on {len(self.fixtures)} fixture(s) @ {self.fps:.0f} Hz"
            return True, self.last_status_msg

    def _open_socket_and_prep(self):
        self._close_socket()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setblocking(False)
        local_ips = {f["local_ip"] for f in self.fixtures if f.get("local_ip") and f["interface"] != "virtual"}
        if len(local_ips) == 1:
            try:
                sock.bind((next(iter(local_ips)), 0))
            except OSError:
                pass
        for _ in range(2):
            for f in self.fixtures:
                try:
                    sock.sendto(encode_set_light_power(f["serial"], self._seq, on=True, duration_ms=450), (f["ip"], 56700))
                    self._seq = (self._seq + 1) & 0xFF
                    sock.sendto(encode_clear_multizone_effect(f["serial"], self._seq), (f["ip"], 56700))
                    self._seq = (self._seq + 1) & 0xFF
                except OSError:
                    pass
            time.sleep(0.025)
        self._tx_sock = sock

    def _close_socket(self):
        if self._tx_sock is not None:
            try:
                self._tx_sock.close()
            except Exception:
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
    ):
        base_key, res_variant, res_mods, _meta = resolve_preset(preset_name, variant_override=variant, mod_override=modifiers)
        with self._lock:
            if clear_playlist:
                self.playlist_name = None
                self.playlist_cues = []
                self.cue_index = 0
                self.cue_elapsed = 0.0
                self.cue_duration = 0.0

            new_slot = _SlotState(preset_name, base_key, res_variant, res_mods, self.fixtures)
            if self.active_slot is not None and transition_sec > 0.05:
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
                self.active_slot.rebuild_renderers(self.fixtures)

    def adjust_modifier(self, field_name: str, delta: float):
        with self._lock:
            if not self.active_slot:
                return
            d = self.active_slot.modifiers.to_dict()
            if field_name not in d:
                return
            d[field_name] = float(d[field_name]) + delta
            self.active_slot.modifiers = ModifierSpec.from_dict(d)

    def cycle_variant(self, transition_sec: float = 2.5):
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
        self.load_preset(pname, variant=nxt_v, modifiers=mods, transition_sec=transition_sec, clear_playlist=False)
        return nxt_v

    def reset_modifiers(self):
        self.update_modifiers(
            brightness=1.0, speed=1.0, hue_shift=0.0, sat_scale=1.0,
            kelvin_offset=0.0, flip_vertical=False, mirror_horizontal=False,
        )

    # ── Playlist Orchestration ───────────────────────────────────────────────

    def start_playlist(self, playlist_name: str, loop_override: Optional[bool] = None):
        playlists = load_playlists()
        if playlist_name not in playlists:
            raise ValueError(f"Unknown playlist '{playlist_name}'")
        pl = playlists[playlist_name]
        cues = pl.get("cues", [])
        if not cues:
            raise ValueError(f"Playlist '{playlist_name}' has no cues")
        with self._lock:
            self.playlist_name = playlist_name
            self.playlist_cues = list(cues)
            self.playlist_loop = pl.get("loop", True) if loop_override is None else bool(loop_override)
            self.cue_index = 0
            self.cue_elapsed = 0.0
            self._apply_cue(0, transition_override=2.5)

    def _apply_cue(self, idx: int, transition_override: Optional[float] = None):
        cue = self.playlist_cues[idx]
        preset = cue["preset"]
        variant = cue.get("variant")
        mods = ModifierSpec.from_dict(cue.get("modifiers")) if cue.get("modifiers") else None
        trans = float(transition_override if transition_override is not None else cue.get("transition_sec", 6.0))
        self.cue_index = idx
        self.cue_elapsed = 0.0
        self.cue_duration = max(3.0, float(cue.get("duration_sec", 60.0)))
        self.load_preset(preset, variant=variant, modifiers=mods, transition_sec=trans, clear_playlist=False)
        self.last_status_msg = f"Orchestrating [{self.playlist_name}] cue {idx + 1}/{len(self.playlist_cues)}: {preset}"

    def next_cue(self):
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
            self._apply_cue(nxt)

    def prev_cue(self):
        with self._lock:
            if not self.playlist_cues:
                return
            prv = (self.cue_index - 1) % len(self.playlist_cues)
            self._apply_cue(prv)

    def toggle_pause(self) -> bool:
        with self._lock:
            self.paused = not self.paused
            self.last_status_msg = "Paused" if self.paused else "Resumed"
            return self.paused

    # ── Frame Stepping & Streaming Thread ────────────────────────────────────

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
                        self.next_cue()

            xfade_p = (
                clamp(self.xfade_elapsed / max(0.001, self.xfade_duration))
                if self.prev_slot is not None
                else 1.0
            )

            frames = {}
            for f in self.fixtures:
                serial = f["serial"]
                cur_z = self.active_slot.render_for(serial, dt if not self.paused else 0.001)
                if self.prev_slot is not None and serial in self.prev_slot.renderers:
                    prev_z = self.prev_slot.render_for(serial, dt if not self.paused else 0.001)
                    blended = cross_dissolve_zones(prev_z, cur_z, xfade_p)
                else:
                    blended = cur_z
                frames[serial] = blended
            self.latest_frames = frames

            if self.live and self._tx_sock is not None:
                fade_ms = max(180, int(round((1000.0 / self.fps) * self.active_slot.fade_factor)))
                for f in self.fixtures:
                    serial = f["serial"]
                    lan_colors = [to_lan_hsbk(c) for c in frames[serial]]
                    pkts = encode_extended_color_zones_packets(serial, self._seq, lan_colors, duration_ms=fade_ms)
                    self._seq = (self._seq + len(pkts)) & 0xFF
                    for pkt in pkts:
                        try:
                            self._tx_sock.sendto(pkt, (f["ip"], 56700))
                            self.packets_sent += 1
                        except OSError:
                            pass
            return frames

    def get_snapshot(self) -> dict:
        with self._lock:
            slot = self.active_slot
            return {
                "live": self.live,
                "live_connected": self.live_connected,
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
                "fixtures": list(self.fixtures),
                "frames": {k: list(v) for k, v in self.latest_frames.items()},
            }

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        if self.live:
            ok, _msg = self.set_live_mode(True)
            if not ok:
                self.live = False
        self._thread = threading.Thread(target=self._loop, name="lifx-orchestrator", daemon=True)
        self._thread.start()

    def _loop(self):
        interval = 1.0 / self.fps
        last = time.monotonic()
        did_readback = False
        start_t = last
        while not self._stop_event.is_set():
            now = time.monotonic()
            dt = clamp(now - last, 0.005, 0.20)
            last = now
            self.step_frame(dt)
            if self.live and self._tx_sock is not None and not did_readback and (now - start_t) >= 1.1:
                did_readback = True
                try:
                    ver = verify_live_readback(self._tx_sock, self.fixtures)
                    if ver:
                        with self._lock:
                            self.last_status_msg = f"LIVE verified on {len(ver)}/{len(self.fixtures)} fixture(s)"
                except Exception:
                    pass
            rem = interval - (time.monotonic() - now)
            if rem > 0:
                self._stop_event.wait(rem)

    def stop(self, settle_ms: int = 1200):
        self._stop_event.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        with self._lock:
            if self.live and self._tx_sock is not None and self.latest_frames:
                for f in self.fixtures:
                    zones = self.latest_frames.get(f["serial"])
                    if zones:
                        lan_colors = [to_lan_hsbk(c) for c in zones]
                        try:
                            for pkt in encode_extended_color_zones_packets(f["serial"], self._seq, lan_colors, duration_ms=settle_ms):
                                self._tx_sock.sendto(pkt, (f["ip"], 56700))
                            self._seq = (self._seq + 1) & 0xFF
                        except Exception:
                            pass
            self._close_socket()
