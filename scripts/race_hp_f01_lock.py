#!/usr/bin/env python3
"""hp_f01 · race_hp_f01_lock —— 群势场次令牌争用并发双请求脚本。

用途（题号 hivepress-01）：
  * 默认（无参数）：用夹具 fixtures/hp_f01_open_lock.json 起临时库
    （含「开锁态蜂群却领到正式场次」事故群 H-F01-OPEN=11 与已锁对照群
    H-F01-LOCK=12），拉起真实 uvicorn，发 HTTP 并发双请求；
  * --base-url URL：打已在运行的服务，脚本自行经 API 备料
    （接通湿度计 → 建未锁群/已锁群 → 锁对照群），不依赖夹具 ID。

并发核验两件事：
  A. 开锁态群两个不同场次号并发领取 → 必须双双 400（含「未锁定」），正式场次零新增；
  B. 已锁群同一场次号双发（双击/重试/双派工，调用方均未预持令牌）
     → 必须恰好一成一拒（200 vs 400/409），不得 5xx，正式场次仅一行。

用法：
  scripts/race_hp_f01_lock                 # 自起夹具临时服务（推荐，退出码即验收）
  python scripts/race_hp_f01_lock.py --base-url http://127.0.0.1:13040
退出码 0 = 争用口径全部成立；非 0 = 仍存在双成 / 500 / 零增被破坏。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE = REPO_ROOT / "fixtures" / "hp_f01_open_lock.json"

# 夹具模式固定坐标（与 fixtures/hp_f01_open_lock.json / tests.hp_f01_support 一致）
FIX_OPEN_COLONY_ID = 11
FIX_LOCK_COLONY_ID = 12
FIX_OPEN_SUPER_ID = 11
FIX_LOCK_SUPER_ID = 12
GHOST_CODE = "EX-F01-GHOST"
FIX_OPEN_CODES = ("EX-RACE-OPEN-A", "EX-RACE-OPEN-B")
FIX_DUP_CODE = "EX-RACE-LOCK-DUP"


def _http(method: str, url: str, token: str | None = None, body: dict | None = None, timeout: float = 20.0):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw) if raw else {}
            except json.JSONDecodeError:
                return resp.status, {"detail": raw[:200]}
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", errors="replace")
        try:
            return e.code, json.loads(raw)
        except json.JSONDecodeError:
            return e.code, {"detail": raw[:200]}
    except Exception as e:  # 连接级失败也要进报告
        return 0, {"detail": f"CONN_ERROR:{type(e).__name__}:{e}"}


def seed_database(db_path: Path) -> None:
    """用事故夹具初始化临时库（走 backend.store 建表 + 夹具装载）。"""
    sys.path.insert(0, str(REPO_ROOT))
    sys.path.insert(0, str(REPO_ROOT / "tests"))
    from backend import store  # noqa: E402
    import hp_f01_support as hps  # noqa: E402

    conn = store.bootstrap(db_path)
    hps.load_incident_fixture(conn)
    conn.close()


def start_server(db_path: Path, port: int, log_path: Path) -> subprocess.Popen:
    env = dict(os.environ)
    env["HIVEPRESS_DB"] = str(db_path)
    logf = log_path.open("wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=logf,
        stderr=subprocess.STDOUT,
    )
    deadline = time.time() + 40
    last_err = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"uvicorn 提前退出 rc={proc.returncode}，见 {log_path}")
        status, _ = _http("GET", f"http://127.0.0.1:{port}/api/meta", timeout=3)
        if status == 200:
            return proc
        time.sleep(0.5)
        last_err = f"meta status={status}"
    raise RuntimeError(f"服务等待超时：{last_err}，见 {log_path}")


def wait_for_token(base_url: str) -> str:
    status, payload = _http("POST", f"{base_url}/api/login",
                            body={"login_name": "keeper", "password": "hive-demo"})
    if status != 200 or "token" not in payload:
        raise RuntimeError(f"登录失败 status={status} payload={payload}")
    return payload["token"]


def prepare_external_world(base_url: str, token: str) -> dict:
    """对已运行服务自备争用世界：湿度计接通 + 未锁群/已锁群各一。"""
    st, data = _http("PATCH", f"{base_url}/api/stubs/humid", token=token,
                     body={"linked": True, "last_rh": 52})
    if st != 200:
        raise RuntimeError(f"接通湿度计失败 {st}: {data}")
    tag = time.strftime("%m%d%H%M%S")
    st, open_col = _http("POST", f"{base_url}/api/colonies", token=token, body={
        "hive_code": f"H-RACE-OPEN-{tag}", "queen_year": 2025,
        "strength_score": 7.0, "yard_zone": "争用测试区", "note": "race open"})
    if st != 200:
        raise RuntimeError(f"建未锁群失败 {st}: {open_col}")
    st, lock_col = _http("POST", f"{base_url}/api/colonies", token=token, body={
        "hive_code": f"H-RACE-LOCK-{tag}", "queen_year": 2024,
        "strength_score": 8.8, "yard_zone": "争用测试区", "note": "race locked"})
    if st != 200:
        raise RuntimeError(f"建已锁群失败 {st}: {lock_col}")
    open_id, lock_id = open_col["id"], lock_col["id"]
    st, lock_resp = _http("POST", f"{base_url}/api/colonies/{lock_id}/lock", token=token)
    if st != 200:
        raise RuntimeError(f"锁定对照群失败 {st}: {lock_resp}")
    return {
        "mode": "external",
        "open_id": open_id, "lock_id": lock_id,
        "open_super_ids": [], "lock_super_ids": [],
        "open_codes": (f"EX-RACE-OPEN-A-{tag}", f"EX-RACE-OPEN-B-{tag}"),
        "dup_code": f"EX-RACE-LOCK-DUP-{tag}",
        "ghost_code": None,
    }


def concurrent_pair(base_url: str, token: str, payloads: list[dict]) -> list[dict]:
    barrier = threading.Barrier(len(payloads))
    results: list[dict] = []
    lock = threading.Lock()

    def fire(idx: int, body: dict):
        barrier.wait(timeout=15)
        t0 = time.time()
        status, data = _http("POST", f"{base_url}/api/sessions", token=token, body=body)
        with lock:
            results.append({
                "idx": idx,
                "code": body["session_code"],
                "status": status,
                "detail": str(data.get("detail", ""))[:160],
                "elapsed_ms": round((time.time() - t0) * 1000, 1),
            })

    with ThreadPoolExecutor(max_workers=len(payloads)) as ex:
        futs = [ex.submit(fire, i, p) for i, p in enumerate(payloads)]
        for f in futs:
            f.result(timeout=60)
    return sorted(results, key=lambda r: r["idx"])


def db_counts(db_path: Path, world: dict) -> dict:
    c = sqlite3.connect(str(db_path))
    c.row_factory = sqlite3.Row
    try:
        return {
            "open_colony_rows": c.execute(
                "SELECT COUNT(*) FROM extract_sessions WHERE colony_id=?", (world["open_id"],)
            ).fetchone()[0],
            "dup_code_rows": c.execute(
                "SELECT COUNT(*) FROM extract_sessions WHERE session_code=?", (world["dup_code"],)
            ).fetchone()[0],
            "lock_colony_rows": c.execute(
                "SELECT COUNT(*) FROM extract_sessions WHERE colony_id=?", (world["lock_id"],)
            ).fetchone()[0],
            "race_open_code_rows": c.execute(
                "SELECT COUNT(*) FROM extract_sessions WHERE session_code IN (?,?)",
                world["open_codes"],
            ).fetchone()[0],
            "all_sessions": c.execute("SELECT COUNT(*) FROM extract_sessions").fetchone()[0],
        }
    finally:
        c.close()


def api_counts(base_url: str, token: str, world: dict) -> dict:
    status, sessions = _http("GET", f"{base_url}/api/sessions", token=token)
    rows = sessions if isinstance(sessions, list) else []
    return {
        "open_colony_rows": sum(1 for s in rows if s.get("colony_id") == world["open_id"]),
        "dup_code_rows": sum(1 for s in rows if s.get("session_code") == world["dup_code"]),
        "lock_colony_rows": sum(1 for s in rows if s.get("colony_id") == world["lock_id"]),
        "race_open_code_rows": sum(1 for s in rows if s.get("session_code") in world["open_codes"]),
        "all_sessions": len(rows),
    }


def evaluate(race_a: list[dict], race_b: list[dict], counts: dict, world: dict) -> tuple[bool, list[dict]]:
    checks: list[dict] = []

    def add(name: str, ok: bool, evidence: str):
        checks.append({"check": name, "ok": bool(ok), "evidence": evidence})

    a_statuses = sorted(r["status"] for r in race_a)
    add("A1_开锁态并发双领双双400", a_statuses == [400, 400], json.dumps(race_a, ensure_ascii=False))
    add("A2_开锁群正式场次零新增",
        counts["open_colony_rows"] == (1 if world["mode"] == "fixture" else 0)
        and counts["race_open_code_rows"] == 0,
        json.dumps(counts, ensure_ascii=False))
    add("A3_拒领原因含未锁定",
        all("未锁定" in r["detail"] for r in race_a),
        json.dumps(race_a, ensure_ascii=False))

    b_statuses = [r["status"] for r in race_b]
    add("B1_同号双领恰好一成(200)", b_statuses.count(200) == 1, json.dumps(race_b, ensure_ascii=False))
    loser = [r for r in race_b if r["status"] != 200]
    add("B2_败者干净4xx(400/409)无5xx",
        len(loser) == 1 and loser[0]["status"] in (400, 409),
        json.dumps(race_b, ensure_ascii=False))
    add("B3_同号正式场次仅一行", counts["dup_code_rows"] == 1,
        f"dup_code_rows={counts['dup_code_rows']}")
    add("B4_已锁群场次仅一行", counts["lock_colony_rows"] == 1,
        f"lock_colony_rows={counts['lock_colony_rows']}")

    ok = all(c["ok"] for c in checks)
    return ok, checks


def main() -> int:
    ap = argparse.ArgumentParser(description="hp_f01 群势场次令牌争用双请求脚本")
    ap.add_argument("--base-url", default="", help="打已运行服务；默认自起夹具临时服务")
    ap.add_argument("--port", type=int, default=13099)
    ap.add_argument("--report", default="/tmp/hp_f01_race_report.json")
    args = ap.parse_args()

    tmp_dir: Path | None = None
    proc: subprocess.Popen | None = None
    db_path: Path | None = None
    base_url = args.base_url.rstrip("/")

    try:
        if base_url:
            print(f"[race_hp_f01_lock] 对已运行服务 {base_url} 发并发双请求（API 自备料）")
            token = wait_for_token(base_url)
            world = prepare_external_world(base_url, token)
            counts = None  # 跑完用 API 计数
        else:
            tmp_dir = Path(tempfile.mkdtemp(prefix="hp_f01_race_"))
            db_path = tmp_dir / "race_hp_f01.db"
            log_path = tmp_dir / "uvicorn.log"
            print(f"[race_hp_f01_lock] 临时库 {db_path}（装载事故夹具）")
            seed_database(db_path)
            proc = start_server(db_path, args.port, log_path)
            base_url = f"http://127.0.0.1:{args.port}"
            print(f"[race_hp_f01_lock] 服务就绪 {base_url}，日志 {log_path}")
            token = wait_for_token(base_url)
            world = {
                "mode": "fixture",
                "open_id": FIX_OPEN_COLONY_ID, "lock_id": FIX_LOCK_COLONY_ID,
                "open_super_ids": [FIX_OPEN_SUPER_ID], "lock_super_ids": [FIX_LOCK_SUPER_ID],
                "open_codes": FIX_OPEN_CODES, "dup_code": FIX_DUP_CODE,
                "ghost_code": GHOST_CODE,
            }

        race_a = concurrent_pair(base_url, token, [
            {"session_code": world["open_codes"][0], "colony_id": world["open_id"],
             "super_ids": world["open_super_ids"], "note": "race A1 开锁并发"},
            {"session_code": world["open_codes"][1], "colony_id": world["open_id"],
             "super_ids": world["open_super_ids"], "note": "race A2 开锁并发"},
        ])
        print("\n[Race A] 开锁态群并发双领（不同场次号）：")
        for r in race_a:
            print(f"  #{r['idx']} {r['code']} -> HTTP {r['status']} {r['detail']} ({r['elapsed_ms']}ms)")

        race_b = concurrent_pair(base_url, token, [
            {"session_code": world["dup_code"], "colony_id": world["lock_id"],
             "super_ids": world["lock_super_ids"], "note": "race B1 同号双发"},
            {"session_code": world["dup_code"], "colony_id": world["lock_id"],
             "super_ids": world["lock_super_ids"], "note": "race B2 同号双发"},
        ])
        print("\n[Race B] 已锁群同号双领（令牌均未预持）：")
        for r in race_b:
            print(f"  #{r['idx']} {r['code']} -> HTTP {r['status']} {r['detail']} ({r['elapsed_ms']}ms)")

        if db_path is not None:
            counts = db_counts(db_path, world)
        else:
            counts = api_counts(base_url, token, world)
        print("\n[计数]", json.dumps(counts, ensure_ascii=False))

        ok, checks = evaluate(race_a, race_b, counts, world)
        report = {
            "case": "hivepress-01/race_hp_f01_lock",
            "mode": world["mode"], "base_url": base_url, "ok": ok,
            "world": {k: v for k, v in world.items() if k != "mode"},
            "race_a_open_lock": race_a,
            "race_b_dup_same_code": race_b,
            "counts": counts,
            "checks": checks,
        }
        Path(args.report).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n[报告] {args.report}")
        print("[验收项]")
        for c in checks:
            print(f"  {'PASS' if c['ok'] else 'FAIL'}  {c['check']}")
        print("\n==> 争用口径", "全部成立 ✅" if ok else "仍有破口 ❌")
        return 0 if ok else 1

    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        if tmp_dir is not None:
            print(f"[race_hp_f01_lock] 临时现场保留在 {tmp_dir}")


if __name__ == "__main__":
    raise SystemExit(main())
