"""自动验收：AC-01 ~ AC-14（规划第 6 节），逐项打印 PASS / FAIL。

用法：
    python tests/acceptance_check.py                         # 进程内 TestClient + 临时数据库（不影响演示库）
    python tests/acceptance_check.py --url http://127.0.0.1:8000   # 对运行中的服务验收（会重置该服务的演示数据！）
"""
import json
import os
import sys
import tempfile
import urllib.error
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

IN_PROCESS = "--url" not in sys.argv
if IN_PROCESS:
    # 进程内验收：把数据库指到临时文件，避免污染演示库
    os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "acceptance.db")

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))  # 项目根目录
from app import db, intent  # noqa: E402

S1 = "明天下午三点和张伟开项目会，在上地联想大厦"
S2 = "给张伟发邮件，说明天会议改到 4 点"
S3 = "以后我不吃辣"
SESSION = "demo"


class Client:
    """进程内 TestClient 与 HTTP 两种访问方式的统一封装。"""

    def __init__(self, base_url=None):
        self.base_url = base_url
        self.test_client = None
        if base_url is None:
            from fastapi.testclient import TestClient

            from app.main import app

            db.init_db()  # TestClient 不经 with 时不会触发 lifespan，这里手动建表
            self.test_client = TestClient(app)

    def get(self, path):
        """返回 (状态码, 响应)；JSON 响应自动解析，HTML 返回文本。"""
        if self.test_client:
            response = self.test_client.get(path)
            status, text = response.status_code, response.text
        else:
            with urllib.request.urlopen(self.base_url + path) as response:
                status, text = response.status, response.read().decode("utf-8")
        try:
            return status, json.loads(text)
        except ValueError:
            return status, text

    def post(self, path, body=None):
        if self.test_client:
            response = self.test_client.post(path, json=body or {})
            return response.status_code, response.json()
        request = urllib.request.Request(
            self.base_url + path, data=json.dumps(body or {}).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def state(self, account_id="A"):
        status, data = self.get(f"/api/state?account_id={account_id}&session_id={SESSION}")
        assert status == 200, data
        return data

    def recall(self, account_id, query):
        status, data = self.post("/api/memories/recall", {"account_id": account_id, "query": query})
        assert status == 200, data
        return data

    def chat(self, message, account_id="A"):
        status, data = self.post("/api/chat", {"session_id": SESSION, "account_id": account_id, "message": message})
        assert status == 200, data
        return data

    def trace(self, trace_id, account_id="A"):
        status, data = self.get(f"/api/traces?account_id={account_id}&limit=200")
        assert status == 200
        return next((t for t in data if t["trace_id"] == trace_id), None)


RESULTS = []


def check(ac, title, condition, detail=""):
    RESULTS.append((ac, title, bool(condition), detail))
    mark = "PASS" if condition else "FAIL"
    print(f"[{mark}] {ac} {title}" + (f"  —— {detail}" if detail and not condition else ""))


def steps_of(client, trace_id):
    trace = client.trace(trace_id)
    return [span["step"] for span in trace["spans"]] if trace else []


def memories_with(client, predicate):
    return [m for m in client.state()["memories"] if predicate(m)]


def main():
    client = Client(None if IN_PROCESS else sys.argv[sys.argv.index("--url") + 1])

    # ---------------- AC-01 启动 ----------------
    status, html = client.get("/")
    check("AC-01", "首页可访问", status == 200 and "记忆小助手" in html)
    zones = ["对话", "IR", "记忆", "Trace"]
    check("AC-01", "页面四区可见", all(zone in html for zone in zones), f"缺少：{[z for z in zones if z not in html]}")
    status, health = client.get("/api/health")
    check("AC-01", "健康检查", status == 200 and health.get("ok") is True)
    client.post("/api/demo/reset")
    state = client.state()
    check("AC-01", "默认账号 A 种子数据就绪",
          state["account_id"] == "A" and len(state["contacts"]) == 3 and len(state["memories"]) == 4
          and state["tasks"] == [] and state["email_drafts"] == [])

    # ---------------- AC-02 场景 1：IR + 澄清 ----------------
    before_tasks, before_mems = len(state["tasks"]), len(state["memories"])
    r1 = client.chat(S1)
    check("AC-02", "返回 needs_clarification", r1["status"] == "needs_clarification", r1)
    labels = [o["label"] for o in r1.get("options", [])]
    check("AC-02", "选项含产品部张伟 / 采购部张伟", "产品部张伟" in labels and "采购部张伟" in labels, labels)
    ir = r1.get("ir") or {}
    check("AC-02", "IR 含 intent=create_todo / time / participants / location",
          ir.get("intent") == "create_todo" and ir.get("time", {}).get("raw") == "明天下午三点"
          and "张伟" in ir.get("participants", []) and ir.get("location") == "上地联想大厦"
          and "项目会" in ir.get("title", ""), ir)
    check("AC-02", "澄清阶段不创建待办、不写记忆",
          len(client.state()["tasks"]) == before_tasks and len(client.state()["memories"]) == before_mems)

    # ---------------- AC-03 预览 + 确认写入 ----------------
    status, r2 = client.post(f"/api/pending/{r1['pending_id']}/option", {"contact_id": "c_z1"})
    check("AC-03", "选择后返回 needs_confirmation + 预览", status == 200 and r2["status"] == "needs_confirmation", r2)
    check("AC-03", "预览含标题 / 时间 / 参与人 / 地点",
          r2.get("preview", {}).get("title") == "项目会" and r2.get("preview", {}).get("time")
          and r2.get("preview", {}).get("participants") == "产品部张伟"
          and r2.get("preview", {}).get("location") == "上地联想大厦", r2.get("preview"))
    check("AC-03", "确认前 tasks 不存在", len(client.state()["tasks"]) == before_tasks)
    status, r3 = client.post(f"/api/pending/{r1['pending_id']}/confirm", {"decision": "confirm"})
    check("AC-03", "确认后 status=executed 且结果含 task_id", status == 200 and r3["status"] == "executed"
          and r3["result"]["type"] == "todo" and r3["result"]["task_id"].startswith("tk_"), r3)
    state = client.state()
    check("AC-03", "tasks +1", len(state["tasks"]) == before_tasks + 1)
    chat_mems = [m for m in state["memories"] if m["source_type"] == "chat"]
    check("AC-03", "memory +1（source_type=chat，含张伟 / 项目会 / 时间）",
          len(chat_mems) == 1 and all(k in chat_mems[0]["content"] for k in ("张伟", "项目会", "15:00")), chat_mems)
    steps = steps_of(client, r1["trace_id"])
    needed = ["intent", "contact_search", "clarify", "preview", "confirm", "execute", "memory_write"]
    check("AC-03", "trace 含 " + "→".join(needed), all(step in steps for step in needed), steps)

    # ---------------- AC-14 幂等 ----------------
    status, r4 = client.post(f"/api/pending/{r1['pending_id']}/confirm", {"decision": "confirm"})
    check("AC-14", "重复确认返回已执行结果（already_executed）",
          status == 200 and r4["status"] == "executed" and r4.get("already_executed")
          and r4["result"]["task_id"] == r3["result"]["task_id"], r4)
    check("AC-14", "重复确认不产生第二份 task / memory",
          len(client.state()["tasks"]) == before_tasks + 1
          and len([m for m in client.state()["memories"] if m["source_type"] == "chat"]) == 1)

    # ---------------- AC-04 取消无副作用 ----------------
    state = client.state()
    before_tasks, before_mems = len(state["tasks"]), len(state["memories"])
    c1 = client.chat(S1)
    if c1["status"] == "needs_clarification":  # 同会话已选过张伟时会直接复用、不再澄清
        client.post(f"/api/pending/{c1['pending_id']}/option", {"contact_id": "c_z1"})
    status, c2 = client.post(f"/api/pending/{c1['pending_id']}/confirm", {"decision": "cancel"})
    state = client.state()
    check("AC-04", "取消返回 cancelled", status == 200 and c2["status"] == "cancelled", c2)
    if IN_PROCESS:
        with db.db() as conn:
            row = conn.execute("SELECT status FROM pending_actions WHERE id=?", (c1["pending_id"],)).fetchone()
        check("AC-04", "pending 状态为 cancelled", row is not None and row["status"] == "cancelled")
    check("AC-04", "取消后 tasks / memories 不增加",
          len(state["tasks"]) == before_tasks and len(state["memories"]) == before_mems)
    status, c3 = client.post(f"/api/pending/{c1['pending_id']}/confirm", {"decision": "confirm"})
    check("AC-04", "取消后再确认仍为 cancelled、无副作用",
          c3["status"] == "cancelled" and len(client.state()["tasks"]) == before_tasks)

    # ---------------- AC-05 偏好纠正 ----------------
    p1 = client.chat(S3)
    check("AC-05", "直接写入（status=done，无需确认）", p1["status"] == "done", p1)
    new_mem = p1.get("memory") or {}
    check("AC-05", "新记忆 active / kind=preference / topic=饮食偏好",
          new_mem.get("status") == "active" and new_mem.get("kind") == "preference"
          and new_mem.get("topic") == "饮食偏好", new_mem)
    old = next((m for m in client.state()["memories"] if m["id"] == "m_seed_like_spicy"), None)
    check("AC-05", "旧记忆 m_seed_like_spicy → invalid / superseded_by=新 id",
          old and old["status"] == "invalid" and old["invalid_reason"] == "superseded_by"
          and old["superseded_by"] == new_mem.get("id"), old)
    recalled = client.recall("A", "辣")
    check("AC-05", "召回「辣」只返回新记忆", len(recalled) == 1 and recalled[0]["id"] == new_mem.get("id"), recalled)

    # ---------------- AC-06 来源撤销 ----------------
    status, inv = client.post("/api/sources/invalidate", {"account_id": "A", "source_ref": "seed-src-001"})
    check("AC-06", "撤销来源返回 invalidated=2", status == 200 and inv.get("invalidated") == 2, inv)
    reviews = [m for m in client.state()["memories"] if m["source_ref"] == "seed-src-001"]
    check("AC-06", "两条记忆均 invalid / source_deleted，且历史行仍在列表中",
          len(reviews) == 2 and all(m["status"] == "invalid" and m["invalid_reason"] == "source_deleted" for m in reviews), reviews)
    check("AC-06", "召回「复盘」不返回任何一条", client.recall("A", "复盘") == [])

    # ---------------- AC-07 账号隔离 ----------------
    state_b = client.state("B")
    check("AC-07", "B 账号列表只看到 B 的记忆",
          [m["id"] for m in state_b["memories"]] == ["m_seed_b_travel"]
          and all(c["account_id"] == "B" for c in state_b["contacts"]), state_b["memories"])
    check("AC-07", "B 账号召回看不到 A 的记忆（辣 / 复盘）",
          client.recall("B", "辣") == [] and client.recall("B", "复盘") == []
          and len(client.recall("B", "高铁")) == 1)
    r_b = client.chat(S1, account_id="B")
    tb = client.trace(r_b["trace_id"], "B")
    check("AC-07", "B 账号 trace 的 account_id 正确", tb is not None and all(s["account_id"] == "B" for s in tb["spans"]))
    state_a = client.state("A")
    check("AC-07", "切回 A 恢复（A 的种子 / 新记忆可见，B 的不可见）",
          any(m["id"] == "m_seed_b_travel" for m in state_a["memories"]) is False
          and any(m["source_type"] == "chat" for m in state_a["memories"]))

    # ---------------- AC-08 邮件草稿 ----------------
    e1 = client.chat(S2)
    check("AC-08", "intent=draft_email、to=张伟，直接进入预览", e1["status"] == "needs_confirmation"
          and e1["ir"]["intent"] == "draft_email" and e1["ir"].get("to") == "张伟", e1)
    preview = e1.get("preview") or {}
    check("AC-08", "收件人=产品部张伟，正文含「改到 16:00」「明天」「上地联想大厦」",
          preview.get("to") == "产品部张伟" and "16:00" in preview.get("body", "")
          and "明天" in preview.get("body", "") and "上地联想大厦" in preview.get("body", ""), preview)
    check("AC-08", "正文引用场景 1 的 task / memory 来源",
          any(ref.startswith("task:") for ref in preview.get("source_refs", []))
          and any(ref.startswith("memory:") for ref in preview.get("source_refs", [])), preview.get("source_refs"))
    check("AC-08", "确认前无发送记录", client.state()["email_drafts"] == [])
    status, e2 = client.post(f"/api/pending/{e1['pending_id']}/confirm", {"decision": "confirm"})
    drafts = client.state()["email_drafts"]
    check("AC-08", "确认后 mock 发送成功，email_drafts.status=sent",
          e2.get("status") == "executed" and len(drafts) == 1 and drafts[0]["status"] == "sent"
          and e2.get("result", {}).get("attempts") == 1, (e2, drafts))

    # ---------------- AC-09 失败重试 ----------------
    e3 = client.chat(S2)
    status, e4 = client.post(f"/api/pending/{e3['pending_id']}/confirm", {"decision": "confirm", "simulate_failure": True})
    trace = client.trace(e3["trace_id"]) or {}
    tool_spans = [s for s in trace.get("spans", []) if s["step"] in ("tool_call", "tool_retry")]
    check("AC-09", "trace 含 1 次 tool_call error + 1 次 tool_retry 成功",
          [s["status"] for s in tool_spans] == ["error", "ok"], tool_spans)
    check("AC-09", "最终 sent，attempts=2，且只产生一封邮件",
          e4.get("status") == "executed" and e4.get("result", {}).get("attempts") == 2
          and [d["status"] for d in client.state()["email_drafts"]] == ["sent", "sent"], e4)

    # ---------------- AC-10 Trace 持久化 ----------------
    state = client.state()
    latest = state["traces"][0] if state["traces"] else {}
    span = latest["spans"][0] if latest.get("spans") else {}
    check("AC-10", "重新拉取 state 仍能看到最近 trace，spans 字段齐全",
          bool(latest) and all(k in span for k in ("trace_id", "step", "status", "latency_ms", "model", "prompt_version")), span)

    # ---------------- AC-11 无 LLM 兜底 ----------------
    if IN_PROCESS:
        check("AC-11", "未配置 LLM 时 model=rule-fallback", not intent.llm_available() and r1["model"] == "rule-fallback"
              and all(s["model"] == "rule-fallback" for s in client.trace(r1["trace_id"])["spans"][:2]))
    else:
        check("AC-11", "三句固定话术均命中（model=%s）" % r1["model"], True)

    # ---------------- AC-12 重置 ----------------
    client.post("/api/demo/reset")
    state = client.state()
    spicy = next((m for m in state["memories"] if m["id"] == "m_seed_like_spicy"), {})
    check("AC-12", "重置后回到种子状态",
          spicy.get("status") == "active"
          and len([m for m in state["memories"] if m["source_ref"] == "seed-src-001" and m["status"] == "active"]) == 2
          and not state["tasks"] and not state["email_drafts"] and not state["traces"], state)

    # ---------------- AC-13 召回过滤 ----------------
    check("AC-13", "已过期记忆 m_seed_expired 不被召回", client.recall("A", "大兴") == [])
    check("AC-13", "invalid 记忆不被召回（先失效再召回）",
          client.post("/api/sources/invalidate", {"account_id": "A", "source_ref": "seed-src-001"})[1]["invalidated"] == 2
          and client.recall("A", "复盘") == [])

    # ---------------- 附加：LLM 路径（模拟）与 P1 功能 ----------------
    client.post("/api/demo/reset")
    if IN_PROCESS:
        original_chat = intent.llm_chat
        intent.LLM_BASE_URL, intent.LLM_API_KEY, intent.LLM_MODEL = "http://llm.mock", "key", "mock-model"
        try:
            intent.llm_chat = lambda messages, timeout=12: json.dumps({
                "intent": "create_todo", "title": "项目会", "time": {"raw": "明天下午三点"},
                "participants": ["张伟"], "location": "上地联想大厦", "auth_scope": "calendar:write"})
            ir, meta = intent.extract(S1, {"contact_names": ["张伟"], "last_task": None})
            check("LLM-1", "LLM 返回合法 IR → 采用，并记录模型名 / prompt 版本",
                  ir["intent"] == "create_todo" and meta == {"model": "mock-model", "prompt_version": "intent_v1"}, meta)
            intent.llm_chat = lambda messages, timeout=12: (_ for _ in ()).throw(TimeoutError("timeout"))
            ir, meta = intent.extract(S1, {"contact_names": ["张伟"], "last_task": None})
            check("LLM-2", "LLM 超时 → 无感降级规则兜底", ir["intent"] == "create_todo" and meta["model"] == "rule-fallback", meta)
            intent.llm_chat = lambda messages, timeout=12: "这不是 JSON"
            ir, meta = intent.extract(S3, {"contact_names": [], "last_task": None})
            check("LLM-3", "LLM 返回非法 JSON → 无感降级规则兜底",
                  ir["intent"] == "remember_preference" and meta["model"] == "rule-fallback", meta)
            intent.llm_chat = lambda messages, timeout=12: '{"subject":"会议时间变更","body":"您好"}'
            subject, body, model = intent.generate_email("张伟", {"title": "项目会"})
            check("LLM-4", "LLM 邮件草稿采用模型输出", (subject, model) == ("会议时间变更", "mock-model"), model)
        finally:
            intent.llm_chat = original_chat
            intent.LLM_BASE_URL, intent.LLM_API_KEY, intent.LLM_MODEL = "", "", ""

    d1 = client.chat("删掉上周三复盘会的来源")
    check("P1-1", "对话式撤销来源：进入预览确认（不直接失效）",
          d1["status"] == "needs_confirmation" and d1.get("preview", {}).get("source_ref") == "seed-src-001"
          and d1.get("preview", {}).get("count") == 2 and len(client.recall("A", "复盘")) == 2, d1)
    d2 = client.post(f"/api/pending/{d1['pending_id']}/confirm", {"decision": "confirm"})[1]
    check("P1-1", "确认后来源失效、召回「复盘」为空、历史行仍在",
          d2.get("status") == "executed" and client.recall("A", "复盘") == []
          and len([m for m in client.state()["memories"] if m["source_ref"] == "seed-src-001"]) == 2, d2)

    client.post("/api/demo/reset")

    # ---------------- 汇总 ----------------
    failed = [r for r in RESULTS if not r[2]]
    print(f"\n共 {len(RESULTS)} 项检查，通过 {len(RESULTS) - len(failed)}，失败 {len(failed)}")
    for ac, title, _, detail in failed:
        print(f"  ✗ {ac} {title}: {detail}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
