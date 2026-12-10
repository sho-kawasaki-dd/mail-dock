import argparse
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import mail_dock.__main__ as main
from mail_dock import config
from mail_dock.__main__ import (
    StorageSession,
    _build_parser,
    _exit_code,
    _run_reindex_command,
    _run_search_command,
    _run_verify_command,
)
from mail_dock.domain.errors import SearchQueryError, StorageUnsupportedError
from mail_dock.domain.search import MessageSummary, PageCursor, SearchPage
from mail_dock.infrastructure import app_paths
from mail_dock.infrastructure.security.keyring_store import KeyringBackendStatus
from mail_dock.infrastructure.security.session_store import SessionCredentialStore
from mail_dock.infrastructure.storage.capabilities import CapabilityLevel, StorageCapabilities
from mail_dock.infrastructure.storage.storage_root import StorageLock
from mail_dock.usecases.verify import QuickVerifyResult


class FakeMessageRepository:
    def list_accounts(self) -> list[dict[str, str]]:
        return [{"id": "account-1"}, {"id": "account-2"}]

    def list_folders(self, account_id: str) -> list[dict[str, object]]:
        return [
            {
                "id": 10 if account_id == "account-1" else 20,
                "raw_name": "INBOX",
            },
        ]


class FakeSearchRepository:
    def __init__(self) -> None:
        self.plan: Any = None
        self.filters: Any = None
        self.cursor: PageCursor | None = None
        self.limit = 0

    def search_messages(
        self,
        plan: Any,
        filters: Any,
        *,
        cursor: PageCursor | None = None,
        limit: int = 200,
        cancel: Any = None,
    ) -> SearchPage:
        del cancel
        self.plan = plan
        self.filters = filters
        self.cursor = cursor
        self.limit = limit
        item = MessageSummary(
            id=1,
            account_id="account-1",
            folder_id=10,
            folder_raw_name="INBOX",
            folder_display_name="受信箱",
            subject="件名",
            sender="sender@example.com",
            date_sent=datetime(2026, 1, 2, tzinfo=UTC),
            internal_date=None,
            size_bytes=128,
            has_attachment=False,
            remote_state="present",
            local_state="active",
            thread_key=None,
            imap_flags="\\Seen",
            moved_to_folder_display_name=None,
            failure_class=None,
            flags_seen_at=None,
        )
        return SearchPage(
            items=(item,),
            next_cursor=PageCursor("2026-01-02T00:00:00Z", 1),
            exhausted=False,
        )


def test_search_parser_accepts_e1_options() -> None:
    args = _build_parser().parse_args(
        [
            "search",
            "日本語",
            "--account",
            "account-1",
            "--account",
            "account-2",
            "--folder",
            "INBOX",
            "--since",
            "2026-01-01",
            "--until",
            "2026-01-31",
            "--has-attachment",
            "--mode",
            "or",
            "--limit",
            "25",
            "--after",
            '{"sort_key":"2026-01-01T00:00:00Z","message_id":3}',
            "--json",
        ]
    )

    assert args.command == "search"
    assert args.accounts == ["account-1", "account-2"]
    assert args.folders == ["INBOX"]
    assert args.has_attachment is True
    assert args.mode == "or"
    assert args.limit == 25
    assert args.json is True


def test_parser_accepts_gui_command() -> None:
    args = _build_parser().parse_args(["gui"])

    assert args.command == "gui"


def test_verify_parser_accepts_modes_and_account_scope() -> None:
    default_args = _build_parser().parse_args(["verify"])
    scoped_args = _build_parser().parse_args(
        ["verify", "--mode", "orphans", "--account", "account-1"]
    )

    assert default_args.mode == "quick"
    assert scoped_args.mode == "orphans"
    assert scoped_args.account == "account-1"


def test_reindex_parser_accepts_account_scope() -> None:
    args = _build_parser().parse_args(["reindex", "--account", "account-1"])

    assert args.command == "reindex"
    assert args.account == "account-1"


@pytest.mark.parametrize("command", ["purge", "delete-remote"])
def test_cli_has_no_destructive_subcommand(command: str) -> None:
    with pytest.raises(SystemExit):
        _build_parser().parse_args([command])


@pytest.mark.parametrize("command", ["import-pst", "pst-import", "pst"])
def test_cli_has_no_pst_import_subcommand(command: str) -> None:
    with pytest.raises(SystemExit):
        _build_parser().parse_args([command])


def test_cli_has_no_oauth_interactive_subcommands() -> None:
    pending_parsers = [_build_parser()]
    command_names: set[str] = set()

    while pending_parsers:
        current_parser = pending_parsers.pop()
        for action in current_parser._actions:
            if isinstance(action, argparse._SubParsersAction):
                command_names.update(action.choices)
                pending_parsers.extend(action.choices.values())

    assert not {
        command_name
        for command_name in command_names
        if any(
            term in command_name.casefold()
            for term in ("oauth", "authorize", "login", "token", "refresh")
        )
    }


def test_main_routes_gui_and_no_command_without_starting_storage_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = config.AppConfig()
    calls: list[Path | None] = []

    monkeypatch.setattr(config, "load", lambda: settings)
    monkeypatch.setattr(main, "setup_logging", lambda *args, **kwargs: None)

    def fake_run_gui(received_settings: config.AppConfig, requested_root: Path | None) -> int:
        calls.append(requested_root)
        return 0 if received_settings is settings else 1

    monkeypatch.setattr(
        main,
        "_run_gui",
        fake_run_gui,
    )

    assert main.main([]) == 0
    assert main.main(["gui", "--storage-root", "/tmp/mail-dock-test"]) == 0
    assert calls == [None, Path("/tmp/mail-dock-test")]


def test_main_keeps_existing_cli_commands_on_the_cli_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = config.AppConfig()
    calls: list[tuple[str | None, object]] = []

    monkeypatch.setattr(config, "load", lambda: settings)
    monkeypatch.setattr(main, "setup_logging", lambda *args, **kwargs: None)

    def fake_run_command(
        received_settings: config.AppConfig,
        requested_root: Path | None,
        command: str | None,
        args: object,
    ) -> int:
        assert received_settings is settings
        calls.append((command, args))
        return 17

    monkeypatch.setattr(main, "_run_command", fake_run_command)

    assert main.main(["migrate"]) == 17
    assert main.main(["verify", "--storage-root", "/tmp/mail-dock-test"]) == 17

    assert [command for command, _ in calls] == ["migrate", "verify"]


@pytest.mark.parametrize(
    "arguments",
    [["sync", "--account", "secret@example.com"], ["gui", "--secret-token-value"]],
)
def test_frozen_main_rejects_cli_without_loading_config_or_logging_arguments(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    arguments: list[str],
) -> None:
    monkeypatch.setattr(app_paths, "is_frozen", lambda: True)
    monkeypatch.setattr(main, "setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        config,
        "load",
        lambda: pytest.fail("frozen CLI rejection must precede configuration loading"),
    )

    with caplog.at_level(logging.ERROR):
        assert main.main(arguments) == 2

    assert "secret@example.com" not in caplog.text
    assert "secret-token-value" not in caplog.text
    assert (
        "Invalid command-line arguments" in caplog.text or "Command is not available" in caplog.text
    )


def test_frozen_main_routes_gui_without_rejecting_storage_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = config.AppConfig()
    requested_roots: list[Path | None] = []
    monkeypatch.setattr(app_paths, "is_frozen", lambda: True)
    monkeypatch.setattr(main, "setup_logging", lambda *args, **kwargs: None)
    monkeypatch.setattr(config, "load", lambda: settings)

    def run_gui(received_settings: config.AppConfig, requested_root: Path | None) -> int:
        assert received_settings is settings
        requested_roots.append(requested_root)
        return 0

    monkeypatch.setattr(main, "_run_gui", run_gui)

    assert main.main(["gui", "--storage-root", "C:/mail-data"]) == 0
    assert requested_roots == [Path("C:/mail-data")]


def test_verify_command_runs_selected_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    args = _build_parser().parse_args(["verify", "--mode", "quick"])
    calls: list[object] = []

    def fake_quick_verify(repo: object, storage: object, *, cancel: object) -> object:
        del repo, cancel
        calls.append(storage)
        return QuickVerifyResult(3, (), ("eml/a.eml",), False)

    monkeypatch.setattr(main, "quick_verify", fake_quick_verify)

    result = _run_verify_command(args, cast(Any, object()), tmp_path)

    assert result == 0
    assert len(calls) == 1
    assert "checked=3, missing=0, size_mismatch=1" in capsys.readouterr().out


def test_reindex_requires_confirmation_before_running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    args = _build_parser().parse_args(["reindex", "--account", "account-1"])
    calls: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt: "no")
    monkeypatch.setattr(main, "reindex", lambda *args, **kwargs: calls.append("run"))

    result = _run_reindex_command(args, cast(Any, object()), tmp_path)

    assert result == 130
    assert calls == []


def test_reindex_runs_only_after_confirmation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: Any,
) -> None:
    args = _build_parser().parse_args(["reindex", "--account", "account-1"])
    calls: list[tuple[object, object]] = []
    monkeypatch.setattr("builtins.input", lambda prompt: "reindex")

    def fake_reindex(
        repo: object, storage: object, manifest_reader: object, **kwargs: Any
    ) -> object:
        del storage, kwargs
        calls.append((repo, manifest_reader))
        return SimpleNamespace(
            account_count=1,
            folder_count=2,
            message_count=3,
            contents_count=3,
            purged_count=0,
            skipped_count=0,
            warnings=(),
            cancelled=False,
        )

    monkeypatch.setattr(main, "reindex", fake_reindex)

    result = _run_reindex_command(args, cast(Any, object()), tmp_path)

    assert result == 0
    assert len(calls) == 1
    assert "accounts=1, folders=2, messages=3" in capsys.readouterr().out


def test_storage_session_migrates_saves_settings_and_releases_lock(
    tmp_storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = config.AppConfig()
    saved: list[config.AppConfig] = []

    def save_settings(value: config.AppConfig) -> None:
        saved.append(value)

    monkeypatch.setattr(config, "save", save_settings)
    monkeypatch.setattr(main, "check_free_space", lambda path: None)

    with StorageSession(settings, tmp_storage_root) as session:
        assert session.root == tmp_storage_root
        assert (
            session.connection_manager.get_connection().execute("PRAGMA user_version").fetchone()[0]
            == 9
        )

    # saved[0] is the capability-probe persist (normcased checked_path); the final
    # _save_settings() call on __exit__ is last and preserves the resolved path's case.
    assert saved[-1].storage_root_candidates == (str(tmp_storage_root.resolve()),)
    assert saved[-1].storage_root_uuid is not None
    with StorageLock(tmp_storage_root) as lock:
        assert lock.held


def test_storage_session_marks_shutdown_unclean_until_normal_exit(
    tmp_storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "check_free_space", lambda path: None)

    with StorageSession(config.AppConfig(), tmp_storage_root) as session:
        assert session.previous_clean_shutdown is None
        assert session.connection_manager.get_connection().execute(
            "SELECT value FROM app_state WHERE key = 'clean_shutdown'"
        ).fetchone() == ("0",)

    with StorageSession(config.AppConfig(), tmp_storage_root) as session:
        assert session.previous_clean_shutdown is True
        assert session.connection_manager.get_connection().execute(
            "SELECT value FROM app_state WHERE key = 'clean_shutdown'"
        ).fetchone() == ("0",)


def test_storage_session_can_exit_after_detach_checkpoint(
    tmp_storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "check_free_space", lambda path: None)

    session = StorageSession(config.AppConfig(), tmp_storage_root)
    session.__enter__()
    session.checkpoint_for_detach()
    session.__exit__(None, None, None)

    with StorageSession(config.AppConfig(), tmp_storage_root) as reopened:
        assert reopened.previous_clean_shutdown is True


def test_storage_session_retains_unclean_shutdown_after_exception(
    tmp_storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "check_free_space", lambda path: None)

    with pytest.raises(RuntimeError), StorageSession(config.AppConfig(), tmp_storage_root):
        raise RuntimeError("simulated crash")

    with StorageSession(config.AppConfig(), tmp_storage_root) as session:
        assert session.previous_clean_shutdown is False


def test_run_command_recovers_range_verification_and_purges_after_unclean_shutdown(
    tmp_storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(main, "check_free_space", lambda path: None)

    with pytest.raises(RuntimeError), StorageSession(config.AppConfig(), tmp_storage_root):
        raise RuntimeError("simulated crash")

    calls: list[str] = []
    monkeypatch.setattr(
        main, "repair_manifest_tails", lambda *_args, **_kwargs: calls.append("repair")
    )

    def fake_recover(*_args: object, **_kwargs: object) -> tuple[object, ...]:
        calls.append("recover")
        return ()

    monkeypatch.setattr(main, "recover_after_unclean_shutdown", fake_recover)
    monkeypatch.setattr(main, "_run_application_command", lambda *_args, **_kwargs: 0)

    result = main._run_command(
        config.AppConfig(),
        tmp_storage_root,
        "account",
        _build_parser().parse_args(["account", "list"]),
    )

    assert result == 0
    assert calls == ["repair", "recover"]


def test_storage_session_persists_unsupported_probe_before_raising(
    tmp_storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = config.AppConfig()
    saved: list[config.AppConfig] = []
    capabilities = StorageCapabilities(
        exclusive_lock=False,
        replace_overwrite=True,
        wal_supported=True,
        fsync_supported=True,
        case_sensitive=True,
        long_path_ok=True,
        checked_at="2026-08-05T00:00:00+00:00",
    )
    monkeypatch.setattr(config, "save", saved.append)
    monkeypatch.setattr(main, "check_free_space", lambda path: None)
    monkeypatch.setattr(main, "probe_capabilities", lambda root: capabilities)

    with (
        pytest.raises(StorageUnsupportedError) as raised,
        StorageSession(settings, tmp_storage_root),
    ):
        raise AssertionError("unsupported storage must not open a session")

    assert raised.value.root_uuid is not None
    assert raised.value.capability_level == CapabilityLevel.UNSUPPORTED.value
    assert len(saved) == 1
    profile = saved[0].storage_profiles[raised.value.root_uuid]
    assert isinstance(profile, dict)
    assert profile["capability_level"] == CapabilityLevel.UNSUPPORTED.value
    assert profile["capabilities"] == capabilities.as_dict()


def test_storage_session_reuses_matching_capability_cache(
    tmp_storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = main.initialize_root(tmp_storage_root)
    checked_path = main._normalized_storage_path(tmp_storage_root)
    fingerprint = "posix:test:" + checked_path
    capabilities = StorageCapabilities(
        exclusive_lock=True,
        replace_overwrite=True,
        wal_supported=True,
        fsync_supported=True,
        case_sensitive=True,
        long_path_ok=True,
        checked_at="2026-08-05T00:00:00+00:00",
    )
    settings = config.AppConfig(
        storage_root_uuid=marker.root_uuid,
        storage_profiles={
            marker.root_uuid: {
                "capabilities": capabilities.as_dict(),
                "capability_level": CapabilityLevel.OK.value,
                "checked_path": checked_path,
                "storage_fingerprint": fingerprint,
                "encryption": "unknown",
            }
        },
    )
    monkeypatch.setattr(main, "check_free_space", lambda path: None)
    monkeypatch.setattr(main, "storage_fingerprint", lambda root: fingerprint)
    monkeypatch.setattr(
        main,
        "probe_capabilities",
        lambda root: pytest.fail("matching capability cache must be reused"),
    )

    with StorageSession(settings, tmp_storage_root) as session:
        assert session.capabilities == capabilities
        assert session.capability_level is CapabilityLevel.OK


def test_storage_session_continues_with_acknowledged_unsupported_cache(
    tmp_storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = main.initialize_root(tmp_storage_root)
    checked_path = main._normalized_storage_path(tmp_storage_root)
    fingerprint = "posix:test:" + checked_path
    capabilities = StorageCapabilities(
        exclusive_lock=False,
        replace_overwrite=True,
        wal_supported=True,
        fsync_supported=True,
        case_sensitive=True,
        long_path_ok=True,
        checked_at="2026-08-05T00:00:00+00:00",
    )
    settings = config.AppConfig(
        storage_root_uuid=marker.root_uuid,
        credential_storage="session_only",
        storage_profiles={
            marker.root_uuid: {
                "capabilities": capabilities.as_dict(),
                "capability_level": CapabilityLevel.UNSUPPORTED.value,
                "checked_path": checked_path,
                "storage_fingerprint": fingerprint,
                "capability_ack_at": "2026-08-05T00:01:00+00:00",
            }
        },
    )
    monkeypatch.setattr(main, "check_free_space", lambda path: None)
    monkeypatch.setattr(main, "storage_fingerprint", lambda root: fingerprint)
    monkeypatch.setattr(
        main,
        "probe_capabilities",
        lambda root: pytest.fail("acknowledged unsupported cache must be reused"),
    )

    with StorageSession(settings, tmp_storage_root) as session:
        assert session.capability_level is CapabilityLevel.UNSUPPORTED
        assert session.credential_storage_mode == "session_only"


@pytest.mark.parametrize("mismatch", ["path", "fingerprint"])
def test_storage_session_reprobes_when_cache_identity_changes(
    tmp_storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    mismatch: str,
) -> None:
    marker = main.initialize_root(tmp_storage_root)
    checked_path = main._normalized_storage_path(tmp_storage_root)
    fingerprint = "posix:test:" + checked_path
    capabilities = StorageCapabilities(
        exclusive_lock=True,
        replace_overwrite=True,
        wal_supported=True,
        fsync_supported=True,
        case_sensitive=True,
        long_path_ok=True,
        checked_at="2026-08-05T00:00:00+00:00",
    )
    profile_path = "other-path" if mismatch == "path" else checked_path
    profile_fingerprint = "other-fingerprint" if mismatch == "fingerprint" else fingerprint
    settings = config.AppConfig(
        storage_root_uuid=marker.root_uuid,
        storage_profiles={
            marker.root_uuid: {
                "capabilities": capabilities.as_dict(),
                "capability_level": CapabilityLevel.OK.value,
                "checked_path": profile_path,
                "storage_fingerprint": profile_fingerprint,
            }
        },
    )
    probed: list[Path] = []
    monkeypatch.setattr(main, "check_free_space", lambda path: None)
    monkeypatch.setattr(main, "storage_fingerprint", lambda root: fingerprint)

    def fake_probe(root: Path) -> StorageCapabilities:
        probed.append(root)
        return capabilities

    monkeypatch.setattr(
        main,
        "probe_capabilities",
        fake_probe,
    )

    with StorageSession(settings, tmp_storage_root) as session:
        assert session.capabilities == capabilities

    assert probed == [tmp_storage_root]


def test_storage_session_removes_profiles_for_other_paths_on_save(
    tmp_storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    marker = main.initialize_root(tmp_storage_root)
    checked_path = main._normalized_storage_path(tmp_storage_root)
    fingerprint = "posix:test:" + checked_path
    capabilities = StorageCapabilities(
        exclusive_lock=True,
        replace_overwrite=True,
        wal_supported=True,
        fsync_supported=True,
        case_sensitive=True,
        long_path_ok=True,
        checked_at="2026-08-05T00:00:00+00:00",
    )
    settings = config.AppConfig(
        storage_root_uuid=marker.root_uuid,
        storage_profiles={
            marker.root_uuid: {
                "capabilities": capabilities.as_dict(),
                "capability_level": CapabilityLevel.OK.value,
                "checked_path": checked_path,
                "storage_fingerprint": fingerprint,
            },
            "stale-root": {
                "checked_path": "other-path",
                "storage_fingerprint": "other-fingerprint",
            },
        },
    )
    saved: list[config.AppConfig] = []
    monkeypatch.setattr(config, "save", saved.append)
    monkeypatch.setattr(main, "check_free_space", lambda path: None)
    monkeypatch.setattr(main, "storage_fingerprint", lambda root: fingerprint)
    monkeypatch.setattr(
        main,
        "probe_capabilities",
        lambda root: pytest.fail("matching capability cache must be reused"),
    )

    with StorageSession(settings, tmp_storage_root):
        pass

    assert set(saved[-1].storage_profiles) == {marker.root_uuid}


def test_storage_session_falls_back_to_session_store_for_unsupported_keyring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = StorageSession(config.AppConfig(), Path("storage"))
    monkeypatch.setattr(main, "detect_backend", lambda: KeyringBackendStatus.UNSUPPORTED)

    store = session._create_credential_store()

    assert isinstance(store, SessionCredentialStore)
    assert session.credential_storage_mode == "session_only"


def test_cli_passes_storage_session_credential_store(
    tmp_storage_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = config.AppConfig(credential_storage="session_only")
    received: list[object] = []

    def fake_run_application_command(
        args: object,
        repo: object,
        search_repo: object,
        storage_root: Path,
        received_settings: config.AppConfig,
        credential_store: object,
    ) -> int:
        del args, repo, search_repo, storage_root, received_settings
        received.append(credential_store)
        return 0

    monkeypatch.setattr(main, "check_free_space", lambda path: None)
    monkeypatch.setattr(main, "_run_application_command", fake_run_application_command)

    result = main._run_command(
        settings,
        tmp_storage_root,
        "account",
        _build_parser().parse_args(["account", "list"]),
    )

    assert result == 0
    assert len(received) == 1
    assert isinstance(received[0], SessionCredentialStore)


def test_storage_unsupported_error_uses_storage_exit_code() -> None:
    assert _exit_code(StorageUnsupportedError("root-1", "unsupported")) == 3


def test_search_command_builds_filters_and_prints_json(capsys: Any) -> None:
    args = _build_parser().parse_args(
        [
            "search",
            "短語",
            "--account",
            "account-1",
            "--folder",
            "INBOX",
            "--since",
            "2026-01-01",
            "--until",
            "2026-01-31",
            "--no-attachment",
            "--limit",
            "5",
            "--after",
            '{"sort_key":"2025-12-31T00:00:00Z","message_id":3}',
            "--json",
        ]
    )
    search_repo = FakeSearchRepository()

    result = _run_search_command(
        args,
        cast(Any, FakeMessageRepository()),
        cast(Any, search_repo),
    )

    assert result == 0
    assert search_repo.filters.account_ids == ("account-1",)
    assert search_repo.filters.folder_ids == (10,)
    assert search_repo.filters.has_attachment is False
    assert search_repo.filters.date_from.isoformat() == "2026-01-01T00:00:00+00:00"
    assert search_repo.filters.date_to.isoformat() == "2026-01-31T23:59:59.999999+00:00"
    assert search_repo.limit == 5
    assert search_repo.cursor == PageCursor("2025-12-31T00:00:00Z", 3)

    output = json.loads(capsys.readouterr().out)
    assert output["items"][0]["folder_raw_name"] == "INBOX"
    assert output["items"][0]["folder_display_name"] == "受信箱"
    assert output["next_cursor"] == '{"sort_key":"2026-01-02T00:00:00Z","message_id":1}'


def test_search_command_warns_for_short_terms(capsys: Any) -> None:
    args = _build_parser().parse_args(["search", "短語"])

    _run_search_command(
        args,
        cast(Any, FakeMessageRepository()),
        cast(Any, FakeSearchRepository()),
    )

    captured = capsys.readouterr()
    assert "短い語を含むため時間がかかる場合があります" in captured.err


def test_search_query_error_uses_exit_code_seven() -> None:
    assert _exit_code(SearchQueryError("invalid query")) == 7


class FakeConnection:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True


def test_verify_fts_uses_and_closes_writable_connection(monkeypatch: pytest.MonkeyPatch) -> None:
    connection = FakeConnection()
    connect_calls: list[tuple[Path, str]] = []
    integrity_calls: list[FakeConnection] = []

    def fake_connect(
        db_path: Path,
        *,
        journal_mode: str = "WAL",
    ) -> FakeConnection:
        connect_calls.append((db_path, journal_mode))
        return connection

    def fake_integrity_check(value: FakeConnection) -> None:
        integrity_calls.append(value)

    monkeypatch.setattr(main, "connect", fake_connect)
    monkeypatch.setattr(main, "integrity_check", fake_integrity_check)

    main._verify_fts_database(Path("metadata.db"), journal_mode="DELETE")

    assert connect_calls == [(Path("metadata.db"), "DELETE")]
    assert integrity_calls == [connection]
    assert connection.closed


def test_verify_fts_closes_connection_when_check_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection = FakeConnection()

    monkeypatch.setattr(main, "connect", lambda *args, **kwargs: connection)

    def fail_integrity_check(value: FakeConnection) -> None:
        del value
        raise RuntimeError("check failed")

    monkeypatch.setattr(main, "integrity_check", fail_integrity_check)

    with pytest.raises(RuntimeError, match="check failed"):
        main._verify_fts_database(Path("metadata.db"), journal_mode="WAL")

    assert connection.closed
