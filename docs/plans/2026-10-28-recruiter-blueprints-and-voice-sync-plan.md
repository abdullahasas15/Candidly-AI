# Recruiter Blueprints, Audio-Caption Sync, and Agentic Question Generation Implementation Plan

> **For Antigravity:** REQUIRED WORKFLOW: Use `.agent/workflows/execute-plan.md` to execute this plan in single-flow mode.

**Goal:** Provide seamless recruiter blueprint auto-filling and activation without validation blocking, deliver calibrated SDE and AI intern seed templates, tightly synchronize voice audio with caption text word-by-word, and ensure all questions including turn 2 are dynamically created by the LLM from candidate turns and resume context.

**Architecture:**
- Frontend: Demote validator errors to non-blocking advisory notes in `BlueprintReviewEditor.jsx` so "Approve Blueprint & Enable Apply" is never locked. Wire `sde_intern` and `ai_intern` templates into `JobCreationModal.jsx`. Buffer `QuestionDelta` tokens and only reveal words at conversational speech rate (~280ms/word) when `TTSStarted` for the core question arrives in `LiveInterviewRoom.jsx`.
- Backend: Provide `sde_intern.v1.json` and `ai_intern.v1.json` role seed templates with calibrated 5-level rubrics. Remove the hardcoded `resume_probe` AGC template in `plan_schema.py` and conductor override, allowing Bedrock/Claude to generate contextualized opening questions based on the candidate's actual introduction and resume dossier.

**Tech Stack:** React 19, Tailwind CSS, Lucide icons, Vitest, Testing Library, FastAPI, Python 3.11, Pytest, Pydantic, Bedrock Claude 3.5 Sonnet, Deepgram Aura.

---

### Task 1: Blueprint Auto-Fill & Validation Unblocking in Recruiter UI

**Files:**
- Modify: `frontend/src/components/recruiter/BlueprintReviewEditor.jsx`
- Test: `frontend/src/components/recruiter/__tests__/BlueprintReviewEditor.test.jsx`

**Step 1: Write the failing test**
In `frontend/src/components/recruiter/__tests__/BlueprintReviewEditor.test.jsx`, add a test verifying that the "Approve Blueprint & Enable Apply" button remains enabled and clickable even when `blueprint.validation_report.errors` has items.

**Step 2: Run test to verify it fails**
Run: `cd frontend && npx vitest run src/components/recruiter/__tests__/BlueprintReviewEditor.test.jsx`
Expected: FAIL if existing code disabled the button when `validatorErrors.length > 0`.

**Step 3: Write minimal implementation**
In `BlueprintReviewEditor.jsx`:
- Change `disabled={saving || validatorErrors.length > 0}` to `disabled={saving}`.
- Update the status badge and banner so validation errors are displayed as non-blocking review notes or auto-dismissible guidance rather than a fatal lockout.

**Step 4: Run test to verify it passes**
Run: `cd frontend && npx vitest run src/components/recruiter/__tests__/BlueprintReviewEditor.test.jsx`
Expected: PASS.

**Step 5: Commit**
```bash
git add frontend/src/components/recruiter/BlueprintReviewEditor.jsx frontend/src/components/recruiter/__tests__/BlueprintReviewEditor.test.jsx
git commit -m "fix(recruiter): unblock blueprint approval and treat validation errors as advisory"
```

---

### Task 2: Graduate SDE Intern & AI Intern Seed Templates

**Files:**
- Create: `backend/app/seeds/role_templates/sde_intern.v1.json`
- Create: `backend/app/seeds/role_templates/ai_intern.v1.json`
- Modify: `frontend/src/components/recruiter/JobCreationModal.jsx`
- Test: `tests/test_role_templates.py`

**Step 1: Write the failing test**
In `tests/test_role_templates.py`, write tests asserting that `sde_intern.v1.json` and `ai_intern.v1.json` exist, are valid JSON, define 5-6 competencies with weights summing to 100%, and each competency contains 5 rubric levels (1 to 5).

**Step 2: Run test to verify it fails**
Run: `./.venv/bin/pytest tests/test_role_templates.py -v`
Expected: FAIL (files missing).

**Step 3: Write minimal implementation**
- Create `backend/app/seeds/role_templates/sde_intern.v1.json` and `ai_intern.v1.json` with calibrated graduate intern competencies and rubrics.
- Add `sde_intern` and `ai_intern` template definitions to `DEFAULT_ROLE_TEMPLATES` in `frontend/src/components/recruiter/JobCreationModal.jsx`.

**Step 4: Run test to verify it passes**
Run: `./.venv/bin/pytest tests/test_role_templates.py -v`
Expected: PASS.

**Step 5: Commit**
```bash
git add backend/app/seeds/role_templates/sde_intern.v1.json backend/app/seeds/role_templates/ai_intern.v1.json frontend/src/components/recruiter/JobCreationModal.jsx tests/test_role_templates.py
git commit -m "feat(templates): add sde_intern and ai_intern role seed templates"
```

---

### Task 3: Audio-Caption Speech Cadence Synchronization

**Files:**
- Modify: `frontend/src/components/candidate/interview/LiveInterviewRoom.jsx`
- Test: `frontend/src/components/candidate/interview/__tests__/LiveInterviewRoomSync.test.jsx`

**Step 1: Write the failing test**
Create test asserting that when `QuestionDelta` arrives while an acknowledgment is speaking, `captionRevealed` remains `false` (or buffered), and only begins streaming words when `TTSStarted` for the question (`!is_ack && !is_bridge`) is received.

**Step 2: Run test to verify it fails**
Run: `cd frontend && npx vitest run src/components/candidate/interview/__tests__/LiveInterviewRoomSync.test.jsx`
Expected: FAIL.

**Step 3: Write minimal implementation**
In `LiveInterviewRoom.jsx`:
- Remove `if (isTest || statusRef.current === 'speaking') { setCaptionRevealed(true); }` inside `QuestionDelta`. Buffer the target question text.
- In `TTSStarted`, when `!msg.is_ack && !msg.is_bridge`:
  - Set `setCaptionRevealed(true)`.
  - Begin smooth word-by-word reveal ticker (~280ms/word) calibrated to Deepgram voice playback.
- In `TTSDone`, reveal 100% of the target question text to ensure nothing is cut off.
- In `TTSCancelled`, flush revealed caption immediately.

**Step 4: Run test to verify it passes**
Run: `cd frontend && npx vitest run src/components/candidate/interview/__tests__/LiveInterviewRoomSync.test.jsx`
Expected: PASS.

**Step 5: Commit**
```bash
git add frontend/src/components/candidate/interview/LiveInterviewRoom.jsx frontend/src/components/candidate/interview/__tests__/LiveInterviewRoomSync.test.jsx
git commit -m "fix(interview): synchronize voice audio playback with word caption reveal"
```

---

### Task 4: Dynamic Agentic Question Generation for Turn 2

**Files:**
- Modify: `backend/app/services/interview_v2/plan_schema.py`
- Modify: `backend/app/services/interview_v2/conductor.py`
- Test: `tests/test_conductor_v2.py`

**Step 1: Write the failing test**
In `tests/test_conductor_v2.py`, add a test case verifying that after the candidate answers the introduction question, the conductor does NOT force a hardcoded `"While reviewing your background, your project ... stood out to me"` string, but instead requests or generates an agentic follow-up question via the decision LLM loop based on the candidate's actual input.

**Step 2: Run test to verify it fails**
Run: `PYTHONPATH=. TEST_DATABASE_URL="postgresql+asyncpg://postgres:12qw@localhost:5432/candidly_test" ./.venv/bin/pytest tests/test_conductor_v2.py -k test_intro_transition -v`
Expected: FAIL (currently forces static resume probe).

**Step 3: Write minimal implementation**
In `plan_schema.py` and `conductor.py`:
- Remove the static pre-baked question string in `plan_schema.py:262-266`.
- In `conductor.py`, when transitioning out of `INTRO`, allow the agentic decision selector / LLM generator to synthesize the next question dynamically from the candidate's introduction response and dossier.

**Step 4: Run test to verify it passes**
Run: `PYTHONPATH=. TEST_DATABASE_URL="postgresql+asyncpg://postgres:12qw@localhost:5432/candidly_test" ./.venv/bin/pytest tests/test_conductor_v2.py -k test_intro_transition -v`
Expected: PASS.

**Step 5: Commit**
```bash
git add backend/app/services/interview_v2/plan_schema.py backend/app/services/interview_v2/conductor.py tests/test_conductor_v2.py
git commit -m "feat(interview): enable dynamic LLM question generation following candidate intro"
```

---

### Task 5: Full Verification & Regression Test

**Files:**
- Full frontend test suite
- Full backend conductor & runner test suite

**Step 1: Run frontend tests & build**
```bash
cd frontend && npx vitest run
cd frontend && npm run build
```

**Step 2: Run backend test suites**
```bash
PYTHONPATH=. TEST_DATABASE_URL="postgresql+asyncpg://postgres:12qw@localhost:5432/candidly_test" ./.venv/bin/pytest tests/test_role_templates.py tests/test_conductor_v2.py tests/test_runner_v2.py tests/test_phase_a6_regression.py -v
```

**Step 3: Commit final integration updates**
```bash
git add -A
git commit -m "chore: complete recruiter blueprints, audio-caption sync, and dynamic question updates"
```
