# library-manager

Cross-source deduplication, quarantine cleanup, embedded-artwork
normalization, and MusicBrainz tagging for the shared `library/music/`.
Dedup catches the same song downloaded from more than one source (Apple
Music + YouTube Music, say) and collapses it down to one canonical
file. Root workspace member.

## How dedup works

1. `scan_library` walks `--library-root`, reading each file's own
   `source`/`source_id`/`isrc` tags (written by every fetcher at
   download time) — files missing these tags are skipped, not errored
   on (distinguishes "ours" from something you dropped in manually).
2. `find_duplicate_groups` groups tracks that are the same song from
   *different* sources: exact ISRC match first, falling back to fuzzy
   `artist + title` matching (`--fuzzy-threshold`, default 92) for
   tracks with no ISRC. Same-source tracks are never grouped against
   each other.
3. For each group, the highest-fidelity copy is kept
   (`FIDELITY_ORDER = apple_music > spotify > ytmusic`) and every other
   copy is moved to `library_root/.duplicates/<source>/<source_id><ext>`
   — not deleted outright. Every given profile's state db gets its
   `local_path` for that track repointed at the canonical file, and
   every `.m3u8` referencing the moved path is rewritten to point at
   canonical instead.
4. `cleanup-duplicates` is the separate, later pass that actually
   deletes quarantined files — only once they've sat in `.duplicates/`
   past `--older-than-days` (default 14), giving a grace period to
   notice and undo a bad dedup decision before it's permanent.

## Usage

```bash
# Find + quarantine cross-source duplicates. --state-dir globs every
# *.sqlite under it, so one pass updates every profile sharing this
# library at once.
uv run library-manager dedup \
    --library-root library/music \
    --playlists-root library/playlists \
    --state-dir state \
    --fuzzy-threshold 92.0

# Permanently delete quarantined files past the grace period.
uv run library-manager cleanup-duplicates \
    --library-root library/music \
    --older-than-days 14 \
    --dry-run   # list what would be removed without touching anything

# Re-encode embedded cover art that carries markers Pillow's own
# encoder never writes (see "Artwork normalization" below).
uv run library-manager normalize-artwork --library-root library/music

# Fingerprint-match tracks against AcoustID/MusicBrainz and tag their
# recording ID (see "MusicBrainz tagging" below).
uv run library-manager tag-musicbrainz \
    --library-root library/music \
    --acoustid-api-key-file config/secrets/acoustid_api_key.json
```

## Artwork normalization

Found live (2026-08-25): a real track's embedded JPEG cover art carried
a DRI (Define Restart Interval) marker plus an APP13/Photoshop segment
— consistent with having been processed through Photoshop or similar
tooling — and reliably broke on-device album art rendering on a real
iPod Classic test unit, confirmed independent of total library size and
of image dimensions (re-encoding at the *same* resolution fixed it just
as well as shrinking it did, isolating the fix to "re-encode" rather
than "resize"). The marker alone isn't a usable predictor of which
tracks are actually affected — the large majority of a real library
carries it, most rendering fine — so `normalize_track_artwork`
(`artwork.py`) re-encodes through Pillow (which never writes these
markers) unconditionally for any track that shows one, rather than
trying to guess further which specific files are actually broken. See
`notes.md`, 2026-08-25, for the full investigation.

Self-limiting on repeat runs: once re-encoded, a track's art no longer
carries any of the flagged markers, so later passes skip it without
even decoding it — safe to run over the whole library on every
scheduler tick without repeated lossy recompression.

## MusicBrainz tagging

`library_manager/musicbrainz.py` fingerprints each track via `fpcalc`
(chromaprint — the same binary sync-orchestrator already depends on,
for vcsync's own unrelated device-diffing fingerprint cache), looks it
up against the [AcoustID](https://acoustid.org/) API, and tags the
result using the same tag Picard writes
(`----:com.apple.iTunes:MusicBrainz Track Id` on MP4,
`TXXX:MusicBrainz Release Track Id` on MP3) so other tagging tools
recognize it too. Idempotent — a track that already carries this tag is
skipped without a lookup, same "skip if known" convention as the
fetchers' own dedup tags.

Needs a free [AcoustID API key](https://acoustid.org/login) in a
`{"api_key": "..."}` file. AcoustID rate-limits to roughly 3 requests/
second, so tagging an existing library for the first time is slow —
run the CLI command above by hand once for that initial backfill
before turning on automatic scheduling below.

The written MBID also feeds `sync-orchestrator`'s ListenBrainz
scrobbling, which reads it back via `vcsync`'s `PCTrack.mbid` to attach
a `recording_mbid` to each scrobble — see
`services/sync-orchestrator/README.md`.

## Automatic scheduling

All four commands also run automatically as a post-step in
`fetch-scheduler`'s tick, whenever any profile actually fetches — see
`config/global.yaml`'s `library_manager.dedup_enabled`/
`cleanup_enabled`/`normalize_artwork_enabled`/`musicbrainz_enabled` and
`services/fetch-scheduler/README.md`. No separate schedule of their
own; toggling these booleans is the only config needed, the CLI above
stays available for manual/ad hoc runs on top of that.

## Known gap

Dedup only scans one `--library-root` — it has no visibility into a
separate, pre-existing personal library mounted via a profile's
`external_library` config (see `sync-orchestrator/README.md`), so a
duplicate that exists between the managed library and an external one
won't be caught. Not yet fixed — see `notes.md`.
