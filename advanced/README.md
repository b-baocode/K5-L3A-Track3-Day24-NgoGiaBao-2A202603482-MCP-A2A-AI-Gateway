# Bài nâng cao (bonus) · Day 24

Cài thêm: `python -m pip install -e ".[dev,advanced]"`. Mọi lệnh chạy từ thư mục gốc fork, trong `.venv`.

```sh
pytest -q advanced/tests          # 15 test: 10 MCP Apps + 5 AG-UI (in-process, không cần mạng)
```

## Bài 1 · MCP Apps: `case-review` (`advanced/case_review/`)

| File | Vai trò |
|---|---|
| `server.py` | MCP server `case-review`: `review_case` (UI `ui://case-review/review.html`), `flag_case` (`visibility=["app"]`, idempotent, ghi `review/flags.jsonl`), `list_cases`, `list_flagged`. Chỉ **đọc** `outputs/` và `traces/trace.jsonl`; validate `case_id` bằng `CASE_ID_PATTERN`, `reason_code` bằng `^[A-Z][A-Z0-9_]{2,79}$`. |
| `review.html` | View tự chứa (không CDN): `ui/initialize` → `ui/notifications/initialized` → nhận `tool-input`/`tool-result` → `tools/call flag_case` → `size-changed`. Chỉ nhận message từ `window.parent`, render bằng `textContent`. |
| `demo_host.py`, `demo_host.html` | Host tối giản (thay cho `examples/basic-host` của ext-apps): client MCP thật qua Streamable HTTP, nhúng view vào iframe sandbox, chặn tool không đúng visibility. |

Chạy demo:

```sh
python -m advanced.case_review.server --root . --port 8765                 # terminal 1
python -m advanced.case_review.demo_host --mcp http://127.0.0.1:8765/mcp   # terminal 2
# mở http://127.0.0.1:8766/ , chọn case, bấm "Flag case"
```

Server cũng dùng được với host MCP Apps bất kỳ (ví dụ `examples/basic-host` của
[ext-apps](https://github.com/modelcontextprotocol/ext-apps)) qua `http://127.0.0.1:8765/mcp`.

## Bài 2 · AG-UI: timeline điều tra + chat (`advanced/agui/`)

| File | Vai trò |
|---|---|
| `app.py` | Starlette: `POST /agent` nhận `RunAgentInput`, trả SSE. Chạy **chính** `solve_case` (không sửa) với `ObservingGateway` (mỗi lời gọi MCP → `TOOL_CALL_START/ARGS/END/RESULT`, result chỉ gồm `evidence_ref`, `domain`, `found`, `ok`, `retries`) và `ObservingTrace` (`task_assigned`/`handoff`/`verification_completed` → `STEP_STARTED/FINISHED`, mỗi event → `STATE_DELTA add /timeline/-`; trace demo ghi vào `traces/agui-trace.jsonl`). Output cuối → `STATE_DELTA replace /output`, tin nhắn tóm tắt. Lỗi solver → `RUN_ERROR`. Chat cùng `threadId` trả lời **chỉ từ output** (LLM tuỳ chọn qua `llm_gateway.py`, luôn có rule fallback). Client đóng tab → task điều tra bị huỷ. |
| `index.html` | Hai khung: timeline và chat. Tự parse SSE từ `fetch` (`ReadableStream`), tự áp JSON Patch (add/replace/remove). |

Chạy demo:

```sh
day24 mock-server --fault-rate 0.05                    # terminal 1
python -m advanced.agui.app --root . --port 8780       # terminal 2, mở http://127.0.0.1:8780/
```

Ảnh chụp và GIF: `report/individual/img/` (xem mục 6 của báo cáo).
