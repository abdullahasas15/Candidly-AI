"""The current voice milestone, from account creation through recruiter review."""
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from backend.app.database import AsyncSessionLocal
from backend.app.main import app
from backend.app.models import InterviewBlueprint, InterviewEvaluation, JobPosting
from backend.app.services.interview_v2 import plan_writer
from backend.app.services.interview_v2.runner import SessionRunner, load_real_session_script


@pytest.mark.asyncio
async def test_recruiter_and_student_interview_workflow(monkeypatch):
    client = TestClient(app)
    monkeypatch.setenv("INTERVIEW_EVALUATION_ENABLED", "false")

    generation_available = False

    async def generate_test_questions(system_prompt, user_prompt):
        if not generation_available:
            return None
        import json
        outline = json.loads(user_prompt.split("=== PLAN SKELETON (SLOTS TO COMPLETE) ===")[1].split("=== CONSTRAINTS ===")[0])
        return {"slots": [{"id": slot["id"], "text": f"How would you test {slot['kind']} in your Python service?"} for slot in outline["slots"]]}

    # Keep the production plan writer and replace only its external model call.
    original_ensure = plan_writer.ensure_session_script_plan

    async def ensure_offline(db, session, **kwargs):
        return await original_ensure(db, session, llm_fn=generate_test_questions, **kwargs)

    monkeypatch.setattr(plan_writer, "ensure_session_script_plan", ensure_offline)

    def account(role):
        email = f"{uuid.uuid4().hex}@example.test"
        credentials = {"email": email, "password": "local-test-password", "role": role}
        signed_up = client.post("/api/auth/signup", json={
            **credentials, "full_name": role.title(), "company_name": "Interview Test",
        })
        assert signed_up.status_code == 201, signed_up.text
        logged_in = client.post("/api/auth/login", json=credentials)
        assert logged_in.status_code == 200
        headers = {"Authorization": "Bearer " + logged_in.json()["access_token"]}
        assert client.get("/api/auth/me", headers=headers).json()["email"] == email
        return headers

    recruiter = account("recruiter")
    student = account("candidate")
    other_student = account("candidate")
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/jobs", headers=student).status_code == 200
    from backend.app.services.role_templates import load_role_templates
    async with AsyncSessionLocal() as db:
        await load_role_templates(db)
    response = client.get("/api/role-templates/sde_intern/skills?seniority=entry", headers=recruiter)
    assert response.status_code == 200
    template = response.json()
    job = client.post("/api/jobs", headers=recruiter, json={
        "job_title": "Backend intern", "department": "Engineering",
        "integrity_policy_tier": "Strict",  # legacy clients cannot override the policy
        "role_key": template["role_key"], "role_template_id": template["role_template_id"],
        "role_template_version": template["role_template_version"], "skills": template["skills"],
    })
    assert job.status_code == 201, job.text
    assert "integrity_policy_tier" not in job.json()
    job_id = job.json()["id"]
    async with AsyncSessionLocal() as db:
        from backend.app.services.blueprint.persistence import ensure_job_blueprint, get_job_blueprint
        assert (await db.get(JobPosting, job_id)).integrity_policy_tier == "standard"
        await ensure_job_blueprint(db, job_id)
        blueprint = await get_job_blueprint(db, job_id)
        assert blueprint.status == "approved"
        assert any(section.expectations for section in blueprint.sections)
        assert all(not section.questions for section in blueprint.sections)

    def apply(headers):
        response = client.post("/api/applications", headers=headers, json={
            "job_id": job_id, "full_name": "Test Candidate", "email": "test@example.test",
        })
        assert response.status_code == 201, response.text
        return response.json()["id"]

    app_id = apply(student)
    other_id = apply(other_student)
    assert [row["id"] for row in client.get("/api/candidate/applications", headers=student).json()] == [app_id]
    from unittest.mock import AsyncMock
    from backend.app.services.interview import personalization
    monkeypatch.setattr("backend.app.main.parse_resume_with_llm", AsyncMock(return_value={
        "skills": ["Python"], "projects": [], "contact_info": {}, "work_experience": [],
    }))
    monkeypatch.setattr(personalization, "generate_candidate_personalization", AsyncMock(return_value=None))
    resumed = client.post(f"/api/applications/{app_id}/resume", headers=student,
                          files={"file": ("resume.txt", b"Backend engineer. Skills: Python.", "text/plain")})
    assert resumed.status_code == 200, resumed.text
    submitted = client.patch(f"/api/applications/{app_id}/submit", headers=student, json={})
    assert submitted.status_code == 200, submitted.text
    failed = client.get("/api/candidate/applications", headers=student).json()[0]
    assert failed["interview_generation_status"] == "failed" and not failed["interview_ready"]
    assert client.get(f"/api/applications/{app_id}/interview-session", headers=student).status_code == 409
    generation_available = True
    assert client.post(f"/api/applications/{app_id}/interview-generation", headers=student).status_code == 202
    ready = client.get("/api/candidate/applications", headers=student).json()[0]
    assert ready["interview_ready"] and ready["interview_generation_status"] == "succeeded"
    session = client.get(f"/api/applications/{app_id}/interview-session", headers=student)
    assert session.status_code == 200, session.text
    sid = session.json()["id"]
    route = f"/api/interview-sessions/{sid}"
    assert client.get(route, headers=other_student).status_code == 404

    plan = client.get(f"/api/applications/{app_id}/interview-plan", headers=recruiter).json()
    qid = plan["questions"][0]["id"]
    edited = "Which Python project would you like to discuss?"
    question_url = f"/api/applications/{app_id}/questions/{qid}"
    saved = client.patch(question_url, headers=recruiter, json={"question_text": edited})
    assert saved.status_code == 200, saved.text
    loaded, script = await load_real_session_script(sid)
    assert next(slot for slot in loaded.runtime_state["script_plan"]["slots"] if slot["id"] == qid)["question_text"] == edited

    started = client.post(route + "/start", headers=student)
    assert started.status_code == 200, started.text
    assert client.patch(question_url, headers=recruiter, json={"question_text": edited}).status_code == 409
    assert client.post(route + "/ws-ticket", headers=student).json()["ticket"]
    runner = SessionRunner(session_id=sid, script=script)
    turn = {"turn_index": 1, "question_index": 0, "answer": "I built a service."}
    await runner._handle_persist(turn.copy())
    await runner._handle_persist({**turn, "answer": "I built a Python service and measured its latency."})
    await runner.flush_transcript()

    ended = client.post(route + "/end", headers=student)
    assert ended.status_code == 200, ended.text
    assert client.post(route + "/ws-ticket", headers=student).status_code == 409
    review = client.get(f"/api/applications/{app_id}/scorecard", headers=recruiter)
    assert review.status_code == 200, review.text
    assert [row["text"] for row in review.json()["transcript_turns"]] == ["I built a Python service and measured its latency."]
    assert review.json()["evaluation"] is None
    async with AsyncSessionLocal() as db:
        assert await db.scalar(select(InterviewEvaluation.id).where(InterviewEvaluation.session_id == sid)) is None

    decision = client.post(f"/api/applications/{app_id}/decision", headers=recruiter,
                           json={"decision": "advance", "notes": "Invite to the next round."})
    assert decision.status_code == 200, decision.text
    assert decision.json()["status"] == "advanced"
    assert client.delete(f"/api/candidate/applications/{app_id}", headers=other_student).status_code == 404
    assert client.delete(f"/api/candidate/applications/{app_id}", headers=student).status_code == 204
    assert [row["id"] for row in client.get("/api/candidate/applications", headers=other_student).json()] == [other_id]


def test_practice_room_streams_greeting_and_drains_playback(monkeypatch):
    import asyncio
    import json
    from unittest.mock import AsyncMock, MagicMock
    from backend.app.services.interview_v2 import router

    client = TestClient(app)
    identity = {"email": f"{uuid.uuid4().hex}@example.test", "role": "candidate",
                "password": "local-test-password", "full_name": "Practice Candidate"}
    headers = {"Authorization": "Bearer " + client.post("/api/auth/signup", json=identity).json()["access_token"]}
    sid = client.post("/api/candidate/practice-interview", headers=headers).json()["id"]
    route = f"/api/interview-sessions/{sid}"
    assert client.post(route + "/start", headers=headers).status_code == 200
    ticket = client.post(route + "/ws-ticket", headers=headers).json()["ticket"]

    async def events():
        await asyncio.Event().wait()
        yield

    pcm = bytes(5760)
    async def speak(text):
        assert text.strip()
        yield pcm

    monkeypatch.setattr(router, "warm_bedrock_transport", AsyncMock())
    monkeypatch.setattr(router, "warmup_bridge_cache", AsyncMock())
    flux = AsyncMock()
    flux.stream_events = events
    speech = MagicMock(voice="test", speak=speak, connect=AsyncMock(), close=AsyncMock(), cancel=AsyncMock())
    monkeypatch.delenv("EOT_TIMEOUT_MS", raising=False)
    flux_factory = MagicMock(return_value=flux)
    monkeypatch.setattr(router, "FluxSTTClient", flux_factory)
    monkeypatch.setattr(router, "AuraTTSClient", lambda **kwargs: speech)
    # A transient provider timeout must leave the session available to retry
    # with a new single-use ticket, without advancing the greeting.
    flux.wait_until_ready.side_effect = [TimeoutError("handshake timed out"), None]
    with client.websocket_connect(f"/ws/interview/{sid}?ticket={ticket}") as socket:
        failure = socket.receive_json()
        assert failure["type"] == "SessionError" and failure["retryable"]
        assert socket.receive()["code"] == 1012
    router.warmup_bridge_cache.assert_not_called()
    router.warm_bedrock_transport.assert_not_called()
    flux.stop.assert_awaited_once()
    speech.close.assert_awaited_once()
    speech.connect.assert_awaited_once()
    speech.connect.reset_mock()
    ticket = client.post(route + "/ws-ticket", headers=headers).json()["ticket"]
    with client.websocket_connect(f"/ws/interview/{sid}?ticket={ticket}") as socket:
        assert socket.receive_json()["type"] == "SessionConnected"
        socket.send_json({"type": "client_ready"})
        assert socket.receive_json()["type"] == "SessionReady"
        saw_pcm = False
        for _ in range(15):
            message = socket.receive()
            if message.get("bytes"):
                assert message["bytes"] == pcm
                saw_pcm = True
                continue
            payload = json.loads(message["text"])
            assert payload["type"] != "SessionError", payload
            if payload["type"] == "TTSStarted":
                socket.send_json({"type": "playback_started", "speech_id": payload["speech_id"]})
            if payload["type"] == "TTSDone":
                socket.send_json({"type": "playback_ended", "speech_id": payload["speech_id"]})
                break
        assert saw_pcm
        socket.send_bytes(bytes(320))
        socket.send_json({"type": "ping"})
        while socket.receive_json()["type"] != "pong":
            pass
    speech.connect.assert_awaited_once()
    router.warmup_bridge_cache.assert_awaited_once()
    router.warm_bedrock_transport.assert_awaited_once()
    assert flux.send_audio.await_count == 1
    assert flux_factory.call_args.kwargs["eot_timeout_ms"] == 2500
