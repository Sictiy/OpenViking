# SPDX-License-Identifier: AGPL-3.0
"""Regression tests for the turn memory API and its persistence rules."""

import asyncio
import hashlib
import json
import sqlite3
import struct
import sys
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openviking.server.auth import get_request_context
from openviking.server.config import ServerConfig
from openviking.server.identity import RequestContext, Role
from openviking.server.routers import super_memory as routes
from openviking.service import codex_history, super_memory_embedder
from openviking.service.codex_history import _project_key
from openviking.service.super_memory import DAY, SuperMemory, owner_key
from openviking.service.super_memory_embedder import VocabularyBinTokenizer, load_local_embedder
from openviking_cli.session.user_id import UserIdentifier

API = "/api/v1/super-memory"
TURN = {"project": "repo", "thread": "writer", "turn": "one"}
TEXT = {"l0": "青鹭 索引同步", "l1": "索引同步流程", "l2": "保留本地索引版本。" * 30}
CANDIDATE = {
    **TEXT,
    "confidence": 0.9,
    "durability": "durable",
    "evidence": "explicit",
    "why": "Repeated policy",
}


@pytest.fixture
def api(tmp_path, monkeypatch):
    now = [1_000_000.0]
    path = tmp_path / "memory.db"
    app = FastAPI()
    app.state.config = ServerConfig(root_api_key="fixture")
    app.state.super_memory = SuperMemory(path, clock=lambda: now[0])
    app.include_router(routes.router)
    caller = [RequestContext(UserIdentifier("tenant", "alice"), Role.USER)]
    app.dependency_overrides[get_request_context] = lambda: caller[0]
    service = SimpleNamespace(privacy_sanitizer=None, vlm_resolver=None, embedding_provider=None)
    monkeypatch.setattr(routes, "get_service", lambda: service)
    with TestClient(app, client=("127.0.0.1", 42000)) as client:
        yield client, now, caller, app, path, service


def post(client, operation, body):
    response = client.post(f"{API}/{operation}", json=body)
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_scan_local_codex_preview_and_import(api, tmp_path, monkeypatch):
    client, now, caller, app, _, _ = api
    now[0] = datetime.now(timezone.utc).timestamp()
    app.state.config.auth_mode = "dev"
    app.state.config.super_memory_model_extraction = False
    app.state.codex_history_origin = "http://127.0.0.1:19433"
    app.state.codex_history_home = tmp_path / "codex"
    monkeypatch.setattr(codex_history, "MAX_RECORD_BYTES", 512)
    caller[0] = RequestContext(UserIdentifier.the_default_user(), Role.ROOT)
    project_root = tmp_path / "project"
    (project_root / ".git").mkdir(parents=True)
    cwd = project_root / "src"
    cwd.mkdir()
    project = _project_key(str(cwd))

    def write_rollout(relative, session, age):
        path = app.state.codex_history_home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        date = datetime.fromtimestamp(now[0] - age * DAY, timezone.utc).isoformat()

        def row(kind, **payload):
            return {"timestamp": date, "type": kind, "payload": payload}

        records = [
            row("session_meta", id=session, cwd=str(cwd)),
            row("event_msg", type="task_started", turn_id="fixture-turn"),
            row("response_item", type="function_call_output", output="x" * 2048),
            row("response_item", type="message", role="user", content=[{
                "type": "input_text", "text": f"Remember: The {session} fixture uses checked.toml."
            }]),
            row("response_item", type="message", role="assistant", phase="final_answer", content=[{
                "type": "output_text", "text": "Use checked.toml for every fixture preview."
            }]),
            row("event_msg", type="task_complete", turn_id="fixture-turn"),
        ]
        path.write_text("\n".join(map(json.dumps, records)), encoding="utf-8")

    write_rollout("sessions/2026/12/01/rollout-recent.jsonl", "recent", 2)
    write_rollout("archived_sessions/rollout-old.jsonl", "old", 31)
    write_rollout("archived_sessions/rollout-archive.jsonl", "archived", 3)
    write_rollout("archived_sessions/ignored.jsonl", "unrelated", 1)
    write_rollout("outside/rollout-outside.jsonl", "outside", 1)
    headers = {"host": "127.0.0.1:19433", "origin": app.state.codex_history_origin}

    def scan(body):
        response = client.post(f"{API}/imports/codex", headers=headers, json=body)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "private, no-store"
        assert "checked.toml" not in response.text and str(cwd) not in response.text
        return response.json()["result"]

    assert client.post(f"{API}/imports/codex", json={}).status_code == 403
    assert client.post(f"{API}/imports/codex", headers={**headers, "origin": "https://example.test"}, json={}).status_code == 403
    assert client.post(f"{API}/imports/codex", headers=headers, json={"path": str(tmp_path)}).status_code == 422
    preview = scan({})
    assert (preview["files"], preview["eligible"], preview["projects"], preview["groups"]) == (3, 2, 1, [])
    assert scan({"project": "other"})["eligible"] == 0
    assert post(client, "memories/recall", {"project": project, "query": "checked.toml"})["total"] == 0
    imported = scan({"submit": True})
    assert [(group["target"], len(group["accepted"])) for group in imported["groups"]] == [(project, 2)]
    assert post(client, "memories/recall", {"project": project, "query": "checked.toml"})["total"] == 2
    assert scan({"submit": True})["eligible"] == 0
    caller[0] = RequestContext(UserIdentifier("default", "other"), Role.ROOT)
    assert client.post(f"{API}/imports/codex", headers=headers, json={}).status_code == 403


def test_history_import_uses_original_time_and_filters_expired_candidates(api, monkeypatch):
    client, now, caller, app, _, _ = api
    now[0] = 2_000_000_000.0
    app.state.config.super_memory_model_extraction = True
    temporary = {**CANDIDATE, "l0": "Temporary fixture", "durability": "temporary"}
    model = AsyncMock(return_value=json.dumps({"candidates": [CANDIDATE, temporary]}))
    monkeypatch.setattr(routes, "_memory_vlm", AsyncMock(return_value=SimpleNamespace(get_completion_async=model)))
    body = {
        "project": "repo", "source": "codex", "session_id": "fixture", "turn_id": "historical",
        "occurred_at": now[0] - 7 * DAY,
        "messages": [
            {"role": "user", "content": "How should we synchronize the repository's fixture index?"},
            {"role": "assistant", "content": "Preserve the local index version during synchronization."},
        ],
    }

    async def drain():
        await asyncio.gather(*app.state.super_memory_extractions.values())

    assert post(client, "imports/turns/complete", body)["status"] == "queued"
    client.portal.call(drain)
    result = post(client, "imports/turns/complete", body)
    (memory_id,) = result["ids"]
    assert result == {"status": "completed", "ids": [memory_id], "expired": 1, "expired_turn": False}
    assert model.await_count == 1
    card = client.get(f"{API}/memories", params={"project": "repo", "state": "active"}).json()["result"]["items"]
    assert [(item["id"], item["expires_at"], item["updated_at"]) for item in card] == [
        (memory_id, body["occurred_at"] + 30 * DAY, body["occurred_at"])
    ]
    history = client.get(f"{API}/memories/{memory_id}/history", params={"project": "repo"}).json()["result"]
    (turn,) = history["turns"]
    assert turn["thread"] == "import:codex:fixture"
    assert turn["evidence"]["occurred_at"] == body["occurred_at"]
    assert turn["evidence"]["source"] == "codex"

    past = {**body, "turn_id": "old", "occurred_at": now[0] - 30 * DAY}
    old_result = {"status": "completed", "ids": [], "expired": 0, "expired_turn": True}
    assert post(client, "imports/turns/complete", past) == old_result
    assert model.await_count == 1
    refs = {"project": "repo", "turns": [
        {"source": "codex", "session_id": "fixture", "turn_id": turn_id}
        for turn_id in ("historical", "old")
    ]}
    assert post(client, "imports/status", refs) == [result, old_result]
    assert client.post(f"{API}/imports/turns/complete", json={**body, "occurred_at": now[0] + 1}).status_code == 422
    assert client.post(f"{API}/imports/turns/complete", json={**body, "candidates": []}).status_code == 422
    caller[0] = RequestContext(UserIdentifier("tenant", "bob"), Role.USER)
    assert post(client, "imports/status", refs) == [{"status": "missing", "ids": []}] * 2


def test_history_import_keeps_newer_existing_memory(api):
    client, now, _, _, _, _ = api
    original = post(client, "turns/complete", {**TURN, "candidates": [{
        **CANDIDATE, "l0": "Fixture retention setting", "l1": "Current setting", "l2": "Current setting",
    }]})
    imported = post(client, "imports/turns/complete", {
        "project": "repo", "source": "generic", "session_id": "fixture", "turn_id": "older",
        "occurred_at": now[0] - DAY,
        "messages": [
            {"role": "user", "content": "Remember: Fixture retention setting\nOld setting"},
            {"role": "assistant", "content": "Understood."},
        ],
    })
    assert imported["ids"] == []
    page = post(client, "memories/recall", {"project": "repo", "ids": original["ids"], "level": "l2"})
    assert page["items"][0]["l2"] == "Current setting"
    assert page["items"][0]["expires_at"] == now[0] + 30 * DAY


def test_browse_filters_and_paginates_only_the_current_users_memories(api):
    client, now, caller, _, path, _ = api

    def browse(**params):
        response = client.get(f"{API}/memories", params=params)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "private, no-store"
        return response.json()["result"]

    first = post(client, "memories", {**TEXT, "project": "repo"})["id"]
    now[0] += 1
    other = post(client, "memories", {**TEXT, "project": "other", "l2": "生成 preview.zip"})["id"]
    now[0] += 1
    global_id = post(client, "memories", TEXT)["id"]
    original_caller = caller[0]
    caller[0] = RequestContext(UserIdentifier("tenant", "bob"), Role.USER)
    post(client, "memories", {**TEXT, "project": "private"})
    caller[0] = original_caller

    now[0] += 31 * DAY
    page = browse(limit=1, offset=1)
    assert page["projects"] == ["other", "repo"]
    assert page["total"] == 3
    assert [(item["id"], item["state"]) for item in page["items"]] == [(other, "dormant")]
    assert [item["id"] for item in browse(project="")["items"]] == [global_id]
    assert [item["id"] for item in browse(project="repo")["items"]] == [first]
    match = browse(query="生成 PREVIEW.ZIP")
    assert [(item["id"], item["l2"]) for item in match["items"]] == [(other, "生成 preview.zip")]
    assert browse(query="missing")["total"] == 0
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT sum(dormant) FROM memory").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM result_sets").fetchone()[0] == 0


def test_turn_capture_completion_reverse_and_restart(api):
    client, now, _, app, path, _ = api
    pinned = post(client, "memories", TEXT)["id"]
    assert (
        client.put(
            f"{API}/memories/{pinned}/resident", json={"project": "repo", "pinned": True}
        ).json()["result"]["priority"]
        == "P0"
    )
    snapshot = post(client, "turns/begin", {**TURN, "query": "青鹭", "token_budget": 44})
    assert snapshot["estimated_tokens"] <= 44
    assert [(entry["id"], entry["source"]) for entry in snapshot["entries"]] == [
        (pinned, "resident")
    ]
    assert post(client, "turns/begin", {**TURN, "query": "changed"}) == snapshot
    payload = {**TURN, "snapshot_id": snapshot["id"], "candidates": [CANDIDATE]}
    result = post(client, "turns/complete", payload)
    learned = result["ids"][0]
    assert post(client, "turns/complete", payload) == result
    app.state.super_memory = SuperMemory(path, clock=lambda: now[0])
    opened = post(client, "memories/recall", {"project": "repo", "ids": [learned]})
    assert opened["items"][0]["l2"] == TEXT["l2"]
    assert opened["items"][0]["expires_at"] == now[0] + 30 * DAY
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT kind, count(*) FROM events GROUP BY kind ORDER BY kind"
        ).fetchall() == [("injected", 1), ("recalled", 1)]
    assert post(client, "turns/reverse", TURN)["reversed"]
    assert post(client, "turns/complete", payload)["status"] == "reversed"
    assert post(client, "memories/recall", {"project": "repo", "ids": [learned]})["total"] == 0
    still_pinned = post(
        client, "memories/recall", {"project": "repo", "scope": "global", "ids": [pinned]}
    )
    assert still_pinned["items"][0]["resident"]


def test_project_and_identity_isolation_and_result_set(api):
    client, _, caller, app, _, _ = api
    memory = post(client, "memories", {**TEXT, "project": "repo"})["id"]
    results = post(client, "memories/recall", {"project": "repo", "query": "青鹭", "level": "l0"})
    assert results["items"][0]["id"] == memory
    assert "l1" not in results["items"][0]
    assert (
        post(
            client,
            "memories/recall",
            {"project": "repo", "within": results["set_id"], "exact": ["索引"]},
        )["total"]
        == 1
    )
    assert (
        post(client, "memories/recall", {"project": "other", "scope": "all", "ids": [memory]})[
            "total"
        ]
        == 0
    )
    caller[0] = RequestContext(UserIdentifier("other-tenant", "alice"), Role.USER)
    assert post(client, "memories/recall", {"project": "repo", "ids": [memory]})["total"] == 0
    assert (
        client.post(
            f"{API}/memories/recall", json={"project": "repo", "within": results["set_id"]}
        ).status_code
        == 404
    )
    caller[0] = RequestContext(UserIdentifier("tenant", "bob"), Role.USER)
    bob = post(client, "memories", {**TEXT, "project": "repo"})["id"]
    app.state.super_memory.delete_identity("tenant", "alice")
    assert post(client, "memories/recall", {"project": "repo", "ids": [bob]})["total"] == 1


def test_feedback_expiry_and_merge_revision(api):
    client, now, _, _, _, _ = api
    learned = post(client, "turns/complete", {**TURN, "candidates": [CANDIDATE]})["ids"][0]
    turn2 = {**TURN, "turn": "two", "thread": "later"}
    change = {**CANDIDATE, "l2": TEXT["l2"] + " 追加明确的验证条件。"}
    assert post(client, "turns/complete", {**turn2, "candidates": [change]})["ids"] == [learned]
    assert post(client, "turns/reverse", TURN)["preserved"] == [learned]
    negative = {**turn2, "ids": [learned], "kind": "user_correction"}
    assert post(client, "turns/feedback", negative)["ids"] == [learned]
    assert post(client, "turns/feedback", negative)["ids"] == []
    dormant = post(client, "memories/recall", {"project": "repo", "state": "dormant"})["items"][0]
    assert dormant["priority"] == "P2"
    assert dormant["utility"] < 0
    now[0] += 31 * DAY
    assert post(client, "memories/recall", {"project": "repo", "state": "active"})["total"] == 0


def test_model_extraction_and_cached_semantic_recall(api):
    client, _, _, _, _, service = api
    model = SimpleNamespace(get_completion_async=AsyncMock(return_value=json.dumps([CANDIDATE])))
    service.vlm_resolver = SimpleNamespace(get_vlm=AsyncMock(return_value=model))
    extracted = post(
        client,
        "turns/complete",
        {
            **TURN,
            "messages": [
                {
                    "role": "user",
                    "content": "Our project must keep a local index version across upgrades.",
                },
                {
                    "role": "assistant",
                    "content": "I have documented the rule for future maintainers.",
                },
            ],
        },
    )["ids"][0]
    model.get_completion_async.assert_awaited_once()
    service.embedding_provider = SimpleNamespace(
        query_cache_key=AsyncMock(return_value=("tenant", "model-a", "text")),
        embed=AsyncMock(return_value=SimpleNamespace(dense_vector=[1.0, 0.0])),
    )
    reader = {**TURN, "thread": "reader", "turn": "first", "query": "unrelated", "semantic": True}
    assert post(client, "turns/begin", reader)["ranking"] == "lexical"
    snapshot = post(client, "turns/begin", {**reader, "turn": "second"})
    assert snapshot["ranking"] == "hybrid"
    assert snapshot["entries"][0]["id"] == extracted
    service.embedding_provider.embed.side_effect = TimeoutError()
    assert post(client, "turns/begin", {**reader, "turn": "third"})["ranking"] == "lexical"


def test_foreign_snapshot_is_rejected_before_model(api):
    client, _, _, _, _, service = api
    snapshot = post(client, "turns/begin", {**TURN, "query": "青鹭"})
    service.vlm_resolver = SimpleNamespace(get_vlm=AsyncMock(side_effect=AssertionError))
    response = client.post(
        f"{API}/turns/complete", json={**TURN, "project": "other", "snapshot_id": snapshot["id"]}
    )
    assert response.status_code == 404
    service.vlm_resolver.get_vlm.assert_not_called()


def test_no_delegated_global_identity(api):
    from openviking_cli.exceptions import PermissionDeniedError

    _, _, caller, _, _, _ = api
    caller[0] = RequestContext(UserIdentifier("tenant", "alice"), Role.GLOBAL)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(config=ServerConfig())))
    with pytest.raises(PermissionDeniedError):
        routes.memory_owner(request, caller[0])


def test_reversing_successor_does_not_restore_reversed_predecessor(api):
    client, _, _, _, _, _ = api
    learned = post(client, "turns/complete", {**TURN, "candidates": [CANDIDATE]})["ids"][0]
    turn2 = {**TURN, "turn": "successor", "thread": "later"}
    change = {**CANDIDATE, "l2": TEXT["l2"] + " 新条件。"}
    assert post(client, "turns/complete", {**turn2, "candidates": [change]})["ids"] == [learned]
    assert post(client, "turns/reverse", TURN)["preserved"] == [learned]
    assert post(client, "turns/reverse", turn2)["reversed"]
    assert post(client, "memories/recall", {"project": "repo", "ids": [learned]})["total"] == 0


def test_verified_lesson_and_code_edit_lineage(api):
    client, _, _, _, _, _ = api
    lesson = {**CANDIDATE, "kind": "skill", "evidence": "resolved_outcome"}
    outcome = post(
        client,
        "turns/complete",
        {
            **TURN,
            "candidates": [lesson],
            "trajectory": {**TEXT, "l0": "轨迹"},
            "verification": "success",
            "code_edits": [{"path": "src/index.py", "diff": "+config = 1", "summary": "初始化"}],
        },
    )
    assert len(outcome["ids"]) == 3
    opened = post(client, "memories/recall", {"project": "repo", "ids": outcome["ids"]})
    assert [item["kind"] for item in opened["items"]] == ["experience", "trajectory", "resource"]
    assert opened["items"][1]["lineage"][0]["target"] == opened["items"][0]["id"]
    assert opened["items"][2]["l2"] == "+config = 1"


def test_history_review_and_scoped_rollback_preserve_newer_changes(api):
    client, _, caller, _, _, _ = api
    lesson = {**CANDIDATE, "kind": "skill", "evidence": "resolved_outcome"}
    outcome = post(
        client,
        "turns/complete",
        {
            **TURN,
            "candidates": [lesson],
            "trajectory": {**TEXT, "l0": "校验轨迹"},
            "verification": "recovered",
            "checks": ["pytest · exit 0 (passed on retry)"],
        },
    )
    experience, trajectory = outcome["ids"]
    query = {"project": TURN["project"]}
    unrelated = post(client, "memories", {**TEXT, **query})["id"]
    root = f"{API}/memories/{experience}"
    history = client.get(f"{root}/history", params=query)
    assert history.headers["Cache-Control"] == "private, no-store"
    data = history.json()["result"]
    assert data["turns"][0]["can_reverse"]
    assert data["turns"][0]["evidence"]["verification"] == "recovered"
    assert data["links"][0]["id"] == trajectory
    assert client.post(f"{API}/memories/{unrelated}/reverse", json=TURN).status_code == 404

    helpful = {**query, "kind": "helpful"}
    assert client.post(f"{root}/feedback", json=helpful).status_code == 200
    assert client.post(f"{root}/feedback", json=helpful).status_code == 200
    events = client.get(f"{root}/history", params=query).json()["result"]["events"]
    assert sum(event["kind"] == "user_confirmed" for event in events) == 1
    assert (
        client.post(f"{root}/feedback", json={**query, "kind": "outdated"}).json()["result"][
            "state"
        ]
        == "stale"
    )

    original = caller[0]
    caller[0] = RequestContext(UserIdentifier("tenant", "bob"), Role.USER)
    assert client.get(f"{root}/history", params=query).status_code == 404
    assert client.post(f"{root}/feedback", json=helpful).status_code == 404
    assert client.post(f"{root}/reverse", json=TURN).status_code == 404
    caller[0] = original

    # The user's newer pin survives even when another entry reverts the entire turn.
    assert client.put(f"{root}/resident", json={**query, "pinned": True}).status_code == 200
    assert client.post(f"{root}/reverse", json=TURN).status_code == 409
    reverse = client.post(f"{API}/memories/{trajectory}/reverse", json=TURN)
    assert reverse.json()["result"] == {"reversed": True, "preserved": [experience]}
    assert client.get(f"{API}/memories/{trajectory}/history", params=query).status_code == 404
    assert client.get(f"{API}/memories/{unrelated}/history", params=query).status_code == 200


def test_shared_recall_is_opt_in_and_same_owner(api):
    client, _, caller, _, _, _ = api
    item = post(
        client, "memories", {**TEXT, "project": "other", "kind": "skill", "priority": "P0"}
    )["id"]
    body = {**TURN, "thread": "reader", "query": "青鹭 索引同步"}
    assert not post(client, "turns/begin", body)["entries"]
    shared = {**body, "turn": "later", "shared_projects": ["other"]}
    assert post(client, "turns/begin", shared)["entries"][0]["id"] == item
    caller[0] = RequestContext(UserIdentifier("other-tenant", "alice"), Role.USER)
    assert not post(client, "turns/begin", shared)["entries"]


def test_acknowledgement_is_idempotent_even_when_turn_is_aborted(api):
    client, _, _, _, path, _ = api
    post(client, "memories", {**TEXT, "priority": "P0"})
    snapshot = post(client, "turns/begin", {**TURN, "query": "青鹭 索引同步"})
    receipt = {**TURN, "snapshot_id": snapshot["id"]}
    assert post(client, "turns/injected", receipt) == {"acknowledged": 1}
    assert post(client, "turns/injected", receipt) == {"acknowledged": 0}
    assert post(client, "turns/reverse", TURN)["reversed"]
    assert post(client, "turns/complete", {**receipt, "candidates": []})["status"] == "reversed"
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM events WHERE active=1").fetchone() == (0,)


def test_deleting_memory_clears_it_from_saved_snapshot(api):
    client, _, _, _, _, _ = api
    card = post(client, "memories", {**TEXT, "project": "repo", "priority": "P0"})["id"]
    request = {**TURN, "query": "青鹭 索引同步"}
    snapshot = post(client, "turns/begin", request)
    assert any(item["id"] == card for item in snapshot["entries"])
    assert client.delete(f"{API}/memories/{card}", params={"project": "repo"}).status_code == 200
    cached = post(client, "turns/begin", request)
    assert cached["id"] == snapshot["id"] and cached["text"] == "" and not cached["entries"]
    assert (
        post(client, "turns/complete", {**TURN, "snapshot_id": cached["id"], "candidates": []})[
            "status"
        ]
        == "completed"
    )


def test_browse_filters_and_global_pin_delete(api):
    client, now, _, _, _, _ = api
    skill = post(
        client, "memories", {**TEXT, "project": "repo", "kind": "skill", "priority": "P2"}
    )["id"]
    post(client, "memories", {**TEXT, "project": "other"})
    global_id = post(client, "memories", TEXT)["id"]

    def browse(**filters):
        response = client.get(f"{API}/memories", params=filters)
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert result["projects"] == ["other", "repo"]
        assert result["total"] == len(result["items"])
        return [item["id"] for item in result["items"]]

    assert browse(kind="skill", priority="P2", state="active", resident=False) == [skill]
    assert not browse(kind="memory", priority="P2")
    now[0] += 7 * DAY
    assert browse(state="dormant", resident=False) == [skill]
    assert not browse(kind="skill", state="active")
    url = f"{API}/memories/{global_id}"
    assert client.put(f"{url}/resident", json={"project": "", "pinned": True}).status_code == 200
    assert browse(project="", priority="P0", resident=True) == [global_id]
    assert client.put(f"{url}/resident", json={"pinned": False}).status_code == 200
    assert browse(project="", priority="P1", resident=False) == [global_id]
    assert client.delete(url, params={"project": ""}).status_code == 200
    assert not browse(project="")
    another = post(client, "memories", TEXT)["id"]
    assert client.delete(f"{API}/memories/{another}").status_code == 200


def test_contradiction_uses_injected_cards_and_reverses_stale_state(api):
    client, now, _, _, path, service = api
    learned = post(client, "turns/complete", {**TURN, "candidates": [CANDIDATE]})["ids"][0]
    managed = post(client, "memories", {**TEXT, "project": "repo"})["id"]
    other = post(client, "turns/complete", {**TURN, "project": "other", "candidates": [CANDIDATE]})[
        "ids"
    ][0]
    before = post(client, "memories/recall", {"project": "repo", "ids": [learned]})["items"][0]
    turn = {**TURN, "thread": "reader", "turn": "correction"}
    snapshot = post(client, "turns/begin", {**turn, "query": TEXT["l0"]})
    assert {entry["id"] for entry in snapshot["entries"]} == {learned, managed}
    replacement = {**CANDIDATE, "l2": "The registry is now the only source of truth for indexing."}
    reason = "The registry replaced the local version. " * 10
    model = AsyncMock(
        return_value=json.dumps(
            {
                "candidates": [replacement],
                "invalidated": [
                    {"id": memory_id, "reason": reason} for memory_id in (learned, managed, other)
                ],
            }
        )
    )
    service.vlm_resolver = SimpleNamespace(
        get_vlm=AsyncMock(return_value=SimpleNamespace(get_completion_async=model))
    )
    receipt = post(
        client,
        "turns/complete",
        {
            **turn,
            "snapshot_id": snapshot["id"],
            "messages": [
                {
                    "role": "user",
                    "content": "The registry replaced the local index version. Please remember this.",
                },
                {"role": "assistant", "content": "I will use the registry as the source of truth."},
            ],
        },
    )
    prompt = model.await_args_list[0].kwargs["messages"][-1]["content"]
    given = json.loads(prompt.split("\nGiven memories:\n", 1)[1])
    assert given == [{"id": learned, **TEXT}]
    successor, invalidated = receipt["ids"]
    assert invalidated == learned
    stale = post(client, "memories/recall", {"project": "repo", "state": "stale"})["items"]
    assert [(item["id"], item["state"], item["superseded_by"]) for item in stale] == [
        (learned, "stale", successor)
    ]
    assert len(stale[0]["invalidated_reason"]) == 300
    with sqlite3.connect(path) as db:
        meta = db.execute("SELECT meta FROM memory WHERE id=?", (learned,)).fetchone()[0]
        assert json.loads(meta)["invalidated_at"] == now[0]
    for state in ("active", "dormant"):
        assert not post(
            client, "memories/recall", {"project": "repo", "state": state, "ids": [learned]}
        )["items"]
    browsed = client.get(f"{API}/memories", params={"state": "stale"}).json()["result"]
    assert [(item["id"], item["state"]) for item in browsed["items"]] == [(learned, "stale")]
    fresh = post(client, "turns/begin", {**turn, "turn": "fresh", "query": TEXT["l0"]})
    assert learned not in {item["id"] for item in fresh["entries"]}

    assert post(client, "turns/reverse", turn) == {"reversed": True, "preserved": []}
    opened = post(client, "memories/recall", {"project": "repo", "ids": [learned, successor]})
    assert opened["items"] == [before]
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT stale,dormant,meta FROM memory WHERE id=?", (learned,)
        ).fetchone() == (0, 0, "{}")


@pytest.mark.parametrize("restore", ["dedup", "pin"])
def test_restore_stale_card_clears_invalidation_metadata(api, restore):
    client, _, _, app, path, _ = api
    learned = post(client, "turns/complete", {**TURN, "candidates": [CANDIDATE]})["ids"][0]
    store = app.state.super_memory
    owner = routes.owner_key("tenant", "alice")
    turn = routes.CompleteRequest(**{**TURN, "turn": "contradiction"})
    store.complete(owner, turn, [], invalidated=[{"id": learned, "reason": "Contradicted"}])
    if restore == "dedup":
        turn = turn.model_copy(update={"turn": "restoration"})
        candidate = routes.Candidate.model_validate(CANDIDATE)
        (target,) = store.related(owner, "repo", candidate)
        assert target["state"] == "stale"
        result = store.complete(owner, turn, [candidate], {0: ("restore", target, candidate)})
        assert result["ids"] == [learned]
    else:
        response = client.put(
            f"{API}/memories/{learned}/resident", json={"project": "repo", "pinned": True}
        )
        assert response.status_code == 200, response.text
    (restored,) = post(client, "memories/recall", {"project": "repo", "ids": [learned]})["items"]
    assert restored["state"] == "active"
    assert restored["restored_count"] == 1
    with sqlite3.connect(path) as db:
        meta = db.execute("SELECT meta FROM memory WHERE id=?", (learned,)).fetchone()[0]
        assert json.loads(meta) == {"restored_count": 1}
    if restore == "dedup":
        assert store.reverse(owner, turn)["reversed"]
        (stale,) = post(client, "memories/recall", {"project": "repo", "state": "stale"})["items"]
        assert stale["invalidated_reason"] == "Contradicted"
        assert "restored_count" not in stale


def test_schema_migration_reopens_old_rows_and_old_journal(api):
    client, now, _, app, path, _ = api
    (learned,) = post(client, "turns/complete", {**TURN, "candidates": [CANDIDATE]})["ids"]
    turn = {**TURN, "turn": "merge"}
    updated = {**CANDIDATE, "l2": CANDIDATE["l2"] + " Keep extra metadata."}
    assert post(client, "turns/complete", {**turn, "candidates": [updated]})["ids"] == [learned]
    with sqlite3.connect(path) as db:
        db.execute("ALTER TABLE memory DROP COLUMN stale")
        db.execute("ALTER TABLE memory DROP COLUMN meta")
        db.execute(
            "UPDATE turn_writes SET changes=json_remove(changes, ?, ?)",
            (
                f"$.{learned}.previous.stale",
                f"$.{learned}.previous.meta",
            ),
        )
    for _ in range(2):
        app.state.super_memory = SuperMemory(path, clock=lambda: now[0])
    assert post(client, "turns/reverse", turn)["reversed"]
    (opened,) = post(client, "memories/recall", {"project": "repo", "ids": [learned]})["items"]
    assert opened["state"] == "active"
    assert opened["l2"] == CANDIDATE["l2"]


def test_semantic_recall_indexes_missing_vectors_and_reuses_cache(api):
    client, _, _, _, _, service = api
    learned = post(client, "memories", {**TEXT, "project": "repo"})["id"]
    service.embedding_provider = SimpleNamespace(
        query_cache_key=AsyncMock(return_value=("tenant", "model-a", "text")),
        embed=AsyncMock(return_value=SimpleNamespace(dense_vector=[1.0, 0.0])),
    )
    body = {"project": "repo", "queries": ["unrelated", "paraphrase"]}
    assert post(client, "memories/recall", {**body, "semantic": True})["total"] == 0
    service.embedding_provider.embed.assert_awaited_once_with(
        "tenant", f"{TEXT['l0']}\n{TEXT['l1']}"
    )
    service.embedding_provider.embed.reset_mock()
    assert post(client, "memories/recall", body)["total"] == 0
    service.embedding_provider.embed.assert_not_called()
    (hit,) = post(client, "memories/recall", {**body, "semantic": True})["items"]
    assert hit["id"] == learned
    assert service.embedding_provider.embed.await_count == 2
    assert all(
        call.kwargs == {"is_query": True}
        for call in service.embedding_provider.embed.await_args_list
    )
    service.embedding_provider.embed.side_effect = TimeoutError()
    body = {"project": "repo", "query": TEXT["l0"], "semantic": True}
    assert post(client, "memories/recall", body)["items"][0]["id"] == learned


def test_dedup_uses_cached_vectors_for_a_paraphrase(api):
    client, _, _, _, _, service = api
    (learned,) = post(client, "turns/complete", {**TURN, "candidates": [CANDIDATE]})["ids"]
    service.embedding_provider = SimpleNamespace(
        query_cache_key=AsyncMock(return_value=("tenant", "model-a", "text")),
        embed=AsyncMock(return_value=SimpleNamespace(dense_vector=[1.0, 0.0])),
    )
    post(client, "memories/recall", {"project": "repo", "query": "paraphrase", "semantic": True})
    candidate = {**CANDIDATE, "l0": "Entirely different title"}
    model = AsyncMock(
        side_effect=[json.dumps([candidate]), json.dumps({"action": "merge", "target_id": learned})]
    )
    service.vlm_resolver = SimpleNamespace(
        get_vlm=AsyncMock(return_value=SimpleNamespace(get_completion_async=model))
    )
    result = post(
        client,
        "turns/complete",
        {
            **TURN,
            "turn": "paraphrased",
            "messages": [
                {"role": "user", "content": "Keep our own copy of the catalogue."},
                {"role": "assistant", "content": "I recorded that preference."},
            ],
        },
    )
    assert result["ids"] == [learned]
    assert model.await_count == 2


def test_async_extraction_acknowledges_and_completes_in_project_order(api):
    client, _, _, app, path, service = api
    resident = post(client, "memories", {**TEXT, "priority": "P0"})["id"]
    snapshot = post(client, "turns/begin", {**TURN, "query": TEXT["l0"]})
    release = client.portal.call(asyncio.Event)
    started = client.portal.call(asyncio.Event)
    extraction_order = []

    async def extract(*, messages, max_tokens):
        transcript = messages[-1]["content"]
        if "First turn" in transcript:
            extraction_order.append("first")
            started.set()
            await release.wait()
            return json.dumps([CANDIDATE])
        extraction_order.append("second")
        return json.dumps([{**CANDIDATE, "l0": "Entirely different title"}])

    service.vlm_resolver = SimpleNamespace(
        get_vlm=AsyncMock(return_value=SimpleNamespace(get_completion_async=extract))
    )
    body = {
        **TURN,
        "async_extract": True,
        "snapshot_id": snapshot["id"],
        "messages": [
            {"role": "user", "content": "First turn needs to preserve this index."},
            {"role": "assistant", "content": "I recorded the requirement."},
        ],
    }
    queued = {"status": "queued", "ids": []}
    foreign = client.post(f"{API}/turns/complete", json={**body, "project": "other"})
    assert foreign.status_code == 404
    try:
        assert post(client, "turns/complete", body) == queued
        client.portal.call(asyncio.wait_for, started.wait(), 5)
        with sqlite3.connect(path) as db:
            assert db.execute("SELECT memory_id FROM events WHERE kind='injected'").fetchall() == [
                (resident,)
            ]
            assert db.execute("SELECT count(*) FROM turn_writes").fetchone() == (0,)
        second = {
            **body,
            "turn": "second",
            "snapshot_id": None,
            "messages": [
                {"role": "user", "content": "Second turn needs a separate policy."},
                body["messages"][1],
            ],
        }
        assert post(client, "turns/complete", second) == queued
        assert extraction_order == ["first"]
    finally:
        client.portal.call(release.set)

    async def drain():
        await asyncio.gather(*app.state.super_memory_extractions.values())

    client.portal.call(asyncio.wait_for, drain(), 5)
    assert extraction_order == ["first", "second"]
    for turn in (body, second):
        result = post(client, "turns/complete", turn)
        assert result["status"] == "completed"
        assert len(result["ids"]) == 1
    assert extraction_order == ["first", "second"]


def test_status_reports_embedding_mode_and_owner_queue_counts(api):
    client, _, caller, app, _, service = api
    store = app.state.super_memory
    alice = owner_key("tenant", "alice")
    turn = routes.CompleteRequest(**TURN)
    store.enqueue_job(alice, turn, {})
    store.enqueue_job(alice, turn.model_copy(update={"turn": "failure"}), {})
    store.mark_job(alice, "repo", "writer", "failure", 1, "failed", "fixture")
    store.enqueue_job(owner_key("tenant", "bob"), turn, {})

    def status():
        response = client.get(f"{API}/status")
        assert response.status_code == 200
        return response.json()["result"]

    assert status() == {
        "model_extraction": True,
        "semantic_backend": "lexical",
        "semantic_model": None,
        "queue_pending": 1,
        "queue_failed": 1,
    }
    service.embedding_provider = SimpleNamespace(
        query_cache_key=AsyncMock(return_value=("tenant", "provider-fingerprint", "text")),
    )
    config = SimpleNamespace(
        api_base="http://127.0.0.1:19433/_disabled-provider/v1",
        credentials=[],
        _effective_model=lambda: "provider-model",
    )
    service.vector_config_resolver = SimpleNamespace(
        resolve=AsyncMock(
            return_value=SimpleNamespace(
                embedding=SimpleNamespace(dense=config, hybrid=None),
            )
        )
    )
    assert status()["semantic_backend"] == "lexical"
    service.embedding_provider.query_cache_key.assert_not_called()
    config.api_base = "https://embedding.example"
    assert status() == {
        "model_extraction": True,
        "semantic_backend": "provider",
        "semantic_model": "provider-model",
        "queue_pending": 1,
        "queue_failed": 1,
    }
    app.state.super_memory_embedder = SimpleNamespace(model_id="local-model", embed=AsyncMock())
    app.state.config.super_memory_model_extraction = False
    caller[0] = RequestContext(UserIdentifier("tenant", "bob"), Role.USER)
    assert status() == {
        "model_extraction": False,
        "semantic_backend": "local",
        "semantic_model": "local-model",
        "queue_pending": 1,
        "queue_failed": 0,
    }
    store.delete_identity("tenant", "bob")
    assert status()["queue_pending"] == 0


def test_add_and_complete_index_new_and_updated_memories(api):
    client, _, _, app, path, service = api
    embed = AsyncMock(return_value=[1.0, 0.0])
    app.state.super_memory_embedder = SimpleNamespace(model_id="e5", embed=embed)
    service.embedding_provider = SimpleNamespace(query_cache_key=AsyncMock())
    manual = {**TEXT, "l0": "Manual memory"}
    managed = post(client, "memories", manual)["id"]
    (learned,) = post(client, "turns/complete", {**TURN, "candidates": [CANDIDATE]})["ids"]
    updated = {**CANDIDATE, "l1": "Updated overview", "l2": TEXT["l2"] + " Keep a backup."}
    assert post(
        client,
        "turns/complete",
        {
            **TURN,
            "turn": "two",
            "candidates": [updated],
        },
    )["ids"] == [learned]
    assert [call.args[0] for call in embed.await_args_list] == [
        f"{manual['l0']}\n{manual['l1']}",
        f"{TEXT['l0']}\n{TEXT['l1']}",
        f"{TEXT['l0']}\n{updated['l1']}",
    ]
    with sqlite3.connect(path) as db:
        assert set(db.execute("SELECT memory_id,model FROM recall_vectors")) == {
            (managed, "local:e5"),
            (learned, "local:e5"),
        }
    hits = post(
        client,
        "memories/recall",
        {
            "project": "repo",
            "scope": "all",
            "query": "unrelated paraphrase",
            "semantic": True,
        },
    )["items"]
    assert {hit["id"] for hit in hits} == {managed, learned}
    embed.assert_awaited_with("unrelated paraphrase", is_query=True)
    service.embedding_provider.query_cache_key.assert_not_called()


@pytest.mark.parametrize(
    ("reaction", "utility", "state"),
    [
        ("confirmed", 1, "active"),
        ("corrected", -1, "dormant"),
    ],
)
def test_model_reaction_updates_previous_turn_memories(api, reaction, utility, state):
    client, _, _, _, path, service = api
    managed = post(client, "memories", {**TEXT, "l0": "Pinned reference", "priority": "P0"})["id"]
    response = client.put(f"{API}/memories/{managed}/resident", json={"pinned": True})
    assert response.status_code == 200
    snapshot = post(client, "turns/begin", {**TURN, "query": TEXT["l0"]})
    (learned,) = post(
        client,
        "turns/complete",
        {
            **TURN,
            "snapshot_id": snapshot["id"],
            "candidates": [CANDIDATE],
        },
    )["ids"]
    model = AsyncMock(return_value=json.dumps({"candidates": [], "reaction": reaction}))
    service.vlm_resolver = SimpleNamespace(
        get_vlm=AsyncMock(
            return_value=SimpleNamespace(
                get_completion_async=model,
            )
        )
    )
    body = {
        **TURN,
        "turn": "reaction",
        "messages": [
            {"role": "user", "content": "The previous memory is " + reaction + "."},
            {"role": "assistant", "content": "I understand your feedback."},
        ],
    }
    assert post(client, "turns/complete", body) == {"status": "completed", "ids": []}
    post(client, "turns/complete", body)
    model.assert_awaited_once()
    prompt = model.await_args.kwargs["messages"][1]["content"]
    assert "Preceding turn memory titles" in prompt
    assert TEXT["l0"] in prompt
    assert "Pinned reference" in prompt
    with sqlite3.connect(path) as db:
        assert db.execute(
            "SELECT utility,dormant FROM memory WHERE id=?", (learned,)
        ).fetchone() == (
            utility,
            int(state == "dormant"),
        )
        assert db.execute(
            "SELECT utility,dormant FROM memory WHERE id=?", (managed,)
        ).fetchone() == (
            utility,
            0,
        )
        assert db.execute("SELECT count(*) FROM events WHERE kind LIKE 'user_%'").fetchone() == (2,)


@pytest.mark.parametrize("interrupted", [False, True])
def test_durable_extraction_resumes_after_store_restart(api, monkeypatch, interrupted):
    client, _, caller, app, path, service = api
    reference = "{{ov_privacy:alice:viking://~/privacy/fixture/target#/values/token}}"
    service.privacy_sanitizer = SimpleNamespace(
        sanitize=AsyncMock(
            side_effect=lambda text, **_: SimpleNamespace(
                content=text.replace("private-value", reference)
            )
        )
    )
    model = AsyncMock(return_value=json.dumps([CANDIDATE]))
    service.vlm_resolver = SimpleNamespace(
        get_vlm=AsyncMock(
            return_value=SimpleNamespace(
                get_completion_async=model,
            )
        )
    )
    embed = AsyncMock(return_value=[1.0, 0.0])
    app.state.super_memory_embedder = SimpleNamespace(model_id="e5", embed=embed)
    body = {
        **TURN,
        "async_extract": True,
        "code_edits": [{"path": "src/private-value.py", "diff": "+new line"}],
        "messages": [
            {"role": "user", "content": "Remember the private-value configuration rule."},
            {"role": "assistant", "content": "The configuration rule is documented."},
        ],
    }
    with monkeypatch.context() as patch:
        patch.setattr(routes, "_start_extraction_worker", AsyncMock())
        assert post(client, "turns/complete", body) == {"status": "queued", "ids": []}
        assert post(client, "turns/complete", body) == {"status": "queued", "ids": []}
    if interrupted:
        app.state.super_memory.mark_job(
            owner_key("tenant", "alice"), "repo", "writer", "one", 1, "running"
        )
    app.state.super_memory = SuperMemory(path)
    (job,) = app.state.super_memory.pending_jobs()
    assert job["status"] == ("running" if interrupted else "pending")
    assert "private-value" not in job["payload"]
    assert reference in job["payload"]
    caller[0] = RequestContext(UserIdentifier("tenant", "bob"), Role.USER)

    async def resume():
        await routes.resume_pending_jobs(app)
        await asyncio.gather(*app.state.super_memory_extractions.values())

    client.portal.call(asyncio.wait_for, resume(), 5)
    model.assert_awaited_once()
    assert embed.await_count == 2
    assert reference in model.await_args.kwargs["messages"][1]["content"]
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT status,attempts,payload FROM extraction_jobs").fetchall() == [
            ("completed", 2 if interrupted else 1, "{}"),
        ]
        assert db.execute(
            "SELECT owner FROM memory JOIN recall_vectors ON id=memory_id"
        ).fetchall() == [(owner_key("tenant", "alice"),)] * 2


def test_local_embedder_ignores_missing_model_and_optional_runtime(tmp_path, monkeypatch):
    assert load_local_embedder(tmp_path / "missing") is None
    (tmp_path / "model.onnx").touch()
    assert load_local_embedder(tmp_path) is None
    (tmp_path / "tokenizer.json").write_text("{}", encoding="utf-8")
    monkeypatch.setitem(sys.modules, "numpy", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    assert load_local_embedder(tmp_path) is None


def test_vocabulary_bin_tokenizer(tmp_path):
    pieces = ("<s>", "<pad>", "</s>", "<unk>", "▁", "▁a", "b", "▁ab", "▁abb", "▁～", "▁~")
    scores = (0, 0, 0, 0, -8, -1, -1, -4, 0, -1, -1)
    encoded = "\x00".join(pieces).encode("utf-8")
    data = struct.pack("<7I", 827742786, len(pieces), 3, 0, 2, 1, len(encoded))
    data += struct.pack("<11f2I", *scores, 1, 8) + encoded
    path = tmp_path / "vocabulary.bin"
    path.write_bytes(b"\x00" * 4 + data[4:])
    with pytest.raises(ValueError, match="magic"):
        VocabularyBinTokenizer(path)

    path.write_bytes(data)
    tokenizer = VocabularyBinTokenizer(path)
    assert tokenizer.encode("ａ\x01ｂｂ\t\u200f  ～雪山\u2581~") == [0, 5, 6, 6, 9, 3, 10, 2]
    assert tokenizer.encode(" a ") == [0, 5, 4, 2]
    assert tokenizer.encode("b" * 520) == [0, 4, *([6] * 509), 2]


def test_download_local_e5_model_verifies_files_before_promotion(tmp_path, monkeypatch):
    model = super_memory_embedder.DEFAULT_E5_MODEL
    payloads = {"model.onnx": b"model", "tokenizer.json": b"tokenizer"}
    assets = {
        name: {
            "path": model["files"][name]["path"],
            "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
        for name, payload in payloads.items()
    }
    monkeypatch.setattr(super_memory_embedder, "DEFAULT_E5_MODEL", {**model, "files": assets})
    urls = []

    def fetch(url, *, timeout):
        urls.append(url)
        if url.startswith("https://hf-mirror.com/"):
            return BytesIO(b"wrong" if url.endswith(".onnx") else b"short")
        return BytesIO(payloads["model.onnx" if url.endswith(".onnx") else "tokenizer.json"])

    monkeypatch.setattr(super_memory_embedder, "urlopen", fetch)
    target = tmp_path / "models" / model["id"]
    assert super_memory_embedder.download_local_e5_model(target) == target
    assert urls == [
        f"https://{host}/{model['repository']}/resolve/{model['revision']}/{asset['path']}"
        for asset in assets.values()
        for host in model["hosts"]
    ]
    assert {path.name for path in target.iterdir()} == {*payloads, "ready.json"}
    for name, payload in payloads.items():
        assert (target / name).read_bytes() == payload
    assert json.loads((target / "ready.json").read_text(encoding="utf-8"))["id"] == model["id"]
    assert super_memory_embedder.find_local_e5_model(tmp_path) == target
    urls.clear()
    assert super_memory_embedder.download_local_e5_model(target) == target
    assert urls == []


def test_reversing_running_extraction_cancels_job_without_snapshot(api):
    client, _, _, app, path, service = api
    started, release = asyncio.Event(), asyncio.Event()

    async def extract(**_):
        started.set()
        await release.wait()
        return json.dumps([CANDIDATE])

    service.vlm_resolver = SimpleNamespace(
        get_vlm=AsyncMock(
            return_value=SimpleNamespace(
                get_completion_async=extract,
            )
        )
    )
    body = {
        **TURN,
        "async_extract": True,
        "messages": [
            {"role": "user", "content": "Keep the documented configuration rule."},
            {"role": "assistant", "content": "The configuration rule is documented."},
        ],
    }
    assert post(client, "turns/complete", body)["status"] == "queued"
    try:
        client.portal.call(asyncio.wait_for, started.wait(), 5)
        assert post(client, "turns/reverse", TURN)["reversed"] is True
    finally:
        client.portal.call(release.set)

    async def drain():
        await asyncio.gather(*app.state.super_memory_extractions.values())

    client.portal.call(asyncio.wait_for, drain(), 5)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT status,payload FROM extraction_jobs").fetchone() == (
            "cancelled",
            "{}",
        )
        assert db.execute("SELECT count(*) FROM memory").fetchone() == (0,)
    assert post(client, "turns/complete", body) == {"status": "reversed", "ids": []}


@pytest.mark.asyncio
async def test_local_embedder_uses_e5_prefixes_and_masked_normalized_pooling(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")

    (tmp_path / "model.onnx").touch()
    (tmp_path / "tokenizer.json").touch()
    (tmp_path / "ready.json").write_text('{"id":"e5-fixture"}', encoding="utf-8")
    texts = []

    def encode(text):
        texts.append(text)
        return SimpleNamespace(ids=[1, 2, 0], attention_mask=[1, 1, 0])

    def run(outputs, inputs):
        assert outputs == ["last_hidden_state"]
        assert inputs["attention_mask"].tolist() == [[1, 1, 0]]
        return [np.asarray([[[6, 0], [0, 8], [100, 100]]], dtype=np.float32)]

    tokenizer = SimpleNamespace(
        enable_truncation=lambda **_: None, no_padding=lambda: None, encode=encode
    )
    session = SimpleNamespace(
        get_inputs=lambda: [
            SimpleNamespace(name=name, type="tensor(int64)")
            for name in (
                "input_ids",
                "attention_mask",
                "token_type_ids",
            )
        ],
        get_outputs=lambda: [SimpleNamespace(name="last_hidden_state")],
        run=run,
    )

    def create_session(path, *, sess_options, providers):
        assert path == str(tmp_path / "model.onnx")
        assert providers == ["CPUExecutionProvider"]
        assert vars(sess_options) == {
            "graph_optimization_level": "all",
            "intra_op_num_threads": 4,
            "inter_op_num_threads": 1,
            "enable_cpu_mem_arena": False,
            "enable_mem_pattern": False,
        }
        return session

    monkeypatch.setattr(super_memory_embedder.os, "cpu_count", lambda: 16)
    monkeypatch.setitem(
        sys.modules,
        "tokenizers",
        SimpleNamespace(
            Tokenizer=SimpleNamespace(from_file=lambda _: tokenizer),
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "onnxruntime",
        SimpleNamespace(
            InferenceSession=create_session,
            SessionOptions=SimpleNamespace,
            GraphOptimizationLevel=SimpleNamespace(ORT_ENABLE_ALL="all"),
        ),
    )
    embedder = load_local_embedder(tmp_path)
    assert embedder.model_id == "e5-fixture"
    assert await embedder.embed("memory") == pytest.approx([0.6, 0.8])
    assert await embedder.embed("x" * 3001, is_query=True) == pytest.approx([0.6, 0.8])
    assert texts == ["passage: memory", "query: " + "x" * 3000]


def test_vlm_settings_keep_secret_only_for_same_provider_and_allow_header_clear():
    from openviking_cli.utils.config.vlm_config import VLMConfig

    current = VLMConfig.model_validate(
        {
            "provider": "openai",
            "model": "old-model",
            "api_base": "https://example.test/v1",
            "api_key": "fixture-secret",
            "extra_headers": {"x-fixture": "present"},
        }
    )
    body = routes.VLMSettingsRequest(
        provider="openai",
        model="new-model",
        api_base="https://example.test/v1",
        extra_headers={},
    )

    updated = routes._configured_vlm(body, current)

    assert updated._get_effective_api_key() == "fixture-secret"
    assert updated.extra_headers == {}
    assert "api_key" not in routes._public_vlm_settings(updated)

    switched_provider = routes._configured_vlm(
        body.model_copy(
            update={"provider": "litellm", "model": "openai/new-model", "clear_api_key": True}
        ),
        current,
    )
    assert switched_provider._get_effective_api_key() is None
    assert switched_provider.is_available()


def test_vlm_settings_api_masks_key_and_saves_changes_immediately(api):
    from openviking_cli.utils.config.vlm_config import VLMConfig

    client, _, caller, app, path, _ = api
    app.state.config.auth_mode = "dev"
    caller[0] = RequestContext(UserIdentifier("tenant", "alice"), Role.ROOT)
    app.state.super_memory_vlm_config = VLMConfig.model_validate(
        {
            "provider": "openai",
            "model": "old-model",
            "api_base": "https://example.test/v1",
            "api_key": "fixture-secret",
        }
    )
    app.state.super_memory_vlm_config_path = path.parent / "vlm-config.json"

    current = client.get(f"{API}/settings/vlm")
    assert current.status_code == 200
    assert "fixture-secret" not in current.text
    assert current.json()["result"]["api_key_configured"] is True

    updated = client.put(
        f"{API}/settings/vlm",
        json={
            "provider": "openai",
            "model": "new-model",
            "api_base": "https://example.test/v2",
            "api_key": "",
            "extra_headers": {"x-client": "studio"},
        },
    )
    assert updated.status_code == 200, updated.text
    assert "fixture-secret" not in updated.text
    assert app.state.super_memory_vlm_config.model == "new-model"
    saved = json.loads(app.state.super_memory_vlm_config_path.read_text(encoding="utf-8"))
    assert saved["model"] == "new-model"
    assert saved["api_key"] == "fixture-secret"
    assert saved["extra_headers"] == {"x-client": "studio"}
