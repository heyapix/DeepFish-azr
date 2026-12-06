"""Configuration loading for the DeepFish Discord bot.

Secrets live in .env or the process environment.  config.json contains only
non-secret settings such as the authorized Discord user IDs and macro paths.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class ConfigError(RuntimeError):
    """Raised when configuration is missing or unsafe."""


@dataclass(frozen=True)
class DiscordConfig:
    token: str
    authorized_user_ids: frozenset[int]
    guild_id: int | None
    response_ephemeral: bool
    sync_commands_on_start: bool
    alert_channel_id: int | None = None


@dataclass(frozen=True)
class MacroConfig:
    script_path: Path
    ahk_executable: Path | None
    process_names: tuple[str, ...]
    startup_timeout_seconds: float
    command_timeout_seconds: float
    screenshot_timeout_seconds: float
    stats_refresh_seconds: int
    enable_stats_refresh: bool


@dataclass(frozen=True)
class IPCConfig:
    root: Path


@dataclass(frozen=True)
class LoggingConfig:
    level: str
    file: Path


@dataclass(frozen=True)
class AppConfig:
    project_root: Path
    config_path: Path
    discord: DiscordConfig
    macro: MacroConfig
    ipc: IPCConfig
    logging: LoggingConfig


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _as_float(value: Any, default: float, minimum: float = 0.1) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = default
    return max(minimum, number)


def _as_int(value: Any, default: int, minimum: int = 0) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        number = default
    return max(minimum, number)


def _as_path(value: Any, default: Path, base: Path) -> Path:
    raw = str(value).strip() if value is not None else ""
    if not raw:
        return default
    expanded = os.path.expandvars(os.path.expanduser(raw))
    path = Path(expanded)
    if not path.is_absolute():
        path = base / path
    return path.resolve()


def _parse_ids(values: Iterable[Any]) -> frozenset[int]:
    ids: set[int] = set()
    for value in values:
        try:
            ids.add(int(str(value).strip()))
        except (TypeError, ValueError):
            continue
    return frozenset(ids)


def _load_json(path: Path) -> dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except FileNotFoundError as exc:
        raise ConfigError(
            f"Configuration file not found: {path}\n"
            "Copy config.example.json to config.json and fill it in."
        ) from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a JSON object.")
    return data


def _resolve_ahk_executable(raw: Any, base: Path) -> Path | None:
    text = str(raw).strip() if raw is not None else ""
    if not text:
        return None
    path = _as_path(text, base / "AutoHotkeyU64.exe", base)
    name = path.name.lower()
    if not name.startswith("autohotkey") or path.suffix.lower() != ".exe":
        raise ConfigError(
            "macro.ahk_executable must point to an AutoHotkey executable "
            "(for example AutoHotkeyU64.exe)."
        )
    return path


def load_config(config_path: str | Path | None = None) -> AppConfig:
    """Load config.json and the Discord token from the environment."""

    # Imported lazily so config can be imported by tests without dotenv.
    try:
        from dotenv import load_dotenv

        load_dotenv(PROJECT_ROOT / ".env", override=False)
    except ImportError:
        pass

    if config_path is None:
        config_path = os.getenv("DEEP_FISH_BOT_CONFIG") or str(PROJECT_ROOT / "config.json")
    path = Path(config_path)
    if not path.is_absolute():
        path = (PROJECT_ROOT / path).resolve()
    data = _load_json(path)

    token = (os.getenv("DISCORD_TOKEN") or "").strip()
    if not token:
        raise ConfigError(
            "DISCORD_TOKEN is not set. Put it in .env (never in config.json) "
            "or set it in the environment before starting the bot."
        )

    discord_data = data.get("discord") or {}
    macro_data = data.get("macro") or {}
    ipc_data = data.get("ipc") or {}
    logging_data = data.get("logging") or {}

    authorized = _parse_ids(discord_data.get("authorized_user_ids") or [])
    guild_raw = discord_data.get("guild_id")
    guild_id: int | None
    if guild_raw in (None, "", 0, "0"):
        guild_id = None
    else:
        try:
            guild_id = int(guild_raw)
        except (TypeError, ValueError) as exc:
            raise ConfigError("discord.guild_id must be a Discord server ID or null.") from exc

    alert_raw = discord_data.get("alert_channel_id")
    alert_channel_id: int | None
    if alert_raw in (None, "", 0, "0"):
        alert_channel_id = None
    else:
        try:
            alert_channel_id = int(alert_raw)
        except (TypeError, ValueError) as exc:
            raise ConfigError(
                "discord.alert_channel_id must be a Discord channel ID or null."
            ) from exc

    script_path = _as_path(
        macro_data.get("script_path", r"D:\All macros\Cursor\cfischmacro.ahk"),
        PROJECT_ROOT / "cfischmacro.ahk",
        path.parent,
    )
    if script_path.suffix.lower() != ".ahk":
        raise ConfigError("macro.script_path must point to an .ahk file.")

    ahk_executable = _resolve_ahk_executable(macro_data.get("ahk_executable"), path.parent)

    process_names_raw = macro_data.get("process_names") or [
        "AutoHotkey.exe",
        "AutoHotkeyU64.exe",
        "AutoHotkeyU32.exe",
        "AutoHotkeyA32.exe",
    ]
    process_names = tuple(
        str(name).strip().lower() for name in process_names_raw if str(name).strip()
    )
    if not process_names:
        raise ConfigError("macro.process_names must contain at least one executable name.")

    ipc_root = _as_path(
        ipc_data.get("root", r"%TEMP%\DeepFishControl\ipc"),
        PROJECT_ROOT / "runtime" / "ipc",
        path.parent,
    )

    log_default = PROJECT_ROOT / "logs" / "deepfish-bot.log"
    log_file = _as_path(logging_data.get("file", str(log_default)), log_default, path.parent)

    return AppConfig(
        project_root=PROJECT_ROOT,
        config_path=path,
        discord=DiscordConfig(
            token=token,
            authorized_user_ids=authorized,
            guild_id=guild_id,
            response_ephemeral=_as_bool(discord_data.get("response_ephemeral"), True),
            sync_commands_on_start=_as_bool(
                discord_data.get("sync_commands_on_start"), True
            ),
            alert_channel_id=alert_channel_id,
        ),
        macro=MacroConfig(
            script_path=script_path,
            ahk_executable=ahk_executable,
            process_names=process_names,
            startup_timeout_seconds=_as_float(
                macro_data.get("startup_timeout_seconds"), 30.0, 5.0
            ),
            command_timeout_seconds=_as_float(
                macro_data.get("command_timeout_seconds"), 3.0, 1.0
            ),
            screenshot_timeout_seconds=_as_float(
                macro_data.get("screenshot_timeout_seconds"), 35.0, 10.0
            ),
            stats_refresh_seconds=_as_int(
                macro_data.get("stats_refresh_seconds"), 120, 0
            ),
            enable_stats_refresh=_as_bool(
                macro_data.get("enable_stats_refresh"), True
            ),
        ),
        ipc=IPCConfig(root=ipc_root),
        logging=LoggingConfig(
            level=str(logging_data.get("level", "INFO")).upper(),
            file=log_file,
        ),
    )
