# Recruiter Blueprints, Audio-Caption Sync, and Agentic Question Generation Design

**Date:** 2026-10-28  
**Status:** Approved  
**Author:** Pair Programming Agent & Lead Engineer  

---

## 1. Context & Motivation

During candidate and recruiter testing on the Candidly AI platform, four specific operational bottlenecks were identified:
1. **Recruiter Blueprint Approval Lockout:** In `BlueprintReviewEditor.jsx`, the "Approve Blueprint & Enable Apply" button is disabled whenever `validation_report.errors` has items. The background validator flags semantic question structure nuances, preventing recruiters from publishing jobs with standard templates. Recruiter intent is for role blueprints to auto-fill competencies and rubrics without human approval gates or question-level blockers.
2. **Missing Graduate Intern Role Blueprints:** Only mid/senior roles existed (`sde`, `ai_engineer`, `data_engineer`, `devops`). Seed templates for `sde_intern` and `ai_intern` were missing.
3. **Voice vs. Text Streaming Desynchronization:** LLM question tokens stream to the UI in chunks (`QuestionDelta`). Because `statusRef.current === 'speaking'` from preceding acknowledgments ("Got it"), the UI immediately revealed the question caption at ~50 tokens/sec. The text completed typing seconds before Deepgram synthesized and began speaking the question audio.
4. **Hardcoded Turn 2 AGC Question:** In `plan_schema.py:262-266` and `conductor.py:3388-3402`, the transition from the candidate introduction unconditionally injected a canned template string: *"While reviewing your background, your project {resume_projects[0]} stood out to me..."*, bypassing the LLM. Candidates with "Agentic Growth Controller (AGC)" on their resume always received the exact same question.

---

## 2. Architectural Design

### 2.1 Blueprint Auto-Fill & Validation Unblocking
- **Template Auto-Fill**: Selecting any role template automatically populates competencies, weights, evaluation criteria, and L1-L5 rubrics into the job and marks it active and approved (`is_active: true`, `status: "approved"`).
- **Non-Blocking Quality Guidance**: In `BlueprintReviewEditor.jsx`, demote `validatorErrors` from fatal lockouts to non-blocking advisory suggestions. The *"Approve Blueprint & Enable Apply"* button will remain enabled so recruiters can save and publish in one click.
- **No Mandatory Blueprint Questions**: Blueprints act as assessment guides (competencies, weights, and rubrics). The interview agent generates questions dynamically in real time during the interview.

### 2.2 SDE Intern & AI Intern Seed Templates
- Define `backend/app/seeds/role_templates/sde_intern.v1.json`:
  - Data Structures & Algorithms (P0, 25%)
  - Core Computer Science & Concurrency Basics (P0, 20%)
  - Problem Decomposition & Clean Code (P0, 20%)
  - Academic & Open-Source Projects Deep-Dive (P0, 20%)
  - Testing & Debugging Mindset (P1, 15%)
  - L1-L5 rubrics calibrated to internship expectations (CS foundation, problem breakdown, willingness to learn, clean reasoning).
- Define `backend/app/seeds/role_templates/ai_intern.v1.json`:
  - Python & Core Machine Learning Foundations (P0, 25%)
  - Model Architectures & Deep Learning Fundamentals (P0, 20%)
  - Data Preprocessing & Evaluation Metrics (P0, 20%)
  - AI / ML Project & Research Deep-Dive (P0, 20%)
  - Modern LLM & GenAI Concepts (P1, 15%)
  - L1-L5 rubrics calibrated to ML graduate students.
- Register both templates in `frontend/src/components/recruiter/JobCreationModal.jsx` and the backend seed loader.

### 2.3 Audio-Caption Cadence Synchronization
- **Buffer Incoming Deltas**: As `QuestionDelta` tokens arrive over WebSocket, buffer cumulative text into state/refs without prematurely triggering caption reveal.
- **Hold During Acknowledgment**: While preceding ack audio plays (`is_ack === true`), keep caption displayed as `…` or the acknowledgment text.
- **Trigger Reveal on Question TTS**: Set `captionRevealed(true)` only when `TTSStarted` arrives for the core question (`!msg.is_ack && !msg.is_bridge`).
- **Pacing Timer**: Stream words onto the screen at ~280ms–320ms per word matching Deepgram Aura's ~150 WPM conversational speaking rate.
- **Flush on TTSDone / Interruption**: On `TTSDone`, reveal 100% of the text. On `TTSCancelled` (interruption), flush displayed text immediately to match state.

### 2.4 Dynamic Agentic Question Generation
- In `plan_schema.py:262-266`, remove the static hardcoded template format string `f"While reviewing your background, {focus} stood out to me..."`.
- In `conductor.py:3388-3402`, remove the unconditional static background injection.
- Transition candidate intro completion to dynamic LLM decision generation: Bedrock/Claude analyzes the candidate's actual spoken intro, cross-references candidate resume projects/skills, and synthesizes a tailored opening question.

---

## 3. Verification Strategy
1. **Frontend Vitest**:
   - `BlueprintReviewEditor.test.jsx`: verify "Approve Blueprint & Enable Apply" button is enabled even when `validatorErrors` has entries.
   - `LiveInterviewRoom.test.jsx`: verify `QuestionDelta` buffers and does not reveal caption while ack audio is playing, and reveals smoothly upon `TTSStarted` for question.
2. **Backend Pytest**:
   - `test_role_templates.py`: verify `sde_intern` and `ai_intern` seeds load with valid weights sum to 100% and 5 calibrated rubric levels.
   - `test_conductor_v2.py`: verify transition from INTRO phase triggers dynamic question generation instead of static AGC template.
3. **Build & Integration**:
   - `npm run build` in `frontend/`.
   - End-to-end dry-run verification.
