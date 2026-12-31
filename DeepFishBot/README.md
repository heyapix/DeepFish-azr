# DeepFish Discord Bot

A Discord control bot for the existing DeepFish AutoHotkey macro. This release
is compatible with DeepFish BETA v1.2.2 and the custom Sentry Mode and Secure
Macro integration in this repository. Every command lives under the `/deepfish`
group:

- `/deepfish status`
- `/deepfish ss`
- `/deepfish macrostart`
- `/deepfish macroend`
- `/deepfish sentry toggle`
- `/deepfish sentry ss`
- `/deepfish sentry listprocesses`
- `/deepfish sentry securemacro`

The nested `/deepfish sentry` commands add Sentry Mode, full-desktop capture,
read-only process listing, and a Secure Macro lock.

The active macro at `D:\All macros\Cursor\cfischmacro.ahk` already includes the
matching integration. The bot and macro communicate through authenticated
request/response files under `%TEMP%\DeepFishControl\ipc`; neither exposes a
network control endpoint. The macro checks IPC requests on a timer and starts
screenshot capture asynchronously so its fishing loop does not wait on the bot.
The IPC folders are recreated if they disappear while either process is running.
Only fixed `status`, `screenshot`, `start`, `resume`, `pause`, `stop`,
`inventory_toggle`, `sentry_set`, and `securemacro_set` actions are accepted;
IPC cannot execute shell commands. Sentry Mode and Secure Macro are stored by the
macro in `Settings.ini` under `[Sentry]`; the bot keeps a read-only display cache
in `runtime\sentry.json`.

`/deepfish macroend` stops the fishing session without terminating the macro
process. That allows `/deepfish status` and `/deepfish ss` to keep working and
lets `/deepfish macrostart` resume it. Only configured Discord user IDs may run
the commands. The bot never terminates Roblox or unrelated AutoHotkey
processes.

## Requirements

- Windows
- Python 3.10 or newer
- AutoHotkey v1 Unicode, preferably the configured
  `AutoHotkeyU64.exe`
- The existing DeepFish macro and its settings
- A Discord application and bot, plus a server where you can install it

## Install

Open PowerShell and run:

```powershell
Set-Location 'D:\All macros\DeepFishBot'
Copy-Item .env.example .env
Copy-Item config.example.json config.json
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

If the `py` launcher is not installed, replace `py -3` with `python` (or the
full path to your Python 3.10+ executable).

## Create and invite the Discord bot

1. In the [Discord Developer Portal](https://discord.com/developers/applications),
   create an application and open its **Bot** page.
2. Add a bot if the application does not already have one. Reset/copy its token
   and put it in `.env` as the value of `DISCORD_TOKEN`. Do not put it in
   `config.json`, source code, screenshots, or chat messages.
3. On **OAuth2 → URL Generator**, select the `bot` and
   `applications.commands` scopes. Select **Send Messages**, **Embed Links**,
   and **Attach Files** under Bot Permissions. Open the generated URL and add
   the bot to your server.
4. No privileged Gateway intents are required.

## Configure

Edit `config.json`:

- `discord.guild_id`: your server ID. Enable Developer Mode in Discord, then
  right-click the server and choose **Copy Server ID**. Guild sync makes the
  commands available quickly in that server.
- `discord.authorized_user_ids`: Discord user IDs allowed to run every
  `/deepfish` command. Use **Copy User ID** for each authorized user. Every
  other user is denied; keep at least one real authorized ID here.
- `discord.alert_channel_id`: optional Discord channel ID for Roblox memory
  alerts. Set it to `null` to disable Discord memory alerts; the macro webhook
  is still used when configured.
- `macro.script_path` and `macro.ahk_executable`: confirm these point to the
  existing macro and AutoHotkey executable on this PC.
- `ipc.root`: leave at `%TEMP%\DeepFishControl\ipc` so it matches the path used
  by the existing macro.
- `response_ephemeral`: controls whether command results and screenshots are
  visible only to the caller.

The example IDs are placeholders and must be replaced. `config.json`, `.env`,
logs, runtime data, and virtual environments are excluded from Git.

## Start and register commands

Start the bot:

```powershell
Set-Location 'D:\All macros\DeepFishBot'
.\.venv\Scripts\python.exe main.py
```

The bot automatically syncs the `/deepfish` command group on startup when
`sync_commands_on_start` is enabled. To register it once and exit:

```powershell
.\.venv\Scripts\python.exe main.py --register
```

To check local configuration, macro discovery, and IPC without connecting to
Discord:

```powershell
.\.venv\Scripts\python.exe main.py --check
```

Keep the bot process running while using the commands. Do not start a second
copy from the same project folder.

## Commands and expected behavior

- `/deepfish status` reports the macro process/session, Roblox window
  detection, IPC responsiveness, and available Coins, Fish Caught, Level, and
  Playtime values. Unavailable statistics are shown as unavailable rather than
  guessed. The statistics field shows the age of the last available stats-cache
  update.
- `/deepfish ss` captures the Roblox game window and attaches the image. Roblox
  must be open and the DeepFish macro process must be running. The macro may
  bring the game window to the foreground briefly to capture the actual game.
  This command always captures Roblox only, even when Sentry Mode is on.
- `/deepfish macrostart` starts the configured existing script if it is not
  already running, or asks the running macro to resume its fishing session. It
  does not start unrelated scripts.
- `/deepfish macroend` asks DeepFish to stop fishing. It does not kill
  AutoHotkey, Roblox, or any other process.
- `/deepfish sentry toggle` switches Sentry Mode on or off. Turning it on
  enables full-desktop capture and process listing; turning it off restores
  Roblox-only screenshots. A Windows notification is shown on the PC, and the
  setting persists across macro restarts.
- `/deepfish sentry ss` captures the full Windows desktop (all monitors at the
  current resolution) when Sentry Mode is on, otherwise it behaves like
  `/deepfish ss`.
- `/deepfish sentry listprocesses` lists running processes read-only with PID,
  memory, CPU, and executable path when accessible. It requires Sentry Mode and
  paginates ten rows per page.
- `/deepfish sentry securemacro [on|off|toggle]` controls the Secure Macro lock.
  While it is on, F1 cannot start or stop the macro and the macro keeps its
  current state, but Discord start/pause/stop still work. The PC shows a
  notification when F1 is blocked. The setting persists across restarts.

To test authorization, try each command once as a configured user and once as
a different Discord account. The unauthorized account should receive a private
permission-denied response. Test `/deepfish ss` with Roblox closed and open, and
test `/deepfish macrostart` twice to confirm the second request does not launch
a duplicate. Use `/deepfish macroend` twice to verify both a successful stop and
the already-stopped response.

## Sentry Mode and Secure Macro

Sentry Mode controls how much of the PC the bot may capture and whether process
listing is allowed. The macro stores it in `Settings.ini`:

```ini
[Sentry]
Mode=1
SecureMacro=0
```

The macro owns both values and writes them when Discord changes a setting. The
bot only caches what the macro reported in `runtime\sentry.json`, so a manual
edit of `Settings.ini` is not overwritten when the bot restarts.

- **Sentry Mode ON:** `/deepfish sentry ss` captures every monitor using the
  Windows virtual desktop at the current resolution (capped at 3840 px wide),
  and `/deepfish sentry listprocesses` is allowed. Process listing is a
  read-only snapshot; it never terminates, suspends, or signals a process.
- **Sentry Mode OFF:** `/deepfish sentry ss` and `/deepfish ss` capture the
  Roblox window only, and `/deepfish sentry listprocesses` is refused. Returning
  to OFF restores the original Roblox-only behavior.
- Only `authorized_user_ids` may run `/deepfish sentry` subcommands, change the
  lock, or page through the process list.

### Secure Macro recovery

Secure Macro blocks the local F1 start/stop key (and the macro GUI's Start/Stop
control) so someone at the keyboard cannot start or stop a supervised session.
Discord start, pause, and stop continue to work. If the bot or IPC disconnects,
the macro keeps the lock; it does not silently unlock F1.

If you are locked out at the PC:

1. Open `D:\All macros\Cursor\Settings.ini` in Notepad.
2. Under `[Sentry]`, set `SecureMacro=0` (add the section and key if missing).
3. Press F2 to reload while the macro is running, or exit and restart it.
4. F1 works again. Do not delete `ipc.token`; the lock is stored locally by the
   macro, not derived from the IPC token or the bot.

## Troubleshooting

- **Commands missing:** check the configured guild ID, bot invitation scopes,
  `applications.commands`, token, and startup log. Try `main.py --register`.
- **Unauthorized:** add the caller's numeric Discord user ID to
  `authorized_user_ids`, then restart the bot.
- **Macro not responding:** ensure the existing macro is running and check for
  a modal/dialog on the PC. The macro polls the local request folder every
  200 ms. The bot never executes commands received from Discord.
- **IPC token mismatch:** stop the bot and macro, remove only
  `%TEMP%\DeepFishControl\ipc\ipc.token`, and restart the bot followed by the
  macro. Do not delete the whole temp directory while either is running.
- **Screenshot failure:** make sure the Roblox game window is open, restored,
  and not in the middle of another capture. Discord needs Attach Files
  permission.

Logs are written to `logs\deepfish-bot.log`. They do not include the Discord
token. Do not share logs without checking them for personal information.

## Failsafe V2 and performance monitoring

The existing macro reports its two built-in failsafe conditions (navigation
shake timeout and minigame timeout) through authenticated local IPC event files.
The bot deduplicates event IDs, keeps a persisted rolling 60-minute history in
`runtime\failsafe_state.json`, and requests Failsafe V2 recovery at 10 unique
events in that window. Recovery restarts only the configured macro script and
resumes fishing only when the session was active before restart and startup plus
IPC verification succeed. Restart attempts have a 60-second cooldown; automatic
recovery is blocked after three failed attempts in one hour.

Roblox memory is sampled every five minutes. The monitor records Private Bytes,
Working Set, total system RAM, and available system RAM. Private Bytes is the
threshold metric; Working Set is used only if Private Bytes cannot be read.
Warnings begin at 3.5 GiB and critical alerts at 4 GiB. Alerts are sent to the
macro webhook when it is configured and to `discord.alert_channel_id` when it is
set.
The bot never terminates Roblox or applies a hard memory cap.

Persistent macro/control logs are stored beside the configured AHK script in
`logs\`: `macro.log`, `failsafe.log`, `restart.log`, and `performance.log`.
Bot lifecycle and IPC diagnostics remain in
`DeepFishBot\logs\deepfish-bot.log`.

No supported external Roblox API for reliably applying and restoring a 15 FPS
cap was verified. The bot therefore logs the FPS target as unapplied and does
not modify Roblox settings, files, or process memory. Set the frame-rate option
in Roblox manually if available; the macro does not change it.

## Development checks

Run the local diagnostics with `main.py --check`. Run the test suite with:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
