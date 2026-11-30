import logging
from dataclasses import dataclass
from typing import Literal, cast

from retail_agent.domain.pii import PiiMask
from retail_agent.domain.policy import AllBrands, Brands, Policy
from retail_agent.query.query_executor import (
    Cell,
    Fetched,
    QueryExecutor,
    QueryRejected,
    QueryTooExpensive,
    Row,
)
from retail_agent.query.sanitize import error_for_log, error_for_model, strip_invisible
from retail_agent.query.sql_guard import AllowedQuery, Rejected, check

logger = logging.getLogger(__name__)

RefusalStatus = Literal[
    "denied",
    "sql_error",
    "runtime_error",
    "too_expensive",
    "timeout",
    "unavailable",
]

HIDDEN_DETAIL = "[hidden: may hold values outside this user's brands]"

REJECTS_THE_MODEL_CAN_FIX = frozenset(
    {"sql_error", "multiple_statements", "unsupported_construct", "guard_error"}
)

MESSAGES: dict[RefusalStatus, str] = {
    "denied": "This query is not allowed.",
    "sql_error": "The query is not valid BigQuery SQL. Check the names and syntax.",
    "runtime_error": (
        "The query failed while running. Typical causes: division by zero, a failed CAST "
        "or an invalid date. Use SAFE_CAST, SAFE_DIVIDE or NULLIF and try again."
    ),
    "too_expensive": "The query would read too much data. Filter by date or aggregate earlier.",
    "timeout": "The query took too long and was cancelled. Simplify it or narrow the period.",
    "unavailable": (
        "The data warehouse cannot be reached. Do not retry; "
        "tell the user that the connection or the setup has to be checked."
    ),
}


@dataclass(frozen=True)
class Answered:
    columns: tuple[str, ...]
    rows: tuple[Row, ...]
    truncated: bool


@dataclass(frozen=True)
class Refused:
    status: RefusalStatus
    message: str
    detail: str | None = None
    """What went wrong, for the log and the start-up check. Never shown to the model."""


class _Refuse(Exception):
    def __init__(
        self,
        status: RefusalStatus,
        message: str | None = None,
        *,
        detail: str | Exception | None = None,
    ) -> None:
        super().__init__(status)
        self.status: RefusalStatus = status
        self.message = message or MESSAGES[status]
        self.detail = detail


class Warehouse:
    def __init__(
        self,
        executor: QueryExecutor,
        policy: Policy,
        *,
        max_bytes: int,
        secrets: tuple[str, ...],
    ) -> None:
        self._executor = executor
        self._policy = policy
        self._max_bytes = max_bytes
        self._secrets = secrets

    @property
    def scope(self) -> AllBrands | Brands:
        return self._policy.scope

    async def run(self, sql: str) -> Answered | Refused:
        try:
            return await self._answer(sql)
        except _Refuse as refusal:
            return self._refused(refusal)
        except Exception as error:
            logger.exception("warehouse failed on a query")
            return self._refused(_Refuse("unavailable", detail=error))

    async def _answer(self, sql: str) -> Answered:
        query = self._guard(sql)
        await self._check_cost(query)
        fetched = await self._fetch(query)

        limit = self._policy.row_limit
        columns = tuple(strip_invisible(name) for name in fetched.columns)
        rows = _clean_rows(fetched.rows)
        # The guard asks for one row over the limit: if it came, the result is not complete.
        return Answered(columns, rows[:limit], truncated=len(rows) > limit)

    def _refused(self, refusal: _Refuse) -> Refused:
        detail = refusal.detail
        if isinstance(detail, Exception):
            detail = f"{type(detail).__name__}: {detail}"
        refused = Refused(
            refusal.status,
            refusal.message,
            error_for_log(detail, self._secrets) if detail else None,
        )
        logger.warning(
            "query refused: status=%s detail=%s",
            refused.status,
            shareable_detail(refused, self.scope),
        )
        return refused

    def _guard(self, sql: str) -> AllowedQuery:
        verdict = check(sql, self._policy)
        if isinstance(verdict, Rejected):
            status = "sql_error" if verdict.code in REJECTS_THE_MODEL_CAN_FIX else "denied"
            raise _Refuse(status, verdict.message, detail=verdict.code)

        return verdict

    async def _check_cost(self, query: AllowedQuery) -> None:
        try:
            estimate = await self._executor.estimate_bytes(query)
        except QueryRejected as rejected:
            text = str(rejected)
            raise _Refuse(
                "sql_error", error_for_model(text, self._secrets), detail=text
            ) from rejected
        except Exception as error:
            raise _Refuse("unavailable", detail=error) from error

        if estimate > self._max_bytes:
            detail = f"estimated {estimate} bytes, budget {self._max_bytes}"
            raise _Refuse("too_expensive", detail=detail)

    async def _fetch(self, query: AllowedQuery) -> Fetched:
        try:
            return await self._executor.fetch(query, self._policy.row_limit + 1)
        except QueryRejected as rejected:
            # BigQuery may evaluate the model's conditions on rows outside the brand scope,
            # so the text of a runtime error can carry their values. It stays in the log.
            raise _Refuse("runtime_error", detail=str(rejected)) from rejected
        except QueryTooExpensive as error:
            raise _Refuse("too_expensive", detail=error) from error
        except TimeoutError as error:
            raise _Refuse("timeout") from error
        except Exception as error:
            raise _Refuse("unavailable", detail=error) from error


def shareable_detail(refused: Refused, scope: AllBrands | Brands) -> str | None:
    """The error detail that may be written to the log.

    A runtime error can quote values of the rows BigQuery read, and for a person limited to
    some brands those rows may belong to other brands.
    """
    if refused.status == "runtime_error" and not isinstance(scope, AllBrands):
        return HIDDEN_DETAIL
    return refused.detail


def _clean_rows(rows: tuple[Row, ...]) -> tuple[Row, ...]:
    """Drop invisible characters and hide emails and phone numbers in every cell."""
    mask = PiiMask()
    cleaned = tuple(tuple(_clean_cell(cell, mask) for cell in row) for row in rows)
    mask.log("query result")
    return cleaned


def _clean_cell(cell: Cell, mask: PiiMask) -> Cell:
    # BigQuery returns ARRAY and STRUCT values as lists and dicts, so text can sit inside them.
    if isinstance(cell, str):
        return mask.hide(strip_invisible(cell))
    if isinstance(cell, list):
        return [_clean_cell(item, mask) for item in cast(list[object], cell)]
    if isinstance(cell, dict):
        items = cast(dict[object, object], cell).items()
        return {strip_invisible(str(key)): _clean_cell(value, mask) for key, value in items}
    return cell
