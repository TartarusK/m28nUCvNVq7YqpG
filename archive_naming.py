#!/usr/bin/env python3
"""Shared filename parsing and Google Drive folder layout helpers.

Organizes TikTok LIVE recordings into:
    @<username>/<YYYY>/<MM>-<Mes>/<DD-MM-YYYY>_<HH-MM-SS>_<username>.mp4
"""
from __future__ import annotations

import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

SPANISH_MONTHS: dict[int, str] = {
    1: "Enero",
    2: "Febrero",
    3: "Marzo",
    4: "Abril",
    5: "Mayo",
    6: "Junio",
    7: "Julio",
    8: "Agosto",
    9: "Septiembre",
    10: "Octubre",
    11: "Noviembre",
    12: "Diciembre",
}

# Standard TikTok-Live-Recorder output:
#   TK_daily_esther._.0_2026.12.25_17-41-19.mp4
#   TK_silviaasoto.__2026.12.24_22-00-35.mp4
#   TK_marieeleea_2026.12.25_20-45-33_flv.mp4
_TK_PATTERN = re.compile(
    r"^(?:TK_)?(?P<user>.+?)_(?P<year>\d{4})[.\-](?P<month>\d{2})[.\-](?P<day>\d{2})"
    r"_(?P<hour>\d{2})-(?P<minute>\d{2})-(?P<second>\d{2})(?:_flv)?\.(?P<ext>mp4|flv)$",
    re.IGNORECASE,
)

# Already-formatted DD-MM-YYYY output (for idempotency / merge_segments sorting):
#   25-12-2026_17-41-19_daily_esther._.0.mp4
#   25-12-2026_17-41-19_daily_esther._.0_2.mp4
_DMY_PATTERN = re.compile(
    r"^(?P<day>\d{2})-(?P<month>\d{2})-(?P<year>\d{4})"
    r"_(?P<hour>\d{2})-(?P<minute>\d{2})-(?P<second>\d{2})"
    r"_(?P<user>.+?)(?:_(?P<dup>\d+))?\.(?P<ext>mp4|flv)$",
    re.IGNORECASE,
)

# Generic fallback for extracting a timestamp from any filename (used by merge_segments.py)
_ANY_YMD_PATTERN = re.compile(
    r"(?P<year>\d{4})[.\-](?P<month>\d{2})[.\-](?P<day>\d{2})[_\- ]"
    r"(?P<hour>\d{2})[-:.](?P<minute>\d{2})[-:.](?P<second>\d{2})"
)
_ANY_DMY_PATTERN = re.compile(
    r"(?P<day>\d{2})[.\-](?P<month>\d{2})[.\-](?P<year>\d{4})[_\- ]"
    r"(?P<hour>\d{2})[-:.](?P<minute>\d{2})[-:.](?P<second>\d{2})"
)


@dataclass(frozen=True)
class ParsedRecording:
    username: str
    recorded_at: datetime  # timezone-aware (UTC by default)
    extension: str
    was_flv_temp: bool = False
    is_utc_source: bool = True


def sanitize_username(username: str) -> str:
    """Normalize a TikTok username for safe folder and file naming."""
    cleaned = username.strip().lstrip("@").strip()
    cleaned = cleaned.replace("/", "_").replace("\\", "_")
    return cleaned


def resolve_timezone(tz_name: str | None) -> timezone | ZoneInfo:
    """Resolve an optional IANA timezone name, falling back safely to UTC."""
    if not tz_name or not tz_name.strip():
        return timezone.utc
    try:
        return ZoneInfo(tz_name.strip())
    except ZoneInfoNotFoundError:
        print(
            f"⚠️ Zona horaria '{tz_name}' no reconocida; usando UTC.",
            file=sys.stderr,
        )
        return timezone.utc


def parse_recording_filename(filename: str) -> ParsedRecording | None:
    """Parse username and UTC recording timestamp from a recording filename."""
    name = Path(filename).name

    match = _DMY_PATTERN.match(name)
    if match:
        try:
            dt = datetime(
                int(match.group("year")),
                int(match.group("month")),
                int(match.group("day")),
                int(match.group("hour")),
                int(match.group("minute")),
                int(match.group("second")),
                tzinfo=timezone.utc,
            )
            return ParsedRecording(
                username=sanitize_username(match.group("user")),
                recorded_at=dt,
                extension=match.group("ext").lower(),
                was_flv_temp=False,
                is_utc_source=False,
            )
        except ValueError:
            return None

    match = _TK_PATTERN.match(name)
    if match:
        try:
            dt = datetime(
                int(match.group("year")),
                int(match.group("month")),
                int(match.group("day")),
                int(match.group("hour")),
                int(match.group("minute")),
                int(match.group("second")),
                tzinfo=timezone.utc,
            )
            return ParsedRecording(
                username=sanitize_username(match.group("user")),
                recorded_at=dt,
                extension=match.group("ext").lower(),
                was_flv_temp=name.lower().endswith("_flv.mp4"),
            )
        except ValueError:
            return None

    return None


def extract_sort_datetime(path: Path) -> tuple[int, datetime, str]:
    """Return a chronological sort key supporting both DD-MM-YYYY and YYYY.MM.DD."""
    name = path.name
    parsed = parse_recording_filename(name)
    if parsed is not None:
        return (0, parsed.recorded_at, name)

    for pattern in (_ANY_YMD_PATTERN, _ANY_DMY_PATTERN):
        match = pattern.search(name)
        if match:
            try:
                dt = datetime(
                    int(match.group("year")),
                    int(match.group("month")),
                    int(match.group("day")),
                    int(match.group("hour")),
                    int(match.group("minute")),
                    int(match.group("second")),
                    tzinfo=timezone.utc,
                )
                return (0, dt, name)
            except ValueError:
                pass

    return (1, datetime.min.replace(tzinfo=timezone.utc), name)


def build_relative_target(
    username: str,
    recorded_at: datetime,
    *,
    tz_name: str | None = None,
    extension: str = "mp4",
    suffix: str = "",
) -> Path:
    """Build relative archive path: @user/YYYY/MM-Mes/DD-MM-YYYY_HH-MM-SS_user.mp4."""
    clean_user = sanitize_username(username)
    if not clean_user:
        raise ValueError("Username cannot be empty")

    if recorded_at.tzinfo is None:
        recorded_at = recorded_at.replace(tzinfo=timezone.utc)

    target_tz = resolve_timezone(tz_name)
    local_dt = recorded_at.astimezone(target_tz)

    year_folder = f"{local_dt.year:04d}"
    month_folder = f"{local_dt.month:02d}-{SPANISH_MONTHS[local_dt.month]}"
    date_part = local_dt.strftime("%d-%m-%Y_%H-%M-%S")
    ext = extension.lstrip(".").lower() or "mp4"
    filename = f"{date_part}_{clean_user}{suffix}.{ext}"

    return Path(f"@{clean_user}") / year_folder / month_folder / filename
