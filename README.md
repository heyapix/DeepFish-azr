# DeepFish and DeepFishBot

This repository contains the DeepFish AutoHotkey macro and its companion
DeepFishBot Discord controller.

## Projects

- `AHK/DeepFish BETA v1.2.2.ahk` - the current DeepFish macro, ported from
  upstream 1.2.2 while keeping the custom Sentry Mode, Secure Macro, desktop
  capture, and IPC integration.
- `AHK/DeepFish BETA v1.2.1.ahk` - the previous ported release (upstream 1.2.1).
- `AHK/DeepFish BETA v1.2.0.ahk` - the original upstream release, kept as the
  merge base for future upstream ports.
- `DeepFishBot/` - the Python Discord bot that controls the macro over IPC,
  with status monitoring, Sentry commands, and tests.

## Custom integration

The macro stores its Sentry and Secure Macro state in `Settings.ini` under the
`[Sentry]` section. DeepFishBot reads that state and sends authenticated IPC
actions (`sentry_set`, `securemacro_set`) to the running macro.

- Sentry Mode controls desktop capture and process listing.
- Secure Macro blocks local F1 and GUI control while Discord control remains
  available.

All bot commands live under `/deepfish`, with Sentry commands nested under
`/deepfish sentry`.

## Configuration and secrets

Secrets and machine-specific settings are deliberately excluded from Git.
Create `DeepFishBot/.env` from `DeepFishBot/.env.example`, and create
`DeepFishBot/config.json` from `DeepFishBot/config.example.json`.

The macro reads its local `Settings.ini`; configure that file beside the
script on each machine. It is ignored because it may contain a Discord
webhook URL.

## Running DeepFishBot

From `DeepFishBot`, install the dependencies listed in `requirements.txt`,
configure the environment and JSON settings, then run `python main.py`.

Run `python main.py --check` for a one-shot status check without connecting
to Discord.
