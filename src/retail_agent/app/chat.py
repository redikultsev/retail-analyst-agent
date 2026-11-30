import logging
import signal
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Protocol

from retail_agent.domain.policy import describe
from retail_agent.domain.profile import Profile
from retail_agent.domain.report import DeletionRequest, ReportSummary
from retail_agent.query.sanitize import one_line, strip_invisible

logger = logging.getLogger(__name__)

FAILED_REPLY = (
    "I could not answer that, and I lost the context of this conversation. "
    "Please ask again with the details."
)
TIMEOUT_REPLY = (
    "The answer took too long, and I lost the context of this conversation. "
    "Please ask again, for example about a shorter period."
)
NOTHING_DELETED = "Nothing was deleted."
TRACING_OFF = "Tracing is off: Langfuse could not be set up. The chat works without it."
UNFINISHED_REPLY = (
    "I could not finish the answer. Ask what reports you have to see the current list."
)
MAX_TITLE_CHARS = 80


type OnDraft = Callable[[str], None]


class Agent(Protocol):
    async def reply(self, message: str, on_draft: OnDraft) -> str | DeletionRequest:
        """Answer a message. on_draft gets the answer so far each time it grows."""
        ...

    async def resume(self, agreed: bool, on_draft: OnDraft) -> str:
        """Continue after a deletion request with the person's answer."""
        ...


class ChatChannel(Protocol):
    """Where the Executive types and reads: the command line today, Slack or a web page later."""

    def read(self) -> str | None:
        """Return the next message, or None when the Executive leaves."""
        ...

    def show(self, text: str) -> None: ...

    def show_draft(self, markdown: str) -> None:
        """Show the answer as it is being written."""
        ...

    def show_reply(self, markdown: str) -> None:
        """Show the finished answer in place of its draft."""
        ...

    def close(self) -> None: ...

    def confirm(self, question: str) -> bool:
        """Ask a yes-or-no question. Only a clear yes counts as agreement."""
        ...


class TracedTurn(Protocol):
    def answered(self, reply: str) -> None: ...

    def failed(self, error: BaseException) -> None: ...


class Tracer(Protocol):
    @property
    def recording(self) -> bool:
        """False when traces cannot be recorded. The chat works either way."""
        ...

    @property
    def viewer(self) -> str | None:
        """Address of a local trace viewer, when there is one."""
        ...

    def turn(self, text: str) -> AbstractContextManager[TracedTurn]:
        """Open the trace of one turn: a message and the answer to it."""
        ...

    def close(self) -> None: ...


class Chat:
    def __init__(
        self,
        agent: Agent,
        channel: ChatChannel,
        profile: Profile,
        tracer: Tracer,
        *,
        deletion_max_shown: int,
    ) -> None:
        self._agent = agent
        self._channel = channel
        self._deletion_max_shown = deletion_max_shown
        self._profile = profile
        self._tracer = tracer

    async def run(self) -> None:
        _ctrl_c_ends_the_chat()
        self._greet()

        try:
            while (message := self._channel.read()) is not None:
                await self._reply_to(message)
        finally:
            self._channel.close()
            self._tracer.close()

    def _greet(self) -> None:
        self._channel.show(_greeting(self._profile))
        if not self._tracer.recording:
            self._channel.show(TRACING_OFF)
        elif self._tracer.viewer:
            self._channel.show(f"Traces: {self._tracer.viewer}")

    async def _reply_to(self, message: str) -> None:
        with self._tracer.turn(message) as traced:
            try:
                reply = await self._answer(message)
            except TimeoutError as error:
                logger.exception("the agent ran out of time on a message")
                traced.failed(error)
                self._channel.show(TIMEOUT_REPLY)
            except Exception as error:
                logger.exception("the agent failed on a message")
                traced.failed(error)
                self._channel.show(FAILED_REPLY)
            else:
                traced.answered(reply)
                self._channel.show_reply(reply)

    async def _answer(self, message: str) -> str:
        outcome = await self._agent.reply(message, self._channel.show_draft)
        if isinstance(outcome, str):
            return outcome

        agreed = self._channel.confirm(_deletion_question(outcome, self._deletion_max_shown))
        if not agreed:
            self._channel.show(NOTHING_DELETED)

        try:
            return await self._agent.resume(agreed, self._channel.show_draft)
        except Exception:
            # The person answered, so the reports may already be deleted. Saying only
            # "I could not answer that" would be wrong here.
            logger.exception("the agent failed after a deletion request was answered")
            return UNFINISHED_REPLY


def _greeting(profile: Profile) -> str:
    return (
        f"Retail Analyst Agent. Signed in as {profile.name}, {profile.role}. "
        f"Scope: {describe(profile.scope)}. Type 'exit' to quit."
    )


def _deletion_question(request: DeletionRequest, max_shown: int) -> str:
    reports = request.reports
    lines = [
        f"  {number}. {_title(report)} ({report.created})"
        for number, report in enumerate(reports[:max_shown], start=1)
    ]
    if len(reports) > max_shown:
        lines.append(f"  ... and {len(reports) - max_shown} more")

    which = "this report" if len(reports) == 1 else f"these {len(reports)} reports"
    return "\n".join([*lines, f"Delete {which}?"])


def _title(report: ReportSummary) -> str:
    return one_line(strip_invisible(report.title))[:MAX_TITLE_CHARS]


def _ctrl_c_ends_the_chat() -> None:
    # asyncio.run turns Ctrl+C into a cancel that a waiting input() never sees, so the prompt
    # would ignore it. Python's usual handler makes Ctrl+C end the chat at once, anywhere.
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGINT, signal.default_int_handler)
