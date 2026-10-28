import asyncio
import os
import json
import uuid
import re
from datetime import datetime
from typing import Dict, Any, List

from sqlalchemy import select, update
from sqlalchemy.orm import selectinload

from backend.app.database import AsyncSessionLocal
from backend.app.models import (
    User,
    JobPosting,
    JobSkill,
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
    CommitButton,
    TurnEnd,
    Tick,
    DecisionReady,
    BotSpeechDone,
    ConductorState,
    ConductorPhase,
    SessionStart,
    RequestDecision,
    Speak,
    EmitUI,
)
from backend.app.services.interview_v2.selector import (
    SelectorInput,
    select_next_interview_action,
)


async def run_end_to_end_test():
    print("=" * 80)
    print("STARTING FULL END-TO-END MULTI-TURN INTERVIEW SIMULATION ACROSS ALL RUBRICS")
    print("=" * 80)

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
        print(f"     Skills in resume: {len(parsed_data.get('skills', []))}")
        print(f"     Projects in resume: {len(parsed_data.get('projects', []))}")

        # 2. Find Recruiter to author the job
        recruiter_stmt = select(User).where(User.role == "recruiter")
        recruiter = (await db.execute(recruiter_stmt)).scalars().first()
        print(f"[OK] Recruiter found: {recruiter.full_name} ({recruiter.email})")

        # 3. Create an AI Intern Job Posting with all 5 template competencies as JobSkill rows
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
        await db.flush()

        # Seed the 5 JobSkills corresponding to the template competencies
        entry_prof = tpl.seniority_profiles.get("entry", {})
        print(f"[INFO] Populating {len(tpl.skills)} JobSkill rows for job {job.id}:")
        for s in tpl.skills:
            prof = entry_prof.get(s["key"], {})
            skill = JobSkill(
                job_id=job.id,
                name=s["name"],
                category=s.get("category", "Core Technical"),
                priority_tier=prof.get("tier", "P0"),
                weight_percentage=float(prof.get("weight", 20.0)),
                template_skill_key=s.get("key"),
                target_level_min=prof.get("target_level_min", "L2"),
                target_level_max=prof.get("target_level_max", "L3"),
                source="template",
                rubric_l1=s.get("rubric_l1"),
                rubric_l2=s.get("rubric_l2"),
                rubric_l3=s.get("rubric_l3"),
                rubric_l4=s.get("rubric_l4"),
                rubric_l5=s.get("rubric_l5"),
            )
            db.add(skill)
            print(f"       + {s['name']} (Tier: {skill.priority_tier}, Weight: {skill.weight_percentage}%)")
        await db.commit()
        await db.refresh(job)
        print(f"[OK] Created Job with Skills: {job.job_title} (ID: {job.id})")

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
        print(f"[OK] Authoritative ScriptPlan generated with {len(script_plan.slots)} slots.")
        for s in script_plan.slots:
            print(f"       - [{s.kind}] Stage: {s.stage} | Skill: {s.skill_name or 'N/A'}")

        # Map slots by skill name for reference
        skill_slots_map = {}
        for s in script_plan.slots:
            if s.skill_name and s.kind == "anchor":
                skill_slots_map[s.skill_name] = s

        # Verify that all 5 skills are represented in the script plan
        expected_skill_names = [s["name"] for s in tpl.skills]
        for s_name in expected_skill_names:
            assert s_name in skill_slots_map, f"Skill '{s_name}' must have an anchor slot in ScriptPlan"
        print(f"[OK] Verified: All {len(expected_skill_names)} competencies have anchor slots in the script plan!")

        # 7. Initialize Conductor State Machine
        conductor_input_plan = {
            "job_record": {
                "title": job.job_title,
                "seniority": job.seniority_level,
                "department": job.department,
                "description": job.job_description,
            },
            "questions": [
                {
                    "id": s.id,
                    "question_index": s.index,
                    "stage": s.stage,
                    "kind": s.kind,
                    "skill_name": s.skill_name or "",
                    "question_text": s.question_text,
                    "followup_probes": getattr(s, "followup_probes", []),
                    "expected_key_points": getattr(s, "expected_key_points", []),
                    "follow_up_depth_allowed": s.follow_up_depth_allowed,
                    "rubric_levels": getattr(s, "rubric_levels", {}),
                }
                for s in script_plan.slots
            ],
            "skills": expected_skill_names,
        }

        now_ms = 1000
        state, effects = step(ConductorState(), SessionStart(session_id=session.id, plan=conductor_input_plan, now_ms=now_ms))
        print(f"[OK] Conductor initialized. Indexed skills: {state.skill_names}")
        assert state.skill_names == expected_skill_names, "Conductor must preserve ordered skill names"

        # Transcript recorder
        transcript_records: List[Dict[str, Any]] = []
        visited_competencies: List[str] = []
        rubric_evaluations: Dict[str, Any] = {}

        # --- TURN 1: BOT GREETING ---
        greet_speaks = [e.text for e in effects if isinstance(e, Speak)]
        bot_greeting = greet_speaks[0] if greet_speaks else ""
        print(f"\n[TURN 1 - GREETING] BOT: {bot_greeting}")
        transcript_records.append({
            "turn": 1,
            "speaker": "Bot",
            "phase": "greeting",
            "competency": None,
            "text": bot_greeting,
        })

        # Complete greeting speech
        now_ms += 1500
        state, _ = step(state, BotSpeechDone(speech_id=state.active_speech_id, now_ms=now_ms))

        # Candidate clicks ready
        now_ms += 500
        state, effects = step(state, ReadyButton(now_ms=now_ms))
        intro_speaks = [e.text for e in effects if isinstance(e, Speak)]
        bot_intro_prompt = intro_speaks[0] if intro_speaks else ""
        print(f"[TURN 1 - INTRO PROMPT] BOT: {bot_intro_prompt}")
        transcript_records.append({
            "turn": 1,
            "speaker": "Bot",
            "phase": "intro",
            "competency": None,
            "text": bot_intro_prompt,
        })

        now_ms += 1500
        state, _ = step(state, BotSpeechDone(speech_id=state.active_speech_id, now_ms=now_ms))

        # Candidate Introduction Response
        candidate_intro_answer = (
            "Hi, I'm Mohammad Abdullah. I am a computer science graduate student specializing in "
            "artificial intelligence and machine learning. In my recent work, I built an enterprise RAG "
            "assistant during my internship at Barclays, and architected an autonomous AI voice interview platform "
            "using FastAPI, WebSockets, and real-time speech models. I have deep practical experience with "
            "Python, PyTorch, Transformers, and prompt engineering."
        )
        print(f"[TURN 1 - CANDIDATE INTRO] CANDIDATE: {candidate_intro_answer}")
        transcript_records.append({
            "turn": 1,
            "speaker": "Candidate",
            "phase": "intro",
            "competency": None,
            "text": candidate_intro_answer,
        })

        # Candidate turn finishes and commits
        now_ms += 3000
        state, _ = step(state, TurnEnd(text=candidate_intro_answer, turn_id="t_intro", now_ms=now_ms))
        state, effects = step(state, CommitButton(now_ms=now_ms + 100))

        req = next((e for e in effects if isinstance(e, RequestDecision)), None)
        assert req is not None, "Conductor must emit RequestDecision after intro commit"

        # Call live Decision Selector LLM on Intro
        selector_in = SelectorInput(
            candidate_and_job_summary=f"Candidate: {candidate.full_name}. Target Role: {job.job_title}. Resume Summary: {parsed_data.get('summary', '')}",
            past_two_turns=[{"role": "interviewer", "text": bot_intro_prompt}, {"role": "candidate", "text": candidate_intro_answer}],
            current_question={"id": "intro", "question_text": bot_intro_prompt, "kind": "background"},
            candidate_answer=candidate_intro_answer,
            candidate_dossier={
                "candidate_name": candidate.full_name,
                "projects": parsed_data.get("projects", []),
                "work_experience": parsed_data.get("work_experience", []),
                "skills": parsed_data.get("skills", []),
            },
        )
        selector_out, _ = await select_next_interview_action(selector_in)
        print(f"[SELECTOR INTRO DECISION] {selector_out.decision} | Follow-up: {selector_out.follow_up_question}")

        # Feed decision into conductor
        now_ms += 1000
        state, effects = step(
            state,
            DecisionReady(
                token=req.token,
                decision={
                    "action": selector_out.decision.lower(),
                    "question": selector_out.follow_up_question or "",
                    "ack": selector_out.ack or "Thanks for sharing.",
                    "target_skill": expected_skill_names[0],
                },
                now_ms=now_ms,
            ),
        )

        speaks = [e.text for e in effects if isinstance(e, Speak)]
        turn2_bot_text = speaks[0] if speaks else ""
        print(f"\n[TURN 2 - BOT RESPONSE] BOT: {turn2_bot_text}")
        transcript_records.append({
            "turn": 2,
            "speaker": "Bot",
            "phase": state.phase.value,
            "competency": state.skill_names[state.current_skill_index] if 0 <= state.current_skill_index < len(state.skill_names) else None,
            "text": turn2_bot_text,
        })
        now_ms += 1500
        state, _ = step(state, BotSpeechDone(speech_id=state.active_speech_id, now_ms=now_ms))

        # Candidate answers turn 2 (RAG project / background details)
        candidate_turn2_answer = (
            "At Barclays, I engineered a domain-specific retrieval-augmented generation assistant for internal "
            "wealth management analysts. I implemented hybrid search combining BM25 keyword matching with dense "
            "vector embeddings via BGE-large, integrated reciprocal rank fusion (RRF), and evaluated retrieval accuracy "
            "with RAGAS metrics. We reduced hallucination rates by 42% and achieved sub-800ms end-to-end latency."
        )
        print(f"[TURN 2 - CANDIDATE ANSWER] CANDIDATE: {candidate_turn2_answer}")
        transcript_records.append({
            "turn": 2,
            "speaker": "Candidate",
            "phase": "intro_followup",
            "competency": None,
            "text": candidate_turn2_answer,
        })

        now_ms += 3000
        state, _ = step(state, TurnEnd(text=candidate_turn2_answer, turn_id="t_intro_2", now_ms=now_ms))
        state, effects = step(state, CommitButton(now_ms=now_ms + 100))

        req = next((e for e in effects if isinstance(e, RequestDecision)), None)
        assert req is not None, "Conductor must emit RequestDecision after turn 2 commit"

        # Transition to Competency 1: Python & Machine Learning Foundations
        now_ms += 1000
        target_s0 = expected_skill_names[0]
        s0_slot = skill_slots_map[target_s0]
        state, effects = step(
            state,
            DecisionReady(
                token=req.token,
                decision={
                    "action": "new_topic",
                    "question": s0_slot.question_text,
                    "ack": "That gives great context on your Barclays project.",
                    "target_skill": target_s0,
                },
                now_ms=now_ms,
            ),
        )

        speaks = [e.text for e in effects if isinstance(e, Speak)]
        s0_bot_text = speaks[0] if speaks else ""
        print(f"\n[COMPETENCY 1: {target_s0}] BOT: {s0_bot_text}")
        visited_competencies.append(target_s0)
        transcript_records.append({
            "turn": 3,
            "speaker": "Bot",
            "phase": "skill_anchor",
            "competency": target_s0,
            "text": s0_bot_text,
        })
        now_ms += 1500
        state, _ = step(state, BotSpeechDone(speech_id=state.active_speech_id, now_ms=now_ms))

        # Detailed candidate responses mapped to each competency rubric (L3/L4 level)
        competency_answers = {
            "Python & Machine Learning Foundations": (
                "In Python, I leverage NumPy vectorization to eliminate pure Python loops, ensuring multidimensional array operations "
                "execute directly in optimized C/BLAS subroutines. When building supervised models with Scikit-learn or PyTorch, I carefully "
                "balance the bias-variance trade-off: I inspect learning curves, apply L1 Lasso regularization when feature selection and "
                "sparsity are required, and use L2 Ridge/Weight Decay to prevent large weights from amplifying multicollinearity. Crucially, "
                "I fit all transformers, imputers, and scalers strictly within the training fold of cross-validation pipelines to eliminate data leakage."
            ),
            "Model Architectures & Deep Learning Basics": (
                "Neural networks optimize loss surfaces by computing gradients of parameters using reverse-mode automatic differentiation "
                "via backpropagation. Non-linear activation functions like ReLU and GELU are indispensable because without non-linearities, "
                "composing consecutive linear transformations collapses algebraically into a single linear matrix, destroying the capacity "
                "to approximate complex functions. In modern Transformer architectures, scaled dot-product attention computes similarity matrices "
                "between queries and keys, normalized via softmax across the sequence. We apply Layer Normalization rather than Batch Normalization "
                "because LayerNorm computes mean and variance across features per token independently of batch size, preserving stability during inference."
            ),
            "Data Preprocessing & Evaluation Metrics": (
                "When working with imbalanced datasets, raw accuracy is deceiving because predicting the majority class yields a falsely high score. "
                "Instead, I analyze Precision, Recall, and the F1-score harmonic mean. When positive anomalies are scarce, the Precision-Recall "
                "Area Under the Curve (PR-AUC) provides a significantly more reliable diagnostic than ROC-AUC, as ROC-AUC is flattered by a large "
                "volume of true negatives. For dataset splitting, I enforce stratified k-fold cross-validation to maintain label distributions across "
                "all folds, and address class imbalance using cost-sensitive weighted cross-entropy loss alongside threshold optimization."
            ),
            "AI & Machine Learning Project Deep-Dive": (
                "In architecting our autonomous AI voice interview platform, our biggest hurdle was conversational turn-taking latency. "
                "Initially, serial round-trips across Deepgram STT, LLM inference, and TTS audio synthesis resulted in unacceptable 2.5-second silences. "
                "I redesigned the architecture with speculative execution and an Ack-First streaming pipeline: the moment candidate speech completion is detected, "
                "a grounded conversational acknowledgement is streamed immediately via Deepgram TTS in parallel with decision token generation. "
                "We performed ablation studies across quantized and full models, successfully reducing end-to-end turn latency to under 700ms while preserving rubric evaluation rigor."
            ),
            "Modern LLM & GenAI Fundamentals": (
                "Prompt engineering allows rapid zero-shot and few-shot conditioning using structured schemas and system directives. However, when dynamic "
                "or proprietary documents are involved, RAG is the superior architecture because it grounds responses in external vector knowledge without "
                "expensive retraining or risk of catastrophic forgetting. When specialized tone or task format must be permanently internalized, parameter-efficient "
                "fine-tuning like LoRA adapts low-rank weight matrices while keeping base model weights frozen. In production, I also optimize GPU memory footprints "
                "by analyzing KV-cache dynamics and token budget utilization."
            ),
        }

        # Loop through each competency turn
        turn_num = 3
        for idx in range(len(expected_skill_names)):
            curr_skill_name = expected_skill_names[idx]
            cand_ans = competency_answers[curr_skill_name]
            slot = skill_slots_map[curr_skill_name]

            # Candidate speaks their answer
            print(f"[COMPETENCY {idx+1}: {curr_skill_name}] CANDIDATE: {cand_ans[:90]}...")
            transcript_records.append({
                "turn": turn_num,
                "speaker": "Candidate",
                "phase": "skill_response",
                "competency": curr_skill_name,
                "text": cand_ans,
            })

            now_ms += 4000
            state, _ = step(state, TurnEnd(text=cand_ans, turn_id=f"t_skill_{idx}", now_ms=now_ms))
            state, effects = step(state, CommitButton(now_ms=now_ms + 100))

            req = next((e for e in effects if isinstance(e, RequestDecision)), None)
            assert req is not None, f"Conductor must request decision for competency {curr_skill_name}"

            # Query Live Decision Selector LLM with active skill rubric!
            print(f"[SELECTOR] Evaluating candidate response on rubric for '{curr_skill_name}'...")
            selector_in = SelectorInput(
                candidate_and_job_summary=f"Candidate: {candidate.full_name}. Target Role: {job.job_title}. Seniority: Entry Graduate.",
                past_two_turns=[{"role": "interviewer", "text": s0_bot_text}, {"role": "candidate", "text": cand_ans}],
                current_question={
                    "id": slot.id,
                    "stage": slot.stage,
                    "skill_name": curr_skill_name,
                    "text": slot.question_text,
                    "expected_key_points": slot.expected_key_points,
                    "followup_count": 0,
                    "max_followup_depth": slot.follow_up_depth_allowed,
                },
                candidate_answer=cand_ans,
                skill_rubric=slot.rubric_levels,
                allowed_actions=["ADVANCE", "FOLLOW_UP", "CLARIFY_OR_REPEAT"],
                candidate_dossier={
                    "candidate_name": candidate.full_name,
                    "projects": parsed_data.get("projects", []),
                    "work_experience": parsed_data.get("work_experience", []),
                    "skills": parsed_data.get("skills", []),
                },
            )
            selector_out, _ = await select_next_interview_action(selector_in)
            print(f"           Decision: {selector_out.decision} | Estimated Rubric Level: {selector_out.estimated_rubric_level} | Covered: {selector_out.covered_expectations}")

            rubric_evaluations[curr_skill_name] = {
                "decision": selector_out.decision,
                "estimated_level": selector_out.estimated_rubric_level,
                "covered_expectations": selector_out.covered_expectations,
            }

            # Advance to next skill (or QA if last skill)
            next_idx = idx + 1
            now_ms += 1000
            if next_idx < len(expected_skill_names):
                next_skill_name = expected_skill_names[next_idx]
                next_slot = skill_slots_map[next_skill_name]
                decision_payload = {
                    "action": "new_topic",
                    "question": next_slot.question_text,
                    "ack": selector_out.ack or "Understood.",
                    "transition": f"Let's move on to {next_skill_name}.",
                    "target_skill": next_skill_name,
                    "covered_expectations": [str(c) for c in (selector_out.covered_expectations or [])],
                }
            else:
                decision_payload = {
                    "action": "new_topic",
                    "question": "",
                    "ack": selector_out.ack or "Thank you.",
                    "target_skill": "",
                    "covered_expectations": [str(c) for c in (selector_out.covered_expectations or [])],
                }

            state, effects = step(
                state,
                DecisionReady(
                    token=req.token,
                    decision=decision_payload,
                    now_ms=now_ms,
                ),
            )

            turn_num += 1
            speaks = [e.text for e in effects if isinstance(e, Speak)]
            bot_speech = speaks[0] if speaks else ""

            if next_idx < len(expected_skill_names):
                next_skill_name = expected_skill_names[next_idx]
                visited_competencies.append(next_skill_name)
                print(f"\n[COMPETENCY {next_idx+1}: {next_skill_name}] BOT: {bot_speech}")
                transcript_records.append({
                    "turn": turn_num,
                    "speaker": "Bot",
                    "phase": "skill_anchor",
                    "competency": next_skill_name,
                    "text": bot_speech,
                })
            else:
                print(f"\n[ALL COMPETENCIES COMPLETE -> CANDIDATE Q&A] BOT: {bot_speech}")
                transcript_records.append({
                    "turn": turn_num,
                    "speaker": "Bot",
                    "phase": "candidate_qa",
                    "competency": None,
                    "text": bot_speech,
                })

            now_ms += 1500
            state, _ = step(state, BotSpeechDone(speech_id=state.active_speech_id, now_ms=now_ms))

        # Verify that all 5 competencies were visited and questioned
        assert set(visited_competencies) == set(expected_skill_names), (
            f"All 5 competencies must be visited! Visited: {visited_competencies}, Expected: {expected_skill_names}"
        )
        print(f"\n[VERIFIED] All 5 competencies visited: {visited_competencies}")

        # --- CANDIDATE Q&A ---
        assert state.phase == ConductorPhase.CANDIDATE_QA, f"State phase must be CANDIDATE_QA, got {state.phase}"
        candidate_qa_question = (
            "Could you tell me more about the AI engineering team's current focus, and what key projects "
            "an intern would contribute to in their first few months?"
        )
        print(f"\n[CANDIDATE Q&A] CANDIDATE ASKS: {candidate_qa_question}")
        transcript_records.append({
            "turn": turn_num,
            "speaker": "Candidate",
            "phase": "candidate_qa",
            "competency": None,
            "text": candidate_qa_question,
        })

        now_ms += 3000
        state, _ = step(state, TurnEnd(text=candidate_qa_question, turn_id="t_qa_1", now_ms=now_ms))
        state, effects = step(state, CommitButton(now_ms=now_ms + 100))

        req = next((e for e in effects if isinstance(e, RequestDecision)), None)
        assert req is not None, "Conductor must request decision for candidate question"

        # Selector answers candidate's question with job facts
        now_ms += 1000
        qa_answer_text = (
            "Our AI research team is currently focusing on real-time conversational agents, latency reduction, "
            "and robust evaluation frameworks. As an intern, you will work directly on optimizing our inference pipelines, "
            "implementing model evaluation rubrics, and experimenting with state-of-the-art open-weights models."
        )
        state, effects = step(
            state,
            DecisionReady(
                token=req.token,
                decision={
                    "action": "candidate_qa",
                    "question": qa_answer_text,
                    "ack": "That is a great question.",
                    "target_skill": "Candidate Q&A",
                },
                now_ms=now_ms,
            ),
        )

        speaks = [e.text for e in effects if isinstance(e, Speak)]
        bot_qa_reply = speaks[0] if speaks else ""
        print(f"[CANDIDATE Q&A ANSWER] BOT: {bot_qa_reply}")
        turn_num += 1
        transcript_records.append({
            "turn": turn_num,
            "speaker": "Bot",
            "phase": "candidate_qa",
            "competency": None,
            "text": bot_qa_reply,
        })
        now_ms += 1500
        state, _ = step(state, BotSpeechDone(speech_id=state.active_speech_id, now_ms=now_ms))

        # Candidate finishes Q&A
        candidate_qa_done = "That covers all my questions. Thank you so much for the detailed information!"
        print(f"\n[CANDIDATE Q&A DONE] CANDIDATE: {candidate_qa_done}")
        transcript_records.append({
            "turn": turn_num,
            "speaker": "Candidate",
            "phase": "candidate_qa",
            "competency": None,
            "text": candidate_qa_done,
        })

        now_ms += 2000
        state, _ = step(state, TurnEnd(text=candidate_qa_done, turn_id="t_qa_done", now_ms=now_ms))
        state, effects = step(state, CommitButton(now_ms=now_ms + 100))

        # State should automatically advance to CLOSING
        assert state.phase == ConductorPhase.CLOSING, f"Expected phase CLOSING, got {state.phase}"
        speaks = [e.text for e in effects if isinstance(e, Speak)]
        closing_text = speaks[0] if speaks else ""
        print(f"\n[CLOSING] BOT: {closing_text}")
        turn_num += 1
        transcript_records.append({
            "turn": turn_num,
            "speaker": "Bot",
            "phase": "closing",
            "competency": None,
            "text": closing_text,
        })

        # Complete closing speech
        now_ms += 1500
        state, effects = step(state, BotSpeechDone(speech_id=state.active_speech_id, now_ms=now_ms))
        assert state.phase == ConductorPhase.COMPLETED, f"Expected phase COMPLETED, got {state.phase}"
        assert any(isinstance(e, EmitUI) and e.status == "completed" for e in effects), "Must emit completed UI status"
        print(f"[OK] Conductor state reached: {state.phase.value.upper()}!")

        # --- FULL TRANSCRIPT & RUBRIC REPORT ---
        print("\n" + "=" * 80)
        print("FULL END-TO-END INTERVIEW TRANSCRIPT REPORT")
        print("=" * 80)
        for r in transcript_records:
            comp_tag = f" [{r['competency']}]" if r["competency"] else ""
            print(f"Turn {r['turn']} | {r['speaker']}{comp_tag} ({r['phase']}):")
            print(f"  \"{r['text']}\"\n")

        print("=" * 80)
        print("RUBRIC EVALUATION SUMMARY ACROSS ALL 5 COMPETENCIES")
        print("=" * 80)
        for comp, eval_data in rubric_evaluations.items():
            lvl = eval_data.get("estimated_level") or "ASSESSED"
            cov = eval_data.get("covered_expectations") or []
            print(f"Competency: {comp}")
            print(f"  Estimated Level: {lvl}")
            print(f"  Decision: {eval_data.get('decision')}")
            print(f"  Covered Expectations: {cov}")
            print("-" * 50)

        print("\n" + "=" * 80)
        print("VERIFICATION COMPLETE: ALL 5 RUBRICS EVALUATED, Q&A CONDUCTED, SESSION FINISHED!")
        print("=" * 80)


if __name__ == "__main__":
    asyncio.run(run_end_to_end_test())
