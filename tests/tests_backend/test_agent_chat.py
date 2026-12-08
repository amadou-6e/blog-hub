from fastapi.testclient import TestClient

import backend.services.agent_chat as agent_chat
import backend.store as store

_USER_ID = "user_seed"


def _session(client: TestClient, provider: str = "anthropic") -> str:
    store.save_connection(
        _USER_ID, provider, token=f"web_session:{provider}", status="connected"
    )
    response = client.post("/api/agent-sessions", json={
        "provider": provider, "articleId": "art_001", "title": "Editor chat",
    })
    assert response.status_code == 201
    return response.json()["id"]


def _revision_id(client: TestClient) -> str:
    return client.get("/api/articles/art_001").json()["revision_id"]


def _turn(client: TestClient, session_id: str, content: str, run_jobs=None):
    response = client.post(
        f"/api/agent-sessions/{session_id}/turns",
        json={"content": content, "articleRevisionId": _revision_id(client)},
    )
    if response.status_code == 202 and run_jobs is not None:
        run_jobs()
    return response


def test_chat_turn_persists_message_native_tool_and_reply(client, monkeypatch, run_jobs):
    session_id = _session(client)
    monkeypatch.setattr(agent_chat.runner, "stream_chat", lambda **_kwargs: iter([
        {"type": "assistant_delta", "text": "Reading"},
        {"type": "tool_started", "toolId": "read-1", "name": "Read",
         "arguments": {"path": "article.md"}},
        {"type": "tool_completed", "toolId": "read-1", "status": "completed",
         "result": "article content"},
        {"type": "assistant_message", "text": "The introduction needs a concrete example."},
        {"type": "done", "exitCode": 0},
    ]))

    response = _turn(client, session_id, "Review the introduction", run_jobs)
    assert response.status_code == 202
    persisted = client.get(f"/api/agent-sessions/{session_id}").json()
    assert [message["role"] for message in persisted["messages"]] == ["user", "assistant"]
    assert persisted["tool_calls"][0]["name"] == "Read"
    assert persisted["tool_calls"][0]["status"] == "completed"
    assert persisted["status"] == "waiting_for_input"


def test_chat_turn_requires_connected_selected_provider(client):
    response = client.post("/api/agent-sessions", json={
        "provider": "openai", "articleId": "art_001", "title": "Editor chat",
    })
    session_id = response.json()["id"]
    turn = client.post(
        f"/api/agent-sessions/{session_id}/turns",
        json={"content": "Hello", "articleRevisionId": _revision_id(client)},
    )
    assert turn.status_code == 409
    assert "not connected" in turn.json()["detail"]


def test_provider_permission_request_becomes_resolvable_approval(
    client, monkeypatch, run_jobs,
):
    session_id = _session(client)
    monkeypatch.setattr(agent_chat.runner, "stream_chat", lambda **_kwargs: iter([
        {"type": "approval_required", "request": {
            "tool_name": "Edit", "path": "article.md",
        }},
        {"type": "done", "exitCode": 0},
    ]))
    _turn(client, session_id, "Rewrite the title", run_jobs)
    pending = client.get(f"/api/agent-sessions/{session_id}").json()
    assert pending["status"] == "waiting_for_approval"
    approval = pending["approvals"][0]

    resolved = client.post(
        f"/api/agent-sessions/{session_id}/approvals/{approval['id']}/resolve",
        json={"approved": True, "response": {"surface": "editor"}},
    )
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "approved"


def test_agent_edit_is_queued_until_next_turn(client, monkeypatch, run_jobs):
    session_id = _session(client)
    original = client.get("/api/articles/art_001").json()["content"]
    revised = original + "\n\nA queued conclusion."
    calls = []

    def stream_chat(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            text = (
                "BLOGHUB_ARTICLE_START\n" + revised
                + "\nBLOGHUB_ARTICLE_END\nI revised the conclusion."
            )
        else:
            text = "The queued conclusion is now in the article."
        return iter([{"type": "assistant_message", "text": text}])

    monkeypatch.setattr(agent_chat.runner, "stream_chat", stream_chat)
    first = _turn(client, session_id, "Revise the conclusion", run_jobs)
    assert first.status_code == 202
    assert client.get("/api/articles/art_001").json()["content"] == original
    patches = client.get("/api/articles/art_001/patches").json()["patches"]
    assert patches[0]["state"] == "pending"
    assert patches[0]["agentSessionId"] == session_id

    second = _turn(client, session_id, "Review that revision", run_jobs)
    assert second.status_code == 202
    assert second.json()["articleChanged"] is True
    assert client.get("/api/articles/art_001").json()["content"] == revised
    assert calls[1]["article_md"] == revised


def test_closing_session_applies_queued_agent_edit(client, monkeypatch, run_jobs):
    session_id = _session(client)
    original = client.get("/api/articles/art_001").json()["content"]
    revised = original + "\n\nFinal line."
    monkeypatch.setattr(agent_chat.runner, "stream_chat", lambda **_kwargs: iter([{
        "type": "assistant_message",
        "text": f"BLOGHUB_ARTICLE_START\n{revised}\nBLOGHUB_ARTICLE_END\nDone.",
    }]))
    _turn(client, session_id, "Add a final line", run_jobs)

    closed = client.post(
        f"/api/agent-sessions/{session_id}/close",
        json={"articleRevisionId": _revision_id(client)},
    )
    assert closed.status_code == 200
    assert closed.json()["articleChanged"] is True
    assert closed.json()["session"]["status"] == "completed"
    assert client.get("/api/articles/art_001").json()["content"] == revised


def test_queued_agent_edit_conflicts_with_newer_editor_revision(
    client, monkeypatch, run_jobs,
):
    session_id = _session(client)
    article = client.get("/api/articles/art_001").json()
    revised = article["content"] + "\n\nAgent line."
    monkeypatch.setattr(agent_chat.runner, "stream_chat", lambda **_kwargs: iter([{
        "type": "assistant_message",
        "text": f"BLOGHUB_ARTICLE_START\n{revised}\nBLOGHUB_ARTICLE_END",
    }]))
    _turn(client, session_id, "Add an agent line", run_jobs)
    saved = client.patch("/api/articles/art_001", json={
        "content": article["content"] + "\n\nEditor line.",
        "base_revision_id": article["revision_id"],
    })
    assert saved.status_code == 200

    conflict = client.post(
        f"/api/agent-sessions/{session_id}/close",
        json={"articleRevisionId": saved.json()["revision_id"]},
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "revision_conflict"


def test_worker_uses_exact_revision_snapshot(client, monkeypatch, run_jobs):
    session_id = _session(client)
    article = client.get("/api/articles/art_001").json()
    seen = {}
    monkeypatch.setattr(
        agent_chat.runner,
        "stream_chat",
        lambda **kwargs: seen.update(kwargs) or iter([{"type": "assistant_message", "text": "Read."}]),
    )
    _turn(client, session_id, "Read it", run_jobs)
    assert seen["article_md"] == article["content"]


def test_duplicate_turn_does_not_apply_queued_patch(client):
    session_id = _session(client)
    article = client.get("/api/articles/art_001").json()
    patch = store.add_patch(
        _USER_ID,
        article_id="art_001",
        label="Queued agent edit",
        removed=article["content"],
        added=article["content"] + "\n\nQueued line.",
        base_revision_id=article["revision_id"],
    )
    store.add_agent_output(
        _USER_ID, session_id, kind="article_patch", reference=patch["id"]
    )
    store.add_agent_event(_USER_ID, session_id, "turn_started", {"message_id": "active"})
    store.add_agent_event(_USER_ID, session_id, "assistant_delta", {"text": "Working"})

    duplicate = _turn(client, session_id, "Start another turn")
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "A response is already running"
    assert client.get("/api/articles/art_001").json()["content"] == article["content"]
    assert store.get_patch(_USER_ID, "art_001", patch["id"])["state"] == "pending"


def test_regeneration_cleanup_preserves_queued_agent_patch(client):
    session_id = _session(client)
    article = client.get("/api/articles/art_001").json()
    patch = store.add_patch(
        _USER_ID,
        article_id="art_001",
        label="Queued agent edit",
        removed=article["content"],
        added=article["content"] + "\n\nQueued line.",
        base_revision_id=article["revision_id"],
    )
    store.add_agent_output(
        _USER_ID, session_id, kind="article_patch", reference=patch["id"]
    )

    store.delete_patches(_USER_ID, "art_001")

    assert store.get_patch(_USER_ID, "art_001", patch["id"])["state"] == "pending"


def test_turn_event_payload_is_safe_in_session_api_and_sqlite(client, monkeypatch, run_jobs):
    session_id = _session(client)
    monkeypatch.setattr(agent_chat.runner, "stream_chat", lambda **_kwargs: iter([
        {"type": "checkpoint", "nativeSessionId": "native-123", "clientSecret": "event-sentinel"},
        {"type": "assistant_delta", "text": "See https://public.invalid/story and ABCD-EFGH"},
        {"type": "done", "exitCode": 0},
    ]))

    assert _turn(client, session_id, "Inspect it", run_jobs).status_code == 202
    result = client.get(f"/api/agent-sessions/{session_id}/export")
    assert result.status_code == 200
    assert "sentinel" not in result.text
    assert "ABCD-EFGH" not in result.text
    assert "https://public.invalid/story" in result.text
    assert "native-123" in result.text
    dump = "\n".join(store._backend._con.iterdump())
    assert "event-sentinel" not in dump
    assert "ABCD-EFGH" not in dump


def test_incomplete_runner_stream_has_reconciliation_and_is_not_replayed(
    client, monkeypatch, run_jobs,
):
    import httpx

    session_id = _session(client)
    calls = []

    def interrupted(request):
        calls.append(request.url.path)
        return httpx.Response(200, text=(
            '{"type":"assistant_delta","text":"callback_code=stream-sentinel"}\n'
        ))

    monkeypatch.setattr(agent_chat.runner, "_client", lambda: httpx.Client(
        transport=httpx.MockTransport(interrupted), base_url="http://runner.invalid"
    ))
    accepted = _turn(client, session_id, "Inspect it", run_jobs)
    assert accepted.status_code == 202
    assert run_jobs(force_retries=True) == 0
    assert calls == ["/chat/stream"]
    job = client.get(f"/api/jobs/{accepted.json()['jobId']}").json()
    assert job["status"] == "failed"
    persisted = client.get(f"/api/agent-sessions/{session_id}")
    assert "did not confirm the turn outcome" in persisted.json()["error"]
    events = persisted.json()["events"]
    failure = next(event["data"] for event in events if event["kind"] == "turn_failed")
    assert failure["error_code"] == "runner_outcome_unknown"
    assert failure["outcome"] == "unknown"
    assert "Check" in failure["recovery"]
    assert "retry" not in failure["recovery"].lower()
    assert "stream-sentinel" not in persisted.text


def test_legacy_tool_lookup_key_cannot_leak_through_session_export(client):
    session_id = _session(client)
    path = f"/api/agent-sessions/{session_id}/tool-calls"
    created = client.post(path, json={"idempotency_key": "safe-key", "name": "Read"})
    assert created.status_code == 201
    tool_id = created.json()["toolCall"]["id"]

    # Simulate the canonical value stored before the expanded diagnostic policy.
    original_key = "https://login.invalid/callback?code=historical-sentinel"
    db = store._backend._con
    db.execute("UPDATE agent_tool_calls SET idempotency_key=? WHERE id=?", (original_key, tool_id))
    db.commit()

    duplicate = client.post(path, json={"idempotency_key": original_key, "name": "Read"})
    assert duplicate.status_code == 200 and duplicate.json()["toolCall"]["id"] == tool_id
    exported = client.get(f"/api/agent-sessions/{session_id}/export")
    assert exported.status_code == 200
    assert "historical-sentinel" not in duplicate.text + exported.text
    assert db.execute(
        "SELECT idempotency_key FROM agent_tool_calls WHERE id=?", (tool_id,),
    ).fetchone()[0] == original_key
