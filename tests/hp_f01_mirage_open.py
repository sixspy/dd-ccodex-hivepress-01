"""hp_f01 · 失败测乙：摇蜜场次页不得把开锁态映成「可领取假绿」。

三面假绿之一「场次领取假绿」：场次列表只有场次号/状态，不回指蜂群锁态主键，
开锁态蜂群的正式场次在页面上看起来和可跑场次无异；领取表单也可能把未锁群
放进可领下拉。本测试钉死页面契约：

* 蜂场群势页（yard）是锁态灯的唯一主面，灯态只认 colonies.locked 主键；
* 摇蜜场次页（extract）是场次领取戳面，必须回显每个场次的群势锁态灯，
  开锁态行打「错位·禁领」红标，领取闸对未锁群禁用；
* 纯映射函数 HP.lockGate 必须把 locked=0 映成 canClaim=False（Node 实跑）；
* 操作审计页 /audit.html 与对账接口存在并能列出错位场次。

修复前这些契约大多缺失，本文件必须先红。
"""
from __future__ import annotations

import json
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

from hp_f01_support import GHOST_CODE, OPEN_COLONY_ID

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"


@pytest.fixture()
def hp_world(client, auth):
    import app as app_mod
    from hp_f01_support import load_incident_fixture

    conn = app_mod.db()
    load_incident_fixture(conn)
    return {"client": client, "auth": auth, "conn": conn}


def _get(client, path, **kw):
    return client.get(path, **kw)


# ---------- 页面静态契约：锁态灯 / 领取戳分屏，标记齐全 ----------

def test_yard_page_carries_lock_lamp_anchored_to_locked_pk(client):
    html = _get(client, "/yard.html").text
    # 锁态灯标记必须在群势页模板里，且锚定 colonies.locked 主键
    assert "data-lock-lamp" in html
    assert "data-lock-source=\"colonies.locked\"" in html
    assert "c.locked" in html  # 灯态由接口行的 locked 字段驱动
    # 改变锁态的唯一动作是调用锁群接口；不存在「签名顶锁」的旁路控件
    assert "/lock" in html
    assert "data-lock" in html


def test_extract_page_carries_claim_lamp_and_mismatch_markers(client):
    html = _get(client, "/extract.html").text
    # 领取表单上的群势锁态灯（分屏后的只读回显）
    assert "data-claim-lock-lamp" in html
    # 场次列表每行的锁态灯 + 开锁错位红标
    assert "data-session-lock-lamp" in html
    assert "data-mismatch" in html
    # 页面必须消费列表行的 colony_locked 字段
    assert "colony_locked" in html
    # 领取按钮的禁用闸与锁态联动
    assert "data-claim-submit" in html
    assert ".disabled" in html and "locked" in html


def test_shared_frontend_layer_defines_lock_gate_mapping():
    js = (FRONTEND / "assets" / "app.js").read_text(encoding="utf-8")
    assert "lockGate" in js
    # 映射必须是显式布尔口径，不允许凭 operator/签名推断可领
    assert "canClaim" in js and "lampClass" in js


def test_css_has_distinct_lamp_states():
    css = (FRONTEND / "assets" / "app.css").read_text(encoding="utf-8")
    assert ".lamp.on" in css and ".lamp.off" in css
    # 开锁态灯必须是警示红系，不得复用可领绿
    off_rule = css.split(".lamp.off", 1)[1].split("}", 1)[0]
    assert ("warn" in off_rule or "#a33b2c" in off_rule or "red" in off_rule.lower())


# ---------- API 形状：场次领取戳必须带锁态主键回指 ----------

def test_sessions_list_carries_colony_lock_state(hp_world):
    r = hp_world["client"].get("/api/sessions", headers=hp_world["auth"])
    assert r.status_code == 200, r.text
    rows = r.json()
    ghost = next(s for s in rows if s["session_code"] == GHOST_CODE)
    assert "colony_locked" in ghost
    assert ghost["colony_locked"] == 0
    # 已锁对照群场次（本夹具未给 12 号建场次）——至少字段对全部行存在
    assert all("colony_locked" in s for s in rows)


# ---------- 纯映射实跑：开锁态绝不能映成可领取绿 ----------

def test_lock_gate_mapping_open_is_not_claimable_under_node(tmp_path):
    node = shutil.which("node")
    if not node:
        pytest.skip("环境无 node，跳过前端纯映射实跑")
    harness = tmp_path / "lock_gate_harness.js"
    harness.write_text(
        textwrap.dedent(
            """
            global.window = global;
            const fs = require('fs');
            const appJs = fs.readFileSync(process.env.HP_APP_JS, 'utf8');
            eval(appJs);
            const g = global.HP && global.HP.lockGate;
            if (typeof g !== 'function') { console.error('NO_LOCKGATE'); process.exit(3); }
            const open = g({ locked: 0 });
            const locked = g({ locked: 1 });
            const missing = g({});
            console.log(JSON.stringify({ open, locked, missing }));
            if (open.canClaim !== false || open.locked !== false) {
              console.error('OPEN_STATE_MAPPED_CLAIMABLE', JSON.stringify(open)); process.exit(1);
            }
            if (locked.canClaim !== true || locked.locked !== true) {
              console.error('LOCKED_STATE_NOT_CLAIMABLE', JSON.stringify(locked)); process.exit(2);
            }
            if (missing.canClaim !== false) {
              console.error('MISSING_LOCK_TREATED_OPEN', JSON.stringify(missing)); process.exit(4);
            }
            """
        ),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [node, str(harness)],
        env={**__import__("os").environ, "HP_APP_JS": str(FRONTEND / "assets" / "app.js")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, f"node 映射实跑失败: rc={proc.returncode}\n{proc.stderr}\n{proc.stdout}"
    payload = json.loads(proc.stdout.strip().splitlines()[-1])
    assert payload["open"]["canClaim"] is False
    assert payload["locked"]["canClaim"] is True


# ---------- 操作审计页（五页走查首站）与对账数据 ----------

def test_audit_page_served_and_wired_to_reconcile(client):
    r = _get(client, "/audit.html")
    assert r.status_code == 200, "操作审计页 /audit.html 必须存在"
    html = r.text
    assert "/api/audit/lock-gate" in html
    assert "/api/journal" in html
    assert "锁态" in html and "领取" in html


def test_extract_page_does_not_hide_open_colonies_behind_filter(client):
    """开锁态蜂群必须在领取页可见但被禁领（红灯+禁用），而不是被下拉过滤藏起来，
    更不得被映成可领取绿。旧实现用 colonies.filter(c => c.locked) 把未锁群直接藏掉。"""
    html = _get(client, "/extract.html").text
    assert "colonies.filter((c) => c.locked)" not in html
    # 未锁群要出现在选择数据里，并由锁态闸决定按钮可用性
    assert "renderClaimGate" in html
    assert "openColony" in html or "selectedColony" in html or "claimColony" in html
