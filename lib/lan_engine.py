"""
Zero-dependency native LIFX LAN UDP 56700 MultiZone streaming runtime (L2).

Consolidates the shared real-time streaming engine (`FramePacer` +
`LiveTransportSession`) used by both `OrchestratorEngine` and standalone
`run_live_effect()` scripts, alongside `run_dry_check`, `standard_cli`, and
backward-compatible facade re-exports for config, color, and protocol primitives.
"""

import argparse
import math
import signal
import socket
import sys
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

from lib.device_config import (
    DEFAULT_DEVICES,
    DEFAULT_DEVICES_CONFIG_PATH,
    DEFAULT_LIFX_PORT,
    _format_mac,
    _normalize_serial,
    _parse_yaml_scalar,
    _validate_device_entry,
    build_fallback_hints,
    build_fixture_roles,
    get_virtual_fixtures,
    load_device_config,
)
from lib.lan_color import (
    BUILTIN_PRESET_META,
    BUILTIN_PRESET_NAMES,
    ModifierSpec,
    RGBZoneDamper,
    VALID_MODIFIER_KEYS,
    ZoneDamper,
    clamp,
    cross_dissolve_zones,
    det_hash,
    hsb_to_rgb,
    interp_hsbk,
    rgb_to_hsbk,
    sample_palette,
    screen_blend_hsbk,
    shortest_hue_delta,
    smootherstep,
    to_lan_hsbk,
)
from lib.lan_protocol import (
    DEFAULT_SOURCE_ID,
    LoopbackPolicyError,
    TransportConfig,
    _dispatch_sendto,
    _parse_targets_env,
    active_ipv4_interfaces,
    discover_multizone_fixtures,
    encode_clear_multizone_effect,
    encode_extended_color_zones_packets,
    encode_lifx_header,
    encode_set_light_power,
    is_loopback_host,
    probe_fixture_liveness,
    readback_fixture_zones,
    resolve_transport,
    safe_sendto,
    send_fixture_prep_packets,
    verify_live_readback,
)
from lib.runtime_io import LiveOwnershipError, ROOT_DIR, UdpMutexLock


# ---------------------------------------------------------------------------
# Monotonic Target-Deadline Frame Pacer (Fixes macOS Relative-Sleep Drift)
# ---------------------------------------------------------------------------


class FramePacer:
    """Bounded monotonic target-deadline pacer with post-stall non-burst resync."""

    def __init__(self, fps: float):
        self.fps = max(1.0, float(fps))
        self.interval = 1.0 / self.fps
        self._next_deadline: Optional[float] = None

    def reset(self, now: Optional[float] = None):
        base = time.monotonic() if now is None else float(now)
        self._next_deadline = base + self.interval

    def sleep_until_next(self, stop_event: Optional[threading.Event] = None) -> bool:
        """Wait until the next monotonic frame deadline. Returns True if stopped early."""
        now = time.monotonic()
        if self._next_deadline is None:
            self._next_deadline = now + self.interval
        wait_s = self._next_deadline - now
        if wait_s > 0.0:
            if stop_event is not None:
                if stop_event.wait(wait_s):
                    return True
            else:
                time.sleep(wait_s)
        after = time.monotonic()
        if wait_s <= 0.0:
            # Entered past deadline (stall/overrun/wake): resync forward so the next
            # tick waits a full interval instead of emitting a catch-up UDP burst.
            self._next_deadline = after + self.interval
        else:
            self._next_deadline += self.interval
            # Post-sleep wake resync: never emit catch-up UDP burst storms after pauses
            if self._next_deadline <= after:
                self._next_deadline = after + self.interval
        return bool(stop_event is not None and stop_event.is_set())


# ---------------------------------------------------------------------------
# Unified Non-Blocking Live UDP 56700 Transport Session
# ---------------------------------------------------------------------------


def _sort_fixtures(fixtures: List[dict]) -> List[dict]:
    return sorted(fixtures, key=lambda x: (0 if x.get("role") == "bottom" else 1, x["serial"]))


class LiveTransportSession:
    """Shared resilient UDP 56700 session for both OrchestratorEngine and run_live_effect.

    Strict lock ordering (acyclic, deadlock-free):
      1. `_live_io_lock`  (prep / attach / merge / settle I/O & preview fence)
      2. `_tx_lock`       (frame UDP sendto & socket swap/close)
      3. `on_fixtures_changed` callback (caller's engine lock, if any)
      4. `_state_lock`    (pure leaf lock: reads/writes transport state only)
    """

    def __init__(
        self,
        fps: float = 20.0,
        target: str = "all",
        live: bool = False,
        transport: Optional[TransportConfig] = None,
        entry_fade_sec: float = 2.0,
        on_fixtures_changed: Optional[Callable[[List[dict]], None]] = None,
        on_event: Optional[Callable[[str, dict], None]] = None,
        sendto_fn: Optional[Callable] = None,
        initial_fixtures: Optional[List[dict]] = None,
    ):
        self.fps = clamp(fps, 5.0, 40.0)
        self.target = target
        self.transport = resolve_transport(transport)
        self.entry_fade_sec = max(0.0, float(entry_fade_sec))
        self._on_fixtures_changed = on_fixtures_changed
        self._on_event = on_event
        self._sendto_fn = sendto_fn

        self._live_io_lock = threading.Lock()
        self._tx_lock = threading.Lock()
        self._state_lock = threading.RLock()
        self._stop_event = threading.Event()
        self._live_cancel_event = threading.Event()
        self._discovery_wakeup = threading.Event()
        self._maint_thread: Optional[threading.Thread] = None

        self.live = bool(live)
        if not self.live:
            self._live_cancel_event.set()
        self._live_generation = 0
        self._tx_sock: Optional[socket.socket] = None
        self._seq = 10

        self.fixtures: List[dict] = (
            list(initial_fixtures)
            if initial_fixtures is not None
            else get_virtual_fixtures(config_path=self.transport.devices_config_path)
        )
        self.live_connected = False
        self._has_ever_connected = False
        self.connection_state = "waiting" if self.live else "preview"
        self.reconnect_count = 0
        self.send_errors = 0
        self.packets_sent = 0
        self.readback_verified = 0
        self._needs_readback = False
        self._connected_at = 0.0
        self._next_refresh = 0.0
        self._fixture_send_errors: Dict[str, int] = {}
        self._missed_probes: Dict[str, int] = {}
        self._expected_serials: set = set()
        self._partial_backoff_step = 0
        self.thread_error: Optional[BaseException] = None
        self._status_ts = 0.0
        self.last_status_msg = (
            "Waiting for LAN fixtures (auto-retrying)..." if self.live else "Preview mode (zero UDP egress)"
        )

    def _set_status_locked(self, msg: str):
        self.last_status_msg = msg
        self._status_ts = time.monotonic()

    def _emit(self, kind: str, **info):
        cb = self._on_event
        if cb is not None:
            try:
                cb(kind, info)
            except Exception:
                pass

    def _reserve_seq(self, count: int) -> int:
        with self._state_lock:
            start = self._seq
            self._seq = (self._seq + max(1, int(count))) & 0xFF
            return start

    def _create_tx_socket(self) -> socket.socket:
        """Create UDP TX socket: 127.0.0.1:0 on loopback, unbound 0.0.0.0:0 on LAN (DHCP-safe)."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.setblocking(False)
            if self.transport.loopback_only:
                sock.bind(("127.0.0.1", 0))
        except BaseException:
            try:
                sock.close()
            except OSError:
                pass
            raise
        return sock

    def _close_socket_locked(self):
        sock = self._tx_sock
        self._tx_sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def _partial_retry_delay(self) -> float:
        r = self.transport.refresh_interval
        schedule = (min(2.0, r), min(10.0, r), r)
        return schedule[min(self._partial_backoff_step, len(schedule) - 1)]

    def _attach_new_session(
        self,
        found: List[dict],
        expected_gen: Optional[int] = None,
        activate_live: bool = False,
    ) -> bool:
        """Prepare hardware socket under _live_io_lock and attach atomically without duplicate attach."""
        sorted_found = _sort_fixtures(found)
        with self._live_io_lock:
            with self._state_lock:
                if self._stop_event.is_set() or self._live_cancel_event.is_set():
                    return False
                if not activate_live and not self.live:
                    return False
                if self.live_connected:
                    return False
                if expected_gen is not None and self._live_generation != expected_gen:
                    return False
                start_seq = self._reserve_seq(max(1, len(sorted_found)) * 4)

            sock = self._create_tx_socket()
            try:
                send_fixture_prep_packets(
                    sock,
                    sorted_found,
                    seq=start_seq,
                    transport=self.transport,
                    duration_ms=450,
                    rounds=2,
                    cancel_event=self._live_cancel_event,
                    sendto_fn=self._sendto_fn,
                )
            except BaseException:
                try:
                    sock.close()
                except OSError:
                    pass
                raise

            with self._tx_lock:
                with self._state_lock:
                    invalid = (
                        self._stop_event.is_set()
                        or self._live_cancel_event.is_set()
                        or (not activate_live and not self.live)
                        or self.live_connected
                        or (expected_gen is not None and self._live_generation != expected_gen)
                    )
                    if invalid:
                        try:
                            sock.close()
                        except OSError:
                            pass
                        return False

                if self._on_fixtures_changed is not None:
                    self._on_fixtures_changed(sorted_found)

                now_m = time.monotonic()
                with self._state_lock:
                    self._close_socket_locked()
                    self._tx_sock = sock
                    self.fixtures = sorted_found
                    self.live = True
                    self.live_connected = True
                    self._has_ever_connected = True
                    self.connection_state = "live"
                    self._fixture_send_errors.clear()
                    self._missed_probes.clear()
                    self._expected_serials = {f["serial"] for f in sorted_found}
                    self._partial_backoff_step = 0
                    self._connected_at = now_m
                    self._next_refresh = now_m + self.transport.refresh_interval
                    self._needs_readback = True
                    self.readback_verified = 0
                    self._set_status_locked(f"LIVE on {len(sorted_found)} fixture(s) @ {self.fps:.0f} Hz")

            self._emit("live", fixtures=sorted_found)
            return True

    def _merge_refreshed_fixtures(self, refreshed: List[dict], expected_gen: Optional[int] = None):
        """Reconcile periodic refresh with prep-before-publish, unicast confirmation & 2-miss eviction."""
        with self._live_io_lock:
            with self._state_lock:
                if not self.live or not self.live_connected or self._stop_event.is_set() or self._live_cancel_event.is_set():
                    return
                if expected_gen is not None and self._live_generation != expected_gen:
                    return
                is_virtual = all(f.get("interface") == "virtual" for f in self.fixtures)
                known = {} if is_virtual else {f["serial"]: dict(f) for f in self.fixtures}
                prev_missed = dict(self._missed_probes)

            refreshed_by_ser = {rf["serial"]: dict(rf) for rf in refreshed}
            missing = [f for ser, f in known.items() if ser not in refreshed_by_ser]

            # Stage 2: direct unicast 511+116 confirmation for any serial missing from broadcast
            unicast_alive: Dict[str, dict] = {}
            if missing:
                try:
                    unicast_alive = probe_fixture_liveness(
                        missing,
                        transport=self.transport,
                        timeout=min(0.45, max(0.12, self.transport.discovery_timeout)),
                        stop_event=self._live_cancel_event,
                        sendto_fn=self._sendto_fn,
                    )
                except LoopbackPolicyError:
                    raise
                except OSError:
                    unicast_alive = {}

            if self._stop_event.is_set() or self._live_cancel_event.is_set():
                return

            prep_needed: List[dict] = []
            auto_joined: List[dict] = []
            evicted: List[str] = []
            has_pending_miss = False

            updated_known = dict(known)
            new_missed = dict(prev_missed)

            # Process fixtures seen in broadcast/unicast refresh
            for ser, rf in refreshed_by_ser.items():
                prev = known.get(ser)
                was_missed = new_missed.pop(ser, 0)
                if prev is None:
                    prep_needed.append(rf)
                    auto_joined.append(rf)
                else:
                    moved = prev["ip"] != rf["ip"] or int(prev.get("port", self.transport.port)) != int(
                        rf.get("port", self.transport.port)
                    )
                    if moved or rf.get("power") == "off" or was_missed >= 1:
                        prep_needed.append(rf)
                updated_known[ser] = rf

            # Process missing serials against unicast probe results (2-miss eviction threshold)
            for f in missing:
                ser = f["serial"]
                uinfo = unicast_alive.get(ser)
                if uinfo is not None:
                    was_missed = new_missed.pop(ser, 0)
                    f_upd = dict(f)
                    if uinfo.get("zones_count", 0) > 1:
                        f_upd["zones_count"] = uinfo["zones_count"]
                    if uinfo.get("power") is not None:
                        f_upd["power"] = uinfo["power"]
                    updated_known[ser] = f_upd
                    if uinfo.get("power") == "off" or was_missed >= 1:
                        prep_needed.append(f_upd)
                else:
                    misses = new_missed.get(ser, 0) + 1
                    if misses >= 2:
                        new_missed.pop(ser, None)
                        updated_known.pop(ser, None)
                        evicted.append(ser)
                    else:
                        new_missed[ser] = misses
                        has_pending_miss = True

            # Prep-before-publish: send 117/508 BEFORE exposing new, moved, rebooted, or powered-off fixtures
            if prep_needed:
                prep_seq = self._reserve_seq(len(prep_needed) * 4)
                prep_sock = self._create_tx_socket()
                try:
                    send_fixture_prep_packets(
                        prep_sock,
                        prep_needed,
                        seq=prep_seq,
                        transport=self.transport,
                        duration_ms=450,
                        rounds=2,
                        cancel_event=self._live_cancel_event,
                        sendto_fn=self._sendto_fn,
                    )
                finally:
                    try:
                        prep_sock.close()
                    except OSError:
                        pass

            sorted_updated = _sort_fixtures(list(updated_known.values()))
            lost_all = len(sorted_updated) == 0

            with self._tx_lock:
                with self._state_lock:
                    if not self.live or not self.live_connected or self._stop_event.is_set() or self._live_cancel_event.is_set():
                        return
                    if expected_gen is not None and self._live_generation != expected_gen:
                        return

                if not lost_all and self._on_fixtures_changed is not None:
                    self._on_fixtures_changed(sorted_updated)

                now_m = time.monotonic()
                with self._state_lock:
                    self._missed_probes = new_missed
                    for ser in refreshed_by_ser:
                        self._expected_serials.add(ser)
                        self._fixture_send_errors.pop(ser, None)
                    for ser in evicted:
                        self._fixture_send_errors.pop(ser, None)

                    if lost_all:
                        self._close_socket_locked()
                        self.live_connected = False
                        self.connection_state = "reconnecting"
                        self.reconnect_count += 1
                        self._fixture_send_errors.clear()
                        self._missed_probes.clear()
                        self._set_status_locked("LAN fixtures unreachable; reconnecting...")
                        self._discovery_wakeup.set()
                    else:
                        self.fixtures = sorted_updated
                        live_count = len(sorted_updated)
                        expected_total = max(live_count, len(self._expected_serials))
                        if live_count < expected_total:
                            self.connection_state = "live"
                            self._set_status_locked(
                                f"LIVE ({live_count}/{expected_total} reachable; retrying offline fixture...)"
                            )
                            delay = self._partial_retry_delay()
                            self._partial_backoff_step = min(2, self._partial_backoff_step + 1)
                            self._next_refresh = now_m + delay
                        else:
                            self._partial_backoff_step = 0
                            if has_pending_miss:
                                self._next_refresh = now_m + min(2.0, self.transport.refresh_interval)
                            else:
                                self._next_refresh = now_m + self.transport.refresh_interval
                                if auto_joined or evicted:
                                    self._set_status_locked(f"LIVE on {live_count} fixture(s) @ {self.fps:.0f} Hz")

            if lost_all:
                self._emit("reconnect", reason="fixtures_unreachable")
            else:
                for rf in auto_joined:
                    self._emit("auto_join", fixture=rf)
                if refreshed:
                    self._emit("heartbeat", fixtures_count=len(sorted_updated), packets_sent=self.packets_sent)

    def set_live_mode(self, enable: bool, allow_wait: bool = False) -> Tuple[bool, str]:
        if not enable:
            with self._state_lock:
                self._live_generation += 1
                self._live_cancel_event.set()
                self.live = False
                self.live_connected = False
                self.connection_state = "preview"
                self._fixture_send_errors.clear()
                self._missed_probes.clear()
                self._needs_readback = False
                self._set_status_locked("Switched to safe virtual preview mode")
                msg = self.last_status_msg
                self._discovery_wakeup.set()
            # Fence in-flight prep I/O and frame sends so zero UDP packets leak after return
            with self._live_io_lock:
                with self._tx_lock:
                    with self._state_lock:
                        self._close_socket_locked()
            return True, msg

        with self._state_lock:
            if self.live and self.live_connected and self._tx_sock is not None:
                return True, "Already in requested mode"

            if allow_wait:
                self._live_generation += 1
                self._live_cancel_event.clear()
                self.live = True
                if not self.live_connected:
                    self.connection_state = "reconnecting" if self._has_ever_connected else "waiting"
                    self._set_status_locked("Waiting for LAN fixtures (auto-retrying)...")
                self._discovery_wakeup.set()
                return True, self.last_status_msg

            self._live_generation += 1
            self._live_cancel_event.clear()
            gen = self._live_generation

        found = discover_multizone_fixtures(
            target_filter=self.target,
            transport=self.transport,
            stop_event=self._live_cancel_event,
            sendto_fn=self._sendto_fn,
        )
        if not found:
            with self._state_lock:
                if self._live_generation == gen:
                    self._live_cancel_event.set()
                    self.live = False
                    self.live_connected = False
                    self.connection_state = "preview"
                    self._set_status_locked("Live takeover failed: no LAN multizone fixtures reachable")
                msg = self.last_status_msg
            return False, msg

        # Keep self.live False until _attach_new_session atomically attaches under _live_io_lock
        # so _maint_loop cannot race to perform a duplicate attach.
        attached = self._attach_new_session(found, expected_gen=gen, activate_live=True)
        self._discovery_wakeup.set()
        with self._state_lock:
            return bool(attached), self.last_status_msg

    def discover_now(self) -> List[dict]:
        """Run an explicit discovery scan; merge safely if already live-connected."""
        found = discover_multizone_fixtures(
            target_filter=self.target,
            transport=self.transport,
            stop_event=self._stop_event,
            sendto_fn=self._sendto_fn,
        )
        with self._state_lock:
            already_live = self.live and self.live_connected
        if found and already_live:
            self._merge_refreshed_fixtures(found)
            return found
        if found:
            sorted_found = _sort_fixtures(found)
            if self._on_fixtures_changed is not None:
                self._on_fixtures_changed(sorted_found)
            with self._state_lock:
                if not self.live_connected:
                    self.fixtures = sorted_found
                    self._set_status_locked(f"Discovered {len(found)} live fixture(s)")
        else:
            with self._state_lock:
                if not self.live_connected:
                    self._set_status_locked("No LAN fixtures found; keeping virtual fixtures")
        return found

    def request_refresh(self):
        """Trigger an immediate non-blocking background discovery/refresh pass."""
        with self._state_lock:
            self._next_refresh = 0.0
            self._discovery_wakeup.set()

    def send_frame(
        self,
        frames_hsbk: Dict[str, List[Tuple[float, float, float, float]]],
        fade_factor: float = 5.8,
    ):
        """Encode and transmit one rendered frame outside engine lock with per-fixture error tracking."""
        trigger_reconnect = False
        with self._tx_lock:
            with self._state_lock:
                if not (self.live and self.live_connected and self._tx_sock is not None):
                    return
                sock = self._tx_sock
                fx_iter = list(self.fixtures)
                connected_at = self._connected_at

            steady_fade_ms = max(180, int(round((1000.0 / self.fps) * fade_factor)))
            elapsed_live = max(0.0, time.monotonic() - connected_at)
            if self.entry_fade_sec > 0.0 and elapsed_live < self.entry_fade_sec:
                blend = smootherstep(elapsed_live / max(0.05, self.entry_fade_sec))
                fade_ms = int(round(1350.0 * (1.0 - blend) + steady_fade_ms * blend))
            else:
                fade_ms = steady_fade_ms

            sent_delta = 0
            err_delta = 0
            ok_serials: set = set()
            err_counts: Dict[str, int] = {}
            live_serials: List[str] = []

            for f in fx_iter:
                serial = f["serial"]
                zones = frames_hsbk.get(serial)
                if not zones:
                    continue
                live_serials.append(serial)
                lan_colors = [to_lan_hsbk(c) for c in zones]
                seq = self._reserve_seq(max(1, (len(lan_colors) + 81) // 82))
                pkts = encode_extended_color_zones_packets(serial, seq, lan_colors, duration_ms=fade_ms)
                addr = (f["ip"], int(f.get("port", self.transport.port)))
                for pkt in pkts:
                    try:
                        _dispatch_sendto(sock, pkt, addr, self.transport, sendto_fn=self._sendto_fn)
                        sent_delta += 1
                        ok_serials.add(serial)
                    except LoopbackPolicyError:
                        raise
                    except OSError:
                        err_delta += 1
                        err_counts[serial] = err_counts.get(serial, 0) + 1

            with self._state_lock:
                self.packets_sent += sent_delta
                self.send_errors += err_delta
                for ser in ok_serials:
                    self._fixture_send_errors[ser] = 0
                for ser, cnt in err_counts.items():
                    self._fixture_send_errors[ser] = self._fixture_send_errors.get(ser, 0) + cnt

                thresh = self.transport.reconnect_error_threshold
                failing = [s for s in live_serials if self._fixture_send_errors.get(s, 0) >= thresh]
                if live_serials and len(failing) == len(live_serials):
                    self._close_socket_locked()
                    self.live_connected = False
                    self.connection_state = "reconnecting"
                    self.reconnect_count += 1
                    self._fixture_send_errors.clear()
                    self._missed_probes.clear()
                    self._set_status_locked("Send error threshold reached; reconnecting to LAN fixtures...")
                    self._discovery_wakeup.set()
                    trigger_reconnect = True
                elif failing:
                    for ser in failing:
                        self._fixture_send_errors[ser] = 0
                        self._missed_probes[ser] = max(self._missed_probes.get(ser, 0), 1)
                    healthy = len(live_serials) - len(failing)
                    expected_total = max(len(live_serials), len(self._expected_serials))
                    self._set_status_locked(
                        f"LIVE ({healthy}/{expected_total} reachable; retrying failed fixture...)"
                    )
                    self._next_refresh = 0.0
                    self._discovery_wakeup.set()

        if trigger_reconnect:
            self._emit("reconnect", reason="send_error_threshold")

    def start(self, thread_name: str = "lifx-discovery"):
        if self._maint_thread and self._maint_thread.is_alive():
            return
        self._stop_event.clear()
        self.thread_error = None
        with self._state_lock:
            if self.live:
                self._live_cancel_event.clear()
                if not self.live_connected:
                    self.connection_state = "reconnecting" if self._has_ever_connected else "waiting"
                    self._set_status_locked("Waiting for LAN fixtures (auto-retrying)...")
                    self._discovery_wakeup.set()
            else:
                self._live_cancel_event.set()
                self.connection_state = "preview"
        self._maint_thread = threading.Thread(target=self._maint_loop, name=thread_name, daemon=True)
        self._maint_thread.start()

    def _maint_loop(self):
        try:
            while not self._stop_event.is_set():
                self._discovery_wakeup.clear()
                with self._state_lock:
                    want_live = self.live
                    connected = self.live_connected
                    needs_readback = self._needs_readback
                    connected_at = self._connected_at
                    next_refresh = self._next_refresh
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
                            sendto_fn=self._sendto_fn,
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
                            self._attach_new_session(found, expected_gen=live_gen)
                        except LoopbackPolicyError:
                            raise
                        except OSError:
                            pass
                    else:
                        with self._state_lock:
                            if self.live and not self.live_connected and self._live_generation == live_gen:
                                self.connection_state = "reconnecting" if self._has_ever_connected else "waiting"
                                self._set_status_locked("Waiting for LAN fixtures (auto-retrying)...")
                        self._emit("wait", retry_interval=self.transport.retry_interval)
                        self._discovery_wakeup.wait(timeout=self.transport.retry_interval)
                    continue

                # Connected and live: async readback on a dedicated socket + periodic refresh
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
                            sendto_fn=self._sendto_fn,
                        )
                    except LoopbackPolicyError:
                        raise
                    except OSError:
                        ver = []
                    with self._state_lock:
                        if self._live_generation == live_gen:
                            self._needs_readback = False
                            if self.live and self.live_connected:
                                self.readback_verified = len(ver)
                                if ver:
                                    self._set_status_locked(f"LIVE verified on {len(ver)}/{len(self.fixtures)} fixture(s)")
                    if ver:
                        self._emit("verified", results=ver)

                now = time.monotonic()
                if now >= next_refresh:
                    try:
                        refreshed = discover_multizone_fixtures(
                            target_filter=self.target,
                            transport=self.transport,
                            stop_event=self._live_cancel_event,
                            sendto_fn=self._sendto_fn,
                        )
                    except LoopbackPolicyError:
                        raise
                    except OSError:
                        refreshed = []
                    if self._stop_event.is_set():
                        break
                    if self._live_cancel_event.is_set():
                        continue
                    try:
                        self._merge_refreshed_fixtures(refreshed, expected_gen=live_gen)
                    except LoopbackPolicyError:
                        raise
                    except OSError:
                        with self._state_lock:
                            self._next_refresh = time.monotonic() + self.transport.refresh_interval
                    continue

                next_due = next_refresh
                if needs_readback:
                    rb_due = connected_at + readback_delay
                    if rb_due < next_due:
                        next_due = rb_due
                wait_s = max(0.02, min(0.25, next_due - time.monotonic()))
                self._discovery_wakeup.wait(timeout=wait_s)
        except BaseException as exc:
            self.thread_error = exc
            self._stop_event.set()
            raise

    def stop_maintenance(self, timeout: float = 2.0):
        self._stop_event.set()
        self._live_cancel_event.set()
        self._discovery_wakeup.set()
        if self._maint_thread and self._maint_thread.is_alive():
            self._maint_thread.join(timeout=timeout)

    def settle_and_close(
        self,
        frames_hsbk: Optional[Dict[str, List[Tuple[float, float, float, float]]]],
        settle_ms: int = 1200,
    ):
        """Send final resting settle frames and guarantee TX socket cleanup."""
        with self._live_io_lock:
            with self._tx_lock:
                with self._state_lock:
                    sock = self._tx_sock
                    can_settle = bool(self.live and self.live_connected and sock is not None and frames_hsbk)
                    fx_final = list(self.fixtures) if can_settle else []
                try:
                    if can_settle and frames_hsbk:
                        for f in fx_final:
                            zones = frames_hsbk.get(f["serial"])
                            if not zones:
                                continue
                            lan_colors = [to_lan_hsbk(c) for c in zones]
                            seq = self._reserve_seq(max(1, (len(lan_colors) + 81) // 82))
                            pkts = encode_extended_color_zones_packets(
                                f["serial"], seq, lan_colors, duration_ms=settle_ms
                            )
                            addr = (f["ip"], int(f.get("port", self.transport.port)))
                            try:
                                for pkt in pkts:
                                    _dispatch_sendto(sock, pkt, addr, self.transport, sendto_fn=self._sendto_fn)
                            except LoopbackPolicyError:
                                raise
                            except OSError:
                                pass
                finally:
                    with self._state_lock:
                        self._close_socket_locked()
                        self.live_connected = False


# ---------------------------------------------------------------------------
# Generic Effect Harness (Dry-Run + Thin Live Runner Over LiveTransportSession)
# ---------------------------------------------------------------------------


def run_dry_check(
    name: str,
    description: str,
    renderer_factory,
    brightness: float = 1.0,
    speed: float = 1.0,
    fps: float = 20.0,
    duration_s: float = 30.0,
):
    """Simulate 30s on virtual Bottom + Top 24-zone strips and report continuity metrics."""
    dt = 1.0 / max(5.0, min(60.0, fps))
    bottom = renderer_factory(zone_count=24, role="bottom", fixture_index=0, brightness=brightness, speed=speed)
    top = renderer_factory(zone_count=24, role="top", fixture_index=1, brightness=brightness, speed=speed)

    print(f"[DRY-RUN] {name} — {description}", flush=True)
    max_bri_jump = 0.0
    max_rgb_sq = 0.0
    min_bri, max_bri = 1.0, 0.0
    min_k, max_k = 9000, 1500
    prev_frames = {"bottom": None, "top": None}
    prev_rgbs = {"bottom": None, "top": None}

    steps = int(duration_s / dt)
    for step in range(steps):
        t = step * dt
        b_hsbk = bottom.render_hsbk(t, dt)
        t_hsbk = top.render_hsbk(t, dt)

        for role, frame in (("bottom", b_hsbk), ("top", t_hsbk)):
            if len(frame) != 24:
                sys.exit(f"[FAIL] {name} ({role}) returned {len(frame)} zones instead of 24")
            cur_rgb = []
            for h, s, b, k in frame:
                if not (0.0 <= s <= 1.0 and 0.0 <= b <= 1.0 and 1500 <= k <= 9000):
                    sys.exit(f"[FAIL] {name} ({role}) out-of-range HSBK: {(h, s, b, k)}")
                min_bri = min(min_bri, b)
                max_bri = max(max_bri, b)
                min_k = min(min_k, k)
                max_k = max(max_k, k)
                cur_rgb.append(hsb_to_rgb(h, s, b))
            prev = prev_frames[role]
            prev_rgb = prev_rgbs[role]
            if prev is not None and prev_rgb is not None:
                for z in range(24):
                    max_bri_jump = max(max_bri_jump, abs(frame[z][2] - prev[z][2]))
                    r0, g0, b0 = prev_rgb[z]
                    r1, g1, b1 = cur_rgb[z]
                    max_rgb_sq = max(max_rgb_sq, (r1 - r0) ** 2 + (g1 - g0) ** 2 + (b1 - b0) ** 2)
            prev_frames[role] = frame
            prev_rgbs[role] = cur_rgb

        if step in (0, int(10.0 / dt), int(22.0 / dt)):
            b_h = [round(c[0], 0) for c in b_hsbk]
            t_h = [round(c[0], 0) for c in t_hsbk]
            b_b = [c[2] for c in b_hsbk]
            t_b = [c[2] for c in t_hsbk]
            print(
                f"  t={t:4.1f}s | bot h=[{b_h[0]:.0f},{b_h[12]:.0f},{b_h[23]:.0f}]° bri=[{min(b_b):.2f}..{max(b_b):.2f}] "
                f"| top h=[{t_h[0]:.0f},{t_h[12]:.0f},{t_h[23]:.0f}]° bri=[{min(t_b):.2f}..{max(t_b):.2f}]",
                flush=True,
            )

    max_rgb_jump = math.sqrt(max_rgb_sq)
    print(
        f"[OK] {name}: {steps} frames @ {fps:.0f}Hz | bri=[{min_bri:.2f}..{max_bri:.2f}] K=[{int(min_k)}..{int(max_k)}] "
        f"| max_dBri={max_bri_jump:.4f}/frame max_dRGB={max_rgb_jump:.4f}/frame",
        flush=True,
    )


def run_live_effect(
    name: str,
    renderer_factory,
    brightness: float = 1.0,
    speed: float = 1.0,
    fps: float = 20.0,
    fade_factor: float = 5.8,
    target: str = "all",
    transport: Optional[TransportConfig] = None,
    entry_fade_sec: float = 2.2,
    settle_ms: int = 1500,
    stop_event: Optional[threading.Event] = None,
):
    """Run a single standalone effect live over the unified LiveTransportSession & FramePacer."""
    cfg = resolve_transport(transport)
    effective_fps = max(5.0, min(40.0, float(fps)))
    steady_fade_ms = max(180, int(round((1000.0 / effective_fps) * fade_factor)))

    local_stop = stop_event if stop_event is not None else threading.Event()
    prev_sigterm = None
    prev_sigint = None
    installed_signals = False
    if threading.current_thread() is threading.main_thread() and stop_event is None:
        def _handle_signal(_signum, _frame):
            local_stop.set()

        prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
        prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
        installed_signals = True

    render_lock = threading.RLock()
    renderers: Dict[str, object] = {}
    renderer_meta: Dict[str, Tuple[int, str]] = {}
    live_fixtures: List[dict] = []
    start_time_ref = [time.monotonic()]

    def _on_fixtures_changed(new_fixtures: List[dict]):
        with render_lock:
            nxt_r: Dict[str, object] = {}
            nxt_meta: Dict[str, Tuple[int, str]] = {}
            for idx, f in enumerate(new_fixtures):
                ser = f["serial"]
                meta = (int(f["zones_count"]), f["role"])
                if ser in renderers and renderer_meta.get(ser) == meta:
                    nxt_r[ser] = renderers[ser]
                else:
                    nxt_r[ser] = renderer_factory(
                        zone_count=meta[0],
                        role=meta[1],
                        fixture_index=idx,
                        brightness=brightness,
                        speed=speed,
                    )
                nxt_meta[ser] = meta
            renderers.clear()
            renderers.update(nxt_r)
            renderer_meta.clear()
            renderer_meta.update(nxt_meta)
            live_fixtures[:] = list(new_fixtures)

    def _on_event(kind: str, info: dict):
        if kind == "wait":
            print(
                f"[WAIT] {name}: no LAN MultiZone fixtures reachable yet; retrying in {info['retry_interval']:g}s...",
                flush=True,
            )
        elif kind == "live":
            start_time_ref[0] = time.monotonic()
            summary = ", ".join(
                f"{f['label']} ({f['role']}) [id:{f['serial']} @ {f['ip']}:{f.get('port', cfg.port)} via {f['interface']}, {f['zones_count']}z]"
                for f in info["fixtures"]
            )
            print(
                f"[LIVE] {name} @ {effective_fps:.0f}Hz (fade={steady_fade_ms}ms, bri={brightness:.2f}, speed={speed:.2f}) -> {summary}",
                flush=True,
            )
        elif kind == "verified":
            for serial, ip, zc, z0 in info["results"]:
                print(
                    f"[VERIFIED] id:{serial} ({ip}) {zc}z active -> z0(h={z0[0]}°, s={z0[1]}, b={z0[2]}, {z0[3]}K)",
                    flush=True,
                )
        elif kind == "auto_join":
            rf = info["fixture"]
            print(
                f"[AUTO-JOIN] Added {rf['label']} [id:{rf['serial']} @ {rf['ip']}:{rf.get('port', cfg.port)}]",
                flush=True,
            )
        elif kind == "reconnect":
            print("[RECONNECT] Network route interrupted; re-discovering LAN fixtures...", flush=True)
        elif kind == "heartbeat":
            fx_c = max(1, int(info.get("fixtures_count", 1)))
            pkts_c = int(info.get("packets_sent", 0))
            hz = pkts_c / max(0.001, (time.monotonic() - start_time_ref[0]) * fx_c)
            print(f"[HEARTBEAT] {name}: {fx_c} fixtures live ({pkts_c} pkts, ~{hz:.1f} Hz/fixture)", flush=True)

    session = LiveTransportSession(
        fps=effective_fps,
        target=target,
        live=True,
        transport=cfg,
        entry_fade_sec=entry_fade_sec,
        on_fixtures_changed=_on_fixtures_changed,
        on_event=_on_event,
        initial_fixtures=[],
    )
    last_frames: Dict[str, List[Tuple[float, float, float, float]]] = {}
    pacer = FramePacer(effective_fps)

    try:
        session.start(thread_name=f"lifx-maint-{name}")
        pacer.reset()
        last_tick = time.monotonic()
        while not local_stop.is_set():
            if session.thread_error is not None:
                raise session.thread_error
            now = time.monotonic()
            dt = clamp(now - last_tick, 0.005, 0.25)
            last_tick = now

            if session.live_connected:
                elapsed = max(0.0, now - start_time_ref[0])
                frames: Dict[str, List[Tuple[float, float, float, float]]] = {}
                with render_lock:
                    for f in live_fixtures:
                        ser = f["serial"]
                        rend = renderers.get(ser)
                        if rend is not None:
                            frames[ser] = list(rend.render_hsbk(elapsed, dt))
                if frames:
                    last_frames = frames
                    session.send_frame(frames, fade_factor=fade_factor)
            pacer.sleep_until_next(local_stop)
    finally:
        session.stop_maintenance(timeout=2.0)
        session.settle_and_close(last_frames, settle_ms=settle_ms)
        if installed_signals:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)

    print(f"{name} stopped cleanly.", flush=True)


def standard_cli(name: str, description: str, renderer_factory, default_fps: float = 20.0, fade_factor: float = 5.8):
    parser = argparse.ArgumentParser(description=f"{name} — {description}")
    parser.add_argument("--brightness", type=float, default=1.0, help="Global brightness scale (0.15–2.0)")
    parser.add_argument("--speed", type=float, default=1.0, help="Tempo scale (0.2–3.0)")
    parser.add_argument("--fps", type=float, default=default_fps, help=f"Frame rate in Hz (default: {default_fps:.0f})")
    parser.add_argument("--device", type=str, default="all", help="Target selector: 'all' or comma-separated serial/label/ip")
    parser.add_argument("--dry-run", action="store_true", help="Simulate 30s locally and verify smoothness without network egress")
    args = parser.parse_args()

    if args.dry_run:
        run_dry_check(name, description, renderer_factory, brightness=args.brightness, speed=args.speed, fps=args.fps)
        return

    mutex = UdpMutexLock(kind="fx-script")
    try:
        mutex.acquire()
    except LiveOwnershipError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        sys.exit(1)
    try:
        run_live_effect(
            name,
            renderer_factory,
            brightness=args.brightness,
            speed=args.speed,
            fps=args.fps,
            fade_factor=fade_factor,
            target=args.device,
        )
    finally:
        mutex.release()
