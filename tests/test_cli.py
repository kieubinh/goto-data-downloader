from __future__ import annotations

import datetime as dt
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from goto_data_downloader import cli, transcribe


class DateHelpersTests(unittest.TestCase):
    def test_parse_utc_accepts_z_suffix(self) -> None:
        parsed = cli.parse_utc("2026-01-01T12:34:56Z")

        self.assertEqual(parsed.tzinfo, dt.timezone.utc)
        self.assertEqual(cli.iso_z(parsed), "2026-01-01T12:34:56.000Z")

    def test_chunks_split_ranges_to_api_limit(self) -> None:
        start = cli.parse_utc("2026-01-01T00:00:00Z")
        end = cli.parse_utc("2026-03-10T00:00:00Z")

        ranges = cli.chunks(start, end)

        self.assertEqual(len(ranges), 3)
        self.assertEqual(ranges[0], (start, cli.parse_utc("2026-02-01T00:00:00Z")))
        self.assertEqual(ranges[-1][1], end)

    def test_filename_timestamp_uses_requested_timezone(self) -> None:
        timestamp = cli.filename_timestamp(
            "2026-01-01T00:00:00.123Z",
            ZoneInfo("Australia/Sydney"),
        )

        self.assertEqual(timestamp, "2026-01-01_110000.123_AEDT")


class ManifestTests(unittest.TestCase):
    def test_manifest_round_trip_and_range_match(self) -> None:
        rows = [
            {
                "recording_id": "rec-1",
                "call_created": "2026-01-01T00:30:00Z",
                "file": "example.mp3",
            }
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "manifest.csv"

            cli.write_manifest(path, rows)
            loaded = cli.read_manifest(path)

        self.assertEqual(loaded[0]["recording_id"], "rec-1")
        self.assertTrue(
            cli.manifest_matches_range(
                loaded,
                cli.parse_utc("2026-01-01T00:00:00Z"),
                cli.parse_utc("2026-01-02T00:00:00Z"),
            )
        )
        self.assertFalse(
            cli.manifest_matches_range(
                loaded,
                cli.parse_utc("2026-01-02T00:00:00Z"),
                cli.parse_utc("2026-01-03T00:00:00Z"),
            )
        )

    def test_safe_name_removes_path_characters(self) -> None:
        self.assertEqual(cli.safe_name("../weird id: 123"), ".._weird_id_123")


class TranscriptionTests(unittest.TestCase):
    def test_worker_config_splits_cpu_threads_across_processes(self) -> None:
        args = transcribe.parse_args(["--workers", "4", "--model", "small", "--beam-size", "1"])

        config = transcribe.build_worker_config(args)

        self.assertEqual(config["model"], "small")
        self.assertEqual(config["beam_size"], 1)
        self.assertGreaterEqual(config["cpu_threads"], 1)

    def test_transcript_completion_requires_non_empty_txt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "recording.txt"
            path.write_text("", encoding="utf-8")
            self.assertFalse(transcribe.is_complete_transcript(path))

            path.write_text("hello\n", encoding="utf-8")
            self.assertTrue(transcribe.is_complete_transcript(path))

    def test_audio_discovery_filters_supported_extensions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "a.mp3").write_bytes(b"audio")
            (folder / "b.txt").write_text("nope", encoding="utf-8")

            files = transcribe.iter_audio_files(folder, "*.*", None)

        self.assertEqual([file.name for file in files], ["a.mp3"])


if __name__ == "__main__":
    unittest.main()
