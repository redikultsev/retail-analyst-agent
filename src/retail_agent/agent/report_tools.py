import json
import logging
from dataclasses import asdict, dataclass

from langchain.tools import tool
from langchain_core.tools import BaseTool
from langgraph.types import interrupt

from retail_agent.domain.pii import PiiMask
from retail_agent.domain.report import Report, ReportLibrary, ReportSummary, ReportsUnavailable

logger = logging.getLogger(__name__)

SAVE_REPORT = "save_report"
DELETE_REPORTS = "delete_reports"


@dataclass(frozen=True)
class ReportLimits:
    max_title_chars: int
    max_body_chars: int
    max_listed: int


def report_tools(
    reports: ReportLibrary, owner: str, conversation_id: str, limits: ReportLimits
) -> list[BaseTool]:
    def find(
        mentioning: str | None, this_conversation: bool, ids: list[int] | None = None
    ) -> list[Report]:
        in_conversation = conversation_id if this_conversation else None
        return reports.find(owner, mentioning=mentioning, conversation_id=in_conversation, ids=ids)

    @tool(SAVE_REPORT)
    def save_report(title: str, body: str) -> str:
        """Save a report to the library of the person you are talking to.

        The body is Markdown. Call this only when the person asks to save or create a report.
        """
        if len(title) > limits.max_title_chars or len(body) > limits.max_body_chars:
            allowed = (
                f"{limits.max_title_chars} characters for the title, "
                f"{limits.max_body_chars} for the body"
            )
            return _json({"status": "too_long", "message": f"Shorten the report: {allowed}."})

        mask = PiiMask()
        saved = reports.add(owner, conversation_id, mask.hide(title), mask.hide(body))
        mask.log("report")

        return _json({"saved": {"id": saved.id, "title": saved.title}})

    @tool
    def find_reports(mentioning: str | None = None, this_conversation: bool = False) -> str:
        """List the saved reports of the person you are talking to.

        mentioning keeps the reports whose title or text contains that text.
        this_conversation keeps the reports saved in the current conversation.
        Without arguments it lists every saved report. Long lists are cut; total counts all.
        """
        found = find(mentioning, this_conversation)
        listed = [asdict(_summary(report)) for report in found[: limits.max_listed]]
        return _json({"reports": listed, "total": len(found)})

    @tool(DELETE_REPORTS)
    def delete_reports(
        ids: list[int] | None = None,
        mentioning: str | None = None,
        this_conversation: bool = False,
        all_reports: bool = False,
    ) -> str:
        """Delete saved reports of the person you are talking to, after the person agrees.

        Say which reports with the same filters as find_reports (mentioning, this_conversation),
        with ids from find_reports, or with all_reports=True. The filters work on every report,
        so there is no need to list the ids first. The person sees the reports and decides.
        """
        if not (ids or mentioning or this_conversation or all_reports):
            return _json({"status": "no_selection", "message": "Say which reports to delete."})

        found = find(mentioning, this_conversation, ids)
        if not found:
            return _json({"status": "not_found", "message": "No such reports."})

        approved: list[int] = interrupt([asdict(_summary(report)) for report in found])

        # Only reports that were shown to the person and still exist can be deleted.
        to_delete = sorted(set(approved) & {report.id for report in found})
        deleted = reports.delete(owner, to_delete) if to_delete else 0
        logger.warning(
            "deletion request settled: owner=%s found=%s approved=%s deleted=%s",
            owner,
            [report.id for report in found],
            to_delete,
            deleted,
        )

        if not approved:
            return _json({"status": "cancelled_by_person"})
        return _json({"status": "deleted", "deleted": deleted})

    return [save_report, find_reports, delete_reports]


def unavailable_reports(error: Exception, request: object) -> str | None:
    """Turn a broken report library into a result the model can explain, not a failed turn."""
    if not isinstance(error, ReportsUnavailable):
        return None

    logger.exception("the report library failed", exc_info=error)
    return _json(
        {
            "status": "unavailable",
            "message": "Saved reports cannot be reached right now. "
            "Tell the person and do not retry.",
        }
    )


def _summary(report: Report) -> ReportSummary:
    return ReportSummary(report.id, report.title, report.created_at.date().isoformat())


def _json(result: dict[str, object]) -> str:
    return json.dumps(result, ensure_ascii=False)
