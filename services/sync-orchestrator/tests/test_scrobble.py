import json
from pathlib import Path

from sync_orchestrator import scrobble


def test_resolve_listenbrainz_credentials_returns_empty_when_no_token_file():
    assert scrobble.resolve_listenbrainz_credentials(None) == ("", "")


def test_resolve_listenbrainz_credentials_returns_empty_when_file_missing(tmp_path: Path):
    assert scrobble.resolve_listenbrainz_credentials(str(tmp_path / "missing.json")) == ("", "")


def test_resolve_listenbrainz_credentials_returns_empty_when_json_malformed(tmp_path: Path):
    path = tmp_path / "token.json"
    path.write_text("not json")
    assert scrobble.resolve_listenbrainz_credentials(str(path)) == ("", "")


def test_resolve_listenbrainz_credentials_returns_empty_when_token_key_missing(tmp_path: Path):
    path = tmp_path / "token.json"
    path.write_text(json.dumps({"not_token": "x"}))
    assert scrobble.resolve_listenbrainz_credentials(str(path)) == ("", "")


def test_resolve_listenbrainz_credentials_returns_empty_when_token_does_not_validate(
    monkeypatch, tmp_path: Path
):
    path = tmp_path / "token.json"
    path.write_text(json.dumps({"token": "bad-token"}))
    monkeypatch.setattr(
        "vcsync.sync.lb_scrobbler.listenbrainz_validate_token", lambda token: None
    )
    assert scrobble.resolve_listenbrainz_credentials(str(path)) == ("", "")


def test_resolve_listenbrainz_credentials_returns_token_and_username_when_valid(
    monkeypatch, tmp_path: Path
):
    path = tmp_path / "token.json"
    path.write_text(json.dumps({"token": "good-token"}))
    monkeypatch.setattr(
        "vcsync.sync.lb_scrobbler.listenbrainz_validate_token",
        lambda token: "realuser" if token == "good-token" else None,
    )
    assert scrobble.resolve_listenbrainz_credentials(str(path)) == ("good-token", "realuser")
