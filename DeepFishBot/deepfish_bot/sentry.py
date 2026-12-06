"""Read-only Windows process listing and its paginated Discord view."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import discord
import psutil

from . import embeds

if TYPE_CHECKING:
    from .bot import DeepFishBot


@dataclass(frozen=True)
class ProcessEntry:
    pid: int
    name: str
    exe: str | None
    rss_bytes: int | None
    cpu_percent: float | None


def _format_memory(value: int | None) -> str:
    if value is None:
        return "denied"
    if value >= 1024**3:
        return f"{value / 1024**3:.1f} GB"
    if value >= 1024**2:
        return f"{value / 1024**2:.1f} MB"
    if value >= 1024:
        return f"{value / 1024:.0f} KB"
    return f"{value} B"


def _format_cpu(value: float | None) -> str:
    if value is None:
        return "n/a"
    return f"{value:.1f}%"


def _clean_path(value: str | None, limit: int = 46) -> str:
    if not value:
        return "<denied>"
    text = value.replace("`", "'").replace("\r", " ").replace("\n", " ").strip()
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _clean_name(value: str, limit: int = 22) -> str:
    text = value.replace("`", "'").replace("\r", " ").replace("\n", " ").strip()
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def list_processes_sync() -> list[ProcessEntry]:
    """Enumerate every visible process without modifying or terminating any."""

    candidates: list[psutil.Process] = []
    for process in psutil.process_iter(["pid", "name"]):
        try:
            # Prime the per-process CPU counter; the second read below measures
            # usage over the short collection window.
            process.cpu_percent(None)
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.ZombieProcess,
        ):
            continue
        candidates.append(process)

    if candidates:
        time.sleep(0.12)

    entries: list[ProcessEntry] = []
    for process in candidates:
        pid = process.pid
        try:
            name = process.name()
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            continue
        except psutil.AccessDenied:
            name = f"PID {pid}"

        exe: str | None = None
        try:
            exe = process.exe()
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.ZombieProcess,
            OSError,
        ):
            exe = None

        rss: int | None = None
        try:
            rss = process.memory_info().rss
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.ZombieProcess,
            OSError,
        ):
            rss = None

        cpu: float | None = None
        try:
            cpu = process.cpu_percent(None)
        except (
            psutil.NoSuchProcess,
            psutil.AccessDenied,
            psutil.ZombieProcess,
        ):
            cpu = None

        entries.append(
            ProcessEntry(
                pid=pid,
                name=name or f"PID {pid}",
                exe=exe,
                rss_bytes=rss,
                cpu_percent=cpu,
            )
        )

    entries.sort(
        key=lambda entry: (
            entry.rss_bytes is None,
            -(entry.rss_bytes or 0),
            entry.name.casefold(),
            entry.pid,
        )
    )
    return entries


async def list_processes() -> list[ProcessEntry]:
    return await asyncio.to_thread(list_processes_sync)


def build_process_embed(
    entries: list[ProcessEntry],
    page: int = 0,
    per_page: int = 10,
) -> discord.Embed:
    pages = max(1, math.ceil(len(entries) / per_page))
    page = max(0, min(page, pages - 1))
    chunk = entries[page * per_page : (page + 1) * per_page]

    lines = [
        f"{'PID':<7} {'NAME':<22} {'MEMORY':>9} {'CPU':>7}  PATH",
        "-" * 96,
    ]
    if not chunk:
        lines.append("No processes were returned.")
    for entry in chunk:
        lines.append(
            f"{entry.pid:<7} {_clean_name(entry.name):<22} "
            f"{_format_memory(entry.rss_bytes):>9} "
            f"{_format_cpu(entry.cpu_percent):>7}  {_clean_path(entry.exe)}"
        )

    embed = discord.Embed(
        title="🖥️ Running Windows Processes",
        description="```\n" + "\n".join(lines) + "\n```",
        color=embeds.COLOR_UNKNOWN,
    )
    embed.set_footer(
        text=(
            f"Page {page + 1}/{pages} • {len(entries)} processes • "
            "read-only snapshot"
        )
    )
    return embed


class ProcessListView(discord.ui.View):
    """Pagination buttons for a process snapshot."""

    def __init__(
        self,
        bot: DeepFishBot,
        entries: list[ProcessEntry],
        *,
        per_page: int = 10,
        timeout: float = 180.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.bot = bot
        self.entries = entries
        self.per_page = per_page
        self.page = 0
        self.message: discord.Message | discord.WebhookMessage | None = None
        self._sync_buttons()

    @property
    def pages(self) -> int:
        return max(1, math.ceil(len(self.entries) / self.per_page))

    def embed(self) -> discord.Embed:
        return build_process_embed(self.entries, self.page, self.per_page)

    def _sync_buttons(self) -> None:
        self.previous_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.pages - 1

    async def _change(self, interaction: discord.Interaction, delta: int) -> None:
        if not self.bot.is_authorized(interaction):
            try:
                await interaction.response.send_message(
                    embed=embeds.permission_embed(),
                    ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass
            return
        self.page = max(0, min(self.pages - 1, self.page + delta))
        self._sync_buttons()
        try:
            await interaction.response.edit_message(embed=self.embed(), view=self)
        except discord.HTTPException:
            self.bot.df_logger.exception("Could not paginate the process list.")

    @discord.ui.button(label="◀ Previous", style=discord.ButtonStyle.secondary)
    async def previous_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._change(interaction, -1)

    @discord.ui.button(label="Next ▶", style=discord.ButtonStyle.secondary)
    async def next_button(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        await self._change(interaction, 1)

    async def on_timeout(self) -> None:
        for child in self.children:
            child.disabled = True
        if self.message is None:
            return
        try:
            await self.message.edit(view=self)
        except (discord.HTTPException, OSError):
            pass
