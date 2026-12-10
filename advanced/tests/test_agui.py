"""AG-UI stream tests: event ordering, state reconstruction, follow-up chat, errors, retries.

The real ``solve_case`` runs against an in-memory evidence source (no network, no mock-data).
"""

from __future__ import annotations

import json
import shutil
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
from advanced.agui.app import AgentService
from ag_ui.core import RunAgentInput

pytestmark = pytest.mark.anyio

REPO = Path(__file__).resolve().parents[2]
CASE_ID = "CASE_T1"
ORDER = "o" * 32
REQUIRED_TIMELINE = {"case_received", "task_assigned", "handoff", "verification_completed",
                     "case_finalized"}

DATA: dict[str, dict[str, Any]] = {
    "get_order": {"order_id": ORDER, "customer_id": "c1", "order_status": "delivered",
                  "order_delivered_customer_date": "2018-01-10 10:00:00",
                  "order_estimated_delivery_date": "2018-01-20 00:00:00"},
    "get_order_items": {"order_id": ORDER, "found": True, "items": [
        {"item_id": ORDER + "#1", "product_id": "p1", "seller_id": "s1", "price": 40.0,
         "freight_value": 10.5, "shipping_limit_date": "2018-01-05 10:00:00"}]},
    "get_payments": {"order_id": ORDER, "found": True, "payments": [
        {"payment_reference": "pay_1", "authorization_id": "auth_1", "payment_sequential": 1,
         "payment_type": "credit_card", "payment_value": 50.5, "status": "captured"},
        {"payment_reference": "pay_2", "authorization_id": "auth_1", "payment_sequential": 2,
         "payment_type": "credit_card", "payment_value": 50.5, "status": "captured"}]},
    "get_policy": {"topic": "payments", "duplicate_capture": "refund the duplicate capture"},
}


class FakeSource:
    """Evidence source with the server's envelope; optionally fails some calls with a 503."""

    def __init__(self, fail_first: dict[str, int] | None = None) -> None:
        self.fail_first = dict(fail_first or {})
        self.calls: list[str] = []

    async def list_tools(self) -> list[str]:
        return sorted(DATA)

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        self.calls.append(tool_name)
        assert case_id == CASE_ID
        if self.fail_first.get(tool_name, 0) > 0:
            self.fail_first[tool_name] -= 1
            raise RuntimeError(f"MCP tool {tool_name} failed: 503 service unavailable, try again")
        return {"schema_version": "day24-mcp-evidence-v1",
                "evidence_ref": f"ev_TEST_{tool_name}_{len(self.calls):04d}_abcdefghij",
                "result_hash": "sha256:" + "0" * 64, "domain": tool_name[4:],
                "data": DATA[tool_name]}


def make_service(tmp_path: Path, source: FakeSource, solver: Any = None) -> AgentService:
    shutil.copytree(REPO / "contracts", tmp_path / "contracts")
    (tmp_path / "inputs").mkdir()
    (tmp_path / "inputs" / f"{CASE_ID}.json").write_text(json.dumps({
        "case_id": CASE_ID, "channel": "chat", "received_at": "2018-01-12T10:00:00Z",
        "customer_id": "c1", "referenced_order_ids": [ORDER],
        "customer_message": f"I see the same charge twice for order {ORDER}."}), encoding="utf-8")

    @asynccontextmanager
    async def factory() -> AsyncIterator[FakeSource]:
        yield source

    async def no_sleep(_: float) -> None:
        return None

    return AgentService(tmp_path, solver=solver, gateway_factory=factory, retry_sleep=no_sleep)


def run_input(thread: str, text: str, props: dict[str, Any] | None = None) -> RunAgentInput:
    return RunAgentInput.model_validate({
        "threadId": thread, "runId": f"run_{text[:5]}", "state": {}, "tools": [],
        "context": [], "forwardedProps": props or {},
        "messages": [{"id": "m1", "role": "user", "content": text}]})


async def collect(service: AgentService, run: RunAgentInput) -> list[dict[str, Any]]:
    return [json.loads(event.model_dump_json(by_alias=True, exclude_none=True))
            async for event in service.stream(run)]


def apply_patch(doc: Any, ops: list[dict[str, Any]]) -> Any:
    doc = json.loads(json.dumps(doc))
    for op in ops:
        *parents, last = op["path"].split("/")[1:]
        target = doc
        for part in parents:
            target = target[int(part)] if isinstance(target, list) else target[part]
        if op["op"] in {"add", "replace"}:
            if isinstance(target, list):
                if last == "-":
                    target.append(op["value"])
                else:
                    target[int(last)] = op["value"]
            else:
                target[last] = op["value"]
        else:
            raise AssertionError(op)
    return doc


def assert_ordering(events: list[dict[str, Any]]) -> None:
    types = [e["type"] for e in events]
    assert types[0] == "RUN_STARTED"
    assert types[-1] in {"RUN_FINISHED", "RUN_ERROR"}
    assert types.count("RUN_FINISHED") + types.count("RUN_ERROR") == 1
    # text messages: START -> CONTENT+ -> END with one messageId
    open_msg = None
    contents = 0
    for e in events:
        if e["type"] == "TEXT_MESSAGE_START":
            assert open_msg is None
            open_msg, contents = e["messageId"], 0
        elif e["type"] == "TEXT_MESSAGE_CONTENT":
            assert e["messageId"] == open_msg
            contents += 1
        elif e["type"] == "TEXT_MESSAGE_END":
            assert e["messageId"] == open_msg and contents >= 1
            open_msg = None
    assert open_msg is None
    # every toolCallId: START, ARGS, END, RESULT in that order
    seq: dict[str, list[str]] = {}
    for e in events:
        if e["type"].startswith("TOOL_CALL_"):
            seq.setdefault(e["toolCallId"], []).append(e["type"])
    for kinds in seq.values():
        assert kinds == ["TOOL_CALL_START", "TOOL_CALL_ARGS", "TOOL_CALL_END",
                         "TOOL_CALL_RESULT"]
    # steps: matched by stepName, never overlapping
    open_step = None
    for e in events:
        if e["type"] == "STEP_STARTED":
            assert open_step is None
            open_step = e["stepName"]
        elif e["type"] == "STEP_FINISHED":
            assert e["stepName"] == open_step
            open_step = None
    assert open_step is None


async def test_investigation_stream_respects_ordering_rules(tmp_path: Path) -> None:
    service = make_service(tmp_path, FakeSource())
    events = await collect(service, run_input("t1", "Investigate CASE_T1",
                                              {"action": "investigate", "case_id": CASE_ID}))
    assert_ordering(events)
    types = [e["type"] for e in events]
    assert types[-1] == "RUN_FINISHED"
    assert "TOOL_CALL_START" in types and "STEP_STARTED" in types
    results = [json.loads(e["content"]) for e in events if e["type"] == "TOOL_CALL_RESULT"]
    assert all(set(r) <= {"tool", "ok", "retries", "evidence_ref", "domain", "found", "error"}
               for r in results)  # summary only, never the raw data
    assert (tmp_path / "traces" / "agui-trace.jsonl").is_file()
    assert not (tmp_path / "traces" / "trace.jsonl").exists()


async def test_snapshot_plus_deltas_rebuild_final_state(tmp_path: Path) -> None:
    service = make_service(tmp_path, FakeSource())
    events = await collect(service, run_input("t2", "please look at CASE_T1"))
    state: Any = None
    for e in events:
        if e["type"] == "STATE_SNAPSHOT":
            state = e["snapshot"]
        elif e["type"] == "STATE_DELTA":
            state = apply_patch(state, e["delta"])
    assert state["status"] == "done"
    assert state["output"]["case_id"] == CASE_ID
    assert state["output"]["assessment"]["primary_issue"] == "duplicate_charge"
    assert {t["event_type"] for t in state["timeline"]} >= REQUIRED_TIMELINE


async def test_follow_up_question_answered_from_output(tmp_path: Path) -> None:
    service = make_service(tmp_path, FakeSource())
    await collect(service, run_input("t3", "Investigate", {"case_id": CASE_ID}))
    events = await collect(service, run_input("t3", "Hoàn bao nhiêu?", {"action": "chat"}))
    assert_ordering(events)
    text = "".join(e["delta"] for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert "50.5" in text and "pay_2" in text
    who = await collect(service, run_input("t3", "Ai chịu trách nhiệm?", {"action": "chat"}))
    assert "payment_provider" in "".join(e.get("delta", "") for e in who)
    other = await collect(service, run_input("other-thread", "Hoàn bao nhiêu?"))
    assert "No investigation in this thread" in "".join(e.get("delta", "") for e in other)


async def test_solver_error_ends_stream_with_run_error(tmp_path: Path) -> None:
    async def broken(case: Any, gateway: Any, trace: Any) -> dict[str, Any]:
        trace.emit(case_id=case["case_id"], event_type="task_assigned", actor="coordinator",
                   target="order-agent", decision_code="LOOKUP_ORDER")
        await gateway.try_call("get_order", case_id=case["case_id"], order_id=ORDER)
        raise NotImplementedError("Implement the L3A multi-agent workflow in solve_case()")

    service = make_service(tmp_path, FakeSource(), solver=broken)
    events = await collect(service, run_input("t4", "Investigate", {"case_id": CASE_ID}))
    assert_ordering(events)
    assert events[-1]["type"] == "RUN_ERROR"
    assert "NotImplementedError" in events[-1]["message"]
    assert "RUN_FINISHED" not in [e["type"] for e in events]


async def test_retried_tool_call_is_visible_and_run_completes(tmp_path: Path) -> None:
    source = FakeSource(fail_first={"get_payments": 2})
    service = make_service(tmp_path, source)
    events = await collect(service, run_input("t5", "Investigate", {"case_id": CASE_ID}))
    assert_ordering(events)
    assert events[-1]["type"] == "RUN_FINISHED"
    payments = [json.loads(e["content"]) for e in events if e["type"] == "TOOL_CALL_RESULT"
                and json.loads(e["content"])["tool"] == "get_payments"]
    assert payments[0]["retries"] == 2 and payments[0]["ok"] is True
    assert source.calls.count("get_payments") == 3
