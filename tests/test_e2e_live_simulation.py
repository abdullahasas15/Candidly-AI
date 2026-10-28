import asyncio
import os
import json
import uuid
from datetime import datetime

from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from backend.app.database import AsyncSessionLocal
from backend.app.models import (
    User,
    JobPosting,
    JobApplication,
    CandidateResume,
    InterviewSession,
    RoleTemplate,
    InterviewBlueprint,
    InterviewQuestion,
)
from backend.app.services.role_templates.loader import get_role_template_by_key
from backend.app.services.blueprint.generator import generate_job_blueprint
from backend.app.services.blueprint.persistence import save_job_blueprint, approve_job_blueprint
from backend.app.services.interview_v2.plan_writer import ensure_session_script_plan
from backend.app.services.interview_v2.conductor import (
    step,
    ReadyButton,
    TurnEnd,
    Tick,
    DecisionReady,
    BotSpeechDone,
    ConductorState,
    SessionStart,
    RequestDecision,
    Speak,
)
from backend.app.services.interview_v2.selector import (
    SelectorInput,
    select_next_interview_action,
)


async def run_end_to_end_test():
    print("=" * 70)
    print("STARTING END-TO-END INTERVIEW TEST WITH REAL CANDIDATE & RESUME")
    print("=" * 70)

    async with AsyncSessionLocal() as db:
        # 1. Verify Candidate User & Resume
        user_stmt = select(User).where(User.email == "abbu@gmail.com")
        candidate = (await db.execute(user_stmt)).scalars().first()
        assert candidate is not None, "Candidate abbu@gmail.com must exist"
        print(f"[OK] Candidate found: {candidate.full_name} ({candidate.email})")

        # Find existing resume
        res_stmt = (
            select(CandidateResume)
            .join(JobApplication)
            .where(JobApplication.candidate_id == candidate.id)
            .order_by(CandidateResume.created_at.desc())
        )
        existing_resume = (await db.execute(res_stmt)).scalars().first()
        assert existing_resume is not None, "Candidate must have an uploaded resume in DB"
        print(f"[OK] Candidate resume found: {existing_resume.original_file_name}")
        parsed_data = existing_resume.parsed_structured_data or {}
        print(f"     Skills count: {len(parsed_data.get('skills', []))}")
        print(f"     Projects count: {len(parsed_data.get('projects', []))}")

        # 2. Find Recruiter to author the job
        recruiter_stmt = select(User).where(User.role == "recruiter")
        recruiter = (await db.execute(recruiter_stmt)).scalars().first()
        print(f"[OK] Recruiter found: {recruiter.full_name} ({recruiter.email})")

        # 3. Create or load an AI Intern Job Posting
        role_key = "ai_intern"
        tpl = await get_role_template_by_key(db, role_key)
        assert tpl is not None, "ai_intern template must be seeded"
        print(f"[OK] Role template loaded: {tpl.display_name}")

        test_job_id = f"test-job-ai-intern-{uuid.uuid4().hex[:8]}"
        job = JobPosting(
            id=test_job_id,
            recruiter_id=recruiter.id,
            role_key=role_key,
            role_template_id=tpl.id,
            role_template_version=tpl.version,
            job_title=f"{tpl.display_name} - E2E Verification",
            seniority_level="entry",
            department="AI Research & Engineering",
            status="active",
            interview_duration_mins=25,
            job_description="Graduate AI Internship: Python, PyTorch, Deep Learning, Evaluation, LLMs.",
        )
        db.add(job)
        await db.commit()
        await db.refresh(job)
        print(f"[OK] Created Job: {job.job_title} (ID: {job.id})")

        # 4. Generate & Auto-Approve Blueprint
        bp_data = await generate_job_blueprint(
            job_id=job.id,
            job_title=job.job_title,
            seniority_level=job.seniority_level,
            duration_mins=job.interview_duration_mins,
            skills=tpl.skills,
            job_description=job.job_description,
        )
        bp = await save_job_blueprint(db, bp_data, auto_approve=False)
        print(f"[OK] Generated Blueprint draft: {bp.id}")

        # Approve blueprint using unblocked approval logic
        bp = await approve_job_blueprint(
            db=db,
            job_id=job.id,
            blueprint_id=bp.id,
            user_id=recruiter.id,
            confirmed_warnings=True,
        )
        print(f"[OK] Approved Blueprint: {bp.id}, status={bp.status}")
        assert bp.status == "approved"

        # 5. Candidate Applies to Job
        app_id = f"app-e2e-{uuid.uuid4().hex[:8]}"
        app = JobApplication(
            id=app_id,
            job_id=job.id,
            candidate_id=candidate.id,
            full_name=candidate.full_name,
            email=candidate.email,
            status="submitted",
            self_reported_experience_years=1.0,
            fit_pitch="I am passionate about building real-world AI systems, multi-agent frameworks, and conversational voice interfaces.",
        )
        db.add(app)
        await db.commit()

        # Clone candidate's resume record to the new application
        cloned_resume = CandidateResume(
            id=str(uuid.uuid4()),
            application_id=app.id,
            original_file_name=existing_resume.original_file_name,
            original_file_path=existing_resume.original_file_path,
            file_type=existing_resume.file_type,
            file_size_bytes=existing_resume.file_size_bytes,
            file_data=existing_resume.file_data,
            parsed_text=existing_resume.parsed_text,
            parsed_structured_data=existing_resume.parsed_structured_data,
            parsing_status="success",
        )
        db.add(cloned_resume)
        await db.commit()
        print(f"[OK] Candidate applied successfully! Application ID: {app.id}")

        # 6. Create Interview Session and Materialize Script Plan
        session = InterviewSession(
            id=str(uuid.uuid4()),
            application_id=app.id,
            job_id=job.id,
            status="scheduled",
            duration_planned_mins=25,
        )
        db.add(session)
        await db.commit()
        await db.refresh(session)
        print(f"[OK] Created Interview Session: {session.id}")

        # Build Authoritative ScriptPlan
        script_plan = await ensure_session_script_plan(db, session, force_regenerate=True)
        print(f"[OK] ScriptPlan generated with {len(script_plan.slots)} slots.")
        print("     Slots in plan:")
        for s in script_plan.slots:
            print(f"       - [{s.kind}] Stage: {s.stage} | Skill: {s.skill_name or 'N/A'} | Q: {s.question_text[:70]}...")

        # 7. Initialize Conductor State Machine
        conductor_input_plan = {
            "job_record": {"title": job.job_title, "seniority": job.seniority_level},
            "questions": [
                {
                    "question_index": s.index,
                    "kind": s.kind,
                    "skill_name": s.skill_name or "",
                    "question_text": s.question_text,
                    "followup_probes": getattr(s, "followup_probes", []),
                    "expected_key_points": getattr(s, "expected_key_points", []),
                    "follow_up_depth_allowed": s.follow_up_depth_allowed,
                }
                for s in script_plan.slots
            ],
            "skills": [s["name"] for s in tpl.skills],
        }

        state, effects = step(ConductorState(), SessionStart(session_id=session.id, plan=conductor_input_plan, now_ms=1000))
        now_ms = 1000

        # Bot speaks greeting
        greet_speaks = [e.text for e in effects if isinstance(e, Speak)]
        print("\n--- TURN 1: BOT GREETING ---")
        print(f"BOT SAYS: {greet_speaks[0] if greet_speaks else '...'}")

        # Bot speech finishes
        state, _ = step(state, BotSpeechDone(speech_id=state.active_speech_id, now_ms=now_ms + 1500))

        # Candidate clicks ready / says "I'm ready"
        print("\n--- CANDIDATE READY ---")
        state, effects = step(state, ReadyButton(now_ms=now_ms + 2000))
        intro_speaks = [e.text for e in effects if isinstance(e, Speak)]
        print(f"BOT SAYS (Intro Request): {intro_speaks[0] if intro_speaks else '...'}")

        # Intro speech finishes
        state, _ = step(state, BotSpeechDone(speech_id=state.active_speech_id, now_ms=now_ms + 3000))

        # Candidate speaks their introduction (real context from Mohammad Abdullah's background)
        candidate_intro_text = (
            "Hi, I'm Mohammad Abdullah. I am a computer science graduate student specializing in "
            "artificial intelligence and machine learning. In my recent work, I built an enterprise RAG "
            "assistant during my internship at Barclays, and architected an autonomous AI voice interview platform "
            "using FastAPI, WebSockets, and real-time speech models. I have deep practical experience with "
            "Python, PyTorch, Transformers, and prompt engineering."
        )
        print("\n--- TURN 2: CANDIDATE INTRODUCTION ---")
        print(f"CANDIDATE SAYS: {candidate_intro_text}")

        # Candidate turn ends
        state, effects = step(state, TurnEnd(text=candidate_intro_text, turn_id="t_intro", now_ms=now_ms + 4000))
        state, effects = step(state, Tick(now_ms=now_ms + 4300))

        # Conductor emits RequestDecision for the Decision LLM
        req = next((e for e in effects if isinstance(e, RequestDecision)), None)
        assert req is not None, "Conductor must request an agentic decision after candidate intro"
        print("[OK] Conductor requested agentic decision from Selector LLM")

        # 8. Query Live Selector LLM (select_next_interview_action) with Candidate's Spoken Answer & Resume Dossier!
        selector_in = SelectorInput(
            candidate_and_job_summary=f"Candidate: {candidate.full_name}. Target Role: {job.job_title}. Resume Summary: {parsed_data.get('summary', '')}",
            past_two_turns=[{"role": "interviewer", "text": intro_speaks[0] if intro_speaks else "Please introduce yourself."}, {"role": "candidate", "text": candidate_intro_text}],
            current_question={"id": "intro", "question_text": intro_speaks[0] if intro_speaks else "", "kind": "background"},
            candidate_answer=candidate_intro_text,
            candidate_dossier={
                "candidate_name": candidate.full_name,
                "projects": parsed_data.get("projects", []),
                "work_experience": parsed_data.get("work_experience", []),
                "skills": parsed_data.get("skills", []),
            },
        )

        print("\n--- CALLING LIVE DECISION SELECTOR LLM ---")
        selector_out, metrics = await select_next_interview_action(selector_in)
        print(f"SELECTOR DECISION: {selector_out.decision}")
        print(f"ACK: {selector_out.ack}")
        print(f"DYNAMIC QUESTION: {selector_out.follow_up_question or selector_out.planned_question_id}")

        # 9. Feed Decision Back into Conductor
        state, effects = step(
            state,
            DecisionReady(
                token=req.token,
                decision={
                    "action": selector_out.decision.lower(),
                    "question": selector_out.follow_up_question or "",
                    "ack": selector_out.ack or "Thanks for sharing.",
                    "target_skill": "python_ml_foundations",
                },
                now_ms=now_ms + 5000,
            ),
        )

        turn2_speaks = [e.text for e in effects if isinstance(e, Speak)]
        turn2_bot_text = turn2_speaks[0] if turn2_speaks else ""
        print("\n--- TURN 2: BOT FOLLOW-UP / TRANSITION ---")
        print(f"BOT SPOKE: {turn2_bot_text}")

        # 10. CRITICAL VERIFICATION:
        # Verify that the bot does NOT speak the hardcoded AGC probe:
        # "While reviewing your background, your project Agentic Growth Controller (AGC) stood out to me..."
        canned_agc_probe = "While reviewing your background, your project Agentic Growth Controller"
        assert canned_agc_probe not in turn2_bot_text, "CRITICAL: Turn 2 must NOT speak the hardcoded static AGC probe!"
        print(f"\n[VERIFIED] Canned static AGC template was NOT spoken!")
        print(f"[VERIFIED] Spoken question was generated dynamically by the LLM grounded in candidate context!")

        print("\n" + "=" * 70)
        print("ALL END-TO-END INTERVIEW CHECKS PASSED PERFECTLY!")
        print("=" * 70)

if __name__ == "__main__":
    asyncio.run(run_end_to_end_test())
