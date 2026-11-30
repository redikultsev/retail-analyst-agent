# The Google client is only partly typed.
# pyright: reportUnknownMemberType=false, reportUnknownArgumentType=false
# pyright: reportUnknownVariableType=false
import asyncio
from collections.abc import Generator
from contextlib import contextmanager
from functools import cached_property

from google.api_core import exceptions as api
from google.cloud import bigquery
from google.cloud.bigquery.retry import DEFAULT_JOB_RETRY, DEFAULT_RETRY

from retail_agent.query.query_executor import Fetched, QueryRejected, QueryTooExpensive
from retail_agent.query.sql_guard import AllowedQuery

SERVER_STOP_MARGIN_S = 5.0


class BigQueryExecutor:
    def __init__(
        self,
        project: str,
        *,
        allowed_tables: frozenset[str],
        max_bytes_billed: int,
        timeout_s: float,
    ) -> None:
        self._project = project
        self._allowed_tables = allowed_tables
        self._max_bytes_billed = max_bytes_billed
        self._timeout_s = timeout_s
        # Without this limit the client keeps retrying a lost connection for ten minutes.
        self._retry = DEFAULT_RETRY.with_timeout(timeout_s)
        # A SELECT is safe to run again, so a job that failed on a passing backend error or
        # rate limit is restarted, within the same time limit.
        self._job_retry = DEFAULT_JOB_RETRY.with_timeout(timeout_s)

    async def estimate_bytes(self, query: AllowedQuery) -> int:
        return await asyncio.to_thread(self._estimate_bytes, query.sql)

    async def fetch(self, query: AllowedQuery, max_rows: int) -> Fetched:
        return await asyncio.to_thread(self._fetch, query.sql, max_rows)

    @cached_property
    def _client(self) -> bigquery.Client:
        return bigquery.Client(project=self._project)

    def _estimate_bytes(self, sql: str) -> int:
        with _bigquery_errors_as_query_errors():
            job = self._client.query(
                sql,
                job_config=bigquery.QueryJobConfig(dry_run=True),
                timeout=self._timeout_s,
                retry=self._retry,
                job_retry=None,
            )

        # Second checks that do not depend on our own SQL parser: BigQuery says what the query
        # is and which tables it reads.
        if job.statement_type != "SELECT":
            raise QueryRejected("Only SELECT statements can run.")
        if not {str(table) for table in job.referenced_tables} <= self._allowed_tables:
            raise QueryRejected("The query reads a table that is not available.")
        if job.total_bytes_processed is None:
            raise RuntimeError("BigQuery returned no estimate for the dry run")

        return job.total_bytes_processed

    def _fetch(self, sql: str, max_rows: int) -> Fetched:
        config = bigquery.QueryJobConfig(
            maximum_bytes_billed=self._max_bytes_billed,
            # The server stops the query after we stop waiting, so a slow query ends as our timeout.
            job_timeout_ms=int((self._timeout_s + SERVER_STOP_MARGIN_S) * 1000),
        )

        with _bigquery_errors_as_query_errors():
            rows = self._client.query_and_wait(
                sql,
                job_config=config,
                max_results=max_rows,
                wait_timeout=self._timeout_s,
                api_timeout=self._timeout_s,
                retry=self._retry,
                job_retry=self._job_retry,
            )

            return Fetched(
                columns=tuple(field.name for field in rows.schema),
                rows=tuple(tuple(row.values()) for row in rows),
            )


@contextmanager
def _bigquery_errors_as_query_errors() -> Generator[None]:
    """BigQuery reports the query's own faults and other failures alike, as a 400 error.

    `reason` tells them apart: an invalid query or the billed-bytes cap becomes our own
    exception, and anything else stays as it is.
    """
    try:
        yield
    except api.BadRequest as error:
        first = error.errors[0] if error.errors else None
        # Other Google errors can carry details of another shape than a dict.
        cause: dict[str, str] = first if isinstance(first, dict) else {}
        if cause.get("reason") == "bytesBilledLimitExceeded":
            raise QueryTooExpensive(str(error)) from error
        if cause.get("reason") == "invalidQuery":
            raise QueryRejected(cause.get("message") or str(error)) from error
        raise
