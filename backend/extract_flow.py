"""摇蜜场次。

hivepress-01 甲写法（钉死，禁止半写两路 / 第三路写口）：
``open_session`` 是运行时唯一的正式场次领取写口。群势锁态核验、
群势场次令牌占用、正式场次 INSERT、继箱链接与审计戳全部放进同一个
``BEGIN IMMEDIATE`` 数据库事务；任一端失败即整体回滚，
正式场次区 ``extract_sessions`` 保持零新增行。

进程级 ``_CLAIM_LOCK`` 用于串行化单进程内共享 SQLite 连接上的领取调用
（FastAPI 同步端点跑在线程池、app 持有全局连接）；DB 级
``BEGIN IMMEDIATE`` + ``mutex_holders`` 令牌 + ``session_code`` 唯一约束
再兜住跨连接/并发双领：败者得到干净的 PolicyError（API 层 400），
绝不允许 500 或双成两行。
"""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timedelta, timezone

from backend import store
from backend.policy import PolicyError, assert_colony_locked

#: 群势场次令牌锁名前缀（落 mutex_holders，与 drum/grade/cold 写口同一争用服务）
TOKEN_PREFIX = "colony-session:"
_TOKEN_TTL_SECONDS = 120

#: 单进程领取写口串行闸：保护全局共享连接上的事务边界
_CLAIM_LOCK = threading.Lock()


def list_sessions(conn) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT s.*, c.hive_code, c.locked AS colony_locked
        FROM extract_sessions s
        JOIN colonies c ON c.id=s.colony_id
        ORDER BY s.id DESC
        """,
    )


def get_session(conn, session_id: int) -> dict | None:
    return store.fetchone(
        conn,
        """
        SELECT s.*, c.hive_code, c.locked AS colony_locked
        FROM extract_sessions s
        JOIN colonies c ON c.id=s.colony_id
        WHERE s.id=?
        """,
        (session_id,),
    )


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _audit_denial(
    conn, *, actor: str, colony_id: int, session_code: str, reason: BaseException
) -> None:
    """拒领审计：在领取事务回滚之后用独立短事务落 event_journal。

    审计只记录事实，绝不参与锁态判定，更不能顶替 colonies.locked 主键。
    审计自身失败不得掩盖原始拒领异常。
    """
    try:
        store.write_journal(
            conn,
            actor or "unknown",
            "session.claim.denied",
            f"colony:{colony_id}",
            {
                "session_code": session_code,
                "reason": f"{type(reason).__name__}: {reason}",
                "gate": "lock-gate-jia-transaction",
            },
        )
        conn.commit()
    except Exception:  # pragma: no cover - 审计兜底
        try:
            conn.rollback()
        except sqlite3.Error:
            pass


def _release_claim_token(conn, lock_name: str) -> None:
    """释放群势场次令牌（临界区结束即放；TTL 仅作僵死兜底）。"""
    try:
        conn.execute("DELETE FROM mutex_holders WHERE lock_name=?", (lock_name,))
        conn.commit()
    except sqlite3.Error:
        try:
            conn.rollback()
        except sqlite3.Error:
            pass


def open_session(
    conn,
    *,
    session_code: str,
    colony_id: int,
    super_ids: list[int],
    note: str,
    actor: str,
) -> dict:
    token_lock = f"{TOKEN_PREFIX}{colony_id}"
    sid: int | None = None

    # 写口唯一串行闸：同一进程内的并发领取在此排队，事务边界互不踩踏
    with _CLAIM_LOCK:
        # 显式立即事务：对 SQLite 取 RESERVED 写锁，锁态核验与领取同事务
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError:
            # 共享连接上若已存在事务（写口纪律下不应发生），沿用并由回滚保护
            pass

        try:
            colony = store.fetchone(conn, "SELECT * FROM colonies WHERE id=?", (colony_id,))
            if not colony:
                raise LookupError("蜂群不存在")

            # 甲核心①：锁态主键核验（在事务内重读，杜绝 check-then-act 错位）
            assert_colony_locked(colony)

            # 空桩闸同样放进同一事务（直接读状态，避免 stub 助手内部 commit 拆事务）
            humid = store.fetchone(conn, "SELECT linked FROM stub_hygrometer WHERE id=1")
            if not humid or not humid.get("linked"):
                raise PolicyError("蜂箱湿度计空桩未接通，禁止开摇蜜场次")

            now = _now_iso()
            expires_at = (
                datetime.now(timezone.utc) + timedelta(seconds=_TOKEN_TTL_SECONDS)
            ).isoformat()
            conn.execute(
                "DELETE FROM mutex_holders WHERE lock_name=? AND expires_at<=?",
                (token_lock, now),
            )
            # 甲核心②：群势场次令牌原子占用。令牌在有效期内被占时，
            # 任何第二张领取（含同一 actor 的同号双发）都在 DB 唯一约束上失败。
            try:
                conn.execute(
                    """
                    INSERT INTO mutex_holders(lock_name, holder, generation, expires_at)
                    VALUES (?, ?, 1, ?)
                    """,
                    (token_lock, actor, expires_at),
                )
            except sqlite3.IntegrityError as exc:
                raise PolicyError(
                    "群势场次令牌被占用，双领取正式场次已拒写"
                ) from exc
            conn.execute(
                "INSERT INTO mutex_traces(lock_name, actor, outcome, created_at) VALUES (?,?,?,?)",
                (token_lock, actor, "token-won", now),
            )

            # 甲核心③：正式场次领取（session_code 唯一约束是同号双领的最后兜底）
            try:
                cur = conn.execute(
                    """INSERT INTO extract_sessions(session_code, colony_id, status, closed, operator, note, created_at)
                       VALUES (?, ?, '进行中', 0, ?, ?, ?)""",
                    (session_code, colony_id, actor, note, now),
                )
            except sqlite3.IntegrityError as exc:
                raise PolicyError(
                    "场次号已存在或领取争用，正式场次不得重复领取"
                ) from exc
            sid = cur.lastrowid

            for super_id in super_ids:
                sp = store.fetchone(conn, "SELECT * FROM supers WHERE id=?", (super_id,))
                if not sp or sp["colony_id"] != colony_id:
                    # 任一端校验失败：抛错 → 外层 rollback，场次行与链接全部回滚
                    raise PolicyError(f"继箱 {super_id} 不属于该蜂群")
                conn.execute(
                    """INSERT INTO session_super_links(session_id, super_id, frames_taken)
                       VALUES (?, ?, ?)""",
                    (sid, super_id, sp["frame_count"]),
                )
                conn.execute(
                    "UPDATE supers SET status='摇取中', updated_at=? WHERE id=?",
                    (now, super_id),
                )

            store.write_journal(
                conn,
                actor,
                "extract.open",
                f"session:{sid}",
                {"session_code": session_code, "supers": super_ids, "gate": "jia-tx-lock"},
            )
            conn.commit()
        except Exception as exc:
            # 甲口径：任一失败，正式场次区零新增（回滚整笔事务）
            try:
                conn.rollback()
            except sqlite3.Error:
                pass
            _audit_denial(
                conn,
                actor=actor,
                colony_id=colony_id,
                session_code=session_code,
                reason=exc,
            )
            raise
        finally:
            _release_claim_token(conn, token_lock)

    return get_session(conn, sid) if sid is not None else None


def close_session(conn, session_id: int, actor: str) -> dict:
    row = get_session(conn, session_id)
    if not row:
        raise LookupError("场次不存在")
    if row["closed"]:
        raise PolicyError("场次已结场")
    now = datetime.now(timezone.utc).isoformat()
    conn.execute(
        "UPDATE extract_sessions SET closed=1, closed_at=?, status='已结场' WHERE id=?",
        (now, session_id),
    )
    links = store.fetchall(
        conn, "SELECT * FROM session_super_links WHERE session_id=?", (session_id,)
    )
    for lk in links:
        conn.execute(
            "UPDATE supers SET status='待归箱', updated_at=? WHERE id=?",
            (now, lk["super_id"]),
        )
    store.write_journal(conn, actor, "extract.close", f"session:{session_id}", {})
    conn.commit()
    return get_session(conn, session_id)


def session_links(conn, session_id: int) -> list[dict]:
    return store.fetchall(
        conn,
        """
        SELECT l.*, s.super_code, s.nectar_est_kg
        FROM session_super_links l
        JOIN supers s ON s.id=l.super_id
        WHERE l.session_id=?
        """,
        (session_id,),
    )


def session_board(conn) -> dict:
    rows = list_sessions(conn)
    open_n = sum(1 for r in rows if not r["closed"])
    closed_n = sum(1 for r in rows if r["closed"])
    return {"open_sessions": open_n, "closed_sessions": closed_n, "total": len(rows)}
