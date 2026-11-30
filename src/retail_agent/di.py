import logging
from collections.abc import Sequence
from datetime import date
from pathlib import Path
from uuid import uuid4

from langchain_core.callbacks import BaseCallbackHandler
from langchain_google_genai import ChatGoogleGenerativeAI
from langfuse import Langfuse
from rich.console import Console

from retail_agent.adapters.bigquery_executor import BigQueryExecutor
from retail_agent.adapters.langfuse_tracing import (
    CleanCallbackHandler,
    LangfuseTracer,
    NoTracer,
    span_masker,
    start_local_langfuse,
)
from retail_agent.adapters.profile_repository import ProfileRepository
from retail_agent.adapters.report_repository import ReportRepository
from retail_agent.agent.langchain_agent import LangChainAgent
from retail_agent.agent.prompt import system_prompt
from retail_agent.agent.report_tools import DELETE_REPORTS, SAVE_REPORT, ReportLimits, report_tools
from retail_agent.agent.sql_tool import RUN_SQL, sql_tool
from retail_agent.app.chat import Chat
from retail_agent.app.terminal import RichTerminal
from retail_agent.config import Settings
from retail_agent.domain.policy import Policy
from retail_agent.domain.profile import Profile
from retail_agent.domain.report import ReportLibrary
from retail_agent.domain.schema import DATASET_TABLES
from retail_agent.query.warehouse import Warehouse

logger = logging.getLogger(__name__)

APP_DATABASE = "retail_agent.db"
LOCAL_LANGFUSE_DATABASE = "langfuse.db"


def build_profile_repository(settings: Settings) -> ProfileRepository:
    return ProfileRepository(_app_database(settings))


def build_console() -> Console:
    return Console()


def build_chat(settings: Settings, profile: Profile, warehouse: Warehouse) -> Chat:
    conversation_id = str(uuid4())
    reports = ReportRepository(_app_database(settings))
    # The tracer comes last: it may start a local process, and nothing after it may fail.
    tracer = build_tracer(settings, profile.key, conversation_id)
    agent = build_agent(settings, profile, warehouse, reports, conversation_id, tracer.callbacks())
    return Chat(
        agent,
        RichTerminal(build_console()),
        profile,
        tracer,
        deletion_max_shown=settings.deletion_max_shown,
    )


def build_agent(
    settings: Settings,
    profile: Profile,
    warehouse: Warehouse,
    reports: ReportLibrary,
    conversation_id: str,
    callbacks: Sequence[BaseCallbackHandler],
) -> LangChainAgent:
    return LangChainAgent(
        _build_model(settings, settings.gemini_model),
        _build_model(settings, settings.gemini_fallback_model),
        [
            sql_tool(warehouse),
            *report_tools(reports, profile.key, conversation_id, _report_limits(settings)),
        ],
        system_prompt(profile, date.today()),
        max_model_calls=settings.agent_max_model_calls,
        max_tool_calls={
            RUN_SQL: settings.agent_max_queries,
            SAVE_REPORT: settings.agent_max_saved_reports,
            # One question to the person per turn: two deletion requests would ask twice.
            DELETE_REPORTS: 1,
        },
        timeout_s=settings.agent_timeout_s,
        callbacks=callbacks,
    )


def build_tracer(settings: Settings, user: str, conversation_id: str) -> LangfuseTracer | NoTracer:
    """With Langfuse keys traces go to that Langfuse, without them to a local one on SQLite."""
    local = None
    try:
        if settings.langfuse_keys:
            keys, host = settings.langfuse_keys, settings.langfuse_base_url
        else:
            local = start_local_langfuse(local_langfuse_database(settings))
            # The local server takes any keys; these are the ones langfuse-lite hands out.
            keys = local.env["LANGFUSE_PUBLIC_KEY"], local.env["LANGFUSE_SECRET_KEY"]
            host = local.url

        public_key, secret_key = keys
        client = Langfuse(
            public_key=public_key,
            secret_key=secret_key,
            base_url=host,
            mask_otel_spans=span_masker(settings.secrets),
        )
        handler = CleanCallbackHandler(public_key, settings.secrets)
    except Exception:
        logger.exception("tracing could not be set up")
        if local:
            local.stop()
        return NoTracer()

    return LangfuseTracer(client, handler, user, conversation_id, local)


def local_langfuse_database(settings: Settings) -> Path:
    return settings.data_dir / LOCAL_LANGFUSE_DATABASE


def build_warehouse(settings: Settings, profile: Profile) -> Warehouse:
    executor = BigQueryExecutor(
        settings.google_cloud_project,
        allowed_tables=DATASET_TABLES,
        max_bytes_billed=settings.query_max_bytes,
        timeout_s=settings.query_timeout_s,
    )
    return Warehouse(
        executor,
        Policy(scope=profile.scope, row_limit=settings.result_max_rows),
        max_bytes=settings.query_max_bytes,
        max_result_chars=settings.result_max_chars,
        secrets=settings.secrets,
    )


def _app_database(settings: Settings) -> Path:
    return settings.data_dir / APP_DATABASE


def _build_model(settings: Settings, name: str) -> ChatGoogleGenerativeAI:
    return ChatGoogleGenerativeAI(
        model=name,
        api_key=settings.google_api_key,
        streaming=True,
        retries=settings.model_attempts,
        # Two limits from one value: Gemini ends the whole answer at this deadline, and the
        # client waits for each streamed chunk, the first one after the thinking, no longer.
        request_timeout=settings.model_timeout_s,
        max_tokens=settings.model_max_output_tokens,
    )


def _report_limits(settings: Settings) -> ReportLimits:
    return ReportLimits(
        max_title_chars=settings.report_max_title_chars,
        max_body_chars=settings.report_max_body_chars,
        max_listed=settings.report_max_listed,
    )
