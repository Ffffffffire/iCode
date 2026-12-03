# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Run or inspect the same background memory review used by the TUI."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial

from chrys.foundation.branding import APP_COMMAND
from chrys.foundation.events.bus import EventBus
from chrys.orchestration.startup import bootstrap_runtime
from chrys.service.personal_memory.controller import PersonalMemoryController
from chrys.service.personal_memory.dream_model import analyze
from chrys.service.personal_memory.dreaming import DreamWorker, last_progress, next_weekly_at
from chrys.service.personal_memory.store import MemoryStoreError, PersonalMemoryStore
from chrys.service.profiles.models.registry import ModelProfileRegistry
from chrys.service.profiles.models.resolver import resolve_active_profile
from chrys.service.profiles.models.schema import ModelProfile, is_model_profile_selectable
from chrys.service.state.store import JsonFileStateStore


async def _run(store: PersonalMemoryStore, sessions: JsonFileStateStore, profile: ModelProfile, watch: bool) -> int:
    if watch:
        sys.stderr.write(
            f"Watching iCode history. Run '{APP_COMMAND} memory dream --status' for progress. Press Ctrl+C to stop.\n"
        )
        controller = PersonalMemoryController(EventBus(), store, sessions=sessions)
        controller.start_background(lambda: profile, lambda: True)
        try:
            await asyncio.Event().wait()
        finally:
            await controller.close_background()
    progress = await DreamWorker(store, sessions).sweep(partial(analyze, profile), manual=True)
    sys.stdout.write(json.dumps(asdict(progress)) + "\n")
    return 0 if progress.phase == "complete" else 1


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog=f"{APP_COMMAND} memory")
    commands = parser.add_subparsers(dest="command", required=True)
    dream = commands.add_parser("dream", help="Review existing iCode history and approved memory")
    modes = dream.add_mutually_exclusive_group()
    modes.add_argument(
        "--status", action="store_true", help="Show the setting and last reported progress without running"
    )
    modes.add_argument("--watch", action="store_true", help="Keep checking for new work without an open TUI")
    dream.add_argument(
        "--enable", action="store_true", help="Enable weekly background reviews using the configured model"
    )
    args = parser.parse_args(argv)
    if args.status and args.enable:
        parser.error("--status is read-only and cannot be combined with --enable")
    bootstrap = bootstrap_runtime(configure_stdio=True, setup_telemetry=False)
    store = PersonalMemoryStore()
    try:
        state = store.set_dreaming(True) if args.enable else store.load()
        if args.status:
            deadline = next_weekly_at(store.path)
            sys.stdout.write(
                json.dumps(
                    {
                        "enabled": state.dreaming,
                        "next_weekly_at": datetime.fromtimestamp(deadline, UTC).isoformat()
                        if state.dreaming and deadline
                        else None,
                        "memory_mode": state.mode,
                        "last_pass": asdict(last_progress(store.path)),
                    }
                )
                + "\n"
            )
            return 0
        if state.mode == "off" or (args.watch and not state.dreaming):
            sys.stderr.write(
                "Memory review is paused. Enable personal memory and turn on Dreaming in /memory or use --enable.\n"
            )
            return 1
        registry = ModelProfileRegistry()
        registry.load_all()
        profile = resolve_active_profile(registry, bootstrap.settings)
        if not is_model_profile_selectable(profile):
            sys.stderr.write("Select a model profile in iCode before starting memory review.\n")
            return 1
        return asyncio.run(_run(store, JsonFileStateStore(), profile, args.watch))
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, MemoryStoreError) as exc:
        sys.stderr.write(f"Memory review could not access its local data ({type(exc).__name__}).\n")
        return 1
