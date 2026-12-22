from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import json
import logging
import os
import time
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Query, WebSocket, WebSocketDisconnect
from sqlalchemy import update

from backend.app.database import AsyncSessionLocal, resource_lease
from backend.app.models import InterviewSession
from backend.app.services.auth import decode_access_token
from backend.app.services.llm_router import warm_bedrock_transport
from backend.app.services.interview_v2.conductor import ConductorPhase
from backend.app.services.ws_ticket_store import consume_ws_ticket
from backend.app.services.interview_v2.runner import (
    SESSION_STATE_CACHE,
    SessionRunner,
    load_real_session_script,
    warmup_bridge_cache,
)
from backend.app.services.voice.aura_tts import AuraTTSClient
from backend.app.services.voice.flux_stt import FluxSTTClient, get_shared_key_pool

logger = logging.getLogger("candidly.interview_v2.router")

router = APIRouter(tags=["interview_v2"])

# Active runner registry: session_id -> SessionRunner
ACTIVE_RUNNERS: Dict[str, SessionRunner] = {}


@router.on_event("startup")
async def _on_startup() -> None:
    """Pre-synthesize the 8 bridge clips into memory at startup and verify director model."""
    try:
        from backend.app.services.interview_v2.director import verify_director_model
        verify_director_model()
    except Exception as e:
        logger.warning("Director model verification failed at startup: %s", e)
    asyncio.create_task(warmup_bridge_cache())


@router.websocket("/ws/interview/{session_id}")
async def ws_interview_endpoint(
    websocket: WebSocket,
    session_id: str,
    ticket: Optional[str] = Query(None),
) -> None:
    """WebSocket endpoint connecting client audio worklet to the Interview v2 SessionRunner."""
    # 1. Extract and cryptographically validate ticket claims BEFORE accept
    auth_ticket = ticket
    if not auth_ticket:
        headers = getattr(websocket, "headers", {})
        auth_header = headers.get("authorization") if hasattr(headers, "get") else None
        if auth_header and auth_header.startswith("Bearer "):
            auth_ticket = auth_header.split(" ")[1]

    claims = None
    if auth_ticket:
        try:
            decoded = decode_access_token(auth_ticket)
            if (decoded.get("type") == "ws_ticket" and decoded.get("session_id") == session_id
                    and decoded.get("role") == "candidate" and decoded.get("jti")):
                claims = decoded
        except HTTPException:
            pass
    if not claims:
        logger.warning("Rejecting unauthenticated WS connection for session %s (no valid ticket)", session_id)
        # Reject at handshake before accept: produces HTTP 403 / close code 1006 in browser
        await websocket.close(code=4401, reason="Unauthorized: Missing or invalid ticket")
        return

    # 1b. Atomically consume the ticket in shared storage. The DB primary-key
    # constraint makes this single-use across workers, not just this process.
    try:
        consumed = await consume_ws_ticket(auth_ticket, claims)
    except Exception as exc:
        logger.exception("WebSocket ticket store unavailable for session %s: %s", session_id, exc)
        await websocket.close(code=1011, reason="Ticket store unavailable")
        return
    if not consumed:
        logger.warning("Rejecting replayed WebSocket ticket for session %s", session_id)
        await websocket.close(code=4401, reason="Unauthorized: Ticket already used")
        return

    # 3. Call accept() BEFORE loading session / checking ownership so terminal close frames reach client
    await websocket.accept()

    # 4. Exact origin check
    headers = getattr(websocket, "headers", {})
    origin = headers.get("origin") if hasattr(headers, "get") else None
    env = os.getenv("ENV", "development").lower()
    raw_allowed = os.getenv("ALLOWED_ORIGINS", "")

    if env == "production":
        allowed_list = [ao.strip() for ao in raw_allowed.split(",") if ao.strip()]
        if not allowed_list:
            logger.critical("ALLOWED_ORIGINS must be configured in production environment!")
            await websocket.send_json({
                "type": "SessionError",
                "error": "ServerConfigurationError",
                "detail": "Allowed origins not configured in production.",
            })
            await websocket.close(code=1011, reason="Server misconfigured")
            return
    else:
        default_origins = [
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:5173",
            "http://127.0.0.1:5173",
        ]
        allowed_list = [ao.strip() for ao in raw_allowed.split(",") if ao.strip()] + default_origins

    if origin:
        allowed_tuples = set()
        for ao in allowed_list:
            p = urlparse(ao)
            allowed_tuples.add((p.scheme, p.hostname, p.port))

        parsed_origin = urlparse(origin)
        origin_tuple = (parsed_origin.scheme, parsed_origin.hostname, parsed_origin.port)
        if origin_tuple not in allowed_tuples:
            logger.warning("Rejecting WS connection from disallowed origin %s (parsed=%s)", origin, origin_tuple)
            await websocket.send_json({
                "type": "SessionError",
                "error": "ForbiddenOrigin",
                "detail": f"Origin {origin} is not allowed.",
            })
            await websocket.close(code=4403, reason="Forbidden origin")
            return

    # 5. Full lifecycle wrapped in try/except/finally
    flux_client: Optional[FluxSTTClient] = None
    aura_client: Optional[AuraTTSClient] = None
    runner: Optional[SessionRunner] = None
    flux_task: Optional[asyncio.Task[None]] = None
    warm_task: Optional[asyncio.Task[None]] = None
    session: Optional[InterviewSession] = None

    resources = AsyncExitStack()
    try:
        acquired = await resources.enter_async_context(resource_lease("interview:" + session_id))
        if not acquired:
            await websocket.send_json({"type": "SessionError", "error": "SessionInUse",
                                       "detail": "Interview already connected. Close the other room and retry.",
                                       "retryable": True})
            await websocket.close(code=1013)
            return
        # Load real session script from database with eager relationships
        session, script = await load_real_session_script(session_id)
        if not session:
            logger.warning("Session %s not found in database", session_id)
            await websocket.send_json({
                "type": "SessionError",
                "error": "SessionNotFound",
                "detail": f"Interview session {session_id} not found.",
            })
            await websocket.close(code=4004, reason="Session not found")
            return

        # Tickets can only operate the authenticated candidate’s own interview.
        user_id = claims.get("sub") or claims.get("id")
        if not session.application or session.application.candidate_id != user_id:
            logger.warning("User %s is not authorized for session %s", user_id, session_id)
            await websocket.send_json({
                "type": "SessionError",
                "error": "Forbidden",
                "detail": "User is not authorized for this session.",
            })
            await websocket.close(code=4403, reason="Forbidden: Not session owner")
            return

        # 2. Status validation (P1-1)
        if session.status == "completed":
            logger.info("Rejecting WS connection for already completed session %s", session_id)
            await websocket.send_json({
                "type": "SessionEnded",
                "session_id": session_id,
                "status": "completed",
                "detail": "Interview session is already completed.",
            })
            await websocket.close(code=1000, reason="Session already completed")
            return

        if session.status == "cancelled":
            logger.info("Rejecting WS connection for cancelled session %s", session_id)
            await websocket.send_json({
                "type": "SessionError",
                "error": "SessionCancelled",
                "detail": "Interview session has been cancelled.",
            })
            await websocket.close(code=4000, reason="Session cancelled")
            return

        if session.status == "scheduled":
            logger.warning("Session %s is in 'scheduled' status; client must call /start first", session_id)
            await websocket.send_json({
                "type": "SessionError",
                "error": "SessionNotStarted",
                "detail": "Interview session has not been started. Please start the interview via preflight first.",
            })
            await websocket.close(code=4000, reason="Session not started")
            return

        # 3. Validate session has questions configured
        if not script.get("questions"):
            logger.warning("Session %s has no questions in database", session_id)
            await websocket.send_json({
                "type": "SessionError",
                "error": "EmptySession",
                "detail": f"Interview session {session_id} has no questions configured.",
            })
            await websocket.close(code=4000)
            return

        # Load persisted conductor state if present
        db_conductor_state = (session.runtime_state or {}).get("conductor_v2") if isinstance(session.runtime_state, dict) else None

        # Key pool & audio clients
        key_pool = get_shared_key_pool()
        # Keyterm biasing materially improves Flux transcription accuracy on the
        # job's domain vocabulary (skills, blueprint terms). It existed for the
        # dev cockpit but was never wired into the production interview socket.
        session_keyterms: list[str] = []
        try:
            from backend.app.services.voice.gateway import get_session_keyterms
            session_keyterms = await get_session_keyterms(session_id)
        except Exception as kt_err:
            logger.warning("Could not load session keyterms for %s: %s", session_id, kt_err)
        flux_client = FluxSTTClient(
            key_pool=key_pool,
            model="flux-general-en",
            keep_audio_clock=True,
            # The conductor adds another 2.5s for unfinished sentences. Avoid
            # stacking that grace period on top of the generic 6s STT timeout.
            eot_timeout_ms=int(os.getenv("EOT_TIMEOUT_MS", "2500")),
            sample_rate=16000,
            encoding="linear16",
            keyterms=session_keyterms or None,
        )
        aura_client = AuraTTSClient(
            key_pool=key_pool,
            sample_rate=24000,
            encoding="linear16",
        )

        try:
            await flux_client.start()
            # Flux connects in its background task while Aura prepares the greeting.
            # Allow a second eight-second handshake plus Flux backoff.
            async with asyncio.timeout(18):
                await aura_client.connect()
                await flux_client.wait_until_ready(timeout=17.0)
        except Exception as e:
            logger.error("Voice initialization failed for session %s: %s", session_id, e)
            transient = isinstance(e, (TimeoutError, ConnectionError))
            await websocket.send_json({
                "type": "SessionError",
                "error": "STTInitializationFailed",
                "retryable": transient,
                "detail": ("Reconnecting to the voice service." if transient
                           else "Voice connection failed. Retry the connection to begin."),
            })
            # Use the browser's bounded reconnect flow for a network timeout.
            await websocket.close(code=1012 if transient else 4003)
            return

        runner = SessionRunner(
            session_id=session_id, script=script, websocket=websocket,
            flux_client=flux_client, aura_client=aura_client, initial_db_state=db_conductor_state,
        )
        ACTIVE_RUNNERS[session_id] = runner

        logger.info("Client successfully initialized /ws/interview/%s (user=%s)", session_id, user_id)

        # Forward Flux events into runner queue with stream monitoring
        async def _forward_flux_loop() -> None:
            try:
                async for ev in flux_client.stream_events():
                    await runner.on_flux_event(ev)
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Transcription stream ended for session %s", session_id)
            if runner.running and runner.state.phase not in (ConductorPhase.COMPLETED, ConductorPhase.CLOSING):
                await websocket.send_json({"type": "SessionError", "error": "STTStreamDisconnected",
                                           "detail": "Reconnecting the microphone transcription stream.", "retryable": True})
                await websocket.close(code=1012)

        # Inform client of session metadata first
        await websocket.send_json({
            "type": "SessionConnected",
            "session_id": session_id,
            "question_count": len(script.get("questions", [])),
        })

        # Wait for explicit client_ready handshake event (60s timeout per P1-11)
        client_ready = False
        try:
            while not client_ready:
                msg = await asyncio.wait_for(websocket.receive(), timeout=60.0)
                if msg["type"] == "websocket.disconnect":
                    return
                if "text" in msg and msg["text"]:
                    try:
                        payload = json.loads(msg["text"])
                    except Exception:
                        continue
                    if payload.get("type") == "client_ready":
                        client_ready = True
                        break
                    elif payload.get("type") == "ping":
                        await websocket.send_json({"type": "pong", "time": time.time()})
                elif "bytes" in msg and msg["bytes"]:
                    pass
        except asyncio.TimeoutError:
            logger.warning("Session %s: client_ready timeout after 60s", session_id)
            await websocket.send_json({
                "type": "SessionError",
                "error": "HandshakeTimeout",
                "detail": "Client audio readiness handshake timed out after 60 seconds.",
            })
            await websocket.close(code=4008)
            return

        # Notify client that handshake is complete
        await websocket.send_json({
            "type": "SessionReady",
            "session_id": session_id,
        })

        warm_task = asyncio.create_task(warm_bedrock_transport())
        flux_task = asyncio.create_task(_forward_flux_loop())
        # Client presence gate: silence-ladder / commit-grace timers hold while
        # no client is connected so a disconnect never consumes a question.
        runner.client_connected = True
        await runner.start()

        # Inbound WebSocket message loop
        while True:
            message = await websocket.receive()

            if message["type"] == "websocket.disconnect":
                return
            if "bytes" in message and message["bytes"]:
                await runner.on_mic_audio(message["bytes"])

            elif "text" in message and message["text"]:
                try:
                    payload = json.loads(message["text"])
                except Exception:
                    continue

                msg_type = payload.get("type", "")

                if msg_type == "playback_started":
                    speech_id = payload.get("speech_id", "")
                    await runner.on_playback_started(speech_id)

                elif msg_type == "playback_ended":
                    speech_id = payload.get("speech_id", "")
                    await runner.on_playback_ended(speech_id)

                elif msg_type == "ready_button":
                    await runner.on_ready_button()

                elif msg_type == "commit_button":
                    await runner.on_commit_button()

                elif msg_type == "repeat_button":
                    await runner.on_repeat_button()

                elif msg_type == "end_button":
                    req_id = payload.get("request_id")
                    await runner.on_end_button(request_id=req_id)

                elif msg_type == "ping":
                    await websocket.send_json({"type": "pong", "time": time.time()})

    except (WebSocketDisconnect, RuntimeError):
        logger.info("Interview WebSocket disconnected for session %s", session_id)
        if runner:
            runner.client_connected = False
    except Exception as e:
        logger.error("Error in Interview WebSocket lifecycle for %s: %s", session_id, e, exc_info=True)
        if runner:
            runner.client_connected = False
        try:
            await websocket.send_json({
                "type": "SessionError",
                "error": "InternalServerError",
                "detail": "Unexpected error in interview session.",
            })
            await websocket.close(code=1011, reason="Internal error")
        except Exception:
            pass
    finally:
        try:
            if warm_task:
                warm_task.cancel()
                await asyncio.gather(warm_task, return_exceptions=True)

            # 1. Wait for in-flight finalization before stopping runner
            if runner:
                try:
                    await runner.wait_for_in_flight_finalization(timeout=10.0)
                except Exception as e:
                    logger.warning("Error waiting for in-flight finalization: %s", e)

            # 2. Cancel and await flux task
            if flux_task:
                flux_task.cancel()
                try:
                    await flux_task
                except (asyncio.CancelledError, Exception):
                    pass

            # 3. Stop Flux client
            if flux_client:
                try:
                    await flux_client.stop()
                except Exception:
                    pass

            # 4. Stop runner
            if runner:
                try:
                    await runner.stop()
                except Exception:
                    pass

            # 5. Close Aura client
            if aura_client:
                try:
                    await aura_client.close()
                except Exception:
                    pass

            # 6. Evict runner from active registry if this was the registered instance
            owns_session = runner is not None and ACTIVE_RUNNERS.get(session_id) is runner
            if owns_session:
                ACTIVE_RUNNERS.pop(session_id, None)

            if owns_session:
                if runner.state.phase != ConductorPhase.COMPLETED:
                    async with AsyncSessionLocal() as db:
                        await db.execute(update(InterviewSession).where(
                            InterviewSession.id == session_id, InterviewSession.status == "in_progress"
                        ).values(status="paused"))
                        await db.commit()
                SESSION_STATE_CACHE.pop(session_id, None)
        finally:
            await resources.aclose()
