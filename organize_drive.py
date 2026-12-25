#!/usr/bin/env python3
"""Organize existing flat TikTok LIVE recordings already stored in Google Drive.

Uses server-side `rclone moveto` (instant on Google Drive, zero re-upload).
Only inspects files directly in the root of `remote_path` (`--max-depth 1`),
leaving already-organized subfolders untouched.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass

from archive_naming import build_relative_target, parse_recording_filename


@dataclass
class MovePlan:
    source_name: str
    target_rel: str
    action: str  # "move", "skip_unrecognized", "skip_exists", "error"
    detail: str = ""


def rclone_list_files(remote_path: str, *, max_depth: int | None = 1) -> list[str]:
    """Return relative file paths from rclone lsjson."""
    cmd = ["rclone", "lsjson", "--files-only", "--no-mimetype", "--no-modtime"]
    if max_depth is None:
        cmd.append("--recursive")
    else:
        cmd.extend(["--max-depth", str(max_depth)])
    cmd.append(remote_path)

    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"rclone lsjson falló: {proc.stderr.strip()}")
    entries = json.loads(proc.stdout or "[]")
    return [entry["Path"] for entry in entries if not entry.get("IsDir")]


def plan_moves(
    root_files: list[str],
    existing_all_files: set[str],
    *,
    tz_name: str | None = None,
) -> list[MovePlan]:
    """Compute safe move operations for top-level files."""
    plans: list[MovePlan] = []
    reserved_targets: set[str] = set(existing_all_files)

    for filename in sorted(root_files):
        parsed = parse_recording_filename(filename)
        if parsed is None:
            plans.append(
                MovePlan(
                    source_name=filename,
                    target_rel="",
                    action="skip_unrecognized",
                    detail="Nombre no reconocido; se deja sin cambios",
                )
            )
            continue

        rel_target = build_relative_target(
            parsed.username,
            parsed.recorded_at,
            tz_name=tz_name if parsed.is_utc_source else None,
            extension=parsed.extension,
        ).as_posix()

        if rel_target in reserved_targets:
            plans.append(
                MovePlan(
                    source_name=filename,
                    target_rel=rel_target,
                    action="skip_exists",
                    detail="Ya existe un archivo con el mismo nombre en destino",
                )
            )
            continue

        reserved_targets.add(rel_target)
        plans.append(
            MovePlan(
                source_name=filename,
                target_rel=rel_target,
                action="move",
            )
        )

    return plans


def execute_plans(
    remote_path: str,
    plans: list[MovePlan],
    *,
    dry_run: bool,
) -> list[MovePlan]:
    base = remote_path.rstrip("/")
    results: list[MovePlan] = []

    for item in plans:
        if item.action != "move":
            results.append(item)
            continue

        src = f"{base}/{item.source_name}"
        dst = f"{base}/{item.target_rel}"

        if dry_run:
            print(f"[SIMULACIÓN] {item.source_name}  -->  {item.target_rel}")
            results.append(
                MovePlan(
                    source_name=item.source_name,
                    target_rel=item.target_rel,
                    action="move",
                    detail="Simulación (sin cambios)",
                )
            )
            continue

        print(f"📦 Moviendo: {item.source_name}  -->  {item.target_rel}")
        proc = subprocess.run(
            ["rclone", "moveto", src, dst],
            capture_output=True,
            text=True,
        )
        if proc.returncode == 0:
            results.append(
                MovePlan(
                    source_name=item.source_name,
                    target_rel=item.target_rel,
                    action="move",
                    detail="Movido correctamente",
                )
            )
        else:
            err = proc.stderr.strip() or f"exit code {proc.returncode}"
            print(f"❌ Error moviendo {item.source_name}: {err}", file=sys.stderr)
            results.append(
                MovePlan(
                    source_name=item.source_name,
                    target_rel=item.target_rel,
                    action="error",
                    detail=err,
                )
            )

    return results


def write_summary(results: list[MovePlan], *, dry_run: bool) -> None:
    moved = [r for r in results if r.action == "move"]
    skipped_exists = [r for r in results if r.action == "skip_exists"]
    skipped_unknown = [r for r in results if r.action == "skip_unrecognized"]
    errors = [r for r in results if r.action == "error"]

    mode_label = "SIMULACIÓN (dry_run=true, no se movió nada)" if dry_run else "EJECUCIÓN REAL"
    print("\n=== Resumen ===")
    print(f"Modo: {mode_label}")
    print(f"Para mover / movidos: {len(moved)}")
    print(f"Omitidos (ya existían en destino): {len(skipped_exists)}")
    print(f"Omitidos (formato no reconocido): {len(skipped_unknown)}")
    print(f"Errores: {len(errors)}")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return

    lines = [
        f"### 📂 Organización de Google Drive — {mode_label}",
        "",
        f"- **Archivos {'a mover' if dry_run else 'movidos'}:** {len(moved)}",
        f"- **Omitidos (ya existían en destino):** {len(skipped_exists)}",
        f"- **Omitidos (nombre no reconocido):** {len(skipped_unknown)}",
        f"- **Errores:** {len(errors)}",
        "",
    ]
    if results:
        lines.append("| Archivo en raíz | Destino | Estado |")
        lines.append("|---|---|---|")
        for r in results[:200]:
            dst_display = f"`{r.target_rel}`" if r.target_rel else "—"
            lines.append(f"| `{r.source_name}` | {dst_display} | {r.detail or r.action} |")
        if len(results) > 200:
            lines.append(f"\n_...y {len(results) - 200} archivos adicionales (ver logs)._")
    else:
        lines.append("✅ No hay archivos sueltos en la raíz de la carpeta de Drive.")

    lines.append("")
    with open(summary_path, "a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Reorganiza grabaciones existentes en la raíz de Google Drive."
    )
    parser.add_argument(
        "--remote-path",
        default=os.environ.get("DRIVE_REMOTE_PATH") or "gdrive:tiktok-live",
        help="Ruta remota de rclone (por defecto: gdrive:tiktok-live)",
    )
    parser.add_argument(
        "--timezone",
        default=os.environ.get("ARCHIVE_TIMEZONE", ""),
        help="Zona horaria IANA opcional (ej. America/Mexico_City). Por defecto UTC.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Ejecuta los movimientos reales. Sin esta bandera solo hace simulación.",
    )
    args = parser.parse_args()

    dry_run = not args.apply
    print(f"🔍 Listando archivos en raíz de: {args.remote_path}")
    root_files = rclone_list_files(args.remote_path, max_depth=1)
    if not root_files:
        print("✅ No hay archivos sueltos en la raíz. Todo está limpio.")
        write_summary([], dry_run=dry_run)
        return 0

    print(f"🔎 Encontrados {len(root_files)} archivos en la raíz. Verificando destinos existentes...")
    existing_all = set(rclone_list_files(args.remote_path, max_depth=None))

    plans = plan_moves(root_files, existing_all, tz_name=args.timezone or None)
    results = execute_plans(args.remote_path, plans, dry_run=dry_run)
    write_summary(results, dry_run=dry_run)

    return 1 if any(r.action == "error" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
