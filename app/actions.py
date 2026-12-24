"""用例编排：澄清 / 预览 / 确认 / 取消 / 执行（待办、邮件）/ 记忆纠正 / 来源失效。

约束：
- 所有写操作只在「确认」后发生；取消没有任何副作用；同一 pending 重复确认幂等。
- 同名联系人先澄清；澄清阶段不创建待办、不写记忆。
- LLM 只负责理解与措辞；联系人解析、权限范围、状态流转、写入与失效全部在这里确定性完成。
"""
import json
import time
import uuid
from datetime import date

from . import db, intent
from .memory_sdk import MemorySDK
from .trace import Span, list_traces, new_trace_id

sdk = MemorySDK()

HELP_REPLY = ("我目前支持四类指令：\n"
              "① 创建待办：例如「明天下午三点和张伟开项目会，在上地联想大厦」\n"
              "② 起草邮件：例如「给张伟发邮件，说明天会议改到 4 点」\n"
              "③ 记住偏好：例如「以后我不吃辣」\n"
              "④ 撤销来源：例如「删掉上周三复盘会的来源」")
ACTIVE_STATUSES = ("needs_clarification", "needs_confirmation")
# 只供服务端使用的 ir_json 内部字段，不返回给前端
INTERNAL_KEYS = ("options", "preview", "contact_ids", "participants_resolved",
                 "selected_option", "message_id", "result")


class MockToolError(Exception):
    """模拟工具调用失败（用于演示失败重试）。"""


# ====================== 小工具 ======================
def new_id(prefix: str) -> str:
    return prefix + uuid.uuid4().hex[:10]


def contact_label(contact: dict) -> str:
    """产品部张伟 / 王强。"""
    department = contact.get("department") or ""
    return f"{department}{contact['name']}"


def public_ir(ir: dict) -> dict:
    return {key: value for key, value in ir.items() if key not in INTERNAL_KEYS}


def fmt_time(iso: str | None) -> str:
    """2026-12-24T15:00:00+08:00 → 2026-12-24 15:00。"""
    moment = db.parse_iso(iso)
    return moment.strftime("%Y-%m-%d %H:%M") if moment else "未指定"


def relative_day(day: date) -> str:
    offset = (day - db.now_dt().date()).days
    names = {0: "今天", 1: "明天", 2: "后天"}
    return names.get(offset, f"{day.month}月{day.day}日")


def _get(obj, *keys):
    for key in keys:
        if not isinstance(obj, dict):
            return None
        obj = obj.get(key)
    return obj


# ====================== 消息 ======================
def add_message(account_id, session_id, role, content) -> str:
    message_id = new_id("msg_")
    with db.db() as conn:
        conn.execute(
            "INSERT INTO messages (id, account_id, session_id, role, content, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (message_id, account_id, session_id, role, content, db.now()),
        )
    return message_id


def list_messages(account_id, session_id, limit=200) -> list[dict]:
    with db.db() as conn:
        rows = conn.execute(
            "SELECT * FROM messages WHERE account_id=? AND session_id=? ORDER BY rowid DESC LIMIT ?",
            (account_id, session_id, limit),
        ).fetchall()
    return [dict(row) for row in reversed(rows)]


# ====================== 联系人 ======================
def list_contacts(account_id) -> list[dict]:
    with db.db() as conn:
        rows = conn.execute("SELECT * FROM contacts WHERE account_id=? ORDER BY rowid", (account_id,)).fetchall()
    return [dict(row) for row in rows]


def get_contacts(account_id, contact_ids) -> list[dict]:
    """按 id 批量取联系人，保持传入顺序。"""
    if not contact_ids:
        return []
    marks = ", ".join("?" for _ in contact_ids)
    with db.db() as conn:
        rows = conn.execute(
            f"SELECT * FROM contacts WHERE account_id=? AND id IN ({marks})", [account_id, *contact_ids]
        ).fetchall()
    by_id = {row["id"]: dict(row) for row in rows}
    return [by_id[contact_id] for contact_id in contact_ids if contact_id in by_id]


def find_contacts(account_id, name) -> list[dict]:
    with db.db() as conn:
        rows = conn.execute(
            "SELECT * FROM contacts WHERE account_id=? AND name=? COLLATE NOCASE", (account_id, name.strip())
        ).fetchall()
    return [dict(row) for row in rows]


def last_selected_contact(account_id, session_id, candidate_ids=None) -> str | None:
    """本会话最近一次「已执行」的 pending 所选中的联系人；给了候选则必须是候选之一。"""
    sql = ("SELECT selected_option FROM pending_actions WHERE account_id=? AND session_id=?"
           " AND status='executed' AND selected_option IS NOT NULL")
    args = [account_id, session_id]
    if candidate_ids:
        marks = ", ".join("?" for _ in candidate_ids)
        sql += f" AND selected_option IN ({marks})"
        args += candidate_ids
    with db.db() as conn:
        rows = conn.execute(sql + " ORDER BY rowid DESC LIMIT 1", args).fetchall()
    return rows[0]["selected_option"] if rows else None


def resolve_contact(account_id, session_id, name) -> tuple[dict | None, list[dict], str]:
    """按姓名找联系人，返回 (确定的联系人, 同名候选, 方式)。

    同名时优先复用本会话已确认过的人选（场景 2 直接复用场景 1 选过的张伟），
    否则交给用户澄清。
    """
    candidates = find_contacts(account_id, name)
    if len(candidates) == 1:
        return candidates[0], [], "unique"
    if not candidates:
        return None, [], "not_found"
    chosen = last_selected_contact(account_id, session_id, [c["id"] for c in candidates])
    if chosen:
        return next(c for c in candidates if c["id"] == chosen), [], "session"
    return None, candidates, "ambiguous"


# ====================== pending_actions ======================
def create_pending(account_id, session_id, trace_id, message_id, kind, ir, status) -> dict:
    pending = {
        "id": new_id("pa_"), "account_id": account_id, "session_id": session_id, "trace_id": trace_id,
        "type": kind, "ir": {"options": [], "preview": None, **ir, "message_id": message_id},
        "status": status, "selected_option": None, "created_at": db.now(),
    }
    with db.db() as conn:
        conn.execute(
            "INSERT INTO pending_actions (id, account_id, session_id, trace_id, type, ir_json, status,"
            " selected_option, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (pending["id"], account_id, session_id, trace_id, kind,
             json.dumps(pending["ir"], ensure_ascii=False), status, None, pending["created_at"]),
        )
    return pending


def _pending_from_row(row) -> dict:
    pending = dict(row)
    pending["ir"] = json.loads(pending["ir_json"])
    return pending


def load_pending(pending_id) -> dict | None:
    with db.db() as conn:
        row = conn.execute("SELECT * FROM pending_actions WHERE id=?", (pending_id,)).fetchone()
    return _pending_from_row(row) if row else None


def save_pending(pending) -> None:
    with db.db() as conn:
        conn.execute(
            "UPDATE pending_actions SET ir_json=?, status=?, selected_option=? WHERE id=?",
            (json.dumps(pending["ir"], ensure_ascii=False), pending["status"],
             pending["selected_option"], pending["id"]),
        )


def active_pending(account_id, session_id) -> dict | None:
    """本会话最近一个尚未终结（待澄清 / 待确认）的操作。"""
    with db.db() as conn:
        row = conn.execute(
            "SELECT * FROM pending_actions WHERE account_id=? AND session_id=? AND status IN (?, ?)"
            " ORDER BY rowid DESC LIMIT 1",
            (account_id, session_id, *ACTIVE_STATUSES),
        ).fetchone()
    return to_public_pending(_pending_from_row(row)) if row else None


def to_public_pending(pending) -> dict:
    ir = pending["ir"]
    return {
        "id": pending["id"], "type": pending["type"], "status": pending["status"],
        "trace_id": pending["trace_id"], "created_at": pending["created_at"],
        "selected_option": pending["selected_option"],
        "ir": public_ir(ir),
        "options": ir.get("options") or [] if pending["status"] == "needs_clarification" else [],
        "preview": ir.get("preview"),
        "result": ir.get("result"),
    }


def cancel_stale_pendings(account_id, session_id) -> None:
    """用户发起新消息时，自动取消本会话里尚未确认的操作（在各自的 trace 里留痕）。"""
    with db.db() as conn:
        rows = conn.execute(
            "SELECT id, trace_id FROM pending_actions WHERE account_id=? AND session_id=? AND status IN (?, ?)",
            (account_id, session_id, *ACTIVE_STATUSES),
        ).fetchall()
        for row in rows:
            conn.execute("UPDATE pending_actions SET status='cancelled' WHERE id=?", (row["id"],))
    for row in rows:
        Span(row["trace_id"], "confirm", name="auto_cancel", account_id=account_id, session_id=session_id
             ).ok("用户发起新消息，未确认的操作自动取消").close()


# ====================== 上下文 ======================
def build_context(account_id, session_id) -> dict:
    """抽取 IR / 生成预览时可能用到的确定性上下文。"""
    return {
        "account_id": account_id,
        "session_id": session_id,
        "contact_names": [c["name"] for c in list_contacts(account_id)],
        "last_task": latest_task(account_id, session_id),
    }


def latest_task(account_id, session_id) -> dict | None:
    """最近的待办：优先本会话里创建的，其次该账号下任意一条。"""
    with db.db() as conn:
        row = conn.execute(
            "SELECT t.* FROM tasks t WHERE t.account_id=? AND t.source_ref IN"
            " (SELECT id FROM messages WHERE session_id=? AND role='user') ORDER BY t.rowid DESC LIMIT 1",
            (account_id, session_id),
        ).fetchone()
        if not row:
            row = conn.execute(
                "SELECT * FROM tasks WHERE account_id=? ORDER BY rowid DESC LIMIT 1", (account_id,)
            ).fetchone()
    return dict(row) if row else None


def task_memory(account_id, task) -> dict | None:
    """待办确认时写入的记忆与 task 共用同一个 source_ref（用户消息 id）。"""
    if not task or not task.get("source_ref"):
        return None
    with db.db() as conn:
        row = conn.execute(
            "SELECT * FROM memories WHERE account_id=? AND source_ref=? AND kind='event'"
            " ORDER BY rowid DESC LIMIT 1",
            (account_id, task["source_ref"]),
        ).fetchone()
    return dict(row) if row else None


# ====================== /api/chat ======================
def chat(session_id, account_id, message) -> dict:
    trace_id = new_trace_id()
    message_id = add_message(account_id, session_id, "user", message)
    cancel_stale_pendings(account_id, session_id)
    context = build_context(account_id, session_id)

    started = time.perf_counter()
    ir, meta = intent.extract(message, context)
    Span(trace_id, "intent", started_at=started, account_id=account_id, session_id=session_id,
         model=meta["model"], prompt_version=meta["prompt_version"], input_summary=message
         ).ok(f"intent={ir['intent']}").close()
    Span(trace_id, "ir", account_id=account_id, session_id=session_id,
         model=meta["model"], prompt_version=meta["prompt_version"], input_summary=message
         ).ok(json.dumps(ir, ensure_ascii=False)).close()

    handler = {
        "create_todo": handle_create_todo,
        "draft_email": handle_draft_email,
        "remember_preference": handle_remember_preference,
        "delete_source": handle_delete_source,
    }.get(ir["intent"])
    response = handler(trace_id, account_id, session_id, message_id, ir, context) if handler else {
        "status": "done", "reply": HELP_REPLY, "ir": ir, "pending_id": None, "options": [], "preview": None,
    }
    add_message(account_id, session_id, "assistant", response["reply"])
    response.update(trace_id=trace_id, message_id=message_id, model=meta["model"])
    return response


def handle_create_todo(trace_id, account_id, session_id, message_id, ir, context) -> dict:
    names = list(dict.fromkeys(ir.get("participants") or []))
    with Span(trace_id, "contact_search", account_id=account_id, session_id=session_id,
              input_summary="、".join(names) or "（未提到参与人）") as span:
        resolved, candidates, missing = [], [], []
        for name in names:
            contact, same_name, _ = resolve_contact(account_id, session_id, name)
            if contact:
                resolved.append(contact)
            elif same_name:
                candidates.extend(c for c in same_name if c["id"] not in {x["id"] for x in candidates})
            else:
                missing.append(name)
        span.ok(f"已定位 {len(resolved)} 人；同名候选 {len(candidates)} 人；未找到 {len(missing)} 人")

    if candidates:
        return ask_clarification(trace_id, account_id, session_id, message_id, ir, "create_todo", candidates, resolved)
    if missing:
        return {"status": "error", "reply": f"通讯录里没有找到「{'、'.join(missing)}」，请先添加联系人再试。",
                "ir": ir, "pending_id": None, "options": [], "preview": None}

    pending = create_pending(account_id, session_id, trace_id, message_id, "create_todo",
                             {**ir, "contact_ids": [c["id"] for c in resolved]}, "needs_confirmation")
    preview = build_preview("create_todo", pending["ir"], resolved, context)
    return finish_preview(pending, preview)


def handle_draft_email(trace_id, account_id, session_id, message_id, ir, context) -> dict:
    name = ir.get("to")
    with Span(trace_id, "contact_search", account_id=account_id, session_id=session_id,
              input_summary=name or "（未指定收件人）") as span:
        contact, candidates = None, []
        if name:
            contact, candidates, _ = resolve_contact(account_id, session_id, name)
        else:
            chosen = last_selected_contact(account_id, session_id)
            contacts = get_contacts(account_id, [chosen]) if chosen else []
            contact = contacts[0] if contacts else None
        span.ok(f"收件人={contact_label(contact)}" if contact
                else f"同名候选 {len(candidates)} 人" if candidates else "未找到")

    if candidates:
        return ask_clarification(trace_id, account_id, session_id, message_id, ir, "draft_email", candidates)
    if not contact:
        reply = f"没有找到收件人「{name}」，请确认通讯录中的姓名。" if name else "请问邮件发给谁？"
        return {"status": "error", "reply": reply, "ir": ir, "pending_id": None, "options": [], "preview": None}

    pending = create_pending(account_id, session_id, trace_id, message_id, "draft_email",
                             {**ir, "contact_ids": [contact["id"]]}, "needs_confirmation")
    preview = build_preview("draft_email", pending["ir"], [contact], context)
    return finish_preview(pending, preview)


def handle_remember_preference(trace_id, account_id, session_id, message_id, ir, context) -> dict:
    content, topic = ir.get("content") or "", ir.get("topic") or "其他"
    if not content:
        return {"status": "error", "reply": "我没听清要记住什么，请换个说法，例如「以后我不吃辣」。",
                "ir": ir, "pending_id": None, "options": [], "preview": None}

    with Span(trace_id, "memory_search", account_id=account_id, session_id=session_id, input_summary=topic) as span:
        existing = sdk.list_active_by_topic(account_id, topic)
        span.ok(f"主题「{topic}」下已有 {len(existing)} 条有效记忆")

    with Span(trace_id, "memory_write", account_id=account_id, session_id=session_id) as span:
        memory = sdk.write(account_id, content, "preference", "chat", message_id, topic=topic)
        span.ok(f"{memory['id']}：{content}")

    superseded = sdk.supersede_topic(account_id, topic, memory["id"])
    if superseded:
        with Span(trace_id, "memory_invalidate", account_id=account_id, session_id=session_id) as span:
            span.ok(f"{', '.join(m['id'] for m in superseded)} → superseded_by {memory['id']}")

    reply = f"已记住：{content}（主题：{topic}）。"
    if superseded:
        reply += f"已用新偏好替换 {len(superseded)} 条旧记忆：{'、'.join(m['content'] for m in superseded)}。"
    return {"status": "done", "reply": reply, "ir": ir, "pending_id": None, "options": [], "preview": None,
            "memory": memory, "superseded": [m["id"] for m in superseded]}


def handle_delete_source(trace_id, account_id, session_id, message_id, ir, context) -> dict:
    """「删掉上周三复盘会的来源」：按关键词找到相关记忆 → 其来源 → 预览确认后整体失效。"""
    query = ir.get("query") or ""
    with Span(trace_id, "memory_search", account_id=account_id, session_id=session_id, input_summary=query) as span:
        found = sdk.recall(account_id, query) if query else []
        sources = sorted({m["source_ref"] for m in found})
        span.ok(f"命中 {len(found)} 条记忆，涉及来源 {len(sources)} 个")
    if not found:
        reply = f"没有找到与「{query}」相关且仍有效的记忆，无需撤销。"
        return {"status": "done", "reply": reply, "ir": ir, "pending_id": None, "options": [], "preview": None}
    if len(sources) > 1:
        reply = f"「{query}」涉及多个来源（{', '.join(sources)}），请在记忆面板中分别点击「撤销来源」。"
        return {"status": "done", "reply": reply, "ir": ir, "pending_id": None, "options": [], "preview": None}

    pending = create_pending(account_id, session_id, trace_id, message_id, "delete_source", ir, "needs_confirmation")
    preview = build_preview("delete_source", pending["ir"], found, context)
    return finish_preview(pending, preview)


def ask_clarification(trace_id, account_id, session_id, message_id, ir, kind, candidates, resolved=()) -> dict:
    """同名联系人 → 请用户选择。此阶段不创建待办、不写记忆。"""
    options = [{"contact_id": c["id"], "label": contact_label(c), "name": c["name"],
                "department": c["department"], "email": c["email"]} for c in candidates]
    pending = create_pending(account_id, session_id, trace_id, message_id, kind,
                             {**ir, "participants_resolved": [c["id"] for c in resolved], "options": options},
                             "needs_clarification")
    Span(trace_id, "clarify", name="contact", account_id=account_id, session_id=session_id
         ).ok(f"请在 {' / '.join(o['label'] for o in options)} 中选择").close()
    names = "、".join(dict.fromkeys(o["name"] for o in options))
    reply = f"发现 {len(options)} 个「{names}」，请问是{'还是'.join(o['label'] for o in options)}？"
    return {"status": "needs_clarification", "reply": reply, "ir": ir, "pending_id": pending["id"],
            "options": options, "preview": None}


# ====================== 预览 ======================
def build_preview(kind, ir, contacts, context) -> dict:
    if kind == "create_todo":
        return {
            "type": "todo", "title": ir["title"],
            "time": _get(ir, "time", "resolved"), "time_raw": _get(ir, "time", "raw"),
            "participants": "、".join(contact_label(c) for c in contacts),
            "location": ir.get("location"), "auth_scope": ir.get("auth_scope", "calendar:write"),
        }

    if kind == "delete_source":  # 这里的 contacts 参数传入的是命中的记忆列表
        source_ref = contacts[0]["source_ref"]
        same_source = [m for m in contacts if m["source_ref"] == source_ref]
        return {"type": "invalidate_source", "source_ref": source_ref,
                "source_type": same_source[0]["source_type"], "count": len(same_source),
                "contents": [m["content"] for m in same_source]}

    contact = contacts[0]
    task = context.get("last_task")
    new_time = db.parse_iso(_get(ir, "time", "resolved"))
    info = {"title": task["title"] if task else None, "location": task["location"] if task else None,
            "instruction": ir.get("instruction") or None, "original_time": None, "new_time": None}
    due = db.parse_iso(task["due_at"]) if task else None
    if due:
        info["original_time"] = f"{relative_day(due.date())}（{due.month}月{due.day}日）{due:%H:%M}"
    if new_time:
        same_day = bool(due and due.date() == new_time.date())
        info["new_time"] = f"{new_time:%H:%M}" if same_day or not due else f"{relative_day(new_time.date())} {new_time:%H:%M}"

    subject, body, model = intent.generate_email(contact["name"], info)
    source_refs = [f"task:{task['id']}"] if task else []
    memory = task_memory(context["account_id"], task)
    if memory:
        source_refs.append(f"memory:{memory['id']}")
    return {"type": "email", "to": contact_label(contact), "to_contact_id": contact["id"],
            "to_email": contact["email"], "subject": subject, "body": body,
            "source_refs": source_refs, "generated_by": model,
            "time": new_time.isoformat(timespec="seconds") if new_time else None}


def finish_preview(pending, preview) -> dict:
    """记录预览 span、落库 preview、返回待确认响应。"""
    ir = pending["ir"]
    ir["preview"] = preview
    pending["status"] = "needs_confirmation"
    save_pending(pending)

    summary = {"todo": lambda p: f"{p['title']} · {fmt_time(p['time'])}",
               "email": lambda p: p["subject"],
               "invalidate_source": lambda p: f"{p['source_ref']} × {p['count']}"}[preview["type"]](preview)
    Span(pending["trace_id"], "preview", name=pending["type"], account_id=pending["account_id"],
         session_id=pending["session_id"], model=preview.get("generated_by")).ok(summary).close()
    reply = preview_reply(preview)
    add_message(pending["account_id"], pending["session_id"], "assistant", reply)
    return {"status": "needs_confirmation", "reply": reply, "ir": public_ir(ir),
            "pending_id": pending["id"], "options": [], "preview": preview}


def preview_reply(preview) -> str:
    if preview["type"] == "todo":
        return ("请确认是否创建待办：\n"
                f"标题：{preview['title']}\n"
                f"时间：{fmt_time(preview['time'])}（{preview['time_raw']}）\n"
                f"参与人：{preview['participants'] or '无'}\n"
                f"地点：{preview['location'] or '未指定'}\n"
                "确认后才会写入待办和记忆。")
    if preview["type"] == "invalidate_source":
        items = "\n".join(f"· {content}" for content in preview["contents"])
        return (f"请确认是否撤销来源 {preview['source_ref']}（{preview['source_type']}），"
                f"其下 {preview['count']} 条有效记忆将失效（status=invalid，reason=source_deleted），历史行保留：\n{items}")
    return ("邮件草稿已生成，确认后才会「发送」（仅模拟）：\n"
            f"收件人：{preview['to']} <{preview['to_email']}>\n"
            f"主题：{preview['subject']}\n\n{preview['body']}")


# ====================== 澄清选择 ======================
def choose_option(pending_id, contact_id, account_id=None) -> dict | None:
    """用户在澄清中选定联系人 → 生成预览，进入待确认。返回 None 表示 pending 不存在。"""
    pending = load_pending(pending_id)
    if not pending:
        return None
    check_account(pending, account_id)
    if pending["status"] != "needs_clarification":
        raise ValueError("该操作不在待澄清状态，不能选择联系人")
    ir = pending["ir"]
    option = next((o for o in ir.get("options") or [] if o["contact_id"] == contact_id), None)
    if not option:
        raise ValueError("所选联系人不在候选项中")

    pending["selected_option"] = contact_id
    ir["selected_option"] = option
    ir["contact_ids"] = list(dict.fromkeys([*ir.get("participants_resolved", []), contact_id]))
    Span(pending["trace_id"], "clarify", name="user_select", account_id=pending["account_id"],
         session_id=pending["session_id"], input_summary=contact_id).ok(f"用户选择：{option['label']}").close()

    contacts = get_contacts(pending["account_id"], ir["contact_ids"])
    context = build_context(pending["account_id"], pending["session_id"])
    preview = build_preview(pending["type"], ir, contacts, context)
    return finish_preview(pending, preview)


# ====================== 确认 / 取消 ======================
def confirm(pending_id, decision, simulate_failure=False, account_id=None) -> dict | None:
    """确认 → 执行（写待办 / 发邮件）；取消 → 无副作用。同一 pending 重复调用幂等。"""
    pending = load_pending(pending_id)
    if not pending:
        return None
    check_account(pending, account_id)
    trace_id = pending["trace_id"]
    ir = pending["ir"]

    if pending["status"] == "executed":
        return {"status": "executed", "already_executed": True, "trace_id": trace_id, "result": ir.get("result")}
    if pending["status"] == "cancelled":
        return {"status": "cancelled", "already_cancelled": True, "trace_id": trace_id, "result": None}

    if decision == "cancel":
        with Span(trace_id, "confirm", name="cancel", account_id=pending["account_id"],
                  session_id=pending["session_id"]) as span:
            pending["status"] = "cancelled"
            save_pending(pending)
            span.ok("用户取消，未写入任何数据")
        reply = "已取消，未创建任何数据。"
        add_message(pending["account_id"], pending["session_id"], "assistant", reply)
        return {"status": "cancelled", "trace_id": trace_id, "result": None, "reply": reply}

    if pending["status"] != "needs_confirmation":
        raise ValueError("请先选择联系人，再确认")
    Span(trace_id, "confirm", name="confirm", account_id=pending["account_id"], session_id=pending["session_id"]
         ).ok(f"decision=confirm simulate_failure={simulate_failure}").close()

    result = execute(pending, simulate_failure)
    pending["status"] = "executed"
    ir["result"] = result
    save_pending(pending)
    reply = result_reply(result)
    add_message(pending["account_id"], pending["session_id"], "assistant", reply)
    return {"status": "executed", "trace_id": trace_id, "result": result, "reply": reply}


def execute(pending, simulate_failure) -> dict:
    """真正的写入：只在确认之后调用。"""
    ir, preview = pending["ir"], pending["ir"]["preview"]
    account_id, session_id, trace_id = pending["account_id"], pending["session_id"], pending["trace_id"]
    spans = {"account_id": account_id, "session_id": session_id}

    if pending["type"] == "create_todo":
        with Span(trace_id, "execute", name="create_todo", **spans) as span:
            task = insert_task(account_id, preview, ir["message_id"])
            span.ok(f"task={task['id']}")
        when = fmt_time(preview["time"])
        where = f"在{preview['location']}" if preview["location"] else ""
        content = f"用户将于{when}与{preview['participants'] or '相关人'}{where}开{preview['title']}"
        with Span(trace_id, "memory_write", **spans) as span:
            memory = sdk.write(account_id, content, "event", "chat", ir["message_id"])
            span.ok(f"{memory['id']}：{content}")
        return {"type": "todo", "task_id": task["id"], "title": preview["title"], "time": preview["time"],
                "participants": preview["participants"], "location": preview["location"],
                "memory_id": memory["id"]}

    if pending["type"] == "delete_source":
        with Span(trace_id, "memory_invalidate", name="source_deleted", input_summary=preview["source_ref"], **spans) as span:
            count = sdk.invalidate_source(account_id, preview["source_ref"], "source_deleted")
            span.ok(f"{preview['source_ref']} 失效 {count} 条")
        return {"type": "invalidate_source", "source_ref": preview["source_ref"], "invalidated": count}

    # draft_email：先模拟发送（可能失败 → 自动重试一次），成功后才落库
    attempts = 1
    call = Span(trace_id, "tool_call", name="send_email", input_summary=preview["to_email"], **spans)
    try:
        mock_send_email(fail=simulate_failure)
        call.ok(f"已发送至 {preview['to_email']}")
    except MockToolError as exc:
        call.fail(exc)
    finally:
        call.close()
    if call.status == "error":
        attempts += 1
        with Span(trace_id, "tool_retry", name="send_email", input_summary=preview["to_email"], **spans) as span:
            mock_send_email()
            span.ok(f"重试成功，已发送至 {preview['to_email']}")

    with Span(trace_id, "execute", name="draft_email", **spans) as span:
        draft = insert_email(account_id, preview, "sent")
        span.ok(f"email_draft={draft['id']} status=sent")
    return {"type": "email", "email_id": draft["id"], "to": preview["to"], "to_email": preview["to_email"],
            "subject": preview["subject"], "status": "sent", "attempts": attempts}


def mock_send_email(fail=False) -> None:
    """模拟邮件网关：睡 150ms 模拟网络耗时；fail=True 时抛出连接超时。"""
    time.sleep(0.15)
    if fail:
        raise MockToolError("模拟发送失败：邮件网关连接超时")


def insert_task(account_id, preview, source_ref) -> dict:
    task = {"id": new_id("tk_"), "account_id": account_id, "title": preview["title"], "due_at": preview["time"],
            "participants": preview["participants"], "location": preview["location"], "status": "todo",
            "created_at": db.now(), "source_ref": source_ref}
    with db.db() as conn:
        conn.execute(
            "INSERT INTO tasks (id, account_id, title, due_at, participants, location, status, created_at, source_ref)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", tuple(task.values()),
        )
    return task


def insert_email(account_id, preview, status) -> dict:
    draft = {"id": new_id("em_"), "account_id": account_id, "to_contact_id": preview["to_contact_id"],
             "to_email": preview["to_email"], "subject": preview["subject"], "body": preview["body"],
             "status": status, "source_refs": ",".join(preview["source_refs"]), "created_at": db.now()}
    with db.db() as conn:
        conn.execute(
            "INSERT INTO email_drafts (id, account_id, to_contact_id, to_email, subject, body, status,"
            " source_refs, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", tuple(draft.values()),
        )
    return draft


def result_reply(result) -> str:
    if result["type"] == "todo":
        return f"✅ 已创建待办「{result['title']}」（{fmt_time(result['time'])}），并写入 1 条记忆。"
    if result["type"] == "invalidate_source":
        return f"✅ 已撤销来源 {result['source_ref']}，{result['invalidated']} 条记忆失效（历史行保留）。"
    retry = f"（首次发送失败，重试 {result['attempts'] - 1} 次后成功）" if result["attempts"] > 1 else ""
    return f"✅ 邮件已模拟发送给 {result['to']} <{result['to_email']}>{retry}。"


def check_account(pending, account_id) -> None:
    if account_id and pending["account_id"] != account_id:
        raise ValueError("不能操作其他账号的待处理操作")


# ====================== 记忆：召回 / 来源失效 / 撤销授权 ======================
def recall_memories(account_id, session_id, query) -> list[dict]:
    with Span(new_trace_id(), "memory_search", account_id=account_id, session_id=session_id,
              input_summary=query) as span:
        found = sdk.recall(account_id, query)
        span.ok(f"命中 {len(found)} 条")
    return found


def invalidate_source(account_id, source_ref, reason="source_deleted", session_id=None) -> int:
    with Span(new_trace_id(), "memory_invalidate", account_id=account_id, session_id=session_id,
              input_summary=source_ref) as span:
        count = sdk.invalidate_source(account_id, source_ref, reason)
        span.ok(f"失效 {count} 条（{reason}）")
    return count


def revoke_memory(account_id, memory_id, session_id=None) -> dict:
    memory = sdk.revoke(account_id, memory_id)
    if not memory:
        raise ValueError("记忆不存在")
    with Span(new_trace_id(), "memory_invalidate", account_id=account_id, session_id=session_id,
              input_summary=memory_id) as span:
        span.ok(f"{memory_id} → revoked")
    return memory


# ====================== /api/state ======================
def state(account_id, session_id) -> dict:
    with db.db() as conn:
        accounts = [dict(row) for row in conn.execute("SELECT * FROM accounts ORDER BY rowid").fetchall()]
        tasks = [dict(row) for row in conn.execute(
            "SELECT * FROM tasks WHERE account_id=? ORDER BY rowid DESC", (account_id,)).fetchall()]
        drafts = [dict(row) for row in conn.execute(
            "SELECT * FROM email_drafts WHERE account_id=? ORDER BY rowid DESC", (account_id,)).fetchall()]
    return {
        "account_id": account_id, "session_id": session_id,
        "accounts": accounts, "contacts": list_contacts(account_id),
        "memories": sdk.list_by_account(account_id), "tasks": tasks, "email_drafts": drafts,
        "messages": list_messages(account_id, session_id),
        "pending": active_pending(account_id, session_id),
        "traces": list_traces(account_id, limit=20),
    }
