"""
Lightweight Local Unix Domain Socket IPC Server & Client for LIFX Lighting Studio (L2).

Provides zero-dependency JSON-line telemetry and hot live control over AF_UNIX
with monotonic per-client deadlines, bounded <=0.4s shutdown, macOS O_NONBLOCK
busy-reject safety, partial custom-preset modifier preservation, and zero imports
from cli/ (strictly acyclic DAG over L0/L1/L2).
"""

import json
import os
import select
import socket
import threading
import time
from typing import Any, Dict, List, Optional, Set

from lib.fx_store import ConfigLoadError, resolve_preset
from lib.lan_color import ModifierSpec, VALID_MODIFIER_KEYS
from lib.runtime_io import (
    atomic_write_text,
    ensure_secure_tmp_dir,
    get_runtime_dir,
    get_sock_pointer_file,
    reject_non_finite_json,
    require_finite_nonneg,
    resolve_ipc_socket_path,
    secure_tmp_dir_path,
)

DEFAULT_CLIENT_TIMEOUT = 0.5
DEFAULT_MAX_REQUEST_BYTES = 65536
STOP_DEADLINE_SEC = 0.4


class DaemonIPCError(RuntimeError):
    """Raised when communicating with the local daemon IPC socket fails."""


def _resolve_client_socket_path(sock_path: Optional[str] = None, runtime_dir: Optional[str] = None) -> str:
    if sock_path:
        return sock_path
    ptr = get_sock_pointer_file(runtime_dir)
    if os.path.exists(ptr):
        try:
            with open(ptr, "r", encoding="utf-8") as fh:
                pointed = fh.read().strip()
            if pointed and os.path.exists(pointed):
                return pointed
        except OSError:
            pass
    return resolve_ipc_socket_path(runtime_dir)


class DaemonIPCServer:
    """Thread-safe AF_UNIX JSON-line IPC server attached to an OrchestratorEngine."""

    def __init__(
        self,
        engine: Any,
        sock_path: Optional[str] = None,
        mode: str = "preset",
        target: str = "",
        started_at: Optional[float] = None,
        runtime_dir: Optional[str] = None,
        client_timeout: float = DEFAULT_CLIENT_TIMEOUT,
        max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES,
    ):
        self.engine = engine
        self.runtime_dir = get_runtime_dir(runtime_dir)
        self.sock_path = sock_path or resolve_ipc_socket_path(self.runtime_dir, ensure_dir=True)
        self._fallback_mode = mode
        self._fallback_target = target
        self.started_at = time.monotonic() if started_at is None else float(started_at)
        self.client_timeout = max(0.05, min(0.5, float(client_timeout)))
        self.max_request_bytes = max(256, min(DEFAULT_MAX_REQUEST_BYTES, int(max_request_bytes)))

        self._srv_sock: Optional[socket.socket] = None
        self._bound_ino: Optional[int] = None
        self._wrote_pointer = False
        self._stop_event = threading.Event()
        self._accept_thread: Optional[threading.Thread] = None
        self._client_sem = threading.Semaphore(8)
        self._clients_lock = threading.Lock()
        self._client_threads: List[threading.Thread] = []
        self._active_conns: Set[socket.socket] = set()

    def _probe_existing_socket(self) -> bool:
        """Return True if another live listener is actively accepting connections on sock_path."""
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        probe.settimeout(0.2)
        try:
            probe.connect(self.sock_path)
            return True
        except OSError:
            return False
        finally:
            try:
                probe.close()
            except OSError:
                pass

    def start(self):
        if self._accept_thread and self._accept_thread.is_alive():
            return

        parent = os.path.dirname(os.path.abspath(self.sock_path))
        if parent == secure_tmp_dir_path():
            ensure_secure_tmp_dir()
        elif parent:
            os.makedirs(parent, exist_ok=True)

        if os.path.lexists(self.sock_path):
            if self._probe_existing_socket():
                raise DaemonIPCError(
                    f"Another live daemon is already listening on IPC socket '{self.sock_path}'"
                )
            try:
                os.unlink(self.sock_path)
            except FileNotFoundError:
                pass

        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            srv.bind(self.sock_path)
            os.chmod(self.sock_path, 0o600)
            srv.listen(8)
            srv.setblocking(False)
            self._bound_ino = os.stat(self.sock_path).st_ino
        except BaseException:
            try:
                srv.close()
            except OSError:
                pass
            raise

        self._srv_sock = srv
        try:
            real_rdir = os.path.realpath(self.runtime_dir)
            real_sdir = os.path.dirname(os.path.realpath(self.sock_path))
            if real_sdir != real_rdir:
                atomic_write_text(get_sock_pointer_file(self.runtime_dir), f"{self.sock_path}\n")
                self._wrote_pointer = True
        except OSError:
            pass

        self._stop_event.clear()
        self._accept_thread = threading.Thread(
            target=self._serve_loop,
            name="lifx-daemon-ipc",
            daemon=True,
        )
        self._accept_thread.start()

    def stop(self):
        self._stop_event.set()
        stop_deadline = time.monotonic() + STOP_DEADLINE_SEC

        # Unblock any in-flight client recv() immediately so stop() finishes well inside 0.4s
        with self._clients_lock:
            conns = list(self._active_conns)
            threads = list(self._client_threads)
        for conn in conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        if self._accept_thread and self._accept_thread.is_alive():
            rem = max(0.02, stop_deadline - time.monotonic())
            self._accept_thread.join(timeout=rem)
        self._accept_thread = None

        for th in threads:
            if th.is_alive():
                rem = stop_deadline - time.monotonic()
                if rem <= 0.0:
                    break
                th.join(timeout=rem)
        with self._clients_lock:
            self._client_threads = [t for t in self._client_threads if t.is_alive()]

        if self._srv_sock is not None:
            try:
                self._srv_sock.close()
            except OSError:
                pass
            self._srv_sock = None

        # Inode-safe unlink: never unlink a replacement daemon's freshly bound socket
        if self._bound_ino is not None:
            try:
                st = os.stat(self.sock_path)
                if st.st_ino == self._bound_ino:
                    os.unlink(self.sock_path)
            except (FileNotFoundError, OSError):
                pass
            self._bound_ino = None

        if self._wrote_pointer:
            ptr = get_sock_pointer_file(self.runtime_dir)
            try:
                if os.path.exists(ptr):
                    with open(ptr, "r", encoding="utf-8") as fh:
                        cur_ptr = fh.read().strip()
                    if cur_ptr == self.sock_path:
                        os.unlink(ptr)
            except OSError:
                pass
            self._wrote_pointer = False

    def build_telemetry(self) -> Dict[str, Any]:
        try:
            snap = self.engine.get_snapshot(include_frames=False)
        except TypeError:
            snap = self.engine.get_snapshot()
        pl_name = snap.get("playlist")
        mode = "playlist" if pl_name else ("preset" if snap.get("preset") else self._fallback_mode)
        target = pl_name or snap.get("preset") or self._fallback_target
        fixtures = [
            {
                "serial": f.get("serial"),
                "label": f.get("label"),
                "role": f.get("role"),
                "ip": f.get("ip"),
                "port": f.get("port"),
                "zones_count": f.get("zones_count"),
            }
            for f in snap.get("fixtures", [])
        ]
        cue_dur = float(snap.get("cue_duration") or 0.0)
        cue_el = float(snap.get("cue_elapsed") or 0.0)
        cue_rem = max(0.0, round(cue_dur - cue_el, 2)) if pl_name else 0.0
        return {
            "pid": os.getpid(),
            "uptime_sec": round(max(0.0, time.monotonic() - self.started_at), 2),
            "mode": mode,
            "target": target,
            "preset": snap.get("preset"),
            "base": snap.get("base"),
            "variant": snap.get("variant"),
            "modifiers": snap.get("modifiers", {}),
            "paused": bool(snap.get("paused")),
            "live": bool(snap.get("live")),
            "live_connected": bool(snap.get("live_connected")),
            "connection_state": snap.get("connection_state"),
            "fps": snap.get("fps"),
            "fixtures_count": len(fixtures),
            "fixtures": fixtures,
            "packets_sent": int(snap.get("packets_sent", 0)),
            "send_errors": int(snap.get("send_errors", 0)),
            "reconnect_count": int(snap.get("reconnect_count", 0)),
            "readback_verified": int(snap.get("readback_verified", 0)),
            "xfading": bool(snap.get("xfading")),
            "xfade_progress": round(float(snap.get("xfade_progress", 1.0)), 3),
            "playlist": pl_name,
            "cue_index": int(snap.get("cue_index", 0)),
            "cue_total": int(snap.get("cue_total", 0)),
            "cue_elapsed": round(cue_el, 2),
            "cue_duration": round(cue_dur, 2),
            "cue_remaining_sec": cue_rem,
            "status_msg": snap.get("status_msg", ""),
        }

    def _serve_loop(self):
        srv = self._srv_sock
        if srv is None:
            return
        while not self._stop_event.is_set():
            try:
                readable, _, _ = select.select([srv], [], [], 0.05)
            except (OSError, ValueError):
                break
            if not readable:
                continue
            try:
                conn, _ = srv.accept()
            except OSError:
                continue

            if not self._client_sem.acquire(blocking=False):
                try:
                    # macOS inherits O_NONBLOCK from listening socket; switch to bounded blocking send
                    conn.setblocking(True)
                    conn.settimeout(0.15)
                    self._send_json(conn, {"ok": False, "error": "IPC server busy"})
                except OSError:
                    pass
                finally:
                    try:
                        conn.close()
                    except OSError:
                        pass
                continue

            th = threading.Thread(
                target=self._handle_client,
                args=(conn,),
                name="lifx-daemon-ipc-client",
                daemon=True,
            )
            with self._clients_lock:
                self._client_threads = [t for t in self._client_threads if t.is_alive()]
                self._client_threads.append(th)
            th.start()

    def _send_json(self, conn: socket.socket, payload: Dict[str, Any]):
        try:
            raw = (json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
            conn.sendall(raw)
        except (OSError, ValueError):
            pass

    def _handle_client(self, conn: socket.socket):
        with self._clients_lock:
            self._active_conns.add(conn)
        try:
            conn.setblocking(True)
            deadline = time.monotonic() + self.client_timeout
            buf = bytearray()
            too_large = False
            timed_out = False
            while not self._stop_event.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    timed_out = True
                    break
                conn.settimeout(remaining)
                try:
                    chunk = conn.recv(4096)
                except socket.timeout:
                    timed_out = True
                    break
                except OSError:
                    return
                if not chunk:
                    break
                buf.extend(chunk)
                if b"\n" in chunk:
                    break
                if len(buf) > self.max_request_bytes:
                    too_large = True
                    break

            if self._stop_event.is_set():
                return

            conn.settimeout(min(0.2, self.client_timeout))
            if too_large:
                self._send_json(conn, {"ok": False, "error": f"Request exceeds {self.max_request_bytes} bytes"})
                return
            if timed_out and not buf:
                self._send_json(conn, {"ok": False, "error": "Client request timed out"})
                return
            if timed_out and b"\n" not in buf:
                self._send_json(conn, {"ok": False, "error": "Incomplete JSON-line request timed out"})
                return

            line = bytes(buf).split(b"\n", 1)[0].strip()
            if not line:
                self._send_json(conn, {"ok": False, "error": "Empty IPC request"})
                return

            try:
                req = json.loads(line.decode("utf-8"), parse_constant=reject_non_finite_json)
            except (UnicodeDecodeError, ValueError) as exc:
                self._send_json(conn, {"ok": False, "error": f"Malformed JSON request: {exc}"})
                return

            if not isinstance(req, dict):
                self._send_json(conn, {"ok": False, "error": "IPC request must be a JSON object"})
                return

            resp = self._dispatch(req)
            self._send_json(conn, resp)
        finally:
            with self._clients_lock:
                self._active_conns.discard(conn)
            try:
                conn.close()
            except OSError:
                pass
            self._client_sem.release()

    def _dispatch(self, req: Dict[str, Any]) -> Dict[str, Any]:
        cmd = str(req.get("cmd") or "").strip().lower()
        try:
            if cmd in ("status", "ping"):
                return {"ok": True, "message": "ok", "telemetry": self.build_telemetry()}

            if cmd == "preset":
                pname = req.get("preset")
                if not isinstance(pname, str) or not pname.strip():
                    return {"ok": False, "error": "Missing required 'preset' name"}
                variant = req.get("variant")
                if variant is not None and not isinstance(variant, str):
                    return {"ok": False, "error": "'variant' must be a string or null"}
                trans = require_finite_nonneg("transition_sec", req.get("transition_sec", 3.5))
                mods_raw = req.get("modifiers")
                mods_spec = None
                if mods_raw is not None:
                    if not isinstance(mods_raw, dict):
                        return {"ok": False, "error": "'modifiers' must be a JSON object"}
                    unknown_m = sorted(set(mods_raw.keys()) - VALID_MODIFIER_KEYS)
                    if unknown_m:
                        return {"ok": False, "error": f"Unknown modifier field(s): {', '.join(unknown_m)}"}
                    # Merge partial modifiers onto resolved custom preset defaults instead of clobbering
                    _, _, base_mods, _ = resolve_preset(pname.strip(), variant_override=variant, emit_stderr=False)
                    merged = base_mods.to_dict()
                    merged.update(mods_raw)
                    mods_spec = ModifierSpec.from_dict(merged)
                self.engine.load_preset(
                    pname.strip(),
                    variant=variant,
                    modifiers=mods_spec,
                    transition_sec=min(30.0, trans),
                )
                return {
                    "ok": True,
                    "message": f"Switched to preset '{pname.strip()}'",
                    "telemetry": self.build_telemetry(),
                }

            if cmd == "playlist":
                pl_name = req.get("playlist")
                if not isinstance(pl_name, str) or not pl_name.strip():
                    return {"ok": False, "error": "Missing required 'playlist' name"}
                loop_override = req.get("loop")
                if loop_override is not None and not isinstance(loop_override, bool):
                    return {"ok": False, "error": "'loop' must be a boolean true/false"}
                self.engine.start_playlist(pl_name.strip(), loop_override=loop_override)
                return {
                    "ok": True,
                    "message": f"Started playlist '{pl_name.strip()}'",
                    "telemetry": self.build_telemetry(),
                }

            if cmd == "next_cue":
                snap = self.engine.get_snapshot(include_frames=False)
                if not snap.get("playlist"):
                    return {"ok": False, "error": "No active playlist running"}
                self.engine.next_cue()
                return {"ok": True, "message": "Advanced to next cue", "telemetry": self.build_telemetry()}

            if cmd == "prev_cue":
                snap = self.engine.get_snapshot(include_frames=False)
                if not snap.get("playlist"):
                    return {"ok": False, "error": "No active playlist running"}
                self.engine.prev_cue()
                return {"ok": True, "message": "Rewound to previous cue", "telemetry": self.build_telemetry()}

            if cmd == "pause":
                self.engine.set_paused(True)
                return {"ok": True, "message": "Paused daemon rendering", "telemetry": self.build_telemetry()}

            if cmd == "resume":
                self.engine.set_paused(False)
                return {"ok": True, "message": "Resumed daemon rendering", "telemetry": self.build_telemetry()}

            if cmd == "toggle_pause":
                paused = self.engine.toggle_pause()
                return {
                    "ok": True,
                    "message": "Paused daemon rendering" if paused else "Resumed daemon rendering",
                    "telemetry": self.build_telemetry(),
                }

            if cmd == "modifiers":
                mods = req.get("modifiers")
                if not isinstance(mods, dict) or not mods:
                    return {"ok": False, "error": "Missing non-empty 'modifiers' object"}
                unknown = sorted(set(mods.keys()) - VALID_MODIFIER_KEYS)
                if unknown:
                    return {"ok": False, "error": f"Unknown modifier field(s): {', '.join(unknown)}"}
                self.engine.update_modifiers(**mods)
                return {"ok": True, "message": "Updated live modifiers", "telemetry": self.build_telemetry()}

            if cmd == "reset_modifiers":
                self.engine.reset_modifiers()
                return {"ok": True, "message": "Reset live modifiers to defaults", "telemetry": self.build_telemetry()}

            if cmd == "cycle_variant":
                trans = require_finite_nonneg("transition_sec", req.get("transition_sec", 2.5))
                nxt = self.engine.cycle_variant(transition_sec=min(30.0, trans))
                if not nxt:
                    return {"ok": False, "error": "Active preset has no sub-variants"}
                return {
                    "ok": True,
                    "message": f"Switched variant to '{nxt}'",
                    "telemetry": self.build_telemetry(),
                }

            return {"ok": False, "error": f"Unknown daemon IPC command '{cmd}'"}
        except (ValueError, TypeError, ConfigLoadError) as exc:
            return {"ok": False, "error": str(exc)}
        except Exception as exc:
            return {"ok": False, "error": f"Daemon IPC error: {exc}"}


def send_daemon_command(
    command: Dict[str, Any],
    sock_path: Optional[str] = None,
    runtime_dir: Optional[str] = None,
    timeout: float = 0.8,
) -> Dict[str, Any]:
    """Send one JSON-line command to the running local studio daemon and return its response."""
    target_sock = _resolve_client_socket_path(sock_path=sock_path, runtime_dir=runtime_dir)
    if not os.path.exists(target_sock):
        raise DaemonIPCError(f"No running studio daemon IPC socket found at '{target_sock}'")

    deadline = time.monotonic() + max(0.05, float(timeout))
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        client.settimeout(max(0.05, deadline - time.monotonic()))
        try:
            client.connect(target_sock)
        except OSError as exc:
            raise DaemonIPCError(f"Cannot connect to studio daemon at '{target_sock}': {exc}") from exc

        payload = (json.dumps(command, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
        client.sendall(payload)

        chunks = bytearray()
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0.0:
                raise DaemonIPCError("Timed out waiting for daemon IPC response")
            client.settimeout(rem)
            part = client.recv(8192)
            if not part:
                break
            chunks.extend(part)
            if b"\n" in part:
                break
            if len(chunks) > DEFAULT_MAX_REQUEST_BYTES * 2:
                break
    except DaemonIPCError:
        raise
    except OSError as exc:
        raise DaemonIPCError(f"Daemon IPC I/O failed: {exc}") from exc
    finally:
        try:
            client.close()
        except OSError:
            pass

    raw_line = bytes(chunks).split(b"\n", 1)[0].strip()
    if not raw_line:
        raise DaemonIPCError("Empty response from studio daemon")
    try:
        resp = json.loads(raw_line.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise DaemonIPCError(f"Invalid JSON response from studio daemon: {exc}") from exc
    if not isinstance(resp, dict):
        raise DaemonIPCError("Malformed daemon IPC response")
    return resp


def query_daemon_telemetry(
    sock_path: Optional[str] = None,
    runtime_dir: Optional[str] = None,
    timeout: float = 0.5,
) -> Optional[Dict[str, Any]]:
    """Query live daemon telemetry over Unix IPC, returning None if daemon is unreachable."""
    try:
        resp = send_daemon_command(
            {"cmd": "status"},
            sock_path=sock_path,
            runtime_dir=runtime_dir,
            timeout=timeout,
        )
    except DaemonIPCError:
        return None
    if resp.get("ok") and isinstance(resp.get("telemetry"), dict):
        return resp["telemetry"]
    return None
