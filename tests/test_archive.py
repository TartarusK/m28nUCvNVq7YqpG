#!/usr/bin/env python3
"""Unit tests for naming, safe FFmpeg repair fallback, and Drive organization."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import archive_naming
import organize_drive
import process_recordings


class ArchiveNamingTests(unittest.TestCase):
    def test_parse_standard_tiktok_live_recorder_filenames(self) -> None:
        cases = [
            ("TK_daily_esther._.0_2026.12.25_17-41-19.mp4", "daily_esther._.0", False),
            ("TK_silviaasoto.__2026.12.24_22-00-35.mp4", "silviaasoto._", False),
            ("TK_monita_restrepo_2026.12.25_17-10-47.mp4", "monita_restrepo", False),
            ("TK_marieeleea_2026.12.25_20-45-33_flv.mp4", "marieeleea", True),
            ("TK_ginger.gym.girl_2026-01-05_03-04-05.mp4", "ginger.gym.girl", False),
        ]
        for filename, expected_user, expected_flv in cases:
            with self.subTest(filename=filename):
                parsed = archive_naming.parse_recording_filename(filename)
                self.assertIsNotNone(parsed)
                assert parsed is not None
                self.assertEqual(parsed.username, expected_user)
                self.assertEqual(parsed.was_flv_temp, expected_flv)
                self.assertTrue(parsed.is_utc_source)

    def test_build_relative_target_dmy_format(self) -> None:
        dt = datetime(2026, 12, 25, 17, 41, 19, tzinfo=timezone.utc)
        rel = archive_naming.build_relative_target("daily_esther._.0", dt)
        self.assertEqual(
            rel.as_posix(),
            "@daily_esther._.0/2026/12-Diciembre/25-12-2026_17-41-19_daily_esther._.0.mp4",
        )

    def test_build_relative_target_with_mexico_timezone(self) -> None:
        # 2026-12-25 02:30:00 UTC -> 2026-12-24 20:30:00 in America/Mexico_City (UTC-6)
        dt = datetime(2026, 12, 25, 2, 30, 0, tzinfo=timezone.utc)
        rel = archive_naming.build_relative_target(
            "marieeleea", dt, tz_name="America/Mexico_City"
        )
        self.assertEqual(
            rel.as_posix(),
            "@marieeleea/2026/12-Diciembre/24-12-2026_20-30-00_marieeleea.mp4",
        )

    def test_invalid_timezone_falls_back_to_utc(self) -> None:
        dt = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc)
        rel = archive_naming.build_relative_target("user1", dt, tz_name="Invalid/Zone")
        self.assertEqual(
            rel.as_posix(),
            "@user1/2026/12-Diciembre/25-12-2026_10-00-00_user1.mp4",
        )

    def test_extract_sort_datetime_across_months_dmy(self) -> None:
        paths = [
            Path("02-02-2026_09-00-00_user.mp4"),
            Path("25-01-2026_23-59-00_user.mp4"),
            Path("01-02-2026_08-00-00_user.mp4"),
        ]
        ordered = [p.name for p in sorted(paths, key=archive_naming.extract_sort_datetime)]
        self.assertEqual(
            ordered,
            [
                "25-01-2026_23-59-00_user.mp4",
                "01-02-2026_08-00-00_user.mp4",
                "02-02-2026_09-00-00_user.mp4",
            ],
        )


class ProcessRecordingsTests(unittest.TestCase):
    def test_ffmpeg_failure_preserves_original_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            in_dir = root / "recordings"
            out_dir = root / "staged"
            in_dir.mkdir()
            src = in_dir / "TK_daily_esther._.0_2026.12.25_17-41-19.mp4"
            original_payload = b"ORIGINAL_VIDEO_BYTES" * 200
            src.write_bytes(original_payload)

            fake_fail = subprocess.CompletedProcess(
                args=["ffmpeg"], returncode=1, stdout="", stderr="simulated ffmpeg error"
            )
            with mock.patch("process_recordings.subprocess.run", return_value=fake_fail):
                rows = process_recordings.process_directory(
                    in_dir, out_dir, fallback_username="daily_esther._.0"
                )

            self.assertEqual(len(rows), 1)
            expected = (
                out_dir
                / "@daily_esther._.0/2026/12-Diciembre/25-12-2026_17-41-19_daily_esther._.0.mp4"
            )
            self.assertTrue(expected.exists())
            self.assertEqual(expected.read_bytes(), original_payload)
            self.assertTrue(src.exists())  # original untouched

    def test_ffmpeg_success_writes_repaired_file_and_handles_flv_temp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            in_dir = root / "recordings"
            out_dir = root / "staged"
            in_dir.mkdir()
            src = in_dir / "TK_silviaasoto.__2026.12.24_22-00-35_flv.mp4"
            src.write_bytes(b"RAW_FLV" * 300)
            repaired_payload = b"REPAIRED_MP4" * 300

            def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
                if cmd[0] == "ffmpeg":
                    Path(cmd[-1]).write_bytes(repaired_payload)
                    return subprocess.CompletedProcess(cmd, 0, "", "")
                return subprocess.CompletedProcess(cmd, 0, "video\naudio\n", "")

            with mock.patch("process_recordings.subprocess.run", side_effect=fake_run), \
                 mock.patch("process_recordings.shutil.which", return_value="/usr/bin/ffprobe"):
                rows = process_recordings.process_directory(
                    in_dir, out_dir, fallback_username="silviaasoto._"
                )

            self.assertEqual(len(rows), 1)
            expected = (
                out_dir
                / "@silviaasoto._/2026/12-Diciembre/24-12-2026_22-00-35_silviaasoto._.mp4"
            )
            self.assertTrue(expected.exists())
            self.assertEqual(expected.read_bytes(), repaired_payload)

    def test_empty_recordings_dir_is_handled_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            in_dir = root / "recordings"
            out_dir = root / "staged"
            in_dir.mkdir()
            rows = process_recordings.process_directory(
                in_dir, out_dir, fallback_username="marieeleea"
            )
            self.assertEqual(rows, [])


class OrganizeDriveTests(unittest.TestCase):
    def test_plan_moves_skips_unrecognized_and_existing(self) -> None:
        root_files = [
            "TK_daily_esther._.0_2026.12.25_17-41-19.mp4",
            "TK_silviaasoto.__2026.12.24_22-00-35.mp4",
            "notas_personales.txt",
        ]
        existing = {
            "@silviaasoto._/2026/12-Diciembre/24-12-2026_22-00-35_silviaasoto._.mp4",
        }
        plans = organize_drive.plan_moves(root_files, existing)
        by_name = {p.source_name: p for p in plans}

        self.assertEqual(by_name["TK_daily_esther._.0_2026.12.25_17-41-19.mp4"].action, "move")
        self.assertEqual(
            by_name["TK_daily_esther._.0_2026.12.25_17-41-19.mp4"].target_rel,
            "@daily_esther._.0/2026/12-Diciembre/25-12-2026_17-41-19_daily_esther._.0.mp4",
        )
        self.assertEqual(by_name["TK_silviaasoto.__2026.12.24_22-00-35.mp4"].action, "skip_exists")
        self.assertEqual(by_name["notas_personales.txt"].action, "skip_unrecognized")


if __name__ == "__main__":
    unittest.main()
