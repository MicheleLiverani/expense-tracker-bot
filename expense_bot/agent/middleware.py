"""Middleware of the agent: history, prompt, tools of the chat, limits and approval."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

import httpx
from langchain.agents import AgentState
from langchain.agents.middleware import (
    AgentMiddleware,
    HumanInTheLoopMiddleware,
    ModelCallLimitMiddleware,
    ModelRequest,
    ModelResponse,
    ModelRetryMiddleware,
    ToolErrorMiddleware,
    before_agent,
    before_model,
    dynamic_prompt,
    wrap_model_call,
    wrap_tool_call,
)
from langchain.tools.tool_node import ToolCallRequest
from langchain_core.exceptions import (
    ModelAuthenticationError,
    ModelError,
    ModelNotFoundError,
    ModelPermissionDeniedError,
)
from langchain_core.messages import AIMessage, AnyMessage, RemoveMessage, ToolMessage, trim_messages
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.runtime import Runtime
from langgraph.types import Command
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from expense_bot.agent.queries import describe_schema
from expense_bot.agent.tools import (
    WRITE_TOOLS,
    ChatContext,
    InvalidCallError,
    check_write,
    is_allowed,
)
from expense_bot.config import Settings
from expense_bot.db import PERSONAL, SHARED, Category

CANCELLED = "Cancelled by the user. Nothing was saved."
INTERRUPTED = "Interrupted. Check with query_expenses whether it was saved."

RETRY_DELAY_SECONDS = 1.0  # doubles at the second attempt

Reason = Literal["slow", "busy", "limit", "credit", "refused", "setup", "too_long", "empty"]

logger = logging.getLogger(__name__)


class ModelFailure(Exception):
    """A failure of the model that we expect, so it needs no traceback.

    Parameters
    ----------
    reason : Reason
        What the person is told.
    detail : str
        What the log says. Never contains the message of the provider, which can quote people.
    reset : datetime or None
        When the limit ends, for the reason "limit".
    """

    def __init__(self, reason: Reason, detail: str, reset: datetime | None = None) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason: Reason = reason
        self.reset = reset


def _read_error(error: Exception) -> dict[str, Any]:
    """Return what OpenRouter says about an error, or nothing for other providers."""
    with suppress(ValueError, TypeError, KeyError):
        details = json.loads(getattr(error, "body", ""))["error"]
        if isinstance(details, dict):
            return details
    return {}


def _name_failure(error: Exception) -> ModelFailure | None:
    """Recognize a failure we expect. Any other gives None, and keeps its traceback.

    Some provider packages raise the standard errors of LangChain. Others, such as the one of
    OpenRouter, only give the code of the answer.
    """
    if isinstance(error, httpx.TransportError):
        return ModelFailure("busy", type(error).__name__)
    status = getattr(error, "status_code", None)
    details = _read_error(error)
    # An error that comes while the model is answering has status 200, and its code inside.
    code = details.get("code") if status == 200 else status
    detail = str(code or type(error).__name__)
    spending_limit = (details.get("metadata") or {}).get("limit_source")
    # Paid requests that are still running can use up a small credit for a moment.
    if code == 402 and spending_limit == "openrouter_in_flight_budget":
        return ModelFailure("busy", "402, too many requests at once for the credit")
    # OpenAI has no code of its own for this, only a name.
    out_of_credit = getattr(error, "code", None) == "insufficient_quota"
    if code == 402 or (code == 403 and spending_limit) or out_of_credit:
        return ModelFailure("credit", detail)
    # Moderation, or a key without permission.
    if code == 403 or isinstance(error, ModelPermissionDeniedError):
        return ModelFailure("refused", detail)
    if code in (401, 404) or isinstance(error, (ModelAuthenticationError, ModelNotFoundError)):
        return ModelFailure("setup", detail)
    # Only limits of the account say when they end, in milliseconds. Those of a provider do not.
    if code == 429:
        reset = getattr(error, "headers", {}).get("X-RateLimit-Reset", "")
        if reset.isdigit():
            return ModelFailure("limit", "429", datetime.fromtimestamp(int(reset) / 1000, UTC))
    can_retry = isinstance(error, ModelError) and error.is_retryable
    server_failed = isinstance(code, int) and code >= 500
    if code in (408, 429) or status == 200 or server_failed or can_retry:
        return ModelFailure("busy", detail)
    return None


def _is_busy(error: Exception) -> bool:
    return isinstance(error, ModelFailure) and error.reason == "busy"


@wrap_model_call
async def name_failures(
    request: ModelRequest[ChatContext],
    handler: Callable[[ModelRequest[ChatContext]], Awaitable[ModelResponse]],
) -> ModelResponse:
    """Turn the failures we expect into a ModelFailure."""
    try:
        return await handler(request)
    except Exception as error:
        if failure := _name_failure(error):
            raise failure from error
        raise


def is_cancelled(result: ToolMessage) -> bool:
    """Tell whether a tool call ended because a person cancelled it."""
    return CANCELLED in str(result.content)


@before_model(can_jump_to=["end"])
def stop_after_decision(state: AgentState, runtime: Runtime) -> dict[str, Any] | None:
    """End the run once people have decided, because the card already shows the result."""
    results: list[ToolMessage] = []
    for message in reversed(state["messages"]):
        if not isinstance(message, ToolMessage):
            break
        results.append(message)
    closed = any(is_cancelled(m) or m.content == INTERRUPTED for m in results)
    all_saved = all(m.name in WRITE_TOOLS and m.status == "success" for m in results)
    return {"jump_to": "end"} if results and (closed or all_saved) else None


@wrap_model_call
async def offer_allowed_tools(
    request: ModelRequest[ChatContext],
    handler: Callable[[ModelRequest[ChatContext]], Awaitable[ModelResponse]],
) -> ModelResponse:
    """Show the model only the tools of this kind of chat."""
    kind = request.runtime.context.kind
    tools = [t for t in request.tools if isinstance(t, dict) or is_allowed(t.name, kind)]
    return await handler(request.override(tools=tools))


def _explain_error(error: Exception, request: ToolCallRequest) -> str:
    """Tell the model what to correct, or only that the tool failed."""
    if isinstance(error, InvalidCallError):
        return str(error)
    logger.error("Tool %s failed", request.tool_call["name"], exc_info=error)
    return "The tool failed because of an internal error. Nothing was saved."


def _add_missing_results(messages: list[AnyMessage]) -> list[AnyMessage]:
    """Give a result to tool calls that lost theirs, because providers require one."""
    answered = {m.tool_call_id for m in messages if isinstance(m, ToolMessage)}
    repaired: list[AnyMessage] = []
    for message in messages:
        repaired.append(message)
        if isinstance(message, AIMessage):
            repaired += [
                ToolMessage(INTERRUPTED, name=c["name"], tool_call_id=c["id"], status="error")
                for c in message.tool_calls
                if c["id"] not in answered
            ]
    return repaired


def build_middleware(engine: Engine, settings: Settings) -> list[AgentMiddleware[Any, Any]]:
    """Build the middleware, in the order it must run.

    Parameters
    ----------
    engine : Engine
        The expenses database.
    settings : Settings
        Gives model limits, people and the prompt files.

    Returns
    -------
    list[AgentMiddleware]
        Validation comes before approval, so nobody sees a card with invalid values. The time
        limit comes before the retries, so it covers them all.
    """

    # Once per message, not before every model call, so a long turn is never cut.
    @before_agent
    def trim(state: AgentState, runtime: Runtime) -> dict[str, Any]:
        kept = trim_messages(
            _add_missing_results(state["messages"]),
            max_tokens=settings.model.history_messages,
            token_counter=len,
            strategy="last",
            start_on="human",
        )
        return {"messages": [RemoveMessage(id=REMOVE_ALL_MESSAGES), *kept]}

    @dynamic_prompt
    async def fill_prompt(request: ModelRequest[ChatContext]) -> str:
        return build_prompt(engine, settings, request.runtime.context)

    @wrap_model_call
    async def limit_time(
        request: ModelRequest[ChatContext],
        handler: Callable[[ModelRequest[ChatContext]], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        # One deadline for the whole message. Tools are never interrupted, because nobody would
        # know whether a write was saved.
        try:
            async with asyncio.timeout_at(request.runtime.context.deadline):
                return await handler(request)
        except TimeoutError as error:
            seconds = settings.model.timeout_seconds
            raise ModelFailure("slow", f"no answer in {seconds} s") from error

    @wrap_tool_call
    async def validate(
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        call, tool = request.tool_call, request.tool
        ctx = cast("ChatContext", request.runtime.context)
        # The model can still call a tool it was not offered.
        if tool is None or not is_allowed(call["name"], ctx.kind):
            raise InvalidCallError("This tool does not exist in this chat.")
        # A cancelled write needs no check, and must be cancelled even if it is not valid now.
        if call["name"] not in WRITE_TOOLS or call["id"] in ctx.cancelled:
            return await handler(request)
        args = check_write(engine, settings, tool, call["args"])
        return await handler(request.override(tool_call={**call, "args": args}))

    return [
        stop_after_decision,
        trim,
        fill_prompt,
        offer_allowed_tools,
        ModelCallLimitMiddleware(run_limit=settings.model.max_calls, exit_behavior="error"),
        limit_time,
        ModelRetryMiddleware(
            max_retries=2,
            retry_on=_is_busy,
            on_failure="error",
            initial_delay=RETRY_DELAY_SECONDS,
        ),
        name_failures,
        ToolErrorMiddleware(_explain_error),
        validate,
        HumanInTheLoopMiddleware(
            {name: {"allowed_decisions": ["approve", "reject", "respond"]} for name in WRITE_TOOLS},
            interrupt_mode="per_call",
        ),
    ]


def build_prompt(engine: Engine, settings: Settings, ctx: ChatContext) -> str:
    """Fill in the system prompt for one chat.

    Parameters
    ----------
    engine : Engine
        Gives the current categories.
    settings : Settings
        Gives people, language, currency and the prompt files.
    ctx : ChatContext
        The chat the message comes from.

    Returns
    -------
    str
        The complete system prompt.
    """
    reference, other = settings.people.names
    with Session(engine) as session:
        categories = "\n".join(
            f"- {category.name}: {'; '.join(sub.name for sub in category.subcategories)}"
            for category in session.scalars(select(Category))
        )
    values = {
        "reference_person": reference,
        "other_person": other,
        "today": ctx.today.isoformat(),
        "yesterday": (ctx.today - timedelta(days=1)).isoformat(),
        "language": settings.locale.language,
        "currency": settings.locale.currency,
        "categories": categories,
        "schema": describe_schema(),
        "sender": ctx.person,
    }
    folder = settings.app.config_dir
    chat = _fill_file(folder / f"chat_{ctx.kind}.md", values)
    return _fill_file(folder / "prompt.md", values | {"chat": chat})


def _fill_file(path: Path, values: dict[str, str]) -> str:
    """Replace the placeholders of a prompt file. An error names the file."""
    try:
        return path.read_text(encoding="utf-8").format(**values)
    except (OSError, ValueError, LookupError, AttributeError) as error:
        raise ValueError(f"Cannot use {path.name}: {error!r}") from error


def check_prompts(engine: Engine, settings: Settings) -> None:
    """Stop with a message naming the file, if a prompt file is missing or broken.

    Parameters
    ----------
    engine : Engine
        Gives the current categories.
    settings : Settings
        Gives the prompt files.

    Raises
    ------
    SystemExit
        If the prompt of a kind of chat cannot be built.
    """
    for kind in (SHARED, PERSONAL):
        try:
            build_prompt(engine, settings, ChatContext(0, kind, "", date.today()))
        except ValueError as error:
            raise SystemExit(str(error)) from None
