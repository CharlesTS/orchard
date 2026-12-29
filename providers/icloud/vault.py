"""One current-user Windows DPAPI envelope shared by the two iCloud providers."""

from collections.abc import Iterator
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import re
import time


APP_PASSWORD = re.compile(r"[a-zA-Z0-9]{4}(?:-[a-zA-Z0-9]{4}){3}")
_LIMIT = 4 * 1024 * 1024
_FORMAT = "orchard.icloud.v1"


class VaultError(Exception):
    """No credential material or original exception text crosses the pipe."""


class IdentityMismatch(VaultError):
    """Saved credentials must never cross account or region boundaries."""


class _Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.c_void_p)]


def _dpapi(data: bytes, *, decrypt: bool) -> bytes:
    """Win32 dpapi.h. Only current-user protection, no prompt or description."""
    if os.name != "nt" or not 0 < len(data) <= _LIMIT:
        raise VaultError
    system32 = 0x00000800  # LOAD_LIBRARY_SEARCH_SYSTEM32
    crypt = ctypes.WinDLL("crypt32.dll", winmode=system32)
    local_free = ctypes.WinDLL("kernel32.dll", winmode=system32).LocalFree
    local_free.argtypes = [ctypes.c_void_p]
    local_free.restype = ctypes.c_void_p
    call = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    # The second argument is LPWSTR* on read, LPCWSTR on write. Both receive NULL.
    call.argtypes = [
        ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob),
        ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob),
    ]
    call.restype = wintypes.BOOL
    buffer = ctypes.create_string_buffer(data)
    source = _Blob(len(data), ctypes.addressof(buffer))
    target = _Blob()
    ui_forbidden = 1  # CRYPTPROTECT_UI_FORBIDDEN
    try:
        if not call(ctypes.byref(source), None, None, None, None,
                    ui_forbidden, ctypes.byref(target)):
            raise VaultError
        if not target.data or not 0 < target.size <= _LIMIT:
            raise VaultError
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.memset(buffer, 0, len(data))
        if target.data:
            ctypes.memset(target.data, 0, target.size)
            local_free(target.data)


@contextmanager
def _locked_path() -> Iterator[Path]:
    """Serialize credentials, snapshots and logout. Never hold across remote I/O."""
    try:
        if os.name != "nt":
            raise VaultError
        import msvcrt

        base = Path(os.environ["LOCALAPPDATA"])
        if not base.is_absolute():
            raise VaultError
        folder = base / "Orchard"
        folder.mkdir(exist_ok=True)
        if folder.is_symlink() or folder.is_junction():
            raise VaultError
        path = folder / "icloud.dpapi"
        lock = path.with_suffix(".lock")
        if lock.is_symlink() or path.is_symlink():
            raise VaultError
        # A handle-scoped lock is released even when the helper is terminated.
        # Both services can finish a refresh at once. Give a concurrent local
        # transaction a short chance to finish, without retrying any operation.
        deadline = time.monotonic() + 0.6
        while True:
            fd = None
            try:
                fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_TEMPORARY)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if fd is not None:
                    os.close(fd)
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.02)
        try:
            # A killed writer can only have left encrypted staging data.
            path.with_suffix(".tmp").unlink(missing_ok=True)
            yield path
        finally:
            os.close(fd)
    except (OSError, KeyError, ValueError, TypeError, OverflowError, RecursionError):
        raise VaultError from None


def _identity(account: str, china: bool) -> str:
    if (not isinstance(china, bool) or not isinstance(account, str)
            or not 0 < len(account.strip()) <= 512 or not account.isprintable()):
        raise VaultError
    return account.strip()


def _read(path: Path) -> dict:
    try:
        with path.open("rb") as stream:
            encrypted = stream.read(_LIMIT + 1)
    except FileNotFoundError:
        return {"format": _FORMAT, "account": "", "china": False, "password": "", "session": {}}
    value = json.loads(_dpapi(encrypted, decrypt=True))
    if (not isinstance(value, dict) or value.get("format") != _FORMAT
            or not isinstance(value.get("session"), dict)
            or not isinstance(value.get("password"), str)
            or (value["password"] and not APP_PASSWORD.fullmatch(value["password"]))):
        raise VaultError
    _identity(value["account"], value["china"])
    return value


def _bound(path: Path, account: str, china: bool) -> dict:
    account = _identity(account, china)
    state = _read(path)
    if not state["account"]:
        state.update(account=account, china=china)
    elif state["account"].lower() != account.lower() or state["china"] != china:
        raise IdentityMismatch
    return state


def _write(path: Path, state: dict) -> None:
    raw = json.dumps(state, ensure_ascii=False, allow_nan=False).encode("utf-8")
    sealed = _dpapi(raw, decrypt=False)
    staging = path.with_suffix(".tmp")
    try:
        with staging.open("xb") as stream:
            stream.write(sealed)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staging, path)
    finally:
        staging.unlink(missing_ok=True)


def load_session(account: str, china: bool) -> dict:
    with _locked_path() as path:
        return _bound(path, account, china)["session"]


def save_session(account: str, china: bool, payload: dict) -> None:
    """Accept the serialized session only, never the full login request."""
    if not isinstance(payload, dict) or {"password", "code", "_password_raw"} & payload.keys():
        raise VaultError
    with _locked_path() as path:
        state = _bound(path, account, china)
        state["session"] = payload
        _write(path, state)


def rotate_session(account: str, china: bool, previous: dict, payload: dict) -> bool:
    """Compare and swap under the same lock as logout and CalDAV writes.

    A refresh may update its own session but never re-create one after sign-out
    or replace a newer login from another process.
    """
    if (not isinstance(payload, dict) or set(payload) != {"version", "data", "cookies"}
            or not isinstance(payload["data"], dict)
            or set(payload["data"]) - {"client_id", "session_token", "account_country", "trust_token"}
            or not isinstance(payload["cookies"], list)):
        raise VaultError
    with _locked_path() as path:
        state = _bound(path, account, china)
        if not previous or state["session"] != previous:
            return False
        if payload != previous:
            state["session"] = payload
            _write(path, state)
        return True


def command(request: dict) -> dict:
    """Private bridge commands. Only the parent receives the app-specific password."""
    try:
        with _locked_path() as path:
            if request == {"vault": "load"}:
                state = _read(path)
                return {
                    "status": "vault", "account": state["account"], "china": state["china"],
                    "password": state["password"], "reminder": bool(state["session"]),
                }
            if request == {"vault": "clear"}:
                import cache
                cache.clear(path.parent)
                path.unlink(missing_ok=True)
            elif (isinstance(request, dict) and request.get("vault") == "save"
                  and request.keys() == {"vault", "account", "china", "password"}
                  and isinstance(request["password"], str)
                  and APP_PASSWORD.fullmatch(request["password"])):
                state = _bound(path, request["account"], request["china"])
                state["password"] = request["password"]
                _write(path, state)
            else:
                raise VaultError
            return {"status": "saved"}
    except VaultError:
        return {"status": "error", "error": "vault"}
