"""hp_f01 · 争用失败测：群势场次令牌缺失时，双领取正式场次不得双成。

场景：两个工段请求在同一时刻领取同一蜂群的同一场次号（双击/重试/双派工），
调用方都没有预持 ``colony-session:<colony_id>`` 令牌（令牌由领取写口在
甲事务内原子占用）。正确结果：

* 恰好一个请求成功（200），另一个得到干净的 4xx 拒写（400/409），不得 500；
* ``extract_sessions`` 中该场次号恰好一行，正式场次区不被抬升两次；
* 开锁态事故群上的并发双领（不同场次号）必须双双被锁态闸拒绝、零新增。

修复前：TestClient 同号并发出现 200 + 500(UNIQUE)；双连接直调服务出现双成两行。
"""
from __future__ import annotations

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from hp_f01_support import (
    LOCK_COLONY_ID,
    LOCK_SUPER_ID,
    OPEN_COLONY_ID,
    OPEN_SUPER_ID,
    load_incident_fixture,
    formal_session_count,
)

ROOT = Path(__file__).resolve().parents[1]
RACE_SCRIPT = ROOT / "scripts" / "race_hp_f01_lock.py"


@pytest.fixture()
def hp_world(client, auth):
    import app as app_mod

    conn = app_mod.db()
    load_incident_fixture(conn)
    return {"client": client, "auth": auth, "conn": conn}


def _concurrent_posts(client, auth, payloads, *, barrier_timeout=10):
    """用 barrier 让 N 个 POST 尽可能同时发出，返回按序的 (status, detail)。"""
    barrier = threading.Barrier(len(payloads))
    results: list[tuple[int, str]] = []
    lock = threading.Lock()

    def fire(idx, payload):
        barrier.wait(timeout=barrier_timeout)
        r = client.post("/api/sessions", headers=auth, json=payload)
        try:
            detail = r.json().get("detail", "")
        except Exception:
            detail = r.text[:120]
        with lock:
            results.append((idx, r.status_code, str(detail)))

    with ThreadPoolExecutor(max_workers=len(payloads)) as ex:
        futs = [ex.submit(fire, i, p) for i, p in enumerate(payloads)]
        for f in futs:
            f.result(timeout=60)
    return sorted(results, key=lambda x: x[0])


def test_race_script_artifact_exists():
    assert RACE_SCRIPT.is_file(), "必须提供并发双请求脚本 scripts/race_hp_f01_lock.py"
    text = RACE_SCRIPT.read_text(encoding="utf-8")
    assert "threading" in text or "ThreadPool" in text or "concurrent" in text
    assert "/api/sessions" in text


def test_duplicate_concurrent_claim_same_code_not_double_success(hp_world):
    client = hp_world["client"]
    auth = hp_world["auth"]
    conn = hp_world["conn"]
    code = "EX-F01-RACE-DUP"
    payload = {
        "session_code": code,
        "colony_id": LOCK_COLONY_ID,
        "super_ids": [LOCK_SUPER_ID],
        "note": "同号双领争用",
    }

    outcomes = _concurrent_posts(client, auth, [dict(payload), dict(payload)])
    statuses = [s for _, s, _ in outcomes]
    details = [d for _, _, d in outcomes]

    assert statuses.count(200) == 1, f"双领取必须恰好一成，实际 {outcomes}"
    loser = [s for s in statuses if s != 200]
    assert len(loser) == 1 and loser[0] in (400, 409), (
        f"败者必须得到干净 4xx 争用拒写，不得 500；实际 {outcomes}"
    )
    assert all(s < 500 for s in statuses), outcomes

    rows = conn.execute(
        "SELECT id FROM extract_sessions WHERE session_code=?", (code,)
    ).fetchall()
    assert len(rows) == 1, f"同号正式场次必须恰好一行，实际 {len(rows)}"
    assert formal_session_count(conn, LOCK_COLONY_ID) == 1
    # 败者不得留下链接/审计之外的正式行
    assert conn.execute(
        "SELECT COUNT(*) FROM session_super_links WHERE session_id IN "
        "(SELECT id FROM extract_sessions WHERE session_code=?)",
        (code,),
    ).fetchone()[0] == 1


def test_concurrent_open_lock_claims_both_rejected_zero_growth(hp_world):
    client = hp_world["client"]
    auth = hp_world["auth"]
    conn = hp_world["conn"]
    before = formal_session_count(conn, OPEN_COLONY_ID)

    payloads = [
        {"session_code": "EX-F01-OPEN-RACE-1", "colony_id": OPEN_COLONY_ID,
         "super_ids": [OPEN_SUPER_ID], "note": "开锁并发甲"},
        {"session_code": "EX-F01-OPEN-RACE-2", "colony_id": OPEN_COLONY_ID,
         "super_ids": [OPEN_SUPER_ID], "note": "开锁并发乙"},
    ]
    outcomes = _concurrent_posts(client, auth, payloads)
    statuses = [s for _, s, _ in outcomes]
    assert all(s == 400 for s in statuses), f"开锁态并发双领必须双双 400：{outcomes}"
    assert formal_session_count(conn, OPEN_COLONY_ID) == before
    assert "EX-F01-OPEN-RACE-1" not in [r[0] for r in conn.execute(
        "SELECT session_code FROM extract_sessions")]
    assert "EX-F01-OPEN-RACE-2" not in [r[0] for r in conn.execute(
        "SELECT session_code FROM extract_sessions")]


def test_two_connections_concurrent_claim_single_winner(hp_world):
    """服务层直调：两个独立 SQLite 连接 + barrier，验证 DB 事务/令牌级争用。"""
    from backend import extract_flow, store

    db_path = Path(os.environ["HIVEPRESS_DB"])
    assert db_path.is_file()
    code = "EX-F01-RACE-CONN"
    barrier = threading.Barrier(2)
    outcomes: list[tuple[str, str]] = []
    lock = threading.Lock()

    def claim(tag: str):
        c = store.open_db(db_path)
        try:
            barrier.wait(timeout=10)
            try:
                r = extract_flow.open_session(
                    c,
                    session_code=code if tag == "A" else code,  # 同号双领
                    colony_id=LOCK_COLONY_ID,
                    super_ids=[LOCK_SUPER_ID],
                    note=f"双连接争用-{tag}",
                    actor="keeper",
                )
                with lock:
                    outcomes.append((tag, f"OK:{r['id']}"))
            except Exception as e:  # 修复后败者应是 PolicyError(400 口径)
                with lock:
                    outcomes.append((tag, f"ERR:{type(e).__name__}:{str(e)[:80]}"))
        finally:
            c.close()

    with ThreadPoolExecutor(2) as ex:
        futs = [ex.submit(claim, "A"), ex.submit(claim, "B")]
        for f in futs:
            f.result(timeout=60)

    oks = [o for o in outcomes if o[1].startswith("OK")]
    errs = [o for o in outcomes if o[1].startswith("ERR")]
    assert len(oks) == 1, f"双连接同号双领必须恰好一成：{outcomes}"
    assert len(errs) == 1 and "PolicyError" in errs[0][1], f"败者须为业务拒写：{outcomes}"

    app_conn = hp_world["conn"]
    n = app_conn.execute(
        "SELECT COUNT(*) FROM extract_sessions WHERE session_code=?", (code,)
    ).fetchone()[0]
    assert n == 1, f"DB 中同号场次必须仅一行，实际 {n}"
