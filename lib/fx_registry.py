"""
Unified FX Preset Registry, Live Modifier Host, and Cross-Dissolve Orchestrator (L3).

Wraps all 9 zero-dependency LAN effects lazily via `BUILTIN_PRESETS` plus
stat-cached custom presets and timed multi-cue playlists behind a single
thread-safe real-time synthesis & seamless cross-dissolve engine delegated
onto `LiveTransportSession` and `FramePacer`.
"""

import importlib
import os
import sys
import threading
import time
from typing import Dict, List, Optional, Tuple

from lib.device_config import get_virtual_fixtures
from lib.fx_store import (
    ConfigLoadError,
    DEFAULT_CUSTOM_PRESETS_PATH,
    DEFAULT_PLAYLISTS_PATH,
    delete_custom_preset,
    delete_playlist,
    get_config_dir,
    get_custom_presets_path,
    get_playlists_path,
    list_all_preset_names,
    load_custom_presets,
    load_playlists,
    lookup_key,
    resolve_preset,
    save_custom_preset,
    save_playlist,
    validate_identifier,
)
from lib.lan_color import (
    BUILTIN_PRESET_META,
    BUILTIN_PRESET_NAMES,
    ModifierSpec,
    clamp,
    cross_dissolve_zones,
)
from lib.lan_engine import (
    FramePacer,
    LiveTransportSession,
    LoopbackPolicyError,
    TransportConfig,
    _dispatch_sendto,
    resolve_transport,
    safe_sendto as _ORIG_SAFE_SENDTO,
)
from lib.runtime_io import CONFIG_DIR, ROOT_DIR, require_finite_float

EFFECTS_DIR = os.path.join(ROOT_DIR, "effects")
CUSTOM_PRESETS_PATH = DEFAULT_CUSTOM_PRESETS_PATH
PLAYLISTS_PATH = DEFAULT_PLAYLISTS_PATH

# Backward-compatible facade reference (patched by Sprint 01 transport tests)
safe_sendto = _ORIG_SAFE_SENDTO


def _load_effect_module(module_name: str):
    if EFFECTS_DIR not in sys.path:
        sys.path.insert(0, EFFECTS_DIR)
    return importlib.import_module(module_name)


# ---------------------------------------------------------------------------
# Lazy Built-In Preset Registry & Solstice Adapter
# ---------------------------------------------------------------------------


class SolsticeRendererAdapter:
    """Adapts SolsticeCompositor directly to float HSBK (deg, 0..1, 0..1, K)."""

    def __init__(
        self,
        zone_count: int,
        role: str,
        fixture_index: int,
        brightness: float = 1.0,
        speed: float = 1.0,
        variant: str = "hearth",
    ):
        solstice = _load_effect_module("solstice")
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

    def render_hsbk(
        self,
        elapsed: float,
        dt: float,
        sim_dt: Optional[float] = None,
    ) -> List[Tuple[float, float, float, float]]:
        return self.comp.render_hsbk(elapsed, dt=dt, sim_dt=sim_dt)


def _make_lazy_factory(module_name: str, class_name: str, supports_variant: bool = False, default_variant: Optional[str] = None):
    def _factory(zone_count, role, fixture_index, variant=None, brightness=1.0, speed=1.0):
        mod = _load_effect_module(module_name)
        cls = getattr(mod, class_name)
        if supports_variant:
            return cls(
                zone_count=zone_count,
                role=role,
                fixture_index=fixture_index,
                brightness=brightness,
                speed=speed,
                variant=variant or default_variant,
            )
        return cls(
            zone_count=zone_count,
            role=role,
            fixture_index=fixture_index,
            brightness=brightness,
            speed=speed,
        )

    return _factory


_PRESET_FACTORIES = {
    "solstice": lambda zone_count, role, fixture_index, variant="hearth", brightness=1.0, speed=1.0: SolsticeRendererAdapter(
        zone_count=zone_count,
        role=role,
        fixture_index=fixture_index,
        brightness=brightness,
        speed=speed,
        variant=variant or "hearth",
    ),
    "bioluminescence": _make_lazy_factory("bioluminescence", "BioluminescenceRenderer"),
    "aurora_curtain": _make_lazy_factory("aurora_curtain", "AuroraCurtainRenderer"),
    "pendulum_loom": _make_lazy_factory("pendulum_loom", "PendulumLoomRenderer"),
    "monsoon_glass": _make_lazy_factory("monsoon_glass", "MonsoonGlassRenderer"),
    "stained_prism": _make_lazy_factory("stained_prism", "StainedPrismRenderer"),
    "zen_tide": _make_lazy_factory("zen_tide", "ZenTideRenderer"),
    "afterglow": _make_lazy_factory("afterglow", "AfterglowRenderer", supports_variant=True, default_variant="afterglow"),
    "night_sky": _make_lazy_factory("night_sky", "NightSkyRenderer"),
}

BUILTIN_PRESETS = {
    key: {**meta, "variants": list(meta["variants"]), "factory": _PRESET_FACTORIES[key]}
    for key, meta in BUILTIN_PRESET_META.items()
}


# ---------------------------------------------------------------------------
# Synthesis Slots & Seamless Retarget Snapshot
# ---------------------------------------------------------------------------


class _SlotState:
    def __init__(
        self,
        preset_name: str,
        base_key: str,
        variant: Optional[str],
        modifiers: ModifierSpec,
        fixtures: List[dict],
    ):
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


# ---------------------------------------------------------------------------
# Thread-Safe Real-Time Orchestrator Engine
# ---------------------------------------------------------------------------


def _engine_sendto(sock, data, addr, transport=None):
    """Honor monkeypatches on either fx_registry.safe_sendto or lan_engine.safe_sendto."""
    if safe_sendto is not _ORIG_SAFE_SENDTO:
        return safe_sendto(sock, data, addr, transport)
    return _dispatch_sendto(sock, data, addr, transport)


class OrchestratorEngine:
    """Real-time multi-preset synthesizer, live modifier host, and cue orchestrator."""

    def __init__(
        self,
        fps: float = 20.0,
        target: str = "all",
        live: bool = False,
        transport: Optional[TransportConfig] = None,
        entry_fade_sec: float = 2.0,
    ):
        self.fps = clamp(fps, 5.0, 40.0)
        self.target = target
        self.transport = resolve_transport(transport)
        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._loop_error: Optional[BaseException] = None

        self.fixtures: List[dict] = get_virtual_fixtures(config_path=self.transport.devices_config_path)
        self._session = LiveTransportSession(
            fps=self.fps,
            target=target,
            live=live,
            transport=self.transport,
            entry_fade_sec=entry_fade_sec,
            on_fixtures_changed=self._on_fixtures_changed,
            sendto_fn=_engine_sendto,
            initial_fixtures=self.fixtures,
        )

        self.paused = False
        self.emit_config_stderr = True
        self._status_ts = 0.0
        self.last_status_msg = self._session.last_status_msg

        self.active_slot: Optional[_SlotState] = None
        self.prev_slot: Optional[object] = None
        self.xfade_elapsed = 0.0
        self.xfade_duration = 0.0

        self.playlist_name: Optional[str] = None
        self.playlist_cues: List[dict] = []
        self.playlist_loop = True
        self.cue_index = 0
        self.cue_elapsed = 0.0
        self.cue_duration = 0.0

        self.latest_frames: Dict[str, List[Tuple[float, float, float, float]]] = {}
        self.load_preset("solstice", variant="hearth", transition_sec=0.0)

    # ── Forwarded Session Properties (Preserves Test & Caller Compatibility) ──

    @property
    def _tx_sock(self):
        with self._session._state_lock:
            return self._session._tx_sock

    @_tx_sock.setter
    def _tx_sock(self, sock):
        with self._session._state_lock:
            self._session._tx_sock = sock

    @property
    def _discovery_thread(self) -> Optional[threading.Thread]:
        return self._session._maint_thread

    @property
    def live(self) -> bool:
        with self._session._state_lock:
            return self._session.live

    @live.setter
    def live(self, val: bool):
        with self._session._state_lock:
            self._session.live = bool(val)

    @property
    def live_connected(self) -> bool:
        with self._session._state_lock:
            return self._session.live_connected

    @live_connected.setter
    def live_connected(self, val: bool):
        with self._session._state_lock:
            self._session.live_connected = bool(val)

    @property
    def connection_state(self) -> str:
        with self._session._state_lock:
            return self._session.connection_state

    @property
    def reconnect_count(self) -> int:
        with self._session._state_lock:
            return self._session.reconnect_count

    @property
    def send_errors(self) -> int:
        with self._session._state_lock:
            return self._session.send_errors

    @property
    def readback_verified(self) -> int:
        with self._session._state_lock:
            return self._session.readback_verified

    @property
    def packets_sent(self) -> int:
        with self._session._state_lock:
            return self._session.packets_sent

    @property
    def thread_error(self) -> Optional[BaseException]:
        return self._loop_error or self._session.thread_error

    def _set_status(self, msg: str):
        self.last_status_msg = msg
        self._status_ts = time.monotonic()

    def _on_fixtures_changed(self, new_fixtures: List[dict]):
        with self._lock:
            self.fixtures = [dict(f) for f in new_fixtures]
            if self.active_slot:
                self.active_slot.rebuild_renderers(self.fixtures, force=False)
            if self.prev_slot:
                self.prev_slot.rebuild_renderers(self.fixtures, force=False)

    # ── Discovery & Live Switching ───────────────────────────────────────────

    def _merge_refreshed_fixtures(self, refreshed: List[dict], expected_gen: Optional[int] = None):
        self._session._merge_refreshed_fixtures(refreshed, expected_gen=expected_gen)

    def discover_fixtures(self) -> List[dict]:
        return self._session.discover_now()

    def request_refresh(self):
        """Schedule an immediate non-blocking background discovery/refresh pass."""
        self._session.request_refresh()

    def set_live_mode(self, enable: bool, allow_wait: bool = False) -> Tuple[bool, str]:
        ok, msg = self._session.set_live_mode(enable, allow_wait=allow_wait)
        with self._lock:
            self._set_status(msg)
        return ok, msg

    # ── Preset Switching & Live Modifier Mutation ────────────────────────────

    def load_preset(
        self,
        preset_name: str,
        variant: Optional[str] = None,
        modifiers: Optional[ModifierSpec] = None,
        transition_sec: float = 3.5,
        clear_playlist: bool = True,
        emit_stderr: Optional[bool] = None,
        status_note: Optional[str] = None,
    ):
        transition_sec = require_finite_float("transition_sec", transition_sec)
        if transition_sec < 0.0:
            raise ValueError("'transition_sec' must be >= 0")
        eff_stderr = self.emit_config_stderr if emit_stderr is None else bool(emit_stderr)
        base_key, res_variant, res_mods, meta = resolve_preset(
            preset_name, variant_override=variant, mod_override=modifiers, emit_stderr=eff_stderr
        )
        canonical_name = meta["name"]
        with self._lock:
            if clear_playlist:
                self.playlist_name = None
                self.playlist_cues = []
                self.cue_index = 0
                self.cue_elapsed = 0.0
                self.cue_duration = 0.0

            new_slot = _SlotState(canonical_name, base_key, res_variant, res_mods, self.fixtures)
            if self.active_slot is not None and transition_sec > 0.05:
                if self.prev_slot is not None:
                    if self.latest_frames:
                        self.prev_slot = _FrozenFrameSlot(self.latest_frames, self.active_slot)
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
            self._set_status(status_note or f"Loaded {canonical_name}{var_txt}{xf_txt}")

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
        delta = require_finite_float("delta", delta)
        with self._lock:
            if not self.active_slot:
                return
            d = self.active_slot.modifiers.to_dict()
            if field_name not in d:
                return
            d[field_name] = float(d[field_name]) + delta
            self.active_slot.modifiers = ModifierSpec.from_dict(d)

    def set_variant(
        self,
        variant: str,
        transition_sec: float = 2.5,
        emit_stderr: Optional[bool] = None,
    ) -> str:
        """Switch sub-variant on active base preset (preserving playlist & modifiers)."""
        with self._lock:
            if not self.active_slot:
                raise ValueError("No active preset loaded")
            base_key = self.active_slot.base_key
            prev_name = self.active_slot.preset_name
            mods = self.active_slot.modifiers
        detached = prev_name != base_key
        note = f"Switched to {base_key} [{variant}] (detached from custom '{prev_name}')" if detached else None
        self.load_preset(
            base_key,
            variant=variant,
            modifiers=mods,
            transition_sec=transition_sec,
            clear_playlist=False,
            emit_stderr=emit_stderr,
            status_note=note,
        )
        return variant

    def cycle_variant(self, transition_sec: float = 2.5, emit_stderr: Optional[bool] = None) -> Optional[str]:
        with self._lock:
            if not self.active_slot:
                return None
            variants = BUILTIN_PRESETS[self.active_slot.base_key]["variants"]
            if not variants:
                return None
            cur_v = self.active_slot.variant or variants[0]
            idx = (variants.index(cur_v) + 1) % len(variants) if cur_v in variants else 0
            nxt_v = variants[idx]
        return self.set_variant(nxt_v, transition_sec=transition_sec, emit_stderr=emit_stderr)

    def reset_modifiers(self):
        self.update_modifiers(
            brightness=1.0,
            speed=1.0,
            hue_shift=0.0,
            sat_scale=1.0,
            kelvin_offset=0.0,
            flip_vertical=False,
            mirror_horizontal=False,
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
        matched = lookup_key(playlist_name, playlists)
        if matched is None:
            raise ValueError(f"Unknown playlist '{playlist_name}'")
        pl = playlists[matched]
        cues = list(pl.get("cues", []))
        if not cues:
            raise ValueError(f"Playlist '{matched}' has no cues")
        loop_val = pl.get("loop", True) if loop_override is None else bool(loop_override)
        self._apply_cue(
            0,
            transition_override=2.5,
            cues_override=cues,
            playlist_name_override=matched,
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
        with self._lock:
            cues = list(cues_override) if cues_override is not None else list(self.playlist_cues)
            pl_name = playlist_name_override if playlist_name_override is not None else self.playlist_name
        cue = cues[idx]
        preset = cue.get("preset")
        if not isinstance(preset, str) or not preset.strip():
            raise ValueError(f"Playlist '{pl_name}' cue #{idx + 1} is missing a valid preset name")
        variant = cue.get("variant")
        mods = ModifierSpec.from_dict(cue.get("modifiers")) if cue.get("modifiers") else None
        trans = require_finite_float(
            "transition_sec",
            transition_override if transition_override is not None else cue.get("transition_sec", 6.0),
        )
        dur = require_finite_float("duration_sec", cue.get("duration_sec", 60.0))
        if dur <= 0.0:
            raise ValueError(f"Playlist '{pl_name}' cue #{idx + 1} 'duration_sec' must be > 0")
        eff_stderr = self.emit_config_stderr if emit_stderr is None else bool(emit_stderr)

        # Resolve and validate preset OUTSIDE self._lock (zero disk I/O inside _lock)
        self.load_preset(
            preset,
            variant=variant,
            modifiers=mods,
            transition_sec=trans,
            clear_playlist=False,
            emit_stderr=eff_stderr,
        )
        with self._lock:
            if cues_override is not None:
                self.playlist_cues = list(cues_override)
            if playlist_name_override is not None:
                self.playlist_name = playlist_name_override
            if loop_override is not None:
                self.playlist_loop = bool(loop_override)
            self.cue_index = idx
            self.cue_elapsed = 0.0
            self.cue_duration = max(3.0, dur)
            self._set_status(f"Orchestrating [{self.playlist_name}] cue {idx + 1}/{len(self.playlist_cues)}: {preset}")

    def _advance_to_valid_cue(
        self,
        step: int,
        skip_broken: bool = False,
        emit_stderr: Optional[bool] = None,
    ) -> List[str]:
        """Advance playlist cursor by `step` (+1/-1), optionally skipping broken cues."""
        with self._lock:
            if not self.playlist_cues:
                return []
            n_cues = len(self.playlist_cues)
            cur_idx = self.cue_index
            loop = self.playlist_loop

        if not skip_broken:
            if step > 0:
                nxt = cur_idx + 1
                if nxt >= n_cues:
                    if loop:
                        nxt = 0
                    else:
                        with self._lock:
                            self.playlist_name = None
                            self.playlist_cues = []
                            self.cue_index = 0
                            self.cue_elapsed = 0.0
                            self.cue_duration = 0.0
                            self._set_status("Playlist completed")
                        return []
            else:
                nxt = (cur_idx - 1) % n_cues
            self._apply_cue(nxt, emit_stderr=emit_stderr)
            return []

        skipped: List[str] = []
        last_exc: Optional[Exception] = None
        for offset in range(1, n_cues + 1):
            if step > 0:
                cand = cur_idx + offset
                if cand >= n_cues:
                    if not loop:
                        with self._lock:
                            self.playlist_name = None
                            self.playlist_cues = []
                            self.cue_index = 0
                            self.cue_elapsed = 0.0
                            self.cue_duration = 0.0
                            self._set_status("Playlist completed")
                        return skipped
                    cand %= n_cues
            else:
                cand = (cur_idx - offset) % n_cues
            try:
                self._apply_cue(cand, emit_stderr=emit_stderr)
                return skipped
            except (ValueError, KeyError, ConfigLoadError) as exc:
                skipped.append(f"cue #{cand + 1}: {exc}")
                last_exc = exc

        with self._lock:
            self.playlist_name = None
            self.playlist_cues = []
            self.cue_index = 0
            self.cue_elapsed = 0.0
            self.cue_duration = 0.0
            self._set_status(f"Playlist stopped (cue error): {last_exc}")
        return skipped

    def next_cue(self, emit_stderr: Optional[bool] = None, skip_broken: bool = False) -> List[str]:
        return self._advance_to_valid_cue(+1, skip_broken=skip_broken, emit_stderr=emit_stderr)

    def prev_cue(self, emit_stderr: Optional[bool] = None, skip_broken: bool = False) -> List[str]:
        return self._advance_to_valid_cue(-1, skip_broken=skip_broken, emit_stderr=emit_stderr)

    def set_paused(self, paused: bool) -> bool:
        with self._lock:
            self.paused = bool(paused)
            self._set_status("Paused" if self.paused else "Resumed")
            return self.paused

    def toggle_pause(self) -> bool:
        with self._lock:
            self.paused = not self.paused
            self._set_status("Paused" if self.paused else "Resumed")
            return self.paused

    # ── Frame Stepping & Streaming Threads ───────────────────────────────────

    def step_frame(self, dt: float) -> Dict[str, List[Tuple[float, float, float, float]]]:
        """Advance clocks, synthesize active + crossfade slots, and transmit UDP outside _lock."""
        due_advance = False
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
                        due_advance = True

        # Resolve/advance cues OUTSIDE self._lock (zero disk I/O inside engine lock)
        if due_advance:
            self._advance_to_valid_cue(+1, skip_broken=True)

        with self._lock:
            if not self.active_slot:
                return {}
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
            fade_factor = self.active_slot.fade_factor

        # Transmit UDP completely outside self._lock
        self._session.send_frame(frames, fade_factor=fade_factor)
        return frames

    def get_snapshot(self, include_frames: bool = True) -> dict:
        with self._lock:
            slot = self.active_slot
            eng_ts = self._status_ts
            eng_msg = self.last_status_msg
            with self._session._state_lock:
                sess_ts = self._session._status_ts
                sess_msg = self._session.last_status_msg
                live_flag = self._session.live
                live_conn = self._session.live_connected
                conn_state = self._session.connection_state
                reconn = self._session.reconnect_count
                send_errs = self._session.send_errors
                rb_ver = self._session.readback_verified
                pkts_sent = self._session.packets_sent
            status_msg = sess_msg if sess_ts >= eng_ts else eng_msg
            return {
                "live": live_flag,
                "live_connected": live_conn,
                "connection_state": conn_state,
                "reconnect_count": reconn,
                "send_errors": send_errs,
                "readback_verified": rb_ver,
                "paused": self.paused,
                "fps": self.fps,
                "packets_sent": pkts_sent,
                "status_msg": status_msg,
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
                "frames": {k: list(v) for k, v in self.latest_frames.items()} if include_frames else {},
            }

    def check_health(self):
        """Raise if either worker thread died with an unexpected error."""
        err = self.thread_error
        if err is not None:
            raise err
        if not self._stop_event.is_set():
            if self._thread is not None and not self._thread.is_alive():
                raise RuntimeError("Orchestrator synthesis thread exited unexpectedly")
            disc = self._session._maint_thread
            if disc is not None and not disc.is_alive():
                raise RuntimeError("Orchestrator discovery thread exited unexpectedly")

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._loop_error = None
        self._session.start(thread_name="lifx-discovery")
        self._thread = threading.Thread(target=self._loop, name="lifx-orchestrator", daemon=True)
        self._thread.start()

    def _loop(self):
        interval = 1.0 / self.fps
        max_dt = min(0.10, interval * 2.0)
        pacer = FramePacer(self.fps)
        last = time.monotonic()
        pacer.reset(last)
        try:
            while not self._stop_event.is_set():
                now = time.monotonic()
                dt = clamp(now - last, 0.005, max_dt)
                last = now
                self.step_frame(dt)
                pacer.sleep_until_next(self._stop_event)
        except BaseException as exc:
            self._loop_error = exc
            self._stop_event.set()
            raise

    def stop(self, settle_ms: int = 1200):
        self._stop_event.set()
        self._session.stop_maintenance(timeout=2.0)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        with self._lock:
            frames_copy = {k: list(v) for k, v in self.latest_frames.items()} if self.latest_frames else None
        self._session.settle_and_close(frames_copy, settle_ms=settle_ms)
