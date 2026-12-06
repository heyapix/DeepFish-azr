"""Discord embed rendering for the DeepFish slash commands."""

from __future__ import annotations

from datetime import datetime, timezone

import discord

from .macro_controller import MacroStatus
from .sentry_state import SentryState

COLOR_RUNNING = 0x22C55E
COLOR_STOPPED = 0x64748B
COLOR_WARNING = 0xF59E0B
COLOR_ERROR = 0xEF4444
COLOR_SCREENSHOT = 0x3B82F6
COLOR_START = 0x22C55E
COLOR_STOP = 0x3B82F6
COLOR_UNKNOWN = 0x94A3B8


def _clean(value: object, default: str = "Unavailable", limit: int = 1024) -> str:
    if value is None:
        return default
    text = str(value).strip()
    if not text:
        return default
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def _age_text(seconds: int | None) -> str:
    if seconds is None:
        return "Unavailable"
    if seconds < 5:
        return "just now"
    if seconds < 60:
        return f"{seconds}s ago"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h ago"
    days = hours // 24
    return f"{days}d ago"


def _duration_text(seconds: int | None) -> str | None:
    if seconds is None:
        return None
    seconds = max(0, int(seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours}h {minutes}m {secs}s"


def _macro_state(status: MacroStatus) -> tuple[str, str, int]:
    if status.responding and status.macro_running is True:
        return "🟢 Running", "The macro is fishing.", COLOR_RUNNING
    if status.responding and status.session_state == "paused":
        return "🟡 Paused", "The macro is running but fishing is paused.", COLOR_WARNING
    if status.responding and status.macro_running is False:
        return "🔴 Stopped", "The macro is running but the fishing session is stopped.", COLOR_STOPPED
    if status.process_running and not status.responding:
        return (
            "🟠 Unresponsive",
            "The DeepFish process exists, but it did not answer the local IPC request.",
            COLOR_WARNING,
        )
    if not status.process_running:
        return "🔴 Stopped", "DeepFish is not running.", COLOR_STOPPED
    return "⚪ Unknown", "The macro state could not be determined.", COLOR_WARNING


def _fish_caught_text(status: MacroStatus) -> str:
    if status.macro_running is True:
        return _clean(status.fish_caught)
    if status.last_session_catches is not None:
        return f"{status.last_session_catches} (last session)"
    return _clean(status.fish_caught)


def _playtime_text(status: MacroStatus) -> str:
    if status.macro_running is True:
        return (
            _clean(status.playtime)
            if status.playtime
            else _clean(_duration_text(status.playtime_seconds))
        )
    if status.last_session_playtime:
        return f"{status.last_session_playtime} (last session)"
    fallback = _duration_text(status.last_session_playtime_seconds)
    if fallback:
        return f"{fallback} (last session)"
    return _clean(status.playtime)


def _coins_text(status: MacroStatus) -> str:
    return _clean(status.coins)


def _level_text(status: MacroStatus) -> str:
    return _clean(status.level)


def _roblox_text(status: MacroStatus) -> str:
    return "✅ Detected" if status.roblox_running else "❌ Not detected"


def _responding_text(status: MacroStatus) -> str:
    return "✅ Yes" if status.responding else "❌ No"


def _sentry_text(status: MacroStatus) -> str:
    if status.sentry_mode is True:
        return "🟢 ON"
    if status.sentry_mode is False:
        return "🔴 OFF"
    return "⚪ N/A"


def _secure_macro_text(status: MacroStatus) -> str:
    if status.secure_macro is True:
        return "🔒 ON"
    if status.secure_macro is False:
        return "🔓 OFF"
    return "⚪ N/A"


def _footer(status: MacroStatus | None, extra: str = "") -> str:
    parts: list[str] = []
    if status is not None:
        if status.version:
            parts.append(f"DeepFish BETA {status.version}")
        else:
            parts.append("DeepFish BETA")
        if status.pid:
            parts.append(f"PID {status.pid}")
    else:
        parts.append("DeepFish Discord Control")
    if extra:
        parts.append(extra)
    parts.append("local IPC")
    return " • ".join(parts)


def _add_status_fields(embed: discord.Embed, status: MacroStatus) -> None:
    state, _, _ = _macro_state(status)
    embed.add_field(name="Macro", value=state, inline=True)
    embed.add_field(name="Coins", value=_coins_text(status), inline=True)
    embed.add_field(name="Fish Caught", value=_fish_caught_text(status), inline=True)
    embed.add_field(name="Level", value=_level_text(status), inline=True)
    embed.add_field(name="Playtime", value=_playtime_text(status), inline=True)
    embed.add_field(name="Roblox", value=_roblox_text(status), inline=True)
    embed.add_field(name="Macro Responding", value=_responding_text(status), inline=True)
    embed.add_field(name="Sentry Mode", value=_sentry_text(status), inline=True)
    embed.add_field(name="Secure Macro", value=_secure_macro_text(status), inline=True)
    embed.add_field(
        name="Last Stats Update",
        value=_age_text(status.stats_age_seconds),
        inline=True,
    )
    if status.last_error:
        embed.add_field(
            name="Last Error",
            value=_clean(status.last_error),
            inline=False,
        )


def status_embed(status: MacroStatus) -> discord.Embed:
    state, description, color = _macro_state(status)
    embed = discord.Embed(
        title="🐟 DeepFish Status",
        description=description,
        color=color,
        timestamp=status.timestamp,
    )
    _add_status_fields(embed, status)
    embed.set_footer(text=_footer(status))
    return embed


def screenshot_embed(
    status: MacroStatus | None,
    captured_at: datetime | None,
    filename: str,
    *,
    desktop: bool = False,
) -> discord.Embed:
    color = COLOR_SCREENSHOT
    if desktop:
        description = (
            "Live capture of the entire Windows desktop, including every "
            "monitor, from the DeepFish macro."
        )
        title = "🖥️ Full Desktop Screenshot"
        footer_extra = "desktop screenshot"
    else:
        description = "Live capture of the Roblox game window from the DeepFish macro."
        title = "📸 Roblox Screenshot"
        footer_extra = "screenshot"
    if status is not None and status.macro_running is False:
        description += " The fishing session is currently stopped."
    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=captured_at or datetime.now(timezone.utc),
    )
    if status is not None:
        state, _, _ = _macro_state(status)
        embed.add_field(name="Macro", value=state, inline=True)
        embed.add_field(name="Roblox", value=_roblox_text(status), inline=True)
        embed.add_field(name="Coins", value=_coins_text(status), inline=True)
        embed.add_field(name="Level", value=_level_text(status), inline=True)
        embed.add_field(name="Fish Caught", value=_fish_caught_text(status), inline=True)
    if captured_at is not None:
        embed.add_field(
            name="Captured",
            value=captured_at.strftime("%Y-%m-%d %H:%M:%S UTC"),
            inline=True,
        )
    embed.set_image(url=f"attachment://{filename}")
    embed.set_footer(text=_footer(status, footer_extra))
    return embed


def memory_alert_embed(
    severity: str,
    memory: dict[str, object],
) -> discord.Embed:
    critical = severity == "critical"
    color = COLOR_ERROR if critical else COLOR_WARNING
    title = "🚨 Roblox Memory Critical" if critical else "⚠️ Roblox Memory Warning"
    measure = memory.get("private_bytes")
    measure_name = "Private Bytes"
    if measure is None:
        measure = memory.get("working_set_bytes")
        measure_name = "Working Set (Private Bytes unavailable)"
    value = f"{measure / 1024**3:.2f} GB" if isinstance(measure, int) else "N/A"
    embed = discord.Embed(
        title=title,
        description=(
            f"Roblox {measure_name.lower()} reached **{value}**. "
            "Roblox was not terminated or modified."
        ),
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    for key, label in (
        ("private_bytes", "Private Bytes"),
        ("working_set_bytes", "Working Set"),
        ("total_ram_bytes", "Total System RAM"),
        ("available_ram_bytes", "Available System RAM"),
    ):
        amount = memory.get(key)
        text = f"{amount / 1024**3:.2f} GB" if isinstance(amount, int) else "N/A"
        embed.add_field(name=label, value=text, inline=True)
    pids = memory.get("pids")
    embed.set_footer(
        text=(
            "DeepFish monitor • Roblox PID(s): "
            f"{', '.join(map(str, pids)) if pids else 'N/A'}"
        )
    )
    return embed


def action_embed(
    title: str,
    description: str,
    *,
    color: int,
    status: MacroStatus | None = None,
    pid: int | None = None,
) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        description=description,
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    if status is not None:
        state, _, _ = _macro_state(status)
        embed.add_field(name="Macro", value=state, inline=True)
        embed.add_field(name="Roblox", value=_roblox_text(status), inline=True)
        embed.add_field(name="Coins", value=_coins_text(status), inline=True)
        embed.add_field(name="Fish Caught", value=_fish_caught_text(status), inline=True)
        embed.add_field(name="Playtime", value=_playtime_text(status), inline=True)
    if pid is not None:
        embed.add_field(name="PID", value=str(pid), inline=True)
    embed.set_footer(text=_footer(status))
    return embed


def start_embed(
    ok: bool,
    message: str,
    status: MacroStatus | None = None,
    pid: int | None = None,
) -> discord.Embed:
    if ok:
        return action_embed(
            "▶️ DeepFish Started",
            message,
            color=COLOR_START,
            status=status,
            pid=pid,
        )
    return action_embed(
        "⚠️ DeepFish Start Failed",
        message,
        color=COLOR_ERROR,
        status=status,
        pid=pid,
    )


def stop_embed(
    ok: bool,
    message: str,
    status: MacroStatus | None = None,
    pid: int | None = None,
) -> discord.Embed:
    if ok:
        return action_embed(
            "⏹️ DeepFish Stopped",
            message,
            color=COLOR_STOP,
            status=status,
            pid=pid,
        )
    return action_embed(
        "⚠️ DeepFish Stop Failed",
        message,
        color=COLOR_ERROR,
        status=status,
        pid=pid,
    )


def sentry_state_embed(
    state: SentryState,
    message: str,
    *,
    applied: bool,
) -> discord.Embed:
    color = COLOR_RUNNING if state.sentry_mode else COLOR_STOPPED
    if not applied:
        color = COLOR_WARNING
    embed = discord.Embed(
        title="🛰️ DeepFish Sentry",
        description=_clean(message, limit=4096),
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(
        name="Sentry Mode",
        value="🟢 ON" if state.sentry_mode else "🔴 OFF",
        inline=True,
    )
    embed.add_field(
        name="Secure Macro",
        value="🔒 ON" if state.secure_macro else "🔓 OFF",
        inline=True,
    )
    embed.add_field(
        name="Macro IPC",
        value="✅ Connected" if state.macro_responding else "❌ Not responding",
        inline=True,
    )
    embed.add_field(
        name="State Source",
        value="Macro" if state.source == "macro" else "Cached",
        inline=True,
    )
    if state.sentry_mode:
        embed.add_field(
            name="Enabled",
            value=(
                "`/deepfish sentry ss` captures the full desktop, and "
                "`/deepfish sentry listprocesses` is available."
            ),
            inline=False,
        )
    else:
        embed.add_field(
            name="Enabled",
            value=(
                "`/deepfish sentry ss` captures only the Roblox window. "
                "Process listing is disabled."
            ),
            inline=False,
        )
    embed.set_footer(text="DeepFish Sentry • state persisted in Settings.ini")
    return embed


def securemacro_embed(
    state: SentryState,
    message: str,
    *,
    applied: bool,
) -> discord.Embed:
    color = COLOR_WARNING if state.secure_macro else COLOR_STOPPED
    if not applied:
        color = COLOR_ERROR
    embed = discord.Embed(
        title="🔐 DeepFish Secure Macro",
        description=_clean(message, limit=4096),
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(
        name="Secure Macro",
        value="🔒 ON" if state.secure_macro else "🔓 OFF",
        inline=True,
    )
    embed.add_field(
        name="Sentry Mode",
        value="🟢 ON" if state.sentry_mode else "🔴 OFF",
        inline=True,
    )
    embed.add_field(
        name="Macro IPC",
        value="✅ Connected" if state.macro_responding else "❌ Not responding",
        inline=True,
    )
    if state.secure_macro:
        embed.add_field(
            name="Local Toggle",
            value=(
                "F1 is locked. The macro stays in its current state until an "
                "authorized Discord user changes it."
            ),
            inline=False,
        )
    else:
        embed.add_field(
            name="Local Toggle",
            value="F1 toggles the macro normally.",
            inline=False,
        )
    embed.add_field(
        name="Recovery",
        value=(
            "If Discord is unavailable, open `Settings.ini`, set "
            "`[Sentry] SecureMacro=0`, then reload the macro (F2) or restart it. "
            "This is the documented local recovery method."
        ),
        inline=False,
    )
    embed.set_footer(
        text="DeepFish Secure Macro • only authorized Discord users can change this"
    )
    return embed


def error_embed(title: str, message: str) -> discord.Embed:
    embed = discord.Embed(
        title=title,
        description=_clean(message, limit=4096),
        color=COLOR_ERROR,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_footer(text="DeepFish Discord Control • local IPC")
    return embed


def permission_embed() -> discord.Embed:
    embed = discord.Embed(
        title="🚫 Permission Denied",
        description=(
            "You are not authorized to use DeepFish commands. "
            "Ask the PC owner to add your Discord user ID to "
            "`config.json` → `discord.authorized_user_ids`."
        ),
        color=COLOR_ERROR,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_footer(text="DeepFish Discord Control")
    return embed


def plain_status_text(status: MacroStatus) -> str:
    """Small plain-text rendering used by --check diagnostics."""
    state, _, _ = _macro_state(status)
    return (
        f"state={state} process={status.process_running} responding={status.responding} "
        f"macro_running={status.macro_running} roblox={status.roblox_running} "
        f"coins={status.coins!r} level={status.level!r} "
        f"fish_caught={status.fish_caught!r} playtime={status.playtime!r} "
        f"pid={status.pid!r} sentry={status.sentry_mode!r} "
        f"secure={status.secure_macro!r}"
    )
