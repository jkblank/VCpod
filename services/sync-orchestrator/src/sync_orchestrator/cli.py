from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

from common.activity import ActivityEntry, record_activity, record_last_sync
from common.config import ConfigError, load_profile_config, resolve_profile_path
from common.lock import FileLock, LockTimeoutError
from common.models import ProfileConfig
from common.schedule import is_due_within, iter_fetch_targets, resolve_fetch_scope
from common.state import StateDB

from sync_orchestrator.device import (
    AmbiguousDeviceMatchError,
    DeviceNotFoundError,
    EjectError,
    eject_block_device,
    eject_device,
    find_ipod_block_devices,
    find_matching_device,
    find_matching_profile,
    iter_connected_devices,
    mount_candidate_devices,
)
from sync_orchestrator.plan_json import plan_summary, result_summary
from sync_orchestrator.rockbox_sync import RockboxSyncError, execute_rockbox_sync, plan_rockbox_sync
from sync_orchestrator.music_index import DECISION_REMOVE, DECISIONS, apply_device_decision
from sync_orchestrator.sync import SyncError, execute_sync, plan_sync, record_index_writes

logger = logging.getLogger(__name__)


def _default_music_stack_project_dir() -> str:
    """Absolute path to the sibling music-stack-cli project, derived from
    this installed package's own location rather than a CWD-relative
    guess. Confirmed live (2026-08-18): the old plain "services/music-
    stack-cli" default only worked when invoked from the repo root (true
    for auto-sync's systemd unit, whose WorkingDirectory is fixed there)
    -- every manual `sync-orchestrator sync` run this session was from
    inside services/sync-orchestrator/ instead, where that relative path
    resolves to nothing and the play-status push subprocess silently
    failed with "No such file or directory" while the device sync itself
    still reported success. Layout assumed: services/sync-orchestrator/
    src/sync_orchestrator/cli.py -> services/ is 3 parents up."""
    return str(Path(__file__).resolve().parents[3] / "music-stack-cli")


def _format_duration(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes}m{secs:02d}s"


def _fail(message: str) -> int:
    print(f"FAIL: {message}")
    return 1


def _print_plan(plan) -> None:
    print(
        f"  to_add={len(plan.to_add)} to_remove={len(plan.to_remove)} "
        f"to_update_metadata={len(plan.to_update_metadata)} "
        f"to_update_file={len(plan.to_update_file)} "
        f"to_update_artwork={len(plan.to_update_artwork)}"
    )
    if plan.to_update_artwork:
        print("  artwork changes:")
        for item in plan.to_update_artwork[:10]:
            print(f"    {item.description}")
        if len(plan.to_update_artwork) > 10:
            print(f"    ... and {len(plan.to_update_artwork) - 10} more")
    if plan.duplicates:
        # library-manager's own dedup only scans its own --library-root,
        # with no awareness of other PC folders passed via --pc-folder —
        # this is iopenpod's own fingerprint-based cross-pc_folder
        # duplicate detection (same audio content + same album = true
        # duplicate, one canonical copy kept), the real last line of
        # defense. See notes.md.
        print(f"  duplicates detected across pc_folders ({len(plan.duplicates)} group(s)):")
        for display_key, dupes in list(plan.duplicates.items())[:10]:
            print(f"    {display_key}: {len(dupes)} copies, one kept")
        if len(plan.duplicates) > 10:
            print(f"    ... and {len(plan.duplicates) - 10} more groups")
    print(
        f"  playlists_to_add={len(plan.playlists_to_add)} "
        f"playlists_to_edit={len(plan.playlists_to_edit)} "
        f"playlists_to_remove={len(plan.playlists_to_remove)}"
    )
    for p in plan.playlists_to_add:
        print(f"    + playlist: {p.get('Title') or p.get('title') or p.get('name') or p}")
    for p in plan.playlists_to_edit:
        print(f"    ~ playlist: {p.get('Title') or p.get('title') or p.get('name') or p}")
    for p in plan.playlists_to_remove:
        print(f"    - playlist: {p.get('Title') or p.get('title') or p.get('name') or p}")
    print(f"  storage: {plan.storage.format()}")
    if plan.to_remove:
        print("  tracks proposed for REMOVAL:")
        for item in plan.to_remove[:20]:
            print(f"    - {item.display_label}")
        if len(plan.to_remove) > 20:
            print(f"    ... and {len(plan.to_remove) - 20} more")
    if plan.to_add:
        print("  sample of tracks proposed for ADDITION:")
        for item in plan.to_add[:10]:
            print(f"    + {item.display_label}")
        if len(plan.to_add) > 10:
            print(f"    ... and {len(plan.to_add) - 10} more")
    if plan.to_update_metadata:
        field_counts: Counter[str] = Counter()
        for item in plan.to_update_metadata:
            field_counts.update(item.metadata_changes.keys())
        print(f"  metadata fields changing (across {len(plan.to_update_metadata)} tracks):")
        for field, count in field_counts.most_common(20):
            print(f"    {field}: {count} tracks")


def _cmd_sync(args: argparse.Namespace) -> int:
    if args.debug:
        # Surfaces playstate.py's per-track resolution logging (which
        # branch of the device-read-back -> mapping -> local-episode chain
        # a track resolved through, or where it silently dropped out) --
        # see notes.md for the investigation this was added for.
        logging.basicConfig(level=logging.DEBUG, format="%(name)s: %(message)s")

    try:
        profile = load_profile_config(args.profile)
    except ConfigError as e:
        print(f"ERROR {args.profile}")
        for line in e.errors:
            print(f"  {line}")
        return 1

    lock_path = Path(args.state_root) / f".sync_{profile.profile}.lock"
    profile_path = Path(args.profile)
    # Standard layout: config/profiles/<name>.yaml -> config_root is two
    # parents up. Only the plain `sync` command needs this derived --
    # auto-sync already has a real config_root (it discovered the profile
    # by scanning config_root/profiles/ in the first place).
    config_root = profile_path.resolve().parent.parent
    try:
        with FileLock(lock_path, timeout=args.lock_timeout):
            return _run_sync_for_profile(
                args, profile, profile_path=profile_path, config_root=config_root
            )
    except LockTimeoutError as e:
        return _fail(str(e))


def _run_sync(
    args: argparse.Namespace, profile, *, profile_path: Path, config_root: Path
) -> int:
    detach_target: list = []
    try:
        return _run_sync_body(
            args, profile, profile_path=profile_path, config_root=config_root,
            detach_target=detach_target,
        )
    finally:
        if detach_target and args.execute and not args.skip_eject:
            _detach_after_run(detach_target[0])


def _detach_after_run(device_info) -> None:
    """Ejects the iPod after a sync run, whatever its outcome. Eject used to
    happen only on the success path, so any early return (plan refused,
    backup aborted, a missing dependency) left the iPod mounted, and the
    user then unplugged it dirty -- the FAT corruption behind real repair
    sessions. eject_device already unmounts before ejecting; if it has
    already run successfully, the device is no longer mounted and this is
    a quiet no-op."""
    try:
        eject_device(device_info)
        print("Device ejected — safe to disconnect.", file=sys.stderr)
    except EjectError as e:
        if "no longer mounted" in str(e):
            return
        print(
            f"WARNING: iPod still mounted after the run; not safe to unplug: {e}",
            file=sys.stderr,
        )


def _run_sync_body(
    args: argparse.Namespace, profile, *, profile_path: Path, config_root: Path,
    detach_target: list,
) -> int:
    # full-sync/auto-sync's argparse namespaces never define --json (only
    # the plain `sync` subparser does) -- getattr, not args.json, so this
    # function still works unmodified as their shared dispatch target.
    json_mode = getattr(args, "json", False)

    def _out(message: str) -> None:
        print(message, file=sys.stderr if json_mode else sys.stdout)

    start_time = time.monotonic()
    _out(f"== Finding device for profile {profile.profile!r} "
         f"({profile.device.match_by}={profile.device.match_value!r}) ==")
    # Unlike auto-sync (udev-triggered, no desktop session guaranteed to be
    # watching), an interactive `sync`/`full-sync` invocation used to assume
    # a human had already seen the device auto-mount by their file manager
    # by the time they ran the command -- true often enough, but not when
    # the device is plugged in and this command run back-to-back (e.g. a
    # disposable testbed unit with no desktop auto-mount daemon at all,
    # confirmed live during the album-art investigation: needed a manual
    # `udisksctl mount` before nearly every retry). Best-effort, same as
    # auto-sync's own call -- an unrelated USB drive that can't be mounted
    # must never block finding the actual iPod. See notes.md.
    for block_device in mount_candidate_devices():
        _out(f"  auto-mounted {block_device}")
    try:
        device_info = find_matching_device(profile.device)
        detach_target.append(device_info)
    except DeviceNotFoundError as e:
        return _fail(str(e))
    _out(
        f"  {device_info.model_family} {device_info.generation} "
        f"({device_info.model_number}), capacity={device_info.capacity}, "
        f"path={device_info.path}"
    )

    def _report_progress(message: str) -> None:
        _out(f"  {message}")

    extra_pc_folders = tuple(args.pc_folders) if args.pc_folders else ()

    def _compute_plan():
        try:
            return plan_sync(
                device_info=device_info,
                library_root=args.library_root,
                state_root=args.state_root,
                profile=profile,
                config_root=config_root,
                extra_pc_folders=extra_pc_folders,
                skip_backup=args.skip_backup,
                skip_podcasts=args.skip_podcasts,
                progress_callback=_report_progress,
            )
        except SyncError as e:
            # A plan-phase failure (e.g. a missing system dependency like
            # fpcalc) is just as real an auto-sync outcome as an execute-phase
            # one below -- confirmed live, a real unattended auto-sync run
            # failed here and never showed up in the Activity screen at all,
            # since only the execute-phase except block (below) used to call
            # record_activity. See notes.md's 2026-09-29 entry.
            record_activity(
                args.state_root,
                ActivityEntry(
                    started_at=datetime.now(timezone.utc),
                    service="sync-orchestrator",
                    profile=profile.profile,
                    description=f"sync — plan failed: {e}",
                    duration_seconds=time.monotonic() - start_time,
                    result="error",
                ),
            )
            return _fail(str(e))

    planned = _compute_plan()
    if isinstance(planned, int):
        return planned

    for selection in planned.unresolved_selections:
        _out(f"  WARNING: external_library selection {selection!r} matched 0 files")
    for selection in planned.unresolved_audiobook_selections:
        _out(f"  WARNING: audiobooks selection {selection!r} matched 0 files")
    for selection in planned.unresolved_music_selections:
        _out(f"  WARNING: music selection {selection!r} matched 0 files")

    if planned.play_states_updated:
        _out(
            f"  {planned.play_states_updated} episode(s) with new local play state "
            "recorded (pushed to Pocket Casts below if this is a real --execute run)"
        )

    if not json_mode:
        print(f"== Plan for {profile.profile!r} ==")
        _print_plan(planned.plan)

    if not args.execute:
        if json_mode:
            print(json.dumps(plan_summary(planned)))
        else:
            print(
                "\nPLAN ONLY (no --execute passed). Review the numbers above, "
                "especially to_remove, before re-running with --execute."
            )
            print(f"  elapsed: {_format_duration(time.monotonic() - start_time)}")
        return 0

    # A selection that resolves to 0 files is almost certainly a typo'd
    # artist/album/track name (see the WARNING lines above) rather than
    # something genuinely absent — never silently execute a sync that
    # doesn't match what the profile actually asked for.
    if planned.unresolved_selections:
        return _fail(
            f"{len(planned.unresolved_selections)} external_library selection(s) "
            "matched 0 files (see WARNINGs above); refusing to execute until "
            "the profile is fixed"
        )
    if planned.unresolved_audiobook_selections:
        return _fail(
            f"{len(planned.unresolved_audiobook_selections)} audiobooks selection(s) "
            "matched 0 files (see WARNINGs above); refusing to execute until "
            "the profile is fixed"
        )
    if planned.unresolved_music_selections:
        return _fail(
            f"{len(planned.unresolved_music_selections)} music selection(s) "
            "matched 0 files (see WARNINGs above); refusing to execute until "
            "the profile is fixed"
        )

    # Hard safety gate, not just a printed warning — see
    # docs/m6-ipod-headless-recommendation.md for the near-miss that
    # motivated this: a too-narrow pc_folders list once produced a plan
    # proposing to remove every existing track, and nothing but a human
    # noticing the number stopped it from executing.
    #
    # Removals aren't always a bug though — narrowing an external_library
    # or audiobooks selection (see notes.md) intentionally proposes
    # removing whatever fell out of scope. --allow-removals is the
    # explicit, separate opt-in for that case: --execute alone still
    # refuses on any to_remove, and --allow-removals alone does nothing
    # without --execute.
    #
    # Must also cover plan.playlists_to_remove, not just plan.to_remove
    # (tracks) -- confirmed live these are two separate lists on SyncPlan,
    # and a plain --execute alone would have removed a real on-device
    # playlist with zero review step before this was added. See notes.md.
    if planned.plan.to_remove and not args.allow_removals:
        return _fail(
            f"plan proposes removing {len(planned.plan.to_remove)} track(s); "
            "refusing to execute against a real device without --allow-removals "
            "(review the removal list above first)"
        )
    if planned.plan.playlists_to_remove and not args.allow_removals:
        return _fail(
            f"plan proposes removing {len(planned.plan.playlists_to_remove)} "
            "playlist(s); refusing to execute against a real device without "
            "--allow-removals (review the removal list above first)"
        )

    if planned.seeding_required:
        if not args.allow_removals:
            return _fail(
                f"{len(planned.seeding_required)} track(s) on this iPod are not in "
                f"{profile.profile}'s index; choose remove or adopt for this device "
                "before executing"
            )
        # --allow-removals is "dangerous mode" -- the user has already opted
        # into this run touching removals, so an undecided device defaults
        # to "remove" rather than refusing outright. "remove" is the safer
        # default of the two: it only drops tracks that are still sitting
        # untouched in the library pool (recoverable by re-adding), where
        # "adopt" would silently commit them to the index forever.
        _out(
            f"  WARNING: {len(planned.seeding_required)} track(s) on this iPod "
            f"are not in {profile.profile}'s index; --allow-removals is set, so "
            "defaulting to remove for this device"
        )
        db_path = Path(args.state_root) / f"{profile.profile}.sqlite"
        with StateDB(db_path) as db:
            apply_device_decision(
                db, planned.device_key, DECISION_REMOVE, datetime.now(timezone.utc)
            )
        planned = _compute_plan()
        if isinstance(planned, int):
            return planned
        if planned.seeding_required:
            return _fail(
                "the default remove decision didn't clear the device's "
                "untracked tracks; refusing to execute"
            )
        if not json_mode:
            print(f"== Updated plan for {profile.profile!r} (defaulted to remove) ==")
            _print_plan(planned.plan)

    _out("== Executing ==")
    try:
        result, after = execute_sync(planned, progress_callback=_report_progress)
    except SyncError as e:
        record_activity(
            args.state_root,
            ActivityEntry(
                started_at=datetime.now(timezone.utc),
                service="sync-orchestrator",
                profile=profile.profile,
                description=f"sync — execute failed: {e}",
                duration_seconds=time.monotonic() - start_time,
                result="error",
            ),
        )
        return _fail(str(e))

    record_index_writes(planned)
    _out(f"  {result.summary}")
    after_count = len(after.get("mhlt", []))
    _out(f"  {after_count} tracks now on device (was {planned.before_track_count})")

    record_last_sync(args.state_root, profile.profile, datetime.now(timezone.utc))
    record_activity(
        args.state_root,
        ActivityEntry(
            started_at=datetime.now(timezone.utc),
            service="sync-orchestrator",
            profile=profile.profile,
            description=result.summary,
            duration_seconds=time.monotonic() - start_time,
            result="ok",
        ),
    )

    snapshot_note = (
        f"Backup snapshot {planned.snapshot.id}"
        if planned.snapshot is not None
        else "The most recent backup snapshot"
    )
    _out(
        f"\nPASS: wrote {result.tracks_added} track(s) to a real device. "
        f"{snapshot_note} is available for rollback if needed."
    )

    _maybe_push_play_status(args, profile, profile_path, config_root, out=_out)

    ejected = False
    if not args.skip_eject:
        # A plain filesystem unmount (the previous manual workflow)
        # leaves the USB mass-storage session logically active — the
        # iPod stays in "connected to computer" mode instead of
        # switching to charge-only, unlike what a desktop file manager's
        # eject button actually does (unmount + power off the drive).
        # See device.py/notes.md.
        try:
            eject_device(device_info)
            ejected = True
            _out("Device ejected — safe to disconnect.")
        except EjectError as e:
            _out(f"WARNING: could not eject device automatically: {e}")

    if json_mode:
        print(json.dumps(result_summary(exec_result=result, after=after, planned=planned, ejected=ejected)))
    else:
        print(f"  elapsed: {_format_duration(time.monotonic() - start_time)}")
    return 0


def _print_rockbox_plan(plan) -> None:
    print(
        f"  to_add={len(plan.to_add)} to_update={len(plan.to_update)} "
        f"to_remove={len(plan.to_remove)} "
        f"playlists_to_add={len(plan.playlists_to_add)} "
        f"playlists_to_update={len(plan.playlists_to_update)} "
        f"bytes_to_add≈{plan.bytes_to_add:,}"
    )
    if plan.to_remove:
        print("  files proposed for REMOVAL:")
        for path in plan.to_remove[:20]:
            print(f"    - {path}")
        if len(plan.to_remove) > 20:
            print(f"    ... and {len(plan.to_remove) - 20} more")
    if plan.to_add:
        print("  sample of files proposed for ADDITION:")
        for item in plan.to_add[:10]:
            print(f"    + {item.device_relative_path}")
        if len(plan.to_add) > 10:
            print(f"    ... and {len(plan.to_add) - 10} more")
    for path in plan.playlists_to_add:
        print(f"    + playlist: {path}")
    for path in plan.playlists_to_update:
        print(f"    ~ playlist: {path}")


def _run_rockbox_sync(
    args: argparse.Namespace, profile, *, profile_path: Path, config_root: Path
) -> int:
    detach_target: list = []
    try:
        return _run_rockbox_sync_body(
            args, profile, profile_path=profile_path, config_root=config_root,
            detach_target=detach_target,
        )
    finally:
        if detach_target and args.execute and not args.skip_eject:
            _detach_after_run(detach_target[0])


def _run_rockbox_sync_body(
    args: argparse.Namespace, profile, *, profile_path: Path, config_root: Path,
    detach_target: list,
) -> int:
    """Rockbox-mode sibling of _run_sync: same flags, same meaning
    (--execute/--allow-removals/--skip-backup/--skip-podcasts/--skip-eject
    all behave identically), but a plain filesystem mirror instead of an
    iTunesDB write — see rockbox_sync.py and the "Rockbox support" plan
    for why this is a separate function rather than branches sprinkled
    through _run_sync: the plan/execute return shapes genuinely differ
    (RockboxSyncPlan vs. iopenpod's SyncPlan), so sharing one function
    body would mean conditionals at nearly every line rather than one
    clean dispatch point."""
    if getattr(args, "json", False):
        return _fail(
            "--json is not yet supported in Rockbox mode (profile.sync.mode: "
            "rockbox) -- only iTunes mode has a plan_json.py counterpart today"
        )
    start_time = time.monotonic()
    print(
        f"== Finding device for profile {profile.profile!r} "
        f"({profile.device.match_by}={profile.device.match_value!r}) =="
    )
    # See _run_sync's matching comment -- same best-effort auto-mount,
    # needed just as much in Rockbox mode.
    for block_device in mount_candidate_devices():
        print(f"  auto-mounted {block_device}")
    try:
        device_info = find_matching_device(profile.device)
        detach_target.append(device_info)
    except DeviceNotFoundError as e:
        return _fail(str(e))
    print(f"  path={device_info.path} (Rockbox mode — plain file mirror, no iTunesDB)")

    if args.pc_folders:
        print("  WARNING: --pc-folder is ignored in Rockbox mode (not yet supported)")

    def _report_progress(message: str) -> None:
        print(f"  {message}")

    try:
        planned = plan_rockbox_sync(
            device_info=device_info,
            library_root=args.library_root,
            state_root=args.state_root,
            profile=profile,
            skip_backup=args.skip_backup,
            skip_podcasts=args.skip_podcasts,
            progress_callback=_report_progress,
        )
    except RockboxSyncError as e:
        # See _run_sync's matching except block -- same gap, same fix.
        record_activity(
            args.state_root,
            ActivityEntry(
                started_at=datetime.now(timezone.utc),
                service="sync-orchestrator",
                profile=profile.profile,
                description=f"sync (rockbox) — plan failed: {e}",
                duration_seconds=time.monotonic() - start_time,
                result="error",
            ),
        )
        return _fail(str(e))

    for selection in planned.unresolved_selections:
        print(f"  WARNING: external_library selection {selection!r} matched 0 files")
    for selection in planned.unresolved_audiobook_selections:
        print(f"  WARNING: audiobooks selection {selection!r} matched 0 files")
    for selection in planned.unresolved_music_selections:
        print(f"  WARNING: music selection {selection!r} matched 0 files")

    print(f"== Plan for {profile.profile!r} (Rockbox) ==")
    _print_rockbox_plan(planned.plan)

    if not args.execute:
        print(
            "\nPLAN ONLY (no --execute passed). Review the numbers above, "
            "especially to_remove, before re-running with --execute."
        )
        print(f"  elapsed: {_format_duration(time.monotonic() - start_time)}")
        return 0

    if planned.unresolved_selections:
        return _fail(
            f"{len(planned.unresolved_selections)} external_library selection(s) "
            "matched 0 files (see WARNINGs above); refusing to execute until "
            "the profile is fixed"
        )
    if planned.unresolved_audiobook_selections:
        return _fail(
            f"{len(planned.unresolved_audiobook_selections)} audiobooks selection(s) "
            "matched 0 files (see WARNINGs above); refusing to execute until "
            "the profile is fixed"
        )
    if planned.unresolved_music_selections:
        return _fail(
            f"{len(planned.unresolved_music_selections)} music selection(s) "
            "matched 0 files (see WARNINGs above); refusing to execute until "
            "the profile is fixed"
        )
    # Same safety gate as _run_sync's, just against RockboxSyncPlan's flat
    # to_remove list (media files and stale playlist files alike — see
    # rockbox_sync.plan_rockbox_sync, no separate playlist-removal list
    # needed since a dropped playlist is just another file that fell out
    # of scope).
    if planned.plan.to_remove and not args.allow_removals:
        return _fail(
            f"plan proposes removing {len(planned.plan.to_remove)} file(s); "
            "refusing to execute against a real device without --allow-removals "
            "(review the removal list above first)"
        )

    print("== Executing ==")
    try:
        result = execute_rockbox_sync(planned, progress_callback=_report_progress)
    except RockboxSyncError as e:
        record_activity(
            args.state_root,
            ActivityEntry(
                started_at=datetime.now(timezone.utc),
                service="sync-orchestrator",
                profile=profile.profile,
                description=f"sync (rockbox) — execute failed: {e}",
                duration_seconds=time.monotonic() - start_time,
                result="error",
            ),
        )
        return _fail(str(e))

    print(
        f"  added={result['added']} updated={result['updated']} "
        f"removed={result['removed']} playlists_written={result['playlists_written']}"
    )
    snapshot_note = (
        f"Backup snapshot {planned.snapshot.id}"
        if planned.snapshot is not None
        else "The most recent backup snapshot"
    )
    print(
        f"\nPASS: wrote {result['added'] + result['updated']} file(s) to a real device. "
        f"{snapshot_note} is available for rollback if needed."
    )

    record_last_sync(args.state_root, profile.profile, datetime.now(timezone.utc))
    record_activity(
        args.state_root,
        ActivityEntry(
            started_at=datetime.now(timezone.utc),
            service="sync-orchestrator",
            profile=profile.profile,
            description=(
                f"sync (rockbox) — added={result['added']} updated={result['updated']} "
                f"removed={result['removed']}"
            ),
            duration_seconds=time.monotonic() - start_time,
            result="ok",
        ),
    )

    # No Rockbox equivalent yet — Rockbox keeps its own play history in
    # .rockbox/, unreadable by this project today. Explicit no-op (with a
    # debug log) rather than a silent skip — see the "Rockbox support"
    # plan's open questions.
    if profile.sync.push_play_status_back:
        logger.debug(
            "push_play_status_back is set but has no effect in Rockbox mode "
            "(no reader for Rockbox's own play-history format yet)"
        )

    if not args.skip_eject:
        try:
            eject_device(device_info)
            print("Device ejected — safe to disconnect.")
        except EjectError as e:
            print(f"WARNING: could not eject device automatically: {e}")

    print(f"  elapsed: {_format_duration(time.monotonic() - start_time)}")
    return 0


def _run_sync_for_profile(
    args: argparse.Namespace, profile: ProfileConfig, *, profile_path: Path, config_root: Path
) -> int:
    """Single dispatch point used by every command that ends in a device
    sync (`sync`, `full-sync`, `auto-sync`) — picks iTunes vs. Rockbox
    mode off the profile itself, per common.models.SyncSettings.mode."""
    if profile.sync.mode == "rockbox":
        return _run_rockbox_sync(args, profile, profile_path=profile_path, config_root=config_root)
    return _run_sync(args, profile, profile_path=profile_path, config_root=config_root)


def _load_profiles_with_paths(directory: Path) -> list[tuple[Path, ProfileConfig]]:
    """Like common.config.load_all_profiles, but keeps each profile's
    source path alongside it — auto-sync needs the path to invoke
    `music-stack fetch --profile <path>` for its pre-fetch subprocess (see
    _maybe_pre_fetch), which load_all_profiles' plain name-keyed dict
    doesn't retain. Re-derives the same fail-fast duplicate-name check
    load_all_profiles does, rather than depending on it directly, so this
    doesn't need to parse every file twice."""
    pairs: list[tuple[Path, ProfileConfig]] = []
    seen: dict[str, Path] = {}
    for path in sorted(directory.glob("*.yaml")):
        profile = load_profile_config(path)
        if profile.profile in seen:
            raise ConfigError(
                path,
                [
                    f"duplicate profile name '{profile.profile}' "
                    f"(already defined in {seen[profile.profile]})"
                ],
            )
        seen[profile.profile] = path
        pairs.append((path, profile))
    return pairs


def _build_music_stack_fetch_cmd(
    args: argparse.Namespace,
    profile_path: Path,
    config_root: Path,
    *,
    sources: Iterable[str] = (),
    playlist_names: Iterable[str] = (),
    show_names: Iterable[str] = (),
) -> list[str]:
    """Build a `music-stack fetch` subprocess command — shared by
    _maybe_pre_fetch (auto-sync's due-soon-only pre-fetch) and
    _cmd_full_sync (an on-demand full or narrowed fetch). See
    _maybe_pre_fetch's docstring for why this is always a subprocess,
    never an in-process import."""
    cmd = [
        "uv", "run", "--project", str(args.music_stack_project_dir),
        "music-stack", "fetch",
        "--profile", str(profile_path),
        "--global-config", str(config_root / "global.yaml"),
        "--library-root", str(args.library_root),
        "--state-root", str(args.state_root),
    ]
    for source in sorted(sources):
        cmd += ["--source", source]
    for name in playlist_names:
        cmd += ["--playlist", name]
    for name in show_names:
        cmd += ["--show", name]
    return cmd


def _maybe_pre_fetch(
    args: argparse.Namespace,
    profile: ProfileConfig,
    profile_path: Path,
    config_root: Path,
    now: datetime,
) -> None:
    """If any of the matched profile's fetch targets are due within
    --pre-fetch-horizon-hours of right now, pre-fetch just those targets
    before syncing to device — so "plug in before bed" doesn't miss data
    that was about to refresh anyway. Otherwise (the common case) this is
    a no-op: auto-sync syncs whatever fetch-scheduler already put in
    library/, keeping device-plug-in fast.

    Invokes `music-stack fetch` as a subprocess rather than importing
    music_stack_cli.orchestrate.run_fetch in-process — deliberate: this
    package is kept standalone specifically so its `iopenpod` dependency
    tree never merges with anything else (same reason fetcher-spotify is
    also standalone). music-stack-cli drags in fetcher-apple/gamdl,
    fetcher-ytmusic/yt-dlp, podcast-manager — importing it here would
    relitigate that isolation for the sake of one call.
    """
    state_db_path = Path(args.state_root) / f"{profile.profile}.sqlite"
    horizon = timedelta(hours=args.pre_fetch_horizon_hours)
    targets = iter_fetch_targets(profile)

    with StateDB(state_db_path) as db:
        due_soon = [
            target
            for target in targets
            if is_due_within(
                target.schedule,
                db.get_last_fetched(target.target_type, target.target_id),
                now,
                horizon,
            )
        ]
        if not due_soon:
            return

        scope = resolve_fetch_scope(due_soon)
        print(
            f"== Pre-fetching (due within {args.pre_fetch_horizon_hours}h): "
            f"{', '.join(target.target_id for target in due_soon)} =="
        )
        cmd = _build_music_stack_fetch_cmd(
            args,
            profile_path,
            config_root,
            sources=scope.sources,
            playlist_names=scope.playlist_names or [],
            show_names=scope.show_names or [],
        )

        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.stdout:
            print(proc.stdout, end="")
        if proc.stderr:
            print(proc.stderr, end="")

        # Either way, fall through to the device sync below with whatever's
        # already local — a flaky fetch must never block the "wake up
        # synced" promise from at least syncing what's already there.
        if proc.returncode != 0:
            print(
                f"WARNING: pre-fetch failed (exit {proc.returncode}); syncing with "
                "whatever's already in library/, will retry next scheduled tick"
            )
            return

        for target in due_soon:
            db.record_fetch(target.target_type, target.target_id, now)


def _maybe_push_play_status(
    args: argparse.Namespace,
    profile: ProfileConfig,
    profile_path: Path,
    config_root: Path,
    *,
    out: Callable[[str], None] = print,
) -> None:
    """After a real device sync, push any locally-confirmed plays to
    Pocket Casts right away.

    Until 2026-08-18 this only ever happened via a human remembering to
    run the separate `podcast-manager push-play-status` command by hand
    afterward -- which, in this project's entire history, nobody ever
    had. profile.sync.push_play_status_back existed in the schema this
    whole time but was never actually read by anything (same "dead
    config field" shape as the transcode_format/artwork-format bugs
    elsewhere in notes.md) -- it's the gate here now.

    Deliberately checks the state db's actual pending_push count, not
    just this run's own play_states_updated -- confirmed live (2026-08-18)
    that gating on the latter misses anything already pending from
    before this run (a manual override, or an earlier device sync whose
    push got interrupted/lost to a race with a concurrent podcast fetch):
    the device's own "recent" play delta only exists once and is
    effectively consumed the moment a commit reads it, so a later run
    that finds nothing new on the device must still flush whatever's
    already sitting in pending_push, or that state is lost for good.

    Shells out to `music-stack fetch --source podcasts` rather than
    importing podcast_manager in-process -- same reasoning as
    _maybe_pre_fetch: keeps sync-orchestrator's dependency tree isolated
    from music-stack-cli's heavier one.

    Best-effort: a failed push must not turn an otherwise-successful
    device sync into a failure. pending_push stays set on any episode
    that didn't get pushed, so the next podcast sync (scheduled or
    manual) just retries it."""
    if not profile.sync.push_play_status_back:
        return

    state_db_path = Path(args.state_root) / f"{profile.profile}.sqlite"
    if not state_db_path.is_file():
        return
    with StateDB(state_db_path) as db:
        pending_count = len(db.list_episodes_pending_push())
    if pending_count == 0:
        return

    out(f"== Pushing {pending_count} play-state update(s) to Pocket Casts ==")
    cmd = _build_music_stack_fetch_cmd(
        args, profile_path, config_root, sources=["podcasts"]
    )
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.stdout:
        out(proc.stdout.rstrip("\n"))
    if proc.stderr:
        out(proc.stderr.rstrip("\n"))
    if proc.returncode != 0:
        out(
            f"WARNING: play-status push failed (exit {proc.returncode}); "
            "will retry on the next podcast sync"
        )


def _cmd_full_sync(args: argparse.Namespace) -> int:
    """Interactive sibling of `sync` (device-only) and `auto-sync`
    (unattended, no profile choice, always executes): one command a
    human can type to fetch + sync a chosen profile, with --profile
    accepting a bare name (resolved via resolve_profile_path) instead of
    requiring a full path, and --playlist/--show for narrowing to a
    quick partial check. Unlike auto-sync, --execute/--allow-removals
    stay plain opt-ins here — see the safety-gate comment in _run_sync
    for why that pair is deliberately never forced on."""
    if args.debug:
        logging.basicConfig(level=logging.DEBUG, format="%(name)s: %(message)s")

    config_root = Path(args.config_root)
    try:
        profile_path = resolve_profile_path(args.profile, config_root)
        profile = load_profile_config(profile_path)
    except ConfigError as e:
        print(f"ERROR {e.path}")
        for line in e.errors:
            print(f"  {line}")
        return 1

    library_root = Path(args.library_root) if args.library_root else config_root.parent / "library"
    state_root = Path(args.state_root) if args.state_root else config_root.parent / "state"
    # _run_sync/plan_sync and the fetch subprocess both read these off
    # args directly (same as every other command here) — resolve once
    # and write the concrete paths back rather than threading two more
    # parameters through everything downstream.
    args.library_root = str(library_root)
    args.state_root = str(state_root)

    lock_path = state_root / f".sync_{profile.profile}.lock"
    try:
        with FileLock(lock_path, timeout=args.lock_timeout):
            return _run_full_sync(args, profile, profile_path=profile_path, config_root=config_root)
    except LockTimeoutError as e:
        return _fail(str(e))


def _run_full_sync(
    args: argparse.Namespace, profile: ProfileConfig, *, profile_path: Path, config_root: Path
) -> int:
    print(f"== Fetching for profile {profile.profile!r} ==")
    cmd = _build_music_stack_fetch_cmd(
        args,
        profile_path,
        config_root,
        sources=args.source or (),
        playlist_names=args.playlist or (),
        show_names=args.show or (),
    )
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.stdout:
        print(proc.stdout, end="")
    if proc.stderr:
        print(proc.stderr, end="")
    if proc.returncode != 0:
        return _fail(f"fetch failed (exit {proc.returncode})")

    if args.fetch_only:
        print("Fetch complete. Skipping device sync (--fetch-only passed).")
        return 0

    return _run_sync_for_profile(args, profile, profile_path=profile_path, config_root=config_root)


def _cmd_auto_sync(args: argparse.Namespace) -> int:
    config_root = Path(args.config_root)
    try:
        profiles_with_paths = _load_profiles_with_paths(config_root / "profiles")
    except ConfigError as e:
        print(f"ERROR {e.path}")
        for line in e.errors:
            print(f"  {line}")
        return 1

    profiles = [profile for _path, profile in profiles_with_paths]
    path_by_name = {profile.profile: path for path, profile in profiles_with_paths}

    print(f"== Waiting up to {args.wait_seconds}s for a known device to connect ==")
    deadline = time.monotonic() + args.wait_seconds
    matched_profile: ProfileConfig | None = None
    last_error: Exception | None = None
    while True:
        # There's no guarantee anything has auto-mounted the device by
        # the time this runs — unlike an interactive `sync` invocation,
        # a udev-triggered run has no desktop session that's necessarily
        # watching for it (confirmed live: udisks2's own auto-mount can
        # simply not happen in this context). Best-effort every poll
        # tick rather than once: the partition may not exist yet on the
        # first tick right after the USB ADD event.
        newly_mounted = mount_candidate_devices()
        for block_device in newly_mounted:
            print(f"  auto-mounted {block_device}")
        try:
            matched_profile = find_matching_profile(profiles)
            break
        except AmbiguousDeviceMatchError as e:
            # A config bug (e.g. two profiles with the same device match)
            # — don't keep polling, surface it immediately.
            return _fail(str(e))
        except DeviceNotFoundError as e:
            last_error = e
        if time.monotonic() >= deadline:
            break
        time.sleep(args.poll_interval)

    if matched_profile is None:
        return _fail(f"no matching profile found within {args.wait_seconds}s: {last_error}")

    print(f"== Matched profile {matched_profile.profile!r} ==")
    now = datetime.now(timezone.utc)
    _maybe_pre_fetch(args, matched_profile, path_by_name[matched_profile.profile], config_root, now)

    # Unattended path: always behaves like a full `sync --execute
    # --allow-removals` run, never a more cautious partial sync — the
    # user explicitly wants "plug in before bed, wake up to everything
    # synced up as configured," including removals. No opt-out flag;
    # add one later if actually wanted, don't build it speculatively now.
    args.execute = True
    args.allow_removals = True

    lock_path = Path(args.state_root) / f".sync_{matched_profile.profile}.lock"
    try:
        with FileLock(lock_path, timeout=args.lock_timeout):
            return _run_sync_for_profile(
                args,
                matched_profile,
                profile_path=path_by_name[matched_profile.profile],
                config_root=config_root,
            )
    except LockTimeoutError as e:
        return _fail(str(e))


def _cmd_device_decision(args: argparse.Namespace) -> int:
    """Records the first-sync decision for one iPod against its profile's
    index. Run by the web GUI's device decision buttons."""
    profile_name = Path(args.profile).stem
    db_path = Path(args.state_root) / f"{profile_name}.sqlite"
    with StateDB(db_path) as db:
        try:
            covered = apply_device_decision(
                db, args.serial, args.decision, datetime.now(timezone.utc)
            )
        except ValueError as e:
            return _fail(str(e))
    print(json.dumps({"serial": args.serial, "decision": args.decision, "tracks": len(covered)}))
    return 0


def _cmd_eject(args: argparse.Namespace) -> int:
    """Ejects the connected iPod -- the web GUI's "Eject iPod" button. Finds
    the iPod through sysfs, so it works whether or not it's mounted. Refuses
    when more than one iPod is connected rather than guessing which one."""
    devices = find_ipod_block_devices()
    if not devices:
        return _fail("no iPod connected")
    if len(devices) > 1:
        return _fail(
            f"more than one iPod connected ({', '.join(devices)}); "
            "unplug all but the one to eject"
        )
    try:
        eject_block_device(devices[0])
    except EjectError as e:
        return _fail(str(e))
    print("Device ejected — safe to disconnect.")
    return 0


def _cmd_identify_device(args: argparse.Namespace) -> int:
    """Prints every currently-connected iPod's identity as JSON --
    exists for callers that need to *discover* a device's serial/
    volume_label rather than match against one already known (e.g. the
    web UI's profile-setup flow: "connect your iPod and we'll fill in
    device.match_value for you"). No profile/config-root needed, unlike
    every other command here.

    Best-effort auto-mounts first, same as sync/full-sync/auto-sync --
    skip with --no-mount for a pure read-only check.

    Progress goes to stderr, not stdout -- unlike every other command
    here, stdout is meant to be machine-parsed (the web backend shells
    out to this and reads exactly one JSON line back), so it must never
    carry anything but the JSON payload."""
    if not args.no_mount:
        for block_device in mount_candidate_devices():
            print(f"  auto-mounted {block_device}", file=sys.stderr)

    devices = [asdict(d) for d in iter_connected_devices()]
    print(json.dumps({"devices": devices}))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="sync-orchestrator")
    subparsers = parser.add_subparsers(dest="command", required=True)

    sync_parser = subparsers.add_parser(
        "sync", help="Sync music, playlists, and podcasts to a connected iPod"
    )
    sync_parser.add_argument("--profile", required=True, help="Path to profile YAML")
    sync_parser.add_argument(
        "--library-root",
        required=True,
        help="Host path to the library root (e.g. music-stack/library) — "
        "not global.yaml's paths.library_root, which is a Docker-container "
        "path (/data/library) that doesn't exist on the bare-metal host "
        "this service always runs on.",
    )
    sync_parser.add_argument(
        "--state-root",
        required=True,
        help="Host path to the state root (e.g. music-stack/state), same "
        "reasoning as --library-root.",
    )
    sync_parser.add_argument(
        "--pc-folder",
        dest="pc_folders",
        action="append",
        default=None,
        help="Extra PC media folder to mirror onto the device, beyond "
        "library_root/music and the profile's playlists folder (e.g. a "
        "personal library outside the managed config). Repeatable.",
    )
    sync_parser.add_argument(
        "--skip-backup",
        action="store_true",
        help="Skip creating a new backup snapshot (only safe if a recent "
        "snapshot already exists and the device hasn't been written to "
        "since).",
    )
    sync_parser.add_argument(
        "--skip-eject",
        action="store_true",
        help="Don't automatically unmount + power off the device after a "
        "successful --execute. By default the device is fully ejected "
        "(not just unmounted) so it actually switches to charge-only mode.",
    )
    sync_parser.add_argument(
        "--skip-podcasts",
        action="store_true",
        help="Don't merge podcast episodes into the plan.",
    )
    sync_parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually write the computed plan. Without this flag, the "
        "plan is computed and printed only — nothing touches the device.",
    )
    sync_parser.add_argument(
        "--allow-removals",
        action="store_true",
        help="Required in addition to --execute whenever the plan proposes "
        "removing tracks (e.g. after narrowing an external_library "
        "selection). Without it, --execute refuses to run on any "
        "to_remove, same as before this flag existed.",
    )
    sync_parser.add_argument(
        "--lock-timeout",
        type=float,
        default=1800,
        help="Max seconds to wait for another sync of this profile to "
        "finish (default 1800).",
    )
    sync_parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable DEBUG-level logging, including playstate.py's "
        "per-track device-play-state resolution trace.",
    )
    sync_parser.add_argument(
        "--music-stack-project-dir",
        default=_default_music_stack_project_dir(),
        help="Path to the music-stack-cli project, used to invoke "
        "`music-stack fetch --source podcasts` as a subprocess after a "
        "successful --execute (to push device-observed play state to "
        "Pocket Casts) — kept out-of-process deliberately, see "
        "_maybe_push_play_status.",
    )
    sync_parser.add_argument(
        "--json",
        action="store_true",
        help="Machine-readable mode for a driving process (e.g. "
        "web-gui-backend): all progress/status lines go to stderr instead "
        "of stdout, and exactly one JSON object (the computed plan, or the "
        "executed result) is printed as the only line on stdout. Every "
        "existing safety gate (unresolved-selection refusal, the "
        "--allow-removals hard gate) is unchanged — this only changes how "
        "the outcome is reported. iTunes mode only (rockbox mode fails "
        "loudly if combined with --json — not yet supported).",
    )
    sync_parser.set_defaults(func=_cmd_sync)

    full_sync_parser = subparsers.add_parser(
        "full-sync",
        help="Interactive one-command sync: fetch (music + podcasts) for a "
        "profile, then sync the result to a connected iPod. --profile "
        "accepts a bare profile name (e.g. 'john') in addition to a path. "
        "Unlike auto-sync, --execute/--allow-removals are still plain "
        "opt-ins, and --playlist/--show/--fetch-only support a quick "
        "narrowed check instead of always syncing everything.",
    )
    full_sync_parser.add_argument(
        "--profile",
        required=True,
        help="Profile name (resolved against --config-root/profiles/) or a path to a profile YAML.",
    )
    full_sync_parser.add_argument(
        "--config-root",
        default="config",
        help="Root containing global.yaml and profiles/*.yaml (default 'config').",
    )
    full_sync_parser.add_argument(
        "--library-root",
        default=None,
        help="Host path to the library root. Defaults to a 'library' "
        "directory next to --config-root, same convention as `music-stack fetch`.",
    )
    full_sync_parser.add_argument(
        "--state-root",
        default=None,
        help="Host path to the state root. Defaults to a 'state' "
        "directory next to --config-root, same convention as `music-stack fetch`.",
    )
    full_sync_parser.add_argument(
        "--source",
        action="append",
        help="Restrict fetch to this source (repeatable). Defaults to every "
        "configured source, forwarded to `music-stack fetch`.",
    )
    full_sync_parser.add_argument(
        "--playlist",
        action="append",
        help="Restrict apple_music/ytmusic fetch to this playlist name (repeatable).",
    )
    full_sync_parser.add_argument(
        "--show",
        action="append",
        help="Restrict podcast fetch to this show, by UUID or title (repeatable).",
    )
    full_sync_parser.add_argument(
        "--fetch-only",
        action="store_true",
        help="Stop after fetching — skip the device sync stage entirely. "
        "Useful with --playlist for a quick fetch-side check.",
    )
    full_sync_parser.add_argument(
        "--pc-folder", dest="pc_folders", action="append", default=None
    )
    full_sync_parser.add_argument("--skip-backup", action="store_true")
    full_sync_parser.add_argument("--skip-eject", action="store_true")
    full_sync_parser.add_argument("--skip-podcasts", action="store_true")
    full_sync_parser.add_argument(
        "--execute",
        action="store_true",
        help="Actually write the computed device plan. Without this flag, "
        "the fetch runs for real but the device stage is plan-only.",
    )
    full_sync_parser.add_argument(
        "--allow-removals",
        action="store_true",
        help="Same meaning as on `sync` — required alongside --execute "
        "whenever the device plan proposes removals.",
    )
    full_sync_parser.add_argument("--lock-timeout", type=float, default=1800)
    full_sync_parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable DEBUG-level logging, same as `sync --debug`.",
    )
    full_sync_parser.add_argument(
        "--music-stack-project-dir",
        default=_default_music_stack_project_dir(),
        help="Path to the music-stack-cli project, used to invoke "
        "`music-stack fetch` as a subprocess for both the fetch stage and "
        "the post-execute play-status push — kept out-of-process "
        "deliberately, see _maybe_pre_fetch.",
    )
    full_sync_parser.set_defaults(func=_cmd_full_sync)

    auto_sync_parser = subparsers.add_parser(
        "auto-sync",
        help="udev-triggered: detect which profile matches whatever iPod "
        "just connected, then sync it. Always executes with removals "
        "allowed (unattended/headless — see README). Never fetches on "
        "its own, except a short pre-fetch window right before a "
        "scheduled fetch would happen anyway.",
    )
    auto_sync_parser.add_argument(
        "--config-root",
        default="config",
        help="Root containing global.yaml and profiles/*.yaml (default 'config').",
    )
    auto_sync_parser.add_argument("--library-root", required=True)
    auto_sync_parser.add_argument("--state-root", required=True)
    auto_sync_parser.add_argument(
        "--wait-seconds",
        type=float,
        default=30,
        help="How long to poll for a known device to appear mounted before "
        "giving up — udev's ADD event fires before udisks/desktop "
        "auto-mount typically finishes (default 30).",
    )
    auto_sync_parser.add_argument("--poll-interval", type=float, default=1.0)
    auto_sync_parser.add_argument(
        "--pre-fetch-horizon-hours",
        type=float,
        default=4.0,
        help="If any of the matched profile's fetch targets are due within "
        "this many hours, pre-fetch just those targets before syncing to "
        "device (default 4).",
    )
    auto_sync_parser.add_argument(
        "--music-stack-project-dir",
        default=_default_music_stack_project_dir(),
        help="Path to the music-stack-cli project, used to invoke "
        "`music-stack fetch` as a subprocess for the pre-fetch step — kept "
        "out-of-process deliberately (see README): sync-orchestrator stays "
        "isolated from music-stack-cli's heavier dependency tree.",
    )
    auto_sync_parser.add_argument(
        "--pc-folder", dest="pc_folders", action="append", default=None
    )
    auto_sync_parser.add_argument("--skip-backup", action="store_true")
    auto_sync_parser.add_argument("--skip-eject", action="store_true")
    auto_sync_parser.add_argument("--skip-podcasts", action="store_true")
    auto_sync_parser.add_argument("--lock-timeout", type=float, default=1800)
    auto_sync_parser.set_defaults(func=_cmd_auto_sync)

    identify_device_parser = subparsers.add_parser(
        "identify-device",
        help="Print every currently-connected iPod's serial/volume_label/"
        "model as JSON on stdout -- for discovering a device's identity "
        "(e.g. to fill in a new profile's device.match_value), not for "
        "matching against an existing profile.",
    )
    identify_device_parser.add_argument(
        "--no-mount",
        action="store_true",
        help="Skip the best-effort auto-mount step -- report only what's "
        "already mounted.",
    )
    identify_device_parser.set_defaults(func=_cmd_identify_device)

    eject_parser = subparsers.add_parser(
        "eject",
        help="Eject the iPod matched by a profile, if mounted",
    )
    eject_parser.add_argument(
        "--profile", default=None,
        help="Accepted for compatibility; the connected iPod is found by hardware",
    )
    eject_parser.set_defaults(func=_cmd_eject)

    decision_parser = subparsers.add_parser(
        "device-decision",
        help="Record the first-sync decision (remove or adopt) for one iPod",
    )
    decision_parser.add_argument("--profile", required=True)
    decision_parser.add_argument("--state-root", required=True)
    decision_parser.add_argument("--serial", required=True)
    decision_parser.add_argument("--decision", required=True, choices=DECISIONS)
    decision_parser.set_defaults(func=_cmd_device_decision)

    args = parser.parse_args()
    sys.exit(args.func(args))


if __name__ == "__main__":
    main()
