# Architecture Record · Day 24 · Track 3

Thiết kế của `solve_case()` trong [src/student_agent/workflow.py](src/student_agent/workflow.py).
Tài liệu chỉ ghi quyết định kiểm chứng được (tool, decision code, invariant), không ghi prompt hay
chain-of-thought.

## 1. System overview

```text
inputs/<case_id>.json
      │   (CLI ghi case_received)
      ▼
Coordinator ── read_claim(): regex (tuỳ chọn LLM qua llm_gateway, luôn có rule fallback)
      │        → chỉ là GỢI Ý để chọn specialist, không phải sự thật
      │
      ├─task_assigned─► Order agent    get_order, get_order_items
      │                      └─ found=false ─► insufficient_evidence (trích ref vắng mặt)
      ├─task_assigned─► Refund agent   get_refunds      (đơn canceled/unavailable, hoặc khách hỏi refund)
      ├─task_assigned─► Payment agent  get_payments     (khiếu nại thanh toán, đơn canceled/unavailable)
      ├─task_assigned─► Shipment agent get_shipment     (khiếu nại giao hàng)
      └─task_assigned─► Policy agent   get_policy(topic) (luật cho loại vấn đề; data_sources khi xung đột)
      │
      │   mỗi specialist: tool_result_consumed → handoff(decision_code) về coordinator
      ▼
Coordinator ghép draft output (luật nghiệp vụ từ nội dung get_policy)
      │
      ▼   task_assigned(VERIFY_DRAFT)
Verifier (không gọi tool) ── PASS, hoặc hạ cấp → insufficient_evidence
      │   verification_completed
      ▼
outputs/<case_id>.json + traces/trace.jsonl   (CLI ghi case_finalized)

Mọi lời gọi MCP: agent → CaseRun.fetch() (kiểm quyền) → ResilientGateway.try_call()
                 (idempotency, retry 3 lần, timeout) → MCP Evidence Gateway (Bearer key, audit)
```

## 2. Agent ownership

Quyền gọi tool được khai báo trong `TOOL_PERMISSIONS` và kiểm tại `CaseRun.fetch()`: agent gọi
tool ngoài danh sách sẽ bị `PermissionError` (lỗi lập trình, không bị nuốt).

| Actor | Input | Trách nhiệm | Tool được gọi | Output/handoff |
| --- | --- | --- | --- | --- |
| Coordinator | `case` (lời khách, `referenced_order_ids`, `received_at`) | Đọc lời khách thành claim category (gợi ý), chọn specialist, ghép kết luận theo policy | không gọi tool (LLM tuỳ chọn, mặc định tắt) | `task_assigned` (attributes `claim`, `claim_source` ở lần đầu), draft output |
| Order/item | `order_id` | Đơn có tồn tại không, trạng thái, item, seller, tổng tiền hàng + phí ship, tổng freight | `get_order`, `get_order_items` | `ORDER_NOT_FOUND`, `ORDER_FOUND_<STATUS>` |
| Payment | `order_id` | Các lần capture, tổng đã trả, capture trùng (cùng `authorization_id` + cùng số tiền) | `get_payments` | `DUPLICATE_CAPTURE_FOUND`, `MULTIPLE_CAPTURES`, `SINGLE_CAPTURE`, `NO_CAPTURE` |
| Shipment | `order_id`, order record | Ngày giao theo hãng, số ngày trễ theo **ngày lịch**, phát hiện lệch `order` ↔ `shipment` | `get_shipment` | `DELIVERED_LATE`, `DELIVERED_ON_TIME`, `NOT_DELIVERED`, `SHIPMENT_NOT_FOUND` (+`_SOURCE_CONFLICT`) |
| Refund | `order_id`, `received_at` | Trạng thái hoàn tiền, còn trong SLA không (`received_at` ≤ `expected_by`) | `get_refunds` | `REFUND_FAILED`, `REFUND_PENDING_WITHIN_SLA`, `REFUND_OVERDUE`, `REFUND_COMPLETED`, `NO_REFUND` |
| Policy | topic do coordinator chọn | Lấy luật áp dụng, ghi `policy_decided` | `get_policy` | `POLICY_<TOPIC>_APPLIED` |
| Verifier | draft output + tập ref đã nhận / đã consume của case | Kiểm invariant (mục 6) | không gọi tool | `verification_completed`: `PASS` hoặc `DOWNGRADED_<LÝ_DO>` |

Bảng quyết định `primary_issue` (coordinator, theo thứ tự ưu tiên):

| Điều kiện trên evidence | `primary_issue` | Tiền hoàn (theo policy) | Bên chịu trách nhiệm |
| --- | --- | --- | --- |
| `get_order.found=false` | `insufficient_evidence` | 0 | `unknown` |
| Có refund `failed` | `refund_failed` | `amount` của refund, dòng theo `refund_id` | `payment_provider` |
| Có refund `pending`, `received_at` ≤ `expected_by` | `refund_pending` | 0 (`no_action`) | `platform` |
| `order_status=canceled`, có capture | `canceled_order_paid` | tổng capture, dòng theo `order_id` | `platform` |
| `order_status=unavailable`, có capture | `unavailable_order_paid` | tổng capture, dòng theo `order_id` | `platform` (không có `seller_id`, không đoán) |
| Hai capture cùng `authorization_id` + cùng số tiền | `duplicate_charge` | số tiền capture trùng, dòng theo `payment_reference` bản trùng | `payment_provider` |
| Tổng capture > tiền hàng + phí ship (> 0,01) | `payment_mismatch` | phần chênh lệch | `platform` |
| Nhiều capture, tổng = tiền hàng + phí ship | `valid_split_payment` | 0 (`no_action`) | không có |
| Ngày giao (shipment) > ngày hẹn, bàn giao sau `shipping_limit_date` muộn nhất (ngày **và** giờ) | `late_delivery_seller` | tổng `freight_value` | `seller` (seller_id) |
| Trễ nhưng bàn giao đúng hạn | `late_delivery_logistics` | tổng `freight_value` | `logistics_provider` (carrier_id) |
| Khách nói trễ / không nhận, evidence nói đã giao đúng hạn; hoặc khách nói thu sai nhưng khớp | `unsupported_claim` | 0 (`no_action`) | không có |

## 3. Giao tiếp giữa các agent

- **Envelope**: coordinator gọi specialist như một hàm async với `order_id` (và dữ liệu đã có nếu
  cần, ví dụ order record cho shipment agent). Specialist trả về một dict tóm tắt (ví dụ
  `{"captured": 86.27, "duplicates": [...], "key": "get_payments:order_id=..."}`) và ghi
  `handoff(target="coordinator", decision_code=...)`. Evidence thô nằm trong `Findings` (blackboard
  của case), tra theo key `tool:args`.
- **Correlation**: mọi thứ gắn với một `CaseRun` duy nhất cho một `case_id`; mọi lời gọi gateway
  truyền đúng `case_id` đó; `Findings` được tạo mới mỗi case nên không thể lẫn evidence giữa các
  case. CLI gọi `gateway.forget_case()` sau mỗi case.
- **Điều kiện handoff**: specialist chỉ handoff sau khi đã nhận evidence và ghi
  `tool_result_consumed`; nếu gateway hết retry (`try_call` trả `ok=False`) thì specialist ném
  `MissingEvidence`, coordinator ghi `handoff(EVIDENCE_UNAVAILABLE_<KIND>)` và hạ cấp case.
- **Timeout và vòng lặp**: không có vòng lặp: luồng là một DAG cố định (order → refund/payment/
  shipment → policy → verifier), mỗi specialist được giao tối đa 2 lần (order agent lần 2 chỉ để
  lấy item). Timeout mỗi lời gọi là `call_timeout = 60 s`, tối đa 3 lần thử (`RetryPolicy`).
- Trace chỉ chứa event và decision code quan sát được; không ghi prompt, nội dung lời khách hay dữ
  liệu cá nhân.

## 4. Evidence lifecycle

1. `CaseRun.fetch(agent, tool, **args)` kiểm quyền, gọi `gateway.try_call(tool, case_id=..., ...)`.
   `EvidenceGateway` đã validate envelope theo `mcp-evidence-response-v1` (lỗi contract →
   `invalid_response`, không dùng dữ liệu đó).
2. Evidence hợp lệ lưu vào `Findings.evidence[key]`, `evidence_ref` vào `Findings.received`.
3. Khi agent **dùng** evidence để suy luận, `CaseRun.consumed()` ghi `tool_result_consumed`
   (actor = agent đó, `tool_name`, `evidence_refs=[ref]`) và lưu `ref → agent` vào `Findings.used`
   (mỗi ref chỉ ghi một lần).
4. Coordinator chỉ đưa vào `evidence_refs` của output những ref thực sự hỗ trợ kết luận, theo
   domain của loại vấn đề (ví dụ `duplicate_charge`: order + payment + policy payments; giao trễ:
   order + item + shipment + policy late_delivery, thêm policy data_sources khi có xung đột).
   Evidence `found=false` vẫn được trích làm **bằng chứng của sự vắng mặt**.
5. Verifier kiểm mọi ref trong output thuộc `received` **và** `used` của chính case này.

## 5. Failure policy

| Failure | Retry? | Fallback | Trace event/code |
| --- | --- | --- | --- |
| MCP timeout / 5xx / 429 (`503 service unavailable, try again`) | Có: tối đa 3 lần, exponential backoff + jitter, `call_timeout` 60s (`resilience.py`; chuỗi `unavailable`, `503`, `try again` đã có trong `TRANSIENT_MARKERS`) | Agent dùng `try_call`; hết retry → `MissingEvidence` → case hạ cấp `insufficient_evidence` / `needs_investigation`, confidence 0,3, hoàn 0, chỉ trích ref đã nhận | `handoff` `EVIDENCE_UNAVAILABLE_TRANSIENT`, cause `TOOL_TRANSIENT_<TOOL>` |
| Not found (entity thuộc case nhưng không có) | Không: server trả evidence `found=false`, không phải lỗi | Kết luận `insufficient_evidence`, trích ref `found=false` | `handoff` `ORDER_NOT_FOUND` |
| Entity ngoài phạm vi case (`outside the scope of case`) | Không (`invalid_request`, cache âm) | Hạ cấp như trên; không thử id khác | `EVIDENCE_UNAVAILABLE_INVALID_REQUEST` |
| Response sai evidence contract | Không | Hạ cấp, không dùng dữ liệu đó | `EVIDENCE_UNAVAILABLE_INVALID_RESPONSE` |
| LLM lỗi / timeout / JSON hỏng / claim ngoài danh sách | Failover qua provider kế tiếp, circuit breaker (`llm_gateway.py`) | Rule fallback bắt buộc (`classify_claim_by_rules`) | `task_assigned.attributes.claim_source = rules` |
| Source conflict (`order.order_delivered_customer_date` ≠ `shipment.delivered_at`) | Không | Hỏi `get_policy("data_sources")`, dùng nguồn được tin (shipment), ghi `data_conflicts` | `policy_decided` `CARRIER_TRACKING_AUTHORITATIVE`; handoff shipment `..._SOURCE_CONFLICT` |
| Invalid specialist result (refund lines lệch tổng, ref không thuộc case/không consume, status/refund mâu thuẫn, ...) | Không | Verifier hạ cấp thành `insufficient_evidence`, giữ ref hợp lệ | `verification_completed` `DOWNGRADED_<LÝ_DO>` |
| Trạng thái không có luật (refund pending quá hạn, refund completed, thu thiếu, chưa giao) | Không | `insufficient_evidence` / `needs_investigation`, escalate | cause `REFUND_STATE_NOT_COVERED_BY_POLICY`, `PAYMENT_PATTERN_NOT_COVERED_BY_POLICY`, `DELIVERY_NOT_CONFIRMED` |

Kiểm thử offline: `day24 simulate` và `pytest` (xem `docs/resilience.md`). Retry có giới hạn và
idempotent; evidence thiếu không bao giờ bị thay bằng dữ liệu phỏng đoán.

## 6. Verification invariants

Verifier (`verify()` trong `workflow.py`) không gọi tool, kiểm trước khi chốt:

1. **Money totals**: tổng `refund_lines[].amount_brl` = `recommended_refund_brl` (sai số < 0,005).
2. **Status/refund/action**: `no_action` ⇒ không hoàn tiền; `action_required` ⇒ có ít nhất một
   `resolution_actions`.
3. **Evidence ownership**: mọi ref trong output nằm trong `Findings.received` của case này (do
   gateway trả về trong case này, không bịa, không lấy chéo case).
4. **Claim linkage**: mọi ref trong output đã được một agent `tool_result_consumed`.
5. **Có evidence**: output phải trích ít nhất một ref.
6. **Entity scope**: `affected_entities.order_ids` ⊆ `referenced_order_ids` của case.
7. **Conservative insufficient**: `insufficient_evidence` ⇒ confidence ≤ 0,5 và hoàn 0.
8. **Confidence bounds**: confidence ∈ [0, 1]; 0,95 khi luật xác định khớp, 0,9 khi evidence bác
   bỏ lời khách, 0,3 khi hạ cấp.
9. **Responsibility consistency**: `party_type=seller` ⇒ `party_id` có trong `seller_ids`.
10. **Schema**: CLI validate output theo `l3a-output-v2` sau verifier.

Vi phạm bất kỳ → **hạ cấp** (không "sửa cho đẹp"): output thành `insufficient_evidence`, chỉ giữ ref
hợp lệ, decision code `DOWNGRADED_<invariant đầu tiên vi phạm>`.

## 7. Reproducibility

- Python 3.14 (yêu cầu ≥ 3.11), cài `pip install -e ".[dev]"` (bonus: `".[dev,advanced]"`);
  phiên bản theo khoảng trong `pyproject.toml` (`mcp>=2,<3`, `jsonschema>=4.25,<5`, ...).
- Dữ liệu: `day26-cases-v2.zip` (SHA-256 `4cc6a307…43cd`) + Olist Kaggle, `day24 build-world`
  báo khớp mã băm; `case-set` `olist-v2`, 100 case.
- Model/config: mặc định **rules-only** (`LLM_PROVIDER` rỗng) nên kết quả xác định, không có
  random seed. Nếu bật `LLM_PROVIDER=anthropic`, model đọc lời khách là `LLM_MODEL`
  (mặc định `claude-opus-5-5`), chỉ ảnh hưởng việc chọn specialist, không ảnh hưởng số tiền.
- Concurrency: CLI chạy tuần tự 100 case; mỗi case gọi tuần tự 1–6 tool (trung bình 3,66).
- Retry: `RetryPolicy(max_attempts=3, base_delay=0.5, max_delay=8.0, jitter=0.25,
  call_timeout=60.0)` (mặc định, không đổi). Jitter ngẫu nhiên chỉ ảnh hưởng thời gian chờ.
- Lệnh: `day24 mock-server` (terminal riêng) → `day24 run --note "final"` → `day24 validate` →
  `day24 package` → `day24 verify --mssv 2A202603482`. 100 case chạy khoảng 25 giây với server
  không lỗi.
- Không ghi API key: `MCP_API_KEY` chỉ nằm trong `.env` (bị `.gitignore` chặn).
