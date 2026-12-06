"""High-level control of the existing DeepFish AutoHotkey process.

Only the configured macro script is ever launched.  The bot never kills
AutoHotkey or Roblox, and /deepfish macroend stops the fishing session rather than
terminating the macro process.
"""

from __future__ import annotations

import asyncio
import configparser
import json
import logging
import os
import shutil
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psutil

from .config import AppConfig
from .ipc import DeepFishIPC, IPCError
from .monitoring import read_roblox_memory
from .sentry_state import SentryActionResult, SentryState, SentryStateStore


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _int_or_none(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.replace(",", "").strip())
        except ValueError:
            return None
    return None


def _bool_or_none(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return None


def _str_or_none(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


@dataclass(frozen=True)
class MacroProcess:
    pid: int
    name: str
    exe: str | None
    cmdline: tuple[str, ...]
    create_time: float | None


@dataclass(frozen=True)
class MacroStatus:
    process_running: bool
    pid: int | None
    responding: bool
    macro_running: bool | None
    roblox_running: bool
    coins: str | None
    level: str | None
    fish_caught: int | None
    playtime: str | None
    playtime_seconds: int | None
    last_session_catches: int | None
    last_session_playtime: str | None
    last_session_playtime_seconds: int | None
    stats_age_seconds: int | None
    last_error: str | None
    last_stop_at: str | None
    session_started_at: str | None
    profile: str | None
    version: str | None
    script_path: str | None
    read_this_accepted: bool | None
    timestamp: datetime
    source: str
    session_state: str | None = None
    macro_uptime_seconds: int | None = None
    ipc_root: str | None = None
    sentry_mode: bool | None = None
    secure_macro: bool | None = None

    @classmethod
    def from_ipc(
        cls,
        data: dict[str, Any],
        process: MacroProcess | None,
        fallback_roblox: bool,
    ) -> "MacroStatus":
        coins = _str_or_none(data.get("coins"))
        if coins and coins.lower() == "unavailable":
            coins = None
        level = _str_or_none(data.get("level"))
        if level and level.lower() == "unavailable":
            level = None
        stats_age = _int_or_none(data.get("stats_age_seconds"))
        if stats_age is not None and stats_age < 0:
            stats_age = None
        roblox = _bool_or_none(data.get("roblox_running"))
        if roblox is None:
            roblox = fallback_roblox
        pid = _int_or_none(data.get("pid"))
        if pid is None and process is not None:
            pid = process.pid
        session_state = _str_or_none(data.get("session_state"))
        if session_state not in {"running", "paused", "stopped"}:
            session_state = "running" if _bool_or_none(data.get("macro_running")) else "stopped"
        macro_uptime = _int_or_none(data.get("macro_uptime_seconds"))
        if macro_uptime is None and process is not None and process.create_time is not None:
            macro_uptime = max(0, int(_utcnow().timestamp() - process.create_time))
        return cls(
            process_running=True,
            pid=pid,
            responding=True,
            macro_running=_bool_or_none(data.get("macro_running")),
            roblox_running=roblox,
            coins=coins,
            level=level,
            fish_caught=_int_or_none(data.get("fish_caught")),
            playtime=_str_or_none(data.get("playtime")),
            playtime_seconds=_int_or_none(data.get("playtime_seconds")),
            last_session_catches=_int_or_none(data.get("last_session_catches")),
            last_session_playtime=_str_or_none(data.get("last_session_playtime")),
            last_session_playtime_seconds=_int_or_none(
                data.get("last_session_playtime_seconds")
            ),
            stats_age_seconds=stats_age,
            last_error=_str_or_none(data.get("last_error")),
            last_stop_at=_str_or_none(data.get("last_stop_at")),
            session_started_at=_str_or_none(data.get("session_started_at")),
            profile=_str_or_none(data.get("profile")),
            version=_str_or_none(data.get("version")),
            script_path=_str_or_none(data.get("script_path")),
            read_this_accepted=_bool_or_none(data.get("read_this_accepted")),
            timestamp=_parse_timestamp(data.get("timestamp")) or _utcnow(),
            source="ipc",
            session_state=session_state,
            macro_uptime_seconds=macro_uptime,
            ipc_root=_str_or_none(data.get("ipc_root")),
            sentry_mode=_bool_or_none(data.get("sentry_mode")),
            secure_macro=_bool_or_none(data.get("secure_macro")),
        )

    @classmethod
    def not_running(cls, roblox_running: bool) -> "MacroStatus":
        return cls(
            process_running=False,
            pid=None,
            responding=False,
            macro_running=False,
            roblox_running=roblox_running,
            coins=None,
            level=None,
            fish_caught=None,
            playtime=None,
            playtime_seconds=None,
            last_session_catches=None,
            last_session_playtime=None,
            last_session_playtime_seconds=None,
            stats_age_seconds=None,
            last_error=None,
            last_stop_at=None,
            session_started_at=None,
            profile=None,
            version=None,
            script_path=None,
            read_this_accepted=None,
            timestamp=_utcnow(),
            source="process",
        )

    @classmethod
    def unresponsive(
        cls,
        process: MacroProcess | None,
        roblox_running: bool,
        error: str | None = None,
    ) -> "MacroStatus":
        return cls(
            process_running=process is not None,
            pid=process.pid if process else None,
            responding=False,
            macro_running=None,
            roblox_running=roblox_running,
            coins=None,
            level=None,
            fish_caught=None,
            playtime=None,
            playtime_seconds=None,
            last_session_catches=None,
            last_session_playtime=None,
            last_session_playtime_seconds=None,
            stats_age_seconds=None,
            last_error=error,
            last_stop_at=None,
            session_started_at=None,
            profile=None,
            version=None,
            script_path=None,
            read_this_accepted=None,
            timestamp=_utcnow(),
            source="process",
        )


@dataclass(frozen=True)
class ActionResult:
    ok: bool
    state: str
    message: str
    status: MacroStatus | None = None
    pid: int | None = None


@dataclass(frozen=True)
class ScreenshotResult:
    ok: bool
    error: str | None
    path: Path | None
    status: MacroStatus | None
    captured_at: datetime | None


@dataclass(frozen=True)
class InventoryResult:
    ok: bool
    message: str
    status: MacroStatus | None
    screenshot: ScreenshotResult | None = None


_ERROR_MESSAGES = {
    "unauthorized": (
        "The macro rejected the bot's local IPC token. Restart the bot; if it "
        "persists, delete %TEMP%\\DeepFishControl\\ipc\\ipc.token and restart both."
    ),
    "read_this_not_accepted": (
        "Open DeepFish on the PC and accept the READ THIS page before starting "
        "the macro."
    ),
    "roblox_not_running": (
        "Roblox is not running, or its game window is not available. Join a "
        "game and try again."
    ),
    "roblox_window_unavailable": (
        "Roblox is running, but its game window is minimized or could not be "
        "read. Restore the Roblox window and try again."
    ),
    "screenshot_busy": (
        "A screenshot is already being captured. Wait a few seconds and try again."
    ),
    "screenshot_timeout": (
        "The macro did not finish capturing the screenshot in time."
    ),
    "inventory_key_failed": "The Roblox backpack key could not be sent.",
    "screenshot_failed": "The screenshot could not be captured.",
    "screenshot_start_failed": "The macro could not start the screenshot helper.",
    "screenshot_empty": "The screenshot was empty or unreadable.",
    "unknown_action": "The macro rejected an unknown local action.",
    "invalid_sentry_value": "The macro rejected an invalid Sentry Mode value.",
    "invalid_securemacro_value": "The macro rejected an invalid Secure Macro value.",
    "sentry_mode_off": (
        "Sentry Mode is off on the macro, so full-desktop capture was refused. "
        "Run /deepfish sentry toggle and try again."
    ),
}


def friendly_macro_error(code: str | None) -> str:
    if not code:
        return "The macro reported an unknown error."
    base, _, detail = code.partition(":")
    base = base.strip()
    detail = detail.strip()
    message = _ERROR_MESSAGES.get(base, f"The macro reported: {code}")
    if detail:
        message = f"{message} Detail: {detail}"
    return message


class MacroController:
    def __init__(self, config: AppConfig, ipc: DeepFishIPC, logger: logging.Logger) -> None:
        self.config = config
        self.ipc = ipc
        self.logger = logger
        self.restart_logger = logging.getLogger("deepfish_bot.restart")
        self.performance_logger = logging.getLogger("deepfish_bot.performance")
        self._control_lock = asyncio.Lock()
        self._restart_lock = asyncio.Lock()
        self._restart_state_path = (
            config.project_root / "runtime" / "restart_state.json"
        )
        self._shot_lock = asyncio.Lock()
        self._inventory_active = False
        self._inventory_cancel_requested = False
        self._inventory_restore_after_cancel = False
        self._inventory_done = asyncio.Event()
        self._inventory_done.set()
        self._inventory_guard = asyncio.Lock()
        self._sentry_store = SentryStateStore(
            config.project_root / "runtime" / "sentry.json",
            logger,
        )
        self._sentry_lock = asyncio.Lock()

    def log_memory_snapshot(self, reason: str) -> dict[str, Any]:
        try:
            memory = read_roblox_memory()
        except Exception:
            self.performance_logger.exception(
                "Roblox memory snapshot failed: reason=%s", reason
            )
            return {}
        self.performance_logger.info(
            "Roblox memory snapshot: reason=%s pids=%s private_bytes=%s "
            "working_set_bytes=%s total_ram_bytes=%s available_ram_bytes=%s",
            reason,
            ",".join(str(pid) for pid in memory["pids"]) or "N/A",
            memory["private_bytes"] if memory["private_bytes"] is not None else "N/A",
            memory["working_set_bytes"]
            if memory["working_set_bytes"] is not None
            else "N/A",
            memory["total_ram_bytes"],
            memory["available_ram_bytes"],
        )
        return memory

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------
    def _is_configured_script_cmdline(self, cmdline: tuple[str, ...]) -> bool:
        expected = os.path.normcase(
            os.path.abspath(str(self.config.macro.script_path))
        ).casefold()
        for part in cmdline:
            candidate = part.strip().strip('"')
            if not candidate.lower().endswith(".ahk"):
                continue
            actual = os.path.normcase(os.path.abspath(candidate)).casefold()
            if actual == expected:
                return True
        return False

    def _find_processes_sync(self) -> list[MacroProcess]:
        matches: list[MacroProcess] = []
        for process in psutil.process_iter(
            ["pid", "name", "exe", "cmdline", "create_time"]
        ):
            try:
                info = process.info
                name = str(info.get("name") or "").lower()
                if name not in self.config.macro.process_names:
                    continue
                raw_cmdline = info.get("cmdline") or []
                if not isinstance(raw_cmdline, (list, tuple)):
                    continue
                cmdline = tuple(str(part) for part in raw_cmdline)
                if not self._is_configured_script_cmdline(cmdline):
                    continue
                matches.append(
                    MacroProcess(
                        pid=int(info.get("pid") or process.pid),
                        name=str(info.get("name") or ""),
                        exe=str(info.get("exe")) if info.get("exe") else None,
                        cmdline=cmdline,
                        create_time=info.get("create_time"),
                    )
                )
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
            except (TypeError, ValueError):
                continue
        matches.sort(key=lambda item: item.create_time or 0.0)
        return matches

    async def find_processes(self) -> list[MacroProcess]:
        return await asyncio.to_thread(self._find_processes_sync)

    def _detect_roblox_sync(self) -> bool:
        names = {"robloxplayerbeta.exe", "robloxplayerbeta"}
        for process in psutil.process_iter(["name"]):
            try:
                name = str(process.info.get("name") or "").lower()
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
            if name in names:
                return True
        return False

    async def detect_roblox(self) -> bool:
        return await asyncio.to_thread(self._detect_roblox_sync)

    # ------------------------------------------------------------------
    # IPC status
    # ------------------------------------------------------------------
    async def _ipc_status(self, timeout: float | None = None) -> dict[str, Any] | None:
        try:
            response = await self.ipc.request(
                "status",
                timeout=timeout or self.config.macro.command_timeout_seconds,
            )
        except IPCError as exc:
            self.logger.warning(
                "Macro IPC status request failed at %s: %s", self.ipc.root, exc
            )
            return None
        if not response.get("ok"):
            self.logger.warning(
                "Macro status returned an error: %s", response.get("error")
            )
            return None
        data = response.get("data")
        if not isinstance(data, dict):
            self.logger.warning("Macro status response did not contain a data object.")
            return None
        reported_root = _str_or_none(data.get("ipc_root"))
        if reported_root and (
            os.path.normcase(os.path.abspath(reported_root)).casefold()
            != os.path.normcase(os.path.abspath(str(self.ipc.root))).casefold()
        ):
            self.logger.error(
                "Macro IPC root mismatch: bot=%s macro=%s",
                self.ipc.root,
                reported_root,
            )
            return None
        reported_script = _str_or_none(data.get("script_path"))
        if reported_script and (
            os.path.normcase(os.path.abspath(reported_script)).casefold()
            != os.path.normcase(
                os.path.abspath(str(self.config.macro.script_path))
            ).casefold()
        ):
            self.logger.error(
                "Macro script mismatch: configured=%s reported=%s",
                self.config.macro.script_path,
                reported_script,
            )
            return None
        return data

    async def status(self) -> MacroStatus:
        processes = await self.find_processes()
        roblox = await self.detect_roblox()
        if not processes:
            return MacroStatus.not_running(roblox)
        if len(processes) > 1:
            self.logger.warning(
                "Multiple DeepFish processes detected: %s",
                ", ".join(str(proc.pid) for proc in processes),
            )
        process = processes[0]
        data = await self._ipc_status()
        if data is None:
            return MacroStatus.unresponsive(process, roblox)
        return MacroStatus.from_ipc(data, process, roblox)

    async def refresh_status(self, current: MacroStatus) -> MacroStatus:
        """Refresh coins/level with the macro's OCR when the cache is stale.

        This asks the macro for one temporary screenshot+OCR job.  The job runs
        in a separate PowerShell process so the fishing loop is not blocked.
        The returned image is deleted immediately.
        """
        if not self.config.macro.enable_stats_refresh:
            return current
        if not current.responding or current.macro_running is not True:
            return current
        if not current.roblox_running:
            return current
        age = current.stats_age_seconds
        fresh_enough = (
            current.coins is not None
            and current.level is not None
            and age is not None
            and age <= self.config.macro.stats_refresh_seconds
        )
        if fresh_enough:
            return current

        async with self._shot_lock:
            result = await self._request_screenshot(ocr=True)
        path = result.path
        try:
            if result.ok and result.status is not None:
                if result.status.coins is None and current.coins is not None:
                    return replace(
                        result.status,
                        coins=current.coins,
                        level=current.level or result.status.level,
                        stats_age_seconds=current.stats_age_seconds,
                    )
                return result.status
            self.logger.info("Stats OCR refresh failed: %s", result.error)
            return current
        finally:
            if path is not None:
                path.unlink(missing_ok=True)

    # ------------------------------------------------------------------
    # Screenshots
    # ------------------------------------------------------------------
    def _validate_shot_path(self, raw: Any) -> Path:
        if not isinstance(raw, str) or not raw.strip():
            raise IPCError("The macro did not return a screenshot path.")
        shots_dir = self.ipc.shots_dir.resolve()
        path = Path(raw).resolve()
        if not path.is_relative_to(shots_dir):
            raise IPCError("The macro returned a path outside the IPC shots folder.")
        if path.suffix.lower() not in {".jpg", ".jpeg", ".png"}:
            raise IPCError("The macro returned a non-image screenshot file.")
        if not path.is_file():
            raise IPCError("The screenshot file does not exist.")
        if path.stat().st_size < 1000:
            raise IPCError("The screenshot file is empty or too small.")
        return path

    async def _request_screenshot(
        self, *, ocr: bool, desktop: bool = False
    ) -> ScreenshotResult:
        extra: dict[str, str] = {}
        if ocr:
            extra["ocr"] = "1"
        if desktop:
            extra["desktop"] = "1"
        try:
            response = await self.ipc.request(
                "screenshot",
                timeout=self.config.macro.screenshot_timeout_seconds,
                extra=extra or None,
            )
        except IPCError as exc:
            return ScreenshotResult(False, str(exc), None, None, None)

        if not response.get("ok"):
            return ScreenshotResult(
                False,
                friendly_macro_error(_str_or_none(response.get("error"))),
                None,
                None,
                None,
            )

        data = response.get("data")
        if not isinstance(data, dict):
            return ScreenshotResult(
                False,
                "The macro returned an invalid screenshot response.",
                None,
                None,
                None,
            )
        captured_at = _parse_timestamp(data.get("captured_at")) or _utcnow()
        try:
            path = self._validate_shot_path(data.get("screenshot"))
        except IPCError as exc:
            return ScreenshotResult(False, str(exc), None, None, captured_at)
        status = MacroStatus.from_ipc(
            data, None, await self.detect_roblox()
        )
        return ScreenshotResult(True, None, path, status, captured_at)

    async def screenshot(self) -> ScreenshotResult:
        if self._inventory_active:
            return ScreenshotResult(
                False,
                "Inventory viewing is in progress. Wait for it to finish.",
                None,
                None,
                None,
            )
        async with self._shot_lock:
            processes = await self.find_processes()
            if not processes:
                return ScreenshotResult(
                    False,
                    "The DeepFish macro is not running. Use /deepfish macrostart first.",
                    None,
                    None,
                    None,
                )
            roblox = await self.detect_roblox()
            if not roblox:
                return ScreenshotResult(
                    False,
                    "Roblox is not running. Join a game and try again.",
                    None,
                    None,
                    None,
                )
            status_data = await self._ipc_status()
            if status_data is None:
                return ScreenshotResult(
                    False,
                    "The DeepFish macro process is running but is not responding "
                    "to local IPC.",
                    None,
                    None,
                    None,
                )
            return await self._request_screenshot(ocr=False)

    async def sentry_screenshot(self, *, desktop: bool) -> ScreenshotResult:
        """Capture the full desktop in Sentry Mode, else the Roblox window."""

        if self._inventory_active:
            return ScreenshotResult(
                False,
                "Inventory viewing is in progress. Wait for it to finish.",
                None,
                None,
                None,
            )
        if not desktop:
            return await self.screenshot()
        async with self._shot_lock:
            processes = await self.find_processes()
            if not processes:
                return ScreenshotResult(
                    False,
                    "The DeepFish macro is not running. Use /deepfish macrostart first.",
                    None,
                    None,
                    None,
                )
            status_data = await self._ipc_status()
            if status_data is None:
                return ScreenshotResult(
                    False,
                    "The DeepFish macro process is running but is not responding "
                    "to local IPC.",
                    None,
                    None,
                    None,
                )
            return await self._request_screenshot(ocr=False, desktop=True)

    # ------------------------------------------------------------------
    # Sentry Mode / Secure Macro
    # ------------------------------------------------------------------
    async def get_sentry_state(self, *, timeout: float | None = 1.0) -> SentryState:
        async with self._sentry_lock:
            cached_mode, cached_secure = await asyncio.to_thread(
                self._sentry_store.read
            )
            data = await self._ipc_status(timeout=timeout)
            if data is not None:
                mode = _bool_or_none(data.get("sentry_mode"))
                secure = _bool_or_none(data.get("secure_macro"))
                if mode is not None and secure is not None:
                    if (mode, secure) != (cached_mode, cached_secure):
                        await asyncio.to_thread(
                            self._sentry_store.write, mode, secure
                        )
                    return SentryState(mode, secure, True, "macro")
            return SentryState(cached_mode, cached_secure, False, "cache")

    async def set_sentry_mode(self, enabled: bool) -> SentryActionResult:
        return await self._set_sentry_flag(
            action="sentry_set",
            field="sentry_mode",
            label="Sentry Mode",
            enabled=enabled,
        )

    async def set_secure_macro(self, enabled: bool) -> SentryActionResult:
        return await self._set_sentry_flag(
            action="securemacro_set",
            field="secure_macro",
            label="Secure Macro",
            enabled=enabled,
        )

    async def _set_sentry_flag(
        self,
        *,
        action: str,
        field: str,
        label: str,
        enabled: bool,
    ) -> SentryActionResult:
        async with self._sentry_lock:
            cached_mode, cached_secure = await asyncio.to_thread(
                self._sentry_store.read
            )
            data = await self._ipc_status(timeout=1.0)
            if data is None:
                return SentryActionResult(
                    False,
                    False,
                    f"{label} cannot be changed because the DeepFish macro is not "
                    "responding. Start it with /deepfish macrostart and try again.",
                    SentryState(
                        cached_mode, cached_secure, False, "cache"
                    ),
                )

            try:
                response = await self.ipc.request(
                    action,
                    timeout=self.config.macro.command_timeout_seconds,
                    extra={"enabled": "1" if enabled else "0"},
                )
            except IPCError as exc:
                return SentryActionResult(
                    False,
                    False,
                    f"{label} could not be applied: {exc}",
                    SentryState(cached_mode, cached_secure, True, "macro"),
                )
            if not response.get("ok"):
                return SentryActionResult(
                    False,
                    False,
                    friendly_macro_error(_str_or_none(response.get("error"))),
                    SentryState(cached_mode, cached_secure, True, "macro"),
                )

            # Prefer the macro's own confirmation, but the requested field is
            # authoritative for this operation.
            response_data = response.get("data")
            mode = cached_mode
            secure = cached_secure
            if isinstance(response_data, dict):
                reported_mode = _bool_or_none(response_data.get("sentry_mode"))
                reported_secure = _bool_or_none(response_data.get("secure_macro"))
                if reported_mode is not None:
                    mode = reported_mode
                if reported_secure is not None:
                    secure = reported_secure
            if field == "sentry_mode":
                mode = enabled
            else:
                secure = enabled

            confirm = await self._ipc_status(timeout=1.0)
            if confirm is not None:
                confirmed_mode = _bool_or_none(confirm.get("sentry_mode"))
                confirmed_secure = _bool_or_none(confirm.get("secure_macro"))
                if confirmed_mode is not None:
                    mode = confirmed_mode
                if confirmed_secure is not None:
                    secure = confirmed_secure

            await asyncio.to_thread(self._sentry_store.write, mode, secure)
            return SentryActionResult(
                True,
                True,
                f"{label} is now {'ON' if enabled else 'OFF'}.",
                SentryState(mode, secure, True, "macro"),
            )

    # ------------------------------------------------------------------
    # Start / stop
    # ------------------------------------------------------------------
    def _read_macro_settings(self) -> tuple[bool | None, bool | None]:
        settings_path = self.config.macro.script_path.parent / "Settings.ini"
        if not settings_path.exists():
            return None, None
        for encoding in ("utf-16", "utf-8-sig", "cp1252"):
            parser = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                with settings_path.open("r", encoding=encoding) as handle:
                    parser.read_file(handle)
                first_run = (
                    parser.get("Meta", "FirstRunDone", fallback="0").strip() == "1"
                )
                accepted = (
                    parser.get("GUI", "ReadThisAccepted", fallback="0").strip() == "1"
                )
                return first_run, accepted
            except (OSError, UnicodeError, configparser.Error):
                continue
        self.logger.warning(
            "Could not parse %s; first-run state will be checked by the macro.",
            settings_path,
        )
        return None, None

    def _resolve_ahk_executable(self) -> Path | None:
        configured = self.config.macro.ahk_executable
        if configured is not None and configured.is_file():
            return configured
        if configured is not None:
            self.logger.warning("Configured AutoHotkey executable is missing: %s", configured)

        candidates: list[Path] = []
        for name in (
            "AutoHotkeyU64.exe",
            "AutoHotkey.exe",
            "AutoHotkeyU32.exe",
            "AutoHotkeyA32.exe",
        ):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))

        env_candidates = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            / "AutoHotkey"
            / "AutoHotkeyU64.exe",
            Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
            / "AutoHotkey"
            / "AutoHotkey.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
            / "AutoHotkey"
            / "AutoHotkeyU64.exe",
            Path(os.environ.get("LOCALAPPDATA", ""))
            / "Programs"
            / "AutoHotkey"
            / "AutoHotkeyU64.exe",
        ]
        candidates.extend(env_candidates)

        for candidate in candidates:
            try:
                if candidate.is_file() and candidate.name.lower().startswith("autohotkey"):
                    return candidate
            except OSError:
                continue
        return None

    async def _wait_for_ipc_start(
        self, process: subprocess.Popen[Any] | None, timeout: float
    ) -> dict[str, Any] | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while loop.time() < deadline:
            if process is not None and process.poll() is not None:
                return None
            remaining = max(0.5, min(1.5, deadline - loop.time()))
            data = await self._ipc_status(timeout=remaining)
            if data is not None:
                return data
            await asyncio.sleep(0.25)
        return None

    async def _poll_for_session(
        self,
        process: MacroProcess | None,
        expected_running: bool,
        timeout: float,
        expected_state: str | None = None,
    ) -> MacroStatus | None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        last_status: MacroStatus | None = None
        while loop.time() < deadline:
            remaining = max(0.5, min(2.0, deadline - loop.time()))
            data = await self._ipc_status(timeout=remaining)
            if data is not None:
                last_status = MacroStatus.from_ipc(
                    data, process, await self.detect_roblox()
                )
                state_matches = (
                    expected_state is None
                    or last_status.session_state == expected_state
                )
                if last_status.macro_running is expected_running and state_matches:
                    return last_status
                if expected_running and last_status.last_error:
                    return last_status
            elif process is not None and not psutil.pid_exists(process.pid):
                return last_status
            await asyncio.sleep(0.35)
        return last_status

    async def start(
        self,
        *,
        _from_inventory: bool = False,
        _start_session_after_launch: bool = True,
    ) -> ActionResult:
        if self._inventory_active and not _from_inventory:
            return ActionResult(
                False,
                "busy",
                "Inventory viewing is in progress. Wait for it to finish.",
            )
        async with self._control_lock:
            processes = await self.find_processes()
            if len(processes) > 1:
                pids = ", ".join(str(proc.pid) for proc in processes)
                return ActionResult(
                    False,
                    "failed",
                    f"Multiple DeepFish processes are running ({pids}). "
                    "No duplicate was launched; close the extra copies first.",
                )

            if processes:
                process = processes[0]
                data = await self._ipc_status()
                if data is None:
                    return ActionResult(
                        False,
                        "failed",
                        f"DeepFish is already running (PID {process.pid}) but is not "
                        "responding to the local IPC. A duplicate was not launched. "
                        "Open the macro on the PC and check for a dialog or error.",
                        pid=process.pid,
                    )
                current = MacroStatus.from_ipc(
                    data, process, await self.detect_roblox()
                )
                if current.macro_running is True:
                    return ActionResult(
                        True,
                        "already_running",
                        "DeepFish is already running.",
                        status=current,
                        pid=process.pid,
                    )
                if current.read_this_accepted is False:
                    return ActionResult(
                        False,
                        "failed",
                        friendly_macro_error("read_this_not_accepted"),
                        status=current,
                        pid=process.pid,
                    )
                return await self._send_start_and_confirm(
                    process, current, action="resume"
                )

            # No matching process was visible. A very short IPC probe covers
            # launchers whose command line psutil cannot read.
            data = await self._ipc_status(timeout=0.75)
            if data is not None:
                current = MacroStatus.from_ipc(
                    data, None, await self.detect_roblox()
                )
                if current.macro_running is True:
                    return ActionResult(
                        True,
                        "already_running",
                        "DeepFish is already running.",
                        status=current,
                        pid=current.pid,
                    )
                return await self._send_start_and_confirm(
                    None, current, action="resume"
                )

            first_run, accepted = await asyncio.to_thread(self._read_macro_settings)
            if first_run is False:
                return ActionResult(
                    False,
                    "failed",
                    "DeepFish has not completed first-time setup. Open the macro "
                    "on the PC, accept the READ THIS page, and complete the first-run "
                    "prompt once. Then try /deepfish macrostart again.",
                )
            if accepted is False:
                return ActionResult(
                    False,
                    "failed",
                    friendly_macro_error("read_this_not_accepted"),
                )

            script = self.config.macro.script_path
            if not script.is_file():
                return ActionResult(
                    False,
                    "failed",
                    f"The configured macro script does not exist: {script}",
                )
            ahk = await asyncio.to_thread(self._resolve_ahk_executable)
            if ahk is None:
                return ActionResult(
                    False,
                    "failed",
                    "Could not find AutoHotkey. Set macro.ahk_executable in "
                    "config.json to the full path of AutoHotkeyU64.exe.",
                )

            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            try:
                process = subprocess.Popen(
                    [str(ahk), str(script)],
                    cwd=str(script.parent),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                    close_fds=True,
                )
            except OSError as exc:
                return ActionResult(
                    False,
                    "failed",
                    f"Could not launch DeepFish: {exc}",
                )

            self.logger.info(
                "Launched DeepFish: PID %s, executable %s, script %s",
                process.pid,
                ahk,
                script,
            )
            data = await self._wait_for_ipc_start(
                process, self.config.macro.startup_timeout_seconds
            )
            if data is None:
                exit_code = process.poll()
                if exit_code is not None:
                    return ActionResult(
                        False,
                        "failed",
                        f"DeepFish exited during startup (exit code {exit_code}). "
                        "Check the macro window and D:\\All macros\\Cursor\\_ahk_err.txt.",
                        pid=process.pid,
                    )
                return ActionResult(
                    False,
                    "failed",
                    f"DeepFish started (PID {process.pid}) but the local IPC did not "
                    "answer. The macro may be showing a dialog. Open it on the PC, "
                    "then try /deepfish status.",
                    pid=process.pid,
                )

            current = MacroStatus.from_ipc(
                data, None, await self.detect_roblox()
            )
            if current.read_this_accepted is False:
                return ActionResult(
                    False,
                    "failed",
                    friendly_macro_error("read_this_not_accepted"),
                    status=current,
                    pid=process.pid,
                )
            if not _start_session_after_launch:
                return ActionResult(
                    True,
                    "started_stopped",
                    "The DeepFish macro was reopened and IPC is responding. "
                    "The fishing session remains stopped.",
                    status=current,
                    pid=process.pid,
                )
            return await self._send_start_and_confirm(
                None, current, pid=process.pid, action="start"
            )

    async def resume(self) -> ActionResult:
        return await self.start()

    async def _send_start_and_confirm(
        self,
        process: MacroProcess | None,
        current: MacroStatus,
        pid: int | None = None,
        action: str = "start",
    ) -> ActionResult:
        try:
            response = await self.ipc.request(
                action, timeout=self.config.macro.command_timeout_seconds
            )
        except IPCError as exc:
            return ActionResult(False, "failed", str(exc), status=current, pid=pid)
        if not response.get("ok"):
            return ActionResult(
                False,
                "failed",
                friendly_macro_error(_str_or_none(response.get("error"))),
                status=current,
                pid=pid,
            )

        result = await self._poll_for_session(
            process,
            expected_running=True,
            timeout=self.config.macro.startup_timeout_seconds,
            expected_state="running",
        )
        if result is not None and result.macro_running is True:
            return ActionResult(
                True,
                "started" if action == "start" else "resumed",
                (
                    "DeepFish started and is now fishing."
                    if action == "start"
                    else "DeepFish resumed and is now fishing."
                ),
                status=result,
                pid=result.pid or pid,
            )
        if result is not None and result.last_error:
            return ActionResult(
                False,
                "failed",
                friendly_macro_error(result.last_error),
                status=result,
                pid=result.pid or pid,
            )
        if result is not None:
            return ActionResult(
                False,
                "failed",
                "The start request was accepted, but the macro did not confirm that "
                "the fishing session is running. Open the macro on the PC and check "
                "for a dialog or error.",
                status=result,
                pid=result.pid or pid,
            )
        return ActionResult(
            False,
            "failed",
            "The start request was accepted, but the macro stopped responding before "
            "confirming the session.",
            pid=pid,
        )

    async def _send_control_and_confirm(
        self,
        action: str,
        process: MacroProcess | None,
        current: MacroStatus,
        *,
        expected_running: bool,
        expected_state: str,
        timeout: float | None = None,
    ) -> ActionResult:
        try:
            response = await self.ipc.request(
                action,
                timeout=self.config.macro.command_timeout_seconds,
            )
        except IPCError as exc:
            return ActionResult(False, "failed", str(exc), current, current.pid)
        if not response.get("ok"):
            return ActionResult(
                False,
                "failed",
                friendly_macro_error(_str_or_none(response.get("error"))),
                current,
                current.pid,
            )
        result = await self._poll_for_session(
            process,
            expected_running=expected_running,
            timeout=timeout or self.config.macro.command_timeout_seconds + 7.0,
            expected_state=expected_state,
        )
        if result is not None and result.session_state == expected_state:
            return ActionResult(
                True,
                action,
                f"Fishing session is {expected_state}.",
                result,
                result.pid or current.pid,
            )
        return ActionResult(
            False,
            "failed",
            f"The macro did not confirm the fishing session is {expected_state}.",
            result or current,
            current.pid,
        )

    async def pause(self, *, _from_inventory: bool = False) -> ActionResult:
        if self._inventory_active and not _from_inventory:
            return ActionResult(
                False,
                "busy",
                "Inventory viewing is in progress. Wait for it to finish.",
            )
        async with self._control_lock:
            processes = await self.find_processes()
            data = await self._ipc_status()
            if data is None:
                return ActionResult(
                    False,
                    "failed",
                    "DeepFish is not responding to the local IPC.",
                    pid=processes[0].pid if processes else None,
                )
            process = processes[0] if processes else None
            current = MacroStatus.from_ipc(
                data, process, await self.detect_roblox()
            )
            if current.session_state == "paused":
                return ActionResult(
                    True, "already_paused", "Fishing is already paused.", current
                )
            if current.macro_running is not True:
                return ActionResult(
                    True,
                    "already_stopped",
                    "Fishing is already stopped.",
                    current,
                )
            return await self._send_control_and_confirm(
                "pause",
                process,
                current,
                expected_running=False,
                expected_state="paused",
            )

    def cancel_inventory(self, *, resume_after: bool = False) -> None:
        if self._inventory_active:
            self._inventory_cancel_requested = True
            self._inventory_restore_after_cancel = resume_after

    async def inventory(self) -> InventoryResult:
        if self._inventory_active:
            return InventoryResult(False, "An inventory request is already in progress.", None)
        async with self._inventory_guard:
            if self._inventory_active:
                return InventoryResult(
                    False, "An inventory request is already in progress.", None
                )
            self._inventory_active = True
            self._inventory_cancel_requested = False
            self._inventory_restore_after_cancel = False
            self._inventory_done.clear()
            try:
                return await self._inventory_workflow()
            finally:
                self._inventory_active = False
                self._inventory_done.set()

    async def _inventory_workflow(self) -> InventoryResult:
        before = await self.status()
        if not before.process_running or not before.responding:
            return InventoryResult(
                False,
                "The macro must be running and responsive before opening inventory.",
                before,
            )
        if not before.roblox_running:
            return InventoryResult(False, "Roblox was not detected.", before)
        if before.macro_running is None:
            return InventoryResult(False, "The fishing state is unknown.", before)

        was_running = before.macro_running is True
        if was_running:
            paused = await self.pause(_from_inventory=True)
            if not paused.ok:
                return InventoryResult(
                    False,
                    f"Could not pause fishing before opening inventory: {paused.message}",
                    paused.status or before,
                )
        if self._inventory_cancel_requested:
            if was_running and self._inventory_restore_after_cancel:
                resumed = await self.start(_from_inventory=True)
                if not resumed.ok:
                    return InventoryResult(
                        False,
                        "Inventory viewing was cancelled, but fishing did not "
                        f"resume: {resumed.message}",
                        resumed.status or await self.status(),
                    )
            return InventoryResult(
                False,
                (
                    "Inventory viewing was cancelled; fishing resumed and confirmed."
                    if was_running and self._inventory_restore_after_cancel
                    else "Inventory viewing was cancelled before opening the backpack."
                ),
                await self.status(),
            )

        key_sent = False
        screenshot: ScreenshotResult | None = None
        recovery_errors: list[str] = []
        operation_error: str | None = None
        try:
            try:
                response = await self.ipc.request(
                    "inventory_toggle",
                    timeout=self.config.macro.command_timeout_seconds,
                )
                if not response.get("ok"):
                    operation_error = friendly_macro_error(
                        _str_or_none(response.get("error"))
                    )
                else:
                    key_sent = True
            except IPCError as exc:
                operation_error = str(exc)

            if key_sent:
                await asyncio.sleep(1.25)
                if not self._inventory_cancel_requested:
                    async with self._shot_lock:
                        screenshot = await self._request_screenshot(ocr=False)
                    if not screenshot.ok:
                        operation_error = screenshot.error or "Screenshot capture failed."
                else:
                    operation_error = "Inventory viewing was cancelled by a stop request."
        finally:
            if key_sent:
                try:
                    close_response = await self.ipc.request(
                        "inventory_toggle",
                        timeout=self.config.macro.command_timeout_seconds,
                    )
                    if not close_response.get("ok"):
                        recovery_errors.append(
                            friendly_macro_error(
                                _str_or_none(close_response.get("error"))
                            )
                        )
                except IPCError as exc:
                    recovery_errors.append(f"Could not close the backpack: {exc}")

            if (
                was_running
                and (
                    not self._inventory_cancel_requested
                    or self._inventory_restore_after_cancel
                )
                and not recovery_errors
            ):
                resumed = await self.start(_from_inventory=True)
                if not resumed.ok or resumed.status is None or resumed.status.macro_running is not True:
                    recovery_errors.append(
                        f"Fishing did not confirm resume: {resumed.message}"
                    )

        after = await self.status()
        if recovery_errors:
            message = (
                "Inventory recovery needs manual attention: "
                + "; ".join(recovery_errors)
            )
        elif self._inventory_cancel_requested and self._inventory_restore_after_cancel:
            message = (
                "Inventory operation cancelled; fishing resumed and confirmed."
                if after.macro_running is True
                else "Inventory operation cancelled; fishing may need manual attention."
            )
        elif self._inventory_cancel_requested:
            message = "Inventory operation cancelled; fishing was not resumed."
        elif operation_error:
            message = (
                f"{operation_error} Fishing resumed and confirmed."
                if was_running and after.macro_running is True
                else operation_error
            )
        elif was_running and after.macro_running is True:
            message = "Inventory captured; fishing resumed and confirmed."
        elif was_running:
            message = "Inventory captured, but fishing did not resume."
        else:
            message = "Inventory captured; the previous stopped/paused state was preserved."
        ok = (
            screenshot is not None
            and screenshot.ok
            and not recovery_errors
            and not self._inventory_cancel_requested
            and (not was_running or after.macro_running is True)
        )
        return InventoryResult(ok, message, after, screenshot)

    async def restart(self, *, automatic: bool = False) -> ActionResult:
        self.cancel_inventory(resume_after=True)
        if self._inventory_active:
            await self._inventory_done.wait()
        async with self._restart_lock:
            try:
                state = await asyncio.to_thread(self._read_restart_state)
            except RuntimeError:
                return ActionResult(
                    False,
                    "failed",
                    "Restart protection state could not be read. "
                    "The macro was not restarted.",
                )
            now = datetime.now(timezone.utc)
            attempts = state["attempts"]
            if attempts:
                latest = _parse_timestamp(attempts[-1].get("timestamp"))
                if latest and (now - latest).total_seconds() < 60:
                    return ActionResult(
                        False,
                        "cooldown",
                        "A macro restart was attempted recently. Wait at least "
                        "60 seconds before trying again.",
                    )

            cutoff = now - timedelta(hours=1)
            recent_failures = [
                attempt
                for attempt in attempts
                if attempt.get("result") == "failed"
                and (stamp := _parse_timestamp(attempt.get("timestamp"))) is not None
                and stamp >= cutoff
            ]
            if automatic and len(recent_failures) >= 3:
                self.restart_logger.error(
                    "Automatic restart blocked after %d failures in the last hour.",
                    len(recent_failures),
                )
                return ActionResult(
                    False,
                    "restart_limit",
                    "Automatic recovery is paused after three failed restarts "
                    "within one hour. Manual inspection is required.",
                )

            attempt = {
                "timestamp": now.isoformat(),
                "automatic": automatic,
                "result": "pending",
            }
            attempts.append(attempt)
            state["attempts"] = attempts[-20:]
            if not await asyncio.to_thread(self._write_restart_state, state):
                return ActionResult(
                    False,
                    "failed",
                    "Restart protection state could not be saved. "
                    "The macro was not restarted.",
                )

            self.restart_logger.warning(
                "%s macro restart started.",
                "Automatic" if automatic else "Manual",
            )
            self.log_memory_snapshot("macro_restart")
            try:
                result = await self._restart_configured_macro()
            except Exception:
                self.restart_logger.exception("Macro restart raised an exception.")
                result = ActionResult(
                    False,
                    "failed",
                    "Macro restart failed unexpectedly. Check the restart log.",
                )

            attempt["result"] = "success" if result.ok else "failed"
            attempt["completed_at"] = datetime.now(timezone.utc).isoformat()
            state["attempts"] = attempts[-20:]
            if not await asyncio.to_thread(self._write_restart_state, state):
                self.restart_logger.error(
                    "Could not persist the completed restart result."
                )
            if result.ok:
                self.restart_logger.info("Macro restart succeeded: %s", result.message)
            else:
                self.restart_logger.error("Macro restart failed: %s", result.message)
            return result

    def _read_restart_state(self) -> dict[str, list[dict[str, Any]]]:
        try:
            payload = json.loads(self._restart_state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"attempts": []}
        except (OSError, json.JSONDecodeError):
            self.restart_logger.exception("Could not read restart protection state.")
            raise RuntimeError("Restart protection state is unreadable.")
        if not isinstance(payload, dict):
            self.restart_logger.error("Restart protection state has an invalid shape.")
            raise RuntimeError("Restart protection state is invalid.")
        attempts = payload.get("attempts")
        if not isinstance(attempts, list):
            self.restart_logger.error("Restart protection attempts are invalid.")
            raise RuntimeError("Restart protection state is invalid.")
        if any(
            not isinstance(item, dict)
            or _parse_timestamp(item.get("timestamp")) is None
            or item.get("result") not in {"pending", "success", "failed"}
            for item in attempts
        ):
            self.restart_logger.error("Restart protection attempt record is invalid.")
            raise RuntimeError("Restart protection state is invalid.")
        valid = list(attempts)
        for item in valid:
            if item.get("result") == "pending":
                item["result"] = "failed"
        return {"attempts": valid[-20:]}

    def _write_restart_state(self, state: dict[str, Any]) -> bool:
        temporary = self._restart_state_path.with_suffix(".tmp")
        try:
            self._restart_state_path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(state, separators=(",", ":")),
                encoding="utf-8",
                newline="\n",
            )
            temporary.replace(self._restart_state_path)
            return True
        except OSError:
            self.restart_logger.exception("Could not write restart protection state.")
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                self.restart_logger.exception(
                    "Could not remove temporary restart protection state."
                )
            return False

    async def _restart_configured_macro(self) -> ActionResult:
        async with self._control_lock:
            processes = await self.find_processes()
            if len(processes) > 1:
                return ActionResult(
                    False,
                    "failed",
                    "Multiple configured DeepFish instances were found. "
                    "No process was terminated.",
                )
            process = processes[0] if processes else None
            current = await self.status()
            was_running = current.macro_running is True
            if process is not None:
                if not await asyncio.to_thread(self._restart_process_sync, process):
                    return ActionResult(
                        False,
                        "failed",
                        "The configured DeepFish process could not be safely "
                        "stopped. No unrelated process was targeted.",
                        current,
                        process.pid,
                    )
                self.restart_logger.info(
                    "Stopped configured DeepFish process PID %s for restart.",
                    process.pid,
                )
        result = await self.start(_start_session_after_launch=was_running)
        if not result.ok:
            return result
        message = (
            "DeepFish restarted, GUI/IPC are responding, and the fishing session resumed."
            if was_running
            else "DeepFish restarted and GUI/IPC are responding; the fishing session remains stopped."
        )
        return ActionResult(
            True,
            "restarted",
            message,
            result.status,
            result.pid,
        )

    def _restart_process_sync(self, target: MacroProcess) -> bool:
        try:
            process = psutil.Process(target.pid)
            if target.create_time is not None and abs(
                process.create_time() - target.create_time
            ) > 0.01:
                return False
            cmdline = tuple(process.cmdline())
            if not self._is_configured_script_cmdline(cmdline):
                return False
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            return True

        if os.name == "nt":
            import ctypes

            user32 = ctypes.windll.user32
            enum_windows_proc = ctypes.WINFUNCTYPE(
                ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p
            )
            targets: list[int] = []

            def visit(hwnd: int, _: int) -> bool:
                process_id = ctypes.c_ulong()
                user32.GetWindowThreadProcessId(hwnd, ctypes.byref(process_id))
                if process_id.value != target.pid:
                    return True
                title_length = user32.GetWindowTextLengthW(hwnd)
                title = ctypes.create_unicode_buffer(title_length + 1)
                user32.GetWindowTextW(hwnd, title, title_length + 1)
                if "deepfish" in title.value.casefold():
                    targets.append(hwnd)
                return True

            user32.EnumWindows(enum_windows_proc(visit), 0)
            for hwnd in targets:
                user32.PostMessageW(hwnd, 0x0010, 0, 0)
        try:
            process.wait(timeout=5)
            return True
        except psutil.TimeoutExpired:
            pass
        try:
            process.terminate()
            process.wait(timeout=5)
            return True
        except psutil.TimeoutExpired:
            try:
                process.kill()
                process.wait(timeout=5)
                return True
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.TimeoutExpired):
                return False
        except psutil.NoSuchProcess:
            return True
        except psutil.AccessDenied:
            return False

    async def stop(self) -> ActionResult:
        self.cancel_inventory()
        if self._inventory_active:
            try:
                await self.ipc.request(
                    "stop",
                    timeout=self.config.macro.command_timeout_seconds,
                )
            except IPCError as exc:
                self.logger.warning(
                    "Could not immediately stop the session during inventory "
                    "cancellation: %s",
                    exc,
                )
            await self._inventory_done.wait()
        async with self._control_lock:
            processes = await self.find_processes()
            data = await self._ipc_status(timeout=0.75 if not processes else None)
            if data is None:
                if not processes:
                    return ActionResult(
                        True, "already_stopped", "DeepFish is not running."
                    )
                return ActionResult(
                    False,
                    "failed",
                    f"DeepFish is running (PID {processes[0].pid}) but is not "
                    "responding to local IPC. No process was terminated.",
                    pid=processes[0].pid,
                )
            process = processes[0] if processes else None
            current = MacroStatus.from_ipc(
                data, process, await self.detect_roblox()
            )
            if (
                current.macro_running is False
                and current.session_state == "stopped"
            ):
                return ActionResult(
                    True,
                    "already_stopped",
                    "DeepFish is already stopped.",
                    current,
                    current.pid,
                )
            return await self._send_control_and_confirm(
                "stop",
                process,
                current,
                expected_running=False,
                expected_state="stopped",
                timeout=self.config.macro.command_timeout_seconds + 7.0,
            )
