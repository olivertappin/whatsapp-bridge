"""LLM agent: talks to a local OpenAI-compatible server (Ollama / LM Studio).

Keeps a short per-chat conversation history in memory and supports optional
function-calling tools. Models without tool support are detected at runtime and
the agent transparently falls back to plain chat.
"""

from __future__ import annotations

import json
import logging
import re
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import openai
from openai import AsyncOpenAI

from .config import Settings

log = logging.getLogger(__name__)

# Reasoning models (qwen3, deepseek-r1, ...) may leak their chain of thought.
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)

ToolFn = Callable[[dict[str, Any]], Awaitable[str]]


class Agent:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._client = AsyncOpenAI(
            base_url=settings.llm_base_url,
            api_key=settings.llm_api_key,
            timeout=settings.llm_timeout_seconds,
            max_retries=2,
        )
        self._history: dict[str, deque[dict[str, Any]]] = {}
        self._tools: dict[str, tuple[dict[str, Any], ToolFn]] = {}
        self._tools_enabled = settings.llm_enable_tools
        self._register_builtin_tools()

    async def aclose(self) -> None:
        await self._client.close()

    # ---------------------------------------------------------------- tools
    def register_tool(self, name: str, description: str, parameters: dict[str, Any], fn: ToolFn) -> None:
        schema = {
            "type": "function",
            "function": {"name": name, "description": description, "parameters": parameters},
        }
        self._tools[name] = (schema, fn)

    def _register_builtin_tools(self) -> None:
        tz_name = self._settings.tz

        async def get_current_datetime(_: dict[str, Any]) -> str:
            try:
                tz = ZoneInfo(tz_name)
            except ZoneInfoNotFoundError:
                tz = ZoneInfo("UTC")
            return datetime.now(tz).strftime("%A %d %B %Y, %H:%M:%S %Z")

        self.register_tool(
            "get_current_datetime",
            "Get the current local date and time. Use whenever the user asks about "
            "the date, time, day of week, or anything relative to 'now'.",
            {"type": "object", "properties": {}, "required": []},
            get_current_datetime,
        )

    async def _run_tool(self, name: str, raw_args: str | None) -> str:
        entry = self._tools.get(name)
        if entry is None:
            return f"Error: unknown tool {name!r}"
        try:
            args = json.loads(raw_args) if raw_args else {}
            if not isinstance(args, dict):
                args = {}
        except json.JSONDecodeError:
            args = {}
        try:
            return await entry[1](args)
        except Exception as exc:  # noqa: BLE001 - surface tool failure to the model
            log.exception("Tool %s failed", name)
            return f"Error running {name}: {exc}"

    # ---------------------------------------------------------- conversation
    def reset(self, chat_id: str) -> None:
        self._history.pop(chat_id, None)

    def _history_for(self, chat_id: str) -> deque[dict[str, Any]]:
        maxlen = self._settings.history_max_messages
        hist = self._history.get(chat_id)
        if hist is None:
            hist = deque(maxlen=maxlen)
            self._history[chat_id] = hist
        return hist

    async def _complete(self, messages: list[dict[str, Any]]) -> Any:
        kwargs: dict[str, Any] = {
            "model": self._settings.llm_model,
            "messages": messages,
            "temperature": self._settings.llm_temperature,
            "max_tokens": self._settings.llm_max_tokens,
        }
        if self._tools_enabled and self._tools:
            kwargs["tools"] = [schema for schema, _ in self._tools.values()]
        try:
            return await self._client.chat.completions.create(**kwargs)
        except openai.BadRequestError as exc:
            if "tools" in kwargs and "tool" in str(exc).lower():
                log.warning(
                    "Model %s rejected tool definitions; disabling tools: %s",
                    self._settings.llm_model, exc,
                )
                self._tools_enabled = False
                kwargs.pop("tools")
                return await self._client.chat.completions.create(**kwargs)
            raise

    async def respond(self, chat_id: str, user_text: str) -> str:
        history = self._history_for(chat_id)
        user_msg = {"role": "user", "content": user_text}
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": self._settings.system_prompt},
            *history,
            user_msg,
        ]

        reply = ""
        for _ in range(self._settings.llm_max_tool_rounds):
            resp = await self._complete(messages)
            if not resp.choices:
                break
            msg = resp.choices[0].message
            if msg.tool_calls:
                messages.append(
                    {
                        "role": "assistant",
                        "content": msg.content or "",
                        "tool_calls": [
                            {
                                "id": tc.id,
                                "type": "function",
                                "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                            }
                            for tc in msg.tool_calls
                        ],
                    }
                )
                for tc in msg.tool_calls:
                    log.info("Running tool %s", tc.function.name)
                    result = await self._run_tool(tc.function.name, tc.function.arguments)
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})
                continue
            reply = _THINK_RE.sub("", msg.content or "").strip()
            break
        else:
            log.warning("Exceeded %d tool rounds", self._settings.llm_max_tool_rounds)

        if not reply:
            reply = "🤔 I couldn't come up with a response. Could you rephrase?"
        else:
            history.append(user_msg)
            history.append({"role": "assistant", "content": reply})
        return reply
