# Task Progress Tracker

| Task | Status | Notes |
| :--- | :--- | :--- |
| Task 1: Blueprint auto-fill & validation unblocking | Completed | Validation errors demoted to advisory notes; 1-click approval unblocked on frontend and backend |
| Task 2: Graduate SDE Intern & AI Intern seed templates | Completed | Created calibrated seed templates for sde_intern and ai_intern; registered in JobCreationModal |
| Task 3: Audio-caption speech cadence synchronization | Completed | Synchronized question caption reveal with Deepgram TTSStarted and speech rate |
| Task 4: Dynamic agentic question generation for turn 2 | Completed | Removed hardcoded template override, enabled dynamic LLM question generation from intro |
| Task 5: Full verification & regression test | Completed | All 54 frontend Vitest tests, production build, and 59 backend Pytest tests passed |
| Task 6: Full Multi-Turn E2E Interview Simulation (All Rubrics) | Completed | Tested complete multi-turn flow across all 5 role competencies, live LLM evaluation, Q&A, and clean completion |

## Current voice-interview scope (2026-12-09)

CandidlyAI runs live, adaptive spoken interviews. Live coding is outside the product scope. Proctoring and candidate evaluations are future phases. Earlier evaluation simulations record engineering experiments.

- Fixed premature follow-up timeouts, short responses lost after a turn, and duplicate transcript entries when a candidate continues an answer.
- Reduced initial browser playback buffering and corrected microphone resampling across audio blocks. Added regression coverage for voice turn handling and playback.
- Pending verification: run the database integration suite on a disposable PostgreSQL instance and measure end-of-answer to first audible question (p50/p95) in a real browser with live speech and model providers.

### Current implementation and acceptance register

The IDs match the 9 December project snapshot assembled from Agent Memory, Graphify and the engineering audit. The table records changes in the working tree and the acceptance checks that remain.

| Snapshot IDs | Implemented in the current phase | Remaining verification or decision |
| --- | --- | --- |
| 01–04 | Bound profile, application, interview, transcript and recruiter operations to authenticated accounts. Restricted edits to eligible sessions, removed the public transcript writer and unmounted development and legacy entry points. Required configured database and signing credentials. | Exercise sign-in, expiry and separate recruiter/student accounts in the browser. |
| 05–07 | Merged answer continuations, preserved fresh short responses, ordered transcript writes and flushed before checkpoint or completion. | Verify disconnect during a write and recovery on PostgreSQL. |
| 08–09 | Deferred automated scorecards and evaluation policy. Recruiters can review transcripts and make manual decisions. | Define evidence requirements and validate scorecards in the evaluation phase. |
| 10–11 | Gave tailored decisions one deadline, guarded stale speculation and reused relevant prepared follow-ups on model failure. | Measure real answer-to-question playback latency and listen for relevant follow-ups across skills. |
| 12–13 | Added empty-audio fallback, guarded utterance updates and corrected microphone resampling and buffering. | Listen through long and short replies, captions and interruptions on real hardware. Full spoken barge-in remains an open product decision. |
| 14 | Pause disconnected interviews and coordinate live ownership and preparation with PostgreSQL advisory locks. | Exercise overlapping workers, reconnect and process termination on PostgreSQL. |
| 15–16 | Aligned recruiter edit and decision requests with the API. Advance sends the applicant to the next round. Pre-start edits update the pinned question and prepared script. | Confirm edited wording is spoken in a real interview. |
| 17 | Corrected completion and restart error handling and the default provider fallback path. | Exercise a real provider outage and browser reconnect. |
| 18 | Defaulted to minimal diagnostics, disabled audio capture by default and guarded candidate-data provider fallback. | Confirm retention, deletion and provider consent before rollout. |

The current workflow regression covers recruiter and student registration, job creation, application submission, edits, a persisted answer and recruiter review. It seeds an approved blueprint and substitutes external résumé and personalization calls. A separate WebSocket regression exchanges PCM and playback events with simulated speech providers. These checks do not measure audible latency or validate PostgreSQL lock semantics.

### PostgreSQL and interview verification, 9 December

The backend suite passed on a freshly created PostgreSQL database (114 passed, one skipped). The workflow test now creates the job using the Graduate SDE Intern template. The scripted interview on PostgreSQL completed its introduction, project discussion, four skills, follow-ups, simpler alternative after an admission of unfamiliarity, candidate Q&A and closing. Its candidate speech and playback were simulated. The model connection failed, so this run exercised the prepared-question fallback.

Fixed caption completion to wait for browser playback to drain and made duplicate playback-end notifications idempotent. The 57 frontend tests and production build passed. Direct provider probes from the test environment timed out for both speech directions. The template job endpoint succeeded, but live blueprint generation failed at section generation. This leaves provider-backed blueprint approval, microphone cutoffs, and audible latency open for manual verification.

### Manual interview corrections

The job blueprint now records the skill budget and rubric expectations. Applying creates the candidate interview plan using the job description, résumé, and competencies. The candidate dashboard checks for prepared question rows before offering a fresh start. Existing completed interviews retain their saved scripts.

The recruiter transcript renderer reads the API's text field. All 32 turns of the reported interview contained text. The live room ignores speculative question text, reveals the accepted utterance against browser PCM playback, and refills its audio buffer after an underrun. Caption boundaries are estimated from playback samples. The microphone uses the device audio context rate and sends resampled 16 kHz PCM. The live transcription connection continues receiving silent PCM during interviewer playback. The fallback selector no longer prepends a fixed transition to each new question.

### Candidate-only question generation, 10 December

For job applicants, submission prepares a versioned interview plan bound to the application. The model receives the résumé, job description, competencies and structural slots. It must supply wording for every slot. An unavailable provider or incomplete plan fails preparation and enables retry. Older scheduled plans need regeneration. A recruiter can regenerate an unstarted plan through the same writer. Follow-ups use the live answer, and a decision timeout can advance to the next question already generated for this application.

The PostgreSQL workflow test exercises failed preparation, blocked start, successful retry, answer persistence and recruiter review using a simulated question provider. A separate live speech check synthesized a sentence with Deepgram Aura and transcribed it correctly with Flux. Both Bedrock Nova Pro and Nova Lite returned HTTP 403 AccessDeniedException in the live provider check.
