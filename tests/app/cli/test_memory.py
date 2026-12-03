# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The standalone entrypoint shares the TUI's memory settings, storage and checkpoints."""

import json
import sys

from chrys.app.cli import app, memory
from chrys.service.personal_memory.store import PersonalMemoryStore
from chrys.service.profiles.models.schema import ModelProfile
from chrys.service.state.store import JsonFileStateStore


def test_status_pause_enable_and_empty_backfill_use_the_real_cli_dispatch(tmp_path, monkeypatch, capsys):
    # CLI bootstrap installs stdio settings for its process. Restore them in this in-process harness.
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    monkeypatch.setenv("PYTHONUTF8", "1")
    store = PersonalMemoryStore(tmp_path / "memory.json")
    sessions = JsonFileStateStore(tmp_path / "sessions")
    monkeypatch.setattr(memory, "PersonalMemoryStore", lambda: store)
    monkeypatch.setattr(memory, "JsonFileStateStore", lambda: sessions)
    monkeypatch.setattr(
        memory, "resolve_active_profile", lambda *_: ModelProfile(id="mock", name="Mock", provider="mock")
    )
    monkeypatch.setattr(sys, "argv", ["icode", "memory", "dream", "--status"])
    assert app.main() == 0
    assert not json.loads(capsys.readouterr().out)["enabled"]
    assert not store.path.exists()
    monkeypatch.setattr(sys, "argv", ["icode", "memory", "dream"])
    assert app.main() == 0 and json.loads(capsys.readouterr().out)["phase"] == "complete"
    assert not store.load().dreaming
    monkeypatch.setattr(sys, "argv", ["icode", "memory", "dream", "--watch"])
    assert app.main() == 1 and "paused" in capsys.readouterr().err
    monkeypatch.setattr(sys, "argv", ["icode", "memory", "dream", "--enable"])
    assert app.main() == 0
    assert json.loads(capsys.readouterr().out)["phase"] == "complete"
    monkeypatch.setattr(sys, "argv", ["icode", "memory", "dream", "--status"])
    assert app.main() == 0
    state = json.loads(capsys.readouterr().out)
    assert state["enabled"] and state["next_weekly_at"] and state["last_pass"]["phase"] == "complete"
