"""Entry point for the DeepFish Discord bot.

Usage:
    python -m deepfish_bot                 # run the bot
    python -m deepfish_bot --register      # sync slash commands and exit
    python -m deepfish_bot --check         # local diagnostics, no Discord login

Secrets are read from DISCORD_TOKEN in .env or the environment.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

import discord

from .bot import DeepFishBot
from .config import AppConfig, ConfigError, load_config
from .embeds import plain_status_text
from .ipc import IPCError

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOCK_FILE = PROJECT_ROOT / "deepfish-bot.lock"


def _configure_console_encoding() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="backslashreplace")


class AlreadyRunning(RuntimeError):
    pass


class SingletonLock:
    """Keep two bot processes from controlling the same macro at once."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.handle = None

    def __enter__(self) -> "SingletonLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                if self.handle.read(1) == b"":
                    self.handle.write(b"0")
                    self.handle.flush()
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self.handle.close()
            self.handle = None
            raise AlreadyRunning(
                "Another DeepFish bot instance is already using this directory."
            ) from exc
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self.handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt

                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self.handle.close()
            self.handle = None


class AppendEachEmitHandler(logging.Handler):
    """Append one record at a time so the AHK macro can share these log files."""

    def __init__(self, path: Path) -> None:
        super().__init__()
        self.path = path
        self.terminator = "\n"

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
            with self.path.open("a", encoding="utf-8", newline="") as handle:
                handle.write(message + self.terminator)
        except Exception:
            self.handleError(record)


def setup_logging(config: AppConfig, level_override: str | None = None) -> None:
    level_name = (level_override or config.logging.level or "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logger = logging.getLogger("deepfish_bot")
    logger.setLevel(level)
    logger.propagate = False
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
    )
    if not logger.handlers:
        console = logging.StreamHandler()
        console.setFormatter(formatter)
        logger.addHandler(console)

        try:
            config.logging.file.parent.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                config.logging.file,
                maxBytes=2_000_000,
                backupCount=3,
                encoding="utf-8",
            )
            file_handler.setFormatter(formatter)
            logger.addHandler(file_handler)
        except OSError as exc:
            logger.warning("Could not open log file %s: %s", config.logging.file, exc)

    persistent_dir = config.macro.script_path.parent / "logs"
    for name in (
        "failsafe",
        "restart",
        "performance",
    ):
        child = logging.getLogger(f"deepfish_bot.{name}")
        child.setLevel(logging.INFO)
        child.propagate = True
        if any(
            getattr(handler, "_deepfish_target", None)
            == persistent_dir / f"{name}.log"
            for handler in child.handlers
        ):
            continue
        try:
            persistent_dir.mkdir(parents=True, exist_ok=True)
            target = persistent_dir / f"{name}.log"
            handler = AppendEachEmitHandler(target)
            handler.setFormatter(formatter)
            handler._deepfish_target = target
            child.addHandler(handler)
        except OSError as exc:
            logger.warning(
                "Could not open persistent %s log in %s: %s",
                name,
                persistent_dir,
                exc,
            )

    logging.getLogger("discord").setLevel(logging.WARNING)
    logging.getLogger("discord.http").setLevel(logging.WARNING)
    logging.getLogger("aiohttp").setLevel(logging.WARNING)


def _print_config_summary(config: AppConfig) -> None:
    logger = logging.getLogger("deepfish_bot")
    logger.info("Config: %s", config.config_path)
    logger.info("Macro script: %s", config.macro.script_path)
    logger.info("IPC root: %s", config.ipc.root)
    logger.info("Authorized user IDs: %d", len(config.discord.authorized_user_ids))
    logger.info(
        "Command scope: %s",
        f"guild {config.discord.guild_id}"
        if config.discord.guild_id
        else "global (may take up to an hour to appear)",
    )


async def _run_check(config: AppConfig) -> int:
    bot = DeepFishBot(config)
    await bot.ipc.prepare_async()
    status = await bot.controller.status()
    print(plain_status_text(status))
    print(f"config={config.config_path}")
    print(f"script_path={config.macro.script_path}")
    print(f"ipc_root={config.ipc.root}")
    print(f"ipc_token_file={bot.ipc.token_file}")
    print(f"authorized_user_ids={sorted(config.discord.authorized_user_ids)}")
    print(
        "ahk_executable="
        f"{bot.controller._resolve_ahk_executable()}"  # diagnostic only
    )
    return 0


async def _run_register(config: AppConfig) -> int:
    bot = DeepFishBot(config)
    await bot.ipc.prepare_async()
    await bot.login(config.discord.token)
    try:
        synced = await bot.sync_commands()
        scope = (
            f"guild {config.discord.guild_id}"
            if config.discord.guild_id
            else "global"
        )
        print(f"Registered {len(synced)} slash commands for {scope}.")
        for command in synced:
            print(f"  /{command.name}: {command.description}")
    finally:
        await bot.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    _configure_console_encoding()
    parser = argparse.ArgumentParser(description="DeepFish Discord control bot")
    parser.add_argument(
        "--config",
        help="Path to config.json (default: DEEP_FISH_BOT_CONFIG or ./config.json)",
    )
    parser.add_argument(
        "--register",
        action="store_true",
        help="Register/sync slash commands with Discord and exit.",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Show local IPC/macro diagnostics without logging in to Discord.",
    )
    parser.add_argument(
        "--log-level",
        help="Override the configured log level (DEBUG, INFO, WARNING, ERROR).",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    setup_logging(config, args.log_level)
    logger = logging.getLogger("deepfish_bot")
    _print_config_summary(config)

    if args.check:
        try:
            return asyncio.run(_run_check(config))
        except (IPCError, OSError) as exc:
            logger.exception("Local check failed")
            print(f"Check failed: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:  # diagnostics should explain, not traceback silently
            logger.exception("Local check failed")
            print(f"Check failed: {exc}", file=sys.stderr)
            return 1

    if args.register:
        try:
            return asyncio.run(_run_register(config))
        except discord.LoginFailure as exc:
            logger.error("Discord rejected the bot token: %s", exc)
            return 3
        except discord.HTTPException as exc:
            logger.exception("Discord API error while registering commands")
            print(f"Discord command registration failed: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            logger.exception("Command registration failed")
            print(f"Command registration failed: {exc}", file=sys.stderr)
            return 1

    try:
        with SingletonLock(LOCK_FILE):
            bot = DeepFishBot(config)
            try:
                bot.run(config.discord.token, reconnect=True, log_handler=None)
            finally:
                logger.info("DeepFish bot stopped.")
    except AlreadyRunning as exc:
        logger.error("%s", exc)
        print(str(exc), file=sys.stderr)
        return 4
    except discord.LoginFailure:
        logger.error("Discord rejected the bot token. Check DISCORD_TOKEN in .env.")
        return 3
    except KeyboardInterrupt:
        logger.info("Interrupted by user.")
        return 0
    except Exception:
        logger.exception("Bot crashed")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
