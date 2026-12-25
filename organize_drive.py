#!/usr/bin/env python3
"""Organize existing flat TikTok LIVE recordings already stored in Google Drive.

Performance & safety architecture:
- Starts ONE persistent `rclone rcd` daemon so Google Drive's OAuth token,
  HTTP/2 connection pool, and folder-ID cache stay warm in memory.
- Pre-creates all unique target folders SEQUENTIALLY via `operations/mkdir`
  so Google Drive never creates duplicate folders with the same name.
- Moves files via server-side `operations/movefile` (zero download/re-upload)
  with bounded concurrency (`--workers`, default 4) and `--tpslimit=8`.
- Only inspects files directly in the root of `remote_path` (`--max-depth 1`),
  leaving already-organized subfolders untouched.
"""
from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Iterator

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

    # Process normal .mp4 files before *_flv.mp4 temp files so clean MP4s keep the primary name.
    ordered_files = sorted(
        root_files,
        key=lambda name: (name.lower().endswith("_flv.mp4"), name),
    )

    for filename in ordered_files:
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

        effective_tz = tz_name if parsed.is_utc_source else None
        rel_target = build_relative_target(
            parsed.username,
            parsed.recorded_at,
            tz_name=effective_tz,
            extension=parsed.extension,
        ).as_posix()

        # If an interrupted _flv.mp4 collides with its converted .mp4, keep both with _flv suffix.
        if rel_target in reserved_targets and parsed.was_flv_temp:
            rel_target = build_relative_target(
                parsed.username,
                parsed.recorded_at,
                tz_name=effective_tz,
                extension=parsed.extension,
                suffix="_flv",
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


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def rc_call(
    base_url: str,
    endpoint: str,
    payload: dict[str, object],
    *,
    timeout: float = 120.0,
) -> dict[str, object]:
    """Invoke an rclone rc HTTP JSON endpoint."""
    url = f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body.strip() else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            detail = json.loads(body).get("error", body)
        except Exception:
            detail = body or str(exc)
        raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"No se pudo conectar a rclone rcd: {exc}") from exc


@contextmanager
def rclone_daemon(*, tpslimit: int = 8) -> Iterator[str]:
    """Run a single persistent `rclone rcd` daemon and guarantee clean shutdown."""
    port = _pick_free_port()
    base_url = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [
            "rclone",
            "rcd",
            "--rc-no-auth",
            f"--rc-addr=127.0.0.1:{port}",
            f"--tpslimit={tpslimit}",
            f"--tpslimit-burst={tpslimit}",
            "--retries=5",
            "--low-level-retries=10",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20.0
        last_err: Exception | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                stderr = proc.stderr.read() if proc.stderr else ""
                raise RuntimeError(
                    f"rclone rcd terminó inesperadamente (código {proc.returncode}): {stderr.strip()}"
                )
            try:
                rc_call(base_url, "rc/noop", {}, timeout=2.0)
                break
            except Exception as exc:
                last_err = exc
                time.sleep(0.2)
        else:
            raise RuntimeError(f"Tiempo de espera agotado iniciando rclone rcd: {last_err}")

        yield base_url
    finally:
        try:
            rc_call(base_url, "core/quit", {}, timeout=3.0)
        except Exception:
            pass
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        if proc.stderr:
            proc.stderr.close()


def _format_eta(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    m, s = divmod(total, 60)
    h, m = divmod(m, 60)
    if h > 0:
        return f"{h}h {m:02d}m {s:02d}s"
    if m > 0:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def execute_plans_via_rc(
    remote_path: str,
    plans: list[MovePlan],
    *,
    rc_base_url: str,
    workers: int = 4,
) -> list[MovePlan]:
    """Pre-create target folders sequentially, then move files in parallel via rclone rc."""
    base = remote_path.rstrip("/")
    passthrough = [p for p in plans if p.action != "move"]
    to_move = [p for p in plans if p.action == "move"]
    if not to_move:
        return list(plans)

    # 1. Pre-create unique target directories SEQUENTIALLY to prevent Google Drive duplicate folders.
    unique_dirs = sorted(
        {
            PurePosixPath(item.target_rel).parent.as_posix()
            for item in to_move
            if PurePosixPath(item.target_rel).parent.as_posix() not in {"", "."}
        }
    )
    print(
        f"📁 Preparando {len(unique_dirs)} carpetas destino en Google Drive...",
        flush=True,
    )
    for idx, folder in enumerate(unique_dirs, start=1):
        rc_call(rc_base_url, "operations/mkdir", {"fs": base, "remote": folder})
        if idx % 20 == 0 or idx == len(unique_dirs):
            print(f"   Carpetas listas: {idx}/{len(unique_dirs)}", flush=True)

    # 2. Move files concurrently using warm dircache + HTTP/2 connection pool.
    total = len(to_move)
    max_workers = max(1, min(workers, total))
    print(
        f"🚀 Moviendo {total} archivos con {max_workers} trabajadores en paralelo...",
        flush=True,
    )
    started_at = time.monotonic()
    completed = 0
    ok_count = 0
    err_count = 0
    move_results: dict[int, MovePlan] = {}

    def _move_one(index: int, item: MovePlan) -> tuple[int, MovePlan]:
        try:
            rc_call(
                rc_base_url,
                "operations/movefile",
                {
                    "srcFs": base,
                    "srcRemote": item.source_name,
                    "dstFs": base,
                    "dstRemote": item.target_rel,
                },
                timeout=120.0,
            )
            return (
                index,
                MovePlan(
                    source_name=item.source_name,
                    target_rel=item.target_rel,
                    action="move",
                    detail="Movido correctamente",
                ),
            )
        except Exception as exc:
            return (
                index,
                MovePlan(
                    source_name=item.source_name,
                    target_rel=item.target_rel,
                    action="error",
                    detail=str(exc),
                ),
            )

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_move_one, idx, item) for idx, item in enumerate(to_move)]
        for fut in as_completed(futures):
            idx, result = fut.result()
            move_results[idx] = result
            completed += 1
            if result.action == "error":
                err_count += 1
                print(
                    f"❌ [{completed}/{total}] Error moviendo {result.source_name}: {result.detail}",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                ok_count += 1

            if completed % 25 == 0 or completed == total:
                elapsed = max(0.001, time.monotonic() - started_at)
                rate = completed / elapsed
                eta = (total - completed) / rate if rate > 0 else 0.0
                pct = (completed / total) * 100.0
                print(
                    f"📦 Progreso: {completed}/{total} ({pct:.1f}%) | "
                    f"Movidos: {ok_count} | Errores: {err_count} | "
                    f"{rate:.1f} arch/s | ETA: ~{_format_eta(eta)}",
                    flush=True,
                )

    ordered_moved = [move_results[i] for i in range(total)]
    return ordered_moved + passthrough


def execute_plans(
    remote_path: str,
    plans: list[MovePlan],
    *,
    dry_run: bool,
    workers: int = 4,
    tpslimit: int = 8,
) -> list[MovePlan]:
    if dry_run:
        results: list[MovePlan] = []
        for item in plans:
            if item.action == "move":
                print(
                    f"[SIMULACIÓN] {item.source_name}  -->  {item.target_rel}",
                    flush=True,
                )
                results.append(
                    MovePlan(
                        source_name=item.source_name,
                        target_rel=item.target_rel,
                        action="move",
                        detail="Simulación (sin cambios)",
                    )
                )
            else:
                results.append(item)
        return results

    if not any(p.action == "move" for p in plans):
        return list(plans)

    with rclone_daemon(tpslimit=tpslimit) as rc_url:
        return execute_plans_via_rc(
            remote_path,
            plans,
            rc_base_url=rc_url,
            workers=workers,
        )


def write_summary(results: list[MovePlan], *, dry_run: bool) -> None:
    moved = [r for r in results if r.action == "move"]
    skipped_exists = [r for r in results if r.action == "skip_exists"]
    skipped_unknown = [r for r in results if r.action == "skip_unrecognized"]
    errors = [r for r in results if r.action == "error"]

    mode_label = "SIMULACIÓN (dry_run=true, no se movió nada)" if dry_run else "EJECUCIÓN REAL"
    print("\n=== Resumen ===", flush=True)
    print(f"Modo: {mode_label}", flush=True)
    print(f"Para mover / movidos: {len(moved)}", flush=True)
    print(f"Omitidos (ya existían en destino): {len(skipped_exists)}", flush=True)
    print(f"Omitidos (formato no reconocido): {len(skipped_unknown)}", flush=True)
    print(f"Errores: {len(errors)}", flush=True)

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
        "--workers",
        type=int,
        default=4,
        help="Número de movimientos simultáneos contra rclone rcd (por defecto: 4)",
    )
    parser.add_argument(
        "--tpslimit",
        type=int,
        default=8,
        help="Límite de transacciones por segundo para cuidar cuotas de Drive (por defecto: 8)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Ejecuta los movimientos reales. Sin esta bandera solo hace simulación.",
    )
    args = parser.parse_args()

    dry_run = not args.apply
    print(f"🔍 Listando archivos en raíz de: {args.remote_path}", flush=True)
    root_files = rclone_list_files(args.remote_path, max_depth=1)
    if not root_files:
        print("✅ No hay archivos sueltos en la raíz. Todo está limpio.", flush=True)
        write_summary([], dry_run=dry_run)
        return 0

    print(
        f"🔎 Encontrados {len(root_files)} archivos en la raíz. Verificando destinos existentes...",
        flush=True,
    )
    existing_all = set(rclone_list_files(args.remote_path, max_depth=None))

    plans = plan_moves(root_files, existing_all, tz_name=args.timezone or None)
    results = execute_plans(
        args.remote_path,
        plans,
        dry_run=dry_run,
        workers=args.workers,
        tpslimit=args.tpslimit,
    )
    write_summary(results, dry_run=dry_run)

    return 1 if any(r.action == "error" for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
