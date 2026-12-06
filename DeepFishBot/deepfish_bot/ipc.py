"""Authenticated, local-only file IPC with the DeepFish AutoHotkey macro.

The macro and bot run as the same Windows user.  Requests are small ASCII-only
files written atomically into a per-user temp directory.  The macro answers
with an atomic UTF-8 JSON file.  No TCP/HTTP listener is opened, so there is
nothing to expose to the network.

A random token is created by the bot with O_EXCL and read by the macro.  Every
request must carry it.  The file tree is restricted to the current Windows
user with icacls when available.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import subprocess
import sys
from pathlib import Path
from typing import Any


class IPCError(RuntimeError):
    """A local IPC request failed or timed out."""


_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,80}$")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9._\-]{16,256}$")
_SAFE_ACTION_RE = re.compile(r"^[a-z_]{3,32}$")
_ALLOWED_ACTIONS = {
    "status",
    "screenshot",
    "start",
    "resume",
    "pause",
    "stop",
    "inventory_toggle",
    "failsafe_v2",
    "performance_warning",
    "sentry_set",
    "securemacro_set",
}
_ALLOWED_ARGUMENTS = {
    "screenshot": {"ocr", "desktop"},
    "failsafe_v2": {"reason", "count"},
    "performance_warning": {
        "severity",
        "private_bytes",
        "working_set_bytes",
    },
    "sentry_set": {"enabled"},
    "securemacro_set": {"enabled"},
}


class DeepFishIPC:
    def __init__(self, root: Path, logger: logging.Logger) -> None:
        self.root = Path(root)
        self.requests_dir = self.root / "requests"
        self.responses_dir = self.root / "responses"
        self.shots_dir = self.root / "shots"
        self.events_dir = self.root / "failsafe_events"
        self.token_file = self.root / "ipc.token"
        self.logger = logger
        self._token: str | None = None
        self._prepared = False

    # ------------------------------------------------------------------
    # Setup and security
    # ------------------------------------------------------------------
    def prepare(self) -> None:
        self._ensure_runtime_paths()
        self._secure_acl()
        self._cleanup_stale()
        self._prepared = True

    def _ensure_runtime_paths(self) -> None:
        missing_paths = [
            path
            for path in (
                self.root,
                self.requests_dir,
                self.responses_dir,
                self.shots_dir,
                self.events_dir,
            )
            if not path.is_dir()
        ]
        token_missing = not self.token_file.is_file()
        self._ensure_dir(self.root)
        self._ensure_dir(self.requests_dir)
        self._ensure_dir(self.responses_dir)
        self._ensure_dir(self.shots_dir)
        self._ensure_dir(self.events_dir)
        self._token = self._load_or_create_token()
        if missing_paths or token_missing:
            self._secure_acl()
        self._prepared = True

    async def prepare_async(self) -> None:
        await asyncio.to_thread(self.prepare)

    def _ensure_dir(self, path: Path) -> None:
        try:
            path.mkdir(parents=True, exist_ok=True)
            if not path.is_dir():
                raise IPCError(f"IPC path is not a directory: {path}")
            if os.name != "nt":
                try:
                    os.chmod(path, 0o700)
                except OSError:
                    pass
        except OSError as exc:
            raise IPCError(f"Could not create IPC directory {path}: {exc}") from exc

    def _load_or_create_token(self) -> str:
        if self.token_file.exists():
            try:
                token = self.token_file.read_text(encoding="utf-8-sig").strip()
                if _TOKEN_RE.fullmatch(token):
                    return token
                self.logger.warning("IPC token file exists but is invalid; replacing it.")
            except OSError as exc:
                self.logger.warning("Could not read IPC token file: %s", exc)

        token = secrets.token_hex(32)
        try:
            fd = os.open(
                str(self.token_file),
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        except FileExistsError:
            # Another bot process won the race.  Use its token.
            existing = self.token_file.read_text(encoding="utf-8-sig").strip()
            if _TOKEN_RE.fullmatch(existing):
                return existing
            # A damaged existing file is replaced atomically below.
            tmp = self.token_file.with_suffix(".tmp")
            tmp.write_text(token, encoding="utf-8", newline="\n")
            os.replace(tmp, self.token_file)
            return token
        except OSError as exc:
            raise IPCError(f"Could not create IPC token file: {exc}") from exc

        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                # No trailing newline: the AutoHotkey reader compares the file
                # contents to the request token byte-for-byte.
                handle.write(token)
        except OSError as exc:
            raise IPCError(f"Could not write IPC token file: {exc}") from exc
        return token

    def _secure_acl(self) -> None:
        if os.name != "nt":
            return
        user = os.environ.get("USERNAME", "").strip()
        if not user:
            return
        icacls = self._which("icacls.exe") or self._which("icacls")
        if not icacls:
            self.logger.warning("icacls not found; IPC directory ACL was not tightened.")
            return

        targets: list[tuple[Path, str]] = [
            (self.root, f"{user}:(OI)(CI)F"),
            (self.token_file, f"{user}:F"),
        ]
        for path, grant in targets:
            if not path.exists():
                continue
            try:
                completed = subprocess.run(
                    [icacls, str(path), "/inheritance:r", "/grant:r", grant],
                    capture_output=True,
                    text=True,
                    timeout=8,
                    check=False,
                )
                if completed.returncode != 0:
                    self.logger.warning(
                        "icacls returned %s for %s: %s",
                        completed.returncode,
                        path,
                        (completed.stderr or completed.stdout or "").strip(),
                    )
            except (OSError, subprocess.SubprocessError) as exc:
                self.logger.warning("Could not tighten ACL for %s: %s", path, exc)

    @staticmethod
    def _which(name: str) -> str | None:
        import shutil

        return shutil.which(name)

    def _cleanup_stale(self) -> None:
        # Requests/responses are short-lived.  Shots are allowed to survive a
        # little longer in case a Discord upload is slow, but not forever.
        self._cleanup_dir(self.requests_dir, max_age_seconds=600)
        self._cleanup_dir(self.responses_dir, max_age_seconds=600)
        self._cleanup_dir(self.shots_dir, max_age_seconds=3600)

    def _cleanup_dir(self, directory: Path, max_age_seconds: int) -> None:
        import time

        cutoff = time.time() - max_age_seconds
        try:
            for entry in directory.iterdir():
                if not entry.is_file():
                    continue
                try:
                    if entry.stat().st_mtime < cutoff:
                        entry.unlink(missing_ok=True)
                except OSError:
                    continue
        except OSError:
            return

    @property
    def token(self) -> str:
        if not self._prepared:
            self.prepare()
        if not self._token:
            raise IPCError("IPC token is not initialized.")
        return self._token

    # ------------------------------------------------------------------
    # Request/response
    # ------------------------------------------------------------------
    async def request(
        self,
        action: str,
        *,
        timeout: float,
        extra: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not _SAFE_ACTION_RE.fullmatch(action) or action not in _ALLOWED_ACTIONS:
            raise IPCError(f"Invalid IPC action: {action!r}")
        await asyncio.to_thread(self._ensure_runtime_paths)
        token = self.token
        request_id = secrets.token_hex(16)
        if not _ID_RE.fullmatch(request_id):
            raise IPCError("Generated an invalid IPC request id.")

        lines = [
            f"id={request_id}",
            f"action={action}",
            f"token={token}",
        ]
        allowed_arguments = _ALLOWED_ARGUMENTS.get(action, set())
        for key, value in (extra or {}).items():
            if (
                not _SAFE_ACTION_RE.fullmatch(str(key))
                or key not in allowed_arguments
            ):
                raise IPCError(f"Invalid IPC argument name: {key!r}")
            text = str(value)
            if "\n" in text or "\r" in text or "=" in text:
                raise IPCError(f"Invalid IPC argument value for {key!r}.")
            lines.append(f"{key}={text}")

        payload = "\n".join(lines) + "\n"
        request_path = self.requests_dir / f"{request_id}.req"
        tmp_path = self.requests_dir / f".{request_id}.tmp"
        response_path = self.responses_dir / f"{request_id}.json"

        try:
            with tmp_path.open("w", encoding="ascii", newline="\n") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, request_path)
        except OSError as exc:
            tmp_path.unlink(missing_ok=True)
            raise IPCError(f"Could not write IPC request: {exc}") from exc

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        try:
            while loop.time() < deadline:
                if response_path.exists():
                    try:
                        raw = response_path.read_text(encoding="utf-8-sig")
                        data = json.loads(raw)
                    except (OSError, json.JSONDecodeError) as exc:
                        raise IPCError(f"Invalid IPC response: {exc}") from exc
                    if not isinstance(data, dict):
                        raise IPCError("IPC response was not a JSON object.")
                    if data.get("id") != request_id:
                        raise IPCError("IPC response id did not match the request.")
                    if data.get("action") not in (None, action):
                        raise IPCError("IPC response action did not match the request.")
                    if not isinstance(data.get("ok"), bool):
                        raise IPCError("IPC response did not contain a boolean ok field.")
                    return data
                await asyncio.sleep(0.05)
            raise IPCError(
                f"Timed out after {timeout:g}s waiting for the DeepFish macro."
            )
        finally:
            request_path.unlink(missing_ok=True)
            tmp_path.unlink(missing_ok=True)
            response_path.unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # Helpers used by the controller and tests
    # ------------------------------------------------------------------
    @property
    def prepared(self) -> bool:
        return self._prepared

    def _debug_paths(self) -> dict[str, str]:
        return {
            "root": str(self.root),
            "requests": str(self.requests_dir),
            "responses": str(self.responses_dir),
            "shots": str(self.shots_dir),
            "events": str(self.events_dir),
            "token_file": str(self.token_file),
        }
