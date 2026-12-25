"""One-key switch for shadow computation (architecture review §9, migration rows).

The switch is a file, not a code path: stopping the observer must not require a
deploy, a restart or a change to the loop.  Flipping it off makes
``scripts/a23_shadow_report.py`` exit before it reads the ledger, so the new
computation is not run at all; the original loop keeps using its persisted
state and is untouched.

What is written here is control state only (``shadow.switch`` under the report
directory).  It is not ticket/attempt/delivery state and never enters the
ledger.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Mapping

SWITCH_FILE = "shadow.switch"
ENV_VAR = "A23_SHADOW"


class ShadowSwitch:
    """A tiny, atomic on/off file with an env override for one-shot runs."""

    def __init__(self, path: str | Path | None = None) -> None:
        if path is None:
            path = os.environ.get("A23_SHADOW_SWITCH") or SWITCH_FILE
        self.path = Path(path).expanduser()

    # -- read --------------------------------------------------------------

    def _load(self) -> Mapping[str, Any]:
        try:
            raw = self.path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, Mapping) else {}

    def enabled(self) -> bool:
        env = os.environ.get(ENV_VAR, "").strip().lower()
        if env in ("off", "0", "false", "no", "disabled"):
            return False
        if env in ("on", "1", "true", "yes", "enabled"):
            return True
        data = self._load()
        # Absence means "not disabled yet": the observer is opt-in as a tool,
        # but the explicit off state always wins.
        return bool(data.get("enabled", True))

    def status(self) -> dict[str, Any]:
        data = self._load()
        return {
            "path": str(self.path),
            "enabled": self.enabled(),
            "file_enabled": data.get("enabled"),
            "changed_at": data.get("changed_at"),
            "reason": data.get("reason", ""),
            "env_override": os.environ.get(ENV_VAR, ""),
        }

    # -- write -------------------------------------------------------------

    def set_enabled(self, enabled: bool, *, reason: str = "") -> dict[str, Any]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "enabled": bool(enabled),
            "changed_at": time.time(),
            "reason": reason,
        }
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, self.path)
        return self.status()

    def disable(self, reason: str = "") -> dict[str, Any]:
        return self.set_enabled(False, reason=reason)

    def enable(self, reason: str = "") -> dict[str, Any]:
        return self.set_enabled(True, reason=reason)


__all__ = ["ENV_VAR", "SWITCH_FILE", "ShadowSwitch"]
