import json
import shutil
import subprocess
from pathlib import Path

import pytest

from library_manager import musicbrainz
from library_manager.musicbrainz import (
    MusicBrainzTagError,
    fingerprint_track,
    load_acoustid_api_key,
    lookup_recording_mbid,
    read_mbid,
    tag_library_with_musicbrainz,
    write_mbid,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _copy(tmp_path: Path, name: str, dest_name: str | None = None) -> Path:
    dest = tmp_path / (dest_name or name)
    shutil.copyfile(FIXTURES / name, dest)
    return dest


def test_write_then_read_mbid_roundtrip_m4a(tmp_path: Path):
    path = _copy(tmp_path, "untagged.m4a")
    assert read_mbid(path) is None
    write_mbid(path, "11111111-2222-3333-4444-555555555555")
    assert read_mbid(path) == "11111111-2222-3333-4444-555555555555"


def test_write_then_read_mbid_roundtrip_mp3(tmp_path: Path):
    path = _copy(tmp_path, "tagged.mp3")
    assert read_mbid(path) is None
    write_mbid(path, "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    assert read_mbid(path) == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def test_fingerprint_track_parses_fpcalc_json(monkeypatch, tmp_path: Path):
    path = _copy(tmp_path, "tagged.m4a")

    def fake_run(cmd, capture_output, text):
        assert cmd[0] == "fpcalc"
        assert cmd[1] == "-json"
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"duration": 123, "fingerprint": "AQAD...fake"}), stderr=""
        )

    monkeypatch.setattr(musicbrainz.subprocess, "run", fake_run)
    duration, fingerprint = fingerprint_track("fpcalc", path)
    assert duration == 123
    assert fingerprint == "AQAD...fake"


def test_fingerprint_track_raises_on_fpcalc_failure(monkeypatch, tmp_path: Path):
    path = _copy(tmp_path, "tagged.m4a")

    def fake_run(cmd, capture_output, text):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="decode error")

    monkeypatch.setattr(musicbrainz.subprocess, "run", fake_run)
    with pytest.raises(MusicBrainzTagError, match="decode error"):
        fingerprint_track("fpcalc", path)


class _FakeResponse:
    def __init__(self, body: dict):
        self._body = json.dumps(body).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_lookup_recording_mbid_returns_highest_scoring_match(monkeypatch):
    body = {
        "status": "ok",
        "results": [
            {"id": "low", "score": 0.4, "recordings": [{"id": "low-mbid"}]},
            {"id": "high", "score": 0.95, "recordings": [{"id": "high-mbid"}]},
        ],
    }
    monkeypatch.setattr(
        musicbrainz.urllib.request, "urlopen", lambda req, timeout: _FakeResponse(body)
    )
    assert lookup_recording_mbid("fp", 100, "key") == "high-mbid"


def test_lookup_recording_mbid_returns_none_when_no_recordings(monkeypatch):
    body = {"status": "ok", "results": [{"id": "x", "score": 0.9, "recordings": []}]}
    monkeypatch.setattr(
        musicbrainz.urllib.request, "urlopen", lambda req, timeout: _FakeResponse(body)
    )
    assert lookup_recording_mbid("fp", 100, "key") is None


def test_lookup_recording_mbid_raises_on_bad_status(monkeypatch):
    body = {"status": "error", "error": {"message": "invalid fingerprint"}}
    monkeypatch.setattr(
        musicbrainz.urllib.request, "urlopen", lambda req, timeout: _FakeResponse(body)
    )
    with pytest.raises(MusicBrainzTagError):
        lookup_recording_mbid("fp", 100, "key")


def test_load_acoustid_api_key_reads_json_field(tmp_path: Path):
    key_path = tmp_path / "acoustid.json"
    key_path.write_text(json.dumps({"api_key": "shhh"}))
    assert load_acoustid_api_key(key_path) == "shhh"


def test_load_acoustid_api_key_raises_when_missing(tmp_path: Path):
    with pytest.raises(MusicBrainzTagError):
        load_acoustid_api_key(tmp_path / "missing.json")


def test_tag_library_with_musicbrainz_skips_already_tagged_and_tags_the_rest(
    monkeypatch, tmp_path: Path
):
    music_root = tmp_path / "music"
    music_root.mkdir()
    already_tagged = _copy(tmp_path, "tagged.m4a", "music/already.m4a")
    write_mbid(already_tagged, "existing-mbid")
    untagged = _copy(tmp_path, "untagged.m4a", "music/new.m4a")

    monkeypatch.setattr(musicbrainz, "find_fpcalc", lambda: "fpcalc")
    monkeypatch.setattr(
        musicbrainz, "fingerprint_track", lambda fpcalc_path, path: (180, "fake-fp")
    )
    monkeypatch.setattr(
        musicbrainz, "lookup_recording_mbid", lambda fp, duration, key: "new-mbid"
    )

    result = tag_library_with_musicbrainz(music_root, acoustid_api_key="key")

    assert result.scanned == 2
    assert result.already_tagged == 1
    assert result.tagged == [untagged]
    assert read_mbid(untagged) == "new-mbid"
    assert read_mbid(already_tagged) == "existing-mbid"


def test_tag_library_with_musicbrainz_dry_run_does_not_write(monkeypatch, tmp_path: Path):
    music_root = tmp_path / "music"
    music_root.mkdir()
    untagged = _copy(tmp_path, "untagged.m4a", "music/new.m4a")

    monkeypatch.setattr(musicbrainz, "find_fpcalc", lambda: "fpcalc")
    monkeypatch.setattr(
        musicbrainz, "fingerprint_track", lambda fpcalc_path, path: (180, "fake-fp")
    )
    monkeypatch.setattr(
        musicbrainz, "lookup_recording_mbid", lambda fp, duration, key: "new-mbid"
    )

    result = tag_library_with_musicbrainz(music_root, acoustid_api_key="key", dry_run=True)

    assert result.tagged == [untagged]
    assert read_mbid(untagged) is None


def test_tag_library_with_musicbrainz_records_no_match(monkeypatch, tmp_path: Path):
    music_root = tmp_path / "music"
    music_root.mkdir()
    untagged = _copy(tmp_path, "untagged.m4a", "music/new.m4a")

    monkeypatch.setattr(musicbrainz, "find_fpcalc", lambda: "fpcalc")
    monkeypatch.setattr(
        musicbrainz, "fingerprint_track", lambda fpcalc_path, path: (180, "fake-fp")
    )
    monkeypatch.setattr(musicbrainz, "lookup_recording_mbid", lambda fp, duration, key: None)

    result = tag_library_with_musicbrainz(music_root, acoustid_api_key="key")

    assert result.no_match == [untagged]
    assert result.tagged == []


def test_tag_library_with_musicbrainz_records_failures(monkeypatch, tmp_path: Path):
    music_root = tmp_path / "music"
    music_root.mkdir()
    untagged = _copy(tmp_path, "untagged.m4a", "music/new.m4a")

    monkeypatch.setattr(musicbrainz, "find_fpcalc", lambda: "fpcalc")

    def boom(fpcalc_path, path):
        raise MusicBrainzTagError("fpcalc exploded")

    monkeypatch.setattr(musicbrainz, "fingerprint_track", boom)

    result = tag_library_with_musicbrainz(music_root, acoustid_api_key="key")

    assert result.failures == [(untagged, "fpcalc exploded")]
