/** hivepress 前端公共层：登录、请求、导航、提示 */
(function (global) {
  const TOKEN_KEY = "hivepress_token";
  const USER_KEY = "hivepress_user";

  function token() {
    return localStorage.getItem(TOKEN_KEY) || "";
  }

  function user() {
    try {
      return JSON.parse(localStorage.getItem(USER_KEY) || "null");
    } catch (_) {
      return null;
    }
  }

  function saveSession(payload) {
    localStorage.setItem(TOKEN_KEY, payload.token);
    localStorage.setItem(USER_KEY, JSON.stringify(payload.user));
  }

  function clearSession() {
    localStorage.removeItem(TOKEN_KEY);
    localStorage.removeItem(USER_KEY);
  }

  function toast(msg, isErr) {
    let el = document.getElementById("hp-toast");
    if (!el) {
      el = document.createElement("div");
      el.id = "hp-toast";
      el.className = "toast";
      document.body.appendChild(el);
    }
    el.textContent = msg;
    el.classList.toggle("err", !!isErr);
    el.classList.add("show");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.remove("show"), 3200);
  }

  async function api(path, opts) {
    const options = opts || {};
    const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
    const t = token();
    if (t) headers.Authorization = "Bearer " + t;
    const res = await fetch(path, {
      method: options.method || "GET",
      headers,
      body: options.body ? JSON.stringify(options.body) : undefined,
    });
    let data = null;
    const text = await res.text();
    try {
      data = text ? JSON.parse(text) : null;
    } catch (_) {
      data = { detail: text };
    }
    if (!res.ok) {
      const detail = (data && data.detail) || res.statusText || "请求失败";
      const err = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
      err.status = res.status;
      throw err;
    }
    return data;
  }

  async function login(loginName, password) {
    const payload = await api("/api/login", {
      method: "POST",
      body: { login_name: loginName, password },
    });
    saveSession(payload);
    return payload;
  }

  function requireAuth() {
    if (!token()) {
      location.href = "/login.html";
      return false;
    }
    return true;
  }

  function mountNav(active) {
    const links = [
      ["/", "总览", "index"],
      ["/audit.html", "操作审计", "audit"],
      ["/yard.html", "蜂场群势", "yard"],
      ["/extract.html", "摇蜜场次", "extract"],
      ["/drums.html", "蜜桶封存", "drums"],
      ["/grade.html", "定级出证", "grade"],
      ["/cold.html", "冷库出库", "cold"],
      ["/stubs.html", "空桩与互斥", "stubs"],
    ];
    const nav = document.getElementById("nav");
    if (!nav) return;
    nav.innerHTML = links
      .map(([href, label, key]) => {
        const cls = key === active ? "active" : "";
        return `<a class="${cls}" href="${href}">${label}</a>`;
      })
      .join("");
    const who = document.getElementById("who");
    const u = user();
    if (who && u) {
      who.textContent = `${u.display}（${u.role_code}）`;
    }
    const logout = document.getElementById("logout");
    if (logout) {
      logout.onclick = () => {
        clearSession();
        location.href = "/login.html";
      };
    }
  }

  function badge(text, kind) {
    const k = kind || "";
    return `<span class="badge ${k}">${text}</span>`;
  }

  function fmtBool(v) {
    return v ? "是" : "否";
  }

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fillSelect(sel, rows, valueKey, labelFn) {
    if (!sel) return;
    const cur = sel.value;
    sel.innerHTML = rows
      .map((r) => `<option value="${r[valueKey]}">${escapeHtml(labelFn(r))}</option>`)
      .join("");
    if (cur) sel.value = cur;
  }

  /**
   * hp_f01 锁态闸纯映射：锁态灯只认 colonies.locked 主键（1=已锁）。
   * 任何 operator / 工段长签 / 角色都不得参与判定；locked 缺失按未锁处理。
   * 返回的 canClaim 是摇蜜场次领取按钮的唯一前端闸口（后端事务闸才是最终口径）。
   */
  function lockGate(colony) {
    const locked = !!(colony && Number(colony.locked) === 1);
    return {
      locked,
      canClaim: locked,
      lampClass: locked ? "lamp on" : "lamp off",
      lampText: locked ? "群势已锁" : "群势未锁",
      hint: locked
        ? "锁态主键 locked=1：核验通过，可领取正式摇蜜场次"
        : "锁态主键 locked=0：开锁态禁领正式场次，领取口已封",
    };
  }

  /** 锁态灯 HTML（蜂场群势页为主面，摇蜜场次页为只读回显；分屏同口径）。 */
  function lockLampHtml(locked, extraAttrs) {
    const gate = lockGate({ locked: locked ? 1 : 0 });
    const attrs = extraAttrs || "";
    return (
      `<span class="${gate.lampClass}" data-lock-lamp="${gate.locked ? "on" : "off"}" ` +
      `data-lock-source="colonies.locked" ${attrs} title="${escapeHtml(gate.hint)}">` +
      `<i class="lamp-dot"></i>${gate.lampText}</span>`
    );
  }

  global.HP = {
    api,
    login,
    logout: clearSession,
    requireAuth,
    mountNav,
    toast,
    user,
    token,
    badge,
    fmtBool,
    escapeHtml,
    fillSelect,
    lockGate,
    lockLampHtml,
  };
})(window);
