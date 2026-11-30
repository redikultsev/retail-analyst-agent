import json
import re
from collections.abc import Generator, Iterable, Iterator
from contextlib import contextmanager
from typing import Any
from uuid import uuid4

from google.cloud.bigquery import SchemaField
from google.cloud.bigquery.table import Row
from langchain_core.exceptions import ModelConnectionError
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.messages.tool import tool_call_chunk
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from pydantic import Field

from retail_agent.domain.policy import Brands
from retail_agent.domain.profile import Profile
from retail_agent.query.query_executor import Fetched
from retail_agent.query.sql_guard import AllowedQuery

BEN = Profile("ben", "Ben Ortiz", "Brand manager", Brands(frozenset({"Diesel"})))


class FakeExecutor:
    """Answers with what the test scripted and records what it was asked."""

    def __init__(
        self,
        estimate: int | Exception = 1_000,
        fetch: Fetched | Exception | None = None,
    ) -> None:
        self._estimate = estimate
        self._fetched = fetch or Fetched(("id", "country"), ((1, "Japan"),), 2_048)
        self.estimates: list[AllowedQuery] = []
        self.fetches: list[tuple[AllowedQuery, int]] = []

    async def estimate_bytes(self, query: AllowedQuery) -> int:
        self.estimates.append(query)
        if isinstance(self._estimate, Exception):
            raise self._estimate
        return self._estimate

    async def fetch(self, query: AllowedQuery, max_rows: int) -> Fetched:
        self.fetches.append((query, max_rows))
        if isinstance(self._fetched, Exception):
            raise self._fetched
        return self._fetched


class StubRows:
    schema = (SchemaField("id", "INTEGER"), SchemaField("price", "NUMERIC"))
    job_id = "job-1"
    total_bytes_processed = 2_048

    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        self._rows = [Row(row, {"id": 0, "price": 1}) for row in rows]

    def __iter__(self) -> Any:
        return iter(self._rows)


class StubJob:
    def __init__(
        self, total_bytes_processed: int | None, statement_type: str, tables: list[str]
    ) -> None:
        self.total_bytes_processed = total_bytes_processed
        self.statement_type = statement_type
        self.referenced_tables = tables


class StubClient:
    """Stands in for the Google client and records what it was sent."""

    def __init__(
        self,
        rows: list[tuple[object, ...]] | None = None,
        error: Exception | None = None,
        estimate: int | None = 2_048,
        statement_type: str = "SELECT",
        tables: tuple[str, ...] = ("bigquery-public-data.thelook_ecommerce.orders",),
    ) -> None:
        self._rows = rows or []
        self._error = error
        self._estimate = estimate
        self._statement_type = statement_type
        self._tables = list(tables)
        self.sent: list[tuple[str, bool]] = []
        self.config: Any = None
        self.options: dict[str, Any] = {}

    def query(self, sql: str, job_config: Any, **options: Any) -> StubJob:
        self._record(sql, job_config, options)
        return StubJob(self._estimate, self._statement_type, self._tables)

    def query_and_wait(self, sql: str, job_config: Any, **options: Any) -> StubRows:
        self._record(sql, job_config, options)
        return StubRows(self._rows)

    def _record(self, sql: str, job_config: Any, options: dict[str, Any]) -> None:
        self.sent.append((sql, bool(job_config.dry_run)))
        self.config = job_config
        self.options = options
        if self._error:
            raise self._error


class ScriptedModel(GenericFakeChatModel):
    """Plays the scripted messages in order and records what it was shown."""

    seen: list[str] = Field(default_factory=list)

    def __init__(self, script: Iterable[AIMessage]) -> None:
        super().__init__(messages=iter(script))

    def bind_tools(self, tools: Any, **kwargs: Any) -> "ScriptedModel":
        return self

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        self.seen.append("\n".join(str(message.content) for message in messages))
        return super()._generate(messages, *args, **kwargs)

    def _stream(
        self, messages: list[BaseMessage], *args: Any, **kwargs: Any
    ) -> Iterator[ChatGenerationChunk]:
        """Stream the scripted message word by word, its tool calls with the last word."""
        message = self._generate(messages, *args, **kwargs).generations[0].message
        assert isinstance(message, AIMessage)
        message_id = message.id or f"scripted-{uuid4()}"
        words = re.split(r"(\s)", message.text) or [""]
        calls = [
            tool_call_chunk(
                name=call["name"], args=json.dumps(call["args"]), id=call["id"], index=i
            )
            for i, call in enumerate(message.tool_calls)
        ]
        for number, word in enumerate(words, start=1):
            last = number == len(words)
            chunk = AIMessageChunk(
                content=word, id=message_id, tool_call_chunks=calls if last else []
            )
            yield ChatGenerationChunk(message=chunk)


class BrokenModel(ScriptedModel):
    def __init__(self) -> None:
        super().__init__([])

    def _generate(self, messages: list[BaseMessage], *args: Any, **kwargs: Any) -> ChatResult:
        raise ModelConnectionError("the model is down")


def sql_call(sql: str, number: int = 0) -> AIMessage:
    return tool_call("run_sql", {"sql": sql}, number)


def tool_call(name: str, args: dict[str, Any], number: int = 0) -> AIMessage:
    return tool_calls((name, args, number))


def tool_calls(*calls: tuple[str, dict[str, Any], int]) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {"name": name, "args": args, "id": f"call-{number}"} for name, args, number in calls
        ],
    )


def brands(*names: str) -> Fetched:
    return Fetched(columns=("brand",), rows=tuple((name,) for name in names), bytes_processed=1_024)


class FakeTerminal:
    def __init__(self, messages: list[str], *, confirm: bool = False) -> None:
        self._messages = iter(messages)
        self._confirm = confirm
        self.shown: list[str] = []
        self.drafts: list[str] = []
        self.closed = False

    def read(self) -> str | None:
        return next(self._messages, None)

    def show(self, text: str) -> None:
        self.shown.append(text)

    def show_draft(self, markdown: str) -> None:
        self.drafts.append(markdown)

    def show_reply(self, markdown: str) -> None:
        self.shown.append(markdown)

    def close(self) -> None:
        self.closed = True

    def confirm(self, question: str) -> bool:
        self.shown.append(question)
        return self._confirm


class FakeTracer:
    """Remembers how each turn ended."""

    def __init__(self, *, recording: bool = True, viewer: str | None = None) -> None:
        self.recording = recording
        self.viewer = viewer
        self.turns: list[tuple[str, str]] = []
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def callbacks(self) -> list[Any]:
        return []

    @contextmanager
    def turn(self, text: str) -> Generator["FakeTracer"]:
        self._text = text
        yield self

    def answered(self, reply: str) -> None:
        self.turns.append((self._text, f"answered: {reply}"))

    def failed(self, error: BaseException) -> None:
        self.turns.append((self._text, f"failed: {type(error).__name__}"))
