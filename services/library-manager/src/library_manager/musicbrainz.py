"""Fingerprint-matches library tracks against AcoustID and tags the
result with its MusicBrainz recording ID.

Uses `fpcalc` (chromaprint) to fingerprint a file, then AcoustID's
lookup API to resolve that fingerprint to a MusicBrainz recording.
`fpcalc` is already a hard runtime dependency of sync-orchestrator
(vcsync's own unrelated FingerprintCache device-diffing), so this adds
no new kind of dependency to the project — just the same binary,
bundled into a different image.

The MBID is written using the same tag Picard uses
(MusicBrainz Track Id) so it's recognized by other tagging tools too.
This tag is also what sync-orchestrator's ListenBrainz scrobbling reads
back (via vcsync's PCTrack.mbid) to attach a recording_mbid to each
scrobble — the tag name must stay in sync between the two. See
notes.md.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from mutagen.id3 import ID3, ID3NoHeaderError, TXXX
from mutagen.mp4 import MP4, MP4FreeForm

logger = logging.getLogger(__name__)

ACOUSTID_API_ROOT = "https://api.acoustid.org/v2/lookup"
_MP4_MBID_TAG = "----:com.apple.iTunes:MusicBrainz Track Id"
_ID3_MBID_DESC = "MusicBrainz Release Track Id"

_AUDIO_SUFFIXES = {".m4a", ".mp3"}


class MusicBrainzTagError(Exception):
    pass


def find_fpcalc() -> str:
    path = shutil.which("fpcalc")
    if not path:
        raise MusicBrainzTagError("fpcalc not found on PATH (chromaprint not installed)")
    return path


def load_acoustid_api_key(path: Path | str) -> str:
    """Reads {"api_key": "..."} from a secrets file -- same convention as
    this project's other credentials files (e.g. ytmusic_oauth_client.json's
    {"client_id": ..., "client_secret": ...})."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return str(data["api_key"])
    except (OSError, json.JSONDecodeError, KeyError) as e:
        raise MusicBrainzTagError(f"could not read AcoustID API key from {path}: {e}") from e


def fingerprint_track(fpcalc_path: str, path: Path) -> tuple[int, str]:
    """Returns (duration_seconds, fingerprint) for a track, via fpcalc's
    own JSON output mode."""
    result = subprocess.run(
        [fpcalc_path, "-json", str(path)],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise MusicBrainzTagError(f"fpcalc failed on {path}: {result.stderr.strip()}")
    data = json.loads(result.stdout)
    return int(data["duration"]), str(data["fingerprint"])


def lookup_recording_mbid(
    fingerprint: str, duration: int, api_key: str, *, timeout: int = 15
) -> str | None:
    """Looks up a fingerprint against the AcoustID API and returns the
    MusicBrainz recording ID of the highest-scoring match's first
    recording, or None if nothing matched."""
    params = {
        "client": api_key,
        "fingerprint": fingerprint,
        "duration": str(duration),
        "meta": "recordings",
    }
    body = urllib.parse.urlencode(params).encode("utf-8")
    try:
        req = urllib.request.Request(ACOUSTID_API_ROOT, data=body, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError) as e:
        raise MusicBrainzTagError(f"AcoustID lookup failed: {e}") from e

    if data.get("status") != "ok":
        raise MusicBrainzTagError(f"AcoustID lookup returned status={data.get('status')!r}")

    results = sorted(data.get("results", []), key=lambda r: r.get("score", 0), reverse=True)
    for result in results:
        recordings = result.get("recordings") or []
        if recordings:
            return str(recordings[0]["id"])
    return None


def read_mbid(path: Path) -> str | None:
    suffix = path.suffix.lower()
    if suffix == ".m4a":
        audio = MP4(path)
        values = audio.get(_MP4_MBID_TAG)
        if not values:
            return None
        return bytes(values[0]).decode("utf-8") or None
    if suffix == ".mp3":
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            return None
        frames = tags.getall(f"TXXX:{_ID3_MBID_DESC}")
        return str(frames[0].text[0]) if frames else None
    return None


def write_mbid(path: Path, mbid: str) -> None:
    suffix = path.suffix.lower()
    if suffix == ".m4a":
        audio = MP4(path)
        audio[_MP4_MBID_TAG] = [MP4FreeForm(mbid.encode("utf-8"))]
        audio.save()
        return
    if suffix == ".mp3":
        try:
            tags = ID3(path)
        except ID3NoHeaderError:
            tags = ID3()
        tags.setall(f"TXXX:{_ID3_MBID_DESC}", [TXXX(desc=_ID3_MBID_DESC, text=[mbid])])
        tags.save(path)
        return
    raise MusicBrainzTagError(f"unsupported file type: {path}")


@dataclass
class MusicBrainzTagResult:
    scanned: int = 0
    already_tagged: int = 0
    tagged: list[Path] = field(default_factory=list)
    no_match: list[Path] = field(default_factory=list)
    failures: list[tuple[Path, str]] = field(default_factory=list)


def tag_library_with_musicbrainz(
    library_root: Path | str, *, acoustid_api_key: str, dry_run: bool = False
) -> MusicBrainzTagResult:
    """Walks library_root for every .m4a/.mp3 file, skips anything that
    already carries an MBID tag (idempotent — same "skip if known"
    convention as the fetchers' own dedup tags), and fingerprint-matches
    + tags the rest. A per-track failure (fpcalc error, no AcoustID
    match, network error) is caught and reported, not raised — same
    "one bad item doesn't abort the whole batch" convention as
    normalize_library_artwork/quarantine_duplicates."""
    library_root = Path(library_root)
    fpcalc_path = find_fpcalc()
    result = MusicBrainzTagResult()

    for path in sorted(library_root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in _AUDIO_SUFFIXES:
            continue
        result.scanned += 1

        if read_mbid(path) is not None:
            result.already_tagged += 1
            continue

        try:
            duration, fingerprint = fingerprint_track(fpcalc_path, path)
            mbid = lookup_recording_mbid(fingerprint, duration, acoustid_api_key)
        except MusicBrainzTagError as e:
            result.failures.append((path, str(e)))
            continue

        if mbid is None:
            result.no_match.append(path)
            continue

        if not dry_run:
            try:
                write_mbid(path, mbid)
            except MusicBrainzTagError as e:
                result.failures.append((path, str(e)))
                continue
        result.tagged.append(path)

    return result
