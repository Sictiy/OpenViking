# SPDX-License-Identifier: AGPL-3.0
"""Read the local Codex rollout format for historical Super Memory imports."""

import hashlib
import json
import os
import re
import stat
import unicodedata
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from openviking.service.super_memory import TTL

MAX_SCAN_BYTES = 1024 * 1024 * 1024
MAX_RECORD_BYTES = 4 * 1024 * 1024
_HOST_CONTEXT = re.compile(
    r"^# AGENTS\.md instructions(?: for [^\r\n]+)?\r?\n\r?\n<INSTRUCTIONS>[\s\S]*?^</INSTRUCTIONS>\r?$"
    r"|^<environment_context>\r?\n\s*<cwd>[^\r\n]*</cwd>[\s\S]*?^</environment_context>\r?$"
    r"|^<recommended_plugins>\r?\nHere is a list of plugins that are available but not installed\.[\s\S]*?^</recommended_plugins>\r?$",
    re.MULTILINE,
)


def _object(value):
    return value if isinstance(value, dict) else {}


def _text(value):
    return value.strip() if isinstance(value, str) else ""


def _timestamp(value):
    try:
        parsed = datetime.fromisoformat(_text(value).replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.tzinfo else 0
    except (ValueError, OverflowError, OSError):
        return 0


def _project_key(cwd):
    directory = Path(cwd)
    if not directory.is_absolute():
        return None
    # Keep remote/network paths out of local filesystem resolution.
    if os.name == "nt" and directory.drive.startswith("\\"):
        return None
    try:
        directory = directory.resolve(strict=True)
        if not directory.is_dir():
            return None
        root = next(
            (parent for parent in (directory, *directory.parents) if (parent / ".git").exists()),
            directory,
        )
    except (OSError, RuntimeError, ValueError):
        return None
    identity = unicodedata.normalize("NFC", root.as_posix())
    if os.name == "nt":
        identity = identity.lower()
    return "local-" + hashlib.sha256(identity.encode()).hexdigest()[:32]


def _turns(stream, now, project_key):
    session = cwd = turn_id = user = assistant = ""
    date = 0
    final = False
    turns = []

    def flush():
        nonlocal user, assistant, final
        if user:
            turn = None
            if (
                session
                and len(session) <= 160
                and len(turn_id) <= 200
                and assistant
                and now - TTL["P1"] < date <= now
            ):
                turn = {
                    "source": "codex",
                    "session_id": session,
                    "turn_id": turn_id,
                    "occurred_at": date,
                    "cwd": cwd,
                    "messages": [
                        {"role": "user", "content": user[:4000]},
                        {"role": "assistant", "content": assistant[:4000]},
                    ],
                }
            turns.append(turn)
        user = assistant = ""
        final = False

    for index, line in enumerate(stream, start=1):
        try:
            row = _object(json.loads(line))
        except (ValueError, RecursionError):
            # The last line of a session can still be getting written.
            continue
        item = _object(row.get("payload"))
        event = item.get("type")
        kind = row.get("type")
        if kind == "session_meta":
            session, cwd = _text(item.get("id")), _text(item.get("cwd"))
        elif kind == "turn_context" and (context_id := _text(item.get("turn_id"))):
            if turn_id and turn_id != context_id:
                flush()
            turn_id = context_id
            cwd = _text(item.get("cwd")) or cwd
        elif kind == "event_msg":
            if event == "task_started":
                flush()
                turn_id = _text(item.get("turn_id"))
            elif event == "task_complete":
                if not final:
                    assistant = _text(item.get("last_agent_message")) or assistant
                flush()
                turn_id = ""
            elif event == "turn_aborted":
                user = assistant = turn_id = ""
                final = False
            elif event == "thread_rolled_back":
                count = item.get("num_turns")
                if type(count) is int and count > 0:
                    del turns[-count:]
        elif kind == "response_item" and event == "message":
            role = item.get("role")
            parts = item.get("content")
            if role not in ("user", "assistant") or not isinstance(parts, list):
                continue
            block = "input_text" if role == "user" else "output_text"
            content = "\n\n".join(
                value
                for part in parts
                if _object(part).get("type") == block and (value := _text(part.get("text")))
            )
            if role == "user":
                prompt = _HOST_CONTEXT.sub("", content).strip()
                if not prompt:
                    continue
                if assistant:
                    flush()
                    turn_id = ""
                if not user:
                    turn_id = turn_id or f"line-{index}"
                    date = _timestamp(row.get("timestamp"))
                user = (f"{user}\n\n{prompt}" if user else prompt)[:4000]
            elif user and content:
                phase = item.get("phase")
                if phase == "final_answer" or (not final and phase is None):
                    assistant = content[:4000]
                    final = phase == "final_answer"
    flush()

    for turn in turns:
        if turn is None:
            continue
        project = project_key(turn.pop("cwd"))
        if project is not None:
            yield {**turn, "project": project}


def _safe_stat(path):
    try:
        info = path.lstat()
    except OSError:
        return None
    if (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ):
        return None
    return info


def _rollouts(folder, levels):
    info = _safe_stat(folder)
    if info is None or not stat.S_ISDIR(info.st_mode):
        return
    try:
        for path in folder.iterdir():
            if levels:
                if re.fullmatch(r"[0-9]{%d}" % levels[0], path.name):
                    yield from _rollouts(path, levels[1:])
            elif path.match("rollout-*.jsonl"):
                info = _safe_stat(path)
                if info is not None and stat.S_ISREG(info.st_mode):
                    yield info.st_mtime, path, info.st_size
    except OSError:
        return


def _records(stream, budget):
    while budget:
        line = stream.readline(min(budget, MAX_RECORD_BYTES))
        if not line:
            return
        budget -= len(line)
        if not line.endswith(b"\n") and len(line) == MAX_RECORD_BYTES:
            # Preserve line numbers for fallback turn IDs while draining large tool output.
            yield b""
            while line and budget and not line.endswith(b"\n"):
                line = stream.readline(min(budget, MAX_RECORD_BYTES))
                budget -= len(line)
        else:
            yield line


def scan_codex_history(home, now):
    """Read fixed rollout locations, newest files first, with a bounded read budget."""
    files = [*_rollouts(home / "sessions", (4, 2, 2)), *_rollouts(home / "archived_sessions", ())]

    turns = []
    skipped = 0
    remaining = MAX_SCAN_BYTES
    project_key = lru_cache(maxsize=512)(_project_key)
    for modified, path, size in sorted(files, reverse=True):
        if modified + TTL["P1"] <= now:
            continue
        if size > remaining:
            skipped += 1
            continue
        try:
            with path.open("rb") as stream:
                turns.extend(_turns(_records(stream, size), now, project_key))
                remaining -= stream.tell()
        except OSError:
            skipped += 1
    return turns, len(files), skipped
