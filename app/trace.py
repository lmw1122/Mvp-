"""Trace 时间线。

每个用户消息一个 trace_id；澄清选择 / 确认 / 取消 / 重试沿用同一个 trace_id。
每个步骤写一行 trace_spans（step、状态、耗时、模型 / prompt 版本、输入输出摘要、错误）。
"""
import time
import uuid

from . import db


def new_trace_id() -> str:
    return "tr_" + uuid.uuid4().hex[:12]


def _shorten(text, limit: int = 300) -> str | None:
    if text is None:
        return None
    return str(text).replace("\n", " ")[:limit]


class Span:
    """一个步骤的计时器。

    用法：
        with Span(trace_id, "intent", account_id=..., model=...) as s:
            ...
            s.ok("意图=create_todo")
    块内抛异常时自动记为 error。也可以不用 with，手动调用 s.ok()/s.fail() 后 s.close()。
    """

    def __init__(self, trace_id, step, *, name=None, account_id=None, session_id=None,
                 model=None, prompt_version=None, input_summary=None, started_at=None):
        self.trace_id = trace_id
        self.step = step
        self.name = name
        self.account_id = account_id
        self.session_id = session_id
        self.model = model
        self.prompt_version = prompt_version
        self.input_summary = _shorten(input_summary)
        self.status = "ok"
        self.latency_ms = None
        self.output_summary = None
        self.error = None
        self._start = started_at or time.perf_counter()  # 可传入更早的时刻，记录真实耗时

    def ok(self, output_summary=None):
        self.output_summary = _shorten(output_summary)
        return self

    def fail(self, error):
        self.status = "error"
        self.error = _shorten(error, 500)
        return self

    def close(self):
        """写入数据库；重复调用只写一次。"""
        if self.latency_ms is not None:
            return
        self.latency_ms = int((time.perf_counter() - self._start) * 1000)
        with db.db() as conn:
            conn.execute(
                "INSERT INTO trace_spans (trace_id, account_id, session_id, step, name, status,"
                " latency_ms, model, prompt_version, input_summary, output_summary, error, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (self.trace_id, self.account_id, self.session_id, self.step, self.name, self.status,
                 self.latency_ms, self.model, self.prompt_version, self.input_summary,
                 self.output_summary, self.error, db.now()),
            )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc is not None:
            self.fail(f"{exc_type.__name__}: {exc}")
        self.close()
        return False


def list_traces(account_id: str | None = None, limit: int = 20, span_limit: int = 2000) -> list[dict]:
    """按 trace 聚合，最近的在前。每个 trace：spans（时间正序）、status、steps、summary。"""
    with db.db() as conn:
        if account_id:
            rows = conn.execute(
                "SELECT * FROM trace_spans WHERE account_id=? ORDER BY id DESC LIMIT ?",
                (account_id, span_limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM trace_spans ORDER BY id DESC LIMIT ?", (span_limit,)
            ).fetchall()

    grouped: dict[str, dict] = {}  # 查询倒序 + dict 保序 → 最新的 trace 在前
    for row in rows:
        item = dict(row)
        trace = grouped.setdefault(item["trace_id"], {
            "trace_id": item["trace_id"],
            "account_id": item["account_id"],
            "session_id": item["session_id"],
            "created_at": item["created_at"],
            "status": "ok",
            "spans": [],
        })
        trace["spans"].append(item)
        if item["status"] == "error":
            trace["status"] = "error"

    traces = list(grouped.values())[:limit]
    for trace in traces:
        trace["spans"].reverse()
        trace["created_at"] = trace["spans"][0]["created_at"]
        trace["steps"] = [span["step"] for span in trace["spans"]]
        trace["summary"] = trace["spans"][0].get("input_summary") or ""  # 首个 span 的输入即用户消息
    return traces
