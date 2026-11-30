# LangChain's agent types are only partly known to the type checker.
# pyright: reportUnknownMemberType=false, reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
import asyncio
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from uuid import uuid4

from httpx import TransportError
from langchain.agents import create_agent
from langchain.agents.middleware import (
    ModelCallLimitMiddleware,
    ToolCallLimitMiddleware,
    ToolRetryMiddleware,
)
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelNotFoundError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.runnables import RunnableConfig
from langchain_core.tools import BaseTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command, Interrupt

from retail_agent.domain.report import DeletionRequest, ReportSummary

LIMIT_REPLY = (
    "I reached the limit of steps for one question before finishing. "
    "Ask a narrower question, for example about a shorter period or fewer products."
)

# Errors of the provider, not of the request: another model may still answer.
# A rejected request (400, 401, 403) would fail on the fallback the same way.
FALLBACK_ON = (
    ModelRateLimitError,
    ModelAPIError,
    ModelConnectionError,
    ModelTimeoutError,
    ModelNotFoundError,
    TransportError,
)


type OnDraft = Callable[[str], None]


class LangChainAgent:
    def __init__(
        self,
        model: BaseChatModel,
        fallback: BaseChatModel,
        tools: Sequence[BaseTool],
        system_prompt: str,
        *,
        max_model_calls: int,
        max_tool_calls: Mapping[str, int],
        timeout_s: float,
        callbacks: Sequence[BaseCallbackHandler] = (),
    ) -> None:
        # create_agent is typed for a single chat model but works with fallbacks too:
        # bind_tools reaches both models.
        model_with_fallback = model.with_fallbacks([fallback], exceptions_to_handle=FALLBACK_ON)
        self._graph = create_agent(  # pyright: ignore[reportCallIssue]
            model_with_fallback,  # pyright: ignore[reportArgumentType]
            tools,
            system_prompt=system_prompt,
            checkpointer=InMemorySaver(),
            middleware=[  # pyright: ignore[reportArgumentType]
                ModelCallLimitMiddleware(run_limit=max_model_calls, exit_behavior="error"),
                *(
                    ToolCallLimitMiddleware(tool_name=name, run_limit=limit)
                    for name, limit in max_tool_calls.items()
                ),
                # A failed tool call goes back to the model as an error, so the turn goes on.
                ToolRetryMiddleware(max_retries=0, on_failure="continue"),
            ],
        )
        self._timeout_s = timeout_s
        self._callbacks = list(callbacks)
        self._thread = self._new_conversation()
        self._waiting: DeletionRequest | None = None

    async def reply(self, message: str, on_draft: OnDraft | None = None) -> str | DeletionRequest:
        return await self._run({"messages": [{"role": "user", "content": message}]}, on_draft)

    async def resume(self, agreed: bool, on_draft: OnDraft | None = None) -> str:
        """Continue after a deletion request with the person's answer."""
        if self._waiting is None:
            raise RuntimeError("no deletion request is waiting for an answer")

        approved = [report.id for report in self._waiting.reports] if agreed else []
        outcome = await self._run(Command(resume=approved), on_draft)
        if isinstance(outcome, DeletionRequest):
            self._forget()
            raise RuntimeError("the model asked to delete reports twice for one question")

        return outcome

    async def _run(
        self, step: dict[str, Any] | Command[Any], on_draft: OnDraft | None
    ) -> str | DeletionRequest:
        try:
            async with asyncio.timeout(self._timeout_s):
                state, pauses = await self._stream(step, on_draft)
        except ModelCallLimitExceededError:
            # The turn stopped between steps; closing it with a reply keeps the conversation.
            await self._graph.aupdate_state(self._thread, {"messages": [AIMessage(LIMIT_REPLY)]})
            self._waiting = None
            return LIMIT_REPLY
        except BaseException:
            # A failed or cancelled question leaves a half-finished turn in the memory.
            self._forget()
            raise

        if pauses:
            reports = tuple(ReportSummary(**report) for report in pauses[0].value)
            self._waiting = DeletionRequest(reports)
            return self._waiting

        self._waiting = None
        text = str(state["messages"][-1].text) if state.get("messages") else ""
        if not text.strip():
            self._forget()
            raise RuntimeError("the model returned an empty answer")

        return text

    async def _stream(
        self, step: dict[str, Any] | Command[Any], on_draft: OnDraft | None
    ) -> tuple[dict[str, Any], tuple[Interrupt, ...]]:
        """Run the graph, pass the answer on as it grows, and return the last state and pauses."""
        draft = ""
        state: dict[str, Any] = {}
        pauses: tuple[Interrupt, ...] = ()
        async for part in self._graph.astream(
            step, self._thread, stream_mode=["messages", "values"], version="v2"
        ):
            if part["type"] == "values":
                state, pauses = part["data"], part["interrupts"]
                continue

            token, _ = part["data"]
            if isinstance(token, AIMessageChunk) and token.text and on_draft:
                draft += token.text
                on_draft(draft)

        return state, pauses

    def _forget(self) -> None:
        self._thread = self._new_conversation()
        self._waiting = None

    def _new_conversation(self) -> RunnableConfig:
        """A fresh conversation memory: the checkpointer keeps the history under this thread_id."""
        return {"configurable": {"thread_id": str(uuid4())}, "callbacks": self._callbacks}
