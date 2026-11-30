from contextlib import suppress

from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.text import Text

from retail_agent.query.sanitize import strip_invisible

PROMPT = "[bold cyan]>[/] "
EXIT_WORDS = frozenset({"exit", "quit"})
YES_WORDS = frozenset({"y", "yes"})


class RichTerminal:
    def __init__(self, console: Console) -> None:
        self._console = console
        self._draft: Live | None = None

    def read(self) -> str | None:
        self._stop_draft()
        while (line := self._read_line()) is not None:
            message = line.strip()
            if message.lower() in EXIT_WORDS:
                return None
            if message:
                return message
        return None

    def show(self, text: str) -> None:
        self._stop_draft()
        print_plain(self._console, text)

    def show_draft(self, markdown: str) -> None:
        if self._draft is None:
            self._draft = Live(console=self._console)
            self._draft.start()
        self._draft.update(_answer(markdown))

    def show_reply(self, markdown: str) -> None:
        if self._draft is None:
            self._console.print(_answer(markdown))
            return

        # The finished answer becomes the last frame, which stays on the screen in full.
        self._draft.update(_answer(markdown))
        self._stop_draft()

    def confirm(self, question: str) -> bool:
        self._stop_draft()
        answer = self._read_line(Text(f"{question} [y/N] "))
        return answer is not None and answer.strip().lower() in YES_WORDS

    def close(self) -> None:
        self._stop_draft()

    def _stop_draft(self) -> None:
        if self._draft is not None:
            self._draft.stop()
            self._draft = None

    def _read_line(self, prompt: str | Text = PROMPT) -> str | None:
        try:
            return self._console.input(prompt)
        except (EOFError, KeyboardInterrupt):
            # A launcher such as `uv run` may pass the same Ctrl+C on a second time.
            with suppress(KeyboardInterrupt):
                self._console.print()
            return None


def _answer(markdown: str) -> Markdown:
    # Rich passes escape sequences through, and the model's text may carry some from the data.
    return Markdown(strip_invisible(markdown))


def print_plain(console: Console, text: str, *, soft_wrap: bool = False) -> None:
    console.print(text, markup=False, highlight=False, soft_wrap=soft_wrap)
