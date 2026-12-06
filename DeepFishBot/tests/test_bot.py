from __future__ import annotations

import asyncio
import logging
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from deepfish_bot.bot import DeepFishBot
from deepfish_bot.config import (
    AppConfig,
    DiscordConfig,
    IPCConfig,
    LoggingConfig,
    MacroConfig,
)
from deepfish_bot.embeds import status_embed
from deepfish_bot.__main__ import AppendEachEmitHandler
from deepfish_bot.ipc import DeepFishIPC, IPCError
from deepfish_bot.macro_controller import (
    ActionResult,
    InventoryResult,
    MacroProcess,
    MacroStatus,
    ScreenshotResult,
)
from deepfish_bot.monitoring import (
    DeepFishMonitor,
    RollingFailsafeTracker,
    WARNING_BYTES,
)
from deepfish_bot.sentry import (
    ProcessEntry,
    build_process_embed,
    list_processes_sync,
)
from deepfish_bot.sentry_state import (
    SentryActionResult,
    SentryState,
    SentryStateStore,
)


def build_config(ipc_root: Path) -> AppConfig:
    project_root = Path(__file__).resolve().parents[1]
    return AppConfig(
        project_root=project_root,
        config_path=project_root / "config.json",
        discord=DiscordConfig(
            token="test-token-not-a-credential",
            authorized_user_ids=frozenset({42}),
            guild_id=1234,
            response_ephemeral=True,
            sync_commands_on_start=False,
        ),
        macro=MacroConfig(
            script_path=Path(r"D:\All macros\Cursor\cfischmacro.ahk"),
            ahk_executable=None,
            process_names=("autohotkeyu64.exe",),
            startup_timeout_seconds=5,
            command_timeout_seconds=1,
            screenshot_timeout_seconds=10,
            stats_refresh_seconds=120,
            enable_stats_refresh=False,
        ),
        ipc=IPCConfig(root=ipc_root),
        logging=LoggingConfig(level="CRITICAL", file=project_root / "test.log"),
    )


def stopped_status() -> MacroStatus:
    return MacroStatus.not_running(roblox_running=False)


def running_status() -> MacroStatus:
    return MacroStatus.from_ipc(
        {
            "macro_running": True,
            "session_state": "running",
            "roblox_running": True,
            "pid": 123,
        },
        None,
        fallback_roblox=False,
    )


class BotCommandTests(unittest.IsolatedAsyncioTestCase):
    async def test_all_commands_are_nested_under_deepfish(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory)))
            self.addAsyncCleanup(bot.close)
            self.assertEqual(
                {command.name for command in bot.tree.get_commands()},
                {"deepfish"},
            )
            group = bot.tree.get_command("deepfish")
            self.assertIsNotNone(group)
            self.assertEqual(
                {command.name for command in group.commands},
                {"status", "ss", "macrostart", "macroend", "sentry"},
            )
            sentry = group.get_command("sentry")
            self.assertIsNotNone(sentry)
            self.assertEqual(
                {command.name for command in sentry.commands},
                {"toggle", "ss", "listprocesses", "securemacro"},
            )

    async def test_inventory_pauses_toggles_screenshots_closes_and_resumes(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory) / "ipc"))
            self.addAsyncCleanup(bot.close)
            image = Path(directory) / "inventory.jpg"
            image.write_bytes(b"x" * 2048)
            bot.controller.status = AsyncMock(
                side_effect=[running_status(), running_status()]
            )
            bot.controller.pause = AsyncMock(
                return_value=ActionResult(True, "pause", "paused", running_status())
            )
            bot.controller.start = AsyncMock(
                return_value=ActionResult(True, "resume", "resumed", running_status())
            )
            bot.controller.ipc.request = AsyncMock(return_value={"ok": True})
            bot.controller._request_screenshot = AsyncMock(
                return_value=ScreenshotResult(
                    True,
                    None,
                    image,
                    running_status(),
                    datetime.now(timezone.utc),
                )
            )

            with patch("deepfish_bot.macro_controller.asyncio.sleep", new=AsyncMock()):
                result = await bot.controller.inventory()

            self.assertTrue(result.ok)
            self.assertEqual(result.message, "Inventory captured; fishing resumed and confirmed.")
            bot.controller.pause.assert_awaited_once_with(_from_inventory=True)
            self.assertEqual(bot.controller.ipc.request.await_count, 2)
            bot.controller._request_screenshot.assert_awaited_once_with(ocr=False)
            bot.controller.start.assert_awaited_once_with(_from_inventory=True)

    async def test_stop_cancelling_inventory_does_not_resume(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory) / "ipc"))
            self.addAsyncCleanup(bot.close)
            entered_sleep = asyncio.Event()
            finish_sleep = asyncio.Event()

            async def pause_until_cancelled(_: float) -> None:
                entered_sleep.set()
                await finish_sleep.wait()

            bot.controller.status = AsyncMock(
                side_effect=[running_status(), stopped_status()]
            )
            bot.controller.pause = AsyncMock(
                return_value=ActionResult(True, "pause", "paused", running_status())
            )
            bot.controller.start = AsyncMock()
            bot.controller.ipc.request = AsyncMock(return_value={"ok": True})
            bot.controller._request_screenshot = AsyncMock()

            with patch(
                "deepfish_bot.macro_controller.asyncio.sleep",
                new=pause_until_cancelled,
            ):
                pending = asyncio.create_task(bot.controller.inventory())
                await entered_sleep.wait()
                bot.controller.cancel_inventory()
                finish_sleep.set()
                result = await pending

            self.assertFalse(result.ok)
            self.assertIn("was not resumed", result.message)
            bot.controller.start.assert_not_awaited()
            bot.controller._request_screenshot.assert_not_awaited()
            self.assertEqual(bot.controller.ipc.request.await_count, 2)

    async def test_restart_cancelling_inventory_restores_previous_session(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory) / "ipc"))
            self.addAsyncCleanup(bot.close)
            entered_sleep = asyncio.Event()
            finish_sleep = asyncio.Event()

            async def pause_until_cancelled(_: float) -> None:
                entered_sleep.set()
                await finish_sleep.wait()

            bot.controller.status = AsyncMock(
                side_effect=[running_status(), running_status()]
            )
            bot.controller.pause = AsyncMock(
                return_value=ActionResult(True, "pause", "paused", running_status())
            )
            bot.controller.start = AsyncMock(
                return_value=ActionResult(True, "resume", "resumed", running_status())
            )
            bot.controller.ipc.request = AsyncMock(return_value={"ok": True})
            bot.controller._request_screenshot = AsyncMock()

            with patch(
                "deepfish_bot.macro_controller.asyncio.sleep",
                new=pause_until_cancelled,
            ):
                pending = asyncio.create_task(bot.controller.inventory())
                await entered_sleep.wait()
                bot.controller.cancel_inventory(resume_after=True)
                finish_sleep.set()
                result = await pending

            self.assertFalse(result.ok)
            self.assertIn("fishing resumed and confirmed", result.message)
            bot.controller.start.assert_awaited_once_with(_from_inventory=True)
            self.assertEqual(bot.controller.ipc.request.await_count, 2)

    async def test_only_configured_users_are_authorized(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory)))
            self.addAsyncCleanup(bot.close)
            self.assertTrue(
                bot.is_authorized(SimpleNamespace(user=SimpleNamespace(id=42)))
            )
            self.assertFalse(
                bot.is_authorized(SimpleNamespace(user=SimpleNamespace(id=7)))
            )

    async def test_unauthorized_user_gets_private_denial(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory)))
            self.addAsyncCleanup(bot.close)
            response = SimpleNamespace(send_message=AsyncMock())
            interaction = SimpleNamespace(
                user=SimpleNamespace(id=7),
                command=SimpleNamespace(name="status"),
                guild_id=1234,
                channel_id=5678,
                response=response,
            )
            self.assertFalse(await bot.require_authorized(interaction))
            response.send_message.assert_awaited_once()
            self.assertTrue(response.send_message.await_args.kwargs["ephemeral"])

    async def test_start_does_not_launch_a_duplicate_session(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory)))
            self.addAsyncCleanup(bot.close)
            process = MacroProcess(
                pid=123,
                name="AutoHotkeyU64.exe",
                exe=None,
                cmdline=(r"D:\All macros\Cursor\cfischmacro.ahk",),
                create_time=1,
            )
            bot.controller.find_processes = AsyncMock(return_value=[process])
            bot.controller._ipc_status = AsyncMock(
                return_value={"macro_running": True, "pid": 123}
            )
            bot.controller.detect_roblox = AsyncMock(return_value=True)

            result = await bot.controller.start()

            self.assertTrue(result.ok)
            self.assertEqual(result.state, "already_running")
            bot.controller.find_processes.assert_awaited_once()

    async def test_restart_cooldown_prevents_duplicate_restarts(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory) / "ipc"))
            self.addAsyncCleanup(bot.close)
            bot.controller._restart_state_path = Path(directory) / "restart.json"
            bot.controller.log_memory_snapshot = Mock(return_value={})
            bot.controller._restart_configured_macro = AsyncMock(
                return_value=ActionResult(True, "restarted", "restarted")
            )

            first = await bot.controller.restart()
            second = await bot.controller.restart()

            self.assertTrue(first.ok)
            self.assertEqual(second.state, "cooldown")
            bot.controller._restart_configured_macro.assert_awaited_once()

    async def test_automatic_restart_stops_after_three_recent_failures(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory) / "ipc"))
            self.addAsyncCleanup(bot.close)
            bot.controller._restart_state_path = Path(directory) / "restart.json"
            now = datetime.now(timezone.utc)
            state = {
                "attempts": [
                    {
                        "timestamp": (now - timedelta(seconds=70 + index * 90)).isoformat(),
                        "automatic": True,
                        "result": "failed",
                    }
                    for index in range(3)
                ]
            }
            self.assertTrue(bot.controller._write_restart_state(state))
            bot.controller._restart_configured_macro = AsyncMock()

            result = await bot.controller.restart(automatic=True)

            self.assertEqual(result.state, "restart_limit")
            bot.controller._restart_configured_macro.assert_not_awaited()

    async def test_unreadable_restart_guard_prevents_restarting(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory) / "ipc"))
            self.addAsyncCleanup(bot.close)
            bot.controller._restart_state_path = Path(directory) / "restart.json"
            bot.controller._restart_state_path.write_text("{broken", encoding="utf-8")
            bot.controller._restart_configured_macro = AsyncMock()

            result = await bot.controller.restart()

            self.assertFalse(result.ok)
            self.assertIn("protection state", result.message)
            bot.controller._restart_configured_macro.assert_not_awaited()

    async def test_stop_reports_already_stopped_without_process_termination(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory)))
            self.addAsyncCleanup(bot.close)
            process = MacroProcess(
                pid=123,
                name="AutoHotkeyU64.exe",
                exe=None,
                cmdline=(r"D:\All macros\Cursor\cfischmacro.ahk",),
                create_time=1,
            )
            bot.controller.find_processes = AsyncMock(return_value=[process])
            bot.controller._ipc_status = AsyncMock(
                return_value={"macro_running": False, "pid": 123}
            )
            bot.controller.detect_roblox = AsyncMock(return_value=True)
            bot.ipc.request = AsyncMock()

            result = await bot.controller.stop()

            self.assertTrue(result.ok)
            self.assertEqual(result.state, "already_stopped")
            bot.ipc.request.assert_not_awaited()

    async def test_screenshot_reports_macro_not_running(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory)))
            self.addAsyncCleanup(bot.close)
            bot.controller.find_processes = AsyncMock(return_value=[])

            result = await bot.controller.screenshot()

            self.assertFalse(result.ok)
            self.assertIn("not running", result.error)

    async def test_screenshot_reports_roblox_window_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory)))
            self.addAsyncCleanup(bot.close)
            bot.controller.find_processes = AsyncMock(
                return_value=[
                    MacroProcess(
                        pid=123,
                        name="AutoHotkeyU64.exe",
                        exe=None,
                        cmdline=(r"D:\All macros\Cursor\cfischmacro.ahk",),
                        create_time=1,
                    )
                ]
            )
            bot.controller.detect_roblox = AsyncMock(return_value=False)

            result = await bot.controller.screenshot()

            self.assertFalse(result.ok)
            self.assertIn("Roblox", result.error)

    async def test_screenshot_command_closes_attachment_before_deleting_capture(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bot = DeepFishBot(build_config(root / "ipc"))
            self.addAsyncCleanup(bot.close)
            screenshot_path = root / "capture.jpg"
            screenshot_path.write_bytes(b"x" * 2048)
            bot.controller.screenshot = AsyncMock(
                return_value=ScreenshotResult(
                    ok=True,
                    error=None,
                    path=screenshot_path,
                    status=stopped_status(),
                    captured_at=datetime.now(timezone.utc),
                )
            )
            interaction = SimpleNamespace(
                user=SimpleNamespace(id=42),
                response=SimpleNamespace(defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )

            command = bot.tree.get_command("deepfish").get_command("ss")
            self.assertIsNotNone(command)
            await command.callback(interaction)

            interaction.followup.send.assert_awaited_once()
            attachment = interaction.followup.send.await_args.kwargs["file"]
            self.assertTrue(attachment.fp.closed)
            self.assertFalse(screenshot_path.exists())

    async def test_sentry_commands_require_authorization(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory)))
            self.addAsyncCleanup(bot.close)
            bot.require_authorized = AsyncMock(return_value=False)
            bot.controller.get_sentry_state = AsyncMock()
            bot.controller.set_sentry_mode = AsyncMock()
            command = (
                bot.tree.get_command("deepfish")
                .get_command("sentry")
                .get_command("toggle")
            )
            interaction = SimpleNamespace(user=SimpleNamespace(id=7))

            await command.callback(interaction)

            bot.controller.get_sentry_state.assert_not_awaited()
            bot.controller.set_sentry_mode.assert_not_awaited()

    async def test_sentry_toggle_command_sends_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory)))
            self.addAsyncCleanup(bot.close)
            bot.require_authorized = AsyncMock(return_value=True)
            bot.controller.get_sentry_state = AsyncMock(
                return_value=SentryState(False, False, True, "macro")
            )
            applied = SentryState(True, False, True, "macro")
            bot.controller.set_sentry_mode = AsyncMock(
                return_value=SentryActionResult(
                    True, True, "Sentry Mode is now ON.", applied
                )
            )
            interaction = SimpleNamespace(
                user=SimpleNamespace(id=42),
                response=SimpleNamespace(defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )

            command = (
                bot.tree.get_command("deepfish")
                .get_command("sentry")
                .get_command("toggle")
            )
            await command.callback(interaction)

            bot.controller.set_sentry_mode.assert_awaited_once_with(True)
            interaction.followup.send.assert_awaited_once()
            kwargs = interaction.followup.send.await_args.kwargs
            self.assertIn("embed", kwargs)
            self.assertIn("Sentry", kwargs["embed"].title)

    async def test_sentry_state_store_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "sentry.json"
            store = SentryStateStore(path, logging.getLogger("test.sentry"))
            self.assertEqual(store.read(), (False, False))
            self.assertTrue(store.write(True, True))
            self.assertEqual(store.read(), (True, True))
            self.assertTrue(path.exists())

    async def test_sentry_toggle_cannot_change_state_without_macro(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory) / "ipc"))
            self.addAsyncCleanup(bot.close)
            bot.controller._sentry_store = SentryStateStore(
                Path(directory) / "sentry.json", logging.getLogger("test.sentry")
            )
            bot.controller._ipc_status = AsyncMock(return_value=None)
            bot.controller.ipc.request = AsyncMock()

            result = await bot.controller.set_sentry_mode(True)

            self.assertFalse(result.ok)
            self.assertFalse(result.applied)
            self.assertIn("not responding", result.message)
            bot.controller.ipc.request.assert_not_awaited()

    async def test_sentry_toggle_is_applied_and_cached(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory) / "ipc"))
            self.addAsyncCleanup(bot.close)
            store = SentryStateStore(
                Path(directory) / "sentry.json", logging.getLogger("test.sentry")
            )
            bot.controller._sentry_store = store
            bot.controller._ipc_status = AsyncMock(
                side_effect=[
                    {"sentry_mode": False, "secure_macro": False},
                    {"sentry_mode": True, "secure_macro": False},
                ]
            )
            bot.controller.ipc.request = AsyncMock(
                return_value={"ok": True, "data": {"sentry_mode": True}}
            )

            result = await bot.controller.set_sentry_mode(True)

            self.assertTrue(result.ok)
            self.assertTrue(result.applied)
            self.assertTrue(result.state.sentry_mode)
            args, kwargs = bot.controller.ipc.request.await_args
            self.assertEqual(args[0], "sentry_set")
            self.assertEqual(kwargs["extra"], {"enabled": "1"})
            self.assertEqual(store.read(), (True, False))

    async def test_securemacro_toggle_is_applied_and_cached(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory) / "ipc"))
            self.addAsyncCleanup(bot.close)
            store = SentryStateStore(
                Path(directory) / "sentry.json", logging.getLogger("test.sentry")
            )
            bot.controller._sentry_store = store
            bot.controller._ipc_status = AsyncMock(
                side_effect=[
                    {"sentry_mode": False, "secure_macro": False},
                    {"sentry_mode": False, "secure_macro": True},
                ]
            )
            bot.controller.ipc.request = AsyncMock(
                return_value={"ok": True, "data": {"secure_macro": True}}
            )

            result = await bot.controller.set_secure_macro(True)

            self.assertTrue(result.ok)
            self.assertTrue(result.applied)
            self.assertTrue(result.state.secure_macro)
            args, kwargs = bot.controller.ipc.request.await_args
            self.assertEqual(args[0], "securemacro_set")
            self.assertEqual(kwargs["extra"], {"enabled": "1"})
            self.assertEqual(store.read(), (False, True))

    async def test_sentry_state_falls_back_to_cache(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory) / "ipc"))
            self.addAsyncCleanup(bot.close)
            store = SentryStateStore(
                Path(directory) / "sentry.json", logging.getLogger("test.sentry")
            )
            store.write(True, True)
            bot.controller._sentry_store = store
            bot.controller._ipc_status = AsyncMock(return_value=None)

            state = await bot.controller.get_sentry_state()

            self.assertTrue(state.sentry_mode)
            self.assertTrue(state.secure_macro)
            self.assertFalse(state.macro_responding)
            self.assertEqual(state.source, "cache")

    async def test_sentry_desktop_screenshot_uses_desktop_action(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory) / "ipc"))
            self.addAsyncCleanup(bot.close)
            process = MacroProcess(
                pid=123,
                name="AutoHotkeyU64.exe",
                exe=None,
                cmdline=(r"D:\All macros\Cursor\cfischmacro.ahk",),
                create_time=1,
            )
            bot.controller.find_processes = AsyncMock(return_value=[process])
            bot.controller._ipc_status = AsyncMock(
                return_value={"macro_running": False}
            )
            bot.controller._request_screenshot = AsyncMock(
                return_value=ScreenshotResult(
                    True,
                    None,
                    Path(directory) / "desktop.jpg",
                    stopped_status(),
                    datetime.now(timezone.utc),
                )
            )

            result = await bot.controller.sentry_screenshot(desktop=True)

            self.assertTrue(result.ok)
            bot.controller._request_screenshot.assert_awaited_once_with(
                ocr=False, desktop=True
            )

    async def test_sentry_screenshot_uses_roblox_when_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            bot = DeepFishBot(build_config(Path(directory) / "ipc"))
            self.addAsyncCleanup(bot.close)
            bot.controller.screenshot = AsyncMock(
                return_value=ScreenshotResult(
                    False, "roblox only", None, None, None
                )
            )

            result = await bot.controller.sentry_screenshot(desktop=False)

            self.assertFalse(result.ok)
            bot.controller.screenshot.assert_awaited_once_with()

    async def test_macro_status_parses_sentry_flags(self) -> None:
        status = MacroStatus.from_ipc(
            {
                "macro_running": False,
                "roblox_running": True,
                "sentry_mode": True,
                "secure_macro": True,
            },
            None,
            fallback_roblox=False,
        )
        self.assertTrue(status.sentry_mode)
        self.assertTrue(status.secure_macro)

    async def test_process_listing_includes_the_current_process(self) -> None:
        entries = list_processes_sync()
        self.assertTrue(entries)
        self.assertTrue(any(entry.pid == os.getpid() for entry in entries))

    async def test_process_list_embed_paginates(self) -> None:
        entries = [
            ProcessEntry(
                pid=index,
                name=f"proc{index}.exe",
                exe=rf"C:\Apps\proc{index}.exe",
                rss_bytes=(100 - index) * 1024 * 1024,
                cpu_percent=float(index),
            )
            for index in range(25)
        ]
        first = build_process_embed(entries, page=0, per_page=10)
        last = build_process_embed(entries, page=2, per_page=10)
        self.assertIn("Page 1/3", first.footer.text)
        self.assertIn("25 processes", first.footer.text)
        self.assertIn("Page 3/3", last.footer.text)
        self.assertIn("proc0.exe", first.description)
        self.assertIn("proc24.exe", last.description)

    async def test_status_embed_preserves_unicode_and_unknown_statistics(self) -> None:
        embed = status_embed(stopped_status())
        self.assertIn("🐟", embed.title)
        fields = {field.name: field.value for field in embed.fields}
        self.assertEqual(fields["Coins"], "Unavailable")
        self.assertEqual(fields["Last Stats Update"], "Unavailable")

    async def test_status_embed_distinguishes_running_and_stopped_sessions(self) -> None:
        running = MacroStatus.from_ipc(
            {"macro_running": True, "roblox_running": True, "coins": "100 C$"},
            None,
            fallback_roblox=False,
        )
        stopped = MacroStatus.from_ipc(
            {"macro_running": False, "roblox_running": True, "coins": "100 C$"},
            None,
            fallback_roblox=False,
        )
        running_fields = {field.name: field.value for field in status_embed(running).fields}
        stopped_fields = {field.name: field.value for field in status_embed(stopped).fields}
        self.assertEqual(running_fields["Macro"], "🟢 Running")
        self.assertEqual(stopped_fields["Macro"], "🔴 Stopped")

    async def test_playtime_uses_numeric_duration_when_text_is_missing(self) -> None:
        status = MacroStatus.from_ipc(
            {
                "macro_running": True,
                "playtime_seconds": 3661,
                "roblox_running": True,
            },
            None,
            fallback_roblox=False,
        )
        fields = {field.name: field.value for field in status_embed(status).fields}
        self.assertEqual(fields["Playtime"], "1h 1m 1s")


class MonitoringTests(unittest.IsolatedAsyncioTestCase):
    async def test_persistent_handler_releases_shared_file_after_each_record(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "performance.log"
            handler = AppendEachEmitHandler(path)
            handler.setFormatter(logging.Formatter("%(message)s"))
            handler.emit(
                logging.LogRecord(
                    "test.performance",
                    logging.INFO,
                    __file__,
                    1,
                    "python record",
                    (),
                    None,
                )
            )
            with path.open("a", encoding="utf-8") as shared:
                shared.write("macro record\n")

            self.assertEqual(
                path.read_text(encoding="utf-8").splitlines(),
                ["python record", "macro record"],
            )

    async def test_failsafe_history_is_persistent_deduplicated_and_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "failsafe.json"
            logger = logging.getLogger("test.failsafe")
            tracker = RollingFailsafeTracker(path, logger)
            now = datetime.now(timezone.utc)
            event_id = now.strftime("%Y%m%d%H%M%S") + "_1_navigation_shake"

            self.assertTrue(tracker.add_event(event_id, now, now=now))
            self.assertFalse(tracker.add_event(event_id, now, now=now))
            restored = RollingFailsafeTracker(path, logger)
            self.assertEqual(restored.count, 1)

            self.assertEqual(restored.prune(now + timedelta(minutes=61)), 1)
            self.assertEqual(RollingFailsafeTracker(path, logger).count, 0)

    async def test_corrupt_failsafe_history_disables_automatic_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "failsafe.json"
            path.write_text("{broken", encoding="utf-8")
            tracker = RollingFailsafeTracker(
                path, logging.getLogger("test.failsafe")
            )
            now = datetime.now(timezone.utc)

            self.assertFalse(tracker.healthy)
            self.assertFalse(
                tracker.add_event(
                    now.strftime("%Y%m%d%H%M%S") + "_1_navigation_shake",
                    now,
                    now=now,
                )
            )
            self.assertFalse(tracker.activation_allowed(now))

    async def test_failsafe_event_is_preserved_when_history_cannot_be_saved(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bot = DeepFishBot(build_config(root / "ipc"))
            self.addAsyncCleanup(bot.close)
            await bot.ipc.prepare_async()
            state_path = root / "failsafe.json"
            state_path.write_text("{broken", encoding="utf-8")
            bot.controller.restart = AsyncMock()
            monitor = DeepFishMonitor(
                ipc=bot.ipc,
                controller=bot.controller,
                bot=bot,
                state_path=state_path,
                logger=logging.getLogger("test.monitor"),
                failsafe_logger=logging.getLogger("test.monitor.failsafe"),
                restart_logger=logging.getLogger("test.monitor.restart"),
                performance_logger=logging.getLogger("test.monitor.performance"),
            )
            now = datetime.now(timezone.utc).replace(microsecond=0)
            event_id = now.strftime("%Y%m%d%H%M%S") + "_1_navigation_shake"
            event_path = bot.ipc.events_dir / f"{event_id}.evt"
            event_path.write_text(
                f"id={event_id}\ntimestamp={now.isoformat()}\n"
                f"reason=navigation_shake\npid=1\ntoken={bot.ipc.token}\n",
                encoding="utf-8",
            )

            await monitor._scan_failsafe_events()

            self.assertTrue(event_path.exists())
            self.assertFalse(monitor.tracker.healthy)
            bot.controller.restart.assert_not_awaited()

    async def test_ten_authenticated_failsafes_activate_only_one_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bot = DeepFishBot(build_config(root / "ipc"))
            self.addAsyncCleanup(bot.close)
            await bot.ipc.prepare_async()
            bot.controller.restart = AsyncMock(
                return_value=ActionResult(True, "restarted", "recovered")
            )
            bot.controller.log_memory_snapshot = Mock(return_value={})
            state_path = root / "failsafe.json"
            monitor = DeepFishMonitor(
                ipc=bot.ipc,
                controller=bot.controller,
                bot=bot,
                state_path=state_path,
                logger=logging.getLogger("test.monitor"),
                failsafe_logger=logging.getLogger("test.monitor.failsafe"),
                restart_logger=logging.getLogger("test.monitor.restart"),
                performance_logger=logging.getLogger("test.monitor.performance"),
            )
            now = datetime.now(timezone.utc).replace(microsecond=0)
            for index in range(10):
                reason = "navigation_shake" if index % 2 == 0 else "minigame_timeout"
                event_id = (
                    now.strftime("%Y%m%d%H%M%S")
                    + f"_{index}_{reason}"
                )
                timestamp = now.isoformat().replace("+00:00", "Z")
                (bot.ipc.events_dir / f"{event_id}.evt").write_text(
                    f"id={event_id}\ntimestamp={timestamp}\nreason={reason}\n"
                    f"pid=1\ntoken={bot.ipc.token}\n",
                    encoding="utf-8",
                )

            await monitor._scan_failsafe_events()

            bot.controller.restart.assert_awaited_once_with(automatic=True)
            self.assertEqual(monitor.tracker.count, 10)
            self.assertFalse(list(bot.ipc.events_dir.glob("*.evt")))
            self.assertIsNotNone(monitor.tracker.last_activation)

    async def test_memory_alerts_are_thresholded_and_not_repeated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bot = DeepFishBot(build_config(root / "ipc"))
            self.addAsyncCleanup(bot.close)
            await bot.ipc.prepare_async()
            bot.controller.config = bot.config
            bot.controller.log_memory_snapshot = Mock(return_value={})
            bot.controller.ipc.request = AsyncMock(return_value={"ok": True})
            bot.send_memory_alert = AsyncMock(return_value=True)
            monitor = DeepFishMonitor(
                ipc=bot.ipc,
                controller=bot.controller,
                bot=bot,
                state_path=root / "failsafe.json",
                logger=logging.getLogger("test.monitor"),
                failsafe_logger=logging.getLogger("test.monitor.failsafe"),
                restart_logger=logging.getLogger("test.monitor.restart"),
                performance_logger=logging.getLogger("test.monitor.performance"),
            )
            warning = {
                "pids": (11,),
                "private_bytes": WARNING_BYTES + 1024,
                "working_set_bytes": 100,
                "total_ram_bytes": 8 * 1024**3,
                "available_ram_bytes": 2 * 1024**3,
            }
            critical = {**warning, "private_bytes": 4 * 1024**3 + 1}
            with patch(
                "deepfish_bot.monitoring.read_roblox_memory",
                Mock(side_effect=[warning, warning, critical]),
            ):
                await monitor._sample_memory("test")
                await monitor._sample_memory("test")
                await monitor._sample_memory("test")

            self.assertEqual(bot.controller.ipc.request.await_count, 2)
            self.assertEqual(bot.send_memory_alert.await_count, 2)
            self.assertEqual(monitor._memory_alert_level, "critical")


class IPCTests(unittest.IsolatedAsyncioTestCase):
    async def test_performance_alert_action_is_fixed_and_authenticated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ipc = DeepFishIPC(Path(directory), logging.getLogger("test.ipc"))
            await ipc.prepare_async()
            self.assertTrue(ipc.events_dir.is_dir())
            pending = asyncio.create_task(
                ipc.request(
                    "performance_warning",
                    timeout=1,
                    extra={
                        "severity": "warning",
                        "private_bytes": "100",
                        "working_set_bytes": "200",
                    },
                )
            )
            for _ in range(100):
                requests = list(ipc.requests_dir.glob("*.req"))
                if requests:
                    break
                await asyncio.sleep(0.01)
            else:
                self.fail("Performance IPC request was not written")
            request = dict(
                line.split("=", 1)
                for line in requests[0].read_text(encoding="ascii").splitlines()
            )
            self.assertEqual(request["action"], "performance_warning")
            self.assertEqual(request["token"], ipc.token)
            self.assertEqual(request["severity"], "warning")
            (ipc.responses_dir / f"{request['id']}.json").write_text(
                '{"id":"'
                + request["id"]
                + '","action":"performance_warning","ok":true,"data":{}}',
                encoding="utf-8",
            )
            self.assertTrue((await pending)["ok"])
            with self.assertRaises(IPCError):
                await ipc.request(
                    "performance_warning",
                    timeout=1,
                    extra={"command": "run"},
                )

    async def test_authenticated_request_response_round_trip(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ipc = DeepFishIPC(Path(directory), logging.getLogger("test.ipc"))
            await ipc.prepare_async()
            pending = asyncio.create_task(ipc.request("status", timeout=1))
            request_path = ipc.requests_dir / "placeholder.req"
            for _ in range(100):
                requests = list(ipc.requests_dir.glob("*.req"))
                if requests:
                    request_path = requests[0]
                    break
                await asyncio.sleep(0.01)
            else:
                self.fail("IPC request was not written")

            request = dict(
                line.split("=", 1)
                for line in request_path.read_text(encoding="ascii").splitlines()
            )
            self.assertEqual(request["action"], "status")
            self.assertEqual(request["token"], ipc.token)
            response_path = ipc.responses_dir / f"{request['id']}.json"
            response_path.write_text(
                '{"id":"'
                + request["id"]
                + '","ok":true,"data":{"macro_running":false}}',
                encoding="utf-8",
            )
            result = await pending
            self.assertTrue(result["ok"])
            self.assertFalse(result["data"]["macro_running"])

    async def test_request_recreates_missing_ipc_directories(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ipc = DeepFishIPC(Path(directory), logging.getLogger("test.ipc"))
            await ipc.prepare_async()
            ipc.requests_dir.rmdir()
            pending = asyncio.create_task(ipc.request("status", timeout=1))
            for _ in range(100):
                requests = list(ipc.requests_dir.glob("*.req"))
                if requests:
                    break
                await asyncio.sleep(0.01)
            else:
                self.fail("IPC did not recreate the missing request directory")

            request = dict(
                line.split("=", 1)
                for line in requests[0].read_text(encoding="ascii").splitlines()
            )
            (ipc.responses_dir / f"{request['id']}.json").write_text(
                '{"id":"'
                + request["id"]
                + '","action":"status","ok":true,"data":{}}',
                encoding="utf-8",
            )
            self.assertTrue((await pending)["ok"])
            self.assertTrue(ipc.requests_dir.is_dir())

    async def test_timeout_and_unsupported_action_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            ipc = DeepFishIPC(Path(directory), logging.getLogger("test.ipc"))
            await ipc.prepare_async()
            with self.assertRaises(IPCError):
                await ipc.request("status", timeout=0.1)
            with self.assertRaises(IPCError):
                await ipc.request("execute_shell", timeout=0.1)


if __name__ == "__main__":
    unittest.main()
