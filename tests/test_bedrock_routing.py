"""Exercise the actual AWS event decoder and SDK content objects without provider traffic."""

import asyncio
import base64
import json
import struct
import zlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from google.genai import types

from backend.app.services import llm_router as router
from backend.app.services.blueprint.validator import run_batched_blueprint_llm_review_sync
from backend.app.services.interview.followup_policy import stream_turn_decision
from backend.app.services.interview.personalization import generate_candidate_personalization
from backend.app.services.question_generation import provider


@pytest.fixture(autouse=True)
def isolated_routes(monkeypatch):
    manager = Mock(key_count=1)
    manager.get_client.side_effect = AssertionError("Unexpected Gemini request")
    monkeypatch.setattr(router, "GEMINI_KEY_MANAGER", manager)
    monkeypatch.setattr(router, "GEMINI_CIRCUIT_BREAKER", router.GeminiCircuitBreaker(failure_threshold=1))
    monkeypatch.setattr(router, "get_bedrock_bearer_token", lambda: "synthetic")
    monkeypatch.setattr(router, "get_bedrock_model_candidates", lambda *args: ["primary", "secondary"])
    monkeypatch.setattr(router, "get_backup_api_key", lambda: None)
    monkeypatch.setattr(router, "BEDROCK_CLIENT", Mock(spec=[]))
    monkeypatch.setenv("AI_FAILOVER_ENABLED", "true")
    monkeypatch.setenv("AI_FAILOVER_CANDIDATE_DATA", "false")
    monkeypatch.setenv("GEMINI_MOCK", "false")
    return manager


def _event(name, payload):
    # AWS EventStream frame, with a string header, prelude CRC and message CRC.
    header = b"\x0b:event-type\x07" + struct.pack(">H", len(name)) + name.encode()
    data = json.dumps(payload).encode()
    prelude = struct.pack(">II", 16 + len(header) + len(data), len(header))
    msg = prelude + struct.pack(">I", zlib.crc32(prelude)) + header + data
    return msg + struct.pack(">I", zlib.crc32(msg))


def _delta(text):
    return _event("contentBlockDelta", {"delta": {"text": text}})


def _http(monkeypatch, handler):
    client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(router, "BEDROCK_CLIENT", SimpleNamespace(get_sync_client=lambda: client))


def test_streamed_followup_with_open_breaker(monkeypatch, isolated_routes):
    router.GEMINI_CIRCUIT_BREAKER.record_failure("503")
    requests = []

    def handler(request):
        requests.append(request.url.path)
        if "primary" in request.url.path:
            return httpx.Response(429)
        frames = _delta("FOLLOW") + _delta("UP\nHow did you measure latency?")
        frames += _event("messageStop", {"stopReason": "end_turn"})
        return httpx.Response(200, stream=httpx.ByteStream(frames))

    _http(monkeypatch, handler)
    spoken = AsyncMock()
    decision = asyncio.run(stream_turn_decision(
        interviewer_brief="Technical interviewer", question_text="What did you change?",
        skill_name="SQL", priority_tier="P0", expected_key_points=["measurement"],
        coverage_status={}, candidate_answer="I added an index to our busiest table and reduced query latency.",
        follow_up_count=0, follow_up_depth_allowed=2, on_sentence=spoken,
    ))
    assert requests == ["/model/primary/converse-stream", "/model/secondary/converse-stream"]
    assert (decision.action, decision.provider, decision.model_name) == ("follow_up", "bedrock", "secondary")
    spoken.assert_awaited_once_with("How did you measure latency?")
    assert router.GEMINI_CIRCUIT_BREAKER.state == "OPEN"
    isolated_routes.get_client.assert_not_called()


def test_interrupted_stream_never_switches_models(monkeypatch, isolated_routes):
    handler = Mock(return_value=httpx.Response(200, content=_delta("Already started")))
    _http(monkeypatch, handler)
    stream = router.get_gemini_client().models.generate_content_stream(contents="prompt")
    assert next(stream).text == "Already started"
    with pytest.raises(router.ProviderUnavailableError, match="messageStop"):
        next(stream)
    assert handler.call_count == 1
    isolated_routes.get_client.assert_not_called()


def test_actual_legacy_pdf_plan_request(monkeypatch, isolated_routes):
    pdf = b"%PDF-1.4\nsynthetic\xff"
    post = Mock(return_value=(json.dumps({
        "generation_metadata": {"model": "invented", "generated_at": "today", "input_snapshot_hash": "id"},
        "questions": [{"question_index": 0, "question_text": "Why SQL?"}],
    }), "nova:0", None))
    monkeypatch.setattr(router, "_post_bedrock_converse_sync", post)
    monkeypatch.setattr(provider, "build_prompt", lambda _: "Generate for this JD")
    result = provider._generate_sync(None, pdf)
    blocks = post.call_args.args[2]["messages"][0]["content"]
    assert blocks == [
        {"document": {"format": "pdf", "name": "Document 1",
                      "source": {"bytes": base64.b64encode(pdf).decode("ascii")}}},
        {"text": "Generate for this JD"},
    ]
    assert result.plan.generation_metadata.model == "bedrock:nova:0"
    isolated_routes.get_client.assert_not_called()


def test_binary_part_never_stringified_or_silently_forwarded(isolated_routes):
    part = types.Part.from_bytes(data=b"synthetic", mime_type="image/png")
    with pytest.raises(ValueError, match="PDF"):
        router.get_gemini_client().models.generate_content(contents=[part, "text"])
    isolated_routes.get_client.assert_not_called()


@pytest.mark.parametrize("token", ["synthetic", None])
@pytest.mark.parametrize("stream", [True, False])
def test_candidate_failover_is_blocked(monkeypatch, isolated_routes, token, stream):
    monkeypatch.setattr(router, "get_bedrock_bearer_token", lambda: token)
    _http(monkeypatch, lambda request: httpx.Response(503))
    models = router.get_gemini_client(candidate_data=True).models
    with pytest.raises(router.CandidateDataFailoverBlockedError):
        if stream:
            list(models.generate_content_stream(contents="answer"))
        else:
            models.generate_content(contents="resume")
    isolated_routes.get_client.assert_not_called()


def test_failed_question_generation_does_not_create_mock_plan(monkeypatch, isolated_routes):
    monkeypatch.setattr(router, "get_bedrock_bearer_token", lambda: None)
    monkeypatch.setattr(provider, "build_prompt", lambda _: "prompt")
    with pytest.raises(router.CandidateDataFailoverBlockedError):
        asyncio.run(provider.generate_questions(None, b"%PDF-synthetic"))
    isolated_routes.get_client.assert_not_called()


def test_model_validation_is_local_and_unknown_methods_fail_closed(isolated_routes):
    assert provider.validate_configured_models()["configured"]["modelId"] == "primary"
    client = router.get_gemini_client()
    with pytest.raises(AttributeError):
        client.models.list()
    with pytest.raises(AttributeError):
        client.files.upload()
    isolated_routes.get_client.assert_not_called()


def test_open_breaker_personalization_and_review(monkeypatch, isolated_routes):
    router.GEMINI_CIRCUIT_BREAKER.record_failure("503")
    post = Mock(side_effect=[
        ('{"intro_hook": "Could you introduce yourself and your recent SQL project?"}', "primary", None),
        ('{"is_approved":true}', "secondary:0", None),
    ])
    monkeypatch.setattr(router, "_post_bedrock_converse_sync", post)
    db = Mock(commit=AsyncMock(), refresh=AsyncMock())
    rows = [
        SimpleNamespace(id="app", job_id="job", full_name="Test Candidate"),
        SimpleNamespace(active_blueprint_id="bp", job_title="Analyst"),
        SimpleNamespace(id="bp", version=1), None, SimpleNamespace(parsed_text="SQL project"), None,
    ]
    results = [Mock(scalar_one_or_none=Mock(return_value=row)) for row in rows]
    results[3].scalars.return_value.all.return_value = []
    db.execute = AsyncMock(side_effect=results)
    personalization = asyncio.run(generate_candidate_personalization("app", db))
    assert personalization.status == "completed"
    assert "SQL project" in post.call_args.args[2]["messages"][0]["content"][0]["text"]
    review = run_batched_blueprint_llm_review_sync([{"section_type": "skill"}], "Entry", "Analyst")
    assert (review.review_provider, review.review_model) == ("bedrock", "secondary:0")
    assert router.GEMINI_CIRCUIT_BREAKER.state == "OPEN"
    isolated_routes.get_client.assert_not_called()


def test_gemini_only_when_permitted_and_circuit_closed(monkeypatch, isolated_routes):
    monkeypatch.setattr(router, "get_bedrock_bearer_token", lambda: None)
    monkeypatch.setenv("AI_FAILOVER_CANDIDATE_DATA", "true")
    isolated_routes.get_client.side_effect = None
    gemini = isolated_routes.get_client.return_value.models
    gemini.generate_content_stream.return_value = [SimpleNamespace(text="answer")]
    models = router.get_gemini_client(candidate_data=True).models
    chunks = list(models.generate_content_stream(contents="synthetic", model="fallback"))
    assert chunks[0].model_tag == "gemini:fallback"
    gemini.generate_content.side_effect = RuntimeError("503")
    with pytest.raises(RuntimeError, match="503"):
        models.generate_content(contents="synthetic")
    with pytest.raises(router.ProviderUnavailableError, match="circuit"):
        list(models.generate_content_stream(contents="synthetic"))
    assert isolated_routes.get_client.call_count == 2


def test_health_ping_is_explicit_and_cannot_override_candidate_policy(monkeypatch, isolated_routes):
    monkeypatch.setattr(router, "check_bedrock_health", lambda: {"status": "error"})
    isolated_routes._keys = [("synthetic", "GEMINI_API_KEY1")]
    isolated_routes.get_current_key.return_value = ("synthetic", "GEMINI_API_KEY1", 0)
    isolated_routes.get_client.side_effect = None
    generate = isolated_routes.get_client.return_value.models.generate_content
    generate.return_value = SimpleNamespace(text="pong")
    health = router.check_all_llm_health()
    assert generate.call_args.kwargs["contents"] == "ping"
    assert health["secondary_available"] is True
    assert health["status"] == "unavailable"


def test_global_failover_switch_blocks_non_candidate_gemini(monkeypatch, isolated_routes):
    monkeypatch.setattr(router, "get_bedrock_bearer_token", lambda: None)
    monkeypatch.setenv("AI_FAILOVER_ENABLED", "false")
    with pytest.raises(router.ProviderUnavailableError, match="disabled"):
        router.get_gemini_client().models.generate_content(contents="role")
    isolated_routes.get_client.assert_not_called()


def test_async_open_breaker_allows_only_authorized_backup(monkeypatch, isolated_routes):
    monkeypatch.setattr(router, "get_bedrock_bearer_token", lambda: None)
    router.GEMINI_CIRCUIT_BREAKER.record_failure("503")
    backup = Mock(return_value=('{"action":"follow_up"}', "openrouter:model:0"))
    monkeypatch.setattr(router, "call_backup_chat_sync", backup)
    decision, _ = asyncio.run(router.stream_decision_with_ack_first(system_prompt="sys", user_prompt="prompt"))
    assert decision is None
    backup.assert_not_called()
    monkeypatch.setenv("AI_FAILOVER_CANDIDATE_DATA", "true")
    decision, metrics = asyncio.run(router.stream_decision_with_ack_first(system_prompt="sys", user_prompt="prompt"))
    assert decision["action"] == "follow_up"
    assert (metrics["provider"], metrics["model_name"]) == ("openrouter", "model:0")
    assert backup.call_args.kwargs["include_bedrock"] is False
    isolated_routes.get_client.assert_not_called()
