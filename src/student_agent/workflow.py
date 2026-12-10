"""L3A multi-agent workflow: coordinator -> specialist agents -> verifier.

Every fact used for a conclusion comes from MCP evidence obtained through ``gateway``; the
customer's message is only used to decide *which* specialists to ask. Business rules (refund
amounts, responsibility) follow the ``get_policy`` texts:

* refund        : canceled/unavailable after payment -> refund the full captured amount
* late_delivery : late when delivery *calendar day* > estimated day; refund total freight;
                  seller if handed to carrier after the latest shipping_limit_date, else carrier
* refund_sla    : pending within 15 days -> no new refund; failed -> re-issue the full amount
* payments      : split valid when sum == items + freight; duplicate capture (same
                  authorization_id and amount) -> refund the duplicate; overcharge -> difference
* data_sources  : carrier tracking (shipment) is authoritative over the order record
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from . import OUTPUT_SCHEMA_VERSION
from .llm_gateway import LLMGateway, build_llm_gateway_from_env, json_object_validator
from .resilience import ResilientGateway
from .trace import TraceWriter

COORDINATOR = "coordinator"
ORDER_AGENT = "order-agent"
PAYMENT_AGENT = "payment-agent"
SHIPMENT_AGENT = "shipment-agent"
REFUND_AGENT = "refund-agent"
POLICY_AGENT = "policy-agent"
VERIFIER = "verifier"

# Tools each specialist is allowed to call (least privilege, checked at call time).
TOOL_PERMISSIONS: dict[str, frozenset[str]] = {
    ORDER_AGENT: frozenset({"get_order", "get_order_items"}),
    PAYMENT_AGENT: frozenset({"get_payments"}),
    SHIPMENT_AGENT: frozenset({"get_shipment"}),
    REFUND_AGENT: frozenset({"get_refunds"}),
    POLICY_AGENT: frozenset({"get_policy"}),
}

CONFIDENCE_CERTAIN = 0.95
CONFIDENCE_CONTRADICTED = 0.9
CONFIDENCE_DEGRADED = 0.3
MONEY_TOLERANCE = 0.01

# Claim categories read from the customer's message (a hint, never a fact).
CLAIM_CANCELED = "canceled_charged"
CLAIM_UNAVAILABLE = "unavailable_charged"
CLAIM_REFUND = "refund_missing"
CLAIM_MULTI_CHARGE = "multiple_charges"
CLAIM_OVERCHARGE = "overcharge"
CLAIM_LATE = "late_delivery"
CLAIM_NOT_RECEIVED = "not_received"
CLAIM_PAYMENT = "payment_problem"
CLAIM_UNKNOWN = "unknown"
CLAIMS = (CLAIM_CANCELED, CLAIM_UNAVAILABLE, CLAIM_REFUND, CLAIM_MULTI_CHARGE, CLAIM_OVERCHARGE,
          CLAIM_LATE, CLAIM_NOT_RECEIVED, CLAIM_PAYMENT, CLAIM_UNKNOWN)

# Ordered keyword rules: the first matching rule wins.
_CLAIM_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (CLAIM_REFUND, re.compile(r"refund for canceled|haven'?t received my refund|"
                              r"where is the refund", re.I)),
    (CLAIM_UNAVAILABLE, re.compile(r"out of stock|unavailable", re.I)),
    (CLAIM_CANCELED, re.compile(r"cancel", re.I)),
    (CLAIM_MULTI_CHARGE, re.compile(r"twice|double charge|more than one charge|same charge|"
                                    r"several payments|duplicate", re.I)),
    (CLAIM_OVERCHARGE, re.compile(r"more than the price|does not match|overcharg", re.I)),
    (CLAIM_LATE, re.compile(r"late|after the promised date|delay", re.I)),
    (CLAIM_NOT_RECEIVED, re.compile(r"never received|not received|didn'?t receive", re.I)),
    (CLAIM_PAYMENT, re.compile(r"payment|charged|paid", re.I)),
)

PAYMENT_CLAIMS = {CLAIM_MULTI_CHARGE, CLAIM_OVERCHARGE, CLAIM_PAYMENT}
DELIVERY_CLAIMS = {CLAIM_LATE, CLAIM_NOT_RECEIVED}

_llm: LLMGateway | None = None


def classify_claim_by_rules(message: str) -> str:
    for claim, pattern in _CLAIM_RULES:
        if pattern.search(message):
            return claim
    return CLAIM_UNKNOWN


async def read_claim(case: dict[str, Any]) -> tuple[str, str]:
    """Coordinator reads the complaint. LLM only if configured, always with a rule fallback."""
    global _llm
    message = str(case.get("customer_message", ""))
    rules = classify_claim_by_rules(message)
    if _llm is None:
        _llm = build_llm_gateway_from_env()
    if not _llm.providers:  # rules-only configuration (default): no network call
        return rules, "rules"

    def validate(text: str) -> dict[str, Any]:
        value = json_object_validator("claimed_issue")(text)
        if value["claimed_issue"] not in CLAIMS:
            raise ValueError("unknown claim category")
        return value

    result = await _llm.complete(
        system="Classify the customer complaint into exactly one category from: "
        + ", ".join(CLAIMS) + '. Reply with one JSON object {"claimed_issue": "..."}.',
        prompt=message,
        validate=validate,
        fallback=lambda: {"claimed_issue": rules},
    )
    return result.parsed["claimed_issue"], "rules" if result.used_fallback else "llm"


# --------------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------------
def _ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00").replace("T", " ")[:19])


def _money(value: float) -> float:
    return round(float(value) + 1e-9, 2)


class MissingEvidence(Exception):
    """A specialist could not obtain evidence it needs (gateway exhausted retries)."""

    def __init__(self, agent: str, tool: str, kind: str) -> None:
        super().__init__(f"{agent}:{tool}:{kind}")
        self.agent, self.tool, self.kind = agent, tool, kind


@dataclass
class Findings:
    """What the specialists handed back to the coordinator (the case 'blackboard')."""

    evidence: dict[str, dict[str, Any]] = field(default_factory=dict)  # key -> evidence envelope
    used: dict[str, str] = field(default_factory=dict)  # evidence_ref -> agent that consumed it
    received: set[str] = field(default_factory=set)  # every ref the gateway returned

    def data(self, key: str) -> dict[str, Any]:
        return self.evidence[key]["data"]

    def ref(self, key: str) -> str:
        return self.evidence[key]["evidence_ref"]


class CaseRun:
    """One investigation: coordinator state + trace helpers, scoped to a single case_id."""

    def __init__(self, case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter):
        self.case = case
        self.cid: str = case["case_id"]
        self.gateway = gateway
        self.trace = trace
        self.f = Findings()
        self.claim, self.claim_source, self.claim_logged = CLAIM_UNKNOWN, "rules", False

    # --- trace -------------------------------------------------------------------------------
    def assign(self, agent: str, code: str) -> None:
        # The first assignment carries the coordinator's reading of the complaint (a hint only).
        attributes = None
        if not self.claim_logged:
            attributes = {"claim": self.claim, "claim_source": self.claim_source}
            self.claim_logged = True
        self.trace.emit(case_id=self.cid, event_type="task_assigned", actor=COORDINATOR,
                        target=agent, decision_code=code, attributes=attributes)

    def handoff(self, agent: str, code: str, refs: list[str] | None = None) -> None:
        self.trace.emit(case_id=self.cid, event_type="handoff", actor=agent, target=COORDINATOR,
                        decision_code=code, evidence_refs=refs or None)

    def consumed(self, agent: str, key: str) -> str:
        ref = self.f.ref(key)
        tool = key.split(":", 1)[0]
        if ref not in self.f.used:
            self.f.used[ref] = agent
            self.trace.emit(case_id=self.cid, event_type="tool_result_consumed", actor=agent,
                            tool_name=tool, evidence_refs=[ref])
        return ref

    # --- gateway -----------------------------------------------------------------------------
    async def fetch(self, agent: str, tool: str, **args: str) -> str:
        """Call one MCP tool on behalf of ``agent``; returns the evidence key."""
        if tool not in TOOL_PERMISSIONS.get(agent, frozenset()):
            raise PermissionError(f"{agent} may not call {tool}")
        key = f"{tool}:" + ",".join(f"{k}={v}" for k, v in sorted(args.items()))
        if key in self.f.evidence:
            return key
        outcome = await self.gateway.try_call(tool, case_id=self.cid, **args)
        if not outcome.ok or outcome.evidence is None:
            raise MissingEvidence(agent, tool, str(outcome.error_kind or "unknown"))
        self.f.evidence[key] = outcome.evidence
        self.f.received.add(outcome.evidence["evidence_ref"])
        return key


# --------------------------------------------------------------------------------------------
# Specialist agents. Each one only calls its own tools and returns a summary to the coordinator.
# --------------------------------------------------------------------------------------------
async def order_agent(run: CaseRun, order_id: str, *, with_items: bool) -> dict[str, Any]:
    run.assign(ORDER_AGENT, "LOOKUP_ORDER_AND_ITEMS" if with_items else "LOOKUP_ORDER")
    order_key = await run.fetch(ORDER_AGENT, "get_order", order_id=order_id)
    order = run.f.data(order_key)
    run.consumed(ORDER_AGENT, order_key)  # found=false is evidence of absence, still consumed
    if order.get("found") is False:
        run.handoff(ORDER_AGENT, "ORDER_NOT_FOUND", [run.f.ref(order_key)])
        return {"found": False, "order_key": order_key}
    summary: dict[str, Any] = {"found": True, "order_key": order_key, "order": order,
                               "status": order.get("order_status")}
    if with_items:
        items_key = await run.fetch(ORDER_AGENT, "get_order_items", order_id=order_id)
        items = run.f.data(items_key).get("items", [])
        run.consumed(ORDER_AGENT, items_key)
        summary.update(
            items_key=items_key, items=items,
            items_total=_money(sum(i["price"] + i["freight_value"] for i in items)),
            freight_total=_money(sum(i["freight_value"] for i in items)),
        )
    run.handoff(ORDER_AGENT, f"ORDER_FOUND_{str(summary['status']).upper()}")
    return summary


async def payment_agent(run: CaseRun, order_id: str) -> dict[str, Any]:
    run.assign(PAYMENT_AGENT, "CHECK_PAYMENTS")
    key = await run.fetch(PAYMENT_AGENT, "get_payments", order_id=order_id)
    run.consumed(PAYMENT_AGENT, key)
    payments = [p for p in run.f.data(key).get("payments", []) if p.get("status") == "captured"]
    payments.sort(key=lambda p: p.get("payment_sequential", 0))
    seen: dict[tuple[str, float], dict[str, Any]] = {}
    duplicates: list[dict[str, Any]] = []
    for pay in payments:
        sig = (pay.get("authorization_id"), _money(pay["payment_value"]))
        if sig in seen:
            duplicates.append(pay)  # same authorization + same amount captured again
        else:
            seen[sig] = pay
    captured = _money(sum(p["payment_value"] for p in payments))
    code = ("DUPLICATE_CAPTURE_FOUND" if duplicates else
            "MULTIPLE_CAPTURES" if len(payments) > 1 else
            "SINGLE_CAPTURE" if payments else "NO_CAPTURE")
    run.handoff(PAYMENT_AGENT, code)
    return {"key": key, "payments": payments, "captured": captured, "duplicates": duplicates}


async def shipment_agent(run: CaseRun, order_id: str, order: dict[str, Any]) -> dict[str, Any]:
    run.assign(SHIPMENT_AGENT, "CHECK_SHIPMENT")
    key = await run.fetch(SHIPMENT_AGENT, "get_shipment", order_id=order_id)
    run.consumed(SHIPMENT_AGENT, key)
    ship = run.f.data(key)
    if ship.get("found") is False:
        run.handoff(SHIPMENT_AGENT, "SHIPMENT_NOT_FOUND")
        return {"key": key, "found": False}
    conflicts = []
    order_delivered = order.get("order_delivered_customer_date")
    if order_delivered and ship.get("delivered_at") and order_delivered != ship["delivered_at"]:
        conflicts.append("delivery_date")
    delivered = _ts(ship.get("delivered_at"))
    estimated = _ts(ship.get("estimated_delivery_date") or
                    order.get("order_estimated_delivery_date"))
    late_days = None
    if delivered and estimated:
        late_days = (delivered.date() - estimated.date()).days  # calendar days, not hours
    code = ("NOT_DELIVERED" if delivered is None else
            "DELIVERED_LATE" if late_days and late_days > 0 else "DELIVERED_ON_TIME")
    run.handoff(SHIPMENT_AGENT, code + ("_SOURCE_CONFLICT" if conflicts else ""))
    return {"key": key, "found": True, "shipment": ship, "late_days": late_days,
            "delivered": delivered is not None, "conflicts": conflicts}


async def refund_agent(run: CaseRun, order_id: str) -> dict[str, Any]:
    run.assign(REFUND_AGENT, "CHECK_REFUNDS")
    key = await run.fetch(REFUND_AGENT, "get_refunds", order_id=order_id)
    run.consumed(REFUND_AGENT, key)
    refunds = run.f.data(key).get("refunds", [])
    received = _ts(run.case.get("received_at"))
    failed = [r for r in refunds if r.get("status") == "failed"]
    pending = [r for r in refunds if r.get("status") == "pending"]
    overdue = [r for r in pending if received and _ts(r.get("expected_by"))
               and received > _ts(r["expected_by"])]
    code = ("REFUND_FAILED" if failed else "REFUND_OVERDUE" if overdue else
            "REFUND_PENDING_WITHIN_SLA" if pending else
            "REFUND_COMPLETED" if refunds else "NO_REFUND")
    run.handoff(REFUND_AGENT, code)
    return {"key": key, "refunds": refunds, "failed": failed, "pending": pending,
            "overdue": overdue}


async def policy_agent(run: CaseRun, topic: str, decision: str) -> str:
    run.assign(POLICY_AGENT, f"LOOKUP_POLICY_{topic.upper()}")
    key = await run.fetch(POLICY_AGENT, "get_policy", topic=topic)
    ref = run.consumed(POLICY_AGENT, key)
    run.trace.emit(case_id=run.cid, event_type="policy_decided", actor=POLICY_AGENT,
                   decision_code=decision, evidence_refs=[ref])
    run.handoff(POLICY_AGENT, f"POLICY_{topic.upper()}_APPLIED")
    return key


# --------------------------------------------------------------------------------------------
# Output assembly
# --------------------------------------------------------------------------------------------
def _output(cid: str, *, issue: str, status: str, confidence: float, causes: list[str],
            parties: list[tuple[str, str | None]], refs: list[str], lines: list[dict[str, Any]],
            actions: list[str], entities: dict[str, list[str]] | None = None,
            conflicts: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    ents = {"order_ids": [], "item_ids": [], "seller_ids": [], "payment_references": [],
            "shipment_ids": []}
    for name, values in (entities or {}).items():
        ents[name] = list(dict.fromkeys(v for v in values if v))[:20]
    return {
        "schema_version": OUTPUT_SCHEMA_VERSION,
        "case_id": cid,
        "assessment": {"primary_issue": issue, "case_status": status,
                       "confidence": confidence},
        "affected_entities": ents,
        "root_cause_analysis": {
            "ranked_causes": [{"cause_code": c, "rank": i + 1} for i, c in enumerate(causes[:5])],
            "responsible_parties": [{"party_type": t, "party_id": p} for t, p in parties[:5]],
        },
        "evidence_refs": list(dict.fromkeys(refs))[:30],
        "data_conflicts": conflicts or [],
        "financial_resolution": {
            "currency": "BRL",
            "recommended_refund_brl": _money(sum(line["amount_brl"] for line in lines)),
            "refund_lines": lines,
        },
        "resolution_actions": list(dict.fromkeys(actions))[:8],
    }


def _degraded(run: CaseRun, cause: str, refs: list[str] | None = None,
              order_ids: list[str] | None = None) -> dict[str, Any]:
    """Not enough evidence: never guess, refund nothing, cite only refs really received."""
    return _output(run.cid, issue="insufficient_evidence", status="needs_investigation",
                   confidence=CONFIDENCE_DEGRADED, causes=[cause], parties=[("unknown", None)],
                   refs=refs or [], lines=[], actions=["ESCALATE_TO_MANUAL_REVIEW"],
                   entities={"order_ids": order_ids or []})


async def coordinate(run: CaseRun) -> dict[str, Any]:
    case = run.case
    order_ids = [o for o in case.get("referenced_order_ids") or [] if o]
    claim, run.claim_source = await read_claim(case)
    run.claim = claim
    if not order_ids:
        return _degraded(run, "NO_ORDER_REFERENCED")
    order_id = order_ids[0]

    needs_items = claim not in {CLAIM_REFUND, CLAIM_CANCELED, CLAIM_NOT_RECEIVED}
    order_info = await order_agent(run, order_id, with_items=needs_items)
    order_key = order_info["order_key"]
    if not order_info["found"]:
        return _degraded(run, "ORDER_NOT_FOUND", [run.f.ref(order_key)])
    status = order_info["status"]
    order_ref = run.consumed(ORDER_AGENT, order_key)

    # --- 1. Orders that should be refunded: canceled / unavailable --------------------------
    if status in {"canceled", "unavailable"} or claim in {CLAIM_REFUND, CLAIM_CANCELED,
                                                          CLAIM_UNAVAILABLE}:
        refunds = await refund_agent(run, order_id)
        if refunds["refunds"]:
            return await _decide_refund(run, order_id, order_ref, refunds)
        if status in {"canceled", "unavailable"}:
            return await _decide_canceled_or_unavailable(run, order_id, order_info, order_ref)

    # --- 2. Payment complaints --------------------------------------------------------------
    if claim in PAYMENT_CLAIMS or claim == CLAIM_UNKNOWN:
        if "items_key" not in order_info:
            order_info = await order_agent(run, order_id, with_items=True)
        decided = await _decide_payment(run, order_id, order_info, order_ref, claim)
        if decided is not None:
            return decided

    # --- 3. Delivery complaints -------------------------------------------------------------
    if claim in DELIVERY_CLAIMS or claim == CLAIM_UNKNOWN:
        if claim == CLAIM_LATE and "items_key" not in order_info:
            order_info = await order_agent(run, order_id, with_items=True)
        return await _decide_delivery(run, order_id, order_info, order_ref, claim)

    return _degraded(run, "CLAIM_NOT_DETERMINED", [order_ref], [order_id])


async def _decide_refund(run: CaseRun, order_id: str, order_ref: str,
                         refunds: dict[str, Any]) -> dict[str, Any]:
    refund_ref = run.consumed(REFUND_AGENT, refunds["key"])
    if refunds["failed"]:
        policy_key = await policy_agent(run, "refund_sla", "REISSUE_FAILED_REFUND")
        failed = refunds["failed"]
        reasons = [f"REFUND_FAILED_{str(r.get('failure_reason', 'unknown')).upper()}"
                   for r in failed]
        return _output(
            run.cid, issue="refund_failed", status="action_required",
            confidence=CONFIDENCE_CERTAIN, causes=list(dict.fromkeys(reasons)),
            parties=[("payment_provider", None)],
            refs=[order_ref, refund_ref, run.f.ref(policy_key)],
            lines=[{"reason_code": "REFUND_REISSUE", "amount_brl": _money(r["amount"]),
                    "entity_id": r["refund_id"]} for r in failed],
            actions=["REISSUE_REFUND", "NOTIFY_CUSTOMER"],
            entities={"order_ids": [order_id],
                      "payment_references": [r.get("payment_reference") for r in failed]},
        )
    if refunds["pending"] and not refunds["overdue"]:
        policy_key = await policy_agent(run, "refund_sla", "REFUND_PENDING_WITHIN_SLA")
        pending = refunds["pending"]
        return _output(
            run.cid, issue="refund_pending", status="no_action",
            confidence=CONFIDENCE_CERTAIN, causes=["REFUND_PROCESSING_WITHIN_SLA"],
            parties=[("platform", None)],
            refs=[order_ref, refund_ref, run.f.ref(policy_key)], lines=[],
            actions=["INFORM_CUSTOMER_REFUND_EXPECTED_DATE"],
            entities={"order_ids": [order_id],
                      "payment_references": [r.get("payment_reference") for r in pending]},
        )
    # Overdue pending or completed refunds are not covered by a single policy rule.
    return _degraded(run, "REFUND_STATE_NOT_COVERED_BY_POLICY", [order_ref, refund_ref],
                     [order_id])


async def _decide_canceled_or_unavailable(run: CaseRun, order_id: str, info: dict[str, Any],
                                          order_ref: str) -> dict[str, Any]:
    status = info["status"]
    pay = await payment_agent(run, order_id)
    pay_ref = run.consumed(PAYMENT_AGENT, pay["key"])
    if pay["captured"] <= 0:
        return _degraded(run, "NO_CAPTURED_PAYMENT", [order_ref, pay_ref], [order_id])
    issue = "canceled_order_paid" if status == "canceled" else "unavailable_order_paid"
    policy_key = await policy_agent(run, "refund", "FULL_REFUND_OF_CAPTURED_AMOUNT")
    refs = [order_ref, pay_ref, run.f.ref(policy_key)]
    entities: dict[str, list[str]] = {
        "order_ids": [order_id],
        "payment_references": [p["payment_reference"] for p in pay["payments"]],
    }
    if issue == "unavailable_order_paid":
        # items are evidence too (usually an empty list: no seller to blame by guessing)
        if "items_key" not in info:
            info = await order_agent(run, order_id, with_items=True)
        refs.insert(1, run.consumed(ORDER_AGENT, info["items_key"]))
        entities["item_ids"] = [i["item_id"] for i in info["items"]]
        entities["seller_ids"] = [i["seller_id"] for i in info["items"]]
    return _output(
        run.cid, issue=issue, status="action_required", confidence=CONFIDENCE_CERTAIN,
        causes=["ORDER_CANCELED_AFTER_PAYMENT" if status == "canceled"
                else "ITEM_UNAVAILABLE_AFTER_PAYMENT"],
        parties=[("platform", None)], refs=refs,
        lines=[{"reason_code": "CANCELED_ORDER_FULL_REFUND" if status == "canceled"
                else "UNAVAILABLE_ORDER_FULL_REFUND",
                "amount_brl": pay["captured"], "entity_id": order_id}],
        actions=["REFUND_FULL_CAPTURED_AMOUNT", "NOTIFY_CUSTOMER"], entities=entities,
    )


async def _decide_payment(run: CaseRun, order_id: str, info: dict[str, Any], order_ref: str,
                          claim: str) -> dict[str, Any] | None:
    pay = await payment_agent(run, order_id)
    pay_ref = run.consumed(PAYMENT_AGENT, pay["key"])
    payments, total = pay["payments"], info["items_total"]
    refs_all = [p["payment_reference"] for p in payments]
    base = {"order_ids": [order_id], "payment_references": refs_all}

    if pay["duplicates"]:
        policy_key = await policy_agent(run, "payments", "REFUND_DUPLICATE_CAPTURE")
        return _output(
            run.cid, issue="duplicate_charge", status="action_required",
            confidence=CONFIDENCE_CERTAIN, causes=["DUPLICATE_CAPTURE_SAME_AUTHORIZATION"],
            parties=[("payment_provider", None)],
            refs=[order_ref, pay_ref, run.f.ref(policy_key)],
            lines=[{"reason_code": "DUPLICATE_CAPTURE_REFUND",
                    "amount_brl": _money(p["payment_value"]),
                    "entity_id": p["payment_reference"]} for p in pay["duplicates"]],
            actions=["REFUND_DUPLICATE_CAPTURE", "NOTIFY_CUSTOMER"], entities=base,
        )

    items_ref = run.consumed(ORDER_AGENT, info["items_key"])
    item_entities = {**base, "item_ids": [i["item_id"] for i in info["items"]],
                     "seller_ids": [i["seller_id"] for i in info["items"]]}
    diff = _money(pay["captured"] - total)
    if diff > MONEY_TOLERANCE:
        policy_key = await policy_agent(run, "payments", "REFUND_OVERCHARGE_DIFFERENCE")
        entity = refs_all[0] if len(refs_all) == 1 else order_id
        return _output(
            run.cid, issue="payment_mismatch", status="action_required",
            confidence=CONFIDENCE_CERTAIN, causes=["CAPTURED_TOTAL_EXCEEDS_ORDER_TOTAL"],
            parties=[("platform", None)],
            refs=[order_ref, items_ref, pay_ref, run.f.ref(policy_key)],
            lines=[{"reason_code": "OVERCHARGE_REFUND", "amount_brl": diff,
                    "entity_id": entity}],
            actions=["REFUND_OVERCHARGE", "NOTIFY_CUSTOMER"], entities=item_entities,
        )
    if abs(diff) <= MONEY_TOLERANCE and len(payments) > 1:
        policy_key = await policy_agent(run, "payments", "SPLIT_PAYMENT_VALID")
        return _output(
            run.cid, issue="valid_split_payment", status="no_action",
            confidence=CONFIDENCE_CONTRADICTED, causes=["SPLIT_PAYMENT_MATCHES_ORDER_TOTAL"],
            parties=[], refs=[order_ref, items_ref, pay_ref, run.f.ref(policy_key)], lines=[],
            actions=["EXPLAIN_SPLIT_PAYMENT_TO_CUSTOMER"], entities=item_entities,
        )
    if abs(diff) <= MONEY_TOLERANCE and claim in PAYMENT_CLAIMS:
        policy_key = await policy_agent(run, "payments", "CHARGE_MATCHES_ORDER_TOTAL")
        return _output(
            run.cid, issue="unsupported_claim", status="no_action",
            confidence=CONFIDENCE_CONTRADICTED, causes=["CHARGE_MATCHES_ORDER_TOTAL"],
            parties=[], refs=[order_ref, items_ref, pay_ref, run.f.ref(policy_key)], lines=[],
            actions=["EXPLAIN_CHARGES_TO_CUSTOMER"], entities=item_entities,
        )
    if claim in PAYMENT_CLAIMS:  # undercharge or unexplained: needs a human
        return _degraded(run, "PAYMENT_PATTERN_NOT_COVERED_BY_POLICY",
                         [order_ref, items_ref, pay_ref], [order_id])
    return None  # unknown claim and nothing wrong with payments: let delivery decide


async def _decide_delivery(run: CaseRun, order_id: str, info: dict[str, Any], order_ref: str,
                           claim: str) -> dict[str, Any]:
    ship = await shipment_agent(run, order_id, info["order"])
    if not ship["found"] or not ship["delivered"]:
        refs = [order_ref]
        if not ship["found"]:
            refs.append(run.consumed(SHIPMENT_AGENT, ship["key"]))
        return _degraded(run, "DELIVERY_NOT_CONFIRMED", refs, [order_id])
    ship_ref = run.consumed(SHIPMENT_AGENT, ship["key"])
    shipment = ship["shipment"]
    refs = [order_ref, ship_ref]
    conflicts: list[dict[str, Any]] = []
    if ship["conflicts"]:
        ds_key = await policy_agent(run, "data_sources", "CARRIER_TRACKING_AUTHORITATIVE")
        refs.append(run.f.ref(ds_key))
        conflicts = [{"field": name, "sources": ["order", "shipment"],
                      "selected_source": "shipment",
                      "resolution_code": "CARRIER_TRACKING_AUTHORITATIVE"}
                     for name in ship["conflicts"]]
    entities: dict[str, list[str]] = {"order_ids": [order_id],
                                      "shipment_ids": [shipment.get("shipment_id")]}

    if not ship["late_days"] or ship["late_days"] <= 0:
        policy_key = await policy_agent(run, "late_delivery", "DELIVERED_ON_TIME_NO_COMPENSATION")
        return _output(
            run.cid, issue="unsupported_claim", status="no_action",
            confidence=CONFIDENCE_CONTRADICTED,
            causes=["DELIVERED_ON_TIME" if claim != CLAIM_NOT_RECEIVED
                    else "DELIVERY_CONFIRMED_BY_CARRIER"],
            parties=[], refs=[*refs, run.f.ref(policy_key)], lines=[],
            actions=["SHARE_DELIVERY_PROOF_WITH_CUSTOMER"], entities=entities,
            conflicts=conflicts,
        )

    if "items_key" not in info:
        info = await order_agent(run, order_id, with_items=True)
    items = info["items"]
    items_ref = run.consumed(ORDER_AGENT, info["items_key"])
    handed = _ts(shipment.get("handed_to_carrier_at"))
    limits = [_ts(i.get("shipping_limit_date")) for i in items if i.get("shipping_limit_date")]
    latest_limit = max(limits) if limits else _ts(shipment.get("shipping_limit_date"))
    if handed is None or latest_limit is None:
        return _degraded(run, "HANDOVER_TIME_UNKNOWN", [*refs, items_ref], [order_id])
    seller_late = handed > latest_limit  # date AND time, not calendar day
    late_sellers = [i["seller_id"] for i in items
                    if _ts(i.get("shipping_limit_date")) and handed > _ts(i["shipping_limit_date"])]
    policy_key = await policy_agent(
        run, "late_delivery",
        "SELLER_HANDED_OVER_LATE" if seller_late else "CARRIER_DELIVERED_LATE")
    entities.update(item_ids=[i["item_id"] for i in items],
                    seller_ids=[i["seller_id"] for i in items])
    if seller_late:
        parties = [("seller", s) for s in dict.fromkeys(late_sellers or
                                                        [i["seller_id"] for i in items])]
        issue, cause = "late_delivery_seller", "SELLER_LATE_HANDOVER_TO_CARRIER"
    else:
        parties = [("logistics_provider", shipment.get("carrier_id"))]
        issue, cause = "late_delivery_logistics", "CARRIER_TRANSIT_DELAY"
    return _output(
        run.cid, issue=issue, status="action_required", confidence=CONFIDENCE_CERTAIN,
        causes=[cause], parties=parties,
        refs=[order_ref, items_ref, ship_ref, *refs[2:], run.f.ref(policy_key)],
        lines=[{"reason_code": "LATE_DELIVERY_FREIGHT_REFUND",
                "amount_brl": info["freight_total"], "entity_id": order_id}],
        actions=["REFUND_FREIGHT", "NOTIFY_CUSTOMER"], entities=entities, conflicts=conflicts,
    )


# --------------------------------------------------------------------------------------------
# Verifier: no tools, only cross-checks the draft against what the gateway really returned.
# --------------------------------------------------------------------------------------------
def verify(run: CaseRun, draft: dict[str, Any]) -> tuple[dict[str, Any], str]:
    problems: list[str] = []
    a, fin = draft["assessment"], draft["financial_resolution"]
    refs = draft["evidence_refs"]
    lines_total = _money(sum(line["amount_brl"] for line in fin["refund_lines"]))
    if abs(lines_total - fin["recommended_refund_brl"]) > 0.005:
        problems.append("REFUND_LINES_TOTAL_MISMATCH")
    if a["case_status"] == "no_action" and fin["recommended_refund_brl"] > 0:
        problems.append("NO_ACTION_WITH_REFUND")
    if a["case_status"] == "action_required" and not draft["resolution_actions"]:
        problems.append("ACTION_REQUIRED_WITHOUT_ACTION")
    if any(ref not in run.f.received for ref in refs):
        problems.append("REF_NOT_FROM_THIS_CASE")
    if any(ref not in run.f.used for ref in refs):
        problems.append("REF_NOT_CONSUMED")
    if not refs:
        problems.append("NO_EVIDENCE")
    referenced = set(run.case.get("referenced_order_ids") or [])
    if not set(draft["affected_entities"]["order_ids"]) <= referenced:
        problems.append("ORDER_OUT_OF_SCOPE")
    if a["primary_issue"] == "insufficient_evidence" and (
            a["confidence"] > 0.5 or fin["recommended_refund_brl"] > 0):
        problems.append("INSUFFICIENT_EVIDENCE_NOT_CONSERVATIVE")
    if not 0 <= a["confidence"] <= 1:
        problems.append("CONFIDENCE_OUT_OF_BOUNDS")
    for party in draft["root_cause_analysis"]["responsible_parties"]:
        if (party["party_type"] == "seller" and party["party_id"]
                and party["party_id"] not in draft["affected_entities"]["seller_ids"]):
            problems.append("SELLER_NOT_IN_ENTITIES")
    if not problems:
        return draft, "PASS"
    # Downgrade instead of "fixing" the answer; keep only refs that really are ours and used.
    safe_refs = [r for r in refs if r in run.f.received and r in run.f.used]
    downgraded = _degraded(run, "VERIFIER_" + problems[0], safe_refs,
                           [o for o in draft["affected_entities"]["order_ids"] if o in referenced])
    return downgraded, "DOWNGRADED_" + problems[0]


async def solve_case(
    case: dict[str, Any], gateway: ResilientGateway, trace: TraceWriter
) -> dict[str, Any]:
    """Coordinator entry point called by ``day24 run`` once per case."""
    run = CaseRun(case, gateway, trace)
    try:
        draft = await coordinate(run)
    except MissingEvidence as exc:
        # A source stayed unreachable after the gateway's retries: degrade, keep real evidence.
        run.handoff(exc.agent, f"EVIDENCE_UNAVAILABLE_{exc.kind.upper()}")
        used = [ref for ref in run.f.used]
        draft = _degraded(run, f"TOOL_{exc.kind.upper()}_{exc.tool.upper()}", used,
                          [o for o in case.get("referenced_order_ids") or []][:1])
    run.assign(VERIFIER, "VERIFY_DRAFT")
    output, verdict = verify(run, draft)
    trace.emit(case_id=run.cid, event_type="verification_completed", actor=VERIFIER,
               decision_code=verdict, evidence_refs=output["evidence_refs"] or None,
               attributes={"primary_issue": output["assessment"]["primary_issue"]})
    return output
