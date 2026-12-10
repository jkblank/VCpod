# Changelog

User-facing changes worth knowing about before pulling an update —
especially breaking ones. This project doesn't use version numbers or
tags, so entries are dated instead. For the full day-to-day development
history (bugs found/fixed, investigations, design decisions), see
`notes.md`; this file is just the subset that could actually affect
someone else running this repo.

## 2026-12-10

- **MusicBrainz tagging + ListenBrainz scrobbling**, both opt-in. New
  `library-manager tag-musicbrainz` fingerprint-matches tracks against
  AcoustID and tags their MusicBrainz recording ID (`global.yaml`:
  `library_manager.musicbrainz_enabled` + `musicbrainz_acoustid_api_key_file`,
  needs a free AcoustID API key). New per-profile
  `sync.scrobble.listenbrainz.enabled` + `.token_file` submits real
  on-device listens to ListenBrainz after every sync (needs a
  ListenBrainz user token, no OAuth) — and carries the recording's MBID
  along when a track has already been tagged. See `README.md`'s new
  "MusicBrainz tagging + ListenBrainz scrobbling" section and
  `alice.yaml`/`global.yaml`'s own comments for setup.

## 2026-12-08

- **Audiobooks imported with no chapters now get fallback chapter
  markers automatically** — synthetic ones every 30 minutes, titled by
  timestamp, when there's no real per-part breakdown and no confident
  Audible match to pull real chapters from. Gives a chapterless import
  usable seek points / playback-resume anchors instead of one giant
  unbookmarkable blob. See `notes.md`.

## 2026-12-07

- **iPod Nano 6th/7th-gen is now a supported sync target**, alongside
  the existing click-wheel iPods — no config changes needed, just plug
  one in. Fixed one real-device detection bug
  (`sync_orchestrator/device.py::is_ipod_mount`); the HASHAB-signed
  SQLite-library write path itself was already implemented in `vcsync`
  and is now live-verified on real hardware. See `notes.md`.

## 2026-11-20

- **Podcasts: you can now search for and download a single episode of a
  show you aren't subscribed to.** New "Search" tab on the web GUI's
  Podcasts screen — needs no Pocket Casts login at all. See
  `services/podcast-manager/README.md`.

## 2026-09-02

### Breaking

- **`music-stack sync` is now `music-stack fetch`.** Same command, same
  flags, same behavior — only the subcommand name changed, to stop it
  reading as the same operation as `sync-orchestrator sync`/`full-sync`
  (which write to a connected iPod; `music-stack ...` never does — it
  only fetches from streaming sources into the local library). Any saved
  invocation (a script, a cron entry, a scheduled task) using
  `music-stack sync ...` will fail with an unrecognized-subcommand error
  until updated to `music-stack fetch ...`. No alias was added.
  `sync-orchestrator sync`/`full-sync`/`auto-sync` are unaffected.
