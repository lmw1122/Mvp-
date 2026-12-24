"""Mock MemorySDK 适配层。

模拟真实记忆 SDK 的受控接口：写入 / 召回 / 纠正（supersede）/ 来源失效 / 撤销授权。
规则：
- 召回只返回「当前账号 + active + 已生效 + 未过期」的记忆；
- 失效只改 status / invalid_reason / superseded_by，保留历史行，不物理删除。
"""
import re
import uuid

from . import db

MEMORY_COLUMNS = ("id", "account_id", "content", "kind", "topic", "source_type", "source_ref",
                  "permission_scope", "effective_at", "expires_at", "status", "invalid_reason",
                  "superseded_by", "version", "created_at", "updated_at")


def _active_filter(now: str) -> tuple[str, list]:
    """召回过滤条件：账号匹配 + active + 已生效 + 未过期。"""
    return ("account_id=? AND status='active' AND effective_at<=?"
            " AND (expires_at IS NULL OR expires_at>?)", [now, now])


def _like(term: str) -> str:
    """转义 LIKE 通配符，避免用户输入的 % _ 被当成通配。"""
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


class MemorySDK:
    """所有方法都是确定性的：不做任何模型调用。"""

    # ---------- 写入 ----------
    def write(self, account_id, content, kind, source_type, source_ref, *, topic=None,
              permission_scope="user:default", effective_at=None, expires_at=None) -> dict:
        """写入一条 active 记忆并返回完整记录。"""
        now = db.now()
        memory = {
            "id": "m_" + uuid.uuid4().hex[:10],
            "account_id": account_id,
            "content": content,
            "kind": kind,
            "topic": topic,
            "source_type": source_type,
            "source_ref": source_ref,
            "permission_scope": permission_scope,
            "effective_at": effective_at or now,
            "expires_at": expires_at,
            "status": "active",
            "invalid_reason": None,
            "superseded_by": None,
            "version": 1,
            "created_at": now,
            "updated_at": now,
        }
        placeholders = ", ".join("?" for _ in MEMORY_COLUMNS)
        with db.db() as conn:
            conn.execute(
                f"INSERT INTO memories ({', '.join(MEMORY_COLUMNS)}) VALUES ({placeholders})",
                tuple(memory[column] for column in MEMORY_COLUMNS),
            )
        return memory

    # ---------- 召回 ----------
    def recall(self, account_id, query, now=None) -> list[dict]:
        """关键词召回：content 或 topic 包含全部关键词即命中，新的在前。"""
        now = now or db.now()
        where, args = _active_filter(now)
        terms = [t for t in re.split(r"[\s，,。.！!？?、；;：:]+", query.strip()) if t]
        for term in terms:
            where += " AND (content LIKE ? ESCAPE '\\' OR topic LIKE ? ESCAPE '\\')"
            args += [_like(term), _like(term)]
        with db.db() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories WHERE {where} ORDER BY effective_at DESC, created_at DESC",
                [account_id, *args],
            ).fetchall()
        return [dict(row) for row in rows]

    def list_by_account(self, account_id) -> list[dict]:
        """面板用：当前账号全部记忆（含 invalid），新的在前。"""
        with db.db() as conn:
            rows = conn.execute(
                "SELECT * FROM memories WHERE account_id=? ORDER BY created_at DESC, rowid DESC",
                (account_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get(self, memory_id) -> dict | None:
        with db.db() as conn:
            row = conn.execute("SELECT * FROM memories WHERE id=?", (memory_id,)).fetchone()
        return dict(row) if row else None

    def find_by_source(self, account_id, source_ref, status=None) -> list[dict]:
        """某来源下的记忆（可按状态过滤）。"""
        sql = "SELECT * FROM memories WHERE account_id=? AND source_ref=?"
        args = [account_id, source_ref]
        if status:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY created_at DESC"
        with db.db() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [dict(row) for row in rows]

    def list_active_by_topic(self, account_id, topic) -> list[dict]:
        """某账号、某主题下仍有效的记忆（写新偏好前用于检查是否需要纠正）。"""
        now = db.now()
        where, args = _active_filter(now)
        with db.db() as conn:
            rows = conn.execute(
                f"SELECT * FROM memories WHERE {where} AND topic=? ORDER BY created_at",
                [account_id, *args, topic],
            ).fetchall()
        return [dict(row) for row in rows]

    # ---------- 纠正 ----------
    def supersede_topic(self, account_id, topic, new_id, kind="preference") -> list[dict]:
        """同账号、同 topic 的其他 active 偏好 → invalid / superseded_by=new_id。返回被失效的记忆。"""
        now = db.now()
        where = "account_id=? AND topic=? AND kind=? AND status='active' AND id<>?"
        args = [account_id, topic, kind, new_id]
        with db.db() as conn:
            rows = conn.execute(f"SELECT * FROM memories WHERE {where}", args).fetchall()
            if rows:
                conn.execute(
                    "UPDATE memories SET status='invalid', invalid_reason='superseded_by',"
                    f" superseded_by=?, updated_at=? WHERE {where}",
                    [new_id, now, *args],
                )
        return [dict(row) for row in rows]

    # ---------- 失效 ----------
    def invalidate_source(self, account_id, source_ref, reason="source_deleted") -> int:
        """某来源下所有 active 记忆 → invalid。只改状态，保留历史行。返回失效条数。"""
        with db.db() as conn:
            cursor = conn.execute(
                "UPDATE memories SET status='invalid', invalid_reason=?, updated_at=?"
                " WHERE account_id=? AND source_ref=? AND status='active'",
                (reason, db.now(), account_id, source_ref),
            )
            return cursor.rowcount

    def revoke(self, account_id, memory_id, reason="revoked") -> dict | None:
        """撤销单条记忆的授权 → invalid / revoked。"""
        with db.db() as conn:
            conn.execute(
                "UPDATE memories SET status='invalid', invalid_reason=?, updated_at=?"
                " WHERE account_id=? AND id=? AND status='active'",
                (reason, db.now(), account_id, memory_id),
            )
            row = conn.execute(
                "SELECT * FROM memories WHERE account_id=? AND id=?", (account_id, memory_id)
            ).fetchone()
        return dict(row) if row else None
