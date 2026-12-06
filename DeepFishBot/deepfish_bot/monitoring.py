"""Failsafe event tracking and lightweight Roblox memory monitoring."""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import psutil

from .ipc import DeepFishIPC, IPCError

WINDOW = timedelta(hours=1)
FAILSAFE_THRESHOLD = 10
POLL_SECONDS = 2
MEMORY_INTERVAL_SECONDS = 300
WARNING_BYTES = int(3.5 * 1024**3)
CRITICAL_BYTES = 4 * 1024**3
EVENT_ID_RE = re.compile(
    r"^\d{14}_\d+_(?:navigation_shake|minigame_timeout)$"
)
EVENT_REASONS = {"navigation_shake", "minigame_timeout"}
ROBLOX_PROCESS_NAMES = {"robloxplayerbeta.exe", "robloxplayerbeta"}


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _bytes_text(value: int | None) -> str:
    return "N/A" if value is None else f"{value / 1024**2:.0f} MB"


def read_roblox_memory() -> dict[str, Any]:
    """Return aggregate memory readings without changing Roblox processes."""
    pids: list[int] = []
    private_values: list[int] = []
    working_values: list[int] = []
    for process in psutil.process_iter(["name"]):
        try:
            name = str(process.info.get("name") or "").lower()
            if name not in ROBLOX_PROCESS_NAMES:
                continue
            pids.append(process.pid)
            working_values.append(int(process.memory_info().rss))
            private = getattr(process.memory_full_info(), "uss", None)
            if private is not None:
                private_values.append(int(private))
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.ZombieProcess,
            OSError,
        ):
            continue

    virtual = psutil.virtual_memory()
    return {
        "pids": tuple(pids),
        "private_bytes": sum(private_values) if private_values else None,
        "working_set_bytes": sum(working_values) if working_values else None,
        "total_ram_bytes": int(virtual.total),
        "available_ram_bytes": int(virtual.available),
    }


class RollingFailsafeTracker:
    """Persist unique failsafe event IDs and a rolling one-hour event window."""

    def __init__(self, path: Path, logger: logging.Logger) -> None:
        self.path = Path(path)
        self.logger = logger
        self.events: dict[str, datetime] = {}
        self.last_activation: datetime | None = None
        self.memory_alert_level: str | None = None
        self.healthy = True
        self._load()

    def _load(self) -> None:
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except (OSError, json.JSONDecodeError):
            self.logger.exception("Could not load persisted failsafe history.")
            self.healthy = False
            return
        if not isinstance(payload, dict):
            self.logger.error("Persisted failsafe history has an invalid shape.")
            self.healthy = False
            return
        events = payload.get("events", [])
        if not isinstance(events, list):
            self.logger.error("Persisted failsafe event history is invalid.")
            self.healthy = False
            return
        for entry in events:
            if not isinstance(entry, dict):
                self.healthy = False
                continue
            event_id = entry.get("id")
            stamp = _parse_utc(entry.get("timestamp"))
            if (
                not isinstance(event_id, str)
                or not EVENT_ID_RE.fullmatch(event_id)
                or stamp is None
            ):
                self.logger.error("Persisted failsafe event history is invalid.")
                self.healthy = False
                continue
            self.events[event_id] = stamp
        activation_value = payload.get("last_activation")
        self.last_activation = _parse_utc(activation_value)
        if activation_value is not None and self.last_activation is None:
            self.logger.error("Persisted failsafe activation time is invalid.")
            self.healthy = False
        memory_level = payload.get("memory_alert_level")
        if memory_level in {"warning", "critical"}:
            self.memory_alert_level = memory_level
        self.prune(datetime.now(timezone.utc), persist=False)

    def prune(self, now: datetime, *, persist: bool = True) -> int:
        cutoff = now - WINDOW
        expired = [
            event_id for event_id, timestamp in self.events.items()
            if timestamp < cutoff
        ]
        for event_id in expired:
            del self.events[event_id]
        if expired and persist and not self._save():
            self.healthy = False
        return len(expired)

    def add_event(
        self, event_id: str, timestamp: datetime, *, now: datetime
    ) -> bool:
        if not self.healthy:
            return False
        self.prune(now, persist=False)
        if event_id in self.events or timestamp < now - WINDOW:
            return False
        self.events[event_id] = timestamp
        if not self._save():
            self.events.pop(event_id, None)
            self.healthy = False
            return False
        return True

    @property
    def count(self) -> int:
        return len(self.events)

    def activation_allowed(self, now: datetime) -> bool:
        if not self.healthy or self.count < FAILSAFE_THRESHOLD:
            return False
        return (
            self.last_activation is None
            or now - self.last_activation >= WINDOW
        )

    def mark_activated(self, now: datetime) -> bool:
        self.last_activation = now
        return self._save()

    def _save(self) -> bool:
        temporary = self.path.with_suffix(".tmp")
        payload = {
            "events": [
                {"id": event_id, "timestamp": timestamp.isoformat()}
                for event_id, timestamp in sorted(
                    self.events.items(), key=lambda item: item[1]
                )
            ],
            "last_activation": (
                self.last_activation.isoformat() if self.last_activation else None
            ),
            "memory_alert_level": self.memory_alert_level,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(payload, separators=(",", ":")),
                encoding="utf-8",
                newline="\n",
            )
            temporary.replace(self.path)
            return True
        except OSError:
            self.logger.exception("Could not persist failsafe history.")
            self.healthy = False
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                self.logger.exception("Could not remove temporary failsafe state.")
            return False


class DeepFishMonitor:
    def __init__(
        self,
        *,
        ipc: DeepFishIPC,
        controller: Any,
        bot: Any,
        state_path: Path,
        logger: logging.Logger,
        failsafe_logger: logging.Logger,
        restart_logger: logging.Logger,
        performance_logger: logging.Logger,
    ) -> None:
        self.ipc = ipc
        self.controller = controller
        self.bot = bot
        self.logger = logger
        self.failsafe_logger = failsafe_logger
        self.restart_logger = restart_logger
        self.performance_logger = performance_logger
        self.tracker = RollingFailsafeTracker(state_path, failsafe_logger)
        self._stop = asyncio.Event()
        self._next_memory_sample = 0.0
        self._memory_alert_level = self.tracker.memory_alert_level
        self._blocked_event_paths: set[str] = set()

    def _save_memory_alert_level(self, level: str | None) -> None:
        if not self.tracker.healthy:
            self.performance_logger.error(
                "Memory alert state was not saved because failsafe history is "
                "unhealthy; automatic recovery remains disabled."
            )
            return
        self.tracker.memory_alert_level = level
        if not self.tracker._save():
            self.performance_logger.error(
                "Memory alert state could not be persisted; automatic failsafe "
                "recovery is disabled until state storage is repaired."
            )

    async def run(self) -> None:
        self.logger.info("DeepFish failsafe and performance monitor started.")
        while not self._stop.is_set():
            try:
                await self._scan_failsafe_events()
            except Exception:
                self.failsafe_logger.exception("Failsafe event scan failed.")

            if asyncio.get_running_loop().time() >= self._next_memory_sample:
                try:
                    await self._sample_memory("periodic")
                except Exception:
                    self.performance_logger.exception(
                        "Roblox memory sample failed."
                    )
                self._next_memory_sample = (
                    asyncio.get_running_loop().time() + MEMORY_INTERVAL_SECONDS
                )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=POLL_SECONDS)
            except asyncio.TimeoutError:
                pass
        self.logger.info("DeepFish failsafe and performance monitor stopped.")

    def stop(self) -> None:
        self._stop.set()

    async def _scan_failsafe_events(self) -> None:
        self.ipc.events_dir.mkdir(parents=True, exist_ok=True)
        self.tracker.prune(datetime.now(timezone.utc))
        paths = sorted(self.ipc.events_dir.glob("*.evt"))
        for path in paths:
            if str(path) in self._blocked_event_paths:
                continue
            event = await asyncio.to_thread(self._read_event, path)
            if event is None:
                continue
            now = datetime.now(timezone.utc)
            added = self.tracker.add_event(
                event["id"], event["timestamp"], now=now
            )
            if not added and not self.tracker.healthy:
                self._blocked_event_paths.add(str(path))
                self.failsafe_logger.error(
                    "Failsafe event was not counted because persisted history "
                    "is unavailable; automatic recovery remains disabled."
                )
                continue
            if added:
                count = self.tracker.count
                self.failsafe_logger.warning(
                    "Failsafe recorded: id=%s reason=%s rolling_60m=%d",
                    event["id"],
                    event["reason"],
                    count,
                )
                await self._maybe_activate_failsafe_v2(now)
            try:
                await asyncio.to_thread(path.unlink, missing_ok=True)
            except OSError:
                self.failsafe_logger.exception(
                    "Could not remove processed failsafe event file."
                )

    def _read_event(self, path: Path) -> dict[str, Any] | None:
        try:
            raw = path.read_text(encoding="utf-8-sig")
        except OSError:
            self.failsafe_logger.exception("Could not read a failsafe event file.")
            self._discard_event(path)
            return None
        values: dict[str, str] = {}
        for line in raw.splitlines():
            key, separator, value = line.partition("=")
            if not separator or key in values:
                self.failsafe_logger.warning("Ignoring malformed failsafe event.")
                self._discard_event(path)
                return None
            values[key] = value
        event_id = values.get("id", "")
        reason = values.get("reason", "")
        timestamp = _parse_utc(values.get("timestamp"))
        try:
            pid = int(values.get("pid", ""))
        except ValueError:
            pid = 0
        try:
            token_valid = hmac.compare_digest(values.get("token", ""), self.ipc.token)
        except Exception:
            self.failsafe_logger.exception(
                "Could not validate failsafe event authentication."
            )
            return None
        if (
            not token_valid
            or set(values) != {"id", "timestamp", "reason", "pid", "token"}
            or not EVENT_ID_RE.fullmatch(event_id)
            or reason not in EVENT_REASONS
            or not timestamp
            or pid <= 0
            or timestamp > datetime.now(timezone.utc) + timedelta(minutes=5)
        ):
            self.failsafe_logger.warning(
                "Rejected invalid or unauthenticated failsafe event file."
            )
            self._discard_event(path)
            return None
        return {
            "id": event_id,
            "reason": reason,
            "timestamp": timestamp,
            "pid": pid,
        }

    def _discard_event(self, path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            self.failsafe_logger.exception(
                "Could not remove rejected failsafe event file."
            )

    async def _maybe_activate_failsafe_v2(self, now: datetime) -> None:
        self.tracker.prune(now)
        if not self.tracker.activation_allowed(now):
            return
        if not self.tracker.mark_activated(now):
            self.failsafe_logger.error(
                "Failsafe V2 restart was blocked because its activation could not be persisted."
            )
            return
        self.failsafe_logger.critical(
            "Failsafe V2 activated: %d unique failsafes in the rolling 60-minute window.",
            self.tracker.count,
        )
        self.controller.log_memory_snapshot("failsafe_v2_activation")
        self.restart_logger.warning(
            "Automatic Failsafe V2 recovery requested after %d failsafes.",
            self.tracker.count,
        )
        try:
            result = await self.controller.restart(automatic=True)
        except Exception:
            self.restart_logger.exception("Failsafe V2 restart raised an exception.")
            return
        if result.ok:
            self.restart_logger.info("Failsafe V2 recovery succeeded: %s", result.message)
        else:
            self.restart_logger.error("Failsafe V2 recovery failed: %s", result.message)

    async def _sample_memory(self, reason: str) -> None:
        memory = await asyncio.to_thread(read_roblox_memory)
        private_bytes = memory["private_bytes"]
        working_set_bytes = memory["working_set_bytes"]
        measured_bytes = (
            private_bytes if private_bytes is not None else working_set_bytes
        )
        level = None
        if measured_bytes is not None:
            if measured_bytes >= CRITICAL_BYTES:
                level = "critical"
            elif measured_bytes >= WARNING_BYTES:
                level = "warning"

        self.performance_logger.info(
            "Roblox memory sample: reason=%s alert_level=%s pids=%s "
            "private_bytes=%s working_set_bytes=%s total_ram_bytes=%s "
            "available_ram_bytes=%s",
            reason,
            level or "none",
            ",".join(str(pid) for pid in memory["pids"]) or "N/A",
            _bytes_text(private_bytes),
            _bytes_text(working_set_bytes),
            _bytes_text(memory["total_ram_bytes"]),
            _bytes_text(memory["available_ram_bytes"]),
        )
        if level == self._memory_alert_level:
            return
        self._memory_alert_level = level
        self._save_memory_alert_level(level)
        if level is None:
            return

        self.performance_logger.warning(
            "Roblox memory %s threshold reached; bytes=%s.",
            level,
            measured_bytes,
        )
        try:
            response = await self.ipc.request(
                "performance_warning",
                timeout=self.controller.config.macro.command_timeout_seconds,
                extra={
                    "severity": level,
                    "private_bytes": str(private_bytes or 0),
                    "working_set_bytes": str(working_set_bytes or 0),
                },
            )
            if not response.get("ok"):
                self.performance_logger.error(
                    "AHK webhook memory alert failed: %s", response.get("error")
                )
        except IPCError:
            self.performance_logger.exception(
                "Could not relay Roblox memory alert to the macro webhook."
            )
        try:
            delivered = await self.bot.send_memory_alert(level, memory)
            if not delivered:
                self.performance_logger.error(
                    "Discord did not accept the %s Roblox memory alert.", level
                )
        except Exception:
            self.performance_logger.exception(
                "Could not send Roblox memory alert through Discord."
            )
