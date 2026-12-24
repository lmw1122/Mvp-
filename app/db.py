"""SQLite 建表 / 种子数据 / 重置。

所有时间统一存 Asia/Shanghai 的 ISO 8601 字符串（如 2026-12-23T16:05:00+08:00）。
"""
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.getenv("DB_PATH") or ROOT / "data" / "memory_assistant.db")

# Windows 自带的 Python 没有 IANA 时区库（tzdata 也不在允许依赖内）；
# Asia/Shanghai 无夏令时，固定 UTC+8 与其完全等价。
TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  id TEXT PRIMARY KEY, name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contacts (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL,
  name TEXT NOT NULL, department TEXT, email TEXT
);
CREATE TABLE IF NOT EXISTS memories (
  id TEXT PRIMARY KEY,
  account_id TEXT NOT NULL,
  content TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'fact',        -- preference | fact | event
  topic TEXT,                                -- 同 topic 的偏好用于纠正
  source_type TEXT NOT NULL,                 -- chat | file | screenshot | seed
  source_ref TEXT NOT NULL,                  -- 来源唯一标识
  permission_scope TEXT NOT NULL DEFAULT 'user:default',
  effective_at TEXT NOT NULL,                -- ISO8601
  expires_at TEXT,                           -- 可空；过期后不可召回
  status TEXT NOT NULL DEFAULT 'active',     -- active | invalid
  invalid_reason TEXT,                       -- superseded_by | source_deleted | revoked
  superseded_by TEXT,
  version INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tasks (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL,
  title TEXT NOT NULL, due_at TEXT, participants TEXT, location TEXT,
  status TEXT NOT NULL DEFAULT 'todo', created_at TEXT NOT NULL, source_ref TEXT
);
CREATE TABLE IF NOT EXISTS email_drafts (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL,
  to_contact_id TEXT, to_email TEXT, subject TEXT, body TEXT,
  status TEXT NOT NULL DEFAULT 'draft',      -- draft | sent | cancelled | failed
  source_refs TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL, session_id TEXT NOT NULL,
  role TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_actions (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL, session_id TEXT NOT NULL,
  trace_id TEXT NOT NULL, type TEXT NOT NULL,   -- create_todo | draft_email
  ir_json TEXT NOT NULL, status TEXT NOT NULL,  -- needs_clarification | needs_confirmation | executed | cancelled
  selected_option TEXT, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trace_spans (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  trace_id TEXT NOT NULL, account_id TEXT, session_id TEXT,
  step TEXT NOT NULL,
  name TEXT, status TEXT NOT NULL, latency_ms INTEGER,
  model TEXT, prompt_version TEXT,
  input_summary TEXT, output_summary TEXT, error TEXT,
  created_at TEXT NOT NULL
);
"""

# 重置时按此顺序清空（无外键约束，顺序只为可读性）
ALL_TABLES = ("trace_spans", "pending_actions", "messages", "email_drafts",
              "tasks", "memories", "contacts", "accounts")


def now() -> str:
    """当前时刻（Asia/Shanghai）的 ISO 8601 字符串。"""
    return datetime.now(TZ).isoformat(timespec="seconds")


def now_dt() -> datetime:
    return datetime.now(TZ)


def parse_iso(value: str | None) -> datetime | None:
    """ISO 字符串 → datetime；None / 空串返回 None。"""
    if not value:
        return None
    return datetime.fromisoformat(value)


@contextmanager
def db():
    """打开连接：正常结束提交，异常回滚，最后关闭。"""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    """建表（幂等）；库为空时写入种子数据。"""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with db() as conn:
        conn.executescript(SCHEMA)
        empty = conn.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
        if empty:
            seed(conn)


def seed(conn) -> None:
    """种子数据。时间相对当前时刻计算：保证「已过期」始终过期、「已生效」始终生效。"""
    base = now_dt()

    def ago(days: int) -> str:
        return (base - timedelta(days=days)).isoformat(timespec="seconds")

    conn.executemany(
        "INSERT INTO accounts (id, name) VALUES (?, ?)",
        [("A", "默认账号"), ("B", "工作账号")],
    )
    conn.executemany(
        "INSERT INTO contacts (id, account_id, name, department, email) VALUES (?, ?, ?, ?, ?)",
        [
            ("c_z1", "A", "张伟", "产品部", "zhangwei@prod.example"),
            ("c_z2", "A", "张伟", "采购部", "zhangwei@procurement.example"),
            ("c_l1", "A", "李娜", "人事部", "lina@hr.example"),
            ("c_b1", "B", "张伟", "销售部", "zhangwei@sales.example"),
            ("c_b2", "B", "王强", "行政部", None),
        ],
    )
    conn.executemany(
        "INSERT INTO memories (id, account_id, content, kind, topic, source_type, source_ref,"
        " permission_scope, effective_at, expires_at, status, version, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 1, ?, ?)",
        [
            # A 账号：偏好（用于场景 3 纠正）
            ("m_seed_like_spicy", "A", "用户喜欢吃辣", "preference", "饮食偏好",
             "seed", "seed-src-002", "user:default", ago(30), None, ago(30), ago(30)),
            # A 账号：同一来源（文件）的两条记忆，用于「撤销来源」
            ("m_seed_review_1", "A", "上周三和李娜开了复盘会", "event", None,
             "file", "seed-src-001", "user:default", ago(7), None, ago(7), ago(7)),
            ("m_seed_review_2", "A", "复盘会结论：周五前提交报告", "fact", None,
             "file", "seed-src-001", "user:default", ago(7), None, ago(7), ago(7)),
            # A 账号：已过期记忆，证明过期不召回
            ("m_seed_expired", "A", "用户去年住在大兴", "fact", None,
             "seed", "seed-src-003", "user:default", ago(400), ago(35), ago(400), ago(35)),
            # B 账号：证明账号隔离
            ("m_seed_b_travel", "B", "B 账号专用：出差偏好高铁", "preference", "出行偏好",
             "seed", "seed-src-b1", "user:default", ago(10), None, ago(10), ago(10)),
        ],
    )


def reset() -> None:
    """恢复种子状态：清空任务 / 邮件 / 消息 / pending / trace，重建账号、联系人、记忆。"""
    with db() as conn:
        for table in ALL_TABLES:
            conn.execute(f"DELETE FROM {table}")
        seed(conn)
