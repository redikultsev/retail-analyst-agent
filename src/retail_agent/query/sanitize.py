import re
import unicodedata

from retail_agent.domain.pii import mask_pii

REDACTED = "[redacted]"
MAX_ERROR_CHARS = 300

URL = re.compile(r"https?://\S+")
QUERY_POSITION = re.compile(r"\s*at \[\d+:\d+\]")
PROJECT_PATH = re.compile(r"projects/[^/\s]+")
CONTROL_AND_INVISIBLE = ("Cc", "Cf")


def redact(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, REDACTED)
    return PROJECT_PATH.sub(f"projects/{REDACTED}", text)


def one_line(text: str) -> str:
    return " ".join(text.split())


def short_error(detail: str, secrets: tuple[str, ...]) -> str:
    """A short error text that may leave the process: for the model and for traces.

    Links may carry the project id, and positions like `at [1:23]` point into the rewritten
    SQL, not the one the model wrote, so both are dropped.
    """
    text = QUERY_POSITION.sub("", URL.sub("", detail))
    return one_line(redact(text, secrets))[:MAX_ERROR_CHARS]


def error_for_log(detail: str, secrets: tuple[str, ...]) -> str:
    """An error detail for the log: one line, without secrets, emails or phone numbers."""
    return mask_pii(one_line(redact(detail, secrets)), "query error")


def strip_invisible(text: str) -> str:
    return "".join(
        char
        for char in text
        if char in "\n\t" or unicodedata.category(char) not in CONTROL_AND_INVISIBLE
    )
