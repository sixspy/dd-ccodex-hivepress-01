"""hp_f01 · 失败测甲：未锁定群势禁领正式场次（hivepress-01）。

能力主链钉死：「未锁定群势禁开摇蜜场次」。
甲写法口径：群势锁态核验与正式场次领取必须放进同一数据库事务，
任一端失败（锁态未锁 / 继箱归属不符 / 场次号冲突 …）则
正式场次区 ``extract_sessions`` 保持零新增行，并回滚链接与审计半成品。

本文件在修复前必须先红：当前实现先 INSERT 场次、后校验继箱归属，
校验失败只抛错不回滚，正式场次行被抬升（半写）。
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hp_f01_support import (
    GHOST_CODE,
    GHOST_SESSION_ID,
    LOCK_COLONY_ID,
    LOCK_SUPER_ID,
    OPEN_COLONY_ID,
    OPEN_SUPER_ID,
    load_incident_fixture,
    formal_session_count,
    session_codes,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture()
def hp_world(client, auth):
    """在 conftest 的临时库 + 登录态之上，装载「开锁态却领到正式场次」事故夹具。"""
    import app as app_mod

    conn = app_mod.db()
    data = load_incident_fixture(conn)
    return {"client": client, "auth": auth, "conn": conn, "data": data}


def _denied_verbs(conn) -> list[dict]:
    return [
        dict(r)
        for r in conn.execute(
            "SELECT actor, verb, subject, payload FROM event_journal "
            "WHERE verb='session.claim.denied' ORDER BY id DESC"
        ).fetchall()
    ]


# ---------- 0. 夹具先复现事故：锁态灯与领取戳确实错位 ----------

def test_incident_fixture_reproduces_open_lock_with_formal_session(hp_world):
    client = hp_world["client"]
    auth = hp_world["auth"]
    conn = hp_world["conn"]

    colonies = client.get("/api/colonies", headers=auth).json()
    open_colony = next(c for c in colonies if c["id"] == OPEN_COLONY_ID)
    assert open_colony["locked"] == 0, "事故夹具前提：H-F01-OPEN 必须是开锁态"

    sessions = client.get("/api/sessions", headers=auth).json()
    ghost = next(s for s in sessions if s["session_code"] == GHOST_CODE)
    assert ghost["colony_id"] == OPEN_COLONY_ID
    assert ghost["closed"] == 0 and ghost["status"] == "进行中", "事故场次必须是可跑正式场次"
    # 列表接口必须把锁态主键带给页面（修复后新增 colony_locked 字段）
    assert ghost.get("colony_locked") == 0, "领取戳必须能回指群势锁态主键"

    assert formal_session_count(conn, OPEN_COLONY_ID) == 1
    assert GHOST_CODE in session_codes(conn)


# ---------- 1. 甲核心：开锁态领取被拒，正式场次行数零抬升 ----------

def test_open_lock_claim_rejected_and_formal_rows_zero_growth(hp_world):
    client = hp_world["client"]
    auth = hp_world["auth"]
    conn = hp_world["conn"]

    before_open = formal_session_count(conn, OPEN_COLONY_ID)
    before_total = formal_session_count(conn)

    r = client.post(
        "/api/sessions",
        headers=auth,
        json={
            "session_code": "EX-F01-NEW-OPEN",
            "colony_id": OPEN_COLONY_ID,
            "super_ids": [OPEN_SUPER_ID],
            "note": "开锁态试探领取",
        },
    )
    assert r.status_code == 400, r.text
    assert "未锁定" in r.json()["detail"]

    # 甲口径硬断言：开锁态领取失败，正式场次区零新增
    assert formal_session_count(conn, OPEN_COLONY_ID) == before_open
    assert formal_session_count(conn) == before_total
    assert "EX-F01-NEW-OPEN" not in session_codes(conn)

    # 不得留下场次-继箱链接半成品
    link_n = conn.execute(
        "SELECT COUNT(*) FROM session_super_links WHERE session_id NOT IN "
        "(SELECT id FROM extract_sessions)"
    ).fetchone()[0]
    assert link_n == 0

    # 拒领必须落审计（审计服务可查），且审计不得顶替锁态主键
    denied = _denied_verbs(conn)
    assert any(d["subject"] == f"colony:{OPEN_COLONY_ID}" for d in denied), denied


# ---------- 2. 甲事务：任一端失败（继箱校验端）也要整体回滚，零新增行 ----------

def test_claim_failure_at_any_end_rolls_back_formal_zone(hp_world):
    client = hp_world["client"]
    auth = hp_world["auth"]
    conn = hp_world["conn"]

    before_total = formal_session_count(conn)
    before_locked_colony = formal_session_count(conn, LOCK_COLONY_ID)

    # 锁态端通过（对照群已锁），但继箱归属端失败：当前实现会先插场次再校验，
    # 失败后不回滚 → 正式场次行被抬升。本测试在修复前必须红。
    r = client.post(
        "/api/sessions",
        headers=auth,
        json={
            "session_code": "EX-F01-PARTIAL-BAD-SUPER",
            "colony_id": LOCK_COLONY_ID,
            "super_ids": [999],
            "note": "继箱不属于该群",
        },
    )
    assert r.status_code == 400, r.text
    assert "不属于该蜂群" in r.json()["detail"]

    assert formal_session_count(conn) == before_total, (
        "甲写法要求同一事务：继箱校验失败时正式场次区必须零新增行"
    )
    assert formal_session_count(conn, LOCK_COLONY_ID) == before_locked_colony
    assert "EX-F01-PARTIAL-BAD-SUPER" not in session_codes(conn)


def test_claim_failure_on_nonexistent_colony_leaves_zero_rows(hp_world):
    client = hp_world["client"]
    auth = hp_world["auth"]
    conn = hp_world["conn"]
    before = formal_session_count(conn)
    r = client.post(
        "/api/sessions",
        headers=auth,
        json={"session_code": "EX-F01-NO-COLONY", "colony_id": 99999, "super_ids": []},
    )
    assert r.status_code == 404
    assert formal_session_count(conn) == before


# ---------- 3. 写口唯一：禁止第三路写正式场次 ----------

def test_runtime_session_write_mouth_is_single():
    """运行时正式场次 INSERT 只允许出现在 extract_flow（store 仅种子装载）。"""
    backend = ROOT / "backend"
    writers = []
    for py in backend.rglob("*.py"):
        text = py.read_text(encoding="utf-8")
        if "INSERT INTO extract_sessions" in text:
            writers.append(py.relative_to(ROOT).as_posix())
    assert set(writers) <= {"backend/extract_flow.py", "backend/store.py"}, writers

    app_text = (ROOT / "app.py").read_text(encoding="utf-8")
    assert "INSERT INTO extract_sessions" not in app_text
    # 领取只能经 POST /api/sessions → extract_flow.open_session
    assert "extract_flow.open_session(" in app_text


# ---------- 4. 审计对账接口：错位必须被查出，不得假绿 ----------

def test_lock_gate_reconcile_flags_ghost_mismatch(hp_world):
    client = hp_world["client"]
    auth = hp_world["auth"]

    r = client.get("/api/audit/lock-gate", headers=auth)
    assert r.status_code == 200, r.text
    report = r.json()
    codes = [m["session_code"] for m in report["mismatches"]]
    assert GHOST_CODE in codes
    ghost = next(m for m in report["mismatches"] if m["session_code"] == GHOST_CODE)
    assert ghost["colony_locked"] == 0 and ghost["colony_id"] == OPEN_COLONY_ID
    assert report["totals"]["mismatch_sessions"] >= 1
    assert report["totals"]["open_colonies"] >= 1


def test_viewer_cannot_claim_even_through_gate(client):
    r = client.post("/api/login", json={"login_name": "viewer", "password": "hive-demo"})
    assert r.status_code == 200
    headers = {"Authorization": f"Bearer {r.json()['token']}"}
    resp = client.post(
        "/api/sessions",
        headers=headers,
        json={"session_code": "EX-F01-VIEWER", "colony_id": LOCK_COLONY_ID, "super_ids": [LOCK_SUPER_ID]},
    )
    # viewer 只读：401（write 鉴权），工段长签/角色都不得顶锁态主键
    assert resp.status_code == 401
