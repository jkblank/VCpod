from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from audiobook_manager import beets_import


def test_build_beets_config_text_substitutes_absolute_paths(tmp_path: Path) -> None:
    audiobooks_root = tmp_path / "library" / "audiobooks"
    beets_db_path = tmp_path / "state" / "beets-library.db"

    text = beets_import.build_beets_config_text(
        audiobooks_root=audiobooks_root, beets_db_path=beets_db_path
    )

    assert f"directory: {audiobooks_root}" in text
    assert f"library: {beets_db_path}" in text
    assert "plugins: audible edit fromfilename scrub" in text
    assert "region: us" in text


def test_build_beets_config_text_falls_back_to_asis_instead_of_skipping(tmp_path: Path) -> None:
    # Regression: a real import stuck needing a manual metadata.yml every
    # time Audible's search didn't turn up a near-exact match -- asis
    # means it lands in the library anyway instead of sitting unimported.
    # See notes.md.
    text = beets_import.build_beets_config_text(
        audiobooks_root=tmp_path / "library", beets_db_path=tmp_path / "library.db"
    )

    assert "quiet_fallback: asis" in text


def test_build_beets_config_text_loosens_strong_match_threshold(tmp_path: Path) -> None:
    # Regression: beets' own default (0.04) is tight enough that real
    # near-matches (a dropped subtitle, narrator folded into the title)
    # score as "medium" and get skipped in quiet mode instead of applied.
    # See notes.md.
    text = beets_import.build_beets_config_text(
        audiobooks_root=tmp_path / "library", beets_db_path=tmp_path / "library.db"
    )

    assert "strong_rec_thresh: 0.15" in text


def test_write_beets_config_creates_file(tmp_path: Path) -> None:
    config_dir = tmp_path / "beets-config"
    config_path = beets_import.write_beets_config(
        config_dir,
        audiobooks_root=tmp_path / "audiobooks",
        beets_db_path=tmp_path / "library.db",
    )

    assert config_path == config_dir / "config.yaml"
    assert config_path.is_file()


def test_import_audiobook_reports_success_when_new_item_appears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    beets_db_path = tmp_path / "state" / "beets-library.db"
    source_dir = tmp_path / "staging"
    source_dir.mkdir(parents=True)
    fake_audio = source_dir / "merged.m4b"
    fake_audio.write_bytes(b"not real audio, just a placeholder")

    monkeypatch.setattr(beets_import, "find_beet", lambda: "beet")
    # fake_audio isn't real media -- the chapter-injection fallback (a
    # separate concern, covered by its own tests) would fail probing it.
    monkeypatch.setattr(beets_import, "inject_interval_chapters_if_missing", lambda *a, **k: False)

    def fake_run(cmd, **kwargs):
        # Simulate what a real successful `beet import` would have done:
        # add one item to the library db pointing at fake_audio.
        from beets.library import Item, Library

        beets_db_path.parent.mkdir(parents=True, exist_ok=True)
        lib = Library(str(beets_db_path))
        item = Item(path=str(fake_audio).encode("utf-8"), title="The Trial")
        lib.add(item)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(beets_import.subprocess, "run", fake_run)

    result = beets_import.import_audiobook(
        source_dir,
        audiobooks_root=tmp_path / "library" / "audiobooks",
        beets_db_path=beets_db_path,
        beets_config_dir=tmp_path / "beets-config",
    )

    assert result.imported is True
    assert len(result.imported_paths) == 1
    assert result.imported_paths[0] == fake_audio


def test_import_audiobook_reports_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    beets_db_path = tmp_path / "state" / "beets-library.db"
    source_dir = tmp_path / "staging"
    source_dir.mkdir(parents=True)
    fake_audio = source_dir / "merged.m4b"
    fake_audio.write_bytes(b"not real audio, just a placeholder")

    monkeypatch.setattr(beets_import, "find_beet", lambda: "beet")
    monkeypatch.setattr(beets_import, "inject_interval_chapters_if_missing", lambda *a, **k: False)

    def fake_run(cmd, **kwargs):
        from beets.library import Item, Library

        beets_db_path.parent.mkdir(parents=True, exist_ok=True)
        lib = Library(str(beets_db_path))
        lib.add(Item(path=str(fake_audio).encode("utf-8"), title="The Trial"))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(beets_import.subprocess, "run", fake_run)

    messages: list[str] = []
    beets_import.import_audiobook(
        source_dir,
        audiobooks_root=tmp_path / "library" / "audiobooks",
        beets_db_path=beets_db_path,
        beets_config_dir=tmp_path / "beets-config",
        progress_callback=messages.append,
    )

    assert any("looking up on Audible" in m for m in messages)
    assert any("1 file(s) imported" in m for m in messages)


def test_import_audiobook_reports_skip_when_no_new_item(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    beets_db_path = tmp_path / "state" / "beets-library.db"
    source_dir = tmp_path / "staging"
    source_dir.mkdir(parents=True)

    monkeypatch.setattr(beets_import, "find_beet", lambda: "beet")

    def fake_run(cmd, **kwargs):
        # Simulate beet import -q skipping an unmatchable book: no db change.
        return subprocess.CompletedProcess(cmd, 0, stdout="Skipping.\n", stderr="")

    monkeypatch.setattr(beets_import.subprocess, "run", fake_run)

    result = beets_import.import_audiobook(
        source_dir,
        audiobooks_root=tmp_path / "library" / "audiobooks",
        beets_db_path=beets_db_path,
        beets_config_dir=tmp_path / "beets-config",
    )

    assert result.imported is False
    assert result.imported_paths == []


def test_import_audiobook_raises_on_nonzero_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(beets_import, "find_beet", lambda: "beet")

    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="boom")

    monkeypatch.setattr(beets_import.subprocess, "run", fake_run)

    with pytest.raises(beets_import.BeetsImportError):
        beets_import.import_audiobook(
            tmp_path / "staging",
            audiobooks_root=tmp_path / "library",
            beets_db_path=tmp_path / "library.db",
            beets_config_dir=tmp_path / "beets-config",
        )


def _make_synthetic_m4b(path: Path, *, duration: float = 3.0) -> Path:
    """Sine-wave .m4b with no chapters, standing in for an
    already-complete audiobook file dropped straight into the drop zone
    (same convention as test_merge.py's own helper of the same name --
    duplicated locally rather than imported cross-file)."""
    subprocess.run(
        [
            beets_import.find_ffmpeg(),
            "-y", "-v", "error",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-c:a", "aac", "-b:a", "64k",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


class TestBuildIntervalFfmetadata:
    def test_splits_into_equal_chapters_named_by_start_timestamp(self) -> None:
        text = beets_import.build_interval_ffmetadata(90, interval_seconds=30)

        assert text.count("[CHAPTER]") == 3
        assert "title=00:00:00" in text
        assert "title=00:00:30" in text
        assert "title=00:01:00" in text

    def test_last_chapter_is_shortened_to_the_real_duration(self) -> None:
        text = beets_import.build_interval_ffmetadata(40, interval_seconds=30)

        assert text.count("[CHAPTER]") == 2
        assert "START=30000" in text
        assert "END=40000" in text

    def test_formats_an_hour_plus_timestamp_correctly(self) -> None:
        text = beets_import.build_interval_ffmetadata(4000, interval_seconds=3661)

        assert "title=01:01:01" in text


class TestInjectIntervalChaptersIfMissing:
    def test_injects_chapters_into_a_chapterless_file(self, tmp_path: Path) -> None:
        m4b_path = _make_synthetic_m4b(tmp_path / "book.m4b", duration=3.0)
        ffmpeg_path = beets_import.find_ffmpeg()
        ffprobe_path = beets_import.find_ffprobe()
        assert beets_import._probe_chapter_count(ffprobe_path, m4b_path) == 0

        injected = beets_import.inject_interval_chapters_if_missing(
            m4b_path, ffmpeg_path=ffmpeg_path, ffprobe_path=ffprobe_path, interval_seconds=1
        )

        assert injected is True
        assert beets_import._probe_chapter_count(ffprobe_path, m4b_path) >= 3

    def test_does_not_touch_a_file_that_already_has_chapters(self, tmp_path: Path) -> None:
        m4b_path = _make_synthetic_m4b(tmp_path / "book.m4b", duration=3.0)
        ffmpeg_path = beets_import.find_ffmpeg()
        ffprobe_path = beets_import.find_ffprobe()
        beets_import.inject_interval_chapters_if_missing(
            m4b_path, ffmpeg_path=ffmpeg_path, ffprobe_path=ffprobe_path, interval_seconds=1
        )
        chapter_count_before = beets_import._probe_chapter_count(ffprobe_path, m4b_path)

        injected_again = beets_import.inject_interval_chapters_if_missing(
            m4b_path, ffmpeg_path=ffmpeg_path, ffprobe_path=ffprobe_path, interval_seconds=1
        )

        assert injected_again is False
        assert beets_import._probe_chapter_count(ffprobe_path, m4b_path) == chapter_count_before


def test_import_audiobook_injects_chapters_into_a_real_chapterless_m4b(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    beets_db_path = tmp_path / "state" / "beets-library.db"
    source_dir = tmp_path / "staging"
    source_dir.mkdir(parents=True)
    real_audio = _make_synthetic_m4b(source_dir / "merged.m4b", duration=3.0)

    monkeypatch.setattr(beets_import, "find_beet", lambda: "beet")

    real_run = subprocess.run

    def fake_run(cmd, **kwargs):
        if cmd[0] == "beet":
            from beets.library import Item, Library

            beets_db_path.parent.mkdir(parents=True, exist_ok=True)
            lib = Library(str(beets_db_path))
            lib.add(Item(path=str(real_audio).encode("utf-8"), title="The Trial"))
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        # ffmpeg/ffprobe calls from the chapter-injection fallback itself
        # -- let these actually run against the real synthetic file.
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(beets_import.subprocess, "run", fake_run)

    result = beets_import.import_audiobook(
        source_dir,
        audiobooks_root=tmp_path / "library" / "audiobooks",
        beets_db_path=beets_db_path,
        beets_config_dir=tmp_path / "beets-config",
    )

    assert result.synthetic_chapters_added == [real_audio]
    assert (
        beets_import._probe_chapter_count(beets_import.find_ffprobe(), real_audio) > 0
    )
