"""Persisted Sentry Mode and Secure Macro state.

The AutoHotkey macro is the source of truth for both settings: it stores them
in ``Settings.ini`` under ``[Sentry]`` and enforces them locally.  The bot keeps
a small cache in ``runtime/sentry.json`` so it can still describe the last known
state while the macro is stopped or restarting.  The cache is refreshed from the
macro's authenticated status response whenever the macro is available.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class SentryState:
    sentry_mode: bool
    secure_macro: bool
    macro_responding: bool
    source: str  # "macro" or "cache"


@dataclass(frozen=True)
class SentryActionResult:
    ok: bool
    applied: bool
    message: str
    state: SentryState


def _as_bool(value: object) -> bool:
    """Only real JSON booleans count; strings are not truthy here."""

    return value is True


class SentryStateStore:
    """Tiny atomic JSON cache used for display when the macro is unavailable."""

    def __init__(self, path: Path, logger: logging.Logger) -> None:
        self.path = Path(path)
        self.logger = logger

    def read(self) -> tuple[bool, bool]:
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                data = json.load(handle)
        except FileNotFoundError:
            return False, False
        except (OSError, json.JSONDecodeError):
            self.logger.exception("Could not read the cached Sentry state.")
            return False, False
        if not isinstance(data, dict):
            self.logger.error("Cached Sentry state has an invalid shape.")
            return False, False
        return (
            _as_bool(data.get("sentry_mode")),
            _as_bool(data.get("secure_macro")),
        )

    def write(self, sentry_mode: bool, secure_macro: bool) -> bool:
        temporary = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(
                json.dumps(
                    {
                        "sentry_mode": bool(sentry_mode),
                        "secure_macro": bool(secure_macro),
                    },
                    separators=(",", ":"),
                ),
                encoding="utf-8",
                newline="\n",
            )
            temporary.replace(self.path)
            return True
        except OSError:
            self.logger.exception("Could not write the cached Sentry state.")
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                self.logger.exception("Could not remove the temporary Sentry state.")
            return False
