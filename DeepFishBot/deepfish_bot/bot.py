"""Discord client and the /deepfish slash-command group."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands

from . import embeds
from .config import AppConfig
from .ipc import DeepFishIPC
from .macro_controller import MacroController, ScreenshotResult
from .monitoring import DeepFishMonitor
from .sentry import ProcessListView, list_processes

MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024


class DeepFishBot(commands.Bot):
    def __init__(self, config: AppConfig) -> None:
        intents = discord.Intents.none()
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=intents,
            help_command=None,
            allowed_mentions=discord.AllowedMentions.none(),
            max_ratelimit_timeout=30,
        )
        self.config = config
        self.df_logger = logging.getLogger("deepfish_bot")
        self.ipc = DeepFishIPC(config.ipc.root, self.df_logger)
        self.controller = MacroController(config, self.ipc, self.df_logger)
        self.monitor = DeepFishMonitor(
            ipc=self.ipc,
            controller=self.controller,
            bot=self,
            state_path=config.project_root / "runtime" / "failsafe_state.json",
            logger=logging.getLogger("deepfish_bot"),
            failsafe_logger=logging.getLogger("deepfish_bot.failsafe"),
            restart_logger=logging.getLogger("deepfish_bot.restart"),
            performance_logger=logging.getLogger("deepfish_bot.performance"),
        )
        self._monitor_task: asyncio.Task[None] | None = None
        self._register_commands()
        self.tree.on_error = self._on_tree_error

    # ------------------------------------------------------------------
    # Authorization
    # ------------------------------------------------------------------
    def is_authorized(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id in self.config.discord.authorized_user_ids

    async def require_authorized(self, interaction: discord.Interaction) -> bool:
        if self.is_authorized(interaction):
            return True
        self.df_logger.warning(
            "Unauthorized command attempt: command=%s user=%s (%s) guild=%s channel=%s",
            getattr(interaction.command, "name", "unknown"),
            interaction.user.id,
            interaction.user,
            interaction.guild_id,
            interaction.channel_id,
        )
        try:
            await interaction.response.send_message(
                embed=embeds.permission_embed(),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        except discord.HTTPException:
            self.df_logger.exception("Could not send permission-denied response")
        return False

    async def _send_followup(
        self,
        interaction: discord.Interaction,
        embed: discord.Embed,
        **kwargs: object,
    ) -> None:
        await interaction.followup.send(
            embed=embed,
            ephemeral=self.config.discord.response_ephemeral,
            allowed_mentions=discord.AllowedMentions.none(),
            **kwargs,
        )

    async def _send_unexpected_error(
        self, interaction: discord.Interaction, message: str
    ) -> None:
        try:
            if interaction.response.is_done():
                await self._send_followup(
                    interaction,
                    embeds.error_embed("⚠️ DeepFish Error", message),
                )
            else:
                await interaction.response.send_message(
                    embed=embeds.error_embed("⚠️ DeepFish Error", message),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
        except discord.HTTPException:
            self.df_logger.exception("Could not send error response")

    async def _deliver_screenshot(
        self,
        interaction: discord.Interaction,
        result: ScreenshotResult,
        *,
        desktop: bool,
    ) -> None:
        if not result.ok or result.path is None:
            await self._send_followup(
                interaction,
                embeds.error_embed(
                    "📸 DeepFish Screenshot",
                    result.error or "The screenshot could not be captured.",
                ),
            )
            return

        path = result.path
        try:
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            if size > MAX_ATTACHMENT_BYTES:
                await self._send_followup(
                    interaction,
                    embeds.error_embed(
                        "📸 Screenshot Too Large",
                        f"The capture is {size / 1024**2:.1f} MB, above the "
                        f"{MAX_ATTACHMENT_BYTES // 1024**2} MB safety limit for "
                        "Discord attachments. No image was uploaded.",
                    ),
                )
                return

            stamp = (
                result.captured_at.strftime("%Y%m%d_%H%M%S")
                if result.captured_at
                else datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            )
            kind = "desktop" if desktop else "roblox"
            filename = f"deepfish_{kind}_{stamp}.jpg"
            embed = embeds.screenshot_embed(
                result.status, result.captured_at, filename, desktop=desktop
            )
            file = discord.File(path, filename=filename)
            try:
                await self._send_followup(interaction, embed, file=file)
            finally:
                file.close()
        except (OSError, discord.HTTPException):
            self.df_logger.exception("Screenshot upload failed")
            await self._send_followup(
                interaction,
                embeds.error_embed(
                    "📸 Screenshot Upload Failed",
                    "The capture succeeded, but Discord could not upload the "
                    "image. Check the bot log for details.",
                ),
            )
        finally:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                self.df_logger.warning(
                    "Could not delete temporary screenshot %s", path
                )

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    def _register_commands(self) -> None:
        deepfish_group = app_commands.Group(
            name="deepfish",
            description="DeepFish macro controls, screenshots, and Sentry Mode.",
        )

        @deepfish_group.command(
            name="status",
            description="Show the current DeepFish macro status.",
        )
        async def status_command(interaction: discord.Interaction) -> None:
            if not await self.require_authorized(interaction):
                return
            try:
                await interaction.response.defer(
                    ephemeral=self.config.discord.response_ephemeral,
                    thinking=True,
                )
            except discord.HTTPException:
                self.df_logger.exception("Could not defer /deepfish status")
                return

            try:
                current = await self.controller.status()
                if (
                    current.responding
                    and current.macro_running is True
                    and current.roblox_running
                    and (
                        current.coins is None
                        or current.level is None
                        or current.stats_age_seconds is None
                        or current.stats_age_seconds
                        > self.config.macro.stats_refresh_seconds
                    )
                ):
                    current = await self.controller.refresh_status(current)
                await self._send_followup(interaction, embeds.status_embed(current))
            except Exception:
                self.df_logger.exception("/deepfish status failed")
                await self._send_unexpected_error(
                    interaction,
                    "The status request failed unexpectedly. Check the bot log for "
                    "details. The macro was not restarted or terminated.",
                )

        @deepfish_group.command(
            name="ss",
            description="Capture the actual Roblox game window.",
        )
        async def screenshot_command(interaction: discord.Interaction) -> None:
            if not await self.require_authorized(interaction):
                return
            try:
                await interaction.response.defer(
                    ephemeral=self.config.discord.response_ephemeral,
                    thinking=True,
                )
            except discord.HTTPException:
                self.df_logger.exception("Could not defer /deepfish ss")
                return

            result: ScreenshotResult | None = None
            try:
                result = await self.controller.screenshot()
                await self._deliver_screenshot(
                    interaction, result, desktop=False
                )
            except Exception:
                self.df_logger.exception("/deepfish ss failed")
                await self._send_unexpected_error(
                    interaction,
                    "The screenshot request failed unexpectedly. Check the bot log. "
                    "The macro was not restarted or terminated.",
                )
            finally:
                if result is not None and result.path is not None:
                    try:
                        result.path.unlink(missing_ok=True)
                    except OSError:
                        self.df_logger.warning(
                            "Could not delete temporary screenshot %s",
                            result.path,
                        )

        @deepfish_group.command(
            name="macrostart",
            description="Start the existing DeepFish macro.",
        )
        async def macrostart_command(interaction: discord.Interaction) -> None:
            if not await self.require_authorized(interaction):
                return
            try:
                await interaction.response.defer(
                    ephemeral=self.config.discord.response_ephemeral,
                    thinking=True,
                )
            except discord.HTTPException:
                self.df_logger.exception("Could not defer /deepfish macrostart")
                return

            try:
                result = await self.controller.start()
                await self._send_followup(
                    interaction,
                    embeds.start_embed(
                        result.ok,
                        result.message,
                        result.status,
                        result.pid,
                    ),
                )
            except Exception:
                self.df_logger.exception("/deepfish macrostart failed")
                await self._send_unexpected_error(
                    interaction,
                    "The start request failed unexpectedly. No unrelated process was "
                    "launched. Check the bot log for details.",
                )

        @deepfish_group.command(
            name="macroend",
            description="Stop the DeepFish fishing session safely.",
        )
        async def macroend_command(interaction: discord.Interaction) -> None:
            if not await self.require_authorized(interaction):
                return
            try:
                await interaction.response.defer(
                    ephemeral=self.config.discord.response_ephemeral,
                    thinking=True,
                )
            except discord.HTTPException:
                self.df_logger.exception("Could not defer /deepfish macroend")
                return

            try:
                result = await self.controller.stop()
                await self._send_followup(
                    interaction,
                    embeds.stop_embed(
                        result.ok,
                        result.message,
                        result.status,
                        result.pid,
                    ),
                )
            except Exception:
                self.df_logger.exception("/deepfish macroend failed")
                await self._send_unexpected_error(
                    interaction,
                    "The stop request failed unexpectedly. No unrelated process was "
                    "terminated. Check the bot log for details.",
                )

        sentry_group = app_commands.Group(
            name="sentry",
            description="Sentry Mode, desktop capture, process listing, and Secure Macro.",
        )

        @sentry_group.command(
            name="toggle",
            description="Toggle Sentry Mode on or off.",
        )
        async def sentry_toggle(interaction: discord.Interaction) -> None:
            if not await self.require_authorized(interaction):
                return
            try:
                await interaction.response.defer(
                    ephemeral=self.config.discord.response_ephemeral,
                    thinking=True,
                )
            except discord.HTTPException:
                self.df_logger.exception("Could not defer /deepfish sentry toggle")
                return

            try:
                current = await self.controller.get_sentry_state()
                result = await self.controller.set_sentry_mode(
                    not current.sentry_mode
                )
                if not result.ok:
                    await self._send_followup(
                        interaction,
                        embeds.error_embed("🛰️ Sentry Mode", result.message),
                    )
                    return
                message = result.message
                if result.state.sentry_mode:
                    message += (
                        " Full-desktop capture and process listing are enabled. "
                        "A Windows notification was shown on the PC."
                    )
                else:
                    message += (
                        " Screenshots are limited to the Roblox window and "
                        "process listing is disabled. A Windows notification "
                        "was shown on the PC."
                    )
                await self._send_followup(
                    interaction,
                    embeds.sentry_state_embed(
                        result.state, message, applied=result.applied
                    ),
                )
            except Exception:
                self.df_logger.exception("/deepfish sentry toggle failed")
                await self._send_unexpected_error(
                    interaction,
                    "The Sentry Mode request failed unexpectedly. Check the bot log.",
                )

        @sentry_group.command(
            name="ss",
            description=(
                "Capture the full desktop when Sentry Mode is on, otherwise the "
                "Roblox window."
            ),
        )
        async def sentry_ss(interaction: discord.Interaction) -> None:
            if not await self.require_authorized(interaction):
                return
            try:
                await interaction.response.defer(
                    ephemeral=self.config.discord.response_ephemeral,
                    thinking=True,
                )
            except discord.HTTPException:
                self.df_logger.exception("Could not defer /deepfish sentry ss")
                return

            result: ScreenshotResult | None = None
            try:
                state = await self.controller.get_sentry_state()
                result = await self.controller.sentry_screenshot(
                    desktop=state.sentry_mode
                )
                await self._deliver_screenshot(
                    interaction, result, desktop=state.sentry_mode
                )
            except Exception:
                self.df_logger.exception("/deepfish sentry ss failed")
                await self._send_unexpected_error(
                    interaction,
                    "The screenshot request failed unexpectedly. Check the bot log. "
                    "The macro was not restarted or terminated.",
                )
            finally:
                if result is not None and result.path is not None:
                    try:
                        result.path.unlink(missing_ok=True)
                    except OSError:
                        pass

        @sentry_group.command(
            name="listprocesses",
            description="List running Windows processes (Sentry Mode must be on).",
        )
        async def sentry_listprocesses(interaction: discord.Interaction) -> None:
            if not await self.require_authorized(interaction):
                return
            try:
                await interaction.response.defer(
                    ephemeral=self.config.discord.response_ephemeral,
                    thinking=True,
                )
            except discord.HTTPException:
                self.df_logger.exception(
                    "Could not defer /deepfish sentry listprocesses"
                )
                return

            try:
                state = await self.controller.get_sentry_state()
                if not state.sentry_mode:
                    await self._send_followup(
                        interaction,
                        embeds.error_embed(
                            "🛰️ Sentry Mode Is Off",
                            "Enable Sentry Mode with `/deepfish sentry toggle` before "
                            "listing processes.",
                        ),
                    )
                    return
                entries = await list_processes()
                if not entries:
                    await self._send_followup(
                        interaction,
                        embeds.error_embed(
                            "🖥️ Process List",
                            "No processes could be enumerated. Check the bot log.",
                        ),
                    )
                    return
                view = ProcessListView(self, entries)
                message = await interaction.followup.send(
                    embed=view.embed(),
                    view=view,
                    ephemeral=self.config.discord.response_ephemeral,
                    allowed_mentions=discord.AllowedMentions.none(),
                    wait=True,
                )
                view.message = message
            except Exception:
                self.df_logger.exception("/deepfish sentry listprocesses failed")
                await self._send_unexpected_error(
                    interaction,
                    "The process listing failed unexpectedly. Check the bot log.",
                )

        @sentry_group.command(
            name="securemacro",
            description=(
                "Enable, disable, or toggle the Secure Macro authorization lock."
            ),
        )
        @app_commands.describe(state="on, off, or toggle (default: toggle)")
        async def sentry_securemacro(
            interaction: discord.Interaction,
            state: Literal["on", "off", "toggle"] = "toggle",
        ) -> None:
            if not await self.require_authorized(interaction):
                return
            try:
                await interaction.response.defer(
                    ephemeral=self.config.discord.response_ephemeral,
                    thinking=True,
                )
            except discord.HTTPException:
                self.df_logger.exception(
                    "Could not defer /deepfish sentry securemacro"
                )
                return

            try:
                current = await self.controller.get_sentry_state()
                target = (
                    not current.secure_macro if state == "toggle" else state == "on"
                )
                result = await self.controller.set_secure_macro(target)
                if not result.ok:
                    await self._send_followup(
                        interaction,
                        embeds.error_embed("🔐 Secure Macro", result.message),
                    )
                    return
                message = result.message
                if result.state.secure_macro:
                    message += (
                        " F1 (the configured start/stop key) is locked. Discord "
                        "still controls the macro."
                    )
                else:
                    message += " F1 toggles the macro normally."
                await self._send_followup(
                    interaction,
                    embeds.securemacro_embed(
                        result.state, message, applied=result.applied
                    ),
                )
            except Exception:
                self.df_logger.exception(
                    "/deepfish sentry securemacro failed"
                )
                await self._send_unexpected_error(
                    interaction,
                    "The Secure Macro request failed unexpectedly. Check the bot log.",
                )

        deepfish_group.add_command(sentry_group)
        self.tree.add_command(deepfish_group)

    # ------------------------------------------------------------------
    # Lifecycle / errors
    # ------------------------------------------------------------------
    async def setup_hook(self) -> None:
        await self.ipc.prepare_async()
        self.df_logger.info("IPC ready at %s", self.ipc.root)
        if self.config.discord.sync_commands_on_start:
            try:
                synced = await self.sync_commands()
                self.df_logger.info("Synced %d slash commands.", len(synced))
            except discord.HTTPException:
                self.df_logger.exception(
                    "Could not sync slash commands on startup. The existing commands "
                    "may still work; run the bot with --register to retry."
                )

    async def close(self) -> None:
        self.monitor.stop()
        if self._monitor_task is not None:
            try:
                await asyncio.wait_for(self._monitor_task, timeout=60)
            except asyncio.TimeoutError:
                self.df_logger.error(
                    "The monitor did not stop cleanly within 60 seconds."
                )
                self._monitor_task.cancel()
                await asyncio.gather(self._monitor_task, return_exceptions=True)
            except Exception:
                self.df_logger.exception("The monitor stopped with an error.")
            self._monitor_task = None
        await super().close()

    async def sync_commands(self) -> list[app_commands.AppCommand]:
        if self.config.discord.guild_id:
            guild = discord.Object(id=self.config.discord.guild_id)
            self.tree.copy_global_to(guild=guild)
            return await self.tree.sync(guild=guild)
        return await self.tree.sync()

    async def on_ready(self) -> None:
        self.df_logger.info(
            "Logged in as %s (%s); guilds=%d; commands=%d",
            self.user,
            getattr(self.user, "id", "?"),
            len(self.guilds),
            len(self.tree.get_commands()),
        )
        if self._monitor_task is None or self._monitor_task.done():
            self._monitor_task = asyncio.create_task(
                self.monitor.run(),
                name="deepfish-failsafe-performance-monitor",
            )

    async def send_memory_alert(
        self,
        severity: str,
        memory: dict[str, object],
    ) -> bool:
        channel_id = self.config.discord.alert_channel_id
        if channel_id is None:
            self.df_logger.warning(
                "Could not deliver the %s Roblox memory alert: "
                "discord.alert_channel_id is not configured.",
                severity,
            )
            return False
        try:
            channel = self.get_channel(channel_id)
            if channel is None:
                channel = await self.fetch_channel(channel_id)
            await channel.send(
                embed=embeds.memory_alert_embed(severity, memory),
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return True
        except discord.HTTPException:
            self.df_logger.exception(
                "Could not deliver the %s Roblox memory alert to Discord.",
                severity,
            )
            return False

    async def on_connect(self) -> None:
        self.df_logger.info("Connected to Discord gateway.")

    async def on_disconnect(self) -> None:
        self.df_logger.warning("Disconnected from Discord gateway; discord.py will retry.")

    async def on_resumed(self) -> None:
        self.df_logger.info("Discord gateway session resumed.")

    async def on_error(self, event_method: str, *args: object, **kwargs: object) -> None:
        self.df_logger.exception("Unhandled Discord event error in %s", event_method)

    async def _on_tree_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.CommandOnCooldown):
            await self._send_unexpected_error(
                interaction,
                f"That command is cooling down. Try again in {error.retry_after:.1f}s.",
            )
            return
        self.df_logger.exception(
            "App command error for %s: %s",
            getattr(interaction.command, "name", "unknown"),
            error,
            exc_info=error,
        )
        await self._send_unexpected_error(
            interaction,
            "The command failed unexpectedly. Check the bot log for details.",
        )
