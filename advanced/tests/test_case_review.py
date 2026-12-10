"""In-process tests of the case-review MCP Apps server (``from mcp import Client``)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from advanced.case_review.server import UI_URI, build_server
from mcp import Client

pytestmark = pytest.mark.anyio

REF_A = "ev_MOCK_" + "a" * 32
REF_B = "ev_MOCK_" + "b" * 32  # cited but never consumed -> must be reported as unlinked


def _event(case_id: str, event_type: str, actor: str, **extra: object) -> dict[str, object]:
    return {"schema_version": "day24-trace-event-v1", "event_id": "evt_" + "x" * 16,
            "case_id": case_id, "event_type": event_type,
            "occurred_at": "2026-12-10T10:00:00Z", "actor": actor, **extra}


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "outputs").mkdir()
    (tmp_path / "traces").mkdir()
    output = {
        "schema_version": "day24-l3a-output-v2", "case_id": "CASE_001",
        "assessment": {"primary_issue": "duplicate_charge", "case_status": "action_required",
                       "confidence": 0.95},
        "affected_entities": {"order_ids": ["o1"], "item_ids": [], "seller_ids": [],
                              "payment_references": ["pay_1", "pay_2"], "shipment_ids": []},
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": "DUPLICATE_CAPTURE", "rank": 1}],
            "responsible_parties": [{"party_type": "payment_provider", "party_id": None}]},
        "evidence_refs": [REF_A, REF_B], "data_conflicts": [],
        "financial_resolution": {"currency": "BRL", "recommended_refund_brl": 10.5,
                                 "refund_lines": [{"reason_code": "DUP", "amount_brl": 10.5,
                                                   "entity_id": "pay_2"}]},
        "resolution_actions": ["REFUND_DUPLICATE_CAPTURE"],
    }
    (tmp_path / "outputs" / "CASE_001.json").write_text(json.dumps(output), encoding="utf-8")
    events = [
        _event("CASE_001", "case_received", "coordinator"),
        _event("CASE_001", "task_assigned", "coordinator", target="payment-agent",
               decision_code="CHECK_PAYMENTS"),
        _event("CASE_001", "tool_result_consumed", "payment-agent", tool_name="get_payments",
               evidence_refs=[REF_A]),
        _event("CASE_001", "handoff", "payment-agent", target="coordinator",
               decision_code="DUPLICATE_CAPTURE_FOUND"),
        _event("CASE_002", "case_received", "coordinator"),
        _event("CASE_001", "verification_completed", "verifier", decision_code="PASS"),
    ]
    (tmp_path / "traces" / "trace.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    (tmp_path / ".env").write_text("MCP_API_KEY=sk-team-secret_value_123456\n", encoding="utf-8")
    return tmp_path


async def test_tools_declare_ui_and_app_only_visibility(repo: Path) -> None:
    async with Client(build_server(repo)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    assert {"review_case", "flag_case", "list_cases", "list_flagged"} <= set(tools)
    assert tools["review_case"].meta["ui"]["resourceUri"] == UI_URI
    assert tools["flag_case"].meta["ui"]["visibility"] == ["app"]


async def test_ui_resource_is_self_contained_html_with_app_mime(repo: Path) -> None:
    async with Client(build_server(repo)) as client:
        result = await client.read_resource(UI_URI)
    content = result.contents[0]
    assert content.mime_type == "text/html;profile=mcp-app"
    assert content.text.lstrip().startswith("<!DOCTYPE html>")
    assert "<script src=" not in content.text and "innerHTML" not in content.text
    assert "event.source !== window.parent" in content.text


async def test_review_case_reports_unlinked_evidence_and_timeline(repo: Path) -> None:
    async with Client(build_server(repo)) as client:
        result = await client.call_tool("review_case", {"case_id": "CASE_001"})
    assert not result.is_error
    data = result.structured_content
    assert data["unlinked_evidence_refs"] == [REF_B]
    linked = {e["evidence_ref"]: e for e in data["evidence"]}
    assert linked[REF_A]["consumed_by"] == ["payment-agent (get_payments)"]
    assert linked[REF_B]["linked"] is False
    assert [t["event_type"] for t in data["timeline"]][0] == "case_received"
    assert len(data["timeline"]) == 5  # CASE_002 events are not mixed in
    assert data["refund"]["recommended_refund_brl"] == 10.5
    assert "UNLINKED_EVIDENCE" in data["review_reasons"]
    text = result.content[0].text  # meaningful text for hosts without Apps
    assert "duplicate_charge" in text and "1 without tool_result_consumed" in text
    assert "sk-team" not in json.dumps(data)


@pytest.mark.parametrize("bad", ["../secrets", "..\\secrets", "CASE_001/../../x", "", "a"])
async def test_path_traversal_case_ids_are_rejected(repo: Path, bad: str) -> None:
    async with Client(build_server(repo)) as client:
        result = await client.call_tool("review_case", {"case_id": bad})
    assert result.is_error
    assert "invalid case_id" in result.content[0].text


async def test_flag_case_is_idempotent_and_never_touches_outputs(repo: Path) -> None:
    before = (repo / "outputs" / "CASE_001.json").read_bytes()
    async with Client(build_server(repo)) as client:
        first = await client.call_tool("flag_case", {"case_id": "CASE_001",
                                                     "reason_code": "HIGH_REFUND"})
        second = await client.call_tool("flag_case", {"case_id": "CASE_001",
                                                      "reason_code": "HIGH_REFUND"})
        other = await client.call_tool("flag_case", {"case_id": "CASE_001",
                                                     "reason_code": "WRONG_PARTY"})
        bad = await client.call_tool("flag_case", {"case_id": "CASE_001",
                                                   "reason_code": "lowercase"})
        flagged = await client.call_tool("list_flagged", {})
    assert first.structured_content["created"] is True
    assert second.structured_content["created"] is False
    assert other.structured_content["created"] is True
    assert bad.is_error
    lines = (repo / "review" / "flags.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert flagged.structured_content["count"] == 2
    assert (repo / "outputs" / "CASE_001.json").read_bytes() == before


async def test_list_cases(repo: Path) -> None:
    async with Client(build_server(repo)) as client:
        result = await client.call_tool("list_cases", {})
    assert result.structured_content == {"count": 1, "case_ids": ["CASE_001"]}
