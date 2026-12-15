"""
Zero-dependency shared runtime I/O, strict validation, and path helpers (L0).

Provides atomic file writes, strict finite-number/JSON validators, runtime/config
directory resolution, per-UID 0700 /tmp directory enforcement, and macOS-safe
AF_UNIX socket + UDP 56700 mutex path resolution. Has zero imports from cli/ or
effects/ so every layer above can depend on it acyclically.
"""

import errno
import fcntl
import hashlib
import json
import math
import os
import stat
import tempfile
import time
from typing import Optional

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RUNTIME_DIR = os.path.join(ROOT_DIR, ".runtime")
CONFIG_DIR = os.path.join(ROOT_DIR, "config")
MAX_UNIX_SOCK_BYTES = 98


# ---------------------------------------------------------------------------
# Strict Numeric & JSON Validators
# ---------------------------------------------------------------------------


def reject_non_finite_json(token: str):
    """parse_constant hook for json.loads rejecting NaN / Infinity / -Infinity."""
    raise ValueError(f"Non-standard JSON constant {token!r} is not allowed")


def require_finite_float(name: str, value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"'{name}' must be a finite number (got {type(value).__name__}: {value!r})")
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"'{name}' must be a finite number (got {value!r})")
    return fval


def require_finite_nonneg(name: str, value) -> float:
    fval = require_finite_float(name, value)
    if fval < 0.0:
        raise ValueError(f"'{name}' must be a finite number >= 0 (got {value!r})")
    return fval


def require_bool(name: str, value) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"'{name}' must be a boolean true/false (got {type(value).__name__}: {value!r})")
    return value


# ---------------------------------------------------------------------------
# Atomic File Writers
# ---------------------------------------------------------------------------


def atomic_write_bytes(path: str, payload: bytes):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".bin", dir=parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def atomic_write_text(path: str, text: str):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".txt", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def atomic_write_json(path: str, payload: dict):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, allow_nan=False)
            fh.write("\n")
        os.replace(tmp_path, path)
    except BaseException:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


# ---------------------------------------------------------------------------
# Runtime Paths, Isolation & Per-UID 0700 /tmp Enforcement
# ---------------------------------------------------------------------------


def is_loopback_only() -> bool:
    """Return True when loopback-only test mode is active in the environment."""
    return os.environ.get("LIFX_LOOPBACK_ONLY", "").strip().lower() in ("1", "true", "yes", "on")


def get_runtime_dir(runtime_dir: Optional[str] = None) -> str:
    """Resolve active runtime dir: explicit arg -> LIFX_RUNTIME_DIR -> repo .runtime/."""
    if runtime_dir:
        return os.path.abspath(runtime_dir)
    env_dir = os.environ.get("LIFX_RUNTIME_DIR", "").strip()
    if env_dir:
        return os.path.abspath(env_dir)
    return RUNTIME_DIR


def is_isolated_runtime(runtime_dir: Optional[str] = None) -> bool:
    """Return True when runtime_dir differs from the default repository .runtime/ path."""
    resolved = os.path.realpath(get_runtime_dir(runtime_dir))
    default_real = os.path.realpath(RUNTIME_DIR)
    return resolved != default_real


def resolve_isolated_flag(runtime_dir: Optional[str] = None, isolated: Optional[bool] = None) -> bool:
    """Resolve test-isolation scope without breaking real-LAN LIFX_RUNTIME_DIR operators."""
    if isolated is not None:
        return bool(isolated)
    return is_loopback_only() and is_isolated_runtime(runtime_dir)


def get_pid_file(runtime_dir: Optional[str] = None) -> str:
    return os.path.join(get_runtime_dir(runtime_dir), "studio.pid")


def get_state_file(runtime_dir: Optional[str] = None) -> str:
    return os.path.join(get_runtime_dir(runtime_dir), "studio.state.json")


def get_log_file(runtime_dir: Optional[str] = None) -> str:
    return os.path.join(get_runtime_dir(runtime_dir), "studio.log")


def get_live_owners_dir(runtime_dir: Optional[str] = None) -> str:
    return os.path.join(get_runtime_dir(runtime_dir), "live_owners")


def get_sock_pointer_file(runtime_dir: Optional[str] = None) -> str:
    return os.path.join(get_runtime_dir(runtime_dir), "studio.sock.path")


def secure_tmp_dir_path() -> str:
    """Canonical per-UID private /tmp directory path for long sockets and LAN mutex."""
    return f"/tmp/lifx-studio-{os.getuid()}"


def verify_secure_tmp_dir(path: Optional[str] = None) -> str:
    """Verify an existing per-UID /tmp directory is a real directory owned by us with 0700."""
    target = path or secure_tmp_dir_path()
    st = os.lstat(target)
    if not stat.S_ISDIR(st.st_mode):
        raise PermissionError(f"Unsafe runtime path '{target}': expected directory, not symlink/file")
    if st.st_uid != os.getuid():
        raise PermissionError(f"Unsafe runtime directory '{target}': owned by UID {st.st_uid}, expected {os.getuid()}")
    if (st.st_mode & 0o777) != 0o700:
        os.chmod(target, 0o700)
        st = os.lstat(target)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or (st.st_mode & 0o777) != 0o700:
            raise PermissionError(f"Unable to enforce 0700 permissions on '{target}'")
    return target


def ensure_secure_tmp_dir() -> str:
    """Create (if absent) and lstat-verify a 0700 per-UID directory under /tmp."""
    target = secure_tmp_dir_path()
    try:
        os.mkdir(target, 0o700)
    except FileExistsError:
        pass
    return verify_secure_tmp_dir(target)


def resolve_ipc_socket_path(runtime_dir: Optional[str] = None, ensure_dir: bool = False) -> str:
    """Return a deterministic macOS-safe (<= 98 byte) AF_UNIX socket path."""
    if runtime_dir is None:
        env_sock = os.environ.get("LIFX_DAEMON_SOCK", "").strip()
        if env_sock:
            return env_sock
    rdir = get_runtime_dir(runtime_dir)
    real_dir = os.path.realpath(rdir)
    candidate = os.path.join(real_dir, "studio.sock")
    if len(candidate.encode("utf-8")) <= MAX_UNIX_SOCK_BYTES:
        return candidate
    digest = hashlib.sha256(real_dir.encode("utf-8")).hexdigest()[:16]
    tmp_dir = ensure_secure_tmp_dir() if ensure_dir else secure_tmp_dir_path()
    if not ensure_dir and os.path.lexists(tmp_dir):
        verify_secure_tmp_dir(tmp_dir)
    return os.path.join(tmp_dir, f"{digest}.sock")


def get_udp_mutex_path(
    runtime_dir: Optional[str] = None,
    isolated: Optional[bool] = None,
    ensure_dir: bool = False,
) -> Optional[str]:
    """Resolve the cross-process UDP 56700 mutex lock path.

    Three-mode policy:
      1. Real LAN (not loopback_only and isolated is not True):
         host-wide 0700 /tmp/lifx-studio-<uid>/udp56700.lock (even across custom runtime dirs).
      2. Explicitly isolated test runtime (isolated is True, or loopback_only with custom runtime dir):
         <runtime_dir>/udp56700.lock (never touches host LAN mutex).
      3. Default-dir loopback (loopback_only with default .runtime/ and isolated is not True):
         None (skip mutex so concurrent loopback unit tests never contend with each other or host LAN).
    """
    loopback = is_loopback_only()
    if not loopback and isolated is not True:
        tmp_dir = ensure_secure_tmp_dir() if ensure_dir else secure_tmp_dir_path()
        return os.path.join(tmp_dir, "udp56700.lock")
    if isolated is True or is_isolated_runtime(runtime_dir):
        rdir = get_runtime_dir(runtime_dir)
        if ensure_dir:
            os.makedirs(rdir, exist_ok=True)
        return os.path.join(rdir, "udp56700.lock")
    return None


class LiveOwnershipError(RuntimeError):
    """Raised when another process already holds the exclusive live UDP 56700 mutex."""


class UdpMutexLock:
    """Non-blocking flock(LOCK_EX|LOCK_NB) cross-process mutex for live UDP 56700 ownership."""

    def __init__(
        self,
        kind: str = "fx-script",
        runtime_dir: Optional[str] = None,
        isolated: Optional[bool] = None,
    ):
        self.kind = kind
        self.runtime_dir = runtime_dir
        self.isolated = isolated
        self._fd: Optional[int] = None
        self._path: Optional[str] = None

    @property
    def locked(self) -> bool:
        return self._fd is not None

    def acquire(self) -> bool:
        if self._fd is not None:
            return True
        path = get_udp_mutex_path(runtime_dir=self.runtime_dir, isolated=self.isolated, ensure_dir=True)
        if path is None:
            return False
        parent = os.path.dirname(os.path.abspath(path))
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            holder_desc = ""
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    raw = os.read(fd, 512).decode("utf-8", errors="replace").strip()
                    if raw:
                        info = json.loads(raw)
                        hpid = info.get("pid")
                        hkind = info.get("kind") or "streamer"
                        if hpid:
                            holder_desc = f" by PID {hpid} ({hkind})"
                except Exception:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
            if exc.errno in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                raise LiveOwnershipError(
                    f"Live UDP 56700 is already owned{holder_desc}. "
                    "Pass --takeover or run 'lifx-studio deploy stop' first."
                ) from exc
            raise

        payload = (
            json.dumps(
                {
                    "pid": os.getpid(),
                    "kind": self.kind,
                    "updated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                },
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, payload)
            os.ftruncate(fd, len(payload))
        except OSError:
            pass
        self._fd = fd
        self._path = path
        return True

    def release(self):
        fd = self._fd
        self._fd = None
        if fd is not None:
            try:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            finally:
                try:
                    os.close(fd)
                except OSError:
                    pass

    def __enter__(self) -> "UdpMutexLock":
        self.acquire()
        return self

    def __exit__(self, _exc_type, _exc, _tb):
        self.release()

