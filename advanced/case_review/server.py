"""MCP server ``case-review``: a human reviews agent results before refunds go out (MCP Apps).

* reads ONLY ``outputs/<case_id>.json`` and ``traces/trace.jsonl`` (never the Evidence Gateway,
  never creates or edits ``ev_...`` refs, never writes to ``outputs/``);
* ``review_case``  -> UI ``ui://case-review/review.html`` + ``structuredContent`` + text fallback;
* ``flag_case``    -> app-only (``_meta.ui.visibility = ["app"]``), idempotent, appends to
  ``review/flags.jsonl``;
* ``list_cases`` / ``list_flagged`` for the model.

Run (Streamable HTTP, for an MCP Apps host such as ext-apps ``examples/basic-host``)::

    python -m advanced.case_review.server --root . --port 8765
"""

from __future__ import annotations

import argparse
import json
import os
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp.server.apps import Apps
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, TextContent

from student_agent.cases import CASE_ID_PATTERN

UI_URI = "ui://case-review/review.html"
REASON_CODE_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]{2,79}$")
HTML_PATH = Path(__file__).with_name("review.html")
# Human review is recommended above these thresholds (discussion question 2).
REVIEW_CONFIDENCE_BELOW = 0.8
REVIEW_REFUND_ABOVE_BRL = 200.0


class CaseStore:
    """Read-only view over one repo's ``outputs/`` and ``traces/`` plus the review flag log."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.outputs = self.root / "outputs"
        self.trace_path = self.root / "traces" / "trace.jsonl"
        self.flags_path = self.root / "review" / "flags.jsonl"
        self._lock = threading.Lock()

    # --- validation ------------------------------------------------------------------------
    @staticmethod
    def check_case_id(case_id: Any) -> str:
        if not isinstance(case_id, str) or not CASE_ID_PATTERN.fullmatch(case_id):
            raise ToolError(f"invalid case_id {case_id!r}: must match {CASE_ID_PATTERN.pattern}")
        return case_id

    @staticmethod
    def check_reason_code(reason_code: Any) -> str:
        if not isinstance(reason_code, str) or not REASON_CODE_PATTERN.fullmatch(reason_code):
            raise ToolError(
                f"invalid reason_code {reason_code!r}: must match {REASON_CODE_PATTERN.pattern}")
        return reason_code

    # --- reads -------------------------------------------------------------------------------
    def case_ids(self) -> list[str]:
        if not self.outputs.is_dir():
            return []
        return sorted(p.stem for p in self.outputs.glob("*.json")
                      if CASE_ID_PATTERN.fullmatch(p.stem))

    def output(self, case_id: str) -> dict[str, Any]:
        path = (self.outputs / f"{self.check_case_id(case_id)}.json").resolve()
        if path.parent != self.outputs.resolve() or not path.is_file():
            raise ToolError(f"no output for case {case_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    def trace(self, case_id: str) -> list[dict[str, Any]]:
        if not self.trace_path.is_file():
            return []
        events = []
        with self.trace_path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                event = json.loads(line)
                if event.get("case_id") == case_id:
                    events.append(event)
        return events

    def flags(self) -> list[dict[str, Any]]:
        if not self.flags_path.is_file():
            return []
        return [json.loads(line) for line in self.flags_path.read_text(encoding="utf-8")
                .splitlines() if line.strip()]

    # --- the one write: review/flags.jsonl -----------------------------------------------------
    def flag(self, case_id: str, reason_code: str) -> tuple[dict[str, Any], bool]:
        case_id, reason_code = self.check_case_id(case_id), self.check_reason_code(reason_code)
        self.output(case_id)  # only existing cases can be flagged
        with self._lock:
            for existing in self.flags():
                if existing["case_id"] == case_id and existing["reason_code"] == reason_code:
                    return existing, False  # idempotent: same (case_id, reason_code) -> one line
            record = {"case_id": case_id, "reason_code": reason_code,
                      "flagged_at": datetime.now(UTC).isoformat().replace("+00:00", "Z")}
            self.flags_path.parent.mkdir(parents=True, exist_ok=True)
            with self.flags_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
            return record, True

    # --- review model ----------------------------------------------------------------------------
    def review(self, case_id: str) -> dict[str, Any]:
        case_id = self.check_case_id(case_id)
        output = self.output(case_id)
        events = self.trace(case_id)
        consumers: dict[str, list[str]] = {}
        for event in events:
            if event.get("event_type") == "tool_result_consumed":
                for ref in event.get("evidence_refs") or []:
                    consumers.setdefault(ref, []).append(
                        f"{event.get('actor')} ({event.get('tool_name') or '?'})")
        evidence = [{"evidence_ref": ref, "consumed_by": consumers.get(ref, []),
                     "linked": ref in consumers}
                    for ref in output.get("evidence_refs", [])]
        timeline = [{"occurred_at": e.get("occurred_at"), "actor": e.get("actor"),
                     "event_type": e.get("event_type"), "target": e.get("target"),
                     "decision_code": e.get("decision_code"), "tool_name": e.get("tool_name")}
                    for e in events]
        assessment = output.get("assessment", {})
        fin = output.get("financial_resolution", {})
        reasons = []
        if assessment.get("confidence", 0) < REVIEW_CONFIDENCE_BELOW:
            reasons.append("LOW_CONFIDENCE")
        if fin.get("recommended_refund_brl", 0) > REVIEW_REFUND_ABOVE_BRL:
            reasons.append("HIGH_REFUND")
        if output.get("data_conflicts"):
            reasons.append("DATA_CONFLICT")
        unlinked = [e["evidence_ref"] for e in evidence if not e["linked"]]
        if unlinked:
            reasons.append("UNLINKED_EVIDENCE")
        return {
            "case_id": case_id,
            "assessment": assessment,
            "refund": {"currency": fin.get("currency", "BRL"),
                       "recommended_refund_brl": fin.get("recommended_refund_brl", 0),
                       "refund_lines": fin.get("refund_lines", [])},
            "responsible_parties": output.get("root_cause_analysis", {})
            .get("responsible_parties", []),
            "ranked_causes": output.get("root_cause_analysis", {}).get("ranked_causes", []),
            "data_conflicts": output.get("data_conflicts", []),
            "resolution_actions": output.get("resolution_actions", []),
            "timeline": timeline,
            "evidence": evidence,
            "unlinked_evidence_refs": unlinked,
            "review_recommended": bool(reasons),
            "review_reasons": reasons,
            "flags": [f for f in self.flags() if f["case_id"] == case_id],
        }


def review_text(review: dict[str, Any]) -> str:
    """Meaningful text for hosts that do not render MCP Apps."""
    a, refund = review["assessment"], review["refund"]
    parties = ", ".join(f"{p['party_type']}:{p['party_id'] or '-'}"
                        for p in review["responsible_parties"]) or "none"
    lines = [
        f"Case {review['case_id']}: {a.get('primary_issue')} / {a.get('case_status')} "
        f"(confidence {a.get('confidence')})",
        f"Refund: {refund['recommended_refund_brl']} {refund['currency']} in "
        f"{len(refund['refund_lines'])} line(s); responsible: {parties}",
        f"Evidence: {len(review['evidence'])} ref(s), "
        f"{len(review['unlinked_evidence_refs'])} without tool_result_consumed",
        f"Trace: {len(review['timeline'])} event(s); data conflicts: "
        f"{len(review['data_conflicts'])}",
        "Human review recommended: " + (", ".join(review["review_reasons"]) or "no"),
    ]
    return "\n".join(lines)


def build_server(root: Path | str | None = None) -> MCPServer:
    store = CaseStore(Path(root or os.getenv("CASE_REVIEW_ROOT") or Path.cwd()))
    apps = Apps()

    @apps.tool(resource_uri=UI_URI, name="review_case",
               description="Review one investigated case: conclusion, refund, trace timeline "
               "and which agent consumed each evidence_ref. Read-only.")
    def review_case(case_id: str) -> CallToolResult:
        review = store.review(case_id)
        return CallToolResult(content=[TextContent(type="text", text=review_text(review))],
                              structured_content=review)

    @apps.tool(resource_uri=UI_URI, visibility=["app"], name="flag_case",
               description="Mark a case for manual review (UI only). Idempotent per "
               "(case_id, reason_code). Writes review/flags.jsonl, never outputs/.")
    def flag_case(case_id: str, reason_code: str) -> CallToolResult:
        record, created = store.flag(case_id, reason_code)
        status = "flagged" if created else "already flagged"
        return CallToolResult(
            content=[TextContent(type="text",
                                 text=f"{record['case_id']} {status}: {record['reason_code']}")],
            structured_content={"flag": record, "created": created})

    apps.add_html_resource(UI_URI, HTML_PATH.read_text(encoding="utf-8"),
                           name="case-review", title="Case review",
                           description="Operator review screen for one case")

    server = MCPServer("case-review", instructions="Read-only review of day24 agent outputs. "
                       "Use list_cases, then review_case(case_id).", extensions=[apps])

    @server.tool(name="list_cases", description="Case ids that have an output to review.")
    def list_cases() -> dict[str, Any]:
        ids = store.case_ids()
        return {"count": len(ids), "case_ids": ids}

    @server.tool(name="list_flagged", description="Cases an operator flagged for review.")
    def list_flagged() -> dict[str, Any]:
        flags = store.flags()
        return {"count": len(flags), "flags": flags}

    return server


def main() -> None:
    parser = argparse.ArgumentParser(description="case-review MCP Apps server")
    parser.add_argument("--root", default=".", help="repo root holding outputs/ and traces/")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    import uvicorn
    from starlette.middleware.cors import CORSMiddleware

    app = build_server(args.root).streamable_http_app(host=args.host)
    app = CORSMiddleware(app, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
                         expose_headers=["mcp-session-id"])
    print(f"case-review MCP server: http://{args.host}:{args.port}/mcp  (root={args.root})")
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
