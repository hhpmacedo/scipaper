"""Optional, expiring human steering for the autonomous Signal pipeline.

Signal runs fully autonomously from live signals, LLM triage, and recent
edition memory. If ``data/steering.yaml`` exists and has not passed its
``valid_until`` date, its soft guidance (``watch``, ``mute``, ``notes``) is
passed to the triage and Editor-in-Chief prompts. Once ``valid_until`` passes,
it automatically expires so stale preferences never silently bias editions.
"""

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import List, Optional

import yaml

logger = logging.getLogger(__name__)

DEFAULT_STEERING_PATH = Path("data/steering.yaml")


@dataclass
class SteeringConfig:
    """Optional, time-bounded editorial steering notes."""

    watch: List[str] = field(default_factory=list)
    mute: List[str] = field(default_factory=list)
    notes: str = ""
    valid_until: Optional[str] = None
    expired: bool = False

    @property
    def active(self) -> bool:
        """True when steering is non-expired and carries at least one directive."""
        if self.expired:
            return False
        return bool(self.watch or self.mute or (self.notes and self.notes.strip()))

    def to_prompt_block(self) -> str:
        """Format active steering as soft context for LLM triage / slate selection."""
        if not self.active:
            return ""
        lines = ["Optional editorial steering (soft guidance, not a rigid filter):"]
        if self.watch:
            lines.append("- Watch for: " + "; ".join(self.watch))
        if self.mute:
            lines.append("- Down-weight / skip unless major: " + "; ".join(self.mute))
        if self.notes and self.notes.strip():
            lines.append(f"- Editor notes: {self.notes.strip()}")
        return "\n".join(lines)


def _parse_date(value) -> Optional[date]:
    if value is None:
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, datetime):
        return value.date()
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def load_steering(
    path: Optional[Path] = None,
    today: Optional[date] = None,
) -> SteeringConfig:
    """Load optional editorial steering YAML.

    Degrades gracefully to an inactive ``SteeringConfig()`` on missing, empty,
    or malformed files. Automatically ignores entries past ``valid_until``.
    """
    steering_path = Path(path) if path else DEFAULT_STEERING_PATH
    if not steering_path.exists():
        return SteeringConfig()

    try:
        raw = yaml.safe_load(steering_path.read_text())
    except Exception as e:
        logger.warning(f"Failed to parse {steering_path} ({e}); ignoring steering")
        return SteeringConfig()

    if not isinstance(raw, dict):
        return SteeringConfig()

    ref_today = today or datetime.now(timezone.utc).date()
    valid_until_raw = raw.get("valid_until")
    valid_until_date = _parse_date(valid_until_raw)
    if valid_until_date is not None and valid_until_date < ref_today:
        logger.info(
            f"Steering file {steering_path} expired on {valid_until_date.isoformat()}; "
            "running fully autonomously"
        )
        return SteeringConfig(
            valid_until=valid_until_date.isoformat(),
            expired=True,
        )

    watch = [str(x).strip() for x in (raw.get("watch") or []) if str(x).strip()]
    mute = [str(x).strip() for x in (raw.get("mute") or []) if str(x).strip()]
    notes = str(raw.get("notes") or "").strip()

    return SteeringConfig(
        watch=watch,
        mute=mute,
        notes=notes,
        valid_until=valid_until_date.isoformat() if valid_until_date else None,
        expired=False,
    )
