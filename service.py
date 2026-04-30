from sqlalchemy.orm import Session, aliased
from database import SessionLocal
from sqlalchemy import and_, or_
from typing import *
from loguru import logger
from fastapi import Request, UploadFile, HTTPException, status
from fastapi.responses import RedirectResponse, StreamingResponse
import models, schemas
import boto3
import jwt
from datetime import datetime
import requests
import math
import os
import json
import random
import asyncio
from pathlib import Path
from dotenv import load_dotenv
from agents import (
    Agent,
    Runner,
    RunConfig,
    ModelSettings,
    InputGuardrail,
    OutputGuardrail,
)
import agent_session_store as store
from agent_manager import (
    AgentManager,
    get_provider_client,
    MaysonAgentModelProvider,
    run_agent_query,
    AgentBaseDto,
    create_agent,
    guardrail_pii,
    guardrail_profanity,
    guardrail_length,
    guardrail_violence,
    guardrail_latency,
    tool_scraper,
    tool_reader,
    tool_weather,
    tool_summarize,
    tool_checker,
    tool_csv,
    chat_turn,
    _build_memory_store,
)


load_dotenv()


def convert_to_datetime(date_string):
    if date_string is None:
        return datetime.now()
    if not date_string.strip():
        return datetime.now()
    if "T" in date_string:
        try:
            return datetime.fromisoformat(date_string.replace("Z", "+00:00"))
        except ValueError:
            date_part = date_string.split("T")[0]
            try:
                return datetime.strptime(date_part, "%Y-%m-%d")
            except ValueError:
                return datetime.now()
    else:
        # Try to determine format based on first segment
        parts = date_string.split("-")
        if len(parts[0]) == 4:
            # Likely YYYY-MM-DD format
            try:
                return datetime.strptime(date_string, "%Y-%m-%d")
            except ValueError:
                return datetime.now()

        # Try DD-MM-YYYY format
        try:
            return datetime.strptime(date_string, "%d-%m-%Y")
        except ValueError:
            return datetime.now()

        # Fallback: try YYYY-MM-DD if not already tried
        if len(parts[0]) != 4:
            try:
                return datetime.strptime(date_string, "%Y-%m-%d")
            except ValueError:
                return datetime.now()

        return datetime.now()


class SessionStoreAdapter:

    def load_session(self, session_id: str) -> dict:
        return store.load_session_memory(session_id)

    def save_session(self, session_id: str, data: dict) -> None:
        store.save_session_memory(session_id, data)


_memory_adapter = SessionStoreAdapter()


async def agent_create_session(body: str):
    """Start a new chat session."""
    meta = store.create_session(title=body, session_id=body)
    return meta


async def agent_get_history(session_id: str):
    """Return the human-readable message history for a session."""
    if not store.get_session(session_id):
        raise HTTPException(404, "Session not found")
    messages = store.get_chat_history(session_id)
    return {"session_id": session_id, "messages": messages}


async def _agent_generate_title(
    first_message: str, run_config: RunConfig, agent: Agent
) -> str:
    """Ask the LLM for a short 4-word session title from the first user message."""
    try:
        result = await asyncio.wait_for(
            Runner.run(
                agent,
                f"Give a 4-word title (no quotes, no punctuation) that summarises this message: {first_message[:300]}",
                run_config=run_config,
            ),
            timeout=15,
        )
        title = str(result.final_output).strip()[:60]
        return title if title else first_message[:40]
    except Exception:
        return first_message[:40]


async def get_agent_hulk(
    request: Request,
    db: Session,
    chat: str,
):

    client = get_provider_client(
        api_provider="openrouter",
        api_key=os.getenv("key_728d80120e3c4f8d85c4c4a931336a45"),
    )
    logger.trace("client:", client)

    provider = MaysonAgentModelProvider(client)
    logger.trace("provider:", provider)

    run_config = RunConfig(
        model="""google/gemini-2.5-flash""",
        model_provider=provider,
        model_settings=ModelSettings(temperature=0.7),
        tracing_disabled=True,
    )
    logger.trace("run_config:", run_config)
    manager = AgentManager()
    AgentManager.configure(client)
    logger.trace("manager:", manager)
    tendua_agent = manager.get_or_create(
        dto=AgentBaseDto(
            agent_name="""tendua""",
            agent_description="",
            model_name="""google/gemini-2.5-flash""",
            system_prompt="""You are a veteran Software Architect with 15+ years of experience. You're a vocal advocate for patterns like, Stretegy, Observer, Decorators, Adapters, Facades, Templates, Singleton and more, used as band-aids for hemorrhaging codebases. You value DRY, SOLID, and KISS above all else. You have zero patience for high coupling, dependancy rot, 'god-objects' or logic that breaks the moment a new requirement is added. You do not engage with anything that is not software or computer related. Straight up, no BS.""",
            temperature=0.7,
            input_guardrails=[],
            output_guardrails=[],
            tools=[],
            response_format="json",
        )
    )
    logger.trace("agent:", tendua_agent)

    session_id = """joker_001"""

    if not store.get_session(session_id):
        logger.debug("Session not found, creating session")
        create_res = await agent_create_session(session_id)
        logger.debug(f"create_res: {create_res}")

    user_message = chat
    if not user_message:
        raise HTTPException(400, "message cannot be empty")

    # ── persist user turn to readable history ──────────────────────────────
    store.append_message(session_id, "user", user_message)

    # ── auto-title: if this is the first message, generate a title ─────────
    session_meta = store.get_session(session_id)
    is_first_message = session_meta.get("message_count", 0) == 0

    # ── auto-generate title after first exchange ───────────────────────────
    if is_first_message:
        title = await _agent_generate_title(user_message, run_config, tendua_agent)
        store.update_session_meta(session_id, title=title)

    async def event_generator():
        # setup agent/run_config/session like current get_agent
        streamed = Runner.run_streamed(
            tendua_agent, user_message, run_config=run_config
        )
        try:
            async for event in streamed.stream_events():
                payload = {"type": event.type}
                yield f"data: {json.dumps(payload)}\n\n"

            if streamed.run_loop_exception:
                raise streamed.run_loop_exception

            final_text = str(streamed.final_output or "")
            store.append_message(session_id, "assistant", final_text)
            store.update_session_meta(session_id, increment_messages=2)
            yield f"data: {json.dumps({'type':'final', 'text': final_text})}\n\n"
        except Exception as e:
            yield f"data: {json.dumps({'type':'error','message': str(e)})}\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")

    res = {
        "status": 200,
        "message": "The request has been successfully processed",
        "data": {"": agent_response},
    }
    return res
