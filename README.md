# DeepFish and DeepFishBot

This repository contains the DeepFish AutoHotkey macro and its companion
DeepFishBot Discord controller.

## Projects

- `AHK/DeepFish BETA v1.2.0.ahk` — the DeepFish macro.
- `DeepFishBot/` — the Python Discord bot, IPC layer, monitoring, and tests.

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
