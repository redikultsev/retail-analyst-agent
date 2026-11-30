from contextlib import suppress

from rich.console import Console
from rich.markdown import Markdown
from rich.text import Text

PROMPT = "[bold cyan]>[/] "
EXIT_WORDS = frozenset({"exit", "quit"})
YES_WORDS = frozenset({"y", "yes"})


class RichTerminal:
    def __init__(self, console: Console) -> None:
        self._console = console

    def read(self) -> str | None:
        while (line := self._read_line()) is not None:
            message = line.strip()
            if message.lower() in EXIT_WORDS:
                return None
            if message:
                return message
        return None

    def show(self, text: str) -> None:
        print_plain(self._console, text)

    def show_reply(self, markdown: str) -> None:
        self._console.print(Markdown(markdown))

    def confirm(self, question: str) -> bool:
        answer = self._read_line(Text(f"{question} [y/N] "))
        return answer is not None and answer.strip().lower() in YES_WORDS

    def _read_line(self, prompt: str | Text = PROMPT) -> str | None:
        try:
            return self._console.input(prompt)
        except (EOFError, KeyboardInterrupt):
            # A launcher such as `uv run` may pass the same Ctrl+C on a second time.
            with suppress(KeyboardInterrupt):
                self._console.print()
            return None


def print_plain(console: Console, text: str, *, soft_wrap: bool = False) -> None:
    console.print(text, markup=False, highlight=False, soft_wrap=soft_wrap)
