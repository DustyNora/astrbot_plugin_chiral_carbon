/* 验证监控面板前端逻辑
 * - 通过 AstrBotPluginView bridge 调用插件 Web API（endpoint: dashboard 等）
 * - 10 秒自动刷新 + 手动刷新 + 会话倒计时本地走秒
 * - 控制台：全局配置读写、取消会话、群开关
 * - 主题由 bridge 注入的 CSS tokens 与 <html data-theme> 控制
 */

const bridge = window.AstrBotPluginView;
const REFRESH_INTERVAL = 10_000;

const el = {
  status: document.getElementById("plugin-status"),
  refresh: document.getElementById("refresh-btn"),
  statGrid: document.getElementById("stat-grid"),
  sessions: document.getElementById("sessions"),
  sessionCount: document.getElementById("session-count"),
  groups: document.getElementById("groups"),
  groupCount: document.getElementById("group-count"),
  recent: document.getElementById("recent"),
  meta: document.getElementById("meta"),
  cfgStatus: document.getElementById("cfg-status"),
  cfgHint: document.getElementById("cfg-hint"),
  cfgSave: document.getElementById("cfg-save"),
  envStatus: document.getElementById("env-status"),
  envList: document.getElementById("env-list"),
};

let lastData = null;
let loading = false;
let cfgDirty = false;
let currentSettings = null;

/* 运行日志选项卡：进行中 / 群组 / 记录（合并为一张卡片，状态本地记忆） */
const LOG_TAB_KEY = "chiral.log.tab";
const LOG_TABS = ["sessions", "groups", "recent"];
let logTab = "sessions";

function switchLogTab(tab) {
  logTab = LOG_TABS.includes(tab) ? tab : "sessions";
  document.querySelectorAll("#log-tabs button").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.logTab === logTab);
  });
  document.querySelectorAll("[data-log-view]").forEach((view) => {
    view.hidden = view.dataset.logView !== logTab;
  });
  try {
    sessionStorage.setItem(LOG_TAB_KEY, logTab);
  } catch (err) {
    /* 隐私模式下忽略 */
  }
}

/* 控制台表单绑定（key -> 控件与类型） */
const CFG_BINDINGS = [
  { key: "groupPermissionMode", id: "cfg-groupPermissionMode", type: "sel" },
  { key: "groupList", id: "cfg-groupList", type: "list" },
  { key: "questionSource", id: "cfg-questionSource", type: "seg" },
  { key: "localChiralCount", id: "cfg-localChiralCount", type: "str" },
  { key: "verifyTimeout", id: "cfg-verifyTimeout", type: "num" },
  { key: "maxAttempts", id: "cfg-maxAttempts", type: "num" },
  { key: "penaltyMode", id: "cfg-penaltyMode", type: "sel" },
  { key: "banDays", id: "cfg-banDays", type: "num" },
  { key: "muteDuringVerify", id: "cfg-muteDuringVerify", type: "bool" },
  { key: "recallWrongAnswer", id: "cfg-recallWrongAnswer", type: "bool" },
  { key: "sendButtons", id: "cfg-sendButtons", type: "bool" },
  { key: "sendAt", id: "cfg-sendAt", type: "bool" },
  { key: "carbonApiUrl", id: "cfg-carbonApiUrl", type: "str" },
];

/* ---------- 工具 ---------- */

function esc(value) {
  return String(value ?? "").replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]
  );
}

function fmtTime(ts) {
  if (!ts) return "-";
  const d = new Date(Number(ts) * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(
    d.getMinutes()
  )}`;
}

function fmtCountdown(seconds) {
  const s = Math.max(0, Math.round(seconds));
  const m = Math.floor(s / 60);
  return m > 0 ? `${m}分${String(s % 60).padStart(2, "0")}秒` : `${s}秒`;
}

const STATUS_META = {
  passed: { label: "通过", cls: "pill-green" },
  failed: { label: "失败", cls: "pill-red" },
  expired: { label: "超时", cls: "pill-orange" },
  pending: { label: "进行中", cls: "pill-blue" },
  bypassed: { label: "绕过", cls: "pill-purple" },
};

const TYPE_META = {
  carbon: { label: "🧪 手性碳" },
  math: { label: "🔢 数字" },
  "-": { label: "—" },
};

function statusPill(status) {
  const meta = STATUS_META[status] || { label: esc(status || "-"), cls: "pill-gray" };
  return `<span class="pill ${meta.cls}">${esc(meta.label)}</span>`;
}

function typeLabel(type) {
  const meta = TYPE_META[type];
  return meta ? meta.label : esc(type || "-");
}

/* ---------- 渲染 ---------- */

function renderStats(overview) {
  const passRate = overview.pass_rate ?? 0;
  const cards = [
    { cls: "stat-accent", label: "总验证", value: overview.total ?? 0 },
    { cls: "stat-teal", label: "通过率", value: `${passRate}%` },
    { cls: "stat-green", label: "通过", value: overview.passed ?? 0 },
    { cls: "stat-red", label: "失败", value: overview.failed ?? 0 },
    { cls: "stat-orange", label: "超时", value: overview.expired ?? 0 },
    { cls: "stat-purple", label: "进行中", value: overview.pending ?? 0 },
  ];
  el.statGrid.innerHTML = cards
    .map(
      (c) => `
      <div class="glass stat-card ${c.cls}">
        <div class="stat-value">${esc(c.value)}</div>
        <div class="stat-label">${esc(c.label)}</div>
      </div>`
    )
    .join("");
}

function renderSessions(sessions) {
  el.sessionCount.textContent = String(sessions.length);
  if (!sessions.length) {
    el.sessions.innerHTML = `<div class="empty">当前没有进行中的验证会话</div>`;
    return;
  }
  el.sessions.innerHTML = sessions
    .map((s) => {
      const used = s.max_attempts > 0 ? s.attempts / s.max_attempts : 0;
      const barCls = used >= 1 ? "danger" : used >= 0.6 ? "warn" : "";
      const remain = s.remaining_attempts;
      return `
      <div class="row" data-expires-at="${Number(s.expires_at) || 0}">
        <div class="row-main">
          <div class="row-title">群 ${esc(s.group_id)} · 用户 ${esc(s.user_id)}</div>
          <div class="row-sub">
            ${s.is_test ? "🧪 测试 · " : ""}${esc(typeLabel(s.verify_type))}${
              s.hard_mode ? " · 困难模式" : ""
            }${
              s.verify_type === "carbon" ? ` · ${s.region_count} 个区域` : ""
            } · 剩余 ${remain}/${s.max_attempts} 次
          </div>
        </div>
        <div class="row-side">
          <div class="bar"><div class="bar-fill ${barCls}" style="width:${Math.min(
        100,
        Math.round(used * 100)
      )}%"></div></div>
          <span class="countdown" data-base="${Number(s.expires_in) || 0}">${esc(
        fmtCountdown(s.expires_in)
      )}</span>
          ${statusPill("pending")}
          <button class="btn btn-small btn-danger-text" data-cancel-group="${esc(
            s.group_id
          )}" data-cancel-user="${esc(s.user_id)}" title="取消该会话（不踢人）">取消</button>
        </div>
      </div>`;
    })
    .join("");
}

function renderGroups(groups) {
  el.groupCount.textContent = String(groups.length);
  if (!groups.length) {
    el.groups.innerHTML = `<div class="empty">暂无群数据（开启验证后自动记录）</div>`;
    return;
  }
  el.groups.innerHTML = groups
    .map((g) => {
      const st = g.stats || {};
      const finished = (st.passed || 0) + (st.failed || 0) + (st.expired || 0);
      const rate = finished > 0 ? Math.round(((st.passed || 0) / finished) * 100) : null;
      const globalSource = lastData?.settings?.questionSource || "local";
      const overrideSource = g.questionSource || "";
      const effSource = overrideSource || globalSource;
      const sourceLabel = { local: "本地", auto: "自动", api: "API" }[effSource] || effSource;
      const sourceOptions = [
        ["", "跟随全局"],
        ["local", "本地"],
        ["auto", "自动"],
        ["api", "API"],
      ]
        .map(
          ([v, label]) =>
            `<option value="${v}"${overrideSource === v ? " selected" : ""}>${label}</option>`
        )
        .join("");
      return `
      <div class="row">
        <div class="row-main">
          <div class="row-title">群 ${esc(g.group_id)}</div>
          <div class="row-sub">
            总 ${st.total ?? 0} · 通过 ${st.passed ?? 0} · 失败 ${st.failed ?? 0} · 超时 ${
              st.expired ?? 0
            } · 绕过 ${st.bypassed ?? 0}${rate !== null ? ` · 通过率 ${rate}%` : ""}
          </div>
        </div>
        <div class="row-side">
          ${g.hardMode ? `<span class="pill pill-purple">困难</span>` : ""}
          <span class="pill ${overrideSource ? "pill-blue" : "pill-gray"}">题源 ${sourceLabel}${
            overrideSource ? " · 本群" : ""
          }</span>
          <select
            class="group-source"
            data-gsource-group="${esc(g.group_id)}"
            title="本群题源（全局默认：${esc(globalSource)}）"
          >${sourceOptions}</select>
          ${g.useCarbonMode ? `<span class="pill pill-blue">手性碳</span>` : `<span class="pill pill-gray">数字</span>`}
          ${
            g.enabled
              ? `<span class="pill pill-green">已开启</span>`
              : `<span class="pill pill-gray">已关闭</span>`
          }
          <button class="btn btn-small ${
            g.enabled ? "btn-danger-text" : "btn-success-text"
          }" data-gtoggle-group="${esc(g.group_id)}" data-gtoggle-to="${g.enabled ? "0" : "1"}">
            ${g.enabled ? "关闭" : "开启"}
          </button>
        </div>
      </div>`;
    })
    .join("");
}

function renderRecent(records) {
  if (!records.length) {
    el.recent.innerHTML = `<div class="empty">暂无验证记录</div>`;
    return;
  }
  el.recent.innerHTML = records
    .map((r) => {
      const t = typeLabel(r.type);
      const extra =
        r.type === "carbon" && r.attempts
          ? ` · 尝试 ${r.attempts} 次`
          : r.attempts
            ? ` · 尝试 ${r.attempts} 次`
            : "";
      return `
      <div class="row">
        <div class="row-main">
          <div class="row-title">群 ${esc(r.group_id)} · 用户 ${esc(r.user_id)}</div>
          <div class="row-sub">${esc(t)}${extra} · ${esc(fmtTime(r.created_at))}</div>
        </div>
        <div class="row-side">${statusPill(r.status)}</div>
      </div>`;
    })
    .join("");
}

function renderError(message) {
  if (!el.statGrid.querySelector(".error-banner")) {
    const banner = document.createElement("div");
    banner.className = "error-banner";
    banner.textContent = `⚠️ ${message}`;
    el.statGrid.prepend(banner);
  }
}

/* ---------- 控制台 ---------- */

function setCfgStatus(text, cls) {
  el.cfgStatus.textContent = text;
  el.cfgStatus.className = `pill ${cls || "pill-gray"}`;
}

function setCfgHint(text, cls) {
  el.cfgHint.textContent = text;
  el.cfgHint.className = `ctrl-hint ${cls || ""}`;
  if (text) setTimeout(() => { if (el.cfgHint.textContent === text) el.cfgHint.textContent = ""; }, 4000);
}

function renderSettings(settings) {
  currentSettings = settings || {};
  if (cfgDirty) return; // 用户正在编辑时不覆盖
  for (const b of CFG_BINDINGS) {
    const node = document.getElementById(b.id);
    if (!node) continue;
    if (b.type === "bool") node.checked = !!currentSettings[b.key];
    else if (b.type === "seg") {
      node.querySelectorAll("button").forEach((btn) =>
        btn.classList.toggle("active", btn.dataset.v === currentSettings[b.key])
      );
    } else if (b.type === "list") {
      const values = currentSettings[b.key];
      node.value = Array.isArray(values) ? values.join("\n") : String(values || "");
    } else node.value = currentSettings[b.key] ?? "";
  }
  setCfgStatus(cfgDirty ? "有修改" : "已同步", cfgDirty ? "pill-orange" : "pill-green");
}

function collectSettings() {
  const body = {};
  for (const b of CFG_BINDINGS) {
    const node = document.getElementById(b.id);
    if (!node) continue;
    if (b.type === "bool") body[b.key] = node.checked;
    else if (b.type === "seg") {
      const active = node.querySelector("button.active");
      body[b.key] = active ? active.dataset.v : undefined;
    } else if (b.type === "list") {
      body[b.key] = [...new Set(node.value.split(/[\r\n,，;；]+/).map((x) => x.trim()).filter(Boolean))];
    } else body[b.key] = node.value;
  }
  return body;
}

function markDirty() {
  cfgDirty = true;
  setCfgStatus("有修改", "pill-orange");
}

async function saveSettings() {
  el.cfgSave.disabled = true;
  try {
    const result = await bridge.apiPost("config/save", collectSettings());
    const saved = (result && result.saved) || [];
    const errors = (result && result.errors) || [];
    if (errors.length) {
      setCfgHint(`部分项未保存：${errors.map((e) => e.key).join("、")}`, "err");
    } else {
      setCfgHint("✅ 已保存" + (result?.persisted ? "并写入插件配置" : ""), "ok");
    }
    cfgDirty = false;
    setCfgStatus("已同步", "pill-green");
    // 立即刷新展示（保存后配置可能影响其他区块显示）
    if (saved.length) await load();
  } catch (err) {
    setCfgHint(`保存失败：${err?.message || err}`, "err");
  } finally {
    el.cfgSave.disabled = false;
  }
}

async function cancelSession(groupId, userId) {
  try {
    const result = await bridge.apiPost("session/cancel", {
      group_id: groupId,
      user_id: userId,
    });
    setCfgHint(result?.cancelled ? "✅ 会话已取消" : "会话不存在或已结束", result?.cancelled ? "ok" : "err");
    await load();
  } catch (err) {
    setCfgHint(`操作失败：${err?.message || err}`, "err");
  }
}

async function toggleGroup(groupId, enable) {
  try {
    await bridge.apiPost("group/config", { group_id: groupId, enabled: enable });
    setCfgHint(`✅ 群 ${groupId} 验证已${enable ? "开启" : "关闭"}`, "ok");
    await load();
  } catch (err) {
    setCfgHint(`操作失败：${err?.message || err}`, "err");
  }
}

async function addGroup() {
  const input = document.getElementById("group-add-input");
  const groupRef = String(input?.value || "").trim();
  if (!groupRef) {
    setCfgHint("请输入群号、group_openid 或完整 UMO", "err");
    return;
  }
  try {
    const result = await bridge.apiPost("group/config", {
      group_id: groupRef,
      enabled: true,
    });
    if (input) input.value = "";
    setCfgHint(`✅ 已添加并启用分群 ${result?.group_id || groupRef}`, "ok");
    await load();
    switchLogTab("groups");
  } catch (err) {
    setCfgHint(`添加分群失败：${err?.message || err}`, "err");
  }
}

async function setGroupSource(groupId, source) {
  try {
    await bridge.apiPost("group/config", {
      group_id: groupId,
      questionSource: source || "",
    });
    setCfgHint(
      source ? `✅ 群 ${groupId} 题源已设为 ${source}` : `✅ 群 ${groupId} 题源已跟随全局`,
      "ok"
    );
    await load();
  } catch (err) {
    setCfgHint(`操作失败：${err?.message || err}`, "err");
    await load();
  }
}

/* ---------- 运行环境 ---------- */

const ENV_META = {
  rdkit: { name: "🧪 RDKit", desc: "本地随机出题 & SMILES 手性分析（渲染分子结构图）" },
  pillow: { name: "🖼️ Pillow", desc: "本地出题叠加区域网格与代号（依赖 RDKit 一起安装）" },
  aiohttp: { name: "🌐 aiohttp", desc: "远程题源与 QQ 官方接口请求（可选）" },
};

let installing = false;

function setEnvStatus(text, cls) {
  el.envStatus.textContent = text;
  el.envStatus.className = `pill ${cls || "pill-gray"}`;
}

function renderEnv(env) {
  if (!env) return;
  const order = ["rdkit", "pillow", "aiohttp"];
  el.envList.innerHTML = order
    .map((key) => {
      const meta = ENV_META[key] || { name: key, desc: "" };
      const dep = env[key] || { ok: false, installed: false, version: "", error: "" };
      const broken = !dep.ok && !!dep.installed;
      const pill = dep.ok
        ? `<span class="pill pill-green">✅ 已安装</span>`
        : broken
          ? `<span class="pill pill-orange" title="${esc(dep.error || "")}">⚠️ 导入异常</span>`
          : `<span class="pill pill-orange">❌ 未安装</span>`;
      const ver = dep.version ? `<span class="env-ver">v${esc(dep.version)}</span>` : "";
      const err = broken && dep.error
        ? `<span class="env-error" title="${esc(dep.error)}">${esc(dep.error)}</span>`
        : "";
      const canInstall = ["rdkit", "pillow"].includes(key);
      const installBtn = !dep.ok && canInstall
        ? `<button class="btn btn-small btn-success-text" data-env-install="${key}" data-env-force="${broken ? "1" : "0"}">${broken ? "修复重装" : "一键安装"}</button>`
        : "";
      return `
      <div class="env-row">
        <div class="env-info">
          <span class="env-name">${esc(meta.name)}</span>
          <span class="env-desc">${esc(meta.desc)}</span>${err}
        </div>
        <div class="env-actions">${ver}${pill}${installBtn}</div>
      </div>`;
    })
    .join("");
  setEnvStatus(
    env.local_source_ready ? "本地题源可用" : "本地题源不可用",
    env.local_source_ready ? "pill-green" : "pill-orange"
  );
}

async function installEnv(pkg, force = false) {
  if (installing) return;
  installing = true;
  setEnvStatus(
    force ? "修复重装中…（RDKit 较大，可能需要 1-3 分钟）" : "安装中…（RDKit 较大，可能需要 1-3 分钟）",
    "pill-blue"
  );
  const btn = el.envList.querySelector(`[data-env-install="${pkg}"]`);
  if (btn) {
    btn.disabled = true;
    btn.textContent = force ? "修复中…" : "安装中…";
  }
  try {
    const result = await bridge.apiPost("env/install", { packages: [pkg], force });
    if (result?.ok) {
      setCfgHint(`✅ ${pkg} ${force ? "已修复" : "安装成功"}，本地题源已可用（无需重启）`, "ok");
    } else if (result?.restart_required) {
      setCfgHint(`⚠️ ${pkg} 已写入运行环境，但当前进程仍无法导入，请重启 AstrBot 后生效`, "err");
    } else {
      const out = String(result?.output || "").slice(-200);
      setCfgHint(`❌ ${pkg} ${force ? "修复" : "安装"}失败：${out || "请查看 AstrBot 日志"}`, "err");
    }
    renderEnv(result?.env);
  } catch (err) {
    setCfgHint(`安装请求失败：${err?.message || err}`, "err");
    setEnvStatus("安装失败", "pill-red");
  } finally {
    installing = false;
  }
}

/* ---------- 倒计时本地走秒 ---------- */

function tickCountdowns() {
  const now = Date.now() / 1000;
  document.querySelectorAll(".row[data-expires-at]").forEach((row) => {
    const cd = row.querySelector(".countdown");
    if (!cd) return;
    const expiresAt = Number(row.dataset.expiresAt) || 0;
    const left = Math.max(0, Math.round(expiresAt - now));
    cd.textContent = fmtCountdown(left);
    cd.classList.toggle("warn", left <= 60 && left > 20);
    cd.classList.toggle("danger", left <= 20);
  });
}

/* ---------- 数据加载 ---------- */

async function loadEnv() {
  try {
    renderEnv(await bridge.apiGet("env"));
  } catch (err) {
    setEnvStatus("环境检查失败", "pill-red");
    el.envList.innerHTML = `<div class="empty">环境检查失败：${esc(err?.message || err)}</div>`;
  }
}

async function load(showSpin = false) {
  if (loading) return;
  loading = true;
  if (showSpin) el.refresh.classList.add("spinning");
  try {
    const data = await bridge.apiGet("dashboard");
    lastData = data;

    // 清除旧的错误提示
    el.statGrid.querySelector(".error-banner")?.remove();

    const plugin = data.plugin || {};
    el.status.textContent = plugin.enabled ? "● 运行中" : "○ 已停用";
    el.status.className = `pill ${plugin.enabled ? "pill-green" : "pill-gray"}`;

    renderStats(data.overview || {});
    renderSessions(data.sessions || []);
    renderGroups(data.groups || []);
    renderRecent(data.recent || []);
    renderSettings(data.settings || {});

    el.meta.textContent = `v${plugin.version || "-"} · 更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
  } catch (err) {
    renderError(`加载监控数据失败：${err?.message || err}`);
  } finally {
    loading = false;
    if (showSpin) el.refresh.classList.remove("spinning");
  }
}

/* ---------- 初始化 ---------- */

await bridge.ready();

el.refresh.addEventListener("click", () => load(true));
setInterval(load, REFRESH_INTERVAL);
setInterval(tickCountdowns, 1000);

/* 控制台事件 */
for (const b of CFG_BINDINGS) {
  const node = document.getElementById(b.id);
  if (!node) continue;
  if (b.type === "seg") {
    node.addEventListener("click", (ev) => {
      const btn = ev.target.closest("button[data-v]");
      if (!btn) return;
      node.querySelectorAll("button").forEach((x) => x.classList.remove("active"));
      btn.classList.add("active");
      markDirty();
    });
  } else {
    node.addEventListener("change", markDirty);
  }
}
el.cfgSave.addEventListener("click", saveSettings);

/* 环境卡片：一键安装（事件委托） */
el.envList.addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-env-install]");
  if (btn) installEnv(btn.dataset.envInstall, btn.dataset.envForce === "1");
});

/* 会话取消 / 群开关（事件委托） */
el.sessions.addEventListener("click", (ev) => {  const btn = ev.target.closest("[data-cancel-group]");
  if (btn) cancelSession(btn.dataset.cancelGroup, btn.dataset.cancelUser);
});
document.getElementById("group-add-btn")?.addEventListener("click", addGroup);
document.getElementById("group-add-input")?.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") addGroup();
});
el.groups.addEventListener("click", (ev) => {
  const btn = ev.target.closest("[data-gtoggle-group]");
  if (btn) toggleGroup(btn.dataset.gtoggleGroup, btn.dataset.gtoggleTo === "1");
});
el.groups.addEventListener("change", (ev) => {
  const sel = ev.target.closest("[data-gsource-group]");
  if (sel) setGroupSource(sel.dataset.gsourceGroup, sel.value);
});

/* 运行日志选项卡 */
document.getElementById("log-tabs")?.addEventListener("click", (ev) => {
  const btn = ev.target.closest("button[data-log-tab]");
  if (btn) switchLogTab(btn.dataset.logTab);
});
try {
  switchLogTab(sessionStorage.getItem(LOG_TAB_KEY) || "sessions");
} catch (err) {
  switchLogTab("sessions");
}

await load(true);
await loadEnv();
