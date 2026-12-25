#!/usr/bin/env python3
"""Safely repair/remux recorded videos with FFmpeg and stage them cleanly for Drive.

Key safety guarantees:
- Never deletes or overwrites an original recording unless the repaired MP4
  succeeds (exit code 0) and passes basic integrity checks.
- Rescues unfinished `*_flv.mp4` or `*.flv` files left behind if a LIVE or runner
  stopped abruptly.
- Stages outputs into `@<username>/<YYYY>/<MM>-<Mes>/<DD-MM-YYYY>_<HH-MM-SS>_<username>.mp4`.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from archive_naming import (
    build_relative_target,
    parse_recording_filename,
    sanitize_username,
)

MIN_VALID_BYTES = 1024


def probe_duration_seconds(path: Path) -> float | None:
    """Return video duration in seconds via ffprobe, or None if unavailable."""
    if not shutil.which("ffprobe"):
        return None
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    try:
        val = float(proc.stdout.strip())
        return val if val >= 0 else None
    except ValueError:
        return None


def has_media_streams(path: Path) -> bool:
    """Verify via ffprobe that the repaired container has at least one stream."""
    if not shutil.which("ffprobe"):
        return True
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "csv=p=0",
            str(path),
        ],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0 and bool(proc.stdout.strip())


def format_duration(seconds: float | None) -> str:
    if seconds is None:
        return "N/D"
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h {m:02d}m {s:02d}s"
    return f"{m}m {s:02d}s"


def format_size_mb(size_bytes: int) -> str:
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def unique_destination(output_dir: Path, relative_path: Path) -> Path:
    """Avoid filename collisions when two files share the exact same second."""
    candidate = output_dir / relative_path
    if not candidate.exists():
        return candidate
    stem = relative_path.stem
    ext = relative_path.suffix
    parent = relative_path.parent
    counter = 2
    while True:
        alt = output_dir / parent / f"{stem}_{counter}{ext}"
        if not alt.exists():
            return alt
        counter += 1


def repair_to_mp4(source: Path, dest_mp4: Path) -> tuple[bool, str]:
    """Remux source into dest_mp4 safely. Never deletes source."""
    dest_mp4.parent.mkdir(parents=True, exist_ok=True)
    tmp_out = dest_mp4.with_name(f".tmp_{dest_mp4.name}")

    cmd = [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-err_detect",
        "ignore_err",
        "-i",
        str(source),
        "-c",
        "copy",
        "-movflags",
        "+faststart",
        "-y",
        str(tmp_out),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.stderr.strip():
        print(proc.stderr.strip())

    if (
        proc.returncode == 0
        and tmp_out.exists()
        and tmp_out.stat().st_size >= MIN_VALID_BYTES
        and has_media_streams(tmp_out)
    ):
        tmp_out.replace(dest_mp4)
        return True, "Reparado y optimizado (faststart)"

    # Repair failed or produced an invalid output: preserve the original safely!
    tmp_out.unlink(missing_ok=True)
    fallback_dest = dest_mp4 if source.suffix.lower() == ".mp4" else dest_mp4.with_suffix(source.suffix.lower())
    shutil.copy2(source, fallback_dest)
    return False, "FFmpeg falló; se conservó el archivo original intacto"


def process_directory(
    input_dir: Path,
    output_dir: Path,
    *,
    fallback_username: str,
    tz_name: str | None = None,
) -> list[dict[str, str]]:
    """Process all .mp4 and .flv files from input_dir into organized output_dir."""
    if not input_dir.exists():
        print("ℹ️ No existe la carpeta de grabaciones; nada que procesar.")
        return []

    candidates = sorted(
        p for p in input_dir.iterdir()
        if p.is_file() and p.suffix.lower() in {".mp4", ".flv"} and not p.name.startswith(".")
    )

    if not candidates:
        print("ℹ️ No se generaron archivos de video en esta ejecución.")
        return []

    summary_rows: list[dict[str, str]] = []
    clean_fallback_user = sanitize_username(fallback_username)

    for src in candidates:
        size = src.stat().st_size
        if size == 0:
            print(f"⚠️ Omitiendo archivo vacío (0 bytes): {src.name}")
            continue

        parsed = parse_recording_filename(src.name)
        if parsed is not None:
            username = parsed.username or clean_fallback_user
            recorded_at = parsed.recorded_at
            effective_tz = tz_name if parsed.is_utc_source else None
        else:
            username = clean_fallback_user or "sin_usuario"
            recorded_at = datetime.fromtimestamp(src.stat().st_mtime, tz=timezone.utc)
            effective_tz = tz_name

        rel_target = build_relative_target(
            username,
            recorded_at,
            tz_name=effective_tz,
            extension="mp4",
        )
        dest = unique_destination(output_dir, rel_target)

        print(f"🛠️ Procesando: {src.name} -> {dest.relative_to(output_dir)}")
        ok, status = repair_to_mp4(src, dest)
        final_file = dest if dest.exists() else dest.with_suffix(src.suffix.lower())
        duration = probe_duration_seconds(final_file)
        final_size = final_file.stat().st_size

        icon = "✅" if ok else "⚠️"
        print(
            f"{icon} Listo: {final_file.relative_to(output_dir)} "
            f"({format_size_mb(final_size)}, {format_duration(duration)}) - {status}"
        )
        summary_rows.append(
            {
                "original": src.name,
                "destino": final_file.relative_to(output_dir).as_posix(),
                "duracion": format_duration(duration),
                "tamano": format_size_mb(final_size),
                "estado": status,
            }
        )

    return summary_rows


def write_github_summary(rows: list[dict[str, str]]) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    lines = ["### 🎬 Resumen de grabación procesada", ""]
    if not rows:
        lines.append("No se generó ningún archivo de video en esta ejecución.")
    else:
        lines.append("| Archivo destino en Drive | Duración | Tamaño | Estado |")
        lines.append("|---|---:|---:|---|")
        for row in rows:
            lines.append(
                f"| `{row['destino']}` | {row['duracion']} | {row['tamano']} | {row['estado']} |"
            )
    lines.append("")
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Repara MP4 con FFmpeg de forma segura y los organiza en carpetas."
    )
    parser.add_argument("--input-dir", type=Path, default=Path("recordings"))
    parser.add_argument("--output-dir", type=Path, default=Path("staged"))
    parser.add_argument("--username", required=True, help="Usuario de TikTok grabado")
    parser.add_argument(
        "--timezone",
        default=os.environ.get("ARCHIVE_TIMEZONE", ""),
        help="Zona horaria IANA opcional (ej. America/Mexico_City). Por defecto UTC.",
    )
    args = parser.parse_args()

    rows = process_directory(
        args.input_dir,
        args.output_dir,
        fallback_username=args.username,
        tz_name=args.timezone or None,
    )
    write_github_summary(rows)
    return 0


if __name__ == "__main__":
    sys.exit(main())
