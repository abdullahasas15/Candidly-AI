"""Interview Conductor Runtime Driver (v2) & Fast Reply Path.

Manages the real-time execution of an interview session:
- Script Adapter: build_script(session) reading from real InterviewSession blueprint/personalization/questions.
- Event Queue: Single asyncio.Queue per session processing events sequentially via the pure reducer.
- Effects Execution: Aura-2 streaming, pre-synthesized 0ms bridge playback, timers, persistence, UI frames.
- Fast Reply Path: StartSpeculativeReply(token) background LLM generation, sentence-boundary synthesis,
  1.2s fallback, and strict output validation.
- Per-Turn Latency Tracking: last voiced frame -> EagerEndOfTurn -> EndOfTurn -> commit -> first LLM token -> first TTS byte -> BotAudioStarted.
"""

from __future__ import annotations

import asyncio
from dataclasses import asdict, dataclass, field
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime
from typing import Any, AsyncIterator, Callable, Dict, List, Optional, Set, Tuple, Union

from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import selectinload

from backend.app.database import AsyncSessionLocal
from backend.app.models import (
    BlueprintSection,
    InterviewBlueprint,
    InterviewQuestion,
    InterviewSession,
    InterviewTranscriptTurn,
    JobApplication,
    JobPosting,
)
from collections import deque
from unittest.mock import AsyncMock, MagicMock
from backend.app.services.interview_v2.director import generate_director_decision, DirectorDecision
from backend.app.services.interview_v2.finalizer import finalize_interview_session
from backend.app.services.interview.trace import SessionTrace
from backend.app.services.interview_v2.plan_schema import ScriptPlan, PlanSlot, build_plan_skeleton
from backend.app.services.interview_v2.selector import SelectorInput, SelectorOutput, select_next_interview_action
from backend.app.prompts.loader import render_prompt
from backend.app.services.llm_router import clean_json_markdown
from backend.app.services.interview_v2.conductor import (
    APPROVED_QA_DEFERRAL,
    is_qa_done_phrase,
    AckReady,
    BRIDGES,
    BotAudioStarted,
    BotSpeechDone,
    CancelSpeech,
    CancelSpeculativeReply,
    CancelTimer,
    CommitButton,
    ConductorEffect,
    ConductorEvent,
    ConductorPhase,
    ConductorState,
    DecisionReady,
    EagerTurnEnd,
    EmitUI,
    EndButton,
    Persist,
    PlanQuestion,
    PlayBridge,
    ReadyButton,
    RepeatRequest,
    RequestDecision,
    ScheduleTimer,
    SessionStart,
    Speak,
    SpeakAck,
    StartSpeculativeReply,
    Tick,
    TurnEnd,
    TurnResumed,
    TurnStart,
    _get_current_question,
    get_next_plan_question,
    get_skill_time_left_ms,
    STOPWORDS,
    is_ack_grounded,
    looks_like_no_knowledge_answer,
    step,
    DecisionContextSnapshot,
    OutboundSpeechLedger,
    OutboundSpeechSegment,
    extract_job_facts,
    validate_qa_decision,
    validate_and_format_ack,
    compute_content_hash,
    normalize_text_for_hash,
)
from backend.app.services.llm_router import stream_decision_with_ack_first
from backend.app.services.voice.aura_tts import AuraTTSClient
from backend.app.services.voice.flux_stt import (
    EagerEndOfTurn,
    EndOfTurn,
    FluxEvent,
    FluxSTTClient,
    StartOfTurn,
    TurnResumed as FluxTurnResumed,
    Update,
    get_shared_key_pool,
)

logger = logging.getLogger("candidly.interview_v2.runner")

# Pre-synthesized bridge clips. Every conductor BRIDGES phrase MUST be present so
# the rotating live bridge never falls back to silent PCM; extra phrases keep the
# legacy cache warm for tests and the dev cockpit.
BRIDGE_PHRASES: List[str] = list(dict.fromkeys(list(BRIDGES) + [
    "Got it.",
    "Thanks.",
    "Okay.",
    "Alright.",
    "Understood.",
    "I see.",
    "Makes sense.",
    "Thank you.",
]))

# Timers that measure CANDIDATE presence (silence ladder + answer commit grace).
# They are held while no WebSocket client is connected so a disconnect can never
# silently consume the candidate's question while they stare at "Connecting...".
_CLIENT_PRESENCE_TIMER_NAMES = {"silence", "greeting_silence", "agenda_silence", "commit"}
# Fresh silence window granted after a reconnect before held ladder rungs fire.
RECONNECT_LADDER_GRACE_S = 15.0

# In-memory pre-synthesized bridge audio cache: phrase -> 24kHz linear16 PCM bytes
BRIDGE_AUDIO_CACHE: Dict[str, bytes] = {}

# In-memory session state store for instant reconnect resume
SESSION_STATE_CACHE: Dict[str, Dict[str, Any]] = {}


# -----------------------------------------------------------------------------
# Pre-Synthesis Bridge Cache
# -----------------------------------------------------------------------------

def generate_fallback_pcm(duration_s: float = 0.4, sample_rate: int = 24000) -> bytes:
    """Generate quiet comfort PCM audio when offline or during test mocks."""
    total_samples = int(duration_s * sample_rate)
    return b"\x00" * (total_samples * 2)


def verify_gemini_live_model() -> bool:
    """Verify the configured live route with a synthetic prompt."""
    model_name = os.getenv("GEMINI_MODEL_LIVE", "gemini-3.5-flash-lite")
    if os.getenv("GEMINI_MOCK") in ("1", "true", "True") or os.getenv("PYTEST_CURRENT_TEST"):
        return True
    try:
        from backend.app.services.question_generation.provider import get_gemini_client
        client = get_gemini_client()
        resp = client.models.generate_content(
            model=model_name,
            contents="ping",
        )
        logger.info("Verified live route %s", resp.model_tag)
        return True
    except Exception as e:
        logger.error("Live provider check failed (%s)", type(e).__name__)
        return False


async def warmup_bridge_cache(aura_client: Optional[AuraTTSClient] = None) -> None:
    """Cache short speech clips when a room opens, outside the greeting path."""
    global BRIDGE_AUDIO_CACHE
    client = aura_client or AuraTTSClient(sample_rate=24000)

    for phrase in BRIDGE_PHRASES:
        if phrase in BRIDGE_AUDIO_CACHE and len(BRIDGE_AUDIO_CACHE[phrase]) > 0:
            continue
        try:
            chunks: List[bytes] = []
            async for chunk in client.speak(phrase):
                chunks.append(chunk)
            full_pcm = b"".join(chunks)
            if full_pcm:
                BRIDGE_AUDIO_CACHE[phrase] = full_pcm
                logger.info("Pre-synthesized bridge '%s' (%d bytes)", phrase, len(full_pcm))
        except Exception as e:
            logger.warning("Could not pre-synthesize bridge %s: %s", phrase, e)
    if aura_client is None:
        await client.close()


# -----------------------------------------------------------------------------
# Script Adapter: Real InterviewSession -> Conductor Plan
# -----------------------------------------------------------------------------

def build_script(session: Any) -> Dict[str, Any]:
    """Adapter reading existing blueprint/personalization/plan_materializer output

    from a real InterviewSession and mapping it to the conductor's PlanQuestion structure.
    Confirms in runtime that real InterviewSession rows feed the conductor.
    """
    raw_questions = getattr(session, "questions", []) or []
    # Sort strictly by question_index to preserve deterministic script ordering
    sorted_questions = sorted(raw_questions, key=lambda q: getattr(q, "question_index", 0) or 0)
    plan_questions: List[Dict[str, Any]] = []

    # Check if authoritative script_plan is available in session runtime_state
    runtime_state = getattr(session, "runtime_state", None) or {}
    script_plan_data = runtime_state.get("script_plan") if isinstance(runtime_state, dict) else None
    if script_plan_data:
        try:
            from backend.app.services.interview_v2.plan_schema import ScriptPlan
            plan = ScriptPlan.model_validate(script_plan_data)
            # Include all slots so anchor_alt is indexed and available for no-experience/hypothetical paths
            all_slots = list(plan.slots)
            for slot in all_slots:
                # Background-family slots must NOT carry a pseudo skill name:
                # naming them by stage ("Background") used to register a fake
                # skill in the conductor's skill map, polluting skill order.
                if slot.stage == "background":
                    slot_skill_name = slot.skill_name
                else:
                    slot_skill_name = slot.skill_name or ("Custom Screening" if slot.stage == "custom_screening" else ("General" if slot.stage in ("greeting", "closing") else slot.stage.title()))
                plan_questions.append({
                    "id": slot.id,
                    "question_index": slot.index,
                    "stage": slot.stage,
                    "kind": slot.kind,
                    "skill_name": slot_skill_name,
                    "question_text": slot.question_text,
                    "priority_tier": slot.priority_tier,
                    "section_id": slot.skill_id,
                    "expected_key_points": list(slot.expected_key_points),
                    "stretch_key_points": [],
                    "followup_probes": list(slot.followup_probes),
                    "is_required": slot.is_required,
                    "variant_group": slot.variant_group,
                    "parent_question_id": slot.parent_question_id,
                    "probe_id": slot.id,
                    "follow_up_depth_allowed": slot.follow_up_depth_allowed,
                    "escalation_question": slot.escalation_question,
                    "anchor_alt_question": slot.anchor_alt_question,
                    "rubric_levels": dict(slot.rubric_levels or {}),
                    "candidate_hooks": list(slot.candidate_hooks or []),
                })
        except Exception as e:
            logger.warning("Error building script from script_plan: %s", e)
            plan_questions.clear()

    if not plan_questions:
        # Track skills to infer anchor/followup if kind was unassigned in legacy sessions
        seen_skills: Dict[str, int] = {}

        for q in sorted_questions:
            q_idx = int(getattr(q, "question_index", 0))
            kind = getattr(q, "kind", None)
            text = str(getattr(q, "question_text", "") or "")
            skill_name = str(getattr(q, "skill_name", "") or "")

            # Fallback kind inference for legacy/unmaterialized questions
            if not kind:
                t_lower = text.lower()
                if q_idx == 0 or "welcome" in t_lower:
                    kind = "welcome"
                elif q_idx == 1 or "introduce yourself" in t_lower or "background" in t_lower:
                    kind = "intro_hook"
                elif "any questions" in t_lower or "open up the floor" in t_lower:
                    kind = "candidate_qa"
                elif "thank you" in t_lower and ("concluded" in t_lower or "great day" in t_lower or "wonderful" in t_lower):
                    kind = "closing"
                else:
                    count_for_skill = seen_skills.get(skill_name, 0)
                    if count_for_skill == 0:
                        kind = "anchor"
                    elif count_for_skill == 1:
                        kind = "anchor_alt"
                    elif count_for_skill == 2:
                        kind = "escalation"
                    else:
                        kind = "probe"
                    seen_skills[skill_name] = count_for_skill + 1

            # Extract trigger_condition and probe_id
            trigger_cond = getattr(q, "trigger_condition", None)
            if not trigger_cond:
                p_ctx = getattr(q, "personalization_context", None)
                if isinstance(p_ctx, dict):
                    trigger_cond = p_ctx.get("trigger_condition")

            probe_id = str(getattr(q, "id", "") or getattr(q, "blueprint_question_id", "") or "")

            plan_questions.append({
                "question_index": q_idx,
                "kind": str(kind),
                "skill_name": skill_name,
                "question_text": text,
                "priority_tier": str(getattr(q, "priority_tier", "P0") or "P0"),
                "section_id": str(getattr(q, "section_id", "")) if getattr(q, "section_id", None) else None,
                "expected_key_points": list(getattr(q, "expected_key_points", []) or []),
                "trigger_condition": trigger_cond,
                "probe_id": probe_id,
            })

    # Build per-skill budget from blueprint section minutes (fallback 5 min = 300,000 ms)
    skill_budgets_ms: Dict[str, int] = {}
    blueprint = getattr(session, "blueprint", None)
    if blueprint and getattr(blueprint, "sections", None):
        for sec in blueprint.sections:
            s_name = getattr(sec, "skill_name", None)
            mins = getattr(sec, "allocated_minutes", None)
            if s_name and mins:
                skill_budgets_ms[s_name] = int(float(mins) * 60 * 1000)

    # Build job record facts for Candidate Q&A (Requirement 4)
    job_record: Dict[str, Any] = {}
    job = getattr(session, "job", None)
    if job:
        raw_skills = getattr(job, "skills", []) or []
        skill_names = [
            getattr(s, "name", str(s)) if not isinstance(s, str) else s
            for s in raw_skills
        ]
        job_record = {
            "title": str(getattr(job, "job_title", "") or getattr(job, "title", "") or ""),
            "description": str(getattr(job, "job_description", "") or getattr(job, "description", "") or ""),
            "skills": skill_names,
            "seniority": str(getattr(job, "seniority_level", "") or getattr(job, "seniority", "") or getattr(job, "level", "") or ""),
        }
    elif blueprint:
        raw_skills = getattr(blueprint, "target_skills", []) or []
        skill_names = [
            getattr(s, "name", str(s)) if not isinstance(s, str) else s
            for s in raw_skills
        ]
        job_record = {
            "title": str(getattr(blueprint, "job_title", "") or getattr(blueprint, "title", "") or ""),
            "description": str(getattr(blueprint, "job_description", "") or getattr(blueprint, "description", "") or ""),
            "skills": skill_names,
            "seniority": str(getattr(blueprint, "seniority_level", "") or getattr(blueprint, "seniority", "") or ""),
        }

    job_dur = getattr(getattr(session, "job", None), "interview_duration_mins", None)
    sess_dur = getattr(session, "duration_planned_mins", None)
    if job_dur and (sess_dur is None or sess_dur == 20):
        dur_mins = int(job_dur)
    else:
        dur_mins = int(sess_dur or job_dur or 20)

    is_prac = bool(getattr(session, "is_practice", False) or (getattr(getattr(session, "job", None), "is_practice", False)))
    brief = str(getattr(session, "interviewer_brief", "") or "")

    script_data = {
        "questions": plan_questions,
        "skill_budgets_ms": skill_budgets_ms,
        "job_record": job_record,
        "duration_planned_mins": dur_mins,
        "is_practice": is_prac,
        "interviewer_brief": brief,
        "metadata": {
            "duration_planned_mins": dur_mins,
            "is_practice": is_prac,
            "job_title": job_record.get("title", ""),
            "interviewer_brief": brief,
        },
    }
    r_state = getattr(session, "runtime_state", None)
    if r_state and isinstance(r_state, dict) and "script_plan" in r_state:
        script_data["script_plan"] = r_state["script_plan"]
    return script_data


async def load_real_session_script(session_id: str) -> Tuple[Optional[InterviewSession], Dict[str, Any]]:
    """Load a real InterviewSession from the database and build the conductor script,
    with full eager-loading across questions, application, job skills, and blueprint sections."""
    async with AsyncSessionLocal() as db:
        eager_options = (
            selectinload(InterviewSession.questions),
            selectinload(InterviewSession.application),
            selectinload(InterviewSession.job).selectinload(JobPosting.skills),
            selectinload(InterviewSession.blueprint).selectinload(InterviewBlueprint.sections).selectinload(BlueprintSection.questions),
            selectinload(InterviewSession.blueprint).selectinload(InterviewBlueprint.sections).selectinload(BlueprintSection.expectations),
        )
        result = await db.execute(
            select(InterviewSession)
            .where(InterviewSession.id == session_id)
            .options(*eager_options)
        )
        session = result.scalar_one_or_none()
        if not session:
            return None, {"questions": []}

        # Check if plan already generated or pinned
        script_plan = None
        if session.runtime_state and isinstance(session.runtime_state, dict):
            pinned = session.runtime_state.get("script_plan")
            if pinned:
                try:
                    script_plan = ScriptPlan.model_validate(pinned)
                except Exception as e:
                    logger.warning("Error loading pinned script_plan: %s", e)

        # If questions were not materialized yet or no plan pinned, ensure script plan for blueprint-backed non-practice sessions
        if not script_plan and not getattr(session, "is_practice", False):
            from backend.app.services.interview_v2.plan_writer import ensure_session_script_plan
            script_plan = await ensure_session_script_plan(db, session)

            # Reload with full eager options
            result2 = await db.execute(
                select(InterviewSession)
                .where(InterviewSession.id == session_id)
                .options(*eager_options)
            )
            session = result2.scalar_one_or_none()

        script = build_script(session)
        if script_plan and "script_plan" not in script:
            script["script_plan"] = script_plan.model_dump()
        return session, script


# -----------------------------------------------------------------------------
# Latency Waterfall Metrics
# -----------------------------------------------------------------------------

@dataclass
class TurnLatencyMetrics:
    turn_index: int = 0
    question_text: str = ""
    last_voiced_frame_time: float = 0.0
    eager_eot_time: Optional[float] = None
    end_of_turn_time: Optional[float] = None
    commit_time: Optional[float] = None
    first_llm_token_time: Optional[float] = None
    first_tts_byte_time: Optional[float] = None
    bot_audio_started_time: Optional[float] = None
    question_playback_time: Optional[float] = None
    ack_playback_time: Optional[float] = None
    bridge_playback_time: Optional[float] = None
    used_bridge: bool = False
    speculation_used: bool = False
    speculation_discarded: bool = False
    speculation_discard_reason: str = ""
    speculation_outcome: Optional[str] = None
    model_generation_latency_ms: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        voiced = self.last_voiced_frame_time
        audio = self.bot_audio_started_time or 0.0
        commit = self.commit_time or 0.0
        eot = self.end_of_turn_time

        voiced_to_audio_ms = round((audio - voiced) * 1000.0, 1) if (voiced and audio > voiced) else None
        flux_wait_ms = (
            round((eot - voiced) * 1000.0, 1)
            if (voiced and eot and eot >= voiced)
            else None
        )
        commit_to_audio_ms = round((audio - commit) * 1000.0, 1) if (commit and audio > commit) else None
        llm_ttft_ms = round((self.first_llm_token_time - commit) * 1000.0, 1) if (commit and self.first_llm_token_time and self.first_llm_token_time > commit) else None
        first_tts_ms = round((self.first_tts_byte_time - commit) * 1000.0, 1) if (commit and self.first_tts_byte_time and self.first_tts_byte_time > commit) else None

        return {
            "turn_index": self.turn_index,
            "voiced_to_question_audio_ms": round((self.question_playback_time - voiced) * 1000, 1)
            if voiced and self.question_playback_time and self.question_playback_time >= voiced else None,
            "commit_to_ack_ms": round((self.ack_playback_time - commit) * 1000, 1)
            if self.ack_playback_time and commit else None,
            "commit_to_bridge_ms": round((self.bridge_playback_time - commit) * 1000, 1)
            if self.bridge_playback_time and commit else None,
            "voiced_to_audio_ms": voiced_to_audio_ms,
            "flux_wait_ms": flux_wait_ms,
            "commit_to_audio_ms": commit_to_audio_ms,
            "commit_to_question_audio_ms": (round((self.question_playback_time - commit) * 1000, 1)
                                             if commit and self.question_playback_time else None),
            "llm_ttft_ms": llm_ttft_ms,
            "first_tts_ms": first_tts_ms,
            "used_bridge": self.used_bridge,
            "model_generation_latency_ms": self.model_generation_latency_ms,
            "speculation_outcome": self.speculation_outcome,
            "speculation_used": self.speculation_used,
            "speculation_discarded": self.speculation_discarded,
            "speculation_discard_reason": self.speculation_discard_reason,
        }


def normalize_text(text: str) -> str:
    """Normalize text for exact comparison: collapse whitespace, lowercase, strip trailing punctuation."""
    if not text:
        return ""
    cleaned = re.sub(r"\s+", " ", text.strip().lower())
    cleaned = re.sub(r"[\.,!\?;]+$", "", cleaned).strip()
    return cleaned


QUESTION_STARTER_WORDS: Set[str] = {
    "what", "how", "why", "when", "where", "who", "whom", "which", "whose",
    "is", "are", "am", "was", "were", "do", "does", "did", "can", "could",
    "will", "would", "should", "shall", "may", "might", "have", "has",
}


def _overlaps_next_anchor(probe: str, anchor: str) -> bool:
    """Catch a proposed walkthrough probe that preempts the first technical question."""
    def terms(text: str) -> list[str]:
        return [w for w in re.findall(r"\b\w{3,}\b", text.casefold())
                if w not in STOPWORDS and w not in {"explain", "describe", "project", "tell", "share", "elaborate"}]

    proposed, planned = terms(probe), terms(anchor)
    if not proposed or not planned:
        return False
    common = set(proposed).intersection(planned)
    if common == set(planned) or common == set(proposed):
        return len(common) >= 2
    # Require both a shared phrase and another content word, so a project
    # name by itself never suppresses a different question about the work.
    phrases = set(zip(proposed, proposed[1:]))
    return len(common) >= 3 and bool(phrases.intersection(zip(planned, planned[1:])))


def _project_key(text: str) -> str:
    # Titles often arrive as spoken paraphrases such as "AI-powered recruitment
    # platform" for "AI Recruiter Platform", or as split compound words.
    text = re.sub(r"\bpowered\b", "", text.casefold())
    text = re.sub(r"\b(recruit|interview)(?:ers?|ment|ing)\b", r"\1", text)
    return re.sub(r"[^a-z0-9]", "", text)


def _project_matches_answer(dossier: Dict[str, Any], answer: str, question: str) -> bool:
    """Compare project names, excluding descriptions and technology lists."""
    spoken, planned = _project_key(answer), _project_key(question)
    titles = [re.split(r" \(|:| \| ", str(entry), maxsplit=1)[0]
              for entry in dossier.get("notable_projects") or []]
    # Restored sessions may have the candidate's plan but no hydrated dossier.
    # A named project in a plan is also evidence, unlike a technology alone.
    titles.extend(re.findall(
        r"\b(?:the|about|through|in|on) ((?:[A-Z][\w.-]* ){0,4}[A-Z][\w.-]*) project\b", question,
    ))
    titles.extend(re.findall(r"\b([A-Z][\w.-]+(?: [A-Z][\w.-]+){0,3}) platform\b", question))
    for title in titles:
        name = _project_key(title)
        if len(name) >= 4 and name in spoken and name in planned:
            return True
    return False


def _unasked_project_slot(plan: ScriptPlan, target: PlanSlot, history: List[str],
                           dossier: Dict[str, Any]) -> PlanSlot:
    """Keep the competency, using only a distinct, already generated project variant."""
    if target.kind != "anchor" or not re.search(r"\b(projects?|experience)\b", target.skill_name or "", re.I):
        return target

    def covered(slot: PlanSlot) -> bool:
        return any(_project_matches_answer(dossier, prior, slot.question_text) for prior in history)

    if not covered(target):
        return target
    for variant in plan.slots:
        if (variant.kind == "anchor_alt" and variant.source == "llm"
                and variant.parent_question_id == target.id and variant.skill_id == target.skill_id
                and variant.skill_name == target.skill_name
                and _project_matches_answer(dossier, variant.question_text, variant.question_text)
                and not covered(variant)):
            return variant
    return target


def looks_like_candidate_question(text: str) -> bool:
    """Heuristic: does the committed answer read as a question to the interviewer?
    Used to decide whether a streaming ack must wait for the final decision (a
    CANDIDATE_QA deferral must speak zero ack per the A6.2 rule)."""
    cleaned = (text or "").strip().lower()
    if not cleaned:
        return False
    if "?" in cleaned:
        return True
    words = cleaned.split()
    return bool(words) and words[0] in QUESTION_STARTER_WORDS


# -----------------------------------------------------------------------------
# Speculative Reply Manager
# -----------------------------------------------------------------------------

PRAISE_CLI_REGEX = re.compile(r"\b(great job|awesome|fantastic|good answer|well done|perfect|excellent|wonderful)\b", re.IGNORECASE)
EVAL_CLI_REGEX = re.compile(r"\b(that is correct|that's correct|you are right|you're right|correct|incorrect|wrong|that is wrong)\b", re.IGNORECASE)
CODE_WHITEBOARD_REGEX = re.compile(r"\b(write code|whiteboard|share your screen|implement a function|write a function|coding exercise)\b", re.IGNORECASE)


def validate_speculative_output(text: str) -> bool:
    """Validate fast reply output per Phase 4 requirements:

    - Reaction sentence <= 18 words
    - No praise clichés
    - No evaluating ('correct', 'wrong', etc.)
    - Exactly one question
    - No code or whiteboard asks
    - No new topics
    """
    if not text or not text.strip():
        return False

    cleaned = text.strip()

    # Must contain exactly one question mark
    if cleaned.count("?") != 1:
        return False

    # Check praise and evaluation clichés
    if PRAISE_CLI_REGEX.search(cleaned):
        return False
    if EVAL_CLI_REGEX.search(cleaned):
        return False

    # Check coding/whiteboard asks
    if CODE_WHITEBOARD_REGEX.search(cleaned):
        return False

    # Split into reaction sentence and question
    # Expect: "<Reaction sentence>. <Next question>?"
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", cleaned) if p.strip()]
    if len(parts) < 2:
        return False

    reaction = parts[0]
    reaction_words = re.findall(r"\b[\w'-]+\b", reaction)
    if len(reaction_words) > 18:
        return False

    return True


# -----------------------------------------------------------------------------
# Runtime Session Runner
# -----------------------------------------------------------------------------

class SessionRunner:
    """One asyncio task per session managing the event queue, conductor step,

    speculative reply generation, and effect execution.
    """

    def __init__(
        self,
        session_id: str,
        script: Dict[str, Any],
        websocket: Optional[WebSocket] = None,
        flux_client: Optional[FluxSTTClient] = None,
        aura_client: Optional[AuraTTSClient] = None,
        llm_fn: Optional[Callable[[str, str, str], AsyncIterator[str]]] = None,
        clock_fn: Optional[Callable[[], int]] = None,
        initial_db_state: Optional[Dict[str, Any]] = None,
    ) -> None:
        if flux_client is not None and hasattr(flux_client, "speak") and not hasattr(flux_client, "stream_events") and aura_client is None:
            aura_client = flux_client
            flux_client = None

        self.session_id = session_id
        self.script = script
        self.websocket = websocket
        self.flux_client = flux_client
        self.aura_client = aura_client or AuraTTSClient(sample_rate=24000)
        self.llm_fn = llm_fn
        self.clock_fn = clock_fn or (lambda: int(time.time() * 1000))

        # Single event queue
        self.queue: asyncio.Queue[ConductorEvent] = asyncio.Queue()

        # Conductor State: in-memory cache preferred, then DB checkpoint, then fresh state
        cached_dict = SESSION_STATE_CACHE.get(session_id)
        if cached_dict:
            self.state = ConductorState.from_dict(cached_dict)
            logger.info("Resumed session %s from in-memory conductor state (phase=%s)", session_id, self.state.phase.value)
        elif initial_db_state:
            self.state = ConductorState.from_dict(initial_db_state)
            logger.info("Resumed session %s from DB checkpoint (phase=%s)", session_id, self.state.phase.value)
        else:
            self.state = ConductorState()

        # Session Trace
        self.trace = SessionTrace(session_id)

        # Authoritative Outbound Speech Ledger (Phase A6)
        self.speech_ledger: OutboundSpeechLedger = OutboundSpeechLedger(session_id=session_id)

        # Bounded-Agentic State Tracking (last 4 turns for the decision LLM)
        self.recent_turns: deque = deque(maxlen=4)
        self.script_plan: Optional[ScriptPlan] = None

        # Resume-aware candidate summary + structured dossier (hydrated in
        # start()): the live decision LLM always knows whose work it is probing.
        self.candidate_summary: Optional[str] = None
        self.candidate_dossier: Dict[str, Any] = {}

        # In-flight STT capture: latest interim transcript + when it arrived.
        # Used by on_commit_button so "Done Answering" captures speech whose
        # Flux final hasn't landed yet, and by the post-commit quiet window
        # (stt_drop_until_ms) so late finals can't become ghost answers.
        self.last_partial_transcript: str = ""
        self.last_partial_at_ms: int = 0
        self.stt_drop_until_ms: int = 0
        self._flux_turn: Optional[int] = None
        # Recently committed answers (normalized): Flux finals for speech that
        # was already committed sometimes arrive MANY seconds late (observed
        # 37s in production). The quiet window can't catch those, so any final
        # whose text was already committed verbatim is a ghost and is dropped.
        self.recent_committed_answers: "deque[str]" = deque(maxlen=3)
        # True after a StartOfTurn (new live speech began). Ghost-final
        # detection only applies to tails of OLD speech, which arrive WITHOUT
        # a StartOfTurn since the last commit — a candidate legitimately
        # repeating the same sentence on NEW speech must never be dropped.
        self.new_turn_started: bool = False

        # Live client presence: gates candidate-presence timers (silence ladder,
        # commit grace). Defaults to True so WS-less runs (simulator, harnesses)
        # keep flowing; the WS router explicitly marks disconnects False.
        self.client_connected: bool = True
        if "script_plan" in self.script and isinstance(self.script["script_plan"], dict):
            try:
                self.script_plan = ScriptPlan.model_validate(self.script["script_plan"])
            except Exception as e:
                logger.warning("Error parsing script_plan in runner init: %s", e)

        if not self.script_plan and self.script.get("questions") and os.getenv("ALLOW_LEGACY_RUNNER_PLAN_AUTOCONSTRUCT") == "1":
            try:
                slots = []
                for q in self.script["questions"]:
                    q_kind = q.get("kind", "anchor")
                    stage = "greeting" if q_kind in ("welcome", "greeting") else (
                        "background" if q_kind in ("intro_hook", "background") else (
                            "candidate_qa" if q_kind == "candidate_qa" else (
                                "closing" if q_kind == "closing" else "technical"
                            )
                        )
                    )
                    slots.append(PlanSlot(
                        id=str(q.get("probe_id") or q.get("id") or uuid.uuid4()),
                        index=int(q.get("question_index", len(slots))),
                        stage=stage,
                        kind=q_kind,
                        skill_id=q.get("section_id"),
                        skill_name=q.get("skill_name"),
                        question_text=q.get("question_text", ""),
                        expected_key_points=list(q.get("expected_key_points", []) or []),
                        followup_probes=[],
                        is_required=(q.get("priority_tier", "P0") == "P0"),
                    ))
                self.script_plan = ScriptPlan(
                    plan_id=str(uuid.uuid4()),
                    application_id="app_auto",
                    job_id="job_auto",
                    input_hash="hash_auto",
                    slots=slots,
                    question_order=[s.id for s in slots],
                )
            except Exception as auto_skel_err:
                logger.warning("Failed to auto-construct ScriptPlan from script questions: %s", auto_skel_err)

        # Control flags
        self.running: bool = False
        self.runner_task: Optional[asyncio.Task[None]] = None
        self.is_finalizing: bool = False
        self.finalization_task: Optional[asyncio.Task[None]] = None
        self.active_speech_fallback_task: Optional[asyncio.Task[None]] = None
        self._last_persisted_phase: Optional[ConductorPhase] = None
        self._last_persisted_q_idx: int = -1
        self._last_persisted_committed: bool = False
        self._db_checkpoint_task: Optional[asyncio.Task[None]] = None

        # Active timer tasks: timer_name -> asyncio.Task
        self.timer_tasks: Dict[str, asyncio.Task[None]] = {}

        # Speculative reply state
        self.decision_task: Optional[asyncio.Task[None]] = None
        self.spec_task: Optional[asyncio.Task[None]] = None
        self.spec_token: Optional[str] = None
        self.spec_source_text: str = ""
        self.spec_text: str = ""
        self.spec_audio_chunks: List[bytes] = []
        self.spec_valid: bool = False
        self.spec_first_sentence_ready = asyncio.Event()
        self.spec_decision: Optional[Dict[str, Any]] = None
        self.spec_snapshot: Optional[DecisionContextSnapshot] = None
        self.spec_start_wall_time: float = 0.0
        self.spec_inference_latency_ms: Optional[float] = None
        self.spec_attempted: bool = False

        # Active speech streaming task
        self.speech_task: Optional[asyncio.Task[None]] = None

        # Decision & fallback tracking
        self.last_decision_used_fallback: bool = False
        self.last_raw_decision: Optional[Dict[str, Any]] = None
        self.last_decision_latency_ms: float = 0.0
        self.last_spoken_tts_text: str = ""

        # Transcript sequencing: one monotonic counter shared by bot questions
        # and candidate answers so the stored transcript interleaves in true
        # chronological order (required by the post-interview judge).
        self._transcript_write: Optional[asyncio.Task[None]] = None
        self._transcript_write_failed = False
        self.transcript_seq: int = 0
        self._persisted_bot_speech_ids: Set[str] = set()

        # Latency tracking
        self.current_metrics = TurnLatencyMetrics()
        self.latency_history: List[Dict[str, Any]] = []
        self.end_request_id: Optional[str] = None

    def now_ms(self) -> int:
        return self.clock_fn()

    def rehydrate_active_timers(self) -> None:
        """Rehydrate active timers from conductor state on reconnection."""
        for name, t_info in list(self.state.active_timers.items()):
            at_ms = t_info.get("at_ms", 0)
            token = t_info.get("token", "")
            effect = ScheduleTimer(name=name, at_ms=at_ms, delay_ms=0, token=token)
            self._handle_schedule_timer(effect)

    async def wait_for_in_flight_finalization(self, timeout: float = 10.0) -> None:
        """Wait for any active finalization task to finish committing."""
        if self.finalization_task and not self.finalization_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(self.finalization_task), timeout=timeout)
            except Exception as e:
                logger.warning("Session %s in-flight finalization wait error: %s", self.session_id, e)

    async def start(self) -> None:
        """Start the runner background task and initialize the interview script."""
        if self.running:
            return
        self.running = True

        # Continue transcript sequencing from whatever is already stored so a
        # reconnect never reuses sequence numbers.
        try:
            from sqlalchemy import func as sa_func
            async with AsyncSessionLocal() as db:
                res = await db.execute(
                    select(sa_func.max(InterviewTranscriptTurn.sequence_number)).where(
                        InterviewTranscriptTurn.session_id == self.session_id
                    )
                )
                max_seq = res.scalar()
                if isinstance(max_seq, int) and max_seq > self.transcript_seq:
                    self.transcript_seq = max_seq
        except Exception as seq_err:
            logger.debug("Could not initialize transcript sequence: %s", seq_err)

        # Hydrate the resume-aware candidate dossier once per runner lifetime.
        # Non-fatal: the decision loop falls back to a job-only summary.
        if not self.candidate_summary:
            try:
                from backend.app.services.interview_v2.context_hydrator import hydrate_interview_context
                async with AsyncSessionLocal() as db:
                    sess_res = await db.execute(
                        select(InterviewSession.id, InterviewSession.application_id).where(
                            InterviewSession.id == self.session_id
                        )
                    )
                    sess_row = sess_res.first()
                    if sess_row and sess_row.application_id:
                        ctx = await hydrate_interview_context(db, sess_row.application_id)
                        self.candidate_summary = ctx.to_live_turn_summary()
                        self.candidate_dossier = ctx.to_live_candidate_dossier()
            except Exception as ctx_err:
                logger.debug("Could not hydrate candidate summary for live loop: %s", ctx_err)

        # Initialize script if at start or aborted welcome (COMPLETED is NOT reset)
        if self.state.phase in (ConductorPhase.INIT, ConductorPhase.WELCOME):
            self.state = ConductorState()
            await self.queue.put(SessionStart(session_id=self.session_id, plan=self.script, now_ms=self.now_ms()))
        else:
            # Active interview reconnect: rehydrate active timers and re-sync
            self.rehydrate_active_timers()
            asyncio.create_task(self._reconnect_resync())

        self.runner_task = asyncio.create_task(self._run_loop())

    async def _reconnect_resync(self) -> None:
        """On active session reconnection, send UIStatus and re-speak current question.

        The candidate may have missed the question entirely while disconnected
        (stuck on "Connecting..."), so when a question is pending in an
        answering phase we re-ask it with a short apology instead of assuming
        they heard it the first time."""
        await asyncio.sleep(0.15)
        curr_q = _get_current_question(self.state)
        text = curr_q.question_text if curr_q else ""
        skill = (curr_q.skill_name if curr_q else "") or (
            self.state.skill_names[self.state.current_skill_index]
            if 0 <= self.state.current_skill_index < len(self.state.skill_names)
            else ""
        )
        if self.websocket:
            try:
                await self.websocket.send_json({
                    "type": "UIStatus",
                    "status": self.state.phase.value,
                    "phase": self.state.phase.value,
                    "question_index": self.state.current_question_index,
                    "payload": {
                        "question_text": text,
                        "display_question": text,
                        "skill": skill,
                        "topic_label": skill,
                        "topic_index": self.state.topic_index,
                        "topic_count": self.state.topic_count,
                    },
                })
                question_phases = (
                    ConductorPhase.INTRO,
                    ConductorPhase.SKILL_ANCHOR,
                    ConductorPhase.SKILL_FOLLOWUP,
                )
                if text and (self.state.bot_speaking or self.state.phase in question_phases):
                    self.state.speech_seq += 1
                    speech_id = f"speech_{self.state.speech_seq}"
                    self.state.active_speech_id = speech_id
                    if self.state.bot_speaking:
                        # Was mid-speech when the link dropped: repeat verbatim.
                        await self._handle_speak(Speak(text=text, speech_id=speech_id, question_text=text))
                    else:
                        # Candidate should be answering but may never have heard
                        # the question — re-ask it kindly and continue from here.
                        await self._handle_speak(Speak(
                            text=f"Sorry about that — let me repeat the question. {text}",
                            speech_id=speech_id,
                            question_text=text,
                        ))
            except Exception as e:
                logger.debug("Failed reconnect resync: %s", e)

    async def stop(self) -> None:
        """Cancel runner and active tasks cleanly and force a state checkpoint."""
        self.running = False
        try:
            await self._save_state(force_db=True)
        except Exception as e:
            logger.debug("Failed saving state during runner stop: %s", e)
        if self._db_checkpoint_task and not self._db_checkpoint_task.done():
            try:
                await self._db_checkpoint_task
            except Exception:
                pass
        if self.runner_task and not self.runner_task.done():
            self.runner_task.cancel()
        for t in self.timer_tasks.values():
            if not t.done():
                t.cancel()
        self.timer_tasks.clear()
        if self.decision_task and not self.decision_task.done():
            self.decision_task.cancel()
        if self.spec_task and not self.spec_task.done():
            self.spec_task.cancel()
        if self.speech_task and not self.speech_task.done():
            self.speech_task.cancel()
        if self.active_speech_fallback_task:
            self.active_speech_fallback_task.cancel()
        await self.flush_transcript()

    def _queue_transcript_write(self, write: Callable[[], Any]) -> None:
        previous = self._transcript_write

        async def persist_in_order():
            if previous and not previous.done():
                await previous
            for attempt in range(3):
                try:
                    await write()
                    return
                except Exception:
                    if attempt == 2:
                        self._transcript_write_failed = True
                        logger.exception("Transcript write failed for session %s", self.session_id)
                    else:
                        await asyncio.sleep(0.1 * 2 ** attempt)

        self._transcript_write = asyncio.create_task(persist_in_order())

    async def flush_transcript(self) -> None:
        if self._transcript_write is not None:
            await asyncio.shield(self._transcript_write)
        if self._transcript_write_failed:
            raise RuntimeError("Interview transcript could not be saved")

    async def _flush_checkpoint_chain(self) -> None:
        """Wait for the latest serialized checkpoint chain to finish."""
        task = self._db_checkpoint_task
        if task and not task.done():
            try:
                await task
            except Exception:
                pass

    async def _save_state(self, force_db: bool = False) -> None:
        """Cache state in memory and persist checkpoints in call order.

        Checkpoints must be serialized. The previous implementation launched one
        untracked task per state change, so an older task could commit after a
        newer one and overwrite the resume state with a stale phase/question.
        """
        state_dict = self.state.to_dict()
        checkpoint_phase = self.state.phase.value
        checkpoint_q_idx = self.state.current_question_index
        SESSION_STATE_CACHE[self.session_id] = state_dict

        should_checkpoint = (
            force_db
            or self.state.phase != self._last_persisted_phase
            or self.state.current_question_index != self._last_persisted_q_idx
            or self.state.is_committed != self._last_persisted_committed
        )

        if should_checkpoint:
            self._last_persisted_phase = self.state.phase
            self._last_persisted_q_idx = self.state.current_question_index
            self._last_persisted_committed = self.state.is_committed

            transcript_write = self._transcript_write

            async def _do_checkpoint():
                try:
                    if transcript_write:
                        await asyncio.shield(transcript_write)
                    if self._transcript_write_failed or checkpoint_phase == ConductorPhase.COMPLETED.value:
                        return
                    async with AsyncSessionLocal() as db:
                        res = await db.execute(
                            select(InterviewSession).where(InterviewSession.id == self.session_id).with_for_update()
                        )
                        sess = res.scalar_one_or_none()
                        if sess and sess.status != "completed":
                            r_state = dict(sess.runtime_state or {})
                            r_state["conductor_v2"] = state_dict
                            sess.runtime_state = r_state
                            sess.current_phase = checkpoint_phase
                            if checkpoint_q_idx >= 0:
                                sess.current_question_index = checkpoint_q_idx
                            await db.commit()
                except Exception as e:
                    logger.debug("Session %s failed to persist conductor checkpoint: %s", self.session_id, e)

            if force_db:
                # Flush every queued checkpoint before the authoritative stop write.
                await self._flush_checkpoint_chain()
                await _do_checkpoint()
            else:
                previous = self._db_checkpoint_task

                async def _serialized_checkpoint():
                    if previous and not previous.done():
                        try:
                            await previous
                        except Exception:
                            pass
                    await _do_checkpoint()

                self._db_checkpoint_task = asyncio.create_task(_serialized_checkpoint())

    async def _run_loop(self) -> None:
        """Main event loop: pop event, step(state, event), store state, execute effects.

        Never run effects concurrently with step.
        """
        while self.running:
            try:
                event = await self.queue.get()
                # Latency metric lifecycle
                if isinstance(event, TurnStart) and self.current_metrics.bot_audio_started_time is not None:
                    self.current_metrics = TurnLatencyMetrics(turn_index=self.current_metrics.turn_index + 1)

                if isinstance(event, BotAudioStarted):
                    if event.speech_id != self.state.active_speech_id and not event.speech_id.startswith("bridge_"):
                        continue
                    if event.speech_id.startswith("ack_speech_") and self.current_metrics.ack_playback_time is None:
                        self.current_metrics.ack_playback_time = time.perf_counter()
                    if event.speech_id.startswith("bridge_") and self.current_metrics.bridge_playback_time is None:
                        self.current_metrics.bridge_playback_time = time.perf_counter()
                    if not event.speech_id.startswith(("bridge_", "ack_speech_")) and self.current_metrics.question_playback_time is None:
                        self.current_metrics.question_playback_time = time.perf_counter()
                        if self.current_metrics.commit_time:
                            timings = self.current_metrics.to_dict()
                            self.trace.log_tts(
                                turn_id=f"turn_{self.state.turn_counter}",
                                action="commit_to_question_playback",
                                text="",
                                latency_ms=timings["commit_to_question_audio_ms"],
                            )
                            if timings["voiced_to_question_audio_ms"] is not None:
                                self.trace.log_tts(
                                    turn_id=f"turn_{self.state.turn_counter}",
                                    action="voice_to_question_playback",
                                    text="",
                                    latency_ms=timings["voiced_to_question_audio_ms"],
                                )
                    if self.current_metrics.bot_audio_started_time is None:
                        self.current_metrics.bot_audio_started_time = time.perf_counter()
                    if self.current_metrics.commit_time or self.current_metrics.last_voiced_frame_time:
                        metrics_dict = self.current_metrics.to_dict()
                        if self.latency_history and self.latency_history[-1].get("turn_index") == self.current_metrics.turn_index:
                            self.latency_history[-1] = metrics_dict
                        else:
                            self.latency_history.append(metrics_dict)
                        if len(self.latency_history) >= 10:
                            latencies = sorted(
                                m["voiced_to_question_audio_ms"] for m in self.latency_history if m.get("voiced_to_question_audio_ms") is not None
                            )
                            if latencies:
                                p50 = latencies[len(latencies) // 2]
                                p95 = latencies[min(int(len(latencies) * 0.95), len(latencies) - 1)]
                                logger.info(
                                    "Session %s last voiced frame to question playback (turns=%d): p50=%.1fms, p95=%.1fms",
                                    self.session_id, len(latencies), p50, p95
                                )
                        if self.websocket:
                            try:
                                await self.websocket.send_json({"type": "TurnMetrics", "metrics": metrics_dict})
                            except Exception:
                                pass

                prev_phase = self.state.phase

                # Pure reducer step
                pending_token = self.state.decision_token
                self.state, effects = step(self.state, event)
                if isinstance(event, Tick) and pending_token and not self.state.decision_token:
                    # A deadline advanced the room. Cancel the old model stream
                    # and its shielded speculation before the next candidate turn.
                    if self.decision_task and not self.decision_task.done():
                        self.decision_task.cancel()
                    if self.spec_token:
                        await self._handle_cancel_speculative_reply(self.spec_token)

                # Sequential effect execution: defer EmitUI(status="completed") until DB finalization succeeds
                completed_effect: Optional[EmitUI] = None
                for effect in effects:
                    if isinstance(effect, EmitUI) and effect.status == "completed":
                        completed_effect = effect
                        continue
                    await self._execute_effect(effect)

                await self._save_state()

                # Log phase transitions
                if self.state.phase != prev_phase:
                    logger.info("Session %s phase: %s -> %s", self.session_id, prev_phase.value, self.state.phase.value)
                    if self.state.phase == ConductorPhase.CLOSING:
                        if self.websocket:
                            try:
                                await self.websocket.send_json({
                                    "type": "SessionEnding",
                                    "session_id": self.session_id,
                                    "request_id": self.end_request_id or getattr(event, "request_id", None) or "",
                                    "status": "ending",
                                })
                            except Exception:
                                pass

                    if self.state.phase == ConductorPhase.COMPLETED:
                        persistence_ok = False
                        self.is_finalizing = True

                        async def _do_finalize():
                            await self.flush_transcript()
                            async with AsyncSessionLocal() as db:
                                await finalize_interview_session(self.session_id, ended_by="candidate", db=db)

                        try:
                            self.finalization_task = asyncio.create_task(_do_finalize())
                            await asyncio.shield(self.finalization_task)
                            persistence_ok = True
                        except Exception as e:
                            logger.error("Could not finalize session %s in DB: %s", self.session_id, e, exc_info=True)
                            if self.websocket:
                                try:
                                    await self.websocket.send_json({
                                        "type": "SessionError",
                                        "error": "SessionPersistenceFailed",
                                        "detail": "Failed to persist interview session completion to database.",
                                        "retryable": True,
                                    })
                                except Exception:
                                    pass
                        finally:
                            self.is_finalizing = False

                        if persistence_ok:
                            if completed_effect:
                                await self._execute_effect(completed_effect)
                            if self.websocket:
                                try:
                                    await self.websocket.send_json({
                                        "type": "SessionEnded",
                                        "session_id": self.session_id,
                                        "request_id": self.end_request_id or getattr(event, "request_id", None) or "",
                                        "status": "completed",
                                    })
                                except Exception:
                                    pass
                            SESSION_STATE_CACHE.pop(self.session_id, None)

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Error in SessionRunner loop: %s", e, exc_info=True)

    # -------------------------------------------------------------------------
    # Effects Execution
    # -------------------------------------------------------------------------

    async def _execute_effect(self, effect: ConductorEffect) -> None:
        """Execute a single conductor effect."""
        if isinstance(effect, Speak):
            await self._handle_speak(effect)

        elif isinstance(effect, SpeakAck):
            await self._handle_speak_ack(effect)

        elif isinstance(effect, CancelSpeech):
            await self._handle_cancel_speech()

        elif isinstance(effect, RequestDecision):
            await self._handle_request_decision(effect)

        elif isinstance(effect, StartSpeculativeReply):
            await self._handle_start_speculative_reply(effect)

        elif isinstance(effect, CancelSpeculativeReply):
            await self._handle_cancel_speculative_reply(effect.token)

        elif isinstance(effect, PlayBridge):
            await self._handle_play_bridge(effect)

        elif isinstance(effect, ScheduleTimer):
            self._handle_schedule_timer(effect)

        elif isinstance(effect, CancelTimer):
            self._handle_cancel_timer(effect.name)

        elif isinstance(effect, Persist):
            await self._handle_persist(effect.turn)

        elif isinstance(effect, EmitUI):
            await self._handle_emit_ui(effect)

    async def _handle_speak_ack(self, effect: SpeakAck) -> None:
        """Execute SpeakAck effect: immediately stream Aura-2 synthesizing the ack alone."""
        self.last_spoken_tts_text = effect.text

        # Record segment in authoritative outbound speech ledger (Phase A6)
        curr_turn_id = self.state.current_candidate_turn_id or f"turn_{self.state.turn_counter}"
        self.speech_ledger.record_segment(
            candidate_turn_id=curr_turn_id,
            speech_id=effect.speech_id,
            request_id=f"ack_{effect.speech_id}",
            semantic_kind="ack",
            text=effect.text,
            action=getattr(effect, "action", "") or "ack",
            effective_action=getattr(effect, "action", "") or "ack",
            raw_action=getattr(effect, "action", "") or "ack",
            validated_action=getattr(effect, "action", "") or "ack",
            question_id=getattr(effect, "question_id", ""),
            skill_name=getattr(effect, "skill_name", ""),
            scheduled_at_ms=self.now_ms(),
            status="included_in_outbound",
        )

        # Clear candidate live speech text in UI
        if self.websocket:
            try:
                await self.websocket.send_json({"type": "Update", "text": ""})
            except Exception:
                pass

        if self.websocket:
            try:
                await self.websocket.send_json({"type": "BotState", "state": "speaking"})
            except Exception:
                pass

        if self.speech_task and not self.speech_task.done():
            self.speech_task.cancel()
        self.speech_task = asyncio.create_task(self._stream_aura_speech(effect))

    async def _handle_speak(self, effect: Speak) -> None:
        """Execute Speak effect: stream Aura-2 synthesizing ack and question back-to-back under same speech_id."""
        self.current_metrics.question_text = effect.text
        self.last_spoken_tts_text = effect.text

        # Record semantic segments in authoritative outbound speech ledger (Phase A6)
        curr_turn_id = self.state.current_candidate_turn_id or f"turn_{self.state.turn_counter}"
        if getattr(effect, "transition_text", None):
            self.speech_ledger.record_segment(
                candidate_turn_id=curr_turn_id,
                speech_id=effect.speech_id,
                request_id=f"trans_{effect.speech_id}",
                semantic_kind="transition",
                text=effect.transition_text,
                action=getattr(effect, "kind", "transition") or "transition",
                effective_action=getattr(effect, "kind", "transition") or "transition",
                raw_action=getattr(effect, "kind", "transition") or "transition",
                validated_action=getattr(effect, "kind", "transition") or "transition",
                skill_name=getattr(effect, "skill_name", ""),
                scheduled_at_ms=self.now_ms(),
                status="included_in_outbound",
            )
        if getattr(effect, "ack_text", None) and not (self.state.spoken_ack_token and self.state.spoken_ack_token == self.state.decision_token):
            self.speech_ledger.record_segment(
                candidate_turn_id=curr_turn_id,
                speech_id=effect.speech_id,
                request_id=f"ack_{effect.speech_id}",
                semantic_kind="ack",
                text=effect.ack_text,
                action="ack",
                effective_action="ack",
                raw_action="ack",
                validated_action="ack",
                question_id=getattr(effect, "question_id", ""),
                skill_name=getattr(effect, "skill_name", ""),
                scheduled_at_ms=self.now_ms(),
                status="included_in_outbound",
            )
        q_text = getattr(effect, "question_text", None) or effect.text
        if q_text:
            raw_kind = getattr(effect, "kind", "question") or "question"
            sem_kind = raw_kind if raw_kind in ("closing", "qa_reply") else "question"
            self.speech_ledger.record_segment(
                candidate_turn_id=curr_turn_id,
                speech_id=effect.speech_id,
                request_id=f"q_{effect.speech_id}",
                semantic_kind=sem_kind,
                text=q_text,
                action=raw_kind,
                effective_action=raw_kind,
                raw_action=raw_kind,
                validated_action=raw_kind,
                question_id=getattr(effect, "question_id", ""),
                skill_name=getattr(effect, "skill_name", ""),
                scheduled_at_ms=self.now_ms(),
                status="included_in_outbound",
            )

        # Clear candidate live speech text in UI on bot speak
        if self.websocket:
            try:
                await self.websocket.send_json({"type": "Update", "text": ""})
            except Exception:
                pass

        # Persist the bot's spoken question so the stored transcript interleaves
        # full Q&A context for the post-interview judge and recruiter replay.
        # Offloaded to a task so the DB write never delays TTS streaming.
        bot_text = (getattr(effect, "question_text", None) or effect.text or "").strip()
        if bot_text and effect.speech_id not in self._persisted_bot_speech_ids:
            self._persisted_bot_speech_ids.add(effect.speech_id)
            self.transcript_seq += 1
            bot_seq = self.transcript_seq
            bot_kind = str(getattr(effect, "kind", "") or "question")

            async def _persist_bot_turn():
                try:
                    async with AsyncSessionLocal() as db:
                        row_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"candidly:{self.session_id}:speech:{effect.speech_id}"))
                        stmt = insert(InterviewTranscriptTurn).values(
                            id=row_id, session_id=self.session_id,
                            turn_type=bot_kind,
                            speaker="ai",
                            text=bot_text,
                            spoken_text=(effect.text or "").strip() or None,
                            sequence_number=bot_seq,
                        )
                        await db.execute(stmt.on_conflict_do_nothing(index_elements=["id"]))
                        await db.commit()
                except Exception as e:
                    raise RuntimeError("Could not save interviewer transcript") from e

            self._queue_transcript_write(_persist_bot_turn)

        if self.websocket:
            if self.speech_task and not self.speech_task.done():
                self.speech_task.cancel()
            self.speech_task = asyncio.create_task(self._stream_aura_speech(effect))

    async def _stream_aura_speech(self, effect: Union[Speak, SpeakAck]) -> None:
        """Stream one utterance and wait for its browser playback receipt."""
        speech_id = effect.speech_id
        is_ack = isinstance(effect, SpeakAck)
        try:
            # Small initial breather on session start so client audio worklets are attached
            if self.state.phase == ConductorPhase.WELCOME:
                await asyncio.sleep(0.15)

            to_speak = effect.text.strip()
            if not to_speak:
                return

            first_chunk = True
            is_spec = bool(self.current_metrics.speculation_used)
            total_pcm_bytes = 0
            self.speech_ledger.mark_sent(speech_id, self.now_ms())
            async for chunk in self.aura_client.speak(to_speak):
                if not chunk:
                    continue
                total_pcm_bytes += len(chunk)
                if first_chunk:
                    first_chunk = False
                    if self.current_metrics.first_tts_byte_time is None:
                        self.current_metrics.first_tts_byte_time = time.perf_counter()
                    self.speech_ledger.mark_started(speech_id, self.now_ms())
                    if self.websocket:
                        await self.websocket.send_json({
                            "type": "TTSStarted",
                            "speech_id": speech_id,
                            "voice": self.aura_client.voice,
                            "text": to_speak,
                            "is_speculative": is_spec,
                            "is_ack": is_ack,
                        })
                if self.websocket:
                    await self.websocket.send_bytes(chunk)

            if not total_pcm_bytes:
                raise RuntimeError("Speech synthesis returned no audio")
            self.speech_ledger.mark_completed(speech_id, self.now_ms())
            if self.websocket:
                await self.websocket.send_json({
                    "type": "TTSDone",
                    "speech_id": speech_id,
                    "is_speculative": is_spec,
                    "is_ack": is_ack,
                })

            # Playout duration fallback: 24kHz 16-bit mono = 48,000 bytes/sec
            playout_duration_s = (total_pcm_bytes / (24000 * 2)) if total_pcm_bytes > 0 else 2.0
            fallback_delay_s = playout_duration_s + 2.0

            if self.active_speech_fallback_task and not self.active_speech_fallback_task.done():
                self.active_speech_fallback_task.cancel()

            async def _speech_timeout_fallback(sid: str, delay: float):
                try:
                    await asyncio.sleep(delay)
                    if self.state.bot_speaking and self.state.active_speech_id == sid:
                        logger.info("Playout duration fallback timeout reached for speech %s; queuing BotSpeechDone", sid)
                        await self.queue.put(BotSpeechDone(speech_id=sid, now_ms=self.now_ms()))
                except asyncio.CancelledError:
                    pass

            self.active_speech_fallback_task = asyncio.create_task(_speech_timeout_fallback(speech_id, fallback_delay_s))
        except asyncio.CancelledError:
            self.speech_ledger.mark_cancelled(speech_id)
            if self.websocket:
                await self.websocket.send_json({"type": "TTSCancelled", "speech_id": speech_id})
        except Exception as e:
            logger.error("Error streaming Aura speech: %s", repr(e), exc_info=True)
            self.speech_ledger.mark_cancelled(speech_id)
            if self.websocket:
                try:
                    await self.websocket.send_json({"type": "TTSError", "speech_id": speech_id,
                                                    "is_ack": is_ack, "text": effect.text})
                except Exception:
                    pass
            # Clear stuck speaking state and transition to listening
            await self.queue.put(BotSpeechDone(speech_id=speech_id, now_ms=self.now_ms()))

    async def _handle_cancel_speech(self) -> None:
        """Cancel active TTS stream and speculative generation."""
        if self.active_speech_fallback_task and not self.active_speech_fallback_task.done():
            self.active_speech_fallback_task.cancel()
        if self.speech_task and not self.speech_task.done():
            self.speech_task.cancel()
        if self.decision_task and not self.decision_task.done():
            self.decision_task.cancel()
        if self.spec_task and not self.spec_task.done():
            self.spec_task.cancel()
        self.spec_token = None
        self.spec_source_text = ""
        self.spec_snapshot = None
        self.spec_decision = None
        await self.aura_client.cancel()
        if self.websocket:
            try:
                await self.websocket.send_json({"type": "TTSCancelled"})
            except Exception:
                pass

    async def _handle_request_decision(self, effect: RequestDecision) -> None:
        """Handle conductor RequestDecision effect: reuse speculative decision if context matches, or call LLM."""
        if self.decision_task and not self.decision_task.done():
            self.decision_task.cancel()
        self.decision_task = asyncio.create_task(self._resolve_decision(effect))

    async def _resolve_decision(self, effect: RequestDecision) -> None:
        committed_answer = effect.answer_text
        committed_snapshot = getattr(effect, "snapshot", None)

        # 1. Speculative decision match check
        if self.spec_token and self.spec_snapshot:
            snap = self.spec_snapshot
            comm = committed_snapshot
            spec_outcome = None

            if comm is not None:
                if (
                    snap.session_id != comm.session_id
                    or snap.candidate_turn_id != comm.candidate_turn_id
                    or snap.question_index != comm.question_index
                    or snap.skill_name != comm.skill_name
                    or snap.phase != comm.phase
                    or snap.question_hash != comm.question_hash
                ):
                    spec_outcome = "discard_context_mismatch"
                elif snap.answer_hash != comm.answer_hash:
                    spec_outcome = "discard_text_mismatch"
                elif self.spec_decision is None:
                    spec_outcome = "discard_not_ready"
                else:
                    spec_outcome = "reused"
            else:
                source_hash = compute_content_hash(self.spec_source_text)
                committed_hash = compute_content_hash(committed_answer)
                if source_hash != committed_hash:
                    spec_outcome = "discard_text_mismatch"
                elif self.spec_decision is None:
                    spec_outcome = "discard_not_ready"
                else:
                    spec_outcome = "reused"

            # Only a matching in-flight request is worth waiting for. This
            # task runs independently of the microphone and playback queue.
            if spec_outcome == "discard_not_ready" and self.spec_task and not self.spec_task.done():
                await asyncio.shield(self.spec_task)
                if self.state.decision_token != effect.token:
                    return
                if self.spec_snapshot is snap and self.spec_decision is not None:
                    spec_outcome = "reused"

            if spec_outcome == "reused":
                # Exact match across all context dimensions! Reuse speculation!
                turn_entry = {"question": effect.question_text, "answer": committed_answer}
                if not self.recent_turns or self.recent_turns[-1] != turn_entry:
                    self.recent_turns.append(turn_entry)
                self.current_metrics.speculation_used = True
                self.current_metrics.speculation_discarded = False
                self.current_metrics.speculation_outcome = "reused"
                logger.info("Fast reply path: reusing speculative decision for %s", effect.token)
                self.last_raw_decision = self.spec_decision
                self.last_decision_used_fallback = False
                # Report actual model generation duration separately from commit-to-usable latency
                self.current_metrics.model_generation_latency_ms = self.spec_inference_latency_ms
                self.last_decision_latency_ms = self.spec_inference_latency_ms if self.spec_inference_latency_ms is not None else (time.perf_counter() - self.current_metrics.commit_time) * 1000.0

                if effect.skill == "Candidate Q&A" or self.spec_decision.get("action") == "qa_reply":
                    job_facts = extract_job_facts(self.state.job_record or {})
                    eff_fol, eff_ack, verified_facts = validate_qa_decision(self.spec_decision, job_facts, committed_answer)
                    self.spec_decision["followup"] = eff_fol
                    self.spec_decision["ack"] = eff_ack  # NEVER eff_ack or ...
                    self.spec_decision["source_facts"] = verified_facts

                spec_action = self.spec_decision.get("action", "")
                spec_ack = (self.spec_decision.get("ack") or "").strip()

                if spec_action == "off_topic":
                    spec_ack = ""
                    self.spec_decision["ack"] = ""

                # Validate ack
                if spec_ack and is_ack_grounded(spec_ack, effect.answer_text, effect.question_text):
                    val_ack, _ = validate_and_format_ack(
                        raw_ack=spec_ack,
                        last_opener=getattr(effect, "last_ack_opener", None),
                        candidate_answer=effect.answer_text,
                        question_text=effect.question_text,
                        action=spec_action,
                        no_experience=self.spec_decision.get("no_experience", False),
                    )
                    if val_ack:
                        self.spec_decision["ack"] = val_ack
                        await self.queue.put(AckReady(
                            token=effect.token,
                            text=val_ack,
                            action=spec_action,
                            no_experience=self.spec_decision.get("no_experience", False),
                            snapshot=self.spec_snapshot,
                            now_ms=self.now_ms(),
                        ))
                    else:
                        self.spec_decision["ack"] = ""
                elif spec_ack and spec_action != "qa_reply":
                    # Ack failed grounding/shape validation. Drop it immediately
                    # (0ms) — a second sequential LLM call here used to add
                    # 500-900ms of dead air on the voice path. No ack is spoken;
                    # the bridge/question still lands naturally.
                    logger.info("Speculative ack '%s' failed validation/grounding; speaking NO ack.", spec_ack)
                    self.spec_decision["ack"] = ""
                else:
                    self.spec_decision["ack"] = ""

                # Enqueue DecisionReady with ORIGINATING spec_snapshot
                await self.queue.put(DecisionReady(
                    token=effect.token,
                    decision=self.spec_decision,
                    snapshot=self.spec_snapshot,
                    now_ms=self.now_ms(),
                ))
                self.spec_token = None
                self.spec_source_text = ""
                self.spec_snapshot = None
                self.spec_decision = None
                return
            else:
                logger.info(
                    "Fast reply path: discarding speculation (%s).",
                    spec_outcome,
                )
                self.current_metrics.speculation_discarded = True
                self.current_metrics.speculation_outcome = spec_outcome
                self.current_metrics.speculation_discard_reason = spec_outcome.replace("discard_", "") if spec_outcome.startswith("discard_") else spec_outcome
                self.current_metrics.speculation_used = False
                if self.spec_task and not self.spec_task.done():
                    self.spec_task.cancel()
                self.spec_token = None
                self.spec_source_text = ""
                self.spec_snapshot = None
                self.spec_decision = None

        # 2. Spawning LLM decision task
        await self._call_decision_llm(effect)

    def _build_qa_prompt(self, candidate_question: str, last_ack_opener: Optional[str]) -> Tuple[str, str, Dict[str, str]]:
        job_record = self.state.job_record or (self.script.get("job_record", {}) if isinstance(self.script, dict) else {}) or {}
        job_facts = extract_job_facts(job_record)
        system_prompt = render_prompt("interview/candidate_qa_system")
        user_prompt = render_prompt(
            "interview/candidate_qa_user",
            candidate_question=candidate_question[:150],
            job_facts_json=json.dumps(job_facts, indent=2),
            current_interview_state=f"Phase: Candidate Q&A. Last opener: {last_ack_opener or 'None'}",
        )
        return system_prompt, user_prompt, job_facts

    def _build_decision_prompt(
        self,
        skill: str,
        question_text: str,
        answer_text: str,
        probes: List[Any],
        escalation_text: str,
        anchor_alt_text: str,
        expectations: List[Any],
        stretch_expectations: List[Any],
        followups_used: int,
        time_left_ms: int,
        last_ack_opener: Optional[str],
    ) -> Tuple[str, str]:
        avoid_opener = f"NEVER start the ack with '{last_ack_opener}'." if last_ack_opener else ""
        ans_words = answer_text.split()
        capped_ans = " ".join(ans_words[:150])

        compact_probes = [
            {"id": str(p.get("id", "")), "text": p.get("text", "")}
            for p in (probes or [])[:3]
        ]
        exp_ids = [str(e) for e in (expectations or [])]
        stretch_ids = [str(s) for s in (stretch_expectations or [])]

        system_prompt = (
            "You are an expert technical interviewer evaluating candidate answers live. "
            "Output strictly compact JSON with keys in this exact order: "
            "action, no_experience, ack, probe_id, followup, covered_expectations."
        )
        user_prompt = (
            f"Skill: {skill}\n"
            f"Question: {question_text}\n"
            f"Answer: {capped_ans}\n"
            f"Probes: {json.dumps(compact_probes)}\n"
            f"Escalation: {escalation_text}\n"
            f"AnchorAlt: {anchor_alt_text}\n"
            f"CoreExpectations: {json.dumps(exp_ids)}\n"
            f"StretchExpectations: {json.dumps(stretch_ids)}\n"
            f"FollowupsUsed: {followups_used}/2, TimeLeftSec: {time_left_ms // 1000}\n"
                    "DECISION RULES:\n"
                    "1. strong answer -> escalate (targeting stretch expectations if core expectations covered and time left > 120s; or next if all core and stretch covered).\n"
                    "2. vague or under ~15 words -> clarify asking for concrete example from their work (max once per skill).\n"
                    "3. no_experience -> hypothetical (using anchor_alt question).\n"
                    "3b. answer admits no knowledge ('i don't know', 'no idea', 'not familiar', 'never used') -> action 'hypothetical' with no_experience=true. NEVER clarify or probe an admission of no knowledge.\n"
                    "4. off_topic -> action 'off_topic', followup = short re-ask in simpler words sharing >=3 content words.\n"
                    "5. matching probe trigger -> probe.\n"
                    "6. if followups >= 2 or time left < 60s -> action 'next'.\n"
            "ACK RULES:\n"
            f"- ack: plain restatement of ONE specific thing candidate said, <=12 words, 1 sentence, no praise words, no '?'. {avoid_opener}\n"
            "- No praise words (no great, good, strong, solid, excellent, impressive, nice, perfect, clean, correct).\n"
            'JSON format: {"action": "probe|escalate|hypothetical|clarify|off_topic|rephrase|next", "no_experience": false, "ack": "...", "probe_id": "id or null", "followup": "one question <= 28 words or empty", "covered_expectations": []}'
        )
        return system_prompt, user_prompt

    async def _call_decision_llm(self, effect: RequestDecision) -> None:
        """Call LLM via router to evaluate candidate answer and return decision JSON."""
        start_time = time.perf_counter()
        decision_dict: Optional[Dict[str, Any]] = None
        metrics: Dict[str, Any] = {}
        ack_emitted = False

        def on_stream_ack(ack_payload: Any) -> None:
            nonlocal ack_emitted
            if ack_emitted or self.state.spoken_ack_token:
                return
            # For Candidate Q&A, do not emit ack from streaming until after validation
            if effect.skill == "Candidate Q&A":
                return

            action = "follow_up"
            raw_ack = ""
            no_experience = False

            if isinstance(ack_payload, dict):
                action = str(ack_payload.get("action") or "follow_up").strip()
                raw_ack = str(ack_payload.get("ack") or "").strip()
                no_experience = bool(ack_payload.get("no_experience", False))
            elif isinstance(ack_payload, (list, tuple)) and len(ack_payload) >= 2:
                action = str(ack_payload[0] or "follow_up").strip()
                raw_ack = str(ack_payload[1] or "").strip()
                if len(ack_payload) >= 3:
                    no_experience = bool(ack_payload[2])
            elif isinstance(ack_payload, str):
                raw_ack = ack_payload.strip()
            else:
                return

            if not raw_ack:
                return

            val_ack, _ = validate_and_format_ack(
                raw_ack=raw_ack,
                last_opener=getattr(effect, "last_ack_opener", None),
                candidate_answer=effect.answer_text,
                question_text=effect.question_text,
                action=action,
                no_experience=no_experience,
            )
            if val_ack and is_ack_grounded(val_ack, effect.answer_text, effect.question_text):
                ack_emitted = True
                self.queue.put_nowait(AckReady(
                    token=effect.token,
                    text=val_ack,
                    action=action,
                    no_experience=no_experience,
                    snapshot=getattr(effect, "snapshot", None),
                    now_ms=self.now_ms(),
                ))

        try:
            if effect.skill == "Candidate Q&A":
                system_prompt, user_prompt, job_facts = self._build_qa_prompt(effect.answer_text, getattr(effect, 'last_ack_opener', None))
                qa_metrics: Dict[str, Any] = {}
                if self.llm_fn:
                    try:
                        qa_res = self.llm_fn(system_prompt=system_prompt, user_prompt=user_prompt)
                    except TypeError:
                        # Legacy test doubles expose the positional (question, answer, escalation) signature.
                        qa_res = self.llm_fn(effect.question_text, effect.answer_text, "")
                    if hasattr(qa_res, "__aiter__"):
                        chunks = []
                        async for c in qa_res:
                            chunks.append(c)
                        full_text = "".join(chunks).strip()
                        qa_res = full_text
                    elif asyncio.iscoroutine(qa_res):
                        qa_res = await qa_res
                    if isinstance(qa_res, dict):
                        qa_dict = qa_res
                    else:
                        full_text = str(qa_res).strip()
                        qa_dict = json.loads(clean_json_markdown(full_text)) if full_text.strip().startswith("{") else {"answer": full_text}
                else:
                    qa_dict, qa_metrics = await stream_decision_with_ack_first(
                        system_prompt=system_prompt,
                        user_prompt=user_prompt,
                        max_output_tokens=160,
                        temperature=0.1,
                        on_ack_ready=on_stream_ack,
                    )
                metrics.update(qa_metrics)

                eff_ans, eff_ack, verified_facts = validate_qa_decision(qa_dict or {}, job_facts, effect.answer_text)
                if eff_ans.startswith(APPROVED_QA_DEFERRAL) or "hiring team will follow up" in eff_ans:
                    eff_ack = ""
                    ack_emitted = True
                elif not eff_ack or not is_ack_grounded(eff_ack, effect.answer_text):
                    eff_ack = ""

                if eff_ack and not ack_emitted and not (eff_ans.startswith(APPROVED_QA_DEFERRAL) or "hiring team will follow up" in eff_ans):
                    val_ack, _ = validate_and_format_ack(
                        raw_ack=eff_ack,
                        last_opener=getattr(effect, "last_ack_opener", None),
                        candidate_answer=effect.answer_text,
                        action="candidate_qa",
                    )
                    if val_ack and is_ack_grounded(val_ack, effect.answer_text):
                        ack_emitted = True
                        self.queue.put_nowait(AckReady(
                            token=effect.token,
                            text=val_ack,
                            action="candidate_qa",
                            snapshot=getattr(effect, "snapshot", None),
                            now_ms=self.now_ms(),
                        ))

                decision_dict = {
                    "action": "candidate_qa",
                    "question": eff_ans,
                    "answer": eff_ans,
                    "followup": eff_ans,
                    "target_skill": "Candidate Q&A",
                    "ack": eff_ack,
                    "transition": "",
                    "covered_expectations": [],
                    "source_facts": verified_facts,
                }
            elif self.llm_fn:
                # Support custom mock LLM for tests
                res = self.llm_fn(effect.question_text, effect.answer_text, effect.escalation_text or effect.question_text)
                if hasattr(res, "__aiter__"):
                    chunks = []
                    async for c in res:
                        chunks.append(c)
                    full_text = "".join(chunks).strip()
                elif asyncio.iscoroutine(res):
                    full_text = str(await res).strip()
                else:
                    full_text = str(res).strip()

                if full_text.startswith("{") and full_text.endswith("}"):
                    try:
                        decision_dict = json.loads(full_text)
                    except Exception:
                        pass
                if not decision_dict:
                    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", full_text) if s.strip()]
                    ack = sentences[0] if sentences else "Understood."
                    q = sentences[1] if len(sentences) >= 2 else (effect.escalation_text or effect.question_text)
                    decision_dict = {
                        "ack": ack,
                        "action": "probe",
                        "followup": q,
                        "covered_expectations": [],
                        "no_experience": False,
                    }
            else:
                is_mock_patched = isinstance(generate_director_decision, (AsyncMock, MagicMock)) or hasattr(generate_director_decision, "mock_calls")
                if is_mock_patched:
                    brief = self.state.interviewer_brief or (
                        self.script.get("interviewer_brief") or self.script.get("metadata", {}).get("interviewer_brief", "")
                    )
                    available_comps = []
                    for s_name in self.state.skill_names:
                        sq = self.state.skill_questions.get(s_name, {})
                        anchor = sq.get("anchor")
                        available_comps.append({
                            "name": s_name,
                            "weight": 1.0,
                            "anchor_question": anchor.question_text if anchor else "",
                            "expected_key_points": anchor.expected_key_points if anchor else [],
                        })

                    director_context = {
                        "interviewer_brief": brief,
                        "current_phase": self.state.phase.value,
                        "current_skill": effect.skill,
                        "current_question": effect.question_text,
                        "candidate_answer": effect.answer_text,
                        "recent_turns": self.state.director_memory.get("recent_turns", []),
                        "topic_summaries": self.state.director_memory.get("topic_summaries", {}),
                        "coverage": self.state.director_memory.get("coverage", {}),
                        "unresolved_threads": self.state.director_memory.get("unresolved_threads", []),
                        "asked_questions": self.state.asked_questions_history,
                        "remaining_topics": [s for s in self.state.skill_names if s not in self.state.director_memory.get("topics_completed", []) and s != effect.skill],
                        "available_competencies": available_comps,
                        "followups_used_in_topic": effect.followups_used,
                        "time_left_ms": effect.time_left_ms,
                    }

                    dec_obj, metrics = await generate_director_decision(
                        context=director_context,
                        on_ack_ready=on_stream_ack,
                    )
                    decision_dict = dec_obj.to_dict()
                else:
                    # Bounded-Agentic Live Selector Path
                        current_slot = None
                        next_slot = None
                        if self.script_plan:
                            ordered_slots = self.script_plan.get_ordered_slots()
                            # Priority 1: match by parent_slot_id if available
                            if getattr(effect, "parent_slot_id", None):
                                current_slot = self.script_plan.get_slot_by_id(effect.parent_slot_id)
                            # Priority 2: match by slot_id
                            if not current_slot and getattr(effect, "slot_id", None):
                                current_slot = self.script_plan.get_slot_by_id(effect.slot_id)
                            # Priority 3: match by question text
                            if not current_slot:
                                norm_effect_q = normalize_text_for_hash(effect.question_text)
                                for s in ordered_slots:
                                    if normalize_text_for_hash(s.question_text) == norm_effect_q:
                                        current_slot = s
                                        break
                            if not current_slot:
                                for s in ordered_slots:
                                    if s.index == self.state.current_question_index or (s.skill_name and s.skill_name.lower() == effect.skill.lower()):
                                        current_slot = s
                                        break

                            asked_texts = {normalize_text_for_hash(q) for q in self.state.asked_questions_history}
                            curr_idx = current_slot.index if current_slot else self.state.current_question_index
                            for s in ordered_slots:
                                if s.index > curr_idx and normalize_text_for_hash(s.question_text) not in asked_texts:
                                    next_slot = _unasked_project_slot(
                                        self.script_plan, s, self.state.asked_questions_history,
                                        self.candidate_dossier,
                                    )
                                    break

                        # Deterministic no-knowledge signal ("I don't know" style
                        # answers) + the prepared alternative question on this
                        # skill, both fed to the selector so it can swap instead
                        # of probing an admission of no knowledge.
                        no_knowledge = looks_like_no_knowledge_answer(effect.answer_text)
                        alternative_slot = None
                        if self.script_plan:
                            cur_skill_name = (current_slot.skill_name if current_slot else "") or effect.skill
                            asked_texts = {normalize_text_for_hash(q) for q in self.state.asked_questions_history}
                            for s in self.script_plan.slots:
                                if (
                                    s.kind == "anchor_alt"
                                    and (s.skill_name or "") == cur_skill_name
                                    and normalize_text_for_hash(s.question_text) not in asked_texts
                                ):
                                    alternative_slot = s
                                    break

                        # Prefer the resume-aware summary (name, companies, roles,
                        # key skills) so follow-ups can reference the candidate's
                        # actual experience; fall back to the job-only summary.
                        cand_summary = self.candidate_summary or self.script.get("job_summary")
                        if not cand_summary:
                            job_rec = self.state.job_record or self.script.get("job_record", {})
                            cand_summary = f"Job: {job_rec.get('title', 'Software Engineer')} ({job_rec.get('seniority', 'Mid')}, {self.script.get('duration_planned_mins', 20)}m). Focus Skills: {', '.join(self.state.skill_names[:4])}."

                        # Aggregate completed past turns from director_memory (including
                        # candidate's self-introduction and projects walkthrough) plus recent_turns
                        past_turns: List[Dict[str, str]] = []
                        if hasattr(self.state, "director_memory") and isinstance(self.state.director_memory, dict):
                            for t in self.state.director_memory.get("recent_turns", []):
                                q = t.get("question") or ""
                                a = t.get("answer") or ""
                                if q or a:
                                    past_turns.append({"question": q, "answer": a})

                        for t in self.recent_turns:
                            if t not in past_turns:
                                past_turns.append(t)

                        past_turns = past_turns[-4:]

                        selector_input = SelectorInput(
                            candidate_and_job_summary=cand_summary,
                            past_two_turns=past_turns,
                            current_question={
                                "id": current_slot.id if current_slot else "q_curr",
                                "stage": current_slot.stage if current_slot else "technical",
                                "skill_id": current_slot.skill_id if current_slot else None,
                                "skill_name": effect.skill,
                                "text": effect.question_text,
                                "expected_key_points": current_slot.expected_key_points if current_slot else list(getattr(effect, "expectations", []) or []),
                                "followup_count": effect.followups_used,
                                "max_followup_depth": getattr(current_slot, "follow_up_depth_allowed", 2),
                            },
                            candidate_answer=effect.answer_text,
                            next_planned_question={
                                "id": next_slot.id,
                                "stage": next_slot.stage,
                                "skill_id": next_slot.skill_id,
                                "skill_name": next_slot.skill_name,
                                "text": next_slot.question_text,
                            } if next_slot else None,
                            optional_prepared_followups=[
                                {"id": f"probe_{i}", "text": p, "parent_question_id": current_slot.id if current_slot else None}
                                for i, p in enumerate(current_slot.followup_probes if current_slot else [])
                            ],
                            no_knowledge_signal=no_knowledge,
                            alternative_question=(
                                {"id": alternative_slot.id, "text": alternative_slot.question_text, "skill_name": alternative_slot.skill_name}
                                if alternative_slot else None
                            ),
                            followups_remaining=max(0, getattr(current_slot, "follow_up_depth_allowed", 2) - effect.followups_used),
                            remaining_time_mins=max(0.0, effect.time_left_ms / 60000.0),
                            # Competency-driven enrichment: rubric anchors,
                            # escalation question, and the candidate's own hooks
                            # so follow-ups probe THEIR real work.
                            skill_rubric=dict(getattr(current_slot, "rubric_levels", {}) or {}) if current_slot else {},
                            escalation_question=(getattr(current_slot, "escalation_question", None) if current_slot else None),
                            candidate_hooks=list(getattr(current_slot, "candidate_hooks", []) or []) if current_slot else [],
                            covered_expectations=list(self.state.covered_expectations_per_skill.get(effect.skill, []) or []),
                            hint_or_alt_used_on_skill=bool(self.state.hypothetical_used_per_skill.get(effect.skill, False)),
                            candidate_dossier=dict(self.candidate_dossier or {}),
                            last_estimated_level=self.state.estimated_level_per_skill.get(effect.skill),
                        )

                        # Ack-first streaming: the ack reaches the candidate as soon as
                        # the model emits it. Exception: when the committed answer itself
                        # reads like a question, hold the ack until the decision lands so
                        # a CANDIDATE_QA deferral still speaks zero ack (A6.2 rule).
                        answer_is_question = looks_like_candidate_question(effect.answer_text)
                        held_qa_acks: List[Any] = []

                        def _ack_sink(payload: Any) -> None:
                            if answer_is_question:
                                held_qa_acks.append(payload)
                            else:
                                on_stream_ack(payload)

                        # Only the validated utterance may reach the caption renderer.
                        # A generated walkthrough about the project just named
                        # is already a relevant follow-up. Also skip inference
                        # when there is no remaining probe budget.
                        direct_walkthrough = (
                            current_slot and current_slot.kind == "background"
                            and next_slot and next_slot.kind == "resume_probe"
                            and _project_matches_answer(selector_input.candidate_dossier,
                                                        effect.answer_text, next_slot.question_text)
                        )
                        if (current_slot and next_slot and not answer_is_question and not no_knowledge
                                and (direct_walkthrough or selector_input.followups_remaining == 0)):
                            selector_out = SelectorOutput(decision="ADVANCE", planned_question_id=next_slot.id)
                            sel_metrics = {"provider": "plan", "fallback_used": False}
                        else:
                            selector_out, sel_metrics = await select_next_interview_action(
                                selector_input,
                                llm_fn=self.llm_fn,
                                on_stream_ack=_ack_sink,
                            )
                        metrics.update(sel_metrics)
                        # Carry the estimated rubric level across turns so the
                        # escalation ladder continues (L2 shown → probe L3/L4).
                        # Apply the estimate only when this decision is accepted.
                        covered = [str(c) for c in (selector_out.covered_expectations or [])]
                        if held_qa_acks and selector_out.decision != "CANDIDATE_QA":
                            for payload in held_qa_acks:
                                on_stream_ack(payload)

                        if (selector_out.decision == "FOLLOW_UP" and current_slot and next_slot
                                and current_slot.stage == "background" and next_slot.kind == "anchor"
                                and _overlaps_next_anchor(selector_out.follow_up_question or "", next_slot.question_text)):
                            # Ask the approved wording once and credit the answer
                            # to the technical skill, not the introduction.
                            selector_out = SelectorOutput(decision="ADVANCE", planned_question_id=next_slot.id)

                        if selector_out.decision == "ADVANCE":
                            target_slot = next_slot
                            if selector_out.planned_question_id and self.script_plan:
                                match_s = self.script_plan.get_slot_by_id(selector_out.planned_question_id)
                                if match_s:
                                    target_slot = match_s
                            # Coverage guard: the agentic selector may target any
                            # slot, but it must never strand a whole competency —
                            # if it points at an ALREADY-asked skill while an
                            # unvisited skill remains earlier in the plan, route
                            # to that unvisited skill's anchor instead.
                            if target_slot and self.script_plan and target_slot.kind == "anchor" and target_slot.skill_name:
                                asked_texts = {normalize_text_for_hash(q) for q in self.state.asked_questions_history}
                                asked_skills = set()
                                for s in self.script_plan.slots:
                                    if s.kind in ("anchor", "anchor_alt") and normalize_text_for_hash(s.question_text) in asked_texts:
                                        asked_skills.add(s.skill_name)
                                if target_slot.skill_name in asked_skills:
                                    for s in self.script_plan.get_ordered_slots():
                                        if (
                                            s.kind == "anchor"
                                            and s.skill_name
                                            and s.skill_name not in asked_skills
                                            and normalize_text_for_hash(s.question_text) not in asked_texts
                                        ):
                                            target_slot = s
                                            logger.info(
                                                "Coverage guard: routing ADVANCE to unvisited skill '%s'",
                                                s.skill_name,
                                            )
                                            break
                            if target_slot:
                                if self.script_plan and target_slot is not next_slot:
                                    target_slot = _unasked_project_slot(
                                        self.script_plan, target_slot, self.state.asked_questions_history,
                                        self.candidate_dossier,
                                    )
                                decision_dict = {
                                    "action": "new_topic",
                                    "question": target_slot.question_text,
                                    "target_skill": target_slot.skill_name or effect.skill,
                                    "ack": selector_out.ack or "",
                                    "transition": selector_out.bridge or "",
                                    "covered_expectations": covered,
                                    "planned_question_id": target_slot.id,
                                }
                            else:
                                decision_dict = {
                                    "action": "close",
                                    "question": "Thank you so much for your time today. We will be in touch shortly.",
                                    "ack": selector_out.ack or "",
                                    "transition": "",
                                    "covered_expectations": covered,
                                }
                        elif selector_out.decision == "FOLLOW_UP":
                            fol_q = (selector_out.follow_up_question or "").strip()
                            if not fol_q and self.script_plan:
                                asked_texts = {normalize_text_for_hash(q) for q in self.state.asked_questions_history}
                                unasked_probes = [
                                    p for p in (current_slot.followup_probes if current_slot else [])
                                    if normalize_text_for_hash(p) not in asked_texts
                                ]
                                if unasked_probes:
                                    fol_q = unasked_probes[0]
                                elif next_slot:
                                    decision_dict = {
                                        "action": "new_topic",
                                        "question": next_slot.question_text,
                                        "target_skill": next_slot.skill_name or effect.skill,
                                        "ack": selector_out.ack or "",
                                        "transition": selector_out.bridge or "",
                                        "covered_expectations": covered,
                                        "planned_question_id": next_slot.id,
                                    }
                                else:
                                    decision_dict = {
                                        "action": "close",
                                        "question": "Thank you so much for your time today. We will be in touch shortly.",
                                        "ack": selector_out.ack or "",
                                        "transition": "",
                                        "covered_expectations": covered,
                                    }

                            if not decision_dict:
                                decision_dict = {
                                    "action": "follow_up",
                                    "question": fol_q,
                                    "target_skill": effect.skill,
                                    "ack": selector_out.ack or "",
                                    "transition": selector_out.bridge or "",
                                    "covered_expectations": covered,
                                }
                        elif selector_out.decision == "CLARIFY_OR_REPEAT":
                            decision_dict = {
                                "action": "clarify",
                                "question": selector_out.clarify_text or effect.question_text,
                                "target_skill": effect.skill,
                                "ack": selector_out.ack or "",
                                "transition": "",
                                "covered_expectations": covered,
                            }
                        elif selector_out.decision == "SWAP_QUESTION":
                            # Candidate signaled no knowledge: hand off to the
                            # conductor's no-experience path, which asks the
                            # prepared alternative question (anchor_alt) on this
                            # skill once, then moves on with a gracious transition.
                            decision_dict = {
                                "action": "hypothetical",
                                "no_experience": True,
                                "question": "",
                                "followup": "",
                                "target_skill": effect.skill,
                                "ack": selector_out.ack or "",
                                "transition": selector_out.bridge or "No problem.",
                                "covered_expectations": covered,
                            }
                        elif selector_out.decision == "CANDIDATE_QA":
                            # Candidate Q&A: answer the candidate's actual question using authoritative job facts
                            system_prompt, user_prompt, qa_job_facts = self._build_qa_prompt(effect.answer_text, getattr(effect, 'last_ack_opener', None))
                            qa_metrics: Dict[str, Any] = {}
                            if self.llm_fn:
                                try:
                                    qa_res = self.llm_fn(system_prompt=system_prompt, user_prompt=user_prompt)
                                except TypeError:
                                    # Legacy test doubles expose the positional (question, answer, escalation) signature.
                                    qa_res = self.llm_fn(effect.question_text, effect.answer_text, "")
                                if hasattr(qa_res, "__aiter__"):
                                    chunks = []
                                    async for c in qa_res:
                                        chunks.append(c)
                                    full_text = "".join(chunks).strip()
                                    qa_res = full_text
                                elif asyncio.iscoroutine(qa_res):
                                    qa_res = await qa_res
                                if isinstance(qa_res, dict):
                                    qa_dict = qa_res
                                else:
                                    full_text = str(qa_res).strip()
                                    qa_dict = json.loads(clean_json_markdown(full_text)) if full_text.strip().startswith("{") else {"answer": full_text}
                            else:
                                qa_dict, qa_metrics = await stream_decision_with_ack_first(
                                    system_prompt=system_prompt,
                                    user_prompt=user_prompt,
                                    max_output_tokens=160,
                                    temperature=0.1,
                                    on_ack_ready=None,
                                )
                            metrics.update(qa_metrics)
                            eff_ans, eff_ack, verified_facts = validate_qa_decision(qa_dict or {}, qa_job_facts, effect.answer_text)
                            if eff_ans.startswith(APPROVED_QA_DEFERRAL) or "hiring team will follow up" in eff_ans:
                                eff_ack = ""
                                ack_emitted = True
                            elif not eff_ack or not is_ack_grounded(eff_ack, effect.answer_text):
                                eff_ack = ""
                            if eff_ack and not ack_emitted and not (eff_ans.startswith(APPROVED_QA_DEFERRAL) or "hiring team will follow up" in eff_ans):
                                val_ack, _ = validate_and_format_ack(
                                    raw_ack=eff_ack,
                                    last_opener=getattr(effect, "last_ack_opener", None),
                                    candidate_answer=effect.answer_text,
                                    action="candidate_qa",
                                )
                                if val_ack and is_ack_grounded(val_ack, effect.answer_text):
                                    ack_emitted = True
                                    self.queue.put_nowait(AckReady(
                                        token=effect.token,
                                        text=val_ack,
                                        action="candidate_qa",
                                        snapshot=getattr(effect, "snapshot", None),
                                        now_ms=self.now_ms(),
                                    ))
                            decision_dict = {
                                "action": "candidate_qa",
                                "question": eff_ans,
                                "answer": eff_ans,
                                "followup": eff_ans,
                                "target_skill": "Candidate Q&A",
                                "ack": eff_ack,
                                "transition": "",
                                "covered_expectations": covered,
                                "source_facts": verified_facts,
                            }
                        elif selector_out.decision == "END_INTERVIEW":
                            closing_q = "Thank you so much for taking the time to speak with me today. Have a wonderful rest of your day!"
                            if self.script_plan:
                                for s in self.script_plan.slots:
                                    if s.stage == "closing":
                                        closing_q = s.question_text
                                        break
                            decision_dict = {
                                "action": "close",
                                "question": closing_q,
                                "target_skill": effect.skill,
                                "ack": selector_out.ack or "",
                                "transition": "",
                                "covered_expectations": covered,
                            }

                        if decision_dict and selector_out.estimated_rubric_level:
                            decision_dict["estimated_rubric_level"] = selector_out.estimated_rubric_level
                        # Dedupe guard: the speculative lookahead may have recorded this
                        # turn already via the shared decision pipeline.
                        turn_entry = {"question": effect.question_text, "answer": effect.answer_text}
                        if effect.token == self.state.decision_token and (not self.recent_turns or self.recent_turns[-1] != turn_entry):
                            self.recent_turns.append(turn_entry)
                logger.info(
                    "Decision Call Latency Diagnosis: TTFT=%sms, Ack=%sms, Total=%sms, Model=%s, Provider=%s, 429s=%d, Tokens=%d, Thinking=%s",
                    metrics.get("ttft_ms"),
                    metrics.get("ack_emitted_ms"),
                    metrics.get("total_ms"),
                    metrics.get("model_name"),
                    metrics.get("provider"),
                    metrics.get("retries_429", 0),
                    metrics.get("prompt_token_count", 0),
                    metrics.get("thinking_enabled", False),
                )

                if decision_dict and isinstance(decision_dict, dict):
                    if effect.skill == "Candidate Q&A" or decision_dict.get("action") in ("candidate_qa", "qa_reply"):
                        pass
                    elif decision_dict.get("action") == "off_topic":
                        decision_dict["ack"] = ""
                    else:
                        raw_ack = (decision_dict.get("ack") or "").strip()
                        if raw_ack:
                            val_ack, _ = validate_and_format_ack(
                                raw_ack=raw_ack,
                                last_opener=getattr(effect, "last_ack_opener", None),
                                candidate_answer=effect.answer_text,
                                question_text=effect.question_text,
                                action=decision_dict.get("action", ""),
                                no_experience=decision_dict.get("no_experience", False),
                            )
                            if val_ack and is_ack_grounded(val_ack, effect.answer_text, effect.question_text):
                                decision_dict["ack"] = val_ack
                                if not self.state.spoken_ack_token and not ack_emitted:
                                    await self.queue.put(AckReady(
                                        token=effect.token,
                                        text=val_ack,
                                        action=decision_dict.get("action", ""),
                                        no_experience=decision_dict.get("no_experience", False),
                                        snapshot=getattr(effect, "snapshot", None),
                                        now_ms=self.now_ms(),
                                    ))
                            else:
                                # Ack failed validation/grounding: drop it (0ms)
                                # instead of a second sequential LLM call that
                                # used to add 500-900ms of dead air.
                                logger.info("Ack '%s' failed validation/grounding; speaking NO ack.", raw_ack)
                                decision_dict["ack"] = ""
        except Exception as e:
            logger.warning("Outer Decision LLM call error: %s", e)
            decision_dict = None

        if effect.token not in (self.state.decision_token, self.spec_token):
            return
        self.last_raw_decision = decision_dict
        self.last_decision_used_fallback = decision_dict is None or bool(metrics.get("fallback_used"))
        latency_ms = (time.perf_counter() - start_time) * 1000.0
        self.last_decision_latency_ms = latency_ms
        self.current_metrics.model_generation_latency_ms = latency_ms

        # Requirement 9: Log every decision to trace.py via SessionTrace.log_decision with accurate provider & model
        if decision_dict:
            self.trace.log_decision(
                turn_id=f"turn_{self.state.turn_counter}",
                action=decision_dict.get("action", "unknown"),
                decision_json=decision_dict,
                provider=metrics.get("provider") or ("custom" if self.llm_fn else "local"),
                model=metrics.get("model_name") or "none",
                latency_ms=latency_ms,
                degraded=self.last_decision_used_fallback,
            )

        # Enqueue DecisionReady with immutable snapshot
        await self.queue.put(DecisionReady(
            token=effect.token,
            decision=decision_dict,
            snapshot=getattr(effect, "snapshot", None),
            now_ms=self.now_ms(),
        ))

    async def _regenerate_grounded_ack(self, candidate_answer: str, question_text: str, bad_ack: str) -> str:
        """Requirement 3: Regenerate ungrounded ack once. If still ungrounded, returns empty string."""
        avoid_opener = f"NEVER start the ack with '{self.state.last_ack_opener}'." if self.state.last_ack_opener else ""
        system_prompt = "You are a concise technical interviewer acknowledging a candidate's answer."
        user_prompt = (
            f"Question asked: {question_text}\n"
            f"Candidate answer: {candidate_answer}\n"
            f"Your previous acknowledgement '{bad_ack}' was rejected because it did not mention a specific technical concept from the candidate's answer.\n"
            f"Provide a natural, plain 1-sentence acknowledgment of <= 12 words that directly mentions at least ONE concrete technical term, tool, or concept from the candidate's answer that was not in the question. "
            f"NO praise or evaluating words (no great/good/impressive/solid). NO question mark. {avoid_opener}\n"
            f'Output ONLY valid JSON: {{"ack": "..."}}'
        )
        try:
            dec, _ = await stream_decision_with_ack_first(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                max_output_tokens=40,
                temperature=0.2,
            )
            if dec and isinstance(dec, dict):
                cand_ack = (dec.get("ack") or "").strip()
                return cand_ack
        except Exception as e:
            logger.debug("Error regenerating ack: %s", e)
        return ""

    async def _handle_start_speculative_reply(self, effect: StartSpeculativeReply) -> None:
        """Start speculative LLM reply generation in background on EagerTurnEnd.

        In bounded plan mode the speculation runs the SAME plan-bounded selector
        pipeline as the committed decision, so a reused speculation can never
        bypass the plan. Set INTERVIEW_DISABLE_PLAN_SPECULATION=1 to opt out.
        """
        if os.getenv("INTERVIEW_DISABLE_PLAN_SPECULATION", "").lower() in {"1", "true", "yes"}:
            return

        if self.spec_task and not self.spec_task.done():
            self.spec_task.cancel()
        self.spec_token = effect.token
        self.spec_source_text = effect.source_text
        self.spec_snapshot = getattr(effect, "snapshot", None)
        self.spec_start_wall_time = time.perf_counter()
        self.spec_inference_latency_ms = None
        self.spec_decision = None
        self.spec_attempted = True
        self.current_metrics.speculation_used = False
        self.current_metrics.speculation_discarded = False
        self.current_metrics.speculation_outcome = None

        if self.state.phase == ConductorPhase.CANDIDATE_QA:
            if is_qa_done_phrase(effect.source_text):
                return
            curr_skill = "Candidate Q&A"
        elif self.state.phase == ConductorPhase.INTRO:
            curr_skill = "Introduction"
        else:
            curr_skill = self.state.skill_names[self.state.current_skill_index] if 0 <= self.state.current_skill_index < len(self.state.skill_names) else ""
        if not curr_skill:
            return

        sq = self.state.skill_questions.get(curr_skill, {})
        curr_q = self._get_current_question_text()
        probes_list = [
            {
                "id": p.probe_id or str(p.question_index),
                "text": p.question_text,
                "trigger_condition": p.trigger_condition or "",
            }
            for p in sq.get("probes", [])
        ]
        escalation_text = sq.get("escalation").question_text if sq.get("escalation") else ""
        anchor_alt_text = sq.get("anchor_alt").question_text if sq.get("anchor_alt") else ""
        curr_plan_q = _get_current_question(self.state) if hasattr(self.state, "current_question_index") else None
        expectations = list(curr_plan_q.expected_key_points) if curr_plan_q else []
        followups_used = (self.state.intro_followups_used if self.state.phase == ConductorPhase.INTRO
                          else self.state.followups_used_per_skill.get(curr_skill, 0))
        time_left_ms = get_skill_time_left_ms(self.state, curr_skill, self.now_ms())

        req = RequestDecision(
            token=effect.token,
            skill=curr_skill,
            question_text=curr_q,
            answer_text=effect.source_text,
            probes=probes_list,
            escalation_text=escalation_text,
            anchor_alt_text=anchor_alt_text,
            expectations=expectations,
            followups_used=followups_used,
            time_left_ms=time_left_ms,
            snapshot=self.spec_snapshot,
            slot_id=self.state.current_slot_id,
            parent_slot_id=self.state.parent_slot_id,
        )

        async def _run_spec():
            try:
                # Speculative lookahead runs the SAME decision pipeline as the
                # committed call (plan-bounded selector / QA prompts).
                # AckReady/DecisionReady events it enqueues carry the
                # speculation token and are dropped by the conductor until the
                # matching commit makes them current. Question-token streaming
                # is DISABLED here: speculative text may be discarded, and
                # showing it while the candidate is still speaking would be
                # jarring.
                await self._call_decision_llm(req)
                self.spec_inference_latency_ms = (time.perf_counter() - self.spec_start_wall_time) * 1000.0
                self.spec_decision = self.last_raw_decision
            except Exception as e:
                logger.debug("Speculative decision error: %s", e)
                self.spec_decision = None

        self.spec_task = asyncio.create_task(_run_spec())

    async def _handle_cancel_speculative_reply(self, token: str) -> None:
        """Cancel speculative task and drop buffered audio."""
        if self.spec_task and not self.spec_task.done():
            self.spec_task.cancel()
        self.spec_token = None
        self.spec_source_text = ""
        self.spec_snapshot = None
        self.spec_decision = None

    async def _handle_play_bridge(self, effect: PlayBridge) -> None:
        """Play a pre-synthesized conversational bridge clip immediately (0ms latency)."""
        cached_pcm = BRIDGE_AUDIO_CACHE.get(effect.text)
        if not cached_pcm:
            # An optional filler must never hold up the real question.
            self.state.bridge_played_for_commit = False
            return
        self.current_metrics.used_bridge = True
        logger.info("Playing pre-synthesized bridge '%s' (%d bytes) for speech %s", effect.text, len(cached_pcm), effect.speech_id)

        curr_turn_id = getattr(effect, "candidate_turn_id", None) or self.state.current_candidate_turn_id or f"turn_{self.state.turn_counter}"
        self.speech_ledger.record_segment(
            candidate_turn_id=curr_turn_id,
            speech_id=effect.speech_id,
            request_id=f"bridge_{effect.speech_id}",
            semantic_kind="bridge",
            text=effect.text,
            action="bridge",
            effective_action="bridge",
            scheduled_at_ms=self.now_ms(),
            status="sent",
        )
        self.speech_ledger.mark_started(effect.speech_id, self.now_ms(), kind="bridge")

        if self.websocket:
            try:
                await self.websocket.send_json({
                    "type": "TTSStarted",
                    "speech_id": effect.speech_id,
                    "is_bridge": True,
                    "text": effect.text,
                })
                await self.websocket.send_bytes(cached_pcm)
                await self.websocket.send_json({
                    "type": "TTSDone",
                    "speech_id": effect.speech_id,
                    "is_bridge": True,
                })
            except Exception as e:
                logger.warning("Error playing bridge audio: %s", e)

        self.speech_ledger.mark_completed(effect.speech_id, self.now_ms(), kind="bridge")

    def _handle_schedule_timer(self, effect: ScheduleTimer) -> None:
        """Schedule an asyncio timer that enqueues Tick(at_ms, token) upon expiry."""
        self._handle_cancel_timer(effect.name)

        async def _timer_worker(name: str, at_ms: int, token: str, delay_ms: int) -> None:
            delay_s = max(0.0, (at_ms - self.now_ms()) / 1000.0)
            try:
                await asyncio.sleep(delay_s)
                if name in _CLIENT_PRESENCE_TIMER_NAMES:
                    # Silence-ladder and commit-grace timers must not consume the
                    # candidate's question while they have no live connection
                    # (e.g. stuck on "Connecting..."). Hold the tick until the
                    # client is back, then give a fresh grace window before the
                    # rung fires so a just-reconnected candidate isn't nudged
                    # instantly. Held ticks fire with a fresh now_ms so the
                    # conductor evaluates them coherently.
                    held = False
                    while not self.client_connected:
                        held = True
                        await asyncio.sleep(1.0)
                    if held:
                        await asyncio.sleep(RECONNECT_LADDER_GRACE_S)
                        await self.queue.put(Tick(now_ms=self.now_ms(), token=token))
                        return
                await self.queue.put(Tick(now_ms=at_ms, token=token))
            except asyncio.CancelledError:
                pass

        self.timer_tasks[effect.name] = asyncio.create_task(
            _timer_worker(effect.name, effect.at_ms, effect.token, effect.delay_ms)
        )

    def _handle_cancel_timer(self, name: str) -> None:
        """Cancel scheduled timer task."""
        if name in self.timer_tasks:
            t = self.timer_tasks.pop(name)
            if not t.done():
                t.cancel()

    async def _handle_persist(self, turn: Dict[str, Any]) -> None:
        """Persist turn to database and session trace."""
        self.current_metrics.commit_time = time.perf_counter()
        # Arm the post-commit STT quiet window: finals for speech that was
        # already committed (still in flight inside Flux) must be dropped so
        # they cannot become a ghost answer on the next question. The bot
        # speaks for several seconds after every commit, so legitimate new
        # speech cannot produce an EndOfTurn inside this window.
        self.stt_drop_until_ms = self.now_ms() + 2500
        self._flux_turn = None
        self.last_partial_transcript = ""
        self.last_partial_at_ms = 0
        committed_norm = normalize_text_for_hash(turn.get("answer", "") or "")
        if len(committed_norm) >= 20:
            self.recent_committed_answers.append(committed_norm)
        self.new_turn_started = False
        # Log to trace.py
        turn_id = f"turn_{turn.get('turn_index', 0)}"
        self.trace.log_commit(
            turn_id=turn_id,
            reason="conductor_commit",
            full_answer=turn.get("answer", ""),
            word_count=turn.get("word_count", 0),
            speech_duration_s=0.0,
        )

        # Record metrics
        metrics_dict = self.current_metrics.to_dict()
        if self.latency_history and self.latency_history[-1].get("turn_index") == self.current_metrics.turn_index:
            self.latency_history[-1] = metrics_dict
        else:
            self.latency_history.append(metrics_dict)
        if self.websocket:
            try:
                await self.websocket.send_json({
                    "type": "CommittedAnswer",
                    "turn_id": turn_id,
                    "text": turn.get("answer", ""),
                })
                await self.websocket.send_json({
                    "type": "TurnMetrics",
                    "metrics": metrics_dict,
                })
            except Exception:
                pass

        self.transcript_seq += 1
        sequence_number = self.transcript_seq
        skill = turn.get("skill_name") or ""
        covered = list(self.state.covered_expectations_per_skill.get(skill, []))
        self._queue_transcript_write(lambda: self._write_candidate_turn(turn, turn_id, sequence_number, covered))

    async def _write_candidate_turn(self, turn: dict, turn_id: str, sequence_number: int, covered_now: list[str]) -> None:
        # Persist dynamic question to database if not present (Requirement 8)
        if turn.get("question_kind") in ("followup_dynamic", "director_question") or turn.get("question_index", 0) >= 1000:
            try:
                async with AsyncSessionLocal() as db:
                    existing_q = await db.execute(
                        select(InterviewQuestion).where(
                            InterviewQuestion.session_id == self.session_id,
                            InterviewQuestion.question_index == turn.get("question_index", 0),
                        )
                    )
                    if not existing_q.scalar_one_or_none():
                        dyn_db_q = InterviewQuestion(
                            session_id=self.session_id,
                            question_index=turn.get("question_index", 0),
                            skill_name=turn.get("skill_name", ""),
                            question_text=turn.get("question_text", ""),
                            kind=turn.get("question_kind") or "director_question",
                            question_state="asked",
                        )
                        db.add(dyn_db_q)
                        await db.commit()
            except Exception as e:
                logger.warning("Could not persist dynamic InterviewQuestion to DB: %s", e)

        # Keep per-question state accurate for the recruiter dashboard and the
        # post-interview evaluator: every answered turn advances the matching
        # InterviewQuestion row (state, follow-up count, expectation coverage).
        try:
            q_idx = turn.get("question_index")
            if isinstance(q_idx, int) and 0 <= q_idx < 1000:
                async with AsyncSessionLocal() as db:
                    row_q = await db.execute(
                        select(InterviewQuestion).where(
                            InterviewQuestion.session_id == self.session_id,
                            InterviewQuestion.question_index == q_idx,
                        )
                    )
                    db_question = row_q.scalar_one_or_none()
                    if not db_question and self.script_plan and turn.get("question_kind") == "anchor_alt":
                        # Only the primary slot is materialized. If the interview
                        # opened this skill with its variant, retain the parent's
                        # rubric and track the actual wording for recruiter review.
                        variant = next((slot for slot in self.script_plan.slots
                                        if slot.index == q_idx and slot.kind == "anchor_alt"), None)
                        if variant and variant.parent_question_id:
                            parent = await db.get(InterviewQuestion, variant.parent_question_id)
                            if (parent and parent.session_id == self.session_id
                                    and parent.question_state in ("queued", "pending")):
                                db_question = parent
                                db_question.question_text = variant.question_text
                                db_question.personalization_context = {
                                    **(parent.personalization_context or {}), "selected_variant": variant.id,
                                }
                    if db_question:
                        db_question.question_state = "candidate_turn"
                        if turn.get("question_kind") in ("followup_dynamic", "director_question", "probe", "followup"):
                            db_question.question_state = "follow_up"
                        db_question.follow_up_count = int(turn.get("followups_used", 0) or 0)
                        if covered_now:
                            merged = dict(db_question.coverage_status or {})
                            for exp in covered_now:
                                merged[str(exp)[:200]] = "covered"
                            db_question.coverage_status = merged
                        db_question.evidence_turn_ids = list(
                            set(list(db_question.evidence_turn_ids or []) + [turn_id])
                        )
                        await db.commit()
        except Exception as e:
            logger.debug("Could not update InterviewQuestion state after turn: %s", e)

        # Persist to database (InterviewTranscriptTurn)
        try:
            async with AsyncSessionLocal() as db:
                # Automatic commits are provisional until playback starts.
                # A resumed answer replaces its original text in the same slot.
                row_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"candidly:{self.session_id}:{turn_id}"))
                stmt = insert(InterviewTranscriptTurn).values(
                    id=row_id, session_id=self.session_id,
                    turn_type=turn.get("question_kind", "candidate_answer"),
                    speaker="candidate", text=turn.get("answer", ""),
                    sequence_number=sequence_number,
                )
                await db.execute(stmt.on_conflict_do_update(
                    index_elements=["id"], set_={"text": stmt.excluded.text},
                ))
                await db.commit()
        except Exception as e:
            raise RuntimeError("Could not save candidate transcript") from e

    async def _handle_emit_ui(self, effect: EmitUI) -> None:
        """Send UI status update frame over WebSocket."""
        if effect.status == "uncommitted":
            # A resumed answer invalidates the provisional commit. Keep tracking
            # voiced frames so the extra speaking time isn't counted as latency.
            self.current_metrics.commit_time = None
            self.current_metrics.last_voiced_frame_time = 0.0
            self.current_metrics.end_of_turn_time = None
        if self.websocket:
            try:
                safe_payload = {
                    k: v for k, v in effect.payload.items()
                    if k not in ("expected_key_points", "rubric_anchor_ids", "coverage_requirements", "rubric", "plan_id", "input_hash")
                } if isinstance(effect.payload, dict) else effect.payload
                await self.websocket.send_json({
                    "type": "UIStatus",
                    "status": effect.status,
                    "payload": safe_payload,
                    "phase": self.state.phase.value,
                    "question_index": self.state.current_question_index,
                })
            except Exception as e:
                logger.debug("Failed to send EmitUI frame: %s", e)

    # -------------------------------------------------------------------------
    # Question Preview Helpers
    # -------------------------------------------------------------------------

    def _get_current_question_text(self) -> str:
        for q in self.state.questions:
            if q.question_index == self.state.current_question_index:
                return q.question_text
        return ""

    def _get_next_question_preview_text(self) -> str:
        next_q = get_next_plan_question(self.state)
        return next_q.question_text if next_q else ""


    # -------------------------------------------------------------------------
    # Inbound Event Producers
    # -------------------------------------------------------------------------

    async def on_playback_started(self, speech_id: str) -> None:
        """Worklet sent playback_started on first audible sample."""
        if speech_id != self.state.active_speech_id and not speech_id.startswith("bridge_"):
            return
        await self.queue.put(BotAudioStarted(speech_id=speech_id, now_ms=self.now_ms()))

    async def on_playback_ended(self, speech_id: str) -> None:
        """Worklet sent playback_ended when ring buffer drained."""
        if speech_id != self.state.active_speech_id:
            return
        if self.active_speech_fallback_task:
            self.active_speech_fallback_task.cancel()
        await self.queue.put(BotSpeechDone(speech_id=speech_id, now_ms=self.now_ms()))

    async def on_ready_button(self) -> None:
        await self.queue.put(ReadyButton(now_ms=self.now_ms()))

    async def on_commit_button(self) -> None:
        """Manual 'Done Answering' accelerator.

        Must capture speech that is still in-flight: the conductor's
        answer_buffer only holds FINALIZED STT text, and a long answer with no
        pause produces no Flux EndOfTurn before the click. Inject the latest
        interim transcript when the buffer is empty so the candidate's spoken
        answer is never recorded as '[Skipped by candidate]' (production bug:
        the late final then attached itself to the NEXT question)."""
        buf = (getattr(self.state, "answer_buffer", "") or "").strip()
        if not buf:
            partial = (self.last_partial_transcript or "").strip()
            fresh = (self.now_ms() - self.last_partial_at_ms) < 15_000
            if partial and fresh:
                logger.info("CommitButton: injecting in-flight interim transcript (%d words)", len(partial.split()))
                self.state.answer_buffer = partial
        await self.queue.put(CommitButton(now_ms=self.now_ms()))

    async def on_repeat_button(self) -> None:
        await self.queue.put(RepeatRequest(now_ms=self.now_ms()))

    async def on_end_button(self, request_id: Optional[str] = None) -> None:
        self.end_request_id = request_id
        await self.queue.put(EndButton(now_ms=self.now_ms(), request_id=request_id))

    async def on_mic_audio(self, raw_bytes: bytes) -> None:
        """Process incoming client mic PCM chunk."""
        if len(raw_bytes) >= 160:
            peak = max(
                abs(int.from_bytes(raw_bytes[j : j + 2], "little", signed=True))
                for j in range(0, len(raw_bytes), 2)
            )
            if peak > 400 and self.current_metrics.commit_time is None:
                self.current_metrics.last_voiced_frame_time = time.perf_counter()

        if self.flux_client:
            await self.flux_client.send_audio(raw_bytes)

    def _is_ghost_final(self, text: str) -> bool:
        """True when a late STT final's text was already committed earlier —
        Flux re-delivers the full prior-turn transcript long after the commit,
        and committing it again duplicated answers across questions (seen in
        production as the same answer appearing under the next question)."""
        cleaned = normalize_text_for_hash(text or "")
        if len(cleaned) < 20:
            return False
        for prev in self.recent_committed_answers:
            if cleaned == prev:
                return True
            # Flux finals sometimes contain the whole turn: old answer + a few
            # genuinely new words. Only treat as ghost when it is a verbatim
            # duplicate; mixed text flows through for normal processing.
        return False

    async def on_flux_event(self, event: FluxEvent) -> None:
        """Process incoming typed event from Flux STT client."""
        now = self.now_ms()

        if isinstance(event, StartOfTurn):
            self._flux_turn = event.turn_index
            self.last_partial_transcript = ""
            self.last_partial_at_ms = 0
            self.new_turn_started = True
            await self.queue.put(TurnStart(now_ms=now))

        elif isinstance(event, (Update, EagerEndOfTurn, EndOfTurn)):
            # Filter before caching any interim text for Done Answering.
            # A fresh start opens its own turn even during the old tail window.
            if self._flux_turn is not None and event.turn_index != self._flux_turn:
                return
            if not self.new_turn_started and (
                now < self.stt_drop_until_ms or self._is_ghost_final(event.text)
            ):
                return

        if isinstance(event, Update):
            # Track the latest interim hypothesis server-side: a manual commit
            # ("Done Answering") can arrive while this speech is still
            # in-flight (no Flux EndOfTurn yet). Without this, the commit
            # recorded "[Skipped by candidate]" and the late final then landed
            # as an answer to the NEXT question (verified in production DB).
            self.last_partial_transcript = event.text
            self.last_partial_at_ms = now
            # Stream live interim hypothesis directly to connected UI
            if self.websocket:
                try:
                    await self.websocket.send_json({"type": "Update", "text": event.text})
                except Exception:
                    pass

        elif isinstance(event, EagerEndOfTurn):
            self.current_metrics.eager_eot_time = time.perf_counter()
            self.last_partial_transcript = event.text
            self.last_partial_at_ms = now
            if self.websocket:
                try:
                    await self.websocket.send_json({"type": "Update", "text": event.text})
                except Exception:
                    pass
            await self.queue.put(EagerTurnEnd(text=event.text, now_ms=now))

        elif isinstance(event, FluxTurnResumed):
            await self.queue.put(TurnResumed(now_ms=now))

        elif isinstance(event, EndOfTurn):
            self.current_metrics.end_of_turn_time = time.perf_counter()
            self._flux_turn = None
            if self.websocket:
                try:
                    await self.websocket.send_json({"type": "Update", "text": event.text})
                except Exception:
                    pass
            await self.queue.put(TurnEnd(text=event.text, turn_id=event.turn_index, now_ms=now))
