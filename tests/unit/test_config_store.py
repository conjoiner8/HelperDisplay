"""Behavioural tests for the atomic, file-watching config store."""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone

import pytest

import helperdisplay.config as config_module
from helperdisplay.config import (
    ConfigEvent,
    ConfigStore,
    ConfigValidationError,
    config_to_json_bytes,
    load_default_config,
    parse_config_json,
)

from conftest import clone, write_config


FIXED_NOW = datetime(2026, 12, 26, 14, 32, 5, tzinfo=timezone.utc)


def make_store(tmp_path, **kwargs) -> ConfigStore:
    kwargs.setdefault("watch_interval", 0.05)
    return ConfigStore(tmp_path / "config.json", **kwargs)


def with_changes(config: dict, **changes) -> dict:
    updated = clone(config)
    for dotted, value in changes.items():
        target = updated
        parts = dotted.split(".")
        for part in parts[:-1]:
            target = target[part]
        target[parts[-1]] = value
    return updated


def raw_of(config: dict) -> bytes:
    return config_to_json_bytes(parse_config_json(json.dumps(config)))


def temp_files(directory) -> list:
    return [p for p in directory.iterdir() if p.name.endswith(".tmp")]


# ---------------------------------------------------------------------------
# Lifecycle and boot fallback
# ---------------------------------------------------------------------------


def test_store_requires_load_before_use(tmp_path):
    store = make_store(tmp_path)
    assert not store.loaded
    with pytest.raises(RuntimeError, match="load"):
        _ = store.config
    with pytest.raises(RuntimeError, match="load"):
        store.save(clone(load_default_config().model_dump(mode="json")))
    with pytest.raises(RuntimeError, match="load"):
        store.poll()
    with pytest.raises(RuntimeError, match="load"):
        store.start_watching()


def test_missing_config_is_bootstrapped_from_bundled_defaults(tmp_path):
    store = make_store(tmp_path, clock=lambda: FIXED_NOW)
    config = store.load()

    assert config == load_default_config()
    assert store.path.read_bytes() == config_to_json_bytes(load_default_config())
    assert not store.backup_path.exists()
    assert store.boot_issues == ()
    assert store.boot_used_backup is False
    assert store.external_error is None
    assert store.revision == 0
    assert store.last_good_source == "defaults"
    assert store.last_applied_source == "defaults"
    assert store.last_applied_at == FIXED_NOW
    assert temp_files(tmp_path) == []


def test_valid_existing_config_loads_without_being_rewritten(tmp_path):
    config = with_changes(json.loads(json.dumps(load_default_config().model_dump(mode="json"))), **{"weather.locations.home.label": "Our House"})
    # Deliberately non-canonical formatting to prove direct file content is kept.
    raw = json.dumps(config, indent=4, sort_keys=True).encode("utf-8")
    store = make_store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_bytes(raw)

    loaded = store.load()
    assert loaded.weather.locations.home.label == "Our House"
    assert store.path.read_bytes() == raw
    assert not store.backup_path.exists()
    assert store.boot_issues == ()
    assert store.boot_used_backup is False
    assert store.last_good_source == "boot"
    assert store.poll() is None


def test_corrupt_config_falls_back_to_valid_backup_and_keeps_files(tmp_path):
    store = make_store(tmp_path, clock=lambda: FIXED_NOW)
    store.load()
    baseline = json.loads(store.path.read_bytes())
    backup_raw = write_config(store.backup_path, with_changes(baseline, **{"weather.locations.home.label": "Backup Home"}))
    corrupt_raw = b'{"schema_version": 1, "weather": '
    store.path.write_bytes(corrupt_raw)

    loaded = store.load()
    assert loaded.weather.locations.home.label == "Backup Home"
    assert store.boot_used_backup is True
    assert store.boot_issues
    assert any("loaded last-good backup" in issue.message for issue in store.boot_issues)
    assert store.last_good_source == "boot"
    assert store.path.read_bytes() == corrupt_raw  # invalid edit left untouched
    assert store.backup_path.read_bytes() == backup_raw
    assert store.external_error is None
    # The boot-time problem is not re-reported until the file changes again.
    assert store.poll() is None


def test_corrupt_config_and_backup_fall_back_to_bundled_defaults(tmp_path):
    store = make_store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_bytes(b"not json")
    store.backup_path.write_bytes(b'{"schema_version": 1}')

    loaded = store.load()
    assert loaded == load_default_config()
    assert store.boot_used_backup is False
    assert store.boot_issues
    assert any("no usable backup" in issue.message for issue in store.boot_issues)
    assert store.last_good_source == "defaults"
    assert store.last_good_bytes == config_to_json_bytes(load_default_config())
    # Both unusable files are left exactly as the user had them.
    assert store.path.read_bytes() == b"not json"
    assert store.backup_path.read_bytes() == b'{"schema_version": 1}'
    assert store.poll() is None


def test_corrupt_config_without_backup_falls_back_to_defaults(tmp_path):
    store = make_store(tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_bytes(b'{"schema_version": 2}')
    assert store.load() == load_default_config()
    assert store.boot_issues
    assert store.boot_used_backup is False
    assert store.path.read_bytes() == b'{"schema_version": 2}'


def test_missing_config_with_valid_backup_restores_it(tmp_path):
    store = make_store(tmp_path)
    store.load()
    backup_raw = write_config(store.backup_path, with_changes(json.loads(store.path.read_bytes()), **{"weather.locations.home.label": "Recovered"}))
    store.path.unlink()

    loaded = store.load()
    assert loaded.weather.locations.home.label == "Recovered"
    assert store.boot_used_backup is True
    assert store.path.read_bytes() == backup_raw
    assert store.backup_path.read_bytes() == backup_raw
    assert any(issue.type == "config_missing" for issue in store.boot_issues)


# ---------------------------------------------------------------------------
# Atomic saves
# ---------------------------------------------------------------------------


def test_save_validates_persists_rotates_backup_and_notifies(tmp_path):
    store = make_store(tmp_path, clock=lambda: FIXED_NOW)
    store.load()
    original_raw = store.path.read_bytes()
    events: list[ConfigEvent] = []
    store.add_listener(events.append)

    first = with_changes(json.loads(original_raw), **{"weather.locations.home.label": "Our House"})
    saved = store.save(first)

    assert saved.weather.locations.home.label == "Our House"
    assert store.config == saved
    assert store.revision == 1
    assert store.path.read_bytes() == raw_of(first)
    assert store.backup_path.read_bytes() == original_raw
    assert store.last_good_source == "save"
    assert store.last_applied_source == "save"
    assert store.last_applied_at == FIXED_NOW
    assert store.external_error is None
    assert temp_files(tmp_path) == []
    assert events == [
        ConfigEvent(
            kind="applied",
            source="save",
            config=saved,
            revision=1,
            issues=(),
            full_refresh_requested=True,
        )
    ]

    # A second save rotates .bak to the previous valid (first) config.
    second = with_changes(first, **{"weather.locations.home.label": "Second Home"})
    store.save(second)
    assert store.revision == 2
    assert store.path.read_bytes() == raw_of(second)
    assert store.backup_path.read_bytes() == raw_of(first)
    assert [event.revision for event in events] == [1, 2]


def test_invalid_save_is_rejected_without_touching_disk_or_memory(tmp_path):
    store = make_store(tmp_path)
    store.load()
    original_raw = store.path.read_bytes()
    original_config = store.config
    events: list[ConfigEvent] = []
    store.add_listener(events.append)

    bad = with_changes(json.loads(original_raw), **{"web.port": 0, "weather.locations.home.label": ""})
    with pytest.raises(ConfigValidationError) as error:
        store.save(bad)

    assert {issue.path for issue in error.value.issues} >= {"web.port", "weather.locations.home.label"}
    assert store.path.read_bytes() == original_raw
    assert store.config == original_config
    assert store.revision == 0
    assert not store.backup_path.exists()
    assert events == []
    assert temp_files(tmp_path) == []


def test_non_object_draft_is_rejected(tmp_path):
    store = make_store(tmp_path)
    store.load()
    raw = store.path.read_bytes()
    with pytest.raises(ConfigValidationError):
        store.save(["not", "an", "object"])  # type: ignore[arg-type]
    assert store.path.read_bytes() == raw
    assert store.revision == 0


def test_failed_config_replace_leaves_previous_config_active(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.load()
    original_raw = store.path.read_bytes()
    original_config = store.config
    target_bak = store.backup_path

    real_replace = os.replace

    def failing_replace(src, dst):
        if os.path.abspath(str(dst)) == os.path.abspath(str(store.path)):
            raise OSError("simulated disk full")
        return real_replace(src, dst)

    monkeypatch.setattr(config_module.os, "replace", failing_replace)
    new_config = with_changes(json.loads(original_raw), **{"weather.locations.home.label": "Never Applied"})

    with pytest.raises(OSError, match="simulated disk full"):
        store.save(new_config)

    assert store.config == original_config
    assert store.revision == 0
    assert store.path.read_bytes() == original_raw
    # The backup was written atomically before the failed replace; temp is gone.
    assert target_bak.read_bytes() == original_raw
    assert temp_files(tmp_path) == []

    monkeypatch.undo()
    store.save(new_config)
    assert store.config.weather.locations.home.label == "Never Applied"
    assert store.revision == 1


def test_failed_backup_write_aborts_save_before_replacing_config(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.load()
    original_raw = store.path.read_bytes()
    original_config = store.config
    backup_path = store.backup_path
    real_write = store._write_atomic

    def failing_backup(target, data, *, mode):
        if target == backup_path:
            raise OSError("simulated backup failure")
        return real_write(target, data, mode=mode)

    monkeypatch.setattr(store, "_write_atomic", failing_backup)
    new_config = with_changes(json.loads(original_raw), **{"weather.locations.home.label": "Never Applied"})

    with pytest.raises(OSError, match="simulated backup failure"):
        store.save(new_config)

    assert store.config == original_config
    assert store.revision == 0
    assert store.path.read_bytes() == original_raw
    assert not backup_path.exists()
    assert temp_files(tmp_path) == []


def test_save_after_invalid_external_edit_keeps_last_good_as_backup(tmp_path):
    store = make_store(tmp_path)
    store.load()
    original_raw = store.path.read_bytes()
    store.path.write_bytes(b'{"schema_version": 1, "web": {"port": 0}}')
    rejected = store.poll()
    assert rejected is not None and rejected.kind == "rejected"
    assert store.external_error is not None

    new_dict = with_changes(json.loads(original_raw), **{"display.full_refresh_minutes": 20})
    store.save(new_dict)

    assert store.external_error is None
    assert store.revision == 1
    assert store.path.read_bytes() == raw_of(new_dict)
    # .bak contains the last *valid* config, never the rejected text.
    assert store.backup_path.read_bytes() == original_raw


def test_save_after_valid_external_edit_rotates_from_external_bytes(tmp_path):
    store = make_store(tmp_path)
    store.load()
    store.load()  # idempotent reload still valid
    baseline = json.loads(store.path.read_bytes())
    external_dict = with_changes(baseline, **{"display.full_refresh_minutes": 15})
    external_raw = json.dumps(external_dict, indent=4).encode("utf-8")
    store.path.write_bytes(external_raw)
    assert store.poll().kind == "applied"

    saved_dict = with_changes(external_dict, **{"display.full_refresh_minutes": 25})
    store.save(saved_dict)

    assert store.backup_path.read_bytes() == external_raw
    assert store.path.read_bytes() == raw_of(saved_dict)


# ---------------------------------------------------------------------------
# Direct file-edit detection
# ---------------------------------------------------------------------------


def test_self_writes_are_ignored_by_the_watcher(tmp_path):
    store = make_store(tmp_path)
    store.load()
    new_dict = with_changes(json.loads(store.path.read_bytes()), **{"weather.locations.home.label": "Self"})
    store.save(new_dict)
    events: list[ConfigEvent] = []
    store.add_listener(events.append)

    assert store.poll() is None
    assert events == []
    assert store.revision == 1


def test_valid_direct_edit_is_applied_and_file_content_is_preserved(tmp_path):
    store = make_store(tmp_path)
    store.load()
    original_raw = store.path.read_bytes()
    events: list[ConfigEvent] = []
    store.add_listener(events.append)

    edited = with_changes(json.loads(original_raw), **{"weather.locations.home.label": "Direct Edit"})
    edited_raw = json.dumps(edited, indent=4).encode("utf-8")  # not the canonical form
    store.path.write_bytes(edited_raw)

    event = store.poll()
    assert event is not None
    assert event.kind == "applied"
    assert event.source == "external"
    assert event.revision == 1
    assert event.full_refresh_requested is True
    assert event.issues == ()
    assert store.config.weather.locations.home.label == "Direct Edit"
    assert store.path.read_bytes() == edited_raw  # valid direct edit is not rewritten
    assert store.backup_path.read_bytes() == original_raw
    assert store.last_good_source == "external"
    assert store.last_applied_source == "external"
    assert store.external_error is None
    assert events == [event]

    # Unchanged file produces no further event.
    assert store.poll() is None
    assert len(events) == 1


def test_hash_detects_same_size_edit_when_mtime_and_size_are_unchanged(tmp_path, monkeypatch):
    store = make_store(tmp_path)
    store.load()
    observed = store._observed_signature
    assert observed is not None and observed[0] == "file"

    # Freeze what the stat signature looks like so only the content hash differs.
    monkeypatch.setattr(store, "_stat_signature", lambda path: observed[:3])
    original_raw = store.path.read_bytes()
    edited = with_changes(json.loads(original_raw), **{"weather.locations.home.label": "Base"})
    edited_raw = config_to_json_bytes(parse_config_json(json.dumps(edited)))
    # "Home" -> "Base": exactly the same byte length and formatting.
    assert len(edited_raw) == len(original_raw)
    store.path.write_bytes(edited_raw)

    event = store.poll()
    assert event is not None and event.kind == "applied"
    assert store.config.weather.locations.home.label == "Base"


def test_invalid_direct_edit_is_rejected_once_and_leaves_everything_untouched(tmp_path, caplog):
    store = make_store(tmp_path)
    store.load()
    original_raw = store.path.read_bytes()
    original_config = store.config
    events: list[ConfigEvent] = []
    store.add_listener(events.append)

    invalid = with_changes(json.loads(original_raw), **{"web.port": 70000, "weather.locations.home.label": ""})
    invalid_raw = json.dumps(invalid, indent=2).encode("utf-8")
    store.path.write_bytes(invalid_raw)

    with caplog.at_level("WARNING"):
        event = store.poll()
    assert event is not None
    assert event.kind == "rejected"
    assert event.source == "external"
    assert event.revision == 0
    assert event.full_refresh_requested is False
    assert event.config == original_config
    assert {issue.path for issue in event.issues} >= {"web.port", "weather.locations.home.label"}

    assert store.config == original_config
    assert store.revision == 0
    assert store.path.read_bytes() == invalid_raw  # user's invalid file is not overwritten
    assert not store.backup_path.exists()  # invalid text never becomes the backup
    assert store.external_error is not None
    assert store.external_error.issues == event.issues
    assert store.external_error.content_sha256 == __import__("hashlib").sha256(invalid_raw).hexdigest()
    assert events == [event]
    assert "rejected invalid direct edit" in caplog.text

    # Polling again does not spam events...
    assert store.poll() is None
    assert len(events) == 1
    # ...but a *different* invalid edit is reported again.
    store.path.write_bytes(invalid_raw.replace(b'"port": 70000', b'"port": 70001'))
    second = store.poll()
    assert second is not None and second.kind == "rejected"
    assert len(events) == 2


def test_corrupt_json_direct_edit_is_rejected_then_recovers_on_valid_edit(tmp_path):
    store = make_store(tmp_path)
    store.load()
    original_raw = store.path.read_bytes()
    original_config = store.config
    events: list[ConfigEvent] = []
    store.add_listener(events.append)

    store.path.write_bytes(b'{"schema_version": 1,')
    rejected = store.poll()
    assert rejected is not None and rejected.kind == "rejected"
    assert rejected.issues[0].type == "json_invalid"
    assert store.config == original_config
    assert store.path.read_bytes() == b'{"schema_version": 1,'

    recovered_dict = with_changes(json.loads(original_raw), **{"weather.locations.home.label": "Recovered"})
    recovered_raw = config_to_json_bytes(parse_config_json(json.dumps(recovered_dict)))
    store.path.write_bytes(recovered_raw)
    applied = store.poll()
    assert applied is not None and applied.kind == "applied"
    assert applied.revision == 1
    assert store.config.weather.locations.home.label == "Recovered"
    assert store.external_error is None
    assert store.path.read_bytes() == recovered_raw
    assert store.backup_path.read_bytes() == original_raw
    assert [event.kind for event in events] == ["rejected", "applied"]


def test_missing_file_is_reported_without_changing_config_and_recovers(tmp_path):
    store = make_store(tmp_path)
    store.load()
    original_raw = store.path.read_bytes()
    original_config = store.config
    events: list[ConfigEvent] = []
    store.add_listener(events.append)

    store.path.unlink()
    event = store.poll()
    assert event is not None and event.kind == "rejected"
    assert event.full_refresh_requested is False
    assert event.issues[0].type == "file_missing"
    assert store.config == original_config
    assert store.external_error is not None
    assert store.poll() is None  # once only
    assert len(events) == 1

    # An editor completing a delete+rename sequence makes it valid again.
    recovered = with_changes(json.loads(original_raw), **{"display.full_refresh_minutes": 12})
    store.path.write_bytes(config_to_json_bytes(parse_config_json(json.dumps(recovered))))
    recovered_event = store.poll()
    assert recovered_event is not None and recovered_event.kind == "applied"
    assert store.config.display.full_refresh_minutes == 12
    assert store.external_error is None
    assert store.backup_path.read_bytes() == original_raw


def test_partial_in_place_write_is_not_applied_until_complete_and_valid(tmp_path):
    """Editors writing in place can expose temporary truncation; reject it safely."""

    store = make_store(tmp_path)
    store.load()
    original_raw = store.path.read_bytes()
    original_config = store.config
    new_dict = with_changes(json.loads(original_raw), **{"weather.locations.home.label": "Complete Edit"})
    complete_raw = config_to_json_bytes(parse_config_json(json.dumps(new_dict)))

    # Simulate catching the editor halfway through the write.
    store.path.write_bytes(complete_raw[: len(complete_raw) // 2])
    partial = store.poll()
    assert partial is not None and partial.kind == "rejected"
    assert store.config == original_config

    store.path.write_bytes(complete_raw)
    completed = store.poll()
    assert completed is not None and completed.kind == "applied"
    assert store.config.weather.locations.home.label == "Complete Edit"
    assert store.backup_path.read_bytes() == original_raw


def test_invalid_edit_followed_by_web_save_replaces_the_file(tmp_path):
    store = make_store(tmp_path)
    store.load()
    original_raw = store.path.read_bytes()
    store.path.write_bytes(b"broken")
    assert store.poll().kind == "rejected"

    fixed = with_changes(json.loads(original_raw), **{"weather.locations.home.label": "Fixed By UI"})
    store.save(fixed)
    assert store.external_error is None
    assert store.path.read_bytes() == raw_of(fixed)
    assert store.backup_path.read_bytes() == original_raw
    assert store.poll() is None


# ---------------------------------------------------------------------------
# Background watcher and listeners
# ---------------------------------------------------------------------------


def test_background_watcher_applies_valid_edit_and_stops_cleanly(tmp_path):
    store = make_store(tmp_path, watch_interval=0.02)
    store.load()
    original_raw = store.path.read_bytes()
    seen = threading.Event()
    events: list[ConfigEvent] = []

    def listener(event: ConfigEvent) -> None:
        events.append(event)
        if event.kind == "applied":
            seen.set()

    store.add_listener(listener)
    store.start_watching()
    try:
        assert store.watching
        store.start_watching()  # idempotent
        edited = with_changes(json.loads(original_raw), **{"weather.locations.home.label": "Watched"})
        store.path.write_bytes(json.dumps(edited, indent=2).encode("utf-8"))
        assert seen.wait(3.0), "watcher did not pick up the direct edit"
        assert store.config.weather.locations.home.label == "Watched"
        assert events[0].source == "external"
    finally:
        store.stop_watching()
    assert not store.watching
    store.stop_watching()  # idempotent


def test_watcher_reports_invalid_edit_and_stays_alive_for_the_fix(tmp_path):
    store = make_store(tmp_path, watch_interval=0.02)
    store.load()
    original_raw = store.path.read_bytes()
    rejected_seen = threading.Event()
    applied_seen = threading.Event()

    def listener(event: ConfigEvent) -> None:
        if event.kind == "rejected":
            rejected_seen.set()
        elif event.source == "external":
            applied_seen.set()

    store.add_listener(listener)
    store.start_watching()
    try:
        store.path.write_bytes(b'{"bad": true}')
        assert rejected_seen.wait(3.0)
        assert store.config.weather.locations.home.label == "Home"
        fixed = json.loads(original_raw)
        fixed["weather"]["locations"]["home"]["label"] = "Fixed"
        store.path.write_bytes(json.dumps(fixed).encode("utf-8"))
        assert applied_seen.wait(3.0)
        assert store.config.weather.locations.home.label == "Fixed"
        assert store.external_error is None
    finally:
        store.stop_watching()


def test_listener_failure_is_isolated(tmp_path, caplog):
    store = make_store(tmp_path)
    store.load()
    calls: list[ConfigEvent] = []

    def bad_listener(event):
        raise RuntimeError("listener blew up")

    def good_listener(event):
        calls.append(event)

    store.add_listener(bad_listener)
    store.add_listener(good_listener)
    draft = with_changes(json.loads(store.path.read_bytes()), **{"display.full_refresh_minutes": 30})
    with caplog.at_level("ERROR"):
        store.save(draft)
    assert len(calls) == 1 and calls[0].kind == "applied"
    assert "config listener failed" in caplog.text

    store.remove_listener(bad_listener)
    store.remove_listener(good_listener)
    store.remove_listener(good_listener)  # removing twice is harmless


def test_listeners_are_not_called_during_initial_load(tmp_path):
    store = make_store(tmp_path)
    events: list[ConfigEvent] = []
    store.add_listener(events.append)
    store.load()
    assert events == []


# ---------------------------------------------------------------------------
# Restore / backup primitives
# ---------------------------------------------------------------------------


def test_restore_valid_backup_and_reject_invalid_without_side_effects(tmp_path):
    store = make_store(tmp_path)
    store.load()
    original_config = store.config
    original_raw = store.path.read_bytes()
    events: list[ConfigEvent] = []
    store.add_listener(events.append)

    restored_dict = with_changes(json.loads(original_raw), **{"weather.locations.home.label": "Restored"})
    restored_raw = raw_of(restored_dict)

    with pytest.raises(ConfigValidationError):
        store.restore(b'{"schema_version": 1, "web": {"port": 0}}')
    assert store.config == original_config
    assert store.revision == 0
    assert store.path.read_bytes() == original_raw
    assert events == []

    applied = store.restore(restored_raw.decode("utf-8"))
    assert applied.weather.locations.home.label == "Restored"
    assert store.revision == 1
    assert store.path.read_bytes() == restored_raw
    assert store.backup_path.read_bytes() == original_raw
    assert events[-1].source == "restore"
    assert events[-1].full_refresh_requested is True

    # A validated dict/Config object works too.
    last = store.restore(applied)
    assert store.revision == 2
    assert store.last_good_source == "restore"


def test_repeated_saves_keep_only_one_backup_generation(tmp_path):
    store = make_store(tmp_path)
    store.load()
    base = json.loads(store.path.read_bytes())
    raws = [store.path.read_bytes()]
    for index, minutes in enumerate((11, 12, 13), start=1):
        draft = with_changes(base, **{"display.full_refresh_minutes": minutes})
        store.save(draft)
        raws.append(store.path.read_bytes())
        assert store.backup_path.read_bytes() == raws[index - 1]
        assert store.revision == index
    assert not list(tmp_path.glob("*.bak.*"))  # no stray backup temp files
