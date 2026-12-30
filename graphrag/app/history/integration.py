"""HTTP and WebSocket coordination for staged conversation writes."""

import asyncio
import logging
import time
from uuid import uuid4

from fastapi import HTTPException, WebSocketDisconnect

from common.py_schemas.schemas import Message, Role
from . import agent_access
from .db import StorageError
from .diagnostics import TraceRecorder
from .store import HistoryError, MAX_CONTENT, text

logger = logging.getLogger(__name__)
FAILED_RESPONSE = "GraphRAG could not answer this question. Please try again."


class CallerDisconnected(Exception):
    """The peer closed before the disconnect watcher received its event."""


def selected_history(app):
    if getattr(app.state, "history_backend", "legacy") != "tigergraph":
        return None
    service = getattr(app.state, "history_service", None)
    if service is None:
        raise HTTPException(503, "Conversation history is unavailable")
    return service


def history_http_error(error):
    if isinstance(error, StorageError):
        logger.warning("History storage operation failed: %s", error)
        return HTTPException(503, "Conversation history is unavailable")
    code = error.code
    if code in {"authentication_failed", "unresolved_identity"}:
        return HTTPException(401, "Unable to verify history identity", headers={"WWW-Authenticate": "Basic, Bearer"})
    if code == "not_found":
        return HTTPException(404, "Conversation not found")
    if code == "forbidden":
        return HTTPException(403, "Conversation operation denied")
    if code == "overloaded":
        return HTTPException(503, "Conversation history is busy", headers={"Retry-After": "1"})
    if code == "history_too_large":
        return HTTPException(413, "History exceeds the array response limit. Use limit and cursor on history reads.")
    if code in {"request_conflict", "revision_conflict", "turn_in_progress", "turn_interrupted", "turn_mismatch"}:
        return HTTPException(409, "The conversation is busy or the request conflicts with a stored turn")
    if code == "recovery_required":
        return HTTPException(503, "Conversation history recovery is required")
    return HTTPException(400, "Invalid conversation request")


def request_key(value=None):
    return value if value is not None else str(uuid4())


async def execute_turn(service, authorization, graph_name, request_id, conversation_id, question, *,
                       model, engine, agent_work, opened=None, socket_scope=None):
    admission = asyncio.create_task(service.open_chat_turn(
        authorization, graph_name, request_id, conversation_id, question, model=model, engine=engine,
        socket_scope=socket_scope,
    ))
    turn = completion = None
    started = None
    recorder = TraceRecorder()
    try:
        turn = await asyncio.shield(admission)
        if opened is not None:
            await opened(turn)
        if turn.replay is not None:
            # Match the immediate reply, including its unset feedback fields.
            return Message.model_validate({**turn.replay, "feedback": None, "comment": None,
                                           "response_time": round(turn.replay["response_time"], 6),
                                           "query_sources": turn.replay["query_sources"] or None})
        started = time.monotonic()
        try:
            with recorder, agent_access.bind(service, authorization, turn, question):
                answer = await agent_work(agent_access.model_context(turn.history))
            failed = bool(getattr(answer, "_error", None) or (answer.query_sources or {}).get("error"))
            if not failed:
                content = text(answer.natural_language_response or "No answer was returned.", MAX_CONTENT)
                kind = text(answer.response_type or "message", 64, required=True)
        except asyncio.CancelledError:
            raise
        except (CallerDisconnected, WebSocketDisconnect):
            raise asyncio.CancelledError from None
        except Exception:
            logger.warning("Agent execution failed in staged history mode")
            answer, failed = None, True
        if failed:
            content, kind = FAILED_RESPONSE, "error"
        diagnostics, citations = recorder.freeze(answer.query_sources if not failed else None)
        sources = citations or None
        answered = not failed and bool(answer.answered_question)
        elapsed = round(time.monotonic() - started, 6)
        completion = asyncio.create_task(service.close_chat_turn(
            authorization, graph_name, turn, outcome="FAILED" if failed else "SUCCEEDED",
            answer=content, model=model, duration_s=elapsed, answered_question=answered,
            response_kind=kind, sources=sources, error_code="agent_failed" if failed else "",
            diagnostics=diagnostics,
        ))
        result = await asyncio.shield(completion)
        return Message(conversation_id=turn.conversation_id, message_id=result["answer_id"],
                       parent_id=turn.question_id, model=model, content=content, role=Role.SYSTEM,
                       response_time=elapsed, answered_question=answered, response_type=kind, query_sources=sources)
    except asyncio.CancelledError:
        # Drain the in-flight storage step before deciding whether another
        # terminal mutation is needed. A completion already sent to storage wins.
        try:
            if completion is not None:
                await asyncio.shield(completion)
            else:
                if turn is None:
                    turn = await asyncio.shield(admission)
                if turn.replay is None:
                    diagnostics, _ = recorder.freeze()
                    await service.close_chat_turn(authorization, graph_name, turn, outcome="CANCELLED",
                                                  error_code="caller_disconnected", diagnostics=diagnostics,
                                                  duration_s=round(time.monotonic() - started, 6) if started is not None else 0)
        except (HistoryError, StorageError):
            logger.warning("Cancelled history turn requires reconciliation or was deleted")
        raise


async def until_disconnected(work, wait_for_disconnect):
    running = asyncio.create_task(work)
    watcher = asyncio.create_task(wait_for_disconnect())
    try:
        done, _ = await asyncio.wait({running, watcher}, return_when=asyncio.FIRST_COMPLETED)
        if running in done:
            if running.cancelled():
                # The writer settled a cancellation observed while sending progress.
                return None
            return await running
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        return None
    finally:
        watcher.cancel()
        if not running.done():
            running.cancel()
        await asyncio.gather(watcher, running, return_exceptions=True)
