from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from audiobook_manager.merge import find_ffmpeg, find_ffprobe, probe_duration_seconds


class BeetsImportError(Exception):
    pass


_BEETS_CONFIG_TEMPLATE = """\
directory: {directory}
library: {library_db}
import:
  move: yes
  # Real, confirmed-live imports were getting stuck in staging needing a
  # manual metadata.yml every time Audible's search didn't turn up a
  # near-exact title/author match -- often just messy real-world release
  # naming (site tags, narrator/release-group noise merge.py now strips
  # before searching), not a genuinely wrong/ambiguous book. `asis`
  # means an import that still isn't a strong match after that cleanup
  # (and after loosening match.strong_rec_thresh below) lands in the
  # library anyway, using whatever title/artist/album tags are already
  # on the merged file, instead of sitting unimported forever. See
  # notes.md.
  quiet_fallback: asis
plugins: audible edit fromfilename scrub
paths:
  "albumtype:audiobook series_name::.+ series_position::.+": $albumartist/%ifdef{{series_name}}/%ifdef{{series_position}} - $album%aunique{{}}/$track - $title
  "albumtype:audiobook series_name::.+": $albumartist/%ifdef{{series_name}}/$album%aunique{{}}/$track - $title
  "albumtype:audiobook": $albumartist/$album%aunique{{}}/$track - $title
  default: $albumartist/$album%aunique{{}}/$track - $title
musicbrainz:
  enabled: no
match:
  # beets' own default (0.04) is tight enough that real Audible matches
  # with only minor differences from the search query (a dropped
  # subtitle, narrator name folded into the title, punctuation) score as
  # "medium" rather than "strong" and get skipped in quiet mode instead
  # of auto-applied. Loosened deliberately, matching this project's
  # existing bias elsewhere toward a decisive unattended pipeline over a
  # more cautious one that needs hand-holding (see auto-sync's own
  # "always --allow-removals, no opt-out" design) -- the real risk this
  # trades away is an occasional wrong-book auto-accept, judged less bad
  # than every noisily-named real capture needing a manual metadata.yml
  # retry. See notes.md.
  strong_rec_thresh: 0.15
audible:
  match_chapters: true
  data_source_mismatch_penalty: 0.0
  fetch_art: true
  include_narrator_in_artists: true
  write_description_file: true
  write_reader_file: true
  region: us
"""


def find_beet() -> str:
    path = shutil.which("beet")
    if not path:
        raise BeetsImportError("beet not found on PATH (beets-audible not installed?)")
    return path


def build_beets_config_text(*, audiobooks_root: Path, beets_db_path: Path) -> str:
    return _BEETS_CONFIG_TEMPLATE.format(
        directory=audiobooks_root, library_db=beets_db_path
    )


def write_beets_config(
    config_dir: Path | str, *, audiobooks_root: Path, beets_db_path: Path
) -> Path:
    config_dir = Path(config_dir)
    config_dir.mkdir(parents=True, exist_ok=True)
    config_path = config_dir / "config.yaml"
    config_path.write_text(
        build_beets_config_text(
            audiobooks_root=audiobooks_root, beets_db_path=beets_db_path
        )
    )
    return config_path


@dataclass
class BeetsImportResult:
    imported: bool
    imported_paths: list[Path] = field(default_factory=list)
    synthetic_chapters_added: list[Path] = field(default_factory=list)
    stdout: str = ""
    stderr: str = ""


def _existing_item_paths(beets_db_path: Path, audiobooks_root: Path) -> dict[int, str]:
    """Real bug, confirmed live: Library(str(beets_db_path)) with no
    explicit directory= falls back to beets' own global config (this
    machine had a real, pre-existing personal beets config with
    directory: ~/Music from unrelated use) -- some of Item.path's
    resolution depends on the Library's *currently active* directory
    setting, not just the raw bytes stored in the db, so reading the
    same db without this project's own directory produced silently
    wrong absolute paths (e.g. ~/Music/Author/... instead of the real
    ~/Music/music-stack/library/audiobooks/Author/...) for existing
    items. The actual `beet import` subprocess below is unaffected --
    it always runs with BEETSDIR set to this project's own isolated
    config -- only this separate, in-process post-import diff read was
    exposed to the ambient global config. See notes.md."""
    if not beets_db_path.is_file():
        return {}
    from beets.library import Library

    lib = Library(str(beets_db_path), directory=str(audiobooks_root))
    return {
        item.id: (
            item.path.decode("utf-8") if isinstance(item.path, bytes) else str(item.path)
        )
        for item in lib.items()
    }


def _probe_chapter_count(ffprobe_path: str, path: Path) -> int:
    result = subprocess.run(
        [ffprobe_path, "-v", "error", "-show_chapters", "-of", "csv=p=0", str(path)],
        capture_output=True,
        text=True,
    )
    stdout = result.stdout.strip()
    return len(stdout.splitlines()) if stdout else 0


def _format_chapter_timestamp(seconds: float) -> str:
    total = int(seconds)
    return f"{total // 3600:02d}:{(total % 3600) // 60:02d}:{total % 60:02d}"


def build_interval_ffmetadata(duration_seconds: float, *, interval_seconds: int = 1800) -> str:
    """One [CHAPTER] block every interval_seconds, titled with its own
    start timestamp (HH:MM:SS) -- the fallback used when a merged .m4b
    has neither a real per-part breakdown (merge.py's own multi-part
    concat) nor Audible's real table of contents (beets-audible's
    match_chapters, when it found a confident match). No global
    title=/artist= tags here: the caller maps only this file's chapters
    in (`-map_chapters`), not its metadata, so it never clobbers the
    real tags beets-audible already wrote."""
    lines = [";FFMETADATA1"]
    start = 0.0
    while start < duration_seconds:
        end = min(start + interval_seconds, duration_seconds)
        lines += [
            "[CHAPTER]",
            "TIMEBASE=1/1000",
            f"START={round(start * 1000)}",
            f"END={round(end * 1000)}",
            f"title={_format_chapter_timestamp(start)}",
            "",
        ]
        start = end
    return "\n".join(lines)


def inject_interval_chapters_if_missing(
    m4b_path: Path | str,
    *,
    ffmpeg_path: str,
    ffprobe_path: str,
    interval_seconds: int = 1800,
) -> bool:
    """If m4b_path has no embedded chapters at all, remuxes in synthetic
    ones every interval_seconds (default 30min), each titled with its
    own start timestamp. A no-op (returns False, no write) if the file
    already has any chapters -- this never overwrites a real breakdown,
    whether from merge.py's per-part concat or beets-audible's own
    Audible-sourced match_chapters. `-c copy` (no re-encode) and
    `-map_metadata 0` (from the real file, not the synthetic ffmetadata
    input, which carries none) keep every existing tag/cover-art stream
    untouched -- only the chapter atom changes."""
    m4b_path = Path(m4b_path)
    if _probe_chapter_count(ffprobe_path, m4b_path) > 0:
        return False

    duration = probe_duration_seconds(ffprobe_path, m4b_path)
    meta_text = build_interval_ffmetadata(duration, interval_seconds=interval_seconds)

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        meta_path = tmp_path / "chapters.txt"
        meta_path.write_text(meta_text)
        remuxed_path = tmp_path / m4b_path.name

        result = subprocess.run(
            [
                ffmpeg_path, "-y", "-v", "error",
                "-i", str(m4b_path),
                "-f", "ffmetadata", "-i", str(meta_path),
                "-map", "0",
                "-map_metadata", "0",
                "-map_chapters", "1",
                "-c", "copy",
                str(remuxed_path),
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise BeetsImportError(
                f"ffmpeg chapter-injection failed on {m4b_path}: {result.stderr}"
            )
        shutil.move(str(remuxed_path), str(m4b_path))
    return True


def import_audiobook(
    source_dir: Path | str,
    *,
    audiobooks_root: Path | str,
    beets_db_path: Path | str,
    beets_config_dir: Path | str,
    progress_callback: Callable[[str], None] | None = None,
) -> BeetsImportResult:
    """Runs `beet import -q <source_dir>` against a project-managed,
    freshly-regenerated config (BEETSDIR-isolated from any real user beets
    install on the host), then verifies success by diffing
    beets.library.Library's item set before/after -- NOT by parsing
    beet's stdout, which isn't a stable contract (matches this codebase's
    convention of only checking subprocess returncode).

    `progress_callback`, if given, is called once before the (single,
    blocking) `beet import` subprocess starts -- `-q` suppresses beets'
    own per-track output, and there's no per-item hook to report finer-
    grained progress through, so this is one "this may take a while"
    message covering the real-network Audible/Audnex lookup inside it,
    not a live progress bar. See merge.merge_parts_to_m4b's matching
    param for the same reasoning applied to the ffmpeg half of the
    pipeline."""
    beet_path = find_beet()
    source_dir = Path(source_dir).resolve()
    audiobooks_root = Path(audiobooks_root).resolve()
    beets_db_path = Path(beets_db_path).resolve()
    beets_config_dir = Path(beets_config_dir).resolve()

    config_path = write_beets_config(
        beets_config_dir, audiobooks_root=audiobooks_root, beets_db_path=beets_db_path
    )

    before = _existing_item_paths(beets_db_path, audiobooks_root)
    if progress_callback is not None:
        progress_callback(
            "tagging via beets-audible (looking up on Audible -- may take a while)..."
        )
    result = subprocess.run(
        [beet_path, "-c", str(config_path), "import", "-q", str(source_dir)],
        capture_output=True,
        text=True,
        env={**os.environ, "BEETSDIR": str(beets_config_dir)},
    )
    if result.returncode != 0:
        raise BeetsImportError(
            f"beet import exited {result.returncode}\n{result.stdout}\n{result.stderr}"
        )

    after = _existing_item_paths(beets_db_path, audiobooks_root)
    new_ids = after.keys() - before.keys()
    if progress_callback is not None:
        progress_callback(
            f"beets-audible finished: {len(new_ids)} file(s) imported"
            if new_ids
            else "beets-audible finished: could not confidently match this book"
        )

    imported_paths = [Path(after[i]) for i in new_ids]
    synthetic_chapters_added: list[Path] = []
    m4b_paths = [p for p in imported_paths if p.suffix.lower() == ".m4b"]
    if m4b_paths:
        ffmpeg_path = find_ffmpeg()
        ffprobe_path = find_ffprobe()
        for path in m4b_paths:
            if inject_interval_chapters_if_missing(
                path, ffmpeg_path=ffmpeg_path, ffprobe_path=ffprobe_path
            ):
                synthetic_chapters_added.append(path)
                if progress_callback is not None:
                    progress_callback(
                        f"no chapters found in {path.name} -- inserted 30min interval markers"
                    )

    return BeetsImportResult(
        imported=bool(new_ids),
        imported_paths=imported_paths,
        synthetic_chapters_added=synthetic_chapters_added,
        stdout=result.stdout,
        stderr=result.stderr,
    )


def verify_audiobook_classification(m4b_path: Path | str, ffprobe_path: str) -> list[str]:
    """Post-import sanity check closing the loop back to iOpenPod's
    stik==2 audiobook-classification rule. Non-fatal -- returns warning
    strings, doesn't raise."""
    from mutagen.mp4 import MP4

    m4b_path = Path(m4b_path)
    warnings: list[str] = []
    audio = MP4(str(m4b_path))
    if audio.get("stik") != [2]:
        warnings.append(
            f"stik atom is {audio.get('stik')!r}, not [2] -- "
            "iOpenPod may not classify this as an audiobook"
        )
    if _probe_chapter_count(ffprobe_path, m4b_path) == 0:
        warnings.append(
            "no chapters found in final .m4b -- inject_interval_chapters_if_missing "
            "should have caught this; investigate if seen"
        )
    return warnings
