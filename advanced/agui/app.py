"""AG-UI backend: stream a real ``solve_case`` investigation to a browser over SSE.

``solve_case`` is NOT modified. It runs with two observing wrappers:

* ``ObservingGateway`` (same ``call``/``try_call`` interface as ``ResilientGateway``): every MCP
  call becomes ``TOOL_CALL_START`` -> ``TOOL_CALL_ARGS`` -> ``TOOL_CALL_END`` ->
  ``TOOL_CALL_RESULT``; the result carries only ``{evidence_ref, domain, found, ok, retries}``,
  never the customer data itself.
* ``ObservingTrace`` (same ``emit`` as ``TraceWriter``): writes the demo trace to
  ``traces/agui-trace.jsonl`` (never the graded ``traces/trace.jsonl``), turns ``task_assigned`` /
  ``handoff`` / ``verification_completed`` into ``STEP_STARTED`` / ``STEP_FINISHED`` and every
  trace event into ``STATE_DELTA add /timeline/-``.

A follow-up chat message in the same ``threadId`` is answered only from the stored output.

Run::

    day24 mock-server --fault-rate 0.05          # terminal 1
    python -m advanced.agui.app --root . --port 8780   # terminal 2, open http://127.0.0.1:8780
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Any

from ag_ui.core import (
    BaseEvent,
    RunAgentInput,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepFinishedEvent,
    StepStartedEvent,
    TextMessageContentEvent,
    TextMessageEndEvent,
    TextMessageStartEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
)
from ag_ui.encoder import EventEncoder

from student_agent.cases import CASE_ID_PATTERN
from student_agent.contracts import Contracts
from student_agent.llm_gateway import LLMGateway, build_llm_gateway_from_env
from student_agent.resilience import EvidenceSource, ResilientGateway, ToolOutcome
from student_agent.trace import TraceWriter

Solver = Callable[[dict[str, Any], Any, Any], Awaitable[dict[str, Any]]]
GatewayFactory = Callable[[], AbstractAsyncContextManager[EvidenceSource]]
_DONE = object()
_CASE_IN_TEXT = re.compile(r"\b([A-Z0-9][A-Z0-9_-]{2,63})\b")


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class ObservingGateway:
    """Wraps ``ResilientGateway`` and reports each logical MCP call to the event queue."""

    def __init__(self, inner: ResilientGateway, queue: asyncio.Queue[Any]) -> None:
        self._inner = inner
        self._queue = queue
        self.stats = inner.stats

    def __getattr__(self, name: str) -> Any:  # list_tools, forget_case, policy...
        return getattr(self._inner, name)

    async def _observe(self, tool_name: str, case_id: str, arguments: dict[str, str],
                       action: Callable[[], Awaitable[Any]]) -> Any:
        call_id = _id("call")
        await self._queue.put(ToolCallStartEvent(tool_call_id=call_id, tool_call_name=tool_name))
        await self._queue.put(ToolCallArgsEvent(
            tool_call_id=call_id, delta=json.dumps({"case_id": case_id, **arguments})))
        await self._queue.put(ToolCallEndEvent(tool_call_id=call_id))
        retries_before = self._inner.stats.retries
        summary: dict[str, Any] = {"tool": tool_name}
        try:
            result = await action()
        except Exception as exc:
            summary.update(ok=False, error=type(exc).__name__,
                           retries=self._inner.stats.retries - retries_before)
            await self._put_result(call_id, summary)
            raise
        evidence = result.evidence if isinstance(result, ToolOutcome) else result
        ok = result.ok if isinstance(result, ToolOutcome) else True
        summary.update(ok=ok, retries=self._inner.stats.retries - retries_before)
        if evidence:
            data = evidence.get("data") or {}
            summary.update(evidence_ref=evidence.get("evidence_ref"),
                           domain=evidence.get("domain"), found=data.get("found", True))
        elif isinstance(result, ToolOutcome):
            summary["error"] = str(result.error_kind)
        await self._put_result(call_id, summary)
        return result

    async def _put_result(self, call_id: str, summary: dict[str, Any]) -> None:
        await self._queue.put(ToolCallResultEvent(
            message_id=_id("toolmsg"), tool_call_id=call_id, role="tool",
            content=json.dumps(summary)))

    async def call(self, tool_name: str, *, case_id: str, **arguments: str) -> dict[str, Any]:
        return await self._observe(tool_name, case_id, arguments, lambda: self._inner.call(
            tool_name, case_id=case_id, **arguments))

    async def try_call(self, tool_name: str, *, case_id: str, **arguments: str) -> ToolOutcome:
        return await self._observe(tool_name, case_id, arguments, lambda: self._inner.try_call(
            tool_name, case_id=case_id, **arguments))


class ObservingTrace:
    """Writes the demo trace file and mirrors each event as STEP_* / STATE_DELTA."""

    def __init__(self, writer: TraceWriter, queue: asyncio.Queue[Any]) -> None:
        self._writer = writer
        self._queue = queue
        self.open_step: str | None = None
        self._steps = 0

    def emit(self, **kwargs: Any) -> dict[str, Any]:
        event = self._writer.emit(**kwargs)
        kind, actor = event["event_type"], event["actor"]
        if kind == "task_assigned":
            self.close_step()
            self._steps += 1
            self.open_step = f"{self._steps:02d}:{event.get('target')}:{event.get('decision_code')}"
            self._queue.put_nowait(StepStartedEvent(step_name=self.open_step))
        elif kind in {"handoff", "verification_completed"} and self.open_step and (
                self.open_step.split(":")[1] == actor):
            self.close_step()
        self._queue.put_nowait(StateDeltaEvent(delta=[{
            "op": "add", "path": "/timeline/-",
            "value": {k: event.get(k) for k in ("occurred_at", "event_type", "actor", "target",
                                                "decision_code", "tool_name", "evidence_refs")
                      if event.get(k) is not None}}]))
        return event

    def close_step(self) -> None:
        if self.open_step:
            self._queue.put_nowait(StepFinishedEvent(step_name=self.open_step))
            self.open_step = None


# ------------------------------------------------------------------------------------------------
# Chat: answers only from the stored output (LLM optional, always with a rule fallback).
# ------------------------------------------------------------------------------------------------
def answer_from_output(question: str, output: dict[str, Any]) -> str:
    q = question.lower()
    a = output["assessment"]
    fin = output["financial_resolution"]
    parties = output["root_cause_analysis"]["responsible_parties"]
    if re.search(r"refund|hoàn|how much|bao nhiêu|tiền|money|amount", q):
        lines = "; ".join(f"{line['reason_code']} {line['amount_brl']} BRL "
                          f"({line['entity_id']})" for line in fin["refund_lines"])
        return (f"Recommended refund for {output['case_id']}: "
                f"{fin['recommended_refund_brl']} {fin['currency']}"
                + (f" — {lines}." if lines else " (no refund line)."))
    if re.search(r"responsib|who|ai chịu|trách nhiệm|blame|fault", q):
        who = ", ".join(f"{p['party_type']}" + (f" ({p['party_id']})" if p["party_id"] else "")
                        for p in parties) or "no party (no fault found)"
        return f"Responsible: {who}."
    if re.search(r"evidence|bằng chứng|proof|ref", q):
        return (f"{len(output['evidence_refs'])} evidence refs support the conclusion: "
                + ", ".join(output["evidence_refs"]) + ".")
    if re.search(r"conflict|xung đột|source", q):
        conflicts = output["data_conflicts"]
        if not conflicts:
            return "No data conflict was found between sources."
        return "; ".join(f"{c['field']}: {' vs '.join(c['sources'])} -> {c['selected_source']} "
                         f"({c['resolution_code']})" for c in conflicts)
    causes = ", ".join(c["cause_code"] for c in output["root_cause_analysis"]["ranked_causes"])
    return (f"{output['case_id']}: {a['primary_issue']} ({a['case_status']}, confidence "
            f"{a['confidence']}). Causes: {causes}. Actions: "
            f"{', '.join(output['resolution_actions']) or 'none'}.")


def summary_text(output: dict[str, Any]) -> str:
    a, fin = output["assessment"], output["financial_resolution"]
    return (f"Investigation of {output['case_id']} finished: {a['primary_issue']} "
            f"({a['case_status']}, confidence {a['confidence']}), refund "
            f"{fin['recommended_refund_brl']} {fin['currency']}, "
            f"{len(output['evidence_refs'])} evidence refs.")


class AgentService:
    """Holds per-thread results and produces AG-UI event streams."""

    def __init__(self, root: Path, *, solver: Solver | None = None,
                 gateway_factory: GatewayFactory | None = None,
                 retry_sleep: Callable[[float], Awaitable[None]] | None = None,
                 llm: LLMGateway | None = None) -> None:
        self.root = root.resolve()
        self.contracts = Contracts(self.root / "contracts" / "schemas")
        self.trace_path = self.root / "traces" / "agui-trace.jsonl"
        self._solver = solver
        self._gateway_factory = gateway_factory
        self._retry_sleep = retry_sleep
        self._llm = llm
        self.threads: dict[str, dict[str, Any]] = {}

    # --- helpers --------------------------------------------------------------------------
    def solver(self) -> Solver:
        if self._solver is None:
            from student_agent.workflow import solve_case
            self._solver = solve_case
        return self._solver

    def gateway_factory(self) -> GatewayFactory:
        if self._gateway_factory is None:
            from student_agent.config import Settings
            from student_agent.mcp_gateway import connect_gateway
            settings = Settings.load(self.root)
            self._gateway_factory = lambda: connect_gateway(
                settings.mcp_endpoint, settings.team_api_key, self.contracts)
        return self._gateway_factory

    def load_case(self, case_id: str) -> dict[str, Any]:
        if not CASE_ID_PATTERN.fullmatch(case_id):
            raise ValueError(f"invalid case_id {case_id!r}")
        path = self.root / "inputs" / f"{case_id}.json"
        if not path.is_file():
            raise ValueError(f"unknown case {case_id}")
        return json.loads(path.read_text(encoding="utf-8"))

    def case_ids(self) -> list[str]:
        return sorted(p.stem for p in (self.root / "inputs").glob("*.json")
                      if CASE_ID_PATTERN.fullmatch(p.stem))

    @staticmethod
    def _requested_case(run: RunAgentInput) -> tuple[str | None, str]:
        props = run.forwarded_props if isinstance(run.forwarded_props, dict) else {}
        text = ""
        for message in reversed(run.messages):
            if getattr(message, "role", None) == "user" and isinstance(message.content, str):
                text = message.content
                break
        case_id = props.get("case_id") if props.get("action") != "chat" else None
        if not case_id and text and props.get("action") != "chat":
            match = _CASE_IN_TEXT.search(text)
            if match and CASE_ID_PATTERN.fullmatch(match.group(1)) and "_" in match.group(1):
                case_id = match.group(1)
        return case_id, text

    # --- streams --------------------------------------------------------------------------
    async def stream(self, run: RunAgentInput) -> AsyncIterator[BaseEvent]:
        yield RunStartedEvent(thread_id=run.thread_id, run_id=run.run_id)
        case_id, text = self._requested_case(run)
        if case_id:
            async for event in self._investigate(run, case_id):
                yield event
            return
        try:
            reply = await self._chat(run.thread_id, text)
        except Exception as exc:
            yield RunErrorEvent(message=f"chat failed: {type(exc).__name__}: {exc}")
            return
        for event in self._text(reply):
            yield event
        yield RunFinishedEvent(thread_id=run.thread_id, run_id=run.run_id)

    @staticmethod
    def _text(text: str) -> list[BaseEvent]:
        message_id = _id("msg")
        chunks = [text[i:i + 80] for i in range(0, len(text), 80)] or [""]
        return [TextMessageStartEvent(message_id=message_id, role="assistant"),
                *[TextMessageContentEvent(message_id=message_id, delta=c) for c in chunks if c],
                TextMessageEndEvent(message_id=message_id)]

    async def _chat(self, thread_id: str, question: str) -> str:
        output = self.threads.get(thread_id, {}).get("output")
        if output is None:
            return "No investigation in this thread yet: send a case id (e.g. L3A_MOCK_001) first."
        rules = answer_from_output(question, output)
        if self._llm is None:
            self._llm = build_llm_gateway_from_env()
        if not self._llm.providers:
            return rules
        result = await self._llm.complete(
            system="Answer the operator's question using ONLY the JSON case output given. "
            "If the output does not contain the answer, say so. Be brief.",
            prompt=json.dumps({"output": output, "question": question}, ensure_ascii=False),
            fallback=lambda: rules,
        )
        return str(result.parsed)

    async def _investigate(self, run: RunAgentInput, case_id: str) -> AsyncIterator[BaseEvent]:
        state: dict[str, Any] = {"case_id": case_id, "status": "running", "timeline": [],
                                 "output": None, "mcp_stats": None}
        yield StateSnapshotEvent(snapshot=state)
        queue: asyncio.Queue[Any] = asyncio.Queue()
        trace = ObservingTrace(TraceWriter(self.trace_path, self.contracts), queue)

        async def work() -> dict[str, Any]:
            case = self.load_case(case_id)
            async with self.gateway_factory()() as source:
                kwargs = {"sleep": self._retry_sleep} if self._retry_sleep else {}
                resilient = ResilientGateway(source, **kwargs)
                gateway = ObservingGateway(resilient, queue)
                trace.emit(case_id=case_id, event_type="case_received", actor="coordinator")
                try:
                    output = await self.solver()(case, gateway, trace)
                finally:
                    resilient.forget_case(case_id)
                self.contracts.validate_output(output, f"output {case_id}")
                trace.emit(case_id=case_id, event_type="case_finalized", actor="coordinator")
                return {"output": output, "stats": resilient.stats.as_dict()}

        task = asyncio.create_task(work())
        task.add_done_callback(lambda _: queue.put_nowait(_DONE))
        try:
            while True:
                item = await queue.get()
                if item is _DONE:
                    break
                yield item
            try:
                result = task.result()
            except Exception as exc:  # solver errors, incl. NotImplementedError, GatewayError
                trace.close_step()
                while not queue.empty():
                    item = queue.get_nowait()
                    if item is not _DONE:
                        yield item
                yield RunErrorEvent(message=f"investigation of {case_id} failed: "
                                    f"{type(exc).__name__}: {exc}", code=type(exc).__name__)
                return
            trace.close_step()
            while not queue.empty():
                item = queue.get_nowait()
                if item is not _DONE:
                    yield item
            output = result["output"]
            self.threads[run.thread_id] = {"case_id": case_id, "output": output}
            yield StateDeltaEvent(delta=[
                {"op": "replace", "path": "/output", "value": output},
                {"op": "replace", "path": "/mcp_stats", "value": result["stats"]},
                {"op": "replace", "path": "/status", "value": "done"},
            ])
            for event in self._text(summary_text(output)):
                yield event
            yield RunFinishedEvent(thread_id=run.thread_id, run_id=run.run_id,
                                   result={"case_id": case_id})
        finally:
            if not task.done():  # client went away: stop the investigation, no orphan work
                task.cancel()


def build_app(service: AgentService) -> Any:
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import FileResponse, JSONResponse, StreamingResponse
    from starlette.routing import Route

    encoder = EventEncoder()

    async def index(_: Request) -> FileResponse:
        return FileResponse(Path(__file__).with_name("index.html"))

    async def cases(_: Request) -> JSONResponse:
        return JSONResponse({"case_ids": service.case_ids()})

    async def agent(request: Request) -> Any:
        try:
            run = RunAgentInput.model_validate(await request.json())
        except Exception as exc:
            return JSONResponse({"error": f"invalid RunAgentInput: {exc}"}, status_code=422)

        async def body() -> AsyncIterator[str]:
            async for event in service.stream(run):
                yield encoder.encode(event)

        return StreamingResponse(body(), media_type=encoder.get_content_type(),
                                 headers={"Cache-Control": "no-cache"})

    return Starlette(routes=[Route("/", index), Route("/cases", cases),
                             Route("/agent", agent, methods=["POST"])])


def main() -> None:
    parser = argparse.ArgumentParser(description="AG-UI investigation timeline + chat")
    parser.add_argument("--root", default=".")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8780)
    args = parser.parse_args()
    import uvicorn

    app = build_app(AgentService(Path(args.root)))
    print(f"AG-UI demo: http://{args.host}:{args.port}/")
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
