"""Run: python -m unittest tests/test_core.py

Covers the branches that touch data or access: config load/save, which
recording files the library exposes (and to whom), retention, the worker
job/copy protocol, and the HTTP layer's password/CSRF checks.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

# Every path the app derives from ~ (config, caches) must land in a scratch
# home - set before importing alisdr.
_HOME = tempfile.mkdtemp(prefix="alisdr-test-")
os.environ["HOME"] = _HOME
os.environ["USERPROFILE"] = _HOME  # Path.home() on Windows

from alisdr import config as config_mod  # noqa: E402
from alisdr.config import AppConfig  # noqa: E402
from alisdr.playback.index import Library  # noqa: E402

NAME = "2026-01-01_10-00-00_{khz}.wav"


def _wav(root: Path, rel: str, size: int = 100) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0" * size)
    return path


class _LibCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(dir=_HOME))
        self.root = self.tmp / "rec"
        self.root.mkdir()
        self.cfg = AppConfig()
        self.cfg.recording.output_dir = str(self.root)
        self.open: set[Path] = set()
        self.lib = Library(self.cfg, lambda: self.open, lambda: {})


class ConfigTest(unittest.TestCase):
    def test_legacy_brand_migration_preserves_data_and_gain(self) -> None:
        from unittest.mock import patch

        from alisdr import config as config_mod

        with tempfile.TemporaryDirectory(dir=_HOME) as directory:
            home = Path(directory)
            old_settings = home / ".config" / "FalconSDR"
            old_index = home / ".local" / "share" / "FalconSDR"
            old_recordings = home / "FalconSDR" / "recordings"
            new_settings = home / ".config" / "AliSDR"
            new_recordings = home / "AliSDR" / "recordings"
            for folder in (old_settings, old_index, old_recordings):
                folder.mkdir(parents=True)
            (old_settings / "config.json").write_text(json.dumps({
                "recording": {"output_dir": str(old_recordings)},
                "device": {"gain_mode": "manual"},
            }), encoding="utf-8")
            (old_settings / "channels.csv").touch()
            (old_index / "transcription_cache.json").touch()
            (old_recordings / "sample.wav").touch()
            with patch.object(Path, "home", return_value=home), \
                 patch.object(config_mod, "CONFIG_DIR", new_settings), \
                 patch.object(config_mod, "CONFIG_PATH", new_settings / "config.json"), \
                 patch.object(config_mod, "DEFAULT_RECORDINGS_DIR", str(new_recordings)):
                for _ in range(2):
                    cfg = AppConfig.load()
                    self.assertEqual(cfg.device.gain_mode, "manual")
                    self.assertEqual(cfg.recording.output_dir, str(new_recordings))
            self.assertTrue((new_settings / "channels.csv").is_file())
            self.assertTrue((old_index.with_name("AliSDR") / "transcription_cache.json").is_file())
            self.assertTrue((new_recordings / "sample.wav").is_file())
            self.assertEqual(AppConfig().device.gain_mode, "auto")

    def test_unknown_keys_are_ignored_and_save_is_atomic(self) -> None:
        config_mod.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        config_mod.CONFIG_PATH.write_text(json.dumps({
            "device": {"driver": "rtlsdr", "from_a_newer_version": 1},
            "recording": {"output_dir": "/x", "mode": "split"},
            "bands": [{"start_hz": 1, "stop_hz": 2, "future_field": True}],
        }))
        cfg = AppConfig.load()
        self.assertEqual((cfg.device.driver, cfg.recording.output_dir, cfg.bands[0].stop_hz), ("rtlsdr", "/x", 2))
        cfg.trigger_level_dbfs = -42.0
        cfg.save()
        self.assertEqual(AppConfig.load().trigger_level_dbfs, -42.0)
        self.assertFalse(list(config_mod.CONFIG_DIR.glob("*.tmp")))

    def test_a_corrupt_config_is_kept_aside_not_overwritten(self) -> None:
        config_mod.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        config_mod.CONFIG_PATH.write_text('{"access_token": "secret", ')
        cfg = AppConfig.load()
        self.assertEqual(cfg.access_token, "")  # defaults for now ...
        cfg.save()
        bad = config_mod.CONFIG_PATH.with_name("config.json.bad")
        self.assertIn("secret", bad.read_text())  # ... but the original is still there
        bad.unlink()

    def test_concurrent_saves_do_not_corrupt_the_file(self) -> None:
        target = Path(tempfile.mkdtemp(dir=_HOME)) / "x.json"
        errors = []
        def hammer(n: int) -> None:
            try:
                for _ in range(200):
                    config_mod.atomic_write_text(target, json.dumps({"v": "x" * (n * 1000)}))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
        threads = [threading.Thread(target=hammer, args=(n,)) for n in (1, 5, 9)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        json.loads(target.read_text())
        self.assertFalse(list(target.parent.glob("*.tmp")))

    @unittest.skipIf(os.name == "nt", "POSIX permissions")
    def test_the_config_holding_the_password_is_private(self) -> None:
        cfg = AppConfig()
        cfg.access_token = "secret"
        cfg.save()
        self.assertEqual(config_mod.CONFIG_PATH.stat().st_mode & 0o077, 0)

    def test_empty_recordings_folder_means_default(self) -> None:
        config_mod.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        config_mod.CONFIG_PATH.write_text(json.dumps({"recording": {"output_dir": "  "}}))
        self.assertEqual(AppConfig.load().recording.output_dir, config_mod.DEFAULT_RECORDINGS_DIR)

    def test_non_ascii_files_load_on_any_locale(self) -> None:
        # Windows' default text encoding is cp1250/cp1252 - every reader must say utf-8.
        from alisdr.playback.transcription_cache import TranscriptionCache
        cache = Path(tempfile.mkdtemp(dir=_HOME)) / "t.json"
        cache.write_text(json.dumps({"k": {"text": "Wieża Okęcie, dzień dobry ‘’"}}, ensure_ascii=False), encoding="utf-8")
        self.assertIn("Okęcie", TranscriptionCache(cache)._data["k"]["text"])
        config_mod.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
        config_mod.CONFIG_PATH.write_text(json.dumps({"bands": [{"label": "Łączność ‘FM’"}]}, ensure_ascii=False), encoding="utf-8")
        self.assertEqual(AppConfig.load().bands[0].label, "Łączność ‘FM’")

    def test_transcription_languages_follow_the_system(self) -> None:
        from unittest import mock
        from alisdr.config import TranscriptionConfig
        for env, want in (("de_DE.UTF-8", ["en", "de"]), ("en_GB.UTF-8", ["en"]), ("Polish_Poland", None)):
            with mock.patch.dict(os.environ, {"LC_ALL": env}):
                langs = TranscriptionConfig().candidate_languages
                if want:
                    self.assertEqual(langs, want)
                else:  # a Windows-style name is never read as "po"
                    self.assertNotIn("po", langs)

    def test_list_dirs(self) -> None:
        from alisdr.web.server import list_dirs
        root = Path(tempfile.mkdtemp(dir=_HOME))
        (root / "b").mkdir()
        (root / "A").mkdir()
        (root / ".hidden").mkdir()
        (root / "file.txt").write_text("x")
        out = list_dirs(str(root / "not" / "yet"))  # opens at the nearest existing parent
        self.assertEqual(Path(out["path"]), root.resolve())
        self.assertEqual([d["name"] for d in out["dirs"]], ["A", "b"])
        self.assertEqual(Path(out["dirs"][0]["path"]), root.resolve() / "A")


class LibraryTest(_LibCase):
    def test_frequency_sort_keeps_each_frequency_in_oldest_first_order(self) -> None:
        older_low = "2026-01-01/2026-01-01_10-00-00_118100.wav"
        newer_low = "2026-01-02/2026-01-02_10-00-00_118100.wav"
        older_high = "2026-01-01/2026-01-01_09-00-00_121500.wav"
        newer_high = "2026-01-03/2026-01-03_10-00-00_121500.wav"
        for name in (newer_high, newer_low, older_high, older_low):
            _wav(self.root, name)
        self.lib.rescan()
        result = self.lib.query(sort="freq")
        self.assertEqual([item["id"] for item in result["items"]],
                         [older_low, newer_low, older_high, newer_high])
        self.assertEqual([item["id"] for item in self.lib.query(sort="freq_desc")["items"]],
                         [older_high, newer_high, older_low, newer_low])
        page = self.lib.query(sort="freq", offset=1, limit=2)
        self.assertEqual([item["id"] for item in page["items"]], [newer_low, older_high])
        one = self.lib.query(sel=["freq:118100"], sort="old")
        self.assertEqual([item["id"] for item in one["items"]], [older_low, newer_low])
        extra_high = "2026-01-04/2026-01-04_10-00-00_121500.wav"
        self.lib.add_file(_wav(self.root, extra_high))
        for group in ("count", "recent"):
            result = self.lib.query(group=group, sort="old")
            self.assertEqual([item["id"] for item in result["items"]],
                             [older_high, newer_high, extra_high, older_low, newer_low])
        result = self.lib.query(group="freq", sort="old", offset=1, limit=3)
        self.assertEqual([item["id"] for item in result["items"]], [newer_low, older_high, newer_high])
        result = self.lib.query(group="freq", sort="new")
        self.assertEqual([item["id"] for item in result["items"]],
                         [newer_low, older_low, extra_high, newer_high, older_high])
        from alisdr.playback.models import QualityMetrics
        for rec in self.lib._recs.values():
            score = 90 if rec.freq_khz == 118100 else 20
            rec.quality = QualityMetrics(0, 0, 0, 0, score, 1)
        result = self.lib.query(group="quality", sort="old")
        self.assertEqual([item["id"] for item in result["items"]],
                         [older_low, newer_low, older_high, newer_high, extra_high])

    def test_rescan_reads_only_folders_whose_listing_changed(self) -> None:
        import os
        from unittest import mock
        a = _wav(self.root, "2026-10-01/2026-10-01_12-00-00_130875.wav")
        _wav(self.root, "2026-10-02/2026-10-02_12-00-00_124625.wav")
        self.lib.rescan()
        self.assertEqual(len(self.lib._recs), 2)
        stat_calls = []
        real_stat = Path.stat
        with mock.patch.object(Path, "stat", lambda p, **kw: (stat_calls.append(p), real_stat(p, **kw))[1]):
            self.lib.rescan()  # nothing changed: folders are stat'ed, not their files
        self.assertEqual(len(self.lib._recs), 2)
        self.assertNotIn(a, stat_calls)
        b = _wav(self.root, "2026-10-02/2026-10-02_13-00-00_124625.wav")  # new file
        a.unlink()  # removed file
        for folder in (a.parent, b.parent):  # same-second changes: make the mtime differ for sure
            st = folder.stat()
            os.utime(folder, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        self.lib.rescan()
        self.assertEqual(sorted(self.lib._recs), ["2026-10-02/2026-10-02_12-00-00_124625.wav",
                                                  "2026-10-02/2026-10-02_13-00-00_124625.wav"])

    def test_item_reports_the_voice_level_in_dbfs(self) -> None:
        from alisdr.playback.models import QualityMetrics
        _wav(self.root, "2026-10-01/2026-10-01_12-00-00_130875.wav")
        self.lib.rescan()
        rel, rec = next(iter(self.lib._recs.items()))
        rec.quality = QualityMetrics(100.0, 3276.8, 30.0, 0.0, 80.0, 5.0)    # signal 0.1 of the 16-bit scale
        self.assertEqual(self.lib.item(rel, rec, {})["level"], -20.0)
        rec.quality = QualityMetrics(0.0, 0.0, 0.0, 0.0, 0.0, 0.0, readable=False)
        self.assertIsNone(self.lib.item(rel, rec, {})["level"])

    def test_folders_at_any_depth_are_listed_and_follow_changes(self) -> None:
        import os
        nested = _wav(self.root, "archive/2026-10/2026-10-03_12-00-00_130875.wav")
        _wav(self.root, "2026-10-04/2026-10-04_12-00-00_124625.wav")
        self.lib.rescan()
        self.assertEqual(sorted(self.lib._recs), ["2026-10-04/2026-10-04_12-00-00_124625.wav",
                                                  "archive/2026-10/2026-10-03_12-00-00_130875.wav"])
        self.lib.rescan()  # unchanged: the nested recording is kept
        self.assertEqual(len(self.lib._recs), 2)
        _wav(self.root, "archive/2026-10/2026-10-03_13-00-00_130875.wav")
        st = nested.parent.stat()
        os.utime(nested.parent, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        self.lib.rescan()
        self.assertEqual(len(self.lib._recs), 3)

    def test_a_folder_with_an_open_recording_is_read_again_next_time(self) -> None:
        c = _wav(self.root, "2026-10-03/2026-10-03_12-00-00_130875.wav")
        self.open = {c}
        self.lib.rescan()
        self.assertEqual(self.lib._recs, {})
        self.open = set()  # closed - but the folder's listing did not change since
        self.lib.rescan()
        self.assertEqual(list(self.lib._recs), ["2026-10-03/2026-10-03_12-00-00_130875.wav"])

    def test_open_files_and_paths_outside_the_library_are_never_exposed(self) -> None:
        _wav(self.root, "2026-01-01/" + NAME.format(khz=121500))
        writing = _wav(self.root, "2026-01-01/" + NAME.format(khz=118000))
        _wav(self.tmp, NAME.format(khz=1))  # outside the root
        self.open = {writing}
        self.lib.rescan()
        self.assertEqual([f["id"] for f in self.lib.files()], ["2026-01-01/" + NAME.format(khz=121500)])
        for bad in ("../" + NAME.format(khz=1), "2026-01-01/" + NAME.format(khz=118000)):
            with self.assertRaises(FileNotFoundError):
                self.lib.path_of(bad)
        for bad in ("../" + NAME.format(khz=1), "2026-01-01/notes.txt", "/etc/x.wav"):
            with self.assertRaises(ValueError):
                self.lib.upload_target(bad)
        self.assertEqual(self.lib.upload_target("a/" + NAME.format(khz=5)), (self.root / "a" / NAME.format(khz=5)).resolve())

    def test_retention_keeps_favorites_and_unmirrored_copies(self) -> None:
        old = ["2020-01-0%d/2020-01-0%d_10-00-00_12150%d.wav" % (i, i, i) for i in range(1, 4)]
        for rel in old:
            _wav(self.root, rel)
        self.lib.rescan()
        self.cfg.recording.retention_days = 30
        self.lib.set_favorite([old[0]], True)
        self.lib.mark_mirrored([old[1]])
        self.cfg.recording.retention_require_mirrored = True
        self.assertEqual(self.lib.retention_victims(), [old[1]])
        self.cfg.recording.retention_require_mirrored = False
        self.assertEqual(sorted(self.lib.retention_victims()), [old[1], old[2]])
        self.assertEqual(self.lib.apply_retention(), 2)
        self.assertTrue((self.root / old[0]).exists())

    def test_short_recordings_never_wait_for_transcription(self) -> None:
        import wave

        self.cfg.transcription.min_duration_sec = 0.6
        short, boundary = [NAME.format(khz=f) for f in (121500, 124000)]
        for rel, frames in ((short, 4799), (boundary, 4800)):
            with wave.open(str(self.root / rel), "wb") as audio:
                audio.setparams((1, 2, 8000, 0, "NONE", ""))
                audio.writeframes(bytes(2 * frames))
        self.lib.rescan()
        self.assertEqual(self.lib.request_transcription([short, boundary], "pl")["checking"], 2)
        self.assertEqual(self.lib.pending_count(), 0)
        self.assertIsNone(self.lib.claim_job("pc"))
        self.lib._analyze_some(5)
        for auto in (False, True):
            self.cfg.transcription.enabled = auto
            self.assertEqual(self.lib.pending_count(), 1)
            rows = {r["id"]: r for r in self.lib.query()["items"]}
            self.assertTrue(rows[short]["too_short"])
            self.assertFalse(rows[short]["queued"])
            self.assertFalse(rows[boundary]["too_short"])
            self.assertEqual(self.lib.request_transcription([short, boundary], "pl")["queued"], [boundary])
            job = self.lib.claim_job("pc")
            self.assertEqual((job["id"], job["language"]), (boundary, "pl"))
            self.assertIsNone(self.lib.claim_job("pc"))
            self.lib.release_job(boundary)
        self.cfg.transcription.min_duration_sec = 0.5
        self.assertEqual(self.lib.pending_count(), 2)

    def test_jobs_are_leased_and_stale_results_rejected(self) -> None:
        self.cfg.transcription.min_duration_sec = 0
        rel = "2026-01-01/" + NAME.format(khz=121500)
        _wav(self.root, rel)
        self.lib.rescan()
        job = self.lib.claim_job("pc")
        self.assertEqual(job["id"], rel)
        self.assertIsNone(self.lib.claim_job("server"))  # leased to "pc"
        result = {"text": "hi", "language": "en", "language_probability": 1.0, "status": "ok",
                  "engine": "x", "transcribed_at": "now"}
        self.assertFalse(self.lib.submit_result(rel, "stale-key", result))
        self.assertTrue(self.lib.submit_result(rel, job["key"], result))
        self.assertEqual(self.lib.get(rel).transcript.text, "hi")

    def test_failed_transcription_waits_for_the_next_session_only(self) -> None:
        self.cfg.transcription.min_duration_sec = 0
        rel = "2026-01-01/" + NAME.format(khz=121500)
        _wav(self.root, rel)
        self.lib.rescan()
        job = self.lib.claim_job("pc")
        error = {"text": "", "language": "", "language_probability": 0.0, "status": "error",
                 "engine": "", "transcribed_at": "now"}
        self.assertTrue(self.lib.submit_result(rel, job["key"], error))
        self.assertIsNone(self.lib.claim_job("pc"))  # not retried in this session
        fresh = Library(self.cfg, lambda: self.open, lambda: {})  # program restarted
        fresh.rescan()
        self.assertEqual(fresh.claim_job("pc")["id"], rel)

    def test_uninstall_deletes_only_the_chosen_models(self) -> None:
        from unittest import mock
        from alisdr.playback import transcription_install as ti
        cache = Path(tempfile.mkdtemp())
        for repo in ("Systran--faster-whisper-large-v3", "jacktol--atc", "someone--other"):
            (cache / f"models--{repo}" / "blobs").mkdir(parents=True)
            (cache / f"models--{repo}" / "blobs" / "x").write_bytes(b"0" * 10)
        lines: list[str] = []
        with mock.patch.dict(os.environ, {"HF_HUB_CACHE": str(cache)}):
            ti.delete_models(["large-v3", "jacktol/atc", "medium.en"], lines.append)
        self.assertEqual(sorted(p.name for p in cache.iterdir()), ["models--someone--other"])
        self.assertTrue(any("not downloaded" in line for line in lines))

    def test_model_load_failure_keeps_the_recording_queued(self) -> None:
        import sys
        import types
        from unittest import mock
        from alisdr.playback import transcription_engine as te
        from alisdr.playback.models import Recording
        fake = types.ModuleType("faster_whisper.audio")
        fake.decode_audio = lambda path: None
        rec = Recording(path=self.root / "x.wav", dt_local=None, dt_utc=None, freq_khz=0)
        with mock.patch.dict(sys.modules, {"faster_whisper": types.ModuleType("faster_whisper"), "faster_whisper.audio": fake}),                 mock.patch.object(te, "_get_models", side_effect=RuntimeError("Unable to open file 'model.bin'")):
            with self.assertRaises(te.ModelUnavailable):
                te.transcribe_recording(rec, AppConfig().transcription)

    def test_import_matches_by_size_and_never_overwrites(self) -> None:
        rel = "2026-01-01/" + NAME.format(khz=121500)
        _wav(self.root, rel, size=100)
        self.lib.rescan()
        tr = {"text": "a", "language": "pl", "language_probability": 1, "status": "ok", "engine": "x", "transcribed_at": "t"}
        self.assertEqual(self.lib.import_metadata([{"id": rel, "size": 99, "transcript": tr}]), 0)
        self.assertEqual(self.lib.import_metadata([{"id": rel, "size": 100, "transcript": tr, "favorite": True}]), 1)
        self.assertEqual(self.lib.import_metadata([{"id": rel, "size": 100, "transcript": {**tr, "text": "b"}}]), 0)
        rec = self.lib.get(rel)
        self.assertEqual((rec.transcript.text, rec.is_favorite), ("a", True))


class GridTest(unittest.TestCase):
    def test_airband_raster_is_exact_and_windows_stay_on_it(self) -> None:
        from alisdr.config import VfoRangeConfig
        from alisdr.scanner_engine import _band_grid, _wide_anchor_windows
        band = VfoRangeConfig(start_hz=121_000_000, stop_hz=136_800_000, step_hz=8333)
        grid = set(_band_grid(band)[0])
        for carrier in (131_400_000, 126_800_000, 126_808_333, 126_816_667):
            self.assertIn(carrier, grid)  # integer 8333 steps drifted to 131.399584
        for window in _wide_anchor_windows([131_400_000], band, 2.4e6):
            self.assertTrue(set(window.freqs) <= grid)


class AirbandChannelTest(unittest.TestCase):
    def test_carrier_to_published_channel_name(self) -> None:
        from alisdr.models import airband_channel
        self.assertEqual(airband_channel(126_800_000, ch833=True), "126.805")
        self.assertEqual(airband_channel(130_875_000), "130.875")  # 25 kHz-grid carrier: 25 kHz name by default
        self.assertEqual(airband_channel(126_808_333), "126.810")
        self.assertEqual(airband_channel(126_817_000), "126.815")  # whole-kHz filename carrier (round(126816.667))
        self.assertEqual(airband_channel(121_500_000), "")         # guard stays 25 kHz
        self.assertEqual(airband_channel(148_750_000), "")         # not airband

    def test_near_duplicate_airband_frequencies_snap_to_one_channel(self) -> None:
        from alisdr.models import snap_airband_hz
        self.assertEqual(snap_airband_hz(130_874_000), 130_875_000)
        self.assertEqual(snap_airband_hz(135_966_000), 135_966_667)
        self.assertEqual(snap_airband_hz(121_501_000), 121_501_000)  # guard untouched
        self.assertEqual(snap_airband_hz(149_162_000), 149_162_000)  # not airband

    def test_ch833_round_trips_through_csv_row(self) -> None:
        from alisdr.models import Channel
        self.assertTrue(Channel.from_row(Channel(126_800_000, ch833=True).to_row()).ch833)
        self.assertFalse(Channel.from_row(["130875000", "x", "AM", "1", "", "0.0"]).ch833)  # old 6-column file


class SquelchTest(unittest.TestCase):
    def test_band_squelch_overrides_global_and_never_exceeds_trigger(self) -> None:
        from types import SimpleNamespace
        from alisdr.config import VfoRangeConfig
        from alisdr.scanner_engine import ScannerEngine
        cfg = AppConfig()
        cfg.squelch_enabled, cfg.squelch_offset_db = False, -6.0
        band = VfoRangeConfig(squelch_enabled=True, squelch_offset_db=4.0)  # positive offset must clamp to 0
        fake = SimpleNamespace(config=cfg, _effective_trigger_dbfs=lambda w: -48.0)
        win = SimpleNamespace(band=band)
        self.assertEqual(ScannerEngine._effective_squelch_dbfs(fake, win), -48.0)
        band.squelch_offset_db = -10.0
        self.assertEqual(ScannerEngine._effective_squelch_dbfs(fake, win), -58.0)
        self.assertIsNone(ScannerEngine._effective_squelch_dbfs(fake, SimpleNamespace(band=VfoRangeConfig())))
        cfg.squelch_enabled = True  # band without its own value follows the global one
        self.assertEqual(ScannerEngine._effective_squelch_dbfs(fake, SimpleNamespace(band=VfoRangeConfig())), -54.0)


class RawReadTest(unittest.TestCase):
    """RtlSdrBackend hands the dongle's bytes over unconverted: converting in the read thread left the
    dongle without an outstanding transfer for ~0.4 ms per block (1.5 % of the samples lost)."""

    def _backend(self, stream):
        import numpy as np
        from types import SimpleNamespace
        from alisdr import sdr_backend as sb
        backend = object.__new__(sb.RtlSdrBackend)
        backend._carry = np.empty(0, dtype=np.uint8)
        backend._io_diag = SimpleNamespace(record_read=lambda *a: None)
        backend._async, backend._sync_reads, backend._stream_thread = False, 0, None
        pos = [0]

        def read_bytes(n):
            out = stream[pos[0]:pos[0] + n]
            pos[0] += n
            return out
        backend.device = SimpleNamespace(read_bytes=read_bytes)
        return backend

    def test_read_equals_convert_of_read_raw_and_carry_keeps_every_byte(self) -> None:
        import numpy as np
        rng = np.random.default_rng(0)
        stream = rng.integers(0, 256, size=4 * 1000 * 2 + 4096, dtype=np.uint8)
        a, b = self._backend(stream), self._backend(stream)
        for _ in range(4):  # 1000 samples = 2000 bytes: not a multiple of the 512-byte read granule
            raw = a.read_raw(1000)
            self.assertEqual((raw.dtype, raw.size), (np.uint8, 2000))
            np.testing.assert_array_equal(a.to_iq(raw), b.read(1000))
        np.testing.assert_array_equal(  # no byte lost or repeated across blocks
            np.concatenate([self._backend(stream).read_raw(1000) for _ in range(1)]), stream[:2000])

    def test_acquisition_thread_converts_on_the_consumer_side(self) -> None:
        import numpy as np
        from alisdr.sdr_backend import AcquisitionThread
        calls = {"raw": 0, "iq": 0}

        class Fake:
            sample_rate, label, gain_range_db = 2_400_000.0, "fake", (0.0, 50.0)

            def read_raw(self, n):
                calls["raw"] += 1
                time.sleep(0.002)
                return np.full(2 * n, 200, dtype=np.uint8)

            def to_iq(self, raw):
                calls["iq"] += 1
                return raw.astype(np.float32).view(np.complex64)

            def read(self, n):
                raise AssertionError("the read loop must not use the converting read()")

            def close(self):
                pass

        thread = AcquisitionThread(Fake(), 100)
        try:
            iq = thread.read(100)
            self.assertEqual((iq.dtype, iq.size), (np.complex64, 100))
            time.sleep(0.05)
            self.assertGreater(calls["raw"], calls["iq"])  # read ahead of what was consumed, converted lazily
        finally:
            thread.close()


class _FakeRtlTcp:
    """A tiny rtl_tcp server: greeting, a paced stream of one repeated byte (7, switched to 9 by a frequency command)
    and a record of every command it received."""

    def __init__(self, tuner: int = 6, greeting: bytes | None = None, stream: bool = True, retune_delay: float = 0.0):
        import socket
        self.commands: list[tuple[int, int]] = []
        self.value = 7
        self._retune_delay, self._flip_at = retune_delay, None
        self._tuner, self._greeting, self._stream = tuner, greeting, stream
        self._stop = threading.Event()
        self._srv = socket.create_server(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        import struct
        try:
            conn, _ = self._srv.accept()
        except OSError:
            return
        with conn:
            conn.settimeout(0.002)
            if self._greeting is not None:
                conn.sendall(self._greeting)
            elif self._stream is not None:
                conn.sendall(b"RTL0" + struct.pack(">II", self._tuner, 29))
            buf = b""
            while not self._stop.is_set():
                try:
                    data = conn.recv(64)
                    if not data:
                        return
                    buf += data
                    while len(buf) >= 5:
                        cmd, val = struct.unpack(">BI", buf[:5])
                        buf = buf[5:]
                        self.commands.append((cmd, val))
                        if cmd == 0x01:  # a retune takes a moment on the real server: the old frequency keeps coming
                            self._flip_at = time.monotonic() + self._retune_delay
                except OSError:  # nothing to read just now
                    pass
                if self._flip_at is not None and time.monotonic() >= self._flip_at:
                    self.value = 9
                if self._stream:
                    try:
                        conn.sendall(bytes([self.value]) * 1000)
                    except OSError:
                        return
                    time.sleep(0.001)

    def close(self) -> None:
        self._stop.set()
        self._srv.close()
        time.sleep(0.1)  # lets the serving thread close its connection


class RtlTcpTest(unittest.TestCase):
    """RtlTcpBackend against a fake rtl_tcp server (gotcha 56)."""

    def _backend(self, server, **kw):
        from alisdr import sdr_backend as sb
        args = dict(device_args=f"host=127.0.0.1,port={server.port}", sample_rate=1_000_000.0, gain_mode="manual", gain_db=30.0)
        args.update(kw)
        return sb.RtlTcpBackend(**args)

    def test_args(self) -> None:
        from alisdr.sdr_backend import parse_rtl_tcp_args
        self.assertEqual(parse_rtl_tcp_args("host=192.168.1.5,port=4321"), ("192.168.1.5", 4321))
        self.assertEqual(parse_rtl_tcp_args("host=pi.local"), ("pi.local", 1234))
        for bad in ("", "port=1234", "host=x,port=0", "host=x,port=99999", "host=x,port=abc"):
            with self.assertRaises(RuntimeError, msg=bad):
                parse_rtl_tcp_args(bad)

    def test_open_sends_rate_and_nearest_gain_and_no_bias_unless_asked(self) -> None:
        import struct
        server = _FakeRtlTcp()
        backend = self._backend(server)
        try:
            backend.read_raw(100)
            time.sleep(0.1)
            self.assertEqual(server.commands, [(0x02, 1_000_000), (0x03, 1), (0x04, 297)])  # 30 dB -> the V4's 29.7 dB step
            self.assertEqual(backend.gain_range_db, (0.0, 49.6))
            backend.set_gain("auto", 0)
            backend.set_gain("manual", 49.0)
            time.sleep(0.1)
            self.assertEqual(server.commands[3:], [(0x03, 0), (0x03, 1), (0x04, 496)])
            self.assertFalse(any(c == 0x0E for c, _ in server.commands))      # the server's own bias-tee is left alone
        finally:
            backend.close()
            server.close()

    def test_bias_tee_on_last_and_off_on_close(self) -> None:
        # Only test commands here. Undrained simulated IQ can turn a Windows
        # socket close into a reset and hide the last command from the fake.
        server = _FakeRtlTcp(stream=False)
        backend = self._backend(server, bias_tee=True)
        try:
            time.sleep(0.1)
            self.assertEqual(server.commands[-1], (0x0E, 1))
        finally:
            backend.close()
        time.sleep(0.2)
        self.assertEqual(server.commands[-1], (0x0E, 0))
        server.close()

    def test_a_rate_the_dongle_cannot_do_is_refused_before_connecting(self) -> None:
        from alisdr import sdr_backend as sb
        for rate in (500_000.0, 3_600_000.0, 61_440_000.0):
            with self.assertRaises(RuntimeError, msg=rate):
                sb.RtlTcpBackend("host=127.0.0.1,port=9", rate, "manual", 30.0)  # nothing listens: it must not even try

    def test_bias_tee_is_asserted_again_after_a_retune_only_when_on(self) -> None:
        server = _FakeRtlTcp()
        backend = self._backend(server, bias_tee=True)
        try:
            backend.set_frequency(98_100_000)
            time.sleep(0.2)
            self.assertEqual(server.commands[-2:], [(0x01, 98_100_000), (0x0E, 1)])
        finally:
            backend.close()
            server.close()
        off = _FakeRtlTcp()
        backend = self._backend(off)
        try:
            backend.set_frequency(98_100_000)
            time.sleep(0.2)
            self.assertFalse(any(c == 0x0E for c, _ in off.commands))
        finally:
            backend.close()
            off.close()

    def test_reads_exact_blocks_and_converts_like_the_local_backend(self) -> None:
        import numpy as np
        from alisdr import sdr_backend as sb
        server = _FakeRtlTcp()
        backend = self._backend(server)
        try:
            raw = backend.read_raw(3000)
            self.assertEqual((raw.dtype, raw.size), (np.uint8, 6000))
            iq = backend.read(500)
            self.assertEqual((iq.dtype, iq.size), (np.complex64, 500))
            self.assertAlmostEqual(float(iq[0].real), (7 - 127.4) / 128.0, places=5)
            self.assertEqual(iq.tolist(), sb.RtlSdrBackend.to_iq(np.full(1000, 7, np.uint8)).tolist())
        finally:
            backend.close()
            server.close()

    def test_retune_drops_what_belongs_to_the_old_frequency(self) -> None:
        import numpy as np
        from unittest import mock
        from alisdr import sdr_backend as sb
        for stale, expect_all_new in ((0.4, True), (0.0, False)):  # the server needs 0.15 s to retune
            server = _FakeRtlTcp(retune_delay=0.15)
            backend = self._backend(server)
            try:
                backend.read_raw(1000)
                with mock.patch.object(sb, "_RTLTCP_STALE_S", stale):
                    backend.set_frequency(98_100_000)
                after = backend.read_raw(2000)
                self.assertIn((0x01, 98_100_000), server.commands)
                if expect_all_new:
                    self.assertTrue((after == 9).all(), np.unique(after))
                else:
                    self.assertTrue((after == 7).any(), "without the drop, old-frequency IQ comes through")
            finally:
                backend.close()
                server.close()

    def test_connection_problems_are_clear(self) -> None:
        from alisdr import sdr_backend as sb
        import socket
        gone = socket.create_server(("127.0.0.1", 0))
        port = gone.getsockname()[1]
        gone.close()
        from alisdr.i18n import tr  # the texts follow the language the other tests left set
        with self.assertRaises(RuntimeError) as ctx:
            sb.RtlTcpBackend(f"host=127.0.0.1,port={port}", 1_000_000.0, "manual", 30.0)
        self.assertTrue(str(ctx.exception).startswith(tr("Can't connect to rtl_tcp at {addr} ({error}).").split("{addr}")[0]))
        wrong = _FakeRtlTcp(greeting=b"SPYV" + bytes(8))
        with self.assertRaises(RuntimeError) as ctx:
            self._backend(wrong)
        self.assertEqual(str(ctx.exception), tr("{addr} is not an rtl_tcp server (wrong greeting).").format(addr=f"127.0.0.1:{wrong.port}"))
        wrong.close()

    def test_a_busy_server_that_never_greets_times_out(self) -> None:
        from unittest import mock
        from alisdr import sdr_backend as sb
        silent = _FakeRtlTcp(stream=None)  # accepts, says nothing (another client holds the real one)
        with mock.patch.object(sb, "_RTLTCP_CONNECT_S", 0.3):
            with self.assertRaises(RuntimeError) as ctx:
                self._backend(silent)
            from alisdr.i18n import tr
            self.assertEqual(str(ctx.exception), tr("rtl_tcp at {addr} didn't answer - it serves one program at a time; is another one connected?")
                             .format(addr=f"127.0.0.1:{silent.port}"))
        silent.close()

    def test_a_stream_that_stops_raises_and_works_under_the_acquisition_thread(self) -> None:
        import numpy as np
        from alisdr import sdr_backend as sb
        server = _FakeRtlTcp()
        backend = self._backend(server)
        thread = sb.AcquisitionThread(backend, 300, max_queued=8)
        try:
            iq = thread.read(300)
            self.assertEqual((iq.dtype, iq.size), (np.complex64, 300))
            server._stream = False                                    # the server goes quiet
            backend._sock.settimeout(0.2)
            with self.assertRaises(RuntimeError):
                for _ in range(200):
                    thread.read(300, timeout=1.0)
        finally:
            thread.close()
            server.close()


class AsyncStreamTest(unittest.TestCase):
    """RtlSdrBackend keeps USB transfers queued once the scanner stays on a frequency."""

    def _backend(self, lib, async_read=True):
        import sys
        import threading
        from collections import deque
        from types import ModuleType, SimpleNamespace
        import numpy as np
        from alisdr import sdr_backend as sb
        backend = object.__new__(sb.RtlSdrBackend)
        backend._carry = np.empty(0, dtype=np.uint8)
        backend._io_diag = SimpleNamespace(record_read=lambda *a: None)
        backend._async, backend._sync_reads, backend._stream_thread = async_read, 0, None
        backend._stream_cb, backend._stream_cond, backend._stream_chunks = None, threading.Condition(), deque()
        backend._stream_error, backend._stream_stopping = None, False
        backend.sample_rate, backend.bias_tee = 2_400_000.0, False
        backend._stream_stats = sb._StreamStats(2_400_000.0)
        backend.device = SimpleNamespace(dev_p=1, read_bytes=lambda n: np.full(n, 5, dtype=np.uint8),
                                         set_bias_tee=lambda on: None, set_gain=lambda g: None)
        fake = ModuleType("rtlsdr.librtlsdr")
        fake.librtlsdr = lib
        import ctypes
        fake.rtlsdr_read_async_cb_t = ctypes.CFUNCTYPE(None, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_int, ctypes.py_object)
        return backend, {"rtlsdr": ModuleType("rtlsdr"), "rtlsdr.librtlsdr": fake}

    def _lib(self, result=0, fail_after_data=False, ignore_cancel=False):
        import ctypes
        import threading

        class Lib:
            def __init__(self):
                self.cancelled, self.release = threading.Event(), threading.Event()
                self.started, self.resets, self.lengths = 0, 0, []

            def rtlsdr_reset_buffer(self, dev):
                self.resets += 1

            def rtlsdr_read_async(self, dev, cb, ctx, num, length):
                self.started += 1
                self.lengths.append(length)
                if result < 0:
                    return result
                buf = (ctypes.c_ubyte * length).from_buffer_copy(bytes([7]) * length)
                if fail_after_data:
                    cb(ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)), length, ctx)
                    return -5
                stop = self.release if ignore_cancel else self.cancelled
                while not stop.is_set():
                    cb(ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)), length, ctx)
                    time.sleep(0.002)
                self.cancelled.clear()
                return 0

            def rtlsdr_cancel_async(self, dev):
                self.cancelled.set()
                return 0
        return Lib()

    def test_stream_starts_after_a_few_reads_and_stops_at_a_retune(self) -> None:
        import sys
        from unittest import mock
        lib = self._lib()
        backend, modules = self._backend(lib)
        with mock.patch.dict(sys.modules, modules):
            for _ in range(8):
                raw = backend.read_raw(1000)
                self.assertEqual((raw.size, int(raw[0])), (2000, 5))   # blocking reads while hopping
            self.assertEqual(lib.started, 0)
            raw = backend.read_raw(1000)                                # the 9th: the stream takes over
            self.assertEqual((raw.size, int(raw[0]), int(raw[-1])), (2000, 5, 7))  # carry of the blocking reads, then the stream
            self.assertEqual((lib.started, lib.resets), (1, 1))
            self.assertEqual(backend.read_raw(1000).size, 2000)
            backend.set_frequency(131_900_000)                          # retune: stream off, old data gone
            self.assertIsNone(backend._stream_thread)
            self.assertEqual(len(backend._stream_chunks), 0)
            self.assertEqual(int(backend.read_raw(1000)[0]), 5)         # hopping again: blocking reads

    def _crashing(self, **where):
        """A librtlsdr whose calls raise what ctypes raises for an access violation (issue #14)."""
        lib = self._lib()
        for name in where:
            def boom(*a, _n=name):
                raise OSError("exception: access violation writing 0x0000000000000024")
            setattr(lib, name, boom)
        return lib

    def test_a_crash_while_stopping_the_stream_is_a_stream_fault_and_close_skips_the_stream(self) -> None:
        import sys
        from types import SimpleNamespace
        from unittest import mock
        from alisdr.sdr_backend import StreamFault
        lib = self._crashing(rtlsdr_cancel_async=1)
        backend, modules = self._backend(lib)
        closed = []
        backend.device.close = lambda: closed.append(1)
        with mock.patch.dict(sys.modules, modules):
            for _ in range(9):
                backend.read_raw(1000)               # the stream is running
            with self.assertRaises(StreamFault):
                backend.set_frequency(131_900_000)
            backend.close()                          # must not ask the broken library to stop the stream again
        self.assertEqual(closed, [1])                # but the device is released, so the reopen finds it free

    def test_a_crash_inside_the_stream_thread_reaches_the_reader(self) -> None:
        import sys
        from unittest import mock
        from alisdr.sdr_backend import StreamFault
        lib = self._crashing(rtlsdr_read_async=1)
        backend, modules = self._backend(lib)
        with mock.patch.dict(sys.modules, modules):
            for _ in range(8):
                backend.read_raw(1000)
            with self.assertRaises(StreamFault):
                backend.read_raw(1000)

    def test_a_crash_while_starting_the_stream_is_a_stream_fault(self) -> None:
        import sys
        from unittest import mock
        from alisdr.sdr_backend import StreamFault
        backend, modules = self._backend(self._crashing(rtlsdr_reset_buffer=1))
        with mock.patch.dict(sys.modules, modules):
            for _ in range(8):
                backend.read_raw(1000)
            with self.assertRaises(StreamFault):
                backend.read_raw(1000)

    def test_without_the_stream_a_native_error_stays_what_it_was(self) -> None:
        """Only a receiver that was streaming gets the switch-off-and-reopen treatment."""
        from alisdr.sdr_backend import StreamFault
        backend, _ = self._backend(self._lib(), async_read=False)

        def boom(_hz):
            raise OSError("usb error")
        backend._stop_stream = lambda: boom(0)
        with self.assertRaises(OSError) as ctx:
            backend.set_frequency(131_900_000)
        self.assertNotIsInstance(ctx.exception, StreamFault)

    def test_a_marker_left_by_an_earlier_run_is_stale_and_ours_is_not(self) -> None:
        from unittest import mock
        from alisdr import sdr_backend as sb
        marker = Path(tempfile.mkdtemp(dir=_HOME)) / "rtlsdr_stream.active"
        with mock.patch.object(sb, "_STREAM_MARKER", marker):
            self.assertFalse(sb._stream_marker_stale())      # nothing there
            sb._stream_marker_set()
            self.assertFalse(sb._stream_marker_stale())      # written by this process
            marker.write_text("1", encoding="utf-8")         # another (dead) run's
            self.assertTrue(sb._stream_marker_stale())
            sb._stream_marker_clear()
            self.assertFalse(marker.exists())

    def test_the_engine_switches_the_stream_off_and_reconnects_without_reconnecting_state(self) -> None:
        from alisdr.models import ScannerState
        from alisdr.scanner_engine import ScannerEngine
        from alisdr.sdr_backend import StreamFault
        cfg = AppConfig()
        cfg.debug_mode, cfg.device.driver = True, "simulated"
        engine = ScannerEngine(cfg, [], [])
        states, logs, saved = [], [], []
        engine.signals.state_changed.connect(states.append)
        engine.signals.log.connect(logs.append)
        engine.signals.async_read_disabled.connect(lambda: saved.append(cfg.device.async_read))
        calls = []
        real_loop = engine._main_loop

        def loop():
            calls.append(1)
            if len(calls) == 1:
                raise StreamFault("exception: access violation writing 0x0000000000000024")
            engine._stop_evt.set()
            return real_loop()
        engine._main_loop = loop
        engine.start()
        engine.join(30)
        self.assertFalse(engine.is_alive())
        self.assertEqual(len(calls), 2)                              # reconnected and carried on
        self.assertFalse(cfg.device.async_read)
        self.assertEqual(saved, [False])                             # the Controller was told to save it
        self.assertTrue(any("0x0000000000000024" in m for m in logs), logs)   # the language of the catalog varies between tests
        self.assertNotIn(ScannerState.RECONNECTING.value, [str(x) for x in states])

    def test_stream_off_when_disabled(self) -> None:
        import sys
        from unittest import mock
        lib = self._lib()
        backend, modules = self._backend(lib, async_read=False)
        with mock.patch.dict(sys.modules, modules):
            for _ in range(12):
                backend.read_raw(1000)
            self.assertEqual(lib.started, 0)

    def test_a_stream_that_cannot_start_falls_back_to_blocking_reads(self) -> None:
        import sys
        from unittest import mock
        lib = self._lib(result=-5)
        backend, modules = self._backend(lib)
        with mock.patch.dict(sys.modules, modules):
            for _ in range(8):
                backend.read_raw(1000)
            raw = backend.read_raw(1000)   # the stream fails at once: this read must still succeed
            self.assertEqual((raw.size, int(raw[-1])), (2000, 5))
            for _ in range(20):
                self.assertEqual(int(backend.read_raw(1000)[-1]), 5)
            self.assertEqual((lib.started, backend._async), (1, False))   # and it is not tried again

    def test_a_stream_that_dies_after_delivering_is_an_error(self) -> None:
        import sys
        from unittest import mock
        lib = self._lib(fail_after_data=True)   # one buffer, then the device is gone
        backend, modules = self._backend(lib)
        with mock.patch.dict(sys.modules, modules):
            for _ in range(8):
                backend.read_raw(1000)
            backend.read_raw(1000)
            with self.assertRaises(RuntimeError):
                for _ in range(200):
                    backend.read_raw(1000)

    def test_buffer_size_follows_the_sample_rate(self) -> None:
        import sys
        from unittest import mock
        for rate, expected in ((2_400_000.0, 65536), (250_000.0, 6656)):
            lib = self._lib()
            backend, modules = self._backend(lib)
            backend.sample_rate = rate
            with mock.patch.dict(sys.modules, modules):
                for _ in range(9):
                    backend.read_raw(1000)
                backend._stop_stream()
            self.assertEqual(lib.lengths, [expected])
            self.assertEqual(expected % 512, 0)

    def test_close_does_not_free_the_device_under_a_stuck_stream(self) -> None:
        import sys
        from types import SimpleNamespace
        from unittest import mock
        from alisdr import sdr_backend as sb
        lib = self._lib(ignore_cancel=True)
        backend, modules = self._backend(lib)
        closed = []
        backend.device.close = lambda: closed.append(True)
        with mock.patch.dict(sys.modules, modules), mock.patch.object(sb, "_STREAM_STOP_TIMEOUT_S", 0.2):
            for _ in range(9):
                backend.read_raw(1000)
            backend.close()
            self.assertEqual(closed, [])   # the stream thread still runs: the handle stays
            lib.release.set()
            time.sleep(0.05)
            backend2, _ = self._backend(self._lib())
            backend2.device.close = lambda: closed.append(True)
            backend2.close()
            self.assertEqual(closed, [True])   # no stream: closed as usual

    def test_stats_tell_a_loss_from_a_late_callback(self) -> None:
        from alisdr.sdr_backend import _StreamStats
        step = 65536 / 2 / 2_400_000.0   # one 64 KiB transfer
        ok, late, lossy = _StreamStats(2_400_000.0), _StreamStats(2_400_000.0), _StreamStats(2_400_000.0)
        t = 0.0
        for k in range(1000):            # ~13.6 s
            t += step
            ok.add(t, 65536)
            late.add(t + (0.15 if 400 < k < 410 else 0.0), 65536)   # a stalled process, data waited
            lossy.add(t + (k - 200) * step * 0.1 if k > 200 else t, 65536)  # from k=200 on: 10 % of the time lost
        self.assertLess(ok.lost_s, 0.005)
        self.assertLess(late.lost_s, 0.02)
        self.assertGreater(lossy.lost_s, 0.8)


class FixedLanguageTest(unittest.TestCase):
    def _run(self, fixed: str, speech_s: float = 2.0):
        import sys
        from types import ModuleType, SimpleNamespace
        from unittest import mock
        from alisdr.config import TranscriptionConfig
        from alisdr.playback import transcription_engine as te
        seen: dict = {"detect": 0, "language": None}

        def transcribe(audio, **kw):
            seen["language"] = kw.get("language")
            return [], SimpleNamespace(duration_after_vad=0.0)

        def detect(**kw):
            seen["detect"] += 1
            return "pl", 0.9, [("pl", 0.9)]
        model = SimpleNamespace(transcribe=transcribe, detect_language=detect)
        audio_mod = ModuleType("faster_whisper.audio")
        audio_mod.decode_audio = lambda path: "audio"
        with mock.patch.dict(sys.modules, {"faster_whisper": ModuleType("faster_whisper"), "faster_whisper.audio": audio_mod}), \
                mock.patch.object(te, "_get_models", lambda config: (model, None)), \
                mock.patch.object(te, "_speech_seconds", lambda audio: speech_s):
            te.transcribe_recording(SimpleNamespace(path="x.wav", duration_sec=5.0), TranscriptionConfig(fixed_language=fixed))
        return seen

    def test_empty_means_detect_as_before(self) -> None:
        self.assertEqual(self._run(""), {"detect": 1, "language": "pl"})

    def test_a_fixed_language_skips_detection(self) -> None:
        self.assertEqual(self._run(" PL "), {"detect": 0, "language": "pl"})

    def test_a_language_change_does_not_reload_the_models(self) -> None:
        from alisdr.config import TranscriptionConfig
        from alisdr.playback import transcription_engine as te
        base = TranscriptionConfig()
        self.assertEqual(te._model_key(base), te._model_key(TranscriptionConfig(fixed_language="pl", min_duration_sec=2.0)))
        self.assertNotEqual(te._model_key(base), te._model_key(TranscriptionConfig(generic_model="small")))


class NoSpeechPreCheckTest(unittest.TestCase):
    def _run(self, speech_s):
        import sys
        from types import ModuleType, SimpleNamespace
        from unittest import mock
        from alisdr.config import TranscriptionConfig
        from alisdr.playback import transcription_engine as te
        calls: list[str] = []

        def transcribe(audio, **kw):
            calls.append("transcribe")
            return [], SimpleNamespace(duration_after_vad=0.0)

        model = SimpleNamespace(
            transcribe=transcribe,
            detect_language=lambda **kw: calls.append("detect") or ("en", 0.9, [("en", 0.9)]),
        )
        audio_mod = ModuleType("faster_whisper.audio")
        audio_mod.decode_audio = lambda path: "audio"

        def speech(_audio):
            if isinstance(speech_s, Exception):
                raise speech_s
            return speech_s
        with mock.patch.dict(sys.modules, {"faster_whisper": ModuleType("faster_whisper"), "faster_whisper.audio": audio_mod}), \
                mock.patch.object(te, "_get_models", lambda config: (model, None)), \
                mock.patch.object(te, "_speech_seconds", speech):
            result = te.transcribe_recording(SimpleNamespace(path="x.wav", duration_sec=5.0), TranscriptionConfig())
        return result, calls

    def test_a_clip_without_speech_never_reaches_the_encoder(self) -> None:
        result, calls = self._run(0.1)
        self.assertEqual((result.status, calls), ("no_speech", []))

    def test_a_clip_with_speech_is_detected_and_transcribed(self) -> None:
        _result, calls = self._run(2.0)
        self.assertEqual(calls, ["detect", "transcribe"])

    def test_when_the_vad_itself_fails_the_normal_path_decides(self) -> None:
        _result, calls = self._run(RuntimeError("onnx"))
        self.assertEqual(calls, ["detect", "transcribe"])


class SingleModelTranscriptionTest(unittest.TestCase):
    """New installs use one model (large-v3) for every language; an English model is optional."""

    def _run(self, english_model: str, language: str) -> list[str]:
        import sys
        from types import ModuleType, SimpleNamespace
        from unittest import mock
        from alisdr.config import TranscriptionConfig
        from alisdr.playback import transcription_engine as te
        used: list[str] = []

        def fake_load(model_id, config):
            def transcribe(audio, **kw):
                used.append(model_id)
                return [], SimpleNamespace(duration_after_vad=1.0)
            return SimpleNamespace(transcribe=transcribe)

        audio_mod = ModuleType("faster_whisper.audio")
        audio_mod.decode_audio = lambda path: "audio"
        te.unload_models()
        try:
            with mock.patch.dict(sys.modules, {"faster_whisper": ModuleType("faster_whisper"), "faster_whisper.audio": audio_mod}), \
                    mock.patch.object(te, "_load_model", fake_load) as load:
                config = TranscriptionConfig(english_atc_model=english_model)
                te.transcribe_recording(SimpleNamespace(path="x.wav", duration_sec=5.0), config, forced_language=language)
                te._get_models(config)
        finally:
            te.unload_models()
        return used

    def test_default_is_one_model(self) -> None:
        from alisdr.config import TranscriptionConfig
        self.assertEqual(TranscriptionConfig().english_atc_model, "")
        self.assertEqual(self._run("", "en"), ["large-v3"])
        self.assertEqual(self._run("", "pl"), ["large-v3"])

    def test_english_model_only_gets_english(self) -> None:
        self.assertEqual(self._run("atc-model", "en"), ["atc-model"])
        self.assertEqual(self._run("atc-model", "pl"), ["large-v3"])


class StaticJsTest(unittest.TestCase):
    def test_no_code_hidden_after_a_line_comment(self) -> None:
        """`stmt; // note io.disconnect(); clearInterval(t);` is valid JS and silently drops the rest
        (once left the Recordings page polling the server forever, ~3 requests/s after a few visits)."""
        import re
        root = Path(__file__).resolve().parent.parent / "alisdr" / "web" / "static"
        bad = []
        for path in root.rglob("*.js"):
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                code = line.split("//", 1)
                if len(code) == 2 and "://" not in line and re.search(r"\w+\([^)]*\);\s+\w[\w.]*\(.*\);\s*$", code[1]):
                    bad.append(f"{path.name}:{number}")
        self.assertEqual(bad, [])


class IqUncoveredTimeTest(unittest.TestCase):
    """The acquisition thread counts wall time that no IQ covers: reads are synchronous, so the
    time between two reads is time the dongle drops samples (found while hunting audible gaps)."""

    def test_ignores_reads_while_the_backend_streams(self) -> None:
        import numpy as np
        from alisdr.sdr_backend import AcquisitionThread

        class Fake:
            sample_rate, label, gain_range_db, streaming = 100_000.0, "fake", (0.0, 50.0), True

            def read(self, n):
                time.sleep(0.030)  # a slow cycle that would count as lost time if it were not a stream
                return np.zeros(n, dtype=np.complex64)

            def close(self):
                pass

        thread = AcquisitionThread(Fake(), 1000, debug=False)
        try:
            for _ in range(10):
                thread.read(1000)
            self.assertEqual((thread._iq_lost_s, thread._iq_streamed_s), (0.0, 0.0))
        finally:
            thread.close()

    def test_counts_a_slow_cycle_but_not_a_retune(self) -> None:
        import numpy as np
        from alisdr.sdr_backend import AcquisitionThread
        calls, settle = [0], [False]

        class Fake:
            sample_rate, label, gain_range_db = 100_000.0, "fake", (0.0, 50.0)  # 1000 samples = 10 ms

            def read(self, n):
                calls[0] += 1
                slow = calls[0] == 8 or settle[0]  # one hiccup, and the slow 1st read after the retune
                settle[0] = False
                time.sleep(0.010 + (0.080 if slow else 0.0))
                return np.zeros(n, dtype=np.complex64)

            def set_frequency(self, hz):
                time.sleep(0.150)  # a retune stalls the dongle on purpose
                settle[0] = True

            def close(self):
                pass

        thread = AcquisitionThread(Fake(), 1000, debug=False)
        try:
            for _ in range(14):
                thread.read(1000)
            thread.set_frequency(131_900_000)
            for _ in range(12):
                thread.read(1000)
            self.assertGreaterEqual(thread._iq_lost_s, 0.07)   # the hiccup...
            self.assertLess(thread._iq_lost_s, 0.15)           # ...but neither the retune nor its slow first read
        finally:
            thread.close()


class DumpsChunkedTest(unittest.TestCase):
    def test_same_json_as_dumps_for_the_caches(self) -> None:
        from alisdr.config import dumps_chunked
        data = {"a|1|2": {"text": "zażółć gęślą", "n": 1.5, "ok": True, "x": None}, "b": {}, 'q"uote': {"t": "\n"}}
        for kwargs in ({}, {"ensure_ascii": False}):
            self.assertEqual(json.loads(dumps_chunked(data, **kwargs)), data)
        self.assertEqual(dumps_chunked({}), "{}")


class AudioAnalysisStreamingTest(unittest.TestCase):
    """A recording can last hours; analysis reads it block by block (an 850 MB one was loaded
    whole, took ~8 GB and got the server OOM-killed on every start)."""

    def _wav(self, frames: int, channels: int = 1) -> Path:
        import wave
        import numpy as np
        rng = np.random.default_rng(3)
        x = (rng.normal(0, 2000, frames * channels) * np.repeat(1 + (np.arange(frames) // 3000 % 5), channels)).clip(-32768, 32767)
        x[5000:5400] = 32767  # some clipping
        path = Path(tempfile.mkdtemp()) / "t.wav"
        with wave.open(str(path), "wb") as w:
            w.setnchannels(channels); w.setsampwidth(2); w.setframerate(12500)
            w.writeframes(x.astype("<i2").tobytes())
        return path

    def test_block_size_does_not_change_the_result(self) -> None:
        from unittest import mock
        from alisdr.playback import audio_analysis as aa
        for channels in (1, 2):
            path = self._wav(70_001, channels)
            whole = (aa.analyze_wav(path), aa.compute_waveform_peaks(path, 400))
            with mock.patch.object(aa, "BLOCK_FRAMES", 1300), mock.patch.object(aa, "PEAK_RESOLUTION", 70_001):
                blocks = (aa.analyze_wav(path), aa.compute_waveform_peaks(path, 400))
            self.assertEqual(whole[0], blocks[0])
            self.assertEqual(whole[1].tolist(), blocks[1].tolist())
            self.assertGreater(whole[0].clipping_ratio, 0)
            self.assertAlmostEqual(whole[0].duration_sec, 70_001 / 12500)

    def test_mp3_is_decoded_to_a_temp_file_that_is_removed(self) -> None:
        from alisdr.audio_transcode import ffmpeg_exe, transcode_to_mp3
        from alisdr.playback import audio_analysis as aa
        from alisdr.playback.config import APP_DATA_DIR
        if ffmpeg_exe() is None:
            self.skipTest("no ffmpeg")
        mp3 = transcode_to_mp3(self._wav(25_000))
        self.assertIsNotNone(mp3)
        quality, peaks = aa.analyze_wav(mp3), aa.compute_waveform_peaks(mp3, 400)
        self.assertTrue(quality.readable)
        self.assertAlmostEqual(quality.duration_sec, 2.0, delta=0.15)
        self.assertEqual(peaks.size, 400)
        self.assertEqual(list(APP_DATA_DIR.glob("decode-*.wav")), [])  # nothing left behind
        broken = Path(tempfile.mkdtemp()) / "x.mp3"
        broken.write_bytes(b"not an mp3")
        self.assertFalse(aa.analyze_wav(broken).readable)
        self.assertEqual(list(APP_DATA_DIR.glob("decode-*.wav")), [])  # nor after a failed decode

    def test_only_one_block_is_in_memory(self) -> None:
        from unittest import mock
        from alisdr.playback import audio_analysis as aa
        path = self._wav(70_001)
        with mock.patch.object(aa, "BLOCK_FRAMES", 1300):
            sizes = [len(block) for block, *_ in aa._stream_samples(path, aa.WINDOW_SEC)]
        self.assertLessEqual(max(sizes), 1300)
        self.assertEqual(sum(sizes), 70_001)


class SoftwareAgcTest(unittest.TestCase):
    """Fake clock, one peak per 30 ms tick like the scan loop."""

    def _run(self, peaks_db, seconds, gain=40.0):
        from unittest import mock
        from alisdr.agc import SoftwareAgc
        clock = [1000.0]
        with mock.patch("alisdr.agc.time.monotonic", lambda: clock[0]):
            agc, steps = SoftwareAgc(gain), []
            for i in range(int(seconds / 0.03)):
                clock[0] += 0.03
                new = agc.step(10 ** (peaks_db(i, agc.gain_db) / 20.0), (0.0, 49.6))
                if new is not None:
                    steps.append(round(clock[0] - 1000.0, 2))
        return steps, agc

    def test_noisy_but_steady_level_does_not_step(self) -> None:
        # Target -6 dBFS; single-chunk peaks swing between -1 and -11 dBFS around it.
        steps, _ = self._run(lambda i, g: -6.0 + (5.0 if i % 2 else -5.0), 20)
        self.assertEqual(steps, [])

    def test_sustained_error_is_corrected_within_about_a_second_each_step(self) -> None:
        # The station really is 10 dB too hot at gain 40: ends near target, in steps >= 1 s apart.
        steps, agc = self._run(lambda i, g: -6.0 + 10.0 + (g - 40.0), 8)
        self.assertTrue(steps and all(b - a >= 1.0 for a, b in zip(steps, steps[1:])))
        self.assertLess(agc.gain_db, 40.0)
        self.assertAlmostEqual(agc.gain_db, 30.0, delta=3.5)

    def test_near_full_scale_peak_is_acted_on_at_once(self) -> None:
        steps, _ = self._run(lambda i, g: -0.2, 1.2)  # clipping from the start
        self.assertTrue(steps and steps[0] <= 1.05)


class LiveBandOverrideTest(unittest.TestCase):
    def test_open_window_sees_a_patched_band(self) -> None:
        """merge_patch replaces config.bands with new objects; the window an
        open transmission sits on must still pick up the edited trigger."""
        from types import SimpleNamespace
        from alisdr.config import VfoRangeConfig
        from alisdr.controller import merge_patch
        from alisdr.scanner_engine import ScannerEngine
        cfg = AppConfig()
        cfg.bands = [VfoRangeConfig(id="b1", trigger_level_dbfs=-47.0)]
        engine = SimpleNamespace(config=cfg)
        win = SimpleNamespace(band=cfg.bands[0])  # as _rebuild_windows() tags it
        self.assertEqual(ScannerEngine._effective_trigger_dbfs(engine, win), -47.0)
        merge_patch(cfg, {"bands": [{"id": "b1", "trigger_level_dbfs": -60.0}]})
        self.assertEqual(ScannerEngine._effective_trigger_dbfs(engine, win), -60.0)
        merge_patch(cfg, {"bands": []})  # band deleted meanwhile: keep what the window has
        self.assertEqual(ScannerEngine._effective_trigger_dbfs(engine, win), -47.0)

    def test_power_of_a_dropped_frequency_does_not_raise(self) -> None:
        import numpy as np
        from alisdr.channelizer import channel_powers_from_spectrum
        bins = np.linspace(-1e6, 1e6, 2001)
        spectrum = (bins, np.concatenate(([0.0], np.cumsum(np.ones(2000)))))
        out = channel_powers_from_spectrum(spectrum, 100e6, [100_000_000, 100_050_000], {100_000_000: 12_500.0})
        self.assertEqual(set(out), {100_000_000, 100_050_000})


class AmBlockEdgeTest(unittest.TestCase):
    """Demodulating in 30 ms blocks must equal demodulating the stream in one
    go - a per-block resample_poly sagged the AM envelope at every block edge
    (a 33 Hz buzz)."""

    def test_blockwise_equals_whole(self):
        import numpy as np
        from alisdr.dsp import Demodulator
        from alisdr.models import Modulation
        fs, chunk = 2_400_000, 72_000
        t = np.arange(fs) / fs
        iq = (0.3 * (1 + 0.5 * np.sin(2 * np.pi * 1000 * t))).astype(np.complex64)
        whole = np.abs(Demodulator(fs)._decimate(iq))
        d = Demodulator(fs)
        blocks = np.abs(np.concatenate([d._decimate(iq[i:i + chunk]) for i in range(0, fs, chunk)]))
        self.assertLess(np.abs(whole[1000:11000] - blocks[1000:11000]).max(), 1e-3)


class DigitalVoiceTest(unittest.TestCase):
    def test_stream_resampler_matches_one_call_on_the_whole_stream(self) -> None:
        import numpy as np
        from scipy.signal import resample_poly
        from alisdr.dsp import StreamResampler
        rng = np.random.default_rng(1)
        for fs in (2_400_000, 2_048_000):
            x = (rng.standard_normal(fs // 4) + 1j * rng.standard_normal(fs // 4)).astype(np.complex64)
            g = np.gcd(48000, fs)
            whole = resample_poly(x, 48000 // g, fs // g)
            r, parts, i = StreamResampler(fs, 48000, predecimate=False), [], 0
            while i < x.size:  # odd block sizes, some shorter than the filter
                n = int(rng.integers(300, 80000))
                parts.append(r.process(x[i:i + n]))
                i += n
            y = np.concatenate(parts)
            self.assertGreater(y.size, whole.size - 50)  # only the last few samples still wait for more input
            np.testing.assert_allclose(y, whole[:y.size], atol=1e-5)

    def test_predecimation_gives_the_same_audio_for_a_fraction_of_the_work(self) -> None:
        import time
        import numpy as np
        from alisdr.dsp import StreamResampler
        rng = np.random.default_rng(2)
        fs, to = 2_400_000, 12_500
        n = fs * 3 // 10
        t = np.arange(n) / fs
        wanted = 0.1 * (1 + 0.6 * np.sin(2 * np.pi * 1000 * t))                               # 1 kHz AM on the carrier, at 0 Hz
        loud = 3.0 * (1 + 0.5 * np.sin(2 * np.pi * 600 * t)) * np.exp(2j * np.pi * 25_000 * t)  # a neighbour 25 kHz away, 30 dB louder
        x = (wanted + loud + (rng.standard_normal(n) + 1j * rng.standard_normal(n)) * 0.002).astype(np.complex64)

        def run(pre, sizes):
            r, parts, i = StreamResampler(fs, to, predecimate=pre), [], 0
            while i < x.size:
                k = sizes if isinstance(sizes, int) else int(rng.integers(*sizes))
                parts.append(r.process(x[i:i + k]))
                i += k
            return np.concatenate(parts)
        two_stage = run(True, (700, 90_000))                    # odd block sizes, some shorter than the filters
        one_call = run(True, x.size)
        single = run(False, x.size)
        m = min(two_stage.size, one_call.size)
        np.testing.assert_allclose(two_stage[:m], one_call[:m], atol=1e-6)    # block edges leave no trace
        a, b = np.abs(single[400:-400]), np.abs(run(True, x.size)[400:-400])
        n_cmp = min(a.size, b.size)
        best = min(range(-6, 7), key=lambda s: float(np.linalg.norm(a[10:n_cmp - 10] - np.roll(b[:n_cmp], s)[10:n_cmp - 10])))
        err = np.linalg.norm(a[10:n_cmp - 10] - np.roll(b[:n_cmp], best)[10:n_cmp - 10]) / np.linalg.norm(a[10:n_cmp - 10])
        self.assertLess(20 * np.log10(err), -45)                              # the envelope (AM audio) is the same
        r = StreamResampler(fs, to)
        self.assertIsNotNone(r._pre)                                          # 192:1 gets the pre-stage...
        self.assertIsNone(StreamResampler(250_000, 48_000)._pre)               # ...a small ratio does not
        reps = 5
        started = time.perf_counter()
        for _ in range(reps):
            StreamResampler(fs, to, predecimate=False).process(x)
        slow = time.perf_counter() - started
        started = time.perf_counter()
        for _ in range(reps):
            StreamResampler(fs, to).process(x)
        fast = time.perf_counter() - started
        self.assertLess(fast, slow / 1.8)                                      # measured 3.6x; slow CI runners get slack

    @staticmethod
    def _fsk4_iq(seconds, offset_hz, neighbour_db=None, fs=2_400_000):
        """4FSK (+-648/+-1944 Hz, 4800 baud) at fs, a carrier offset, optionally a neighbour 12.5 kHz up."""
        import numpy as np
        rng = np.random.default_rng(7)
        sps = fs // 4800
        freq = np.repeat(rng.choice([-3, -1, 1, 3], int(seconds * 4800)) * 648.0, sps)
        iq = np.exp(2j * np.pi * np.cumsum(freq + offset_hz) / fs)
        if neighbour_db is not None:
            other = np.repeat(rng.choice([-3, -1, 1, 3], freq.size // sps) * 648.0, sps)
            iq = iq + 10 ** (neighbour_db / 20) * np.exp(2j * np.pi * np.cumsum(other + 12500.0) / fs)
        return iq.astype(np.complex64), freq

    @staticmethod
    def _discriminated(iq, fs=2_400_000):
        import numpy as np
        from alisdr.dsp import Demodulator
        demod, block = Demodulator(fs, 48000), int(fs * 0.03)
        return np.concatenate([demod.discriminate(iq[i:i + block], 0.0, 48000) for i in range(0, iq.size - block, block)])

    def test_discriminator_takes_out_the_carrier_offset(self) -> None:
        """A dongle's ppm error used to ride on the discriminator output (5200 int16 per kHz) and clip it."""
        import numpy as np
        for offset in (0.0, 5000.0, -8000.0, 20000.0):
            out = self._discriminated(self._fsk4_iq(0.6, offset)[0])[1000:]
            self.assertLess(abs(float(out.mean())), 0.03, offset)             # rad/sample; 0.03 = 230 Hz
            self.assertLess(float(np.abs(out).max()) * 40000, 32767, offset)  # what DsdDecoder.feed scales to int16

    def test_discriminator_rejects_a_neighbouring_channel(self) -> None:
        import numpy as np
        iq, freq = self._fsk4_iq(0.6, 0.0, neighbour_db=-10.0)
        out = self._discriminated(iq)[1000:]
        ref = (2 * np.pi * freq[::50] / 48000)[1000:1000 + out.size]
        out = out[:ref.size]
        best = max(float(np.corrcoef(out[max(lag, 0):out.size + min(lag, 0)], ref[max(-lag, 0):ref.size + min(-lag, 0)])[0, 1])
                   for lag in range(-80, 81, 2))                              # the channel filter delays by ~50 samples
        self.assertGreater(best, 0.9)                                         # 0.47 without the channel filter

    def test_digital_slot_ignores_squelch_analog_still_obeys(self) -> None:
        import numpy as np
        from types import SimpleNamespace
        from alisdr.models import Modulation
        from alisdr.scanner_engine import ScannerEngine
        played = []
        engine = SimpleNamespace(_play_and_record_slot=lambda slot, audio, squelched: played.append(squelched),
                                 signals=SimpleNamespace(log=SimpleNamespace(emit=lambda *a: None)))
        iq = np.zeros(1000, np.complex64)
        demod = SimpleNamespace(sample_rate=1000, discriminate=lambda *a: np.zeros(48, np.float32),
                                demod=lambda *a: np.zeros(12, np.float32))
        digital = SimpleNamespace(vdl2=None, dsd=SimpleNamespace(feed=lambda x: None, read=lambda n: np.zeros(n, np.float32),
                                                      talkgroup="", source=""),
                                  demod=demod, offset_hz=0.0, modulation=Modulation.DMR, freq_hz=1, announced_call=None, data_decoder=None)
        analog = SimpleNamespace(vdl2=None, dsd=None, demod=demod, offset_hz=0.0, modulation=Modulation.NFM, freq_hz=1, data_decoder=None)
        ScannerEngine._process_one_slot(engine, digital, iq, True)
        ScannerEngine._process_one_slot(engine, analog, iq, True)
        self.assertEqual(played, [False, True])

    def test_decoder_parses_calls_and_keeps_its_timeline(self) -> None:
        import numpy as np
        from alisdr import digital_voice
        dec = digital_voice.DsdDecoder.__new__(digital_voice.DsdDecoder)  # no dsd-fme process
        dec.out_rate, dec._frac, dec._buf, dec._lock = 12500, 0.0, np.zeros(0, np.float32), threading.Lock()
        dec.talkgroup = dec.source = ""
        dec.encrypted = False
        dec._proc = type("P", (), {"stderr": [b"12:00 Sync: +DMR  slot1 | TGT=260 SRC=2601234 Group\n",
                                              b"Encrypted call\n"]})()
        dec._read_info()
        self.assertEqual((dec.talkgroup, dec.source, dec.encrypted), ("260", "2601234", True))
        dec._proc = type("P", (), {"stderr": [b"Sync: +YSF  DST: ALL        SRC: SP8ABC     \n"]})()
        dec._read_info()
        self.assertEqual((dec.talkgroup, dec.source), ("ALL", "SP8ABC"))
        # Silence while nothing is decoded, then voice - always exactly n samples per call.
        self.assertEqual(dec.read(375).tolist(), [0.0] * 375)
        dec._buf = np.full(800, 0.5, np.float32)
        out = np.concatenate([dec.read(375) for _ in range(10)])
        self.assertEqual(out.size, 3750)
        self.assertAlmostEqual(float(out[:1000].mean()), 0.5, places=3)  # 800 samples @ 8 kHz = 1250 @ 12.5 kHz


    def test_download_retries_only_certificate_errors_with_other_trust_stores(self) -> None:
        import ssl
        import urllib.error
        from unittest import mock
        from alisdr import digital_voice
        seen = []

        def fake(url, timeout, context):
            seen.append(context)
            if context is None:  # the default store doesn't know the issuer
                raise urllib.error.URLError(ssl.SSLCertVerificationError("unable to get issuer certificate"))
            return "response"

        with mock.patch("urllib.request.urlopen", fake):
            self.assertEqual(digital_voice._urlopen("https://example.invalid/x"), "response")
        self.assertEqual(len(seen), 2)  # default, then the OS verifier
        seen.clear()

        def offline(url, timeout, context):
            seen.append(context)
            raise urllib.error.URLError(OSError("network unreachable"))

        with mock.patch("urllib.request.urlopen", offline), self.assertRaises(urllib.error.URLError):
            digital_voice._urlopen("https://example.invalid/x")
        self.assertEqual(seen, [None])  # not a certificate problem - no second try


class DigitalDownloadChecksumTest(unittest.TestCase):
    def _serve_bytes(self, data: bytes):
        import io
        from unittest import mock
        from alisdr import digital_voice
        return digital_voice, mock.patch.object(digital_voice, "_urlopen", lambda url: io.BytesIO(data))

    def test_a_download_that_is_not_the_tested_one_is_removed_and_refused(self) -> None:
        import gzip, hashlib
        payload = b"tar-bytes"
        dv, patch = self._serve_bytes(gzip.compress(payload))
        dest = Path(tempfile.mkdtemp(dir=_HOME)) / "a.tar.gz"
        with patch:
            dv._download("https://github.com/x/y/z", dest, hashlib.sha256(payload).hexdigest(), gunzip=True)
            self.assertTrue(dest.exists())  # right bytes, even if re-compressed
            with self.assertRaises(RuntimeError):
                dv._download("https://github.com/x/y/z", dest, "0" * 64, gunzip=True)
        self.assertFalse(dest.exists())


class RtlSdrListTest(unittest.TestCase):
    def test_every_dongle_is_listed_and_shared_serials_go_by_usb_order(self) -> None:
        import sys
        import types
        from unittest import mock
        from alisdr import sdr_backend
        serials = ["SDR-A", "00000001", "00000001", None]  # None: in use / no WinUSB driver

        def read(_lib, i):
            if serials[i] is None:
                raise OSError("busy")
            return serials[i]

        lib = types.SimpleNamespace(rtlsdr_get_device_count=lambda: len(serials))
        fake = types.ModuleType("rtlsdr.librtlsdr")
        fake.librtlsdr = lib
        with mock.patch.dict(sys.modules, {"rtlsdr": types.ModuleType("rtlsdr"), "rtlsdr.librtlsdr": fake}), \
                mock.patch.object(sdr_backend, "HAVE_RTLSDR_NATIVE", True), \
                mock.patch.object(sdr_backend, "_read_serial", read):
            devs = sdr_backend.RtlSdrBackend.enumerate_devices()
        self.assertEqual(len(devs), 4)  # one unreadable dongle no longer hides the others
        self.assertEqual(devs[0]["serial"], "SDR-A")  # unique serial: stable across replugging
        self.assertNotIn("index", devs[0])
        self.assertEqual([d.get("index") for d in devs[1:]], ["1", "2", "3"])
        self.assertTrue(all("," not in d["label"] for d in devs))  # Controller.devices() joins with commas


class BiasTeeTest(unittest.TestCase):
    """Bias-T powers the antenna: on only when asked, only once the device is
    fully set up, re-asserted on retune, and always off again on close."""

    def test_native_rtlsdr(self) -> None:
        from unittest import mock
        from alisdr import sdr_backend
        calls = []

        class FakeRtl:
            fail_gains = False

            def __init__(self, **_kw):
                pass

            def set_bias_tee(self, on):
                calls.append(on)

            def get_gains(self):
                if FakeRtl.fail_gains:
                    raise OSError("usb gone")
                return [0, 496]

            def set_gain(self, _g):
                pass

            def close(self):
                calls.append("close")

        with mock.patch.object(sdr_backend, "HAVE_RTLSDR_NATIVE", True), \
                mock.patch.object(sdr_backend, "RtlSdr", FakeRtl, create=True), \
                mock.patch.object(sdr_backend.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_backend.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            b = sdr_backend.RtlSdrBackend("", 2_400_000, "manual", 30.0)
            self.assertNotIn(True, calls)  # default: never on
            b.close()
            calls.clear()
            b = sdr_backend.RtlSdrBackend("", 2_400_000, "manual", 30.0, bias_tee=True)
            self.assertEqual(calls, [False, True])  # off while setting up, on at the very end
            b.set_frequency(121_500_000)
            self.assertEqual(calls[-1], True)
            b.close()
            self.assertEqual(calls[-2:], [False, "close"])
            calls.clear()
            FakeRtl.fail_gains = True  # a failed open must never leave it powered
            with self.assertRaises(OSError):
                sdr_backend.RtlSdrBackend("", 2_400_000, "manual", 30.0, bias_tee=True)
            self.assertNotIn(True, calls)

    def test_soapy(self) -> None:
        from types import SimpleNamespace
        from unittest import mock
        from alisdr import sdr_backend
        writes = []

        class FakeDevice:
            def __init__(self, _args):
                pass

            def listSampleRates(self, *_):
                return [2_500_000, 10_000_000]

            def setSampleRate(self, _, channel, rate):
                self.requested_rate = rate

            def getSampleRate(self, *_):
                return self.requested_rate

            def writeSetting(self, k, v):
                writes.append((k, v))

            def readStream(self, *_a, **_k):
                return SimpleNamespace(ret=-1)  # nothing queued (the retune flush)

            def getStreamMTU(self, _stream):
                return 8192

            def __getattr__(self, name):  # every other Soapy call: accept and do nothing
                return lambda *a, **k: SimpleNamespace(minimum=lambda: 0.0, maximum=lambda: 49.6)

        soapy = SimpleNamespace(Device=FakeDevice)
        with mock.patch.object(sdr_backend, "HAVE_SOAPY", True), \
                mock.patch.object(sdr_backend, "SoapySDR", soapy, create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_RX", 0, create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_CF32", "CF32", create=True), \
                mock.patch.object(sdr_backend, "SdrIoDiagLogger", lambda: None), \
                mock.patch.object(sdr_backend.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_backend.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            b = sdr_backend.SoapyBackend("rtlsdr", "biastee=true", 2_400_000, "manual", 30.0)
            self.assertNotIn("true", [v for _k, v in writes])  # neither by default nor smuggled in via device_args
            b.close()
            writes.clear()
            b = sdr_backend.SoapyBackend("rtlsdr", "", 2_400_000, "manual", 30.0, bias_tee=True)
            self.assertEqual(writes[-2:], [("biastee", "true"), ("bias_tee", "true")])
            self.assertNotIn(("offset_tuning", "true"), writes)
            writes.clear()
            b.set_frequency(121_500_000)
            self.assertEqual(writes, [("biastee", "true"), ("bias_tee", "true")])
            b.close()
            airspy = sdr_backend.SoapyBackend("airspy", "", 2_048_000, "manual", 12.0)
            self.assertEqual(airspy.device.requested_rate, 2_500_000)
            self.assertEqual(airspy.sample_rate, 2_500_000)
            airspy.close()
            self.assertEqual(writes[-3:], [("biastee", "false"), ("bias_tee", "false"), ("offset_tuning", "false")])


class SoapyRetuneTest(unittest.TestCase):
    def test_an_rtlsdr_gain_snaps_to_the_nearest_tuner_step_like_the_native_backend(self) -> None:
        from types import SimpleNamespace
        from unittest import mock
        from alisdr import sdr_backend
        sent: list[float] = []

        class FakeDevice:
            def __init__(self, _args):
                pass

            def setGain(self, _d, _c, value):
                sent.append(value)

            def readStream(self, *_a, **_k):
                return SimpleNamespace(ret=-1)

            def __getattr__(self, name):
                return lambda *a, **k: SimpleNamespace(minimum=lambda: 0.0, maximum=lambda: 49.6)

        with mock.patch.object(sdr_backend, "HAVE_SOAPY", True), \
                mock.patch.object(sdr_backend, "SoapySDR", SimpleNamespace(Device=FakeDevice), create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_RX", 0, create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_CF32", "CF32", create=True), \
                mock.patch.object(sdr_backend, "SdrIoDiagLogger", lambda: None), \
                mock.patch.object(sdr_backend.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)):
            b = sdr_backend.SoapyBackend("rtlsdr", "", 2_400_000, "manual", 30.4)
            for requested in (31.0, 31.4, 0.2, 60.0):
                b.set_gain("manual", requested)
            self.assertEqual(sent, [29.7, 29.7, 32.8, 0.0, 49.6])
            sent.clear()
            other = sdr_backend.SoapyBackend("hackrf", "", 2_400_000, "manual", 30.4)
            self.assertEqual(sent, [30.4])  # no table for other hardware: passed on as is

    def test_stream_args_keep_small_transfers_and_about_220_ms_of_slack(self) -> None:
        from alisdr.sdr_backend import _soapy_stream_args
        self.assertEqual(_soapy_stream_args(2_400_000), {"bufflen": "16384", "buffers": "64"})
        low = _soapy_stream_args(250_000)
        self.assertEqual(int(low["bufflen"]) % 512, 0)
        self.assertGreaterEqual(int(low["bufflen"]), 4096)
        self.assertGreaterEqual(int(low["buffers"]), 15)

    def test_a_retune_drops_what_the_driver_queued_and_two_transfers_more(self) -> None:
        from types import SimpleNamespace
        from unittest import mock
        from alisdr import sdr_backend
        state = {"queued": 5, "blocking_samples": 0, "calls": 0}

        class FakeDevice:
            def __init__(self, _args):
                pass

            def readStream(self, _stream, bufs, n, timeoutUs=0):
                state["calls"] += 1
                if timeoutUs == 0:  # a poll: data if some is queued, else a timeout
                    if state["queued"] > 0:
                        state["queued"] -= 1
                        return SimpleNamespace(ret=n)
                    return SimpleNamespace(ret=-1)
                state["blocking_samples"] += n  # a real-time read: fresh data
                return SimpleNamespace(ret=n)

            def getStreamMTU(self, _stream):
                return 8192

            def __getattr__(self, name):
                return lambda *a, **k: SimpleNamespace(minimum=lambda: 0.0, maximum=lambda: 49.6)

        with mock.patch.object(sdr_backend, "HAVE_SOAPY", True), \
                mock.patch.object(sdr_backend, "SoapySDR", SimpleNamespace(Device=FakeDevice), create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_RX", 0, create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_CF32", "CF32", create=True), \
                mock.patch.object(sdr_backend, "SdrIoDiagLogger", lambda: None), \
                mock.patch.object(sdr_backend.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)):
            b = sdr_backend.SoapyBackend("rtlsdr", "", 2_400_000, "manual", 30.0)
            b.set_frequency(121_500_000)
        self.assertEqual(state["queued"], 0)                  # the backlog is gone
        self.assertEqual(state["blocking_samples"], 16384)    # and two transfers (2 x MTU) of what was in flight


class NativeSdrTest(unittest.TestCase):
    """HackRF/Airspy through a stand-in for the vendor library - what the code does with the API, not
    what a real board does (nobody has run it on one yet: `main.py --probe-sdr` is for that)."""

    def test_stream_drops_what_was_queued_before_a_retune_and_one_transfer_more(self) -> None:
        from alisdr.sdr_native import CallbackStream
        st = CallbackStream(bytes_per_sample=2, sample_rate=1_000_000)     # a 1000-sample chunk lasts 1 ms
        chunk = bytes(2000)
        st.push(chunk, now=10.000)
        self.assertEqual(st.received_samples, 1000)
        st.begin_retune(at=10.002)                                          # also forgets what was queued; settled at 10.005
        st.push(chunk, now=10.003)    # made before the retune landed
        st.push(chunk, now=10.006)    # made 10.005-10.006: after it, but the margin chunk (the callback may be late)
        st.push(chunk, now=10.008)    # made 10.007-10.008: clean even if the callback ran 1 ms late
        self.assertEqual(st.stale_samples, 2000)
        self.assertEqual(st.received_samples, 2000)
        self.assertEqual(len(st.read(1000)), 2000)

    def test_stream_hands_out_exact_sizes_across_chunks_and_raises_when_starved(self) -> None:
        from alisdr.sdr_native import CallbackStream
        st = CallbackStream(bytes_per_sample=2, sample_rate=1_000_000, timeout_s=0.05)
        st.push(bytes(range(200)), now=1.0)
        st.push(bytes(range(200, 256)) + bytes(144), now=1.1)
        first, second = st.read(60), st.read(40)
        self.assertEqual(first.tobytes() + second.tobytes(), (bytes(range(256)) + bytes(144))[:200])
        with self.assertRaises(RuntimeError):
            st.read(1000)                                                   # 100 samples are left of 1000
        st.fail("boom")
        with self.assertRaisesRegex(RuntimeError, "boom"):
            st.read(1)

    def test_stream_counts_an_overflow_as_a_loss(self) -> None:
        from alisdr.sdr_native import CallbackStream
        st = CallbackStream(bytes_per_sample=2, sample_rate=1000, max_buffer_s=1.0)     # holds 1 s = 2000 bytes
        for i in range(5):
            st.push(bytes(1000), now=10.0 + i)
        lost, received = st.stats()
        self.assertEqual((lost, received), (1.5, 2.5))              # 5 chunks of 0.5 s, room for 2

    def test_hackrf_gain_uses_the_real_steps_and_adds_up(self) -> None:
        from alisdr.sdr_native import hackrf_gain_split
        for gain in range(0, 117):
            lna, vga, amp = hackrf_gain_split(gain)
            self.assertEqual(lna % 8, 0)
            self.assertEqual(vga % 2, 0)
            self.assertTrue(0 <= lna <= 40 and 0 <= vga <= 62)
            self.assertLessEqual(abs(lna + vga + (14 if amp else 0) - gain), 1, gain)
            self.assertEqual(amp, gain > 102)
        self.assertEqual(hackrf_gain_split(-5), (0, 0, False))
        self.assertEqual(hackrf_gain_split(500), (40, 62, True))

    def _fake_hackrf(self):
        import ctypes
        calls: list[tuple] = []

        class Lib:
            cb = None

            def __getattr__(self, name):
                def call(*args):
                    calls.append((name, *[getattr(a, "value", a) for a in args[1:]]))
                    if name in ("hackrf_open", "hackrf_open_by_serial"):
                        args[-1]._obj.value = 1234
                    if name == "hackrf_start_rx":
                        Lib.cb = args[1]
                    return 0
                return call
        return Lib(), calls, ctypes

    def test_hackrf_backend_opens_with_the_antenna_off_streams_and_closes_it_off_again(self) -> None:
        from unittest import mock
        import numpy as np
        from alisdr import sdr_native
        lib, calls, ctypes = self._fake_hackrf()
        with mock.patch.object(sdr_native, "hackrf_library", lambda: lib), \
                mock.patch.object(sdr_native.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_native.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            b = sdr_native.HackRfBackend("serial=0abc", 2_400_000, "manual", 30.0)
            names = [c[0] for c in calls]
            self.assertEqual(names[0], "hackrf_open_by_serial")
            self.assertEqual(calls[names.index("hackrf_set_antenna_enable")][1], 0)   # never powered unless asked for
            self.assertIn(("hackrf_set_lna_gain", 8), calls)
            self.assertIn(("hackrf_set_vga_gain", 22), calls)
            raw = bytes([127, 0, 128, 64]) * 10_000                                # +127, 0, -128, +64
            tr = sdr_native._HackrfTransfer(buffer_length=len(raw), valid_length=len(raw))
            buf = (ctypes.c_uint8 * len(raw)).from_buffer_copy(raw)
            tr.buffer = ctypes.cast(buf, ctypes.POINTER(ctypes.c_uint8))
            self.assertEqual(sdr_native.HackRfBackend._on_data(b, ctypes.pointer(tr)), 0)
            iq = b.read(20_000)
            self.assertEqual(iq.dtype, np.complex64)
            self.assertAlmostEqual(float(iq[0].real), 127 / 128)
            self.assertAlmostEqual(float(iq[1].real), -1.0)
            b.close()
            self.assertEqual(calls[-1][0], "hackrf_close")
            self.assertIn(("hackrf_set_antenna_enable", 0), calls[-4:])
            with self.assertRaisesRegex(RuntimeError, "2 to 20"):
                sdr_native.HackRfBackend("", 1_000_000, "manual", 30.0)

    def test_airspy_backend_snaps_to_a_rate_the_board_has_and_passes_float_iq_through(self) -> None:
        from unittest import mock
        import numpy as np
        from alisdr import sdr_native
        calls: list[tuple] = []

        class Lib:
            def __getattr__(self, name):
                def call(*args):
                    calls.append((name, *[getattr(a, "value", a) for a in args[1:]]))
                    if name in ("airspy_open", "airspy_open_sn"):
                        args[0]._obj.value = 99
                    if name == "airspy_get_samplerates" and args[2] == 0:
                        args[1]._obj.value = 2
                    if name == "airspy_get_samplerates" and args[2] == 2:
                        args[1][0], args[1][1] = 10_000_000, 2_500_000
                    return 0
                return call
        with mock.patch.object(sdr_native, "airspy_library", lambda: Lib()), \
                mock.patch.object(sdr_native.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_native.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            odd = sdr_native.AirspyBackend("", 2_400_000, "manual", 12.0)             # an RTL-SDR's width: the nearest one the board has
            self.assertEqual(odd.sample_rate, 2_500_000)
            self.assertEqual(odd._stream.sample_rate, 2_500_000)                       # the stream counts in the real rate
            self.assertIn(("airspy_set_samplerate", 2_500_000), calls)
            odd.close()
            calls.clear()
            b = sdr_native.AirspyBackend("", 2_500_000, "manual", 30.0)
            self.assertIn(("airspy_set_sensitivity_gain", 21), calls)               # clamped to the table's end
            samples = np.array([0.5 + 0.25j, -1 + 0j], dtype=np.complex64)
            b._stream.push(samples.tobytes() * 5, now=time.monotonic())
            got = b.read(10)
            self.assertEqual(got.dtype, np.complex64)
            self.assertEqual(complex(got[0]), 0.5 + 0.25j)
            calls.clear()
            b.set_gain("auto", 30.0)
            self.assertEqual(calls, [
                ("airspy_set_vga_gain", 5), ("airspy_set_lna_agc", 1), ("airspy_set_mixer_agc", 1),
            ])
            b.close()

    def test_every_way_to_open_a_receiver_is_grouped_and_rtl_defaults_to_librtlsdr(self) -> None:
        from alisdr.controller import Controller
        native = Controller._device_entry("rtlsdr_native", {"serial": "00000001"}, "RTL-SDR (librtlsdr) SN 00000001")
        soapy = Controller._device_entry("rtlsdr", {"serial": "00000001", "label": "Generic RTL2832U OEM :: 00000001"}, "Generic RTL2832U OEM :: 00000001")
        self.assertEqual(native["group"], soapy["group"])
        self.assertEqual((native["method"], soapy["method"]), ("librtlsdr", "soapy"))
        hack = Controller._device_entry("hackrf_native", {"serial": "0000000000000000a1b2c3d4e5f60718"}, "HackRF One (libhackrf) SN e5f60718")
        hack_soapy = Controller._device_entry("hackrf", {"serial": "0000000000000000A1B2C3D4E5F60718"}, "HackRF One #0 0000000000000000a1b2c3d4e5f60718")
        self.assertEqual(hack["group"], hack_soapy["group"])
        self.assertNotEqual(hack["group"], native["group"])
        self.assertEqual(Controller._device_entry("airspy", {}, "Airspy")["default_rate_hz"], 2_500_000)

    def test_a_closed_soapy_backend_lets_go_of_the_device(self) -> None:
        from types import SimpleNamespace
        from unittest import mock
        from alisdr import sdr_backend
        released: list[object] = []

        class FakeDevice:
            def __init__(self, _args):
                pass

            def close(self):
                released.append(self)

            def readStream(self, *_a, **_k):
                return SimpleNamespace(ret=-1)

            def __getattr__(self, name):
                return lambda *a, **k: SimpleNamespace(minimum=lambda: 0.0, maximum=lambda: 49.6)

        with mock.patch.object(sdr_backend, "HAVE_SOAPY", True), \
                mock.patch.object(sdr_backend, "SoapySDR", SimpleNamespace(Device=FakeDevice), create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_RX", 0, create=True), \
                mock.patch.object(sdr_backend, "SOAPY_SDR_CF32", "CF32", create=True), \
                mock.patch.object(sdr_backend, "SdrIoDiagLogger", lambda: None), \
                mock.patch.object(sdr_backend.SoapyBackend, "_wait_for_reopen_cooldown", staticmethod(lambda: None)), \
                mock.patch.object(sdr_backend.SoapyBackend, "_record_close_time", staticmethod(lambda: None)):
            b = sdr_backend.SoapyBackend("rtlsdr", "", 2_400_000, "manual", 30.0)
            b.close()
        self.assertEqual(released, [b.device])

    def test_a_saved_choice_replaces_its_twin_in_the_list_instead_of_doubling_it(self) -> None:
        from unittest import mock
        from alisdr import controller as ctl
        from alisdr.config import AppConfig
        listed = [{"driver": "rtlsdr_native", "serial": "00000001", "label": "RTL-SDR (librtlsdr) SN 00000001"},
                  {"driver": "rtlsdr", "serial": "00000001", "label": "Generic RTL2832U OEM :: 00000001"}]
        cfg = AppConfig()
        cfg.device.driver, cfg.device.device_args = "rtlsdr", "driver=rtlsdr,serial=00000001,label=Generic RTL2832U OEM :: 00000001,tuner=R828D"
        fake = type("C", (), {"config": cfg, "_device_entry": staticmethod(ctl.Controller._device_entry)})()
        with mock.patch.object(ctl, "enumerate_devices", lambda: listed):
            out = ctl.Controller.devices(fake)
        soapy = [e for e in out if e["driver"] == "rtlsdr"]
        self.assertEqual(len(soapy), 1)
        self.assertEqual(soapy[0]["args"], cfg.device.device_args)

    def test_a_hackrf_shows_up_in_the_list_whatever_is_installed_and_defaults_to_the_way_that_works(self) -> None:
        from unittest import mock
        from alisdr import controller as ctl
        from alisdr.config import AppConfig
        serial = "0000000000000000a1b2c3d4e5f60718"
        soapy_hackrf = {"driver": "hackrf", "serial": serial, "label": "HackRF One #0 " + serial}
        native_hackrf = {"driver": "hackrf_native", "serial": serial, "label": "HackRF One (libhackrf) SN e5f60718"}
        fake = type("C", (), {"config": AppConfig(), "_device_entry": staticmethod(ctl.Controller._device_entry)})()

        def listing(devices, usb):
            with mock.patch.object(ctl, "enumerate_devices", lambda: devices), \
                    mock.patch.object(ctl.sdr_native, "usb_receivers_seen", lambda: usb):
                return [e for e in ctl.Controller.devices(fake) if e.get("family") == "hackrf"]

        both = listing([soapy_hackrf, native_hackrf], ["hackrf"])           # SoapySDR with its module, libhackrf too
        self.assertEqual([e["method"] for e in both], ["soapy", "libhackrf"])   # one receiver, two ways, SoapySDR first
        self.assertEqual(len({e["group"] for e in both}), 1)
        only_native = listing([native_hackrf], ["hackrf"])                  # no SoapySDR: libhackrf is the only - so the default
        self.assertEqual([e["method"] for e in only_native], ["libhackrf"])
        only_soapy = listing([soapy_hackrf], ["hackrf"])
        self.assertEqual([e["method"] for e in only_soapy], ["soapy"])
        nothing = listing([], ["hackrf"])                                   # plugged in, nothing can open it
        self.assertEqual(len(nothing), 1)
        self.assertTrue(nothing[0]["missing"])
        self.assertEqual(nothing[0]["driver"], "hackrf_native")
        self.assertEqual(listing([], []), [])                               # not plugged in: nothing to show

    def test_native_libraries_are_asked_in_a_child_process_that_may_die(self) -> None:
        import subprocess
        from types import SimpleNamespace
        from unittest import mock
        from alisdr import sdr_native
        good = json.dumps({"hackrf": True, "airspy": False, "devices": [{"driver": "hackrf_native", "serial": "ab"}]})
        cases = [
            (SimpleNamespace(stdout="library noise\n" + good + "\n"), True),            # the answer is the last JSON line
            (SimpleNamespace(stdout=""), False),                                          # killed by a segfault: nothing printed
            (SimpleNamespace(stdout="not json\n{broken"), False),
            (subprocess.TimeoutExpired("x", 15), False),
            (FileNotFoundError("no interpreter"), False),
        ]
        for outcome, ok in cases:
            sdr_native._status = None
            run = mock.Mock(side_effect=outcome) if isinstance(outcome, Exception) else mock.Mock(return_value=outcome)
            with mock.patch.object(sdr_native.subprocess, "run", run):
                status = sdr_native.native_status()
                again = sdr_native.native_status()                                        # cached: no second child
            self.assertEqual(run.call_count, 1)
            self.assertIs(status, again)
            self.assertEqual(status["hackrf"], ok)
            self.assertEqual(len(status["devices"]), 1 if ok else 0)
            self.assertIn("--list-native-sdr", run.call_args[0][0])
        sdr_native._status = None

    def test_open_real_backend_picks_the_way(self) -> None:
        from unittest import mock
        from alisdr import sdr_backend as sb, sdr_native
        made: list[str] = []

        def fake(name):
            def make(*_a, **_k):
                made.append(name)
                return name
            return make
        args = ("", "", 2_400_000, "manual", 30.0)
        patches = [mock.patch.object(sb, "RtlSdrBackend", fake("rtl")), mock.patch.object(sb, "SoapyBackend", fake("soapy")),
                   mock.patch.object(sdr_native, "HackRfBackend", fake("hackrf")), mock.patch.object(sdr_native, "AirspyBackend", fake("airspy"))]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        for driver, soapy, native_rtl, expect in [
            ("auto", True, True, "rtl"), ("auto", True, False, "soapy"), ("auto", False, True, "rtl"),
            ("rtlsdr", True, True, "soapy"), ("rtlsdr", False, True, "rtl"), ("rtlsdr_native", True, True, "rtl"),
            ("hackrf", True, True, "soapy"), ("hackrf", False, True, "hackrf"), ("hackrf_native", True, True, "hackrf"),
            ("airspy", False, True, "airspy"), ("airspy_native", True, True, "airspy"),
        ]:
            made.clear()
            with mock.patch.object(sb, "HAVE_SOAPY", soapy), mock.patch.object(sb, "HAVE_RTLSDR_NATIVE", native_rtl):
                sb.open_real_backend(driver, *args[1:])
            self.assertEqual(made, [expect], (driver, soapy, native_rtl))
        # "auto": librtlsdr first, SoapySDR when it will not open
        made.clear()

        def boom(*_a, **_k):
            raise RuntimeError("busy")
        with mock.patch.object(sb, "HAVE_SOAPY", True), mock.patch.object(sb, "HAVE_RTLSDR_NATIVE", True), \
                mock.patch.object(sb, "RtlSdrBackend", boom):
            sb.open_real_backend("auto", *args[1:])
        self.assertEqual(made, ["soapy"])


class CacheSavingTest(unittest.TestCase):
    """The library's caches are rewritten only when they changed - the quality cache at most once a minute."""

    def test_unchanged_caches_are_not_rewritten_and_the_derived_one_waits(self) -> None:
        import shutil
        import tempfile
        from unittest import mock
        from alisdr.playback import index
        from alisdr.playback.quality_cache import QualityCache, QualityMetrics
        from alisdr.playback.transcription_cache import TranscriptionCache
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        quality, transcripts = QualityCache(tmp / "q.json"), TranscriptionCache(tmp / "t.json")
        writes = []
        from alisdr.playback import quality_cache, transcription_cache
        for module in (quality_cache, transcription_cache):
            self.enterContext(mock.patch.object(module, "atomic_write_text", lambda path, text, w=writes: w.append(Path(path).name)))
        self.assertFalse(quality.changed)
        quality.save(); transcripts.save()
        self.assertEqual(writes, [])                                             # nothing changed: nothing written
        quality.put("a|1|1", QualityMetrics(0.1, 0.5, 20.0, 0.0, 80.0, 3.0, True))
        quality.save(); quality.save()
        self.assertEqual(writes, ["q.json"])                                     # once, not twice
        quality.remove("gone")                                                    # removing what is not there changes nothing
        self.assertFalse(quality.changed)
        quality.prune({"a|1|1"})
        self.assertFalse(quality.changed)
        quality.prune(set())
        self.assertTrue(quality.changed)

        lib = object.__new__(index.Library)                                       # only the saving logic
        lib._lock = threading.Lock()
        lib._dirty = True
        lib._mirrored = set()
        lib.quality, lib.transcripts = quality, transcripts
        lib.favorites = mock.Mock()
        lib._quality_saved_at = time.monotonic()                                  # saved a moment ago
        writes.clear()
        with mock.patch.object(index, "atomic_write_text", lambda *a, **k: None):
            lib.save()
            self.assertEqual(writes, [])                                         # quality is due only after a minute...
            self.assertTrue(lib._dirty)                                          # ...and stays pending
            lib._quality_saved_at = time.monotonic() - index._DERIVED_SAVE_INTERVAL_S - 1
            lib.save()
            self.assertEqual(writes, ["q.json"])
            self.assertFalse(lib._dirty)
            quality.put("b|1|1", QualityMetrics(0.1, 0.5, 20.0, 0.0, 80.0, 3.0, True))
            lib._dirty = True
            lib._quality_saved_at = time.monotonic()
            writes.clear()
            lib.save(force=True)                                                 # shutdown writes it at once
            self.assertEqual(writes, ["q.json"])


class MixedReceiversPlanTest(unittest.TestCase):
    """Receivers of different capture widths share one scan plan (antenna_range.py)."""

    def _plan(self):
        from alisdr.channelizer import plan_windows
        freqs = list(range(118_000_000, 137_000_000, 8_333))
        return freqs, plan_windows(freqs, 2_400_000, 8_333)

    def _shares(self, rates):
        from alisdr.antenna_range import OPEN_END_HZ, split_by_range, widen_windows
        freqs, plan = self._plan()
        ranges = [(0, OPEN_END_HZ)] * len(rates)
        bw = {f: 8_333.0 for f in freqs}
        shares = []
        for index, rate in enumerate(rates):
            windows, _ = split_by_range(list(plan), [], index, ranges, weights=rates)
            shares.append(widen_windows(windows, rate, bw, 8_333.0))
        return freqs, shares

    def test_every_frequency_goes_to_exactly_one_receiver_and_windows_fit_each_width(self) -> None:
        from alisdr.channelizer import USABLE_FRACTION
        rates = [2_400_000.0, 10_000_000.0, 2_400_000.0]
        freqs, shares = self._shares(rates)
        owned = [sorted(f for w in share for f in w.freqs) for share in shares]
        self.assertEqual(sorted(f for o in owned for f in o), freqs)             # nothing lost, nothing twice
        for rate, share in zip(rates, shares):
            for w in share:
                self.assertLessEqual(max(w.freqs) - min(w.freqs) + 8_333, rate * USABLE_FRACTION + 1)
        # in proportion to the width (~16 % / 68 % / 16 %), and the wide one needs far fewer retunes per frequency
        total = len(freqs)
        self.assertAlmostEqual(len(owned[1]) / total, 10 / 14.8, delta=0.05)
        self.assertAlmostEqual(len(owned[0]) / total, 2.4 / 14.8, delta=0.05)
        self.assertLess(len(shares[1]) / len(owned[1]), len(shares[0]) / len(owned[0]) / 3)

    def test_equal_widths_split_exactly_like_before(self) -> None:
        from alisdr.antenna_range import OPEN_END_HZ, split_by_range
        _freqs, plan = self._plan()
        ranges = [(0, 140_000_000), (0, OPEN_END_HZ), (120_000_000, OPEN_END_HZ)]
        old: dict[int, list[int]] = {}
        turn: dict[tuple, int] = {}
        for window in sorted(plan, key=lambda w: w.center_hz):                    # the plain alternation this replaced
            groups: dict[tuple, list[int]] = {}
            for freq in window.freqs:
                who = tuple(k for k, (low, high) in enumerate(ranges) if low <= freq <= high)
                groups.setdefault(who, []).append(freq)
            for who, fs in groups.items():
                n = turn.get(who, 0)
                turn[who] = n + 1
                old.setdefault(who[n % len(who)], []).extend(fs)
        for index in range(3):
            new, _ = split_by_range(list(plan), [], index, ranges)
            self.assertEqual(sorted(f for w in new for f in w.freqs), sorted(old.get(index, [])))

    def test_windows_of_other_bands_are_not_joined(self) -> None:
        from alisdr.antenna_range import widen_windows
        from alisdr.channelizer import ScanWindow
        a, b = object(), object()
        windows = [ScanWindow(100_000_000, [99_900_000, 100_000_000], band=a), ScanWindow(100_300_000, [100_300_000], band=b),
                   ScanWindow(100_600_000, [100_600_000], band=a)]
        out = widen_windows(windows, 10_000_000, {}, 25_000.0)
        self.assertEqual([w.band for w in out], [a, b, a])                        # neighbours of another band stay apart
        same = widen_windows([windows[0], ScanWindow(100_300_000, [100_300_000], band=a)], 10_000_000, {}, 25_000.0)
        self.assertEqual(len(same), 1)
        self.assertEqual(same[0].freqs, [99_900_000, 100_000_000, 100_300_000])

    def test_device_rates_follow_the_engine_order_and_default_to_the_main_width(self) -> None:
        from alisdr.antenna_range import device_rates
        cfg = AppConfig()
        cfg.device.sample_rate_hz = 2_400_000
        cfg.device.extra_devices = [{"driver": "hackrf", "sample_rate_hz": 10_000_000}, {"driver": "rtlsdr"}, {"nodriver": 1}]
        self.assertEqual(device_rates(cfg), [2_400_000.0, 10_000_000.0, 2_400_000.0])

    def test_the_engine_adopts_the_rate_the_receiver_really_has_and_tells_the_others(self) -> None:
        from alisdr.scanner_engine import ScannerEngine, SharedFrequencies
        cfg = AppConfig()
        cfg.device.sample_rate_hz = 2_400_000
        cfg.device.extra_devices = [{"driver": "airspy"}]
        shared = SharedFrequencies()
        main = ScannerEngine(cfg, [], [], share=(0, 2), shared=shared)
        other = ScannerEngine(cfg, [], [], device=cfg.device.extra_devices[0], share=(1, 2), shared=shared)
        self.assertEqual((main.sample_rate_hz, other.sample_rate_hz), (2_400_000, 2_400_000))
        self.assertTrue(shared.set_rate(1, 2_500_000))                            # the Airspy opened at its own 2.5 MHz
        self.assertEqual(main._engine_rates(), [2_400_000, 2_500_000])           # main now plans with both
        other._actual_rate = 2_500_000
        self.assertEqual(other.sample_rate_hz, 2_500_000)
        self.assertEqual(main.sample_rate_hz, 2_400_000)                          # and keeps its own width
        self.assertFalse(shared.set_rate(1, 2_500_000))

    def test_edge_roll_off_is_learned_per_kind_of_receiver(self) -> None:
        from types import SimpleNamespace
        from alisdr.scanner_engine import ScannerEngine
        engine = ScannerEngine(AppConfig(), [], [])
        self.assertEqual(engine._calibration_key("sw_auto"), "sw_auto")            # nothing open yet: the old key
        engine._backend = SimpleNamespace(label="rtlsdr_native")
        self.assertEqual(engine._calibration_key("sw_auto"), "sw_auto")            # librtlsdr keeps its history
        engine._backend = SimpleNamespace(label="soapysdr")
        self.assertEqual(engine._calibration_key("sw_auto"), "sw_auto@soapysdr@2.4")
        engine._backend, engine._actual_rate = SimpleNamespace(label="hackrf_native"), 10_000_000
        self.assertEqual(engine._calibration_key("sw_auto"), "sw_auto@hackrf_native@10")


class MultiDongleTest(unittest.TestCase):
    def test_scan_plan_is_split_without_overlap_and_lanes_keep_their_weight(self) -> None:
        from alisdr.channelizer import plan_windows
        from alisdr.scanner_engine import _Lane, _partition_windows
        freqs = list(range(118_000_000, 137_000_000, 25_000))
        default = plan_windows(freqs[:500], 2_400_000, 25_000)
        lane = _Lane(weight=2.0, windows=plan_windows(freqs[600:], 2_400_000, 25_000), is_range=True)
        everything = {w.center_hz for w in default} | {w.center_hz for w in lane.windows}
        shares = [_partition_windows(default, [lane], k, 3) for k in range(3)]
        seen = [{w.center_hz for w in d} | {w.center_hz for ln in lanes for w in ln.windows} for d, lanes in shares]
        self.assertEqual(set().union(*seen), everything)  # nothing left unscanned
        self.assertEqual(sum(len(s) for s in seen), len(everything))  # no window scanned twice
        self.assertLessEqual(max(map(len, seen)) - min(map(len, seen)), 1)  # even split
        for _d, lanes in shares:
            self.assertTrue(all(ln.weight == 2.0 and ln.is_range for ln in lanes))
        self.assertEqual(_partition_windows(default[:1], [], 1, 2), ([], []))  # more dongles than windows: idle

    def test_one_transmission_is_claimed_by_one_dongle(self) -> None:
        from alisdr.scanner_engine import SharedFrequencies
        shared, a, b = SharedFrequencies(), object(), object()
        self.assertTrue(shared.claim(121_500_000, a))
        self.assertFalse(shared.claim(121_500_000, b))
        self.assertTrue(shared.taken_by_other(121_500_000, b))
        self.assertFalse(shared.taken_by_other(121_500_000, a))
        shared.release(121_500_000, b)  # not b's - stays a's
        self.assertTrue(shared.taken_by_other(121_500_000, b))
        shared.release_all(a)
        self.assertTrue(shared.claim(121_500_000, b))

    def test_live_status_merges_dongles_and_audio_follows_the_one_heard(self) -> None:
        from alisdr.controller import Controller
        ctl = Controller(AppConfig())
        heard = []
        ctl._audio_subscribers = [type("Q", (), {"put_nowait": lambda self, pcm: heard.append(pcm)})()]
        idle = ctl._idle_live()
        ctl._lives = [{**idle, "state": "SCANNING", "frequencies": [[118_000_000, "window"]]},
                      {**idle, "state": "SIGNAL_DETECTED", "frequencies": [[124_000_000, "Tower"]], "recording": True}]
        ctl._engines = [object(), object()]
        ctl._audible = 1
        ctl._on_live_audio(0, [0.1])  # dongle 2 is mid-transmission - dongle 1 can't take the speaker
        self.assertEqual(len(heard), 0)
        ctl._on_live_audio(1, [0.1])
        self.assertEqual(len(heard), 1)
        with ctl._lock:
            live = ctl._merged_live_locked()
        self.assertEqual(live["state"], "SIGNAL_DETECTED")
        self.assertEqual(live["frequencies"][0][0], 124_000_000)
        self.assertTrue(live["recording"])
        self.assertEqual(len(live["dongles"]), 2)
        ctl._lives[1]["state"] = "SCANNING"  # its transmission ended - the next dongle that hears something takes over
        ctl._on_live_audio(0, [0.1])
        self.assertEqual(ctl._audible, 0)
        ctl._engines = []


class AntennaRangeTest(unittest.TestCase):
    def _plan(self, spans):
        from alisdr.channelizer import plan_windows
        return [w for lo, hi in spans for w in plan_windows(list(range(lo, hi, 25_000)), 2_400_000, 25_000)]

    def test_no_limit_by_default_and_ends_are_normalised(self) -> None:
        from alisdr.antenna_range import OPEN_END_HZ, device_range_hz, device_ranges, is_limited
        cfg = AppConfig()
        self.assertEqual(device_ranges(cfg), [(0, OPEN_END_HZ)])
        self.assertFalse(is_limited(device_ranges(cfg)))
        self.assertEqual(device_range_hz({"range_start_hz": 146_000_000, "range_stop_hz": 144_000_000}), (144_000_000, 146_000_000))
        self.assertEqual(device_range_hz({"range_start_hz": 430_000_000}), (430_000_000, OPEN_END_HZ))
        cfg.device.extra_devices = [{"driver": "rtlsdr", "range_stop_hz": 146_000_000}, {"device_args": "no driver"}]
        self.assertEqual(len(device_ranges(cfg)), 2)  # same filter as Controller._devices()

    def test_each_dongle_scans_only_its_range_and_every_frequency_once(self) -> None:
        from alisdr.antenna_range import split_by_range
        m2, cm70 = (144_000_000, 146_000_000), (430_000_000, 440_000_000)
        plan = self._plan([(144_000_000, 146_000_000), (430_000_000, 440_000_000), (118_000_000, 120_000_000)])
        ranges = [m2, cm70]
        shares = [split_by_range(list(plan), [], k, ranges)[0] for k in range(2)]
        freqs = [sorted(f for w in share for f in w.freqs) for share in shares]
        self.assertTrue(freqs[0] and all(m2[0] <= f <= m2[1] for f in freqs[0]))
        self.assertTrue(freqs[1] and all(cm70[0] <= f <= cm70[1] for f in freqs[1]))
        wanted = {f for w in plan for f in w.freqs if m2[0] <= f <= m2[1] or cm70[0] <= f <= cm70[1]}
        self.assertEqual(set(freqs[0]) | set(freqs[1]), wanted)  # 118-120 MHz is in nobody's range: dropped
        for share in shares:  # a window trimmed to the range is re-centred on what is left
            for w in share:
                self.assertTrue(min(w.freqs) <= w.center_hz <= max(w.freqs))

    def test_overlapping_ranges_take_turns_and_unlimited_dongle_gets_the_rest(self) -> None:
        from alisdr.antenna_range import OPEN_END_HZ, split_by_range
        plan = self._plan([(144_000_000, 150_000_000), (430_000_000, 432_000_000)])
        ranges = [(144_000_000, 150_000_000), (0, OPEN_END_HZ)]
        a = split_by_range(list(plan), [], 0, ranges)[0]
        b = split_by_range(list(plan), [], 1, ranges)[0]
        fa = {f for w in a for f in w.freqs}
        fb = {f for w in b for f in w.freqs}
        self.assertFalse(fa & fb)  # nothing scanned twice
        self.assertEqual(fa | fb, {f for w in plan for f in w.freqs})  # nothing lost
        self.assertTrue(all(f < 150_000_000 for f in fa) and any(f > 430_000_000 for f in fb))
        self.assertTrue(any(f < 150_000_000 for f in fb))  # the unlimited one helps inside the overlap

    def test_lane_keeps_weight_and_empty_lane_disappears(self) -> None:
        from alisdr.antenna_range import split_by_range
        from alisdr.scanner_engine import _Lane
        lane = _Lane(weight=3.0, windows=self._plan([(430_000_000, 431_000_000)]), is_range=True)
        _d, mine = split_by_range([], [lane], 1, [(144_000_000, 146_000_000), (430_000_000, 440_000_000)])
        _d, other = split_by_range([], [lane], 0, [(144_000_000, 146_000_000), (430_000_000, 440_000_000)])
        self.assertEqual([(ln.weight, ln.is_range) for ln in mine], [(3.0, True)])
        self.assertEqual(other, [])

    def test_uncovered_is_reported_only_when_every_dongle_is_limited(self) -> None:
        from alisdr.antenna_range import uncovered
        from alisdr.config import VfoRangeConfig
        from alisdr.models import Channel
        cfg = AppConfig()
        cfg.device.range_start_hz, cfg.device.range_stop_hz = 144_000_000, 146_000_000
        airband = VfoRangeConfig(label="Airband", start_hz=118_000_000, stop_hz=136_000_000)
        two_m = VfoRangeConfig(label="2 m", start_hz=144_000_000, stop_hz=148_000_000)
        channels = [Channel(freq_hz=145_500_000, name="in"), Channel(freq_hz=433_000_000, name="out"),
                    Channel(freq_hz=434_000_000, name="off", enabled=False)]
        items = uncovered(cfg, channels, [airband, two_m], True)
        self.assertEqual([i["kind"] for i in items], ["band", "band", "channels"])
        self.assertEqual(items[0]["gaps"], [[118_000_000, 136_000_000]])
        self.assertEqual(items[1]["gaps"], [[146_000_001, 148_000_000]])  # partly covered: only the rest
        self.assertEqual((items[2]["count"], items[2]["examples"]), (1, [433_000_000]))
        self.assertEqual(uncovered(cfg, channels, [], False), [])
        cfg.device.extra_devices = [{"driver": "rtlsdr", "range_start_hz": 430_000_000, "range_stop_hz": 440_000_000}]
        self.assertEqual([i["kind"] for i in uncovered(cfg, channels, [airband], True)], ["band"])  # 70 cm channel now covered
        cfg.device.extra_devices = [{"driver": "rtlsdr"}]  # an unlimited second dongle reaches everything
        self.assertEqual(uncovered(cfg, channels, [airband], True), [])

    def test_controller_puts_the_uncovered_list_in_the_live_status(self) -> None:
        from alisdr.controller import Controller
        cfg = AppConfig()
        ctl = Controller(cfg)
        self.assertEqual(ctl.live()["uncovered"], [])
        cfg.device.range_start_hz, cfg.device.range_stop_hz = 430_000_000, 440_000_000
        self.assertTrue(ctl.live()["uncovered"])  # the default 118-136 MHz band is outside the 70 cm antenna


class ScheduleTest(unittest.TestCase):
    def test_active_entries_pick_bands_and_survive_a_config_patch(self) -> None:
        import datetime as dt
        from alisdr import schedule
        from alisdr.config import ScheduleEntry, VfoRangeConfig
        from alisdr.controller import merge_patch
        cfg = AppConfig()
        day, night = VfoRangeConfig(label="day", enabled=False), VfoRangeConfig(label="night")
        cfg.bands = [day, night]
        cfg.memory_list_enabled = True
        cfg.schedule.entries = [
            ScheduleEntry(start="08:00", end="16:00", band_ids=[day.id]),
            ScheduleEntry(start="22:00", end="06:00", band_ids=[night.id], memory_list=True),  # crosses midnight
        ]
        at = lambda hh, mm: dt.datetime(2026, 1, 1, hh, mm)
        self.assertEqual(schedule.scan_selection(cfg, at(9, 0)), ([night], True))  # off: the bands' own switches
        cfg.schedule.enabled = True
        self.assertEqual(schedule.scan_selection(cfg, at(9, 0)), ([day], False))
        self.assertEqual(schedule.scan_selection(cfg, at(16, 0)), ([], False))   # end is exclusive, gaps scan nothing
        self.assertEqual(schedule.scan_selection(cfg, at(2, 30)), ([night], True))
        cfg.schedule.entries[0].end = "08:00"                                     # start == end: all day
        self.assertEqual(schedule.scan_selection(cfg, at(23, 0)), ([day, night], True))
        # Weekdays (2026-01-02 is a Friday): a range crossing midnight belongs to its start day.
        cfg.schedule.entries = [ScheduleEntry(start="22:00", end="06:00", days=[4], band_ids=[night.id])]
        fri, sat, sun = (lambda hh, d=d: dt.datetime(2026, 1, d, hh) for d in (2, 3, 4))
        self.assertEqual(schedule.scan_selection(cfg, fri(23))[0], [night])
        self.assertEqual(schedule.scan_selection(cfg, sat(5))[0], [night])   # Friday's night, continued
        self.assertEqual(schedule.scan_selection(cfg, sat(23))[0], [])
        self.assertEqual(schedule.scan_selection(cfg, sun(5))[0], [])
        cfg.schedule.outside = "normal"                                       # between ranges: the usual switches
        self.assertEqual(schedule.scan_selection(cfg, sat(23)), ([night], True))
        merge_patch(cfg, {"schedule": {"entries": [{"start": "07:00", "end": "09:00", "band_ids": [day.id]}]},
                          "bands": [{"id": day.id, "label": "day"}]})
        self.assertEqual(cfg.bands[0].id, day.id)
        self.assertEqual(schedule.scan_selection(cfg, at(8, 0))[0][0].id, day.id)


class WorkerMirrorTest(unittest.TestCase):
    def test_reports_only_size_verified_copies(self) -> None:
        from alisdr.worker import Worker

        class FakeApi:
            base = "http://x"
            mirrored: list[str] = []

            def get(self, _path):
                return [{"id": "d/" + NAME.format(khz=1), "size": 5}, {"id": "d/" + NAME.format(khz=2), "size": 9}]

            def download(self, rel, target):
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"12345")  # the second file arrives short

            def post(self, _path, body, timeout=30):
                self.mirrored += body["ids"]

        root = Path(tempfile.mkdtemp(dir=_HOME))
        w = Worker("http://x", "", local_root=root)
        w.api = FakeApi()
        w._settings = {"mirror": True, "mirror_dir": ""}
        w._mirror()
        self.assertEqual(w.api.mirrored, ["d/" + NAME.format(khz=1)])


def _test_transcription_process(connection):
    """Spawn target that waits on the first attempt and can finish on retry."""
    from alisdr.playback.models import TranscriptionResult

    recording, _config, language = connection.recv()
    recording.path.with_suffix(".started").touch()
    if not recording.path.with_suffix(".resume").is_file():
        time.sleep(60)
    connection.send((TranscriptionResult("receiver test", language, 1.0, "ok", "test", ""), None))
    try:
        connection.recv()
    except EOFError:
        pass


class WorkerReceptionTest(unittest.TestCase):
    def wait_for(self, predicate) -> None:
        deadline = time.monotonic() + 10
        while not predicate() and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertTrue(predicate())

    def test_dab_pauses_receiver_transcription_only_when_requested(self) -> None:
        from unittest.mock import patch

        from alisdr.controller import Controller
        from alisdr.web.server import App, serve
        from alisdr.worker import Api, Worker

        cfg = AppConfig()
        cfg.transcription.min_duration_sec = 0
        root = Path(tempfile.mkdtemp(dir=_HOME))
        cfg.recording.output_dir = str(root)
        cfg.transcription.enabled = False
        rel = "2026-01-01/" + NAME.format(khz=121500)
        recording = _wav(root, rel)
        ctl = Controller(cfg)
        self.addCleanup(ctl.shutdown)
        ctl.library.rescan()
        ctl.library.request_transcription([rel], "en")
        http = serve(App(cfg, ctl, ""), "127.0.0.1", 0)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        base = f"http://127.0.0.1:{http.server_port}"
        remote = Api(base, "")
        dab_started = threading.Event()
        process_at_dab_open = []

        def listen(session):
            process_at_dab_open.append(worker._transcription._process)
            dab_started.set()
            session.stop_requested.wait(10)

        with patch("alisdr.playback.transcription_process._serve", _test_transcription_process), \
                patch("alisdr.controller.load_decoder", return_value=object()), \
                patch("alisdr.manual_tuning.ManualSession._dab", listen), \
                patch("alisdr.worker.is_transcription_installed", return_value=True), \
                patch("alisdr.worker.model_cached", return_value=True), \
                patch("alisdr.worker._IDLE_S", .05):
            worker = Worker(base, "", name="receiver", embedded=True, decoders_paused=ctl.transcription_paused)
            ctl.before_dab = worker.pause_transcription
            worker.start()
            try:
                self.wait_for(recording.with_suffix(".started").is_file)
                ctl.tune_manual({"mode": "DAB", "channel": "12A"})
                self.assertTrue(dab_started.wait(2))
                self.assertIsNotNone(process_at_dab_open[0])
                self.assertEqual(worker._status, "transcribing")

                cfg.transcription.only_when_decoders_idle = True
                dab_started.clear()
                ctl.tune_manual({"mode": "DAB", "channel": "12A", "rediscover": True})
                self.assertTrue(dab_started.wait(2))
                self.assertIsNone(process_at_dab_open[-1])
                self.wait_for(lambda: worker._status == "paused_decoders")
                self.assertIsNone(ctl.library.get(rel).transcript)
                self.assertIsNone(remote.post("/api/worker/claim", {"name": "receiver"})["job"])
                job = remote.post("/api/worker/claim", {"name": "remote"})["job"]
                self.assertEqual(job["id"], rel)
                remote.post("/api/worker/release", {"id": rel})
                recording.with_suffix(".resume").touch()
                cfg.transcription.only_when_decoders_idle = False
                self.wait_for(lambda: ctl.library.get(rel).transcript is not None)
                self.assertEqual(ctl.manual_status()["tuning"]["channel"], "12A")
                result = ctl.library.get(rel).transcript
                self.assertEqual((result.text, result.language), ("receiver test", "en"))
            finally:
                worker.stop()
                worker.join(2)

    def test_idle_only_blocks_server_claims_and_allows_remote_transcription(self) -> None:
        from unittest.mock import patch

        from alisdr.controller import Controller
        from alisdr.web.server import App, serve
        from alisdr.worker import Api, Worker

        cfg = AppConfig()
        cfg.transcription.min_duration_sec = 0
        root = Path(tempfile.mkdtemp(dir=_HOME))
        cfg.recording.output_dir = str(root)
        rel = "2026-01-01/" + NAME.format(khz=121500)
        recording = _wav(root, rel)
        ctl = Controller(cfg)
        self.addCleanup(ctl.shutdown)
        ctl.library.rescan()
        ctl.library.request_transcription([rel], "en")
        http = serve(App(cfg, ctl, ""), "127.0.0.1", 0)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        base = f"http://127.0.0.1:{http.server_port}"
        api = Api(base, "")

        # A held receiver is busy even while its add-on is starting.
        ctl._addon_dongles["vdl2"] = 0
        ctl.config.transcription.only_when_decoders_idle = True
        embedded = api.post("/api/worker/heartbeat", {"name": "receiver", "info": {"embedded": True}})
        self.assertTrue(embedded["paused_for_decoders"])
        self.assertIsNone(api.post("/api/worker/claim", {"name": "receiver"})["job"])
        remote = api.post("/api/worker/heartbeat", {"name": "remote", "info": {"embedded": False}})
        self.assertFalse(remote["paused_for_decoders"])
        self.assertFalse(remote["transcription"]["only_when_decoders_idle"])
        recording.with_suffix(".resume").touch()

        with patch("alisdr.playback.transcription_process._serve", _test_transcription_process), \
                patch("alisdr.worker.is_transcription_installed", return_value=True), \
                patch("alisdr.worker.model_cached", return_value=True), \
                patch("alisdr.worker._IDLE_S", .05):
            worker = Worker(base, "", name="remote", local_root=root)
            worker.start()
            try:
                self.wait_for(lambda: ctl.library.get(rel).transcript is not None)
                self.assertEqual(ctl.library.get(rel).transcript.text, "receiver test")
                self.assertTrue(ctl.transcription_paused())
            finally:
                worker.stop()
                worker.join(2)


class WorkerProgressTest(unittest.TestCase):
    def _worker(self):
        from alisdr.worker import Worker
        return Worker("http://x", "", local_root=Path(tempfile.mkdtemp(dir=_HOME)))

    def test_a_status_change_asks_for_an_immediate_heartbeat_and_is_timed(self) -> None:
        w = self._worker()
        w._hb_wake.clear()
        w._set_status("installing")
        self.assertTrue(w._hb_wake.is_set())
        self.assertEqual((w._info()["status"], w._info()["status_for_s"]), ("installing", 0))

    def test_every_install_line_is_published_and_kept(self) -> None:
        w = self._worker()
        w._hb_wake.clear()
        w._log_line("Downloading ctranslate2 (38 MB)")
        self.assertTrue(w._hb_wake.is_set())
        self.assertEqual(list(w._log)[-1], "Downloading ctranslate2 (38 MB)")

    def test_a_missing_model_is_reported_as_downloading_until_it_is_on_disk(self) -> None:
        from unittest import mock
        from alisdr import worker as worker_mod
        from alisdr.config import TranscriptionConfig
        w = self._worker()
        cached = {"large-v3": False}
        with mock.patch.object(worker_mod, "model_cached", lambda m: cached[m]), \
                mock.patch.object(worker_mod, "model_download_bytes", lambda m: 1_500_000_000):
            w._expect_model_download(TranscriptionConfig(generic_model="large-v3", english_atc_model=""))
            info = w._info()
            self.assertEqual((info["status"], info["download"]), ("downloading", {"model": "large-v3", "bytes": 1_500_000_000}))
            w._expect_model_download(TranscriptionConfig(generic_model="large-v3", english_atc_model=""))
            self.assertEqual(sum("downloading the model" in line for line in w._log), 1)  # said once
            cached["large-v3"] = True
            info = w._info()
            self.assertEqual((info["status"], info["download"]), ("idle", None))

    def test_a_double_click_queues_a_command_once(self) -> None:
        from alisdr import controller as controller_mod
        cfg = AppConfig()
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        ctl = controller_mod.Controller(cfg)
        ctl.send_worker_command("pc", "install")
        ctl.send_worker_command("pc", "install")
        ctl.send_worker_command("pc", "restart")
        self.assertEqual(ctl.worker_commands["pc"], ["install", "restart"])

    def test_model_cache_probes(self) -> None:
        from alisdr.playback import transcription_install as ti
        cache = Path(tempfile.mkdtemp(dir=_HOME))
        old = os.environ.get("HF_HUB_CACHE")
        os.environ["HF_HUB_CACHE"] = str(cache)
        try:
            self.assertFalse(ti.model_cached("large-v3"))
            snap = cache / "models--Systran--faster-whisper-large-v3" / "snapshots" / "abc"
            snap.mkdir(parents=True)
            (cache / "models--Systran--faster-whisper-large-v3" / "blobs").mkdir()
            (cache / "models--Systran--faster-whisper-large-v3" / "blobs" / "x.incomplete").write_bytes(b"0" * 1234)
            self.assertFalse(ti.model_cached("large-v3"))  # still downloading
            self.assertEqual(ti.model_download_bytes("large-v3"), 1234)
            (snap / "model.bin").write_bytes(b"w")
            self.assertTrue(ti.model_cached("large-v3"))
            self.assertTrue(ti.model_cached(str(cache)))  # a folder path
        finally:
            if old is None:
                os.environ.pop("HF_HUB_CACHE", None)
            else:
                os.environ["HF_HUB_CACHE"] = old


class WorkerSafeRelTest(unittest.TestCase):
    def test_paths_that_leave_the_folder_are_refused(self) -> None:
        from alisdr.worker import safe_rel
        self.assertTrue(safe_rel("2026-01-01/" + NAME.format(khz=131000)))
        self.assertFalse(safe_rel("../../x/" + NAME.format(khz=131000)))
        self.assertFalse(safe_rel("/etc/" + NAME.format(khz=131000)))
        self.assertFalse(safe_rel("2026-01-01/.bashrc"))
        if os.name == "nt":  # a rooted or drive-relative path is not "absolute" there, but still leaves the folder
            self.assertFalse(safe_rel("\\etc\\" + NAME.format(khz=131000)))
            self.assertFalse(safe_rel("C:" + NAME.format(khz=131000)))
            self.assertFalse(safe_rel("C:\\x\\" + NAME.format(khz=131000)))

    def test_mirror_skips_a_hostile_id_but_copies_the_rest(self) -> None:
        from alisdr.worker import Worker
        good, evil = "d/" + NAME.format(khz=1), "../" + NAME.format(khz=2)

        class FakeApi:
            base = "http://x"
            downloaded: list[str] = []

            def get(self, _path):
                return [{"id": good, "size": 5}, {"id": evil, "size": 5}]

            def download(self, rel, target):
                self.downloaded.append(rel)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"12345")

            def post(self, *_a, **_k):
                pass

        root = Path(tempfile.mkdtemp(dir=_HOME)) / "mirror"
        root.mkdir()
        w = Worker("http://x", "", local_root=root)
        w.api = FakeApi()
        w._settings = {"mirror": True, "mirror_dir": ""}
        w._mirror()
        self.assertEqual(w.api.downloaded, [good])
        self.assertFalse((root.parent / NAME.format(khz=2)).exists())


class HttpTest(unittest.TestCase):
    def test_native_live_audio_is_authenticated_streaming_wav(self) -> None:
        import queue
        import struct
        from http.server import ThreadingHTTPServer
        from alisdr.web.server import App, make_handler

        class Ctl:
            library = None

            def live(self, since_log=0):
                return {"audio_rate": 12500}

            def subscribe_audio(self, broadcast=False):
                q = queue.Queue()
                q.put(struct.pack("<hh", 1200, -800) * 480)
                return q

            def unsubscribe_audio(self, q, broadcast=False):
                pass

        web = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(AppConfig(), Ctl(), "secret")))
        web.daemon_threads = True
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        url = f"http://127.0.0.1:{web.server_port}/api/audio?format=wav"
        self.assertEqual(self._status(url), 401)
        for broadcast, rate, channels in ((False, 12500, 1), (True, 48000, 2)):
            with self.subTest(broadcast=broadcast):
                request = Request(url + ("&broadcast=1" if broadcast else ""),
                                  headers={"Authorization": "Bearer secret"})
                with urlopen(request, timeout=3) as response:
                    self.assertEqual(response.headers["Content-Type"], "audio/wav")
                    header = struct.unpack("<4sI4s4sIHHIIHH4sI", response.read(44))
                    self.assertEqual(header[0:1] + header[2:4], (b"RIFF", b"WAVE", b"fmt "))
                    self.assertEqual(header[5:11], (1, channels, rate, rate * channels * 2, channels * 2, 16))
                    self.assertEqual(header[11], b"data")
                    self.assertEqual(header[1], header[12] + 36)
                    reserve = round(rate * 0.6) * channels * 2
                    self.assertEqual(response.read(reserve), bytes(reserve))
                    self.assertEqual(response.read(1920), struct.pack("<hh", 1200, -800) * 480)
                    # Idle radio still supplies real-time silence for native playback.
                    self.assertEqual(response.read(round(rate * 0.2) * channels * 2),
                                     bytes(round(rate * 0.2) * channels * 2))

    def test_native_audio_keeps_decoder_bursts_contiguous(self) -> None:
        import queue
        import struct
        from http.server import ThreadingHTTPServer
        from alisdr.web.server import App, make_handler

        stopped = threading.Event()
        rate = 48000
        burst = struct.pack("<hh", 1234, -5678) * round(rate * 0.24)

        class Ctl:
            library = None

            def subscribe_audio(self, broadcast=False):
                q = queue.Queue()

                def produce():
                    for _ in range(5):
                        if stopped.wait(0.24):
                            return
                        q.put(burst)

                threading.Thread(target=produce, daemon=True).start()
                return q

            def unsubscribe_audio(self, q, broadcast=False):
                stopped.set()

        web = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(AppConfig(), Ctl(), "")))
        web.daemon_threads = True
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        self.addCleanup(stopped.set)
        url = f"http://127.0.0.1:{web.server_port}/api/audio?format=wav&broadcast=1"
        with urlopen(url, timeout=4) as response:
            response.read(44)
            reserve = round(rate * 0.6) * 4
            self.assertEqual(response.read(reserve), bytes(reserve))
            # Each decoder delivery is slower than the old 100 ms timeout.
            # All samples must stay adjacent, without synthetic silence inside.
            self.assertEqual(response.read(len(burst) * 5), burst * 5)

    def _serve(self, token: str):
        from alisdr.web.server import App, make_handler
        from http.server import ThreadingHTTPServer

        class Ctl:  # only what the tested routes touch
            library = None

            def live(self, since_log=0):
                return {"ok": True}

            def stop(self):
                pass
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(AppConfig(), Ctl(), token)))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_address[1]}"

    def _status(self, url: str, method="GET", headers=None) -> int:
        try:
            with urlopen(Request(url, method=method, data=b"{}" if method == "POST" else None, headers=headers or {}), timeout=5) as r:
                return r.status
        except HTTPError as e:
            e.close()
            return e.code

    def test_password_is_optional_and_enforced_when_set(self) -> None:
        open_url = self._serve("")
        self.assertEqual(self._status(open_url + "/api/live"), 200)
        locked = self._serve("secret")
        self.assertEqual(self._status(locked + "/api/live"), 401)
        self.assertEqual(self._status(locked + "/api/live", headers={"Authorization": "Bearer nope"}), 401)
        self.assertEqual(self._status(locked + "/api/live", headers={"Authorization": "Bearer secret"}), 200)

    def test_installer_can_read_the_running_revision_with_access_locked(self) -> None:
        from unittest.mock import patch

        with patch("alisdr.web.server._INSTALLED_REVISION", "a" * 40):
            locked = self._serve("secret")
            with urlopen(locked + "/api/session", timeout=5) as response:
                session = json.load(response)
        self.assertEqual(session["revision"], "a" * 40)
        self.assertEqual(session["mode"], "server")
        self.assertFalse(session["authenticated"])

    def test_an_unexpected_error_is_answered_with_500(self) -> None:
        from alisdr.web.server import App, make_handler
        from http.server import ThreadingHTTPServer

        class Ctl:
            library = None

            def live(self, since_log=0):
                raise AttributeError("a bug")
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(AppConfig(), Ctl(), "")))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.assertEqual(self._status(f"http://127.0.0.1:{httpd.server_address[1]}/api/live"), 500)

    def test_a_selection_downloads_as_one_streamed_zip(self) -> None:
        import io
        import shutil
        import tempfile
        import zipfile
        from types import SimpleNamespace
        from alisdr.web.server import App, make_handler
        from http.server import ThreadingHTTPServer
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        (tmp / "a").mkdir()
        (tmp / "b").mkdir()
        files = {"a/x.mp3": b"A" * 3_000_000, "b/x.mp3": b"B" * 10, "a/y.wav": b""}   # two share a name; one is empty
        names = {131000: 'Tower'}
        frequencies = {'a/x.mp3': 131000, 'b/x.mp3': 132000, 'a/y.wav': 131000}
        station_names = {}
        from datetime import datetime
        dates = {'a/x.mp3': datetime(2026, 11, 19, 23, 59), 'b/x.mp3': datetime(2026, 11, 20, 0, 1),
                 'a/y.wav': datetime(2026, 11, 19, 12)}
        for rel, data in files.items():
            (tmp / rel).write_bytes(data)

        class Lib:
            def get(self, rel):
                return SimpleNamespace(freq_khz=frequencies[rel], station_name=station_names.get(rel, ''), dt_local=dates[rel])

            def path_of(self, rel):
                if rel not in files:
                    raise FileNotFoundError(rel)
                return tmp / rel

        class Ctl:
            library = Lib()

            def freq_names(self):
                return names
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(AppConfig(), Ctl(), "")))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        url = f"http://127.0.0.1:{httpd.server_address[1]}"

        def post(ids):
            req = Request(url + "/api/library/zip", data=json.dumps({"ids": ids}).encode(), method="POST",
                          headers={"X-AliSDR": "1", "Content-Type": "application/json"})
            with urlopen(req, timeout=5) as r:
                return json.loads(r.read())
        job = post(["a/x.mp3", "b/x.mp3", "a/y.wav", "gone.mp3"])        # the vanished one is skipped
        self.assertEqual((job["count"], job["bytes"]), (3, 3_000_010))
        with urlopen(url + "/api/library/zip?token=" + job["token"], timeout=10) as r:
            self.assertEqual(r.headers["Content-Type"], "application/zip")
            self.assertIn("attachment", r.headers["Content-Disposition"])
            data = r.read()
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(sorted(z.namelist()), ['20261119/Tower/x.mp3', '20261119/Tower/y.wav', '20261120/132.000 MHz/x.mp3'])
            self.assertEqual(z.read("20261119/Tower/x.mp3"), b"A" * 3_000_000)
            self.assertEqual(z.read("20261120/132.000 MHz/x.mp3"), b"B" * 10)
        single = post(['a/x.mp3', 'a/x.mp3', 'a/y.wav'])
        with urlopen(url + '/api/library/zip?token=' + single['token'], timeout=10) as response:
            with zipfile.ZipFile(io.BytesIO(response.read())) as archive:
                self.assertEqual(sorted(archive.namelist()), ['20261119/Tower/x-2.mp3', '20261119/Tower/x.mp3', '20261119/Tower/y.wav'])
        one_file = post(['a/y.wav'])
        with urlopen(url + '/api/library/zip?token=' + one_file['token'], timeout=10) as response:
            with zipfile.ZipFile(io.BytesIO(response.read())) as archive:
                self.assertEqual(archive.namelist(), ['y.wav'])
        def archive_names():
            prepared = post(['a/x.mp3', 'b/x.mp3'])
            with urlopen(url + '/api/library/zip?token=' + prepared['token'], timeout=10) as response:
                with zipfile.ZipFile(io.BytesIO(response.read())) as archive:
                    self.assertIsNone(archive.testzip())
                    return sorted(archive.namelist())
        names[132000] = 'Tower'
        self.assertEqual(archive_names(), ['20261119/Tower/x.mp3', '20261120/Tower/x.mp3'])
        frequencies['b/x.mp3'] = 131000
        self.assertEqual(archive_names(), ['20261119/Tower/x.mp3', '20261120/Tower/x.mp3'])
        frequencies['b/x.mp3'] = 132000
        dates['b/x.mp3'] = dates['a/x.mp3']
        self.assertEqual(archive_names(), ['20261119/Tower (131.000 MHz)/x.mp3', '20261119/Tower (132.000 MHz)/x.mp3'])
        names.update({131000: '../Escape\\Name', 132000: 'NUL'})
        self.assertEqual(archive_names(), ['20261119/.._Escape_Name/x.mp3', '20261119/_NUL/x.mp3'])
        # Two DAB services can share one frequency but still need separate folders.
        names.clear()
        frequencies['b/x.mp3'] = 131000
        station_names.update({'a/x.mp3': 'Radio One', 'b/x.mp3': 'Radio Two'})
        self.assertEqual(archive_names(), ['20261119/Radio One/x.mp3', '20261119/Radio Two/x.mp3'])
        self.assertEqual(self._status(url + "/api/library/zip?token=" + job["token"]), 404)   # used once
        self.assertEqual(self._status(url + "/api/library/zip?token=nope"), 404)
        with self.assertRaises(HTTPError) as err:
            post(["gone.mp3"])
        self.assertEqual(err.exception.code, 404)
        err.exception.close()
        with self.assertRaises(HTTPError) as err:
            post([])
        self.assertEqual(err.exception.code, 400)
        err.exception.close()

    def test_the_favorite_state_of_a_selection_is_counted_by_the_server(self) -> None:
        from types import SimpleNamespace
        from alisdr.playback.index import Library
        lib = object.__new__(Library)
        lib._lock = threading.Lock()
        lib._recs = {"a": SimpleNamespace(is_favorite=True), "b": SimpleNamespace(is_favorite=True), "c": SimpleNamespace(is_favorite=False)}
        self.assertEqual(lib.favorite_count(["a", "b"]), (2, 2))        # all favorite: the UI shows a filled star
        self.assertEqual(lib.favorite_count(["a", "c", "gone"]), (1, 2))  # mixed; a vanished one is not counted
        self.assertEqual(lib.favorite_count([]), (0, 0))

    def test_a_wrong_password_is_answered_slowly(self) -> None:
        from unittest import mock
        from alisdr.web import server
        url = self._serve("secret")
        def login(token: str) -> tuple[int, float]:
            began = time.monotonic()
            req = Request(url + "/api/login", data=json.dumps({"token": token}).encode(), method="POST",
                          headers={"X-AliSDR": "1", "Content-Type": "application/json"})
            try:
                with urlopen(req) as r:
                    status = r.status
            except HTTPError as exc:
                status = exc.code
            return status, time.monotonic() - began
        with mock.patch.object(server, "_LOGIN_FAIL_DELAY_S", 0.4):
            self.assertEqual(login("secret")[0], 200)
            status, elapsed = login("wrong")
        self.assertEqual(status, 401)
        self.assertGreaterEqual(elapsed, 0.3)  # asked for 0.4; Windows timers are coarse and sleep() can return early

    def test_csrf_and_dns_rebinding_are_refused(self) -> None:
        url = self._serve("")
        self.assertEqual(self._status(url + "/api/scanner/stop", "POST"), 403)
        self.assertEqual(self._status(url + "/api/scanner/stop", "POST", {"X-AliSDR": "1"}), 200)
        self.assertEqual(self._status(url + "/api/scanner/stop", "POST", {"X-FalconSDR": "1"}), 200)
        self.assertEqual(self._status(url + "/api/live", headers={"Host": "evil.example:80"}), 403)



class ControllerStartTest(unittest.TestCase):
    def test_two_simultaneous_starts_start_one_set_of_engines(self) -> None:
        from unittest import mock
        from alisdr import controller as controller_mod
        cfg = AppConfig()
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        ctl = controller_mod.Controller(cfg)
        started = []
        real_connect = ctl._connect
        def slow_connect(*args):
            time.sleep(0.2)  # widen the window between "no engines yet" and "engines stored"
            real_connect(*args)
        with mock.patch.object(controller_mod.ScannerEngine, "start", lambda self: started.append(self)), \
                mock.patch.object(ctl, "_connect", slow_connect):
            threads = [threading.Thread(target=ctl.start) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(len(started), 1)


class ManualTuningTest(unittest.TestCase):
    def test_scan_gain_change_moves_the_floor_and_detects_a_carrier(self) -> None:
        from unittest.mock import patch
        import numpy as np

        from alisdr.config import VfoRangeConfig
        from alisdr.controller import Controller
        from alisdr.sdr_backend import SimulatedBackend

        frequency = 145_500_000
        fail_read = threading.Event()
        receivers = []

        class Receiver(SimulatedBackend):
            def read(self, num_samples):
                if self is receivers[0] and fail_read.is_set():
                    raise RuntimeError("test receiver disconnected")
                time.sleep(num_samples / self.sample_rate)
                noise = self._rng.normal(0, .001, num_samples)
                carrier = .015 * np.exp(2j * np.pi * 2000 * np.arange(num_samples) / self.sample_rate)
                return ((noise + carrier) * self._gain_scale).astype(np.complex64)

        def open_receiver(_driver, _args, rate, mode, gain, **_options):
            receiver = Receiver(rate)
            receiver.set_gain(mode, gain)
            receivers.append(receiver)
            return receiver

        def wait_for(predicate):
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                live = ctl.live()
                if predicate(live):
                    return live
                time.sleep(.025)
            self.fail("Expected scanner state was not reached")

        cfg = AppConfig()
        cfg.bands = [VfoRangeConfig(start_hz=frequency, stop_hz=frequency + 1, step_hz=12_500)]
        cfg.memory_list_enabled = False
        cfg.device.driver = "simulated"
        cfg.device.gain_mode, cfg.device.gain_db = "sw_auto", 5
        cfg.trigger_level_dbfs = -30
        cfg.recording.enabled = False
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        ctl = Controller(cfg)
        with patch("alisdr.scanner_engine.create_backend", side_effect=open_receiver), \
                patch("alisdr.agc.SoftwareAgc.MIN_ADJUST_INTERVAL_S", 60):
            try:
                ctl.start()
                before = wait_for(lambda live: live["state"] == "SCANNING" and live["spectrum"])
                with patch.object(ctl._engines[0], "request_rebuild") as rebuild:
                    ctl.patch_config({"device": {"gain_db": 40}})
                    rebuild.assert_not_called()
                before_floor = np.percentile(before["spectrum"]["db"], 20)
                after = wait_for(lambda live: live["state"] == "SIGNAL_DETECTED" and live["spectrum"]
                                 and np.percentile(live["spectrum"]["db"], 20) > before_floor + 20)
                self.assertGreater(after["level"], before["level"] + 20)
                center = receivers[0].freq_hz
                fail_read.set()
                wait_for(lambda live: len(receivers) > 1 and receivers[-1].freq_hz == center
                         and live["state"] == "SIGNAL_DETECTED")
            finally:
                ctl.shutdown()

    def test_tune_and_scan_share_saved_gain_with_the_airspy_sensitivity_range(self) -> None:
        from unittest.mock import patch

        from alisdr.controller import Controller
        from alisdr.sdr_backend import SimulatedBackend

        cfg = AppConfig()
        cfg.device.driver = "airspy_native"
        cfg.recording.enabled = False
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        self.assertEqual(cfg.device.gain_mode, "auto")
        ctl = Controller(cfg)
        self.addCleanup(ctl.shutdown)
        profile = {"driver": "airspy_native", "gain_index": True, "gain_range": [0.0, 21.0]}
        self.assertEqual(ctl.live()["receiver_gain"], profile)
        self.assertEqual(ctl.manual_status()["receivers"][0], {"id": 0, **profile})

        def backend(_driver, _args, rate, mode, gain, **_opts):
            simulated = SimulatedBackend(rate)
            simulated.gain_range_db = (0.0, 21.0)
            simulated.set_gain(mode, gain)
            return simulated

        with patch("alisdr.scanner_engine.create_backend", side_effect=backend) as scan_open, \
                patch("alisdr.manual_tuning.create_backend", side_effect=backend) as tune_open:
            self.addCleanup(ctl.stop)
            ctl.patch_config({"device": {"gain_mode": "manual", "gain_db": 12}})
            ctl.start()
            deadline = time.monotonic() + 5
            while not scan_open.called and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(scan_open.call_args.args[3:5], ("manual", 12))
            self.assertEqual(ctl.live()["receiver_gain"], profile)
            audio = ctl.subscribe_audio()
            try:
                ctl.tune_manual({"mode": "NFM", "frequency_hz": 145_500_000})
                self.assertTrue(audio.get(timeout=5))
                self.assertEqual(tune_open.call_args.args[3:5], ("manual", 12))
                self.assertEqual(ctl.manual_status()["gain"], {"mode": "manual", "db": 12})
            finally:
                ctl.unsubscribe_audio(audio)
                ctl.stop_manual()

    def test_analog_retunes_in_place_and_stays_idle(self) -> None:
        from alisdr.controller import Controller

        cfg = AppConfig()
        cfg.device.driver = "simulated"
        cfg.recording.enabled = False
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        ctl = Controller(cfg)
        self.addCleanup(ctl.shutdown)
        ctl.start()
        audio = ctl.subscribe_audio()
        self.addCleanup(ctl.unsubscribe_audio, audio)
        ctl.tune_manual({"receiver": 0, "mode": "WFM", "frequency_hz": 99_500_000})
        session = ctl.manual_session
        self.assertFalse(ctl.running)
        self.assertTrue(audio.get(timeout=5))
        deadline = time.monotonic() + 5
        while session.spectrum is None and time.monotonic() < deadline:
            time.sleep(0.02)
        spectrum = ctl.manual_status()["spectrum"]
        self.assertIsNotNone(spectrum)
        self.assertLess(spectrum["f0"], 99_500_000)
        self.assertGreater(spectrum["f1"], 99_500_000)
        ctl.tune_manual({"receiver": 0, "mode": "NFM", "frequency_hz": 145_500_000})
        self.assertIs(ctl.manual_session, session)
        self.assertEqual(ctl.manual_status()["tuning"]["frequency_hz"], 145_500_000)
        with self.assertRaises(ValueError):
            ctl.tune_manual({"mode": "NFM", "frequency_hz": 145_500_000, "gain_db": float("nan")})
        self.assertIs(ctl.manual_session, session)
        saved_gain = cfg.device.gain_db
        ctl.tune_manual({"mode": "NFM", "frequency_hz": 145_500_000, "gain_mode": "manual", "gain_db": 25})
        self.assertIsNot(ctl.manual_session, session)
        self.assertFalse(session.is_alive())
        self.assertEqual(ctl.manual_status()["gain"], {"mode": "manual", "db": 25})
        self.assertEqual(cfg.device.gain_db, saved_gain)
        ctl.stop_manual()
        self.assertIsNone(ctl.manual_status()["tuning"])
        self.assertFalse(ctl.running)

    def test_scan_and_manual_are_exclusive_across_receivers(self) -> None:
        from alisdr.controller import Controller

        cfg = AppConfig()
        cfg.device.driver = "simulated"
        cfg.device.extra_devices = [{"driver": "simulated"}]
        cfg.recording.enabled = False
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        ctl = Controller(cfg)
        self.addCleanup(ctl.shutdown)
        ctl.start()
        self.assertEqual(len(ctl._engines), 2)
        ctl.tune_manual({"receiver": 1, "mode": "WFM", "frequency_hz": 99_500_000})
        session = ctl.manual_session
        self.assertFalse(ctl.running)
        ctl.start()
        self.assertFalse(session.is_alive())
        self.assertIsNone(ctl.manual_session)
        self.assertEqual(len(ctl._engines), 2)

    def test_manual_fm_recording_is_finalized_before_switching_audio_format(self) -> None:
        import wave

        from alisdr.controller import Controller
        from alisdr.scanner_engine import AUDIO_RATE

        cfg = AppConfig()
        cfg.device.driver = "simulated"
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        ctl = Controller(cfg)
        self.addCleanup(ctl.shutdown)
        with self.assertRaisesRegex(RuntimeError, "Tune to a station"):
            ctl.record_manual(True)
        broadcast = ctl.subscribe_audio(broadcast=True)
        self.addCleanup(ctl.unsubscribe_audio, broadcast, True)
        ctl.tune_manual({"mode": "WFM", "frequency_hz": 99_500_000})
        self.assertTrue(broadcast.get(timeout=5))
        ctl.record_manual(True)
        ctl.manual_session.station_info["name"] = "Radio/L'été"
        (recording,) = ctl.open_recording_paths()
        ctl.record_manual(True)  # a repeated start keeps the same file
        self.assertEqual(ctl.open_recording_paths(), {recording})
        self.assertTrue(ctl.live()["manual_tuning_recording"])
        deadline = time.monotonic() + 3
        while recording.stat().st_size < 8000 and time.monotonic() < deadline:
            time.sleep(0.02)

        ctl.tune_manual({"mode": "NFM", "frequency_hz": 145_500_000})
        self.assertFalse(ctl.manual_status()["recording"])
        self.assertEqual(ctl.open_recording_paths(), set())
        (fm,) = Path(cfg.recording.output_dir).rglob("*_Radio%2FL*.wav")
        from alisdr.playback.organizer import parse_recording
        self.assertEqual(parse_recording(fm).freq_khz, 99500)
        ctl.library.rescan()
        self.assertEqual(ctl.library.query(q="radio/l'été")["items"][0]["name"], "Radio/L'été")
        with wave.open(str(fm), "rb") as wav:
            self.assertEqual((wav.getframerate(), wav.getnchannels()), (48_000, 2))
            self.assertGreater(wav.getnframes(), 0)

        deadline = time.monotonic() + 3
        while not ctl.manual_status()["can_record"] and time.monotonic() < deadline:
            time.sleep(0.02)
        ctl.record_manual(True)
        ctl.stop_manual()
        self.assertFalse(ctl.running)
        self.assertEqual(ctl.open_recording_paths(), set())
        (nfm,) = Path(cfg.recording.output_dir).rglob("*_145500.wav")
        with wave.open(str(nfm), "rb") as wav:
            self.assertEqual((wav.getframerate(), wav.getnchannels()), (AUDIO_RATE, 1))

    def test_dab_station_selection_and_native_pcm_through_auth(self) -> None:
        import wave
        from contextlib import ExitStack
        from unittest.mock import patch

        import numpy as np

        from alisdr import manual_tuning
        from alisdr.controller import Controller
        from alisdr.sdr_backend import SimulatedBackend
        from alisdr.web.server import App, serve

        class Library:
            def falcon_dab_open(self, station, audio, reception):
                self.audio = audio
                self.sid = 0
                reception(True, 20, 0)
                station(0x1234, b"Radio One", 0)
                station(0xabcd, b"Radio Plus", 63)
                return 1

            def falcon_dab_set_metadata(self, _handle, callback):
                self.metadata = callback

            def falcon_dab_set_image(self, _handle, callback):
                self.image = callback

            def falcon_dab_select(self, _handle, sid):
                self.sid = sid

            def falcon_dab_push(self, _handle, _pointer, count):
                self.metadata(0, b"Test Ensemble")
                if self.sid:
                    self.metadata(self.sid, b"Now playing")
                    from ctypes import c_int16, c_uint8
                    png = b"\x89PNG\r\n\x1a\n" + b"artwork"
                    self.image(self.sid, (c_uint8 * len(png)).from_buffer_copy(png), len(png))
                    self.audio((c_int16 * 960)(*([10000, -3000] * 480)), 960, 48000)
                return count

            def falcon_dab_close(self, _handle):
                pass

        cleanup = ExitStack()
        self.addCleanup(cleanup.close)
        cleanup.enter_context(patch("alisdr.controller.load_decoder", return_value=Library()))
        cleanup.enter_context(patch.object(manual_tuning, "open_real_backend", side_effect=lambda *a, **kw: SimulatedBackend(2_048_000)))
        cfg = AppConfig()
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        ctl = Controller(cfg)
        cleanup.callback(ctl.shutdown)
        web = cleanup.enter_context(serve(App(cfg, ctl, "secret"), "127.0.0.1", 0))
        cleanup.callback(web.shutdown)
        url = f"http://127.0.0.1:{web.server_port}/api"
        headers = {"Authorization": "Bearer secret", "X-AliSDR": "1", "Content-Type": "application/json"}
        ctl.tune_manual({"mode": "DAB", "channel": "12A", "gain_mode": "manual"})
        deadline = time.monotonic() + 5
        while not ctl.manual_status()["stations"] and time.monotonic() < deadline:
            time.sleep(0.01)
        with urlopen(Request(url + "/manual", headers=headers), timeout=5) as response:
            self.assertEqual([station["codec"] for station in json.load(response)["stations"]], ["DAB", "DAB+"])
        record_url = url + "/manual/record"
        start_recording = b'{"enabled":true}'
        with self.assertRaises(HTTPError):
            urlopen(Request(record_url, start_recording, headers), timeout=5)
        station_url = url + "/manual/dab-station"
        payload = b'{"sid":43981}'
        with self.assertRaises(HTTPError) as exc:
            urlopen(Request(station_url, payload, {"X-AliSDR": "1"}), timeout=5)
        self.assertEqual(exc.exception.code, 401)
        with self.assertRaises(HTTPError) as exc:
            urlopen(Request(station_url, b'{"sid":43981,"channel":"11D"}', headers), timeout=5)
        self.assertEqual(exc.exception.code, 400)
        with urlopen(Request(station_url, payload, headers), timeout=5) as response:
            self.assertEqual(json.load(response)["station"], 0xabcd)
        with urlopen(Request(url + "/audio", headers=headers), timeout=5) as response:
            self.assertTrue(np.any(np.frombuffer(response.read(120), dtype="<i2")))

        with urlopen(Request(url + "/audio?dab=1", headers=headers), timeout=5) as response:
            self.assertEqual(response.headers["X-Sample-Rate"], "48000")
            self.assertEqual(response.headers["X-Audio-Channels"], "2")
            stereo = np.frombuffer(response.read(120), dtype="<i2").reshape(-1, 2)
            np.testing.assert_array_equal(stereo, np.tile([10000, -3000], (30, 1)))
        meta = ctl.manual_status()["station_info"]
        self.assertEqual(meta["ensemble"], "Test Ensemble")
        self.assertEqual(meta["text"], "Now playing")
        self.assertIsNotNone(ctl.manual_status()["spectrum"])
        artwork = url + "/manual/image?v=" + meta["image"]
        with self.assertRaises(HTTPError) as exc:
            urlopen(artwork, timeout=5)
        self.assertEqual(exc.exception.code, 401)
        with urlopen(Request(artwork, headers=headers), timeout=5) as response:
            self.assertEqual(response.headers["Content-Type"], "image/png")
            self.assertEqual(response.read(), b"\x89PNG\r\n\x1a\nartwork")
        with self.assertRaises(HTTPError) as exc:
            urlopen(Request(record_url, start_recording, {"X-AliSDR": "1"}), timeout=5)
        self.assertEqual(exc.exception.code, 401)
        with urlopen(Request(record_url, start_recording, headers), timeout=5) as response:
            self.assertTrue(json.load(response)["recording"])
        (open_file,) = ctl.open_recording_paths()
        deadline = time.monotonic() + 3
        while open_file.stat().st_size < 4000 and time.monotonic() < deadline:
            time.sleep(0.02)
        with urlopen(Request(record_url, b'{"enabled":false}', headers), timeout=5) as response:
            self.assertFalse(json.load(response)["recording"])
        self.assertEqual(ctl.manual_status()["station"], 0xabcd)
        (saved_file,) = Path(cfg.recording.output_dir).rglob("*_Radio Plus.wav")
        from alisdr.playback.organizer import parse_recording
        self.assertEqual(parse_recording(saved_file).freq_khz, 223936)
        with urlopen(Request(url + "/library?q=Radio%20Plus", headers=headers), timeout=5) as response:
            (item,) = json.load(response)["items"]
            self.assertEqual((item["name"], item["freq_khz"]), ("Radio Plus", 223936))
        self.assertEqual(ctl.live()["manual_recording_revision"], 1)
        with wave.open(str(saved_file), "rb") as wav:
            self.assertEqual((wav.getframerate(), wav.getnchannels()), (48000, 2))
            stereo = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2").reshape(-1, 2)
            self.assertTrue(np.any(np.all(stereo == [10000, -3000], axis=1)))
        before = ctl.manual_status()["tune_id"]
        tune = {"mode": "DAB", "channel": "12A", "gain_mode": "manual", "rediscover": True}
        with urlopen(Request(url + "/manual/tune", json.dumps(tune).encode(), headers), timeout=5) as response:
            status = json.load(response)
        self.assertEqual(status["station"], 0)
        self.assertNotEqual(status["tune_id"], before)
        deadline = time.monotonic() + 5
        while not ctl.manual_status()["stations"] and time.monotonic() < deadline:
            time.sleep(0.01)
        selection = {"sid": 0xabcd, "channel": "12A", "tune_id": before}
        with self.assertRaises(HTTPError) as exc:
            urlopen(Request(station_url, json.dumps(selection).encode(), headers), timeout=5)
        self.assertEqual(exc.exception.code, 400)
        selection["tune_id"] = status["tune_id"]
        with urlopen(Request(station_url, json.dumps(selection).encode(), headers), timeout=5) as response:
            self.assertEqual(json.load(response)["station"], 0xabcd)

        ctl.stop_manual()
        with self.assertRaises(HTTPError) as exc:
            urlopen(Request(artwork, headers=headers), timeout=5)
        self.assertEqual(exc.exception.code, 404)

    def test_static_fm_scan_stays_silent_and_keeps_rds_results(self) -> None:
        from queue import Empty
        from unittest.mock import patch

        import numpy as np

        from alisdr.controller import Controller
        from alisdr.manual_tuning import ManualSession, Tuning

        stations = (92_100_000, 104_600_000)

        class IQ:
            def __init__(self):
                self.random = np.random.default_rng(42)

            def set_frequency(self, hz):
                self.center = hz

            def read(self, samples):
                t = np.arange(samples) / 2_000_000
                iq = 0.001 * (self.random.normal(size=samples) + 1j * self.random.normal(size=samples))
                for hz in stations:
                    offset = hz - self.center
                    if abs(offset) < 900_000:
                        iq += 0.1 * np.exp(2j * np.pi * offset * t + 5j * np.sin(2 * np.pi * 1600 * t))
                return iq.astype(np.complex64)

        session = ManualSession(Tuning(0, "WFM"), {}, False, lambda *_: None, lambda *_: None)
        self.assertEqual(session._survey_fm(IQ(), 4096, 2_000_000), list(stations))

        cfg = AppConfig()
        cfg.device.driver = "simulated"
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        ctl = Controller(cfg)
        self.addCleanup(ctl.shutdown)
        audio = ctl.subscribe_audio(broadcast=True)
        self.addCleanup(ctl.unsubscribe_audio, audio, True)
        with patch.object(ManualSession, "_survey_fm", return_value=stations), \
             patch.object(ManualSession, "_identify_fm", side_effect=({"name": "Test FM", "pi": "1234"}, {})):
            ctl.tune_manual({"receiver": 0}, scan_fm=True)
            deadline = time.monotonic() + 5
            while ctl.manual_status()["fm_scan"] is not None and time.monotonic() < deadline:
                time.sleep(0.01)
        status = ctl.manual_status()
        self.assertIsNone(status["fm_scan"])
        self.assertFalse(status["can_record"])
        self.assertFalse(ctl.running)
        self.assertEqual(status["fm_stations"], [
            {"frequency_hz": stations[0], "name": "Test FM", "pi": "1234"},
            {"frequency_hz": stations[1], "name": "", "pi": ""},
        ])
        with self.assertRaises(Empty):
            audio.get_nowait()
        ctl.tune_manual({"mode": "WFM", "frequency_hz": stations[0]})
        self.assertEqual(ctl.manual_status()["fm_stations"], status["fm_stations"])

    def test_broadcast_fm_stereo_separation_and_mono_fallback(self) -> None:
        import numpy as np

        from alisdr.broadcast_fm import AUDIO_RATE, BroadcastFM
        from alisdr.dsp import Demodulator

        rate = 250_000
        t = np.arange(rate) / rate
        pilot_phase = 2 * np.pi * 19_000 * t + 0.6
        left = 0.4 * np.sin(2 * np.pi * 1200 * t)
        right = 0.35 * np.sin(2 * np.pi * 8400 * t)
        stereo = (left + right) / 2 + (left - right) / 2 * np.sin(2 * pilot_phase)
        stereo += 0.09 * np.sin(pilot_phase)
        multiplex = np.r_[stereo, (left + right) / 2]
        iq = np.exp(2j * np.pi * 75_000 * np.cumsum(multiplex) / rate).astype(np.complex64)
        demod = Demodulator(rate)
        fm = BroadcastFM(200_000)
        audio = np.concatenate([fm.process(demod.fm_composite(block)[0]) for block in np.array_split(iq, 73)])
        tuned = audio[AUDIO_RATE * 3 // 4:AUDIO_RATE]
        after_pilot = audio[-AUDIO_RATE // 8:]
        t = np.arange(tuned.shape[0]) / AUDIO_RATE

        def amplitude(ch, frequency):
            return abs(np.mean(tuned[:, ch] * np.exp(-2j * np.pi * frequency * t)))

        self.assertGreater(amplitude(0, 1200), 0.14)
        self.assertGreater(amplitude(1, 8400), 0.035)
        self.assertLess(amplitude(1, 1200), amplitude(0, 1200) / 12)
        self.assertLess(amplitude(0, 8400), amplitude(1, 8400) / 12)
        self.assertLess(float(np.max(np.abs(after_pilot[:, 0] - after_pilot[:, 1]))), 0.005)

    def test_fm_rds_group_decoding(self) -> None:
        import numpy as np

        from alisdr.rds import RDSDecoder

        def encode_block(payload, offset):
            word = payload << 10
            remainder = word
            for bit in range(25, 9, -1):
                if remainder & (1 << bit):
                    remainder ^= 0x5B9 << (bit - 10)
            encoded = word | (remainder ^ offset)
            return [(encoded >> bit) & 1 for bit in range(25, -1, -1)]

        pi = 0xCAFE
        groups = [(pi, i, 0, int.from_bytes(label, "big"))
                  for i, label in enumerate((b"FA", b"LC", b"ON", b"FM"))]
        groups.append((pi, 2 << 12, int.from_bytes(b"Hi", "big"), int.from_bytes(b"\r ", "big")))
        bits = [0] + [bit for group in groups for payload, offset in zip(group, (0xFC, 0x198, 0x168, 0x1B4))
                      for bit in encode_block(payload, offset)]
        symbols = 1 - 2 * (np.cumsum(bits * 5) % 2)
        biphase = np.kron(symbols, np.r_[np.ones(8), -np.ones(8)])
        from scipy.signal import resample_poly
        multiplex = resample_poly(biphase, 200, 19)
        clock = np.arange(multiplex.size) / 200000
        multiplex *= np.cos(2 * np.pi * 57000 * clock + 0.7)
        decoder = RDSDecoder()
        for chunk in np.array_split(multiplex, 67):
            decoder.feed(chunk, 200000)
        self.assertEqual(decoder.info, {"pi": "CAFE", "name": "FALCONFM", "text": "Hi"})

    def test_dab_favourite_after_scan_recovers_from_sync_without_services(self) -> None:
        from unittest.mock import patch

        import numpy as np

        from alisdr import manual_tuning
        from alisdr.controller import Controller
        from alisdr.sdr_backend import SimulatedBackend

        events = []
        sid = 0x1234

        class Receiver(SimulatedBackend):
            def set_frequency(self, frequency):
                events.append(("frequency", frequency))
                super().set_frequency(frequency)

            def set_gain(self, mode, gain):
                events.append(("gain", mode, gain))
                super().set_gain(mode, gain)

        class Decoder:
            opened = 0

            def __init__(self, library, station, reception, metadata, image):
                type(self).opened += 1
                self.attempt = self.opened
                self.station = station
                self.reception = reception
                self.selected = 0
                events.append(("decoder", self.attempt))

            def push(self, iq):
                self.reception(True, 20, 0)
                if self.attempt == 2:
                    self.station(sid, b"Radio Plus", 63)

            def select(self, service):
                self.selected = service
                events.append(("select", service))

            def drain_audio(self):
                if self.selected:
                    yield 48_000, np.full(960, 1200, dtype=np.int16)

            def close(self):
                events.append(("close", self.attempt))

        cfg = AppConfig()
        cfg.device.driver = "simulated"
        cfg.recording.enabled = False
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        with patch("alisdr.controller.load_decoder", return_value=object()), \
                patch.object(manual_tuning, "open_real_backend", return_value=Receiver(2_048_000)), \
                patch.object(manual_tuning, "Decoder", Decoder), \
                patch.object(manual_tuning, "DAB_TUNER_SETTLE_S", .01), \
                patch.object(manual_tuning, "DAB_GAIN_SETTLE_S", .01), \
                patch.object(manual_tuning, "DAB_RETRY_AFTER_S", .05):
            ctl = Controller(cfg)
            audio = ctl.subscribe_audio(broadcast=True)
            try:
                ctl.start()
                ctl.tune_manual({"mode": "DAB", "channel": "12A", "rediscover": True, "gain_mode": "auto"})
                tune_id = ctl.manual_status()["tune_id"]
                self.assertFalse(ctl.running)
                deadline = time.monotonic() + 5
                while not ctl.manual_status()["stations"] and time.monotonic() < deadline:
                    time.sleep(.01)
                status = ctl.manual_status()
                self.assertEqual(status["tune_id"], tune_id, (status["error"], events))
                self.assertEqual([service["id"] for service in status["stations"]], [sid])
                ctl.select_dab_station(sid, "12A", tune_id)
                self.assertTrue(audio.get(timeout=5))
                transitions = [event for event in events if event[0] != "gain"]
                self.assertEqual(transitions[:6], [
                    ("frequency", 223_936_000), ("decoder", 1), ("close", 1),
                    ("frequency", 223_936_000), ("decoder", 2), ("select", sid),
                ])
                self.assertTrue(any(e[:2] == ("gain", "manual") for e in events))
                for mode, db in [("manual", 20), ("manual", 15), ("auto", 15)]:
                    ctl.patch_config({"device": {"gain_mode": mode, "gain_db": db}})
                    deadline = time.monotonic() + 2
                    while ("gain", mode, db) not in events and time.monotonic() < deadline:
                        time.sleep(.01)
                    self.assertIn(("gain", mode, db), events)
                self.assertEqual(ctl.manual_status()["tune_id"], tune_id)
                self.assertEqual([event for event in events if event[0] != "gain"], transitions)
            finally:
                ctl.unsubscribe_audio(audio, True)
                ctl.shutdown()

    def test_empty_dab_channel_times_out_and_releases_receiver(self) -> None:
        from unittest.mock import Mock, patch

        from alisdr import manual_tuning
        from alisdr.controller import Controller
        from alisdr.sdr_backend import SimulatedBackend

        cfg = AppConfig()
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        ctl = Controller(cfg)
        self.addCleanup(ctl.shutdown)
        decoder = Mock()
        decoder.drain_audio.return_value = ()
        with patch("alisdr.controller.load_decoder"), patch.object(manual_tuning, "Decoder", return_value=decoder), \
                patch.object(manual_tuning, "open_real_backend", return_value=SimulatedBackend(2_048_000)), \
                patch.object(manual_tuning, "DAB_DISCOVERY_TIMEOUT", 0.1):
            ctl.tune_manual({"mode": "DAB", "channel": "12A", "gain_mode": "manual"})
            deadline = time.monotonic() + 5
            while ctl.manual_session is not None and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertIsNone(ctl.manual_session)
        self.assertNotIn(0, ctl._held)
        self.assertIn("No DAB signal could be synchronized on channel 12A", ctl.manual_status()["error"])
        decoder.close.assert_called_once()

    def test_dab_input_rejects_dc_and_preserves_the_ensemble_at_airspy_rate(self) -> None:
        import numpy as np
        from alisdr.dab import ChannelInput, SAMPLE_RATE

        rate = 2_500_000
        n = np.arange(150_000)
        tone = lambda frequency: np.exp(2j * np.pi * frequency * n / rate).astype(np.complex64)
        iq = 0.35 + 0.2j + 0.02 * tone(760_000) + 0.05 * tone(980_000)
        frontend = ChannelInput(rate)
        output = np.concatenate([frontend.process(block) for block in np.array_split(iq, 3)])[1000:]
        n = np.arange(output.size)
        gain_at = lambda f: abs(np.mean(output * np.exp(-2j * np.pi * f * n / SAMPLE_RATE)))
        self.assertAlmostEqual(gain_at(760_000), 0.02, delta=0.002)
        self.assertLess(gain_at(980_000), 0.001)
        self.assertLess(gain_at(0), 0.001)


@unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset (not Windows)")
class FilenameTimeZoneTest(unittest.TestCase):
    def test_a_filename_is_local_time_of_this_computer_not_of_poland(self) -> None:
        from alisdr.playback.organizer import parse_filename
        old = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "America/New_York"
            time.tzset()
            parsed = parse_filename("2026-01-01_10-00-00_131000.wav")
            self.assertEqual(parsed.dt_local.astimezone(__import__("datetime").timezone.utc).hour, 15)
            os.environ["TZ"] = "UTC"
            time.tzset()
            self.assertEqual(parse_filename("2026-07-01_10-00-00_131000.wav").dt_local.utcoffset().total_seconds(), 0)
        finally:
            if old is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old
            time.tzset()


class WorkerTokenTest(unittest.TestCase):
    def test_standalone_worker_uses_the_cli_url_and_environment(self) -> None:
        import sys
        from unittest.mock import Mock, patch
        from alisdr import worker

        url = "http://127.0.0.1:2424"
        instance = Mock()

        def make_worker(*args, **kwargs):
            instance.start.side_effect = kwargs["on_detach"]
            return instance

        with patch.object(sys, "argv", ["alisdr.worker", url]), \
                patch("signal.signal"), \
                patch("alisdr.venv_paths.VENV_PYTHON", Path(_HOME) / "missing-venv-python"), \
                patch("alisdr.config.AppConfig.load", return_value=AppConfig()), \
                patch.dict(os.environ, {"ALISDR_ACCESS_TOKEN": "test-token", "ALISDR_WORKER_NAME": "remote-pc"}), \
                patch.object(worker, "Worker", side_effect=make_worker) as factory:
            self.assertEqual(worker.main(), 0)
        self.assertEqual(factory.call_args.args, (url, "test-token"))
        self.assertEqual(factory.call_args.kwargs["name"], "remote-pc")
        instance.stop.assert_called_once()

    def test_api_follows_a_password_changed_while_running(self) -> None:
        from alisdr.worker import Api
        holder = {"token": ""}
        api = Api("http://x", lambda: holder["token"])
        self.assertEqual(api.token, "")
        holder["token"] = "secret"
        self.assertEqual(api.token, "secret")
        self.assertEqual(Api("http://x", "plain").token, "plain")


class UploadAndRangeTest(_LibCase):
    def test_upload_target_stays_inside_the_library_and_needs_a_recording_name(self) -> None:
        ok = self.lib.upload_target("2026-05-05/" + NAME.format(khz=131500))
        self.assertEqual(ok.parent.parent, self.root.resolve())
        for bad in ("../" + NAME.format(khz=131500), "/etc/" + NAME.format(khz=131500), "2026-05-05/notes.txt"):
            with self.assertRaises(ValueError, msg=bad):
                self.lib.upload_target(bad)

    def test_range_requests_are_answered_or_refused_cleanly(self) -> None:
        from alisdr.web.server import App, make_handler
        from http.server import ThreadingHTTPServer
        rel = "2026-05-05/" + NAME.format(khz=131525)
        _wav(self.root, rel, size=100)
        self.lib.rescan()

        class Ctl:
            library = self.lib
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(AppConfig(), Ctl(), "")))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        url = f"http://127.0.0.1:{httpd.server_address[1]}/api/recording?id={rel}"

        def get(rng=None):
            req = Request(url, headers={"Range": rng} if rng else {})
            try:
                with urlopen(req) as r:
                    return r.status, len(r.read())
            except HTTPError as exc:
                return exc.code, 0
        self.assertEqual(get(), (200, 100))
        self.assertEqual(get("bytes=0-9"), (206, 10))
        self.assertEqual(get("bytes=90-"), (206, 10))
        self.assertEqual(get("bytes=-20"), (206, 20))
        self.assertEqual(get("bytes=500-"), (416, 0))
        self.assertEqual(get("bytes=-0"), (416, 0))
        self.assertEqual(get("bytes=abc-"), (400, 0))


class MergePatchTest(unittest.TestCase):
    def _ctl(self):
        from alisdr import controller as controller_mod
        cfg = AppConfig()
        cfg.recording.output_dir = tempfile.mkdtemp(dir=_HOME)
        return controller_mod.Controller(cfg)

    def test_a_bad_value_applies_nothing(self) -> None:
        ctl = self._ctl()
        before = (ctl.config.trigger_level_dbfs, ctl.config.default_blacklist_margin_hz)
        with self.assertRaises(ValueError):
            ctl.patch_config({"trigger_level_dbfs": -10.0, "default_blacklist_margin_hz": "abc"})
        self.assertEqual((ctl.config.trigger_level_dbfs, ctl.config.default_blacklist_margin_hz), before)

    def test_solo_of_a_band_that_does_not_exist_is_refused(self) -> None:
        ctl = self._ctl()
        with self.assertRaises(ValueError):
            ctl.command("solo", {"band": 99})
        self.assertIsNone(ctl._solo_band)

    def test_null_clears_only_fields_that_may_be_empty(self) -> None:
        ctl = self._ctl()
        ctl.patch_config({"location": {"home_lat": 49.5}})
        ctl.patch_config({"location": {"home_lat": None}})
        self.assertIsNone(ctl.config.location.home_lat)
        with self.assertRaises(ValueError):
            ctl.patch_config({"trigger_level_dbfs": None})
        self.assertIsInstance(ctl.config.trigger_level_dbfs, float)


class RecordingNamesTest(_LibCase):
    def _audio(self, name: str) -> Path:
        import wave
        path = self.root / '2026-11-19' / name
        path.parent.mkdir(exist_ok=True)
        with wave.open(str(path), 'wb') as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(12500)
            audio.writeframes(b'\x10\x01' * 1250)
        return path

    def _run(self) -> dict:
        self.lib.rename_existing_recordings()
        self.lib._rename_thread.join(5)
        status = self.lib.recording_rename_status()
        self.assertEqual(status['state'], 'completed', status)
        return status

    def test_batch_preserves_audio_metadata_and_restart_identity(self) -> None:
        import wave
        from alisdr.playback.models import QualityMetrics
        path = self._audio('2026-11-19_10-00-01_131000.wav')
        self.lib._freq_names = lambda: {131000: 'Tower'}
        self.lib.rescan()
        rel = path.relative_to(self.root).as_posix()
        rec = self.lib.get(rel)
        old_key = rec.key
        rec.quality = QualityMetrics(1, 2, 3, 0, 75, .1)
        self.lib.quality.put(rec.key, rec.quality)
        self.lib.set_transcript_text(rel, 'Cleared to land')
        self.lib.set_favorite([rel], True)
        self.cfg.transcription.min_duration_sec = 0.1
        self.lib.request_transcription([rel], 'nl')
        self.lib._peaks[rel] = [.1, .2]
        status = self._run()
        self.assertEqual((status['renamed'], status['failed']), (1, 0))
        target = path.with_name('2026-11-19_10-00-01_Tower.wav')
        self.assertFalse(path.exists())
        with wave.open(str(target)) as audio:
            self.assertEqual(audio.readframes(1250), b'\x10\x01' * 1250)
        new_rel = target.relative_to(self.root).as_posix()
        renamed = self.lib.get(new_rel)
        self.assertEqual((renamed.freq_khz, renamed.station_name), (131000, 'Tower'))
        self.assertTrue(renamed.is_favorite)
        self.assertEqual(renamed.transcript.text, 'Cleared to land')
        self.assertEqual(renamed.quality.quality_score, 75)
        self.assertEqual(self.lib._requests[new_rel], 'nl')
        self.assertEqual(self.lib._peaks[new_rel], [.1, .2])
        self.assertNotIn(old_key, self.lib.quality._data)
        self.assertNotIn(old_key, self.lib.transcripts._data)
        other = Library(self.cfg, lambda: set(), lambda: {})
        other.rescan()
        reloaded = other.get(new_rel)
        self.assertEqual(reloaded.freq_khz, 131000)
        self.assertTrue(reloaded.is_favorite)
        self.assertEqual(reloaded.transcript.text, 'Cleared to land')
        self.assertEqual(self._run()['renamed'], 0)

    def test_busy_unknown_and_conflicting_files_are_kept(self) -> None:
        conflict = self._audio('2026-11-19_10-00-02_131000.wav')
        target = self._audio('2026-11-19_10-00-02_Tower.wav')
        original = target.read_bytes()
        busy = self._audio('2026-11-19_10-00-03_132000.wav')
        unknown = self._audio('2026-11-19_10-00-04_133000.wav')
        opened = self._audio('2026-11-19_10-00-05_134000.wav')
        self.open.add(opened)
        self.lib._freq_names = lambda: {131000: 'Tower', 132000: 'Approach', 134000: 'Open'}
        self.lib.rescan()
        self.lib._leases[busy.relative_to(self.root).as_posix()] = ('worker', time.monotonic() + 60)
        status = self._run()
        self.assertEqual((status['renamed'], status['busy'], status['collisions'], status['failed']), (0, 1, 1, 0))
        for path in (conflict, busy, unknown, opened):
            self.assertTrue(path.exists())
        self.assertEqual(target.read_bytes(), original)

    def test_new_recordings_use_safe_names_even_numeric_or_session(self) -> None:
        import numpy as np
        from alisdr.recorder import Recorder
        from alisdr.playback.organizer import parse_recording
        for name in ('538', 'session', 'Tower/West:50%', 'Zażółć'):
            with self.subTest(name=name):
                recorder = Recorder(self.cfg.recording, 12500)
                recorder.start_session()
                recorder.begin_transmission(99500000, name)
                recorder.write_audio(np.ones(100, dtype=np.float32) * .2)
                path = recorder.end_transmission()
                self.assertNotIn('_99500', path.name)
                parsed = parse_recording(path)
                self.assertEqual((parsed.freq_khz, parsed.station_name), (99500, name))

    def test_mp3_renaming_preserves_mpeg_bytes_and_existing_tags(self) -> None:
        from mutagen.id3 import ID3, TIT2
        from alisdr.recording_names import rename_recording
        from alisdr.playback.organizer import parse_recording
        path = self.root / '2026-11-19_10-00-06_131000.mp3'
        payload = b'\xff\xfb' + b'MPEG audio unchanged' * 1000
        path.write_bytes(payload)
        tags = ID3()
        tags.add(TIT2(encoding=3, text=['Original title']))
        tags.save(path)
        target = rename_recording(path, 131000000, 'Tower')
        with target.open('rb') as stream:
            stream.seek(ID3(target).size)
            self.assertEqual(stream.read(), payload)
        self.assertEqual(str(ID3(target)['TIT2']), 'Original title')
        self.assertEqual(parse_recording(target).freq_khz, 131000)

    def test_progress_deduplicates_requests_and_holds_worker_claims(self) -> None:
        from unittest.mock import patch
        from alisdr.recording_names import rename_recording
        self._audio('2026-11-19_10-00-07_131000.wav')
        self.lib._freq_names = lambda: {131000: 'Tower'}
        self.cfg.transcription.enabled = True
        entered, release = threading.Event(), threading.Event()
        def paused(*args, **kwargs):
            entered.set()
            release.wait(3)
            return rename_recording(*args, **kwargs)
        with patch('alisdr.playback.index.rename_recording', side_effect=paused):
            try:
                self.lib.rename_existing_recordings()
                self.assertTrue(entered.wait(3))
                worker = self.lib._rename_thread
                self.assertEqual(self.lib.rename_existing_recordings()['state'], 'running')
                self.assertIs(self.lib._rename_thread, worker)
                self.assertIsNone(self.lib.claim_job('worker'))
            finally:
                release.set()
                self.lib._rename_thread.join(5)
        status = self.lib.recording_rename_status()
        self.assertEqual((status['state'], status['processed'], status['renamed']), ('completed', 1, 1))

    def test_bad_audio_reports_failure_without_changing_file(self) -> None:
        path = _wav(self.root, '2026-11-19_10-00-08_131000.wav')
        original = path.read_bytes()
        self.lib._freq_names = lambda: {131000: 'Tower'}
        status = self._run()
        self.assertEqual(status['failed'], 1)
        self.assertIn('Invalid WAV', status['error'])
        self.assertEqual(path.read_bytes(), original)

    def test_metadata_survives_mp3_transcoding_and_wav_reader_skips_audio(self) -> None:
        from unittest.mock import patch
        from alisdr.audio_transcode import ffmpeg_available, transcode_to_mp3
        from alisdr.recording_names import rename_recording
        from alisdr.playback.organizer import parse_recording
        from alisdr.wav_metadata import read_metadata_chunk
        path = self._audio('2026-11-19_10-00-09_131000.wav')
        target = rename_recording(path, 131000000, 'Tower')
        with patch.object(Path, 'read_bytes', side_effect=AssertionError('audio must not be read into memory')):
            self.assertEqual(read_metadata_chunk(target)['freq_hz'], 131000000)
        if not ffmpeg_available():
            self.skipTest('ffmpeg unavailable')
        mp3 = transcode_to_mp3(target)
        self.assertIsNotNone(mp3)
        parsed = parse_recording(mp3)
        self.assertEqual((parsed.freq_khz, parsed.station_name), (131000, 'Tower'))

    def test_rename_endpoint_requires_authentication_and_csrf_header(self) -> None:
        from types import SimpleNamespace
        from http.server import ThreadingHTTPServer
        from alisdr.web.server import App, make_handler
        self._audio('2026-11-19_10-00-10_131000.wav')
        self.lib._freq_names = lambda: {131000: 'Tower'}
        ctl = SimpleNamespace(library=self.lib)
        web = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(App(self.cfg, ctl, 'secret')))
        web.daemon_threads = True
        threading.Thread(target=web.serve_forever, daemon=True).start()
        self.addCleanup(web.server_close)
        self.addCleanup(web.shutdown)
        url = f'http://127.0.0.1:{web.server_port}/api/library/rename'
        with self.assertRaises(HTTPError) as denied:
            urlopen(url, timeout=3)
        self.assertEqual(denied.exception.code, 401)
        headers = {'Authorization': 'Bearer secret', 'Content-Type': 'application/json'}
        with self.assertRaises(HTTPError) as denied:
            urlopen(Request(url, data=b'{}', headers=headers), timeout=3)
        self.assertEqual(denied.exception.code, 403)
        headers['X-AliSDR'] = '1'
        with urlopen(Request(url, data=b'{}', headers=headers), timeout=3) as response:
            self.assertIn(json.load(response)['state'], ('running', 'completed'))
        self.lib._rename_thread.join(5)
        with urlopen(Request(url, headers=headers), timeout=3) as response:
            status = json.load(response)
        self.assertEqual((status['state'], status['renamed'], status['total']), ('completed', 1, 1))


class CacheKeyTest(_LibCase):
    def _lib_for(self, root: Path) -> Library:
        cfg = AppConfig()
        cfg.recording.output_dir = str(root)
        return Library(cfg, lambda: set(), lambda: {})

    def test_a_star_survives_moving_the_library_folder(self) -> None:
        import shutil
        rel = "2026-02-02/2026-02-02_10-00-00_131375.wav"
        path = _wav(self.root, rel)
        os.utime(path, (1_700_000_000, 1_700_000_000))
        self.lib.rescan()
        self.lib.set_favorite([rel], True)
        moved = self.tmp / "moved"
        shutil.copytree(self.root, moved)  # copy2 keeps the mtime
        lib2 = self._lib_for(moved)
        lib2.rescan()
        self.assertTrue(lib2.get(rel).is_favorite)

    def test_old_absolute_keys_are_converted_once(self) -> None:
        old = f"{self.root}{os.sep}2026-03-03/2026-03-03_10-00-00_131400.wav|100|1700000000"
        self.lib.favorites._keys.add(old)
        self.lib.quality._data[old] = {"x": 1}
        self.lib._migrate_keys()
        new = "2026-03-03/2026-03-03_10-00-00_131400.wav|100|1700000000"
        self.assertIn(new, self.lib.favorites._keys)
        self.assertNotIn(old, self.lib.favorites._keys)
        self.assertIn(new, self.lib.quality._data)

    def test_entries_of_vanished_files_are_pruned_but_not_after_a_scan_that_lost_everything(self) -> None:
        keep, gone = "2026-04-04/" + NAME.format(khz=131425), "2026-04-04/" + NAME.format(khz=131450)
        _wav(self.root, keep)
        _wav(self.root, gone)
        self.lib.rescan()
        self.lib.set_favorite([keep, gone], True)
        gone_key = self.lib.get(gone).key
        (self.root / gone).unlink()
        self.lib.rescan()
        self.assertNotIn(gone_key, self.lib.favorites._keys)
        keep_key = self.lib.get(keep).key
        (self.root / keep).unlink()  # a share that came back empty must not wipe the stars
        self.lib.rescan()
        self.assertIn(keep_key, self.lib.favorites._keys)


class FavoritesBatchTest(_LibCase):
    def test_starring_many_recordings_saves_the_file_once(self) -> None:
        from unittest import mock
        rels = []
        for khz in range(131000, 131020):
            rels.append("2026-01-01/" + NAME.format(khz=khz))
            _wav(self.root, rels[-1])
        self.lib.rescan()
        with mock.patch.object(self.lib.favorites, "save") as save:
            self.lib.set_favorite(rels, True)
        self.assertEqual(save.call_count, 1)
        self.assertTrue(all(self.lib.get(r).is_favorite for r in rels))


class LibraryLockTest(_LibCase):
    def test_a_slow_query_does_not_hold_the_lock_the_scanner_needs(self) -> None:
        from unittest import mock
        for khz in (131000, 131025, 131050):
            _wav(self.root, "2026-01-01/" + NAME.format(khz=khz))
        self.lib.rescan()
        def slow_blob(*_a):
            time.sleep(0.3)
            return "x"
        with mock.patch.object(self.lib, "_blob", slow_blob):
            t = threading.Thread(target=lambda: self.lib.query(q="x"))
            t.start()
            time.sleep(0.05)
            began = time.monotonic()
            self.lib.get("2026-01-01/" + NAME.format(khz=131000))  # add_file() needs the same lock
            waited = time.monotonic() - began
            t.join()
        self.assertLess(waited, 0.5)  # held for the whole query it would be ~0.9 s


class LibraryMaintenanceTest(_LibCase):
    def test_a_failing_step_does_not_end_the_maintenance_thread(self) -> None:
        from unittest import mock
        from alisdr.playback import index
        calls = []
        def broken() -> None:
            calls.append(1)
            raise TypeError("bad cache entry")
        with mock.patch.object(index, "_SAVE_INTERVAL_S", 0.01), mock.patch.object(self.lib, "save", broken):
            thread = threading.Thread(target=self.lib._maintain, daemon=True)
            thread.start()
            time.sleep(0.2)
            alive = thread.is_alive()
            self.lib._stop.set()
            thread.join(2)
        self.assertTrue(alive)
        self.assertGreater(len(calls), 1)

    def test_a_full_disk_while_saving_the_mirrored_list_is_not_fatal(self) -> None:
        from unittest import mock
        from alisdr.playback import index
        self.lib._dirty = True
        with mock.patch.object(index, "atomic_write_text", side_effect=OSError(28, "No space left on device")):
            self.lib.save()


class RecorderTest(unittest.TestCase):
    def _recorder(self):
        from alisdr.config import RecordingConfig
        from alisdr.recorder import Recorder
        root = Path(tempfile.mkdtemp(dir=_HOME))
        rec = Recorder(RecordingConfig(enabled=True, output_dir=str(root)), 12500)
        rec.start_session()
        rec.begin_transmission(131_000_000)
        return rec

    def test_trailing_silence_is_dropped_but_a_mid_gap_is_kept(self) -> None:
        import numpy as np
        rec = self._recorder()
        tone, quiet = np.full(100, 0.5, dtype=np.float32), np.zeros(100, dtype=np.float32)
        rec.write_audio(tone)
        rec.write_audio(quiet, real=False)
        rec.write_audio(tone)
        rec.write_audio(quiet, real=False)
        path = rec.end_transmission()
        import wave
        with wave.open(str(path)) as w:
            self.assertEqual(w.getnframes(), 300)

    def test_abort_after_a_write_error_deletes_the_file_and_later_writes_are_noops(self) -> None:
        import numpy as np
        rec = self._recorder()
        path = Path(rec.current_path)
        rec.write_audio(np.full(100, 0.5, dtype=np.float32))
        rec.abort()
        self.assertFalse(path.exists())
        rec.write_audio(np.full(100, 0.5, dtype=np.float32))  # must not raise
        self.assertIsNone(rec.end_transmission())

    def test_a_failing_header_patch_on_close_does_not_raise(self) -> None:
        import numpy as np
        rec = self._recorder()
        rec.write_audio(np.full(100, 0.5, dtype=np.float32))

        class Broken:
            def close(self) -> None:
                raise OSError(28, "No space left on device")
        rec._wav = Broken()
        rec.end_transmission()  # a full disk is not an exception for the caller


class LevelingTest(unittest.TestCase):
    """Demodulator output level: the same loudness whatever the signal strength or modulation (gotchas 25, 57)."""
    FS, BLK = 2_400_000, 72_000   # 30 ms blocks

    def _out(self, mod, carrier_db, depth=0.6, dev=3000.0, secs=8, noise_db=-75.0, floor_db=-66.0):
        import numpy as np
        from alisdr.dsp import Demodulator
        rng = np.random.default_rng(1)
        n = int(self.FS * secs) // self.BLK * self.BLK
        t = np.arange(n) / self.FS
        env = np.clip(np.sin(2 * np.pi * 3.3 * t) + 0.2, 0, None) ** 1.5    # syllables
        v = (np.sin(2 * np.pi * 500 * t) + 0.6 * np.sin(2 * np.pi * 1200 * t + 1)) * env
        v /= np.abs(v).max()
        amp = 10 ** (carrier_db / 20)
        shift = 2 * np.pi * 5000 * t
        iq = amp * (1 + depth * v) * np.exp(1j * shift) if mod.value == "AM" else amp * np.exp(1j * (shift + 2 * np.pi * np.cumsum(dev * v) / self.FS))
        iq = iq + 10 ** (noise_db / 20) / np.sqrt(2) * (rng.standard_normal(n) + 1j * rng.standard_normal(n))
        iq = iq.astype(np.complex64)
        d = Demodulator(self.FS, 12500)
        d.carrier_floor = 10 ** (floor_db / 20)
        return d, np.concatenate([d.demod(iq[i:i + self.BLK], mod, 5000.0) for i in range(0, n, self.BLK)])

    @staticmethod
    def _speech_db(out, a, b):
        import numpy as np
        seg = out[int(a * 12500):int(b * 12500)]
        rms = np.sqrt((seg[:seg.size // 375 * 375].reshape(-1, 375) ** 2).mean(axis=1))
        db = 20 * np.log10(rms + 1e-9)
        return float(np.percentile(db[db > -55], 90))

    def test_am_level_does_not_depend_on_the_carrier(self) -> None:
        from alisdr.models import Modulation
        # The recordings from the receiver differed by 27 dB inside the airband alone (distance).
        levels = [self._speech_db(self._out(Modulation.AM, db)[1], 1, 8) for db in (-60, -45, -30, -15)]
        self.assertLess(max(levels) - min(levels), 1.0, levels)

    def test_weak_and_strong_voices_end_up_equally_loud(self) -> None:
        from alisdr.models import Modulation
        cases = [(Modulation.AM, dict(carrier_db=-50, depth=0.15)), (Modulation.AM, dict(carrier_db=-30, depth=0.9)),
                 (Modulation.NFM, dict(carrier_db=-40, dev=600.0)), (Modulation.NFM, dict(carrier_db=-20, dev=5000.0))]
        levels = [self._speech_db(self._out(mod, **kw)[1], 4, 8) for mod, kw in cases]
        self.assertLess(max(levels) - min(levels), 4.0, levels)    # was ~24 dB between AM and NFM

    def test_a_loud_burst_never_clips(self) -> None:
        import numpy as np
        from alisdr.models import Modulation
        _, out = self._out(Modulation.NFM, -20, dev=9000.0, secs=3)
        self.assertLessEqual(float(np.abs(out).max()), 1.0)

    def test_pauses_are_not_pumped_up(self) -> None:
        """Speech, then a bare carrier (the noise between words): the gain must not climb and the noise stays quiet."""
        import numpy as np
        from alisdr.dsp import Demodulator
        from alisdr.models import Modulation
        d, speech = self._out(Modulation.AM, -40, secs=3)
        gain = d._agc_gain
        n = int(self.FS * 3) // self.BLK * self.BLK
        rng = np.random.default_rng(2)
        iq = (10 ** (-40 / 20) * np.exp(2j * np.pi * 5000 * np.arange(n) / self.FS)
              + 10 ** (-75 / 20) / np.sqrt(2) * (rng.standard_normal(n) + 1j * rng.standard_normal(n))).astype(np.complex64)
        pause = np.concatenate([d.demod(iq[i:i + self.BLK], Modulation.AM, 5000.0) for i in range(0, n, self.BLK)])
        self.assertLess(d._agc_gain, gain * 1.5)
        self.assertLess(self._rms_db(pause[-12500:]), self._speech_db(speech, 1, 3) - 30)    # measured: 50 dB below the speech

    @staticmethod
    def _rms_db(x):
        import numpy as np
        return float(20 * np.log10(np.sqrt(np.mean(x * x)) + 1e-9))

    def test_a_rf_gain_step_keeps_the_am_level(self) -> None:
        """SoftwareAgc steps the dongle's gain: the audio must not jump (notify_rf_gain_change)."""
        import numpy as np
        from alisdr.models import Modulation
        d, _ = self._out(Modulation.AM, -40, secs=3)
        n = int(self.FS * 3) // self.BLK * self.BLK
        t = np.arange(n) / self.FS
        env = np.clip(np.sin(2 * np.pi * 3.3 * t) + 0.2, 0, None) ** 1.5
        v = (np.sin(2 * np.pi * 500 * t) + 0.6 * np.sin(2 * np.pi * 1200 * t + 1)) * env
        iq = (2.0 * 10 ** (-40 / 20) * (1 + 0.6 * v / np.abs(v).max()) * np.exp(2j * np.pi * 5000 * t)).astype(np.complex64)
        d.notify_rf_gain_change(2.0)
        out = np.concatenate([d.demod(iq[i:i + self.BLK], Modulation.AM, 5000.0) for i in range(0, n, self.BLK)])
        self.assertLess(abs(self._speech_db(out, 0, 1) - self._speech_db(out, 2, 3)), 2.0)


if __name__ == "__main__":
    unittest.main()
