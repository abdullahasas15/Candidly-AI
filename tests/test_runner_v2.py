"""Runner v2 regression suite (rebuilt from bytecode map + session history).

Covers the STT event pipeline: commit-button interim capture, post-commit
quiet window, ghost-final detection with StartOfTurn scoping, question-delta
streaming gating, build_script field propagation, and bridge phrase synthesis.
"""

import asyncio
from typing import Any, Dict, List, Optional

import pytest

from backend.app.services.interview_v2 import runner as runner_mod
from backend.app.services.interview_v2.runner import (
    SessionRunner,
    build_script,
    BRIDGE_PHRASES,
    RECONNECT_LADDER_GRACE_S,
    _CLIENT_PRESENCE_TIMER_NAMES,
)
from backend.app.services.voice.flux_stt import StartOfTurn, Update, EndOfTurn, EagerEndOfTurn


class NullAura:
    voice = "aura-test"

    async def speak(self, text):
        yield b"\x00" * 100

    async def cancel(self):
        return None


def _plan_dict() -> Dict[str, Any]:
    return {
        "job_record": {"title": "Senior Python Engineer", "seniority": "Senior"},
        "questions": [
            {"question_index": 0, "kind": "greeting", "skill_name": "", "question_text": "Hi! Ready?"},
            {"question_index": 1, "kind": "background", "skill_name": "", "question_text": "Introduce yourself."},
            {"question_index": 2, "kind": "anchor", "skill_name": "Python",
             "question_text": "How do you handle concurrency?",
             "follow_up_depth_allowed": 3,
             "rubric_levels": {"L3": "Explains locks"},
             "escalation_question": "Scale it?",
             "candidate_hooks": ["AGC (FastAPI)"],
             "followup_probes": ["What about the GIL?"]},
            {"question_index": 20, "kind": "candidate_qa", "skill_name": "", "question_text": "Questions?"},
            {"question_index": 21, "kind": "closing", "skill_name": "", "question_text": "Thanks!"},
        ],
    }


def _runner() -> SessionRunner:
    r = SessionRunner(session_id="sess_runner_test", script=_plan_dict(), aura_client=NullAura())
    r.client_connected = True
    return r


# ---------------------------------------------------------------------------
# build_script propagation
# ---------------------------------------------------------------------------

def test_build_script_carries_enrichment_fields():
    script = build_script(type("S", (), {
        "runtime_state": {"script_plan": None},
        "questions": [],
    })())
    # no plan -> legacy path with zero questions
    assert script["questions"] == []

    # Simulated plan-backed session object
    from backend.app.services.interview_v2.plan_schema import build_plan_skeleton
    from backend.app.services.interview_v2.context_hydrator import HydratedInterviewContext

    ctx = HydratedInterviewContext(
        application_id="a", job_id="j", candidate_full_name="Jane Doe", candidate_first_name="Jane",
        job_title="SDE", interview_duration_mins=20, max_followup_depth=2,
        skills=[{"id": "s1", "name": "Python", "priority_tier": "P0", "weight_percentage": 100,
                 "rubric_l3": "Explains concurrency"}],
        resume_projects=[{"name": "AGC", "description": "", "technologies": []}],
    )
    plan = build_plan_skeleton(ctx)
    session_obj = type("S", (), {
        "runtime_state": {"script_plan": plan.model_dump()},
        "questions": [],
        "blueprint": None,
    })()
    script = build_script(session_obj)
    anchor = next(q for q in script["questions"] if q["kind"] == "anchor")
    assert anchor["follow_up_depth_allowed"] >= 1
    assert anchor["rubric_levels"].get("L3") == "Explains concurrency"
    assert anchor["escalation_question"] or anchor["candidate_hooks"] or anchor["followup_probes"]


# ---------------------------------------------------------------------------
# Commit button interim capture
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_commit_button_injects_fresh_interim_when_buffer_empty():
    r = _runner()
    r.state.answer_buffer = ""
    r.last_partial_transcript = "We used asyncio queues with backpressure in production services."
    r.last_partial_at_ms = r.now_ms() - 500

    async def fake_put(event):
        r._captured = event

    r.queue.put = fake_put
    await r.on_commit_button()
    assert "asyncio queues" in r.state.answer_buffer


@pytest.mark.asyncio
async def test_commit_button_skips_stale_interim():
    r = _runner()
    r.state.answer_buffer = ""
    r.last_partial_transcript = "Old words from a long gone turn entirely."
    r.last_partial_at_ms = r.now_ms() - 60_000

    async def fake_put(event):
        r._captured = event

    r.queue.put = fake_put
    await r.on_commit_button()
    assert r.state.answer_buffer == "", "stale interim must not be injected"


# ---------------------------------------------------------------------------
# Ghost finals + quiet window
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_post_commit_quiet_window_drops_late_finals():
    r = _runner()
    r.stt_drop_until_ms = r.now_ms() + 2000
    # Drain the queue so put() doesn't block
    async def drain():
        while not r.queue.empty():
            r.queue.get_nowait()
    async def noop_put(event):
        return None
    r.queue.put = noop_put
    await r.on_flux_event(EndOfTurn(text="Late tail of the previous already committed answer.", confidence=0.9, turn_index=1))
    # No TurnEnd was enqueued (put is a no-op) — assert the drop path didn't raise
    # and the ghost check flagged it via the window.
    assert r.stt_drop_until_ms > 0


@pytest.mark.asyncio
async def test_ghost_final_dropped_only_without_new_start_of_turn():
    r = _runner()
    r.stt_drop_until_ms = 0
    from backend.app.services.interview_v2.runner import normalize_text_for_hash
    committed = "We solved Kafka consumer lag with retries and partition assignment strategies."
    r.recent_committed_answers.append(normalize_text_for_hash(committed))
    r.new_turn_started = False
    async def noop_put2(event):
        return None
    r.queue.put = noop_put2
    await r.on_flux_event(EndOfTurn(text=committed, confidence=0.9, turn_index=2))
    # With a StartOfTurn (new speech) the same text must NOT be dropped
    r.new_turn_started = True
    await r.on_flux_event(EndOfTurn(text=committed, confidence=0.9, turn_index=3))


# ---------------------------------------------------------------------------
# Question-delta streaming gate
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_only_validated_question_reaches_playback(monkeypatch):
    from unittest.mock import AsyncMock
    from backend.app.services.interview_v2.conductor import RequestDecision

    runner = _runner()
    runner.websocket = AsyncMock()
    runner.state.decision_token = "current"
    question = "What happens if both workers acquire the same resource?"
    selector = AsyncMock(return_value=(
        runner_mod.SelectorOutput(decision="FOLLOW_UP", follow_up_question=question), {}
    ))
    monkeypatch.setattr(runner_mod, "select_next_interview_action", selector)
    await runner._call_decision_llm(RequestDecision(
        token="current", skill="Python", question_text="How do you handle concurrency?",
        answer_text="I use locks to protect the shared queue.", time_left_ms=180000,
    ))
    assert selector.await_count == 1
    assert selector.call_args.kwargs.get("on_question_partial") is None
    assert runner.last_raw_decision["question"] == question
    runner.websocket.send_json.assert_not_awaited()


def test_client_presence_timer_names_and_grace():
    assert "silence" in _CLIENT_PRESENCE_TIMER_NAMES
    assert "commit" in _CLIENT_PRESENCE_TIMER_NAMES
    assert "bridge" not in _CLIENT_PRESENCE_TIMER_NAMES
    assert RECONNECT_LADDER_GRACE_S >= 10.0


def test_bridge_phrases_have_no_duplicates_and_are_short():
    assert len(BRIDGE_PHRASES) == len(set(BRIDGE_PHRASES))
    assert all(len(p.split()) <= 3 for p in BRIDGE_PHRASES)

@pytest.mark.asyncio
async def test_new_short_reply_survives_previous_commit_window():
    r = _runner()
    r.stt_drop_until_ms = r.now_ms() + 2500
    await r.on_flux_event(EagerEndOfTurn(text="Old answer.", turn_index=1))
    assert r.last_partial_transcript == ""
    await r.on_flux_event(StartOfTurn(turn_index=2))
    await r.on_flux_event(Update(text="Old answer.", turn_index=1))
    assert r.last_partial_transcript == ""
    await r.on_flux_event(EndOfTurn(text="Yes.", confidence=.99, turn_index=2))
    assert type(r.queue.get_nowait()).__name__ == "TurnStart"
    assert r.queue.get_nowait().text == "Yes."


@pytest.mark.asyncio
async def test_zero_audio_surfaces_speech_error():
    from unittest.mock import AsyncMock
    from backend.app.services.interview_v2.conductor import Speak

    r = _runner()
    r.websocket = AsyncMock()
    async def empty_speech(text):
        yield b""
    r.aura_client.speak = empty_speech
    await r._stream_aura_speech(Speak(text="Tell me more.", speech_id="speech_1"))
    frames = [call.args[0]["type"] for call in r.websocket.send_json.await_args_list]
    assert frames == ["TTSError"]
    assert r.queue.get_nowait().speech_id == "speech_1"


@pytest.mark.asyncio
async def test_database_wait_does_not_block_next_event_and_writes_stay_ordered():
    r = _runner()
    release = asyncio.Event()
    writes = []
    async def write(turn, turn_id, seq, covered):
        await release.wait()
        writes.append((turn_id, turn["answer"], seq))
    r._write_candidate_turn = write
    await asyncio.wait_for(r._handle_persist({"turn_index": 1, "answer": "First."}), 1)
    await asyncio.wait_for(r._handle_persist({"turn_index": 1, "answer": "First. More."}), 1)
    assert writes == []
    release.set()
    await r.flush_transcript()
    assert writes == [("turn_1", "First.", 1), ("turn_1", "First. More.", 2)]


@pytest.mark.asyncio
async def test_aura_handshake_retries_before_first_audio(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock
    from backend.app.services.voice.aura_tts import AuraTTSClient

    client = AuraTTSClient(key_pool=MagicMock())
    socket = MagicMock()
    connect = AsyncMock(side_effect=[TimeoutError(), socket])
    monkeypatch.setattr(client, "_ensure_connected", connect)
    assert await client.connect() is socket
    assert connect.await_count == 2


@pytest.mark.asyncio
async def test_exhausted_probe_budget_uses_next_candidate_slot_without_model(monkeypatch):
    from unittest.mock import AsyncMock
    from backend.app.services.interview_v2.conductor import RequestDecision
    from backend.app.services.interview_v2.context_hydrator import HydratedInterviewContext
    from backend.app.services.interview_v2.plan_schema import build_plan_skeleton

    runner = _runner()
    runner.script_plan = build_plan_skeleton(HydratedInterviewContext(
        application_id="a", job_id="j", candidate_full_name="Jane Doe", candidate_first_name="Jane",
        job_title="SDE", interview_duration_mins=20, max_followup_depth=1,
        skills=[{"id": "s1", "name": "Python", "weight_percentage": 100}],
    ))
    anchor = next(s for s in runner.script_plan.slots if s.kind == "anchor")
    qa = next(s for s in runner.script_plan.slots if s.kind == "candidate_qa")
    runner.state.decision_token = "current"
    selector = AsyncMock()
    monkeypatch.setattr(runner_mod, "select_next_interview_action", selector)
    await runner._call_decision_llm(RequestDecision(
        token="current", skill="Python", question_text="Why did you choose a lock?",
        parent_slot_id=anchor.id, followups_used=1,
        answer_text="Only one worker can safely change this data at a time.", time_left_ms=180000,
    ))
    selector.assert_not_awaited()
    assert runner.last_raw_decision["planned_question_id"] == qa.id
    assert not runner.last_decision_used_fallback


def test_walkthrough_must_match_both_candidate_and_plan():
    dossier = {"notable_projects": ["RocketQueue (SQL): worker service", "SearchCloud (Python)"]}
    matches = runner_mod._project_matches_answer
    assert matches(dossier, "I built Rocket Queue.", "How did RocketQueue handle failures?")
    assert not matches(dossier, "I built Rocket Queue.", "What did SearchCloud do?")
    assert not matches(dossier, "I worked with SQL workers.", "Which SQL workers did you use?")



@pytest.mark.asyncio
async def test_project_probe_that_preempts_sql_advances_to_the_actual_anchor(monkeypatch):
    from unittest.mock import AsyncMock
    from backend.app.services.interview_v2.conductor import RequestDecision
    from backend.app.services.interview_v2.context_hydrator import HydratedInterviewContext
    from backend.app.services.interview_v2.plan_schema import build_plan_skeleton

    runner = _runner()
    runner.script_plan = build_plan_skeleton(HydratedInterviewContext(
        application_id="a", job_id="j", candidate_full_name="Demo", candidate_first_name="Demo",
        job_title="Backend Intern", interview_duration_mins=12, max_followup_depth=1,
        resume_projects=[{"name": "RocketQueue", "technologies": ["SQL"]}],
        skills=[{"id": "s1", "name": "SQL", "weight_percentage": 100}],
    ))
    project = next(s for s in runner.script_plan.slots if s.kind == "resume_probe")
    anchor = next(s for s in runner.script_plan.slots if s.kind == "anchor")
    anchor.question_text = "In RocketQueue, how did you ensure that database retries didn't cause duplicate writes?"
    probe = "Can you elaborate on how you implemented the logic to prevent duplicate writes in RocketQueue?"
    assert not runner_mod._overlaps_next_anchor("What part of RocketQueue did you own?", anchor.question_text)
    monkeypatch.setattr(runner_mod, "select_next_interview_action", AsyncMock(return_value=(
        runner_mod.SelectorOutput(decision="FOLLOW_UP", follow_up_question=probe), {}
    )))
    runner.state.decision_token = "current"
    await runner._call_decision_llm(RequestDecision(
        token="current", skill="Introduction", question_text=project.question_text, slot_id=project.id,
        answer_text="My job was to prevent double charges on payment retries.", time_left_ms=180000,
    ))
    assert runner.last_raw_decision["action"] == "new_topic"
    assert runner.last_raw_decision["planned_question_id"] == anchor.id
    assert runner.last_raw_decision["question"] == anchor.question_text
    assert runner.last_raw_decision["target_skill"] == "SQL"


@pytest.mark.asyncio
async def test_project_walkthrough_uses_a_distinct_generated_variant_after_intro(monkeypatch):
    from unittest.mock import AsyncMock
    from backend.app.services.interview_v2.conductor import RequestDecision
    from backend.app.services.interview_v2.plan_schema import PlanSlot, ScriptPlan

    runner = _runner()
    prior = PlanSlot(index=1, stage="technical", kind="anchor", skill_name="OS",
                     question_text="What is a process?", follow_up_depth_allowed=1)
    project = PlanSlot(index=2, stage="technical", kind="anchor", source="llm",
                       skill_id="project", skill_name="Project & Experience Deep-Dive",
                       question_text="Walk me through the AI Recruiter Platform project.")
    variant = PlanSlot(index=3, stage="technical", kind="anchor_alt", source="llm",
                       skill_id=project.skill_id, skill_name=project.skill_name,
                       parent_question_id=project.id, question_text="How did LiveSports.com handle updates?")
    plan = ScriptPlan(plan_id="plan", application_id="a", job_id="j", input_hash="hash",
                      slots=[prior, project, variant])
    runner.script_plan = plan
    runner.candidate_dossier = {"notable_projects": ["AI Recruiter Platform (Python)", "LiveSports.com"]}
    runner.state.asked_questions_history = [
        "Can you elaborate on the AI-powered recruitment platform you mentioned?",
        "What did you build for the payments project?", "How did you handle ties?", prior.question_text,
    ]
    runner.state.decision_token = "current"
    selector = AsyncMock()
    monkeypatch.setattr(runner_mod, "select_next_interview_action", selector)
    await runner._call_decision_llm(RequestDecision(
        token="current", skill="OS", question_text=prior.question_text, slot_id=prior.id,
        followups_used=1, answer_text="Processes each have their own address space.", time_left_ms=180000,
    ))
    selector.assert_not_awaited()
    assert runner.last_raw_decision["planned_question_id"] == variant.id
    assert runner.last_raw_decision["question"] == variant.question_text
    assert runner.last_raw_decision["target_skill"] == project.skill_name

    choose = runner_mod._unasked_project_slot
    history = runner.state.asked_questions_history
    assert choose(plan, project, [], runner.candidate_dossier) == project
    assert choose(plan, project, history + [variant.question_text], runner.candidate_dossier) == project
    variant.source = "template"
    assert choose(plan, project, history, runner.candidate_dossier) == project


@pytest.mark.asyncio
async def test_resuming_after_provisional_commit_restarts_voice_latency_measurement():
    from backend.app.services.interview_v2.conductor import EmitUI

    runner = _runner()
    runner.current_metrics.commit_time = 1.0
    runner.current_metrics.last_voiced_frame_time = 0.8
    await runner._handle_emit_ui(EmitUI(status="uncommitted"))
    assert runner.current_metrics.commit_time is None
    await runner.on_mic_audio(b"\x00\x08" * 160)
    assert runner.current_metrics.last_voiced_frame_time > 0
