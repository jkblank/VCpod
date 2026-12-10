"""Resolves the ListenBrainz credentials used for scrobbling.

The actual scrobble submission, the durable play_count_2 pending-queue
handling (clearing it only after a clean submission, before the next
device write), and per-track metadata resolution (plan.to_sync_playcount
is already populated with a real pc_track via FingerprintDiffEngine's
own PC<->iPod fingerprint matching -- the same PCLibrary scan that now
reads the MusicBrainz recording ID tag, see library_manager.musicbrainz)
all happen inside vcsync's own SyncEngine EXECUTE path
(core.engine.execute_plan -> sync_executor.SyncExecutor.execute_request).
sync-orchestrator only needs to supply EngineOptions.scrobble_on_sync /
listenbrainz_token / listenbrainz_username -- see sync.py's call site
and notes.md.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

logger = logging.getLogger(__name__)


def resolve_listenbrainz_credentials(token_file: str | None) -> tuple[str, str]:
    """Returns (token, username), or ("", "") if disabled, unreadable, or
    the token doesn't validate. Best-effort by design: a bad token must
    not fail the sync -- it just means scrobbling is silently skipped
    this run (same as the per-service "credentials incomplete" skip
    vcsync's own SyncExecutor does internally)."""
    if not token_file:
        return "", ""
    try:
        data = json.loads(Path(token_file).read_text(encoding="utf-8"))
        token = str(data["token"])
    except (OSError, json.JSONDecodeError, KeyError) as e:
        logger.warning("could not read ListenBrainz token from %s: %s", token_file, e)
        return "", ""

    from vcsync.sync.lb_scrobbler import listenbrainz_validate_token

    username = listenbrainz_validate_token(token)
    if not username:
        logger.warning("ListenBrainz token from %s did not validate", token_file)
        return "", ""
    return token, username
