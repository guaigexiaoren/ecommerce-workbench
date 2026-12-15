/* AI换图审核台：原生 JS，无构建。 */

const QC_LABELS = {
  person_identity_pose: "1 人物/动作",
  outfit_match: "2 搭配",
  background: "3 背景",
  garment_shape: "4 版型",
  garment_details: "5 细节",
  wearing_logic: "6 穿着",
  lighting: "7 光影",
  face_identity: "8 人脸身份",
};

const QC_VERDICT_LABELS = {
  pass: "通过",
  fail: "不通过",
  uncertain: "待定",
};

const QC_OVERALL_LABELS = {
  pass: "质检通过",
  fail: "质检不通过",
  uncertain: "质检待定",
  manual: "人工判定",
  manual_pass: "人工通过",
};

const STATUS_TEXT = {
  PENDING: "待处理",
  PROMPT_RUNNING: "分析服装/写提示词",
  GENERATE_RUNNING: "一次生成中",
  QC_RUNNING: "质检中",
  NEEDS_REVIEW: "待人工复核",
  UNKNOWN_BILLING: "计费不明",
  REDO_QUEUED: "重做排队",
  DONE: "已发布",
  ABANDONED: "已放弃",
  RUNNING: "生成中",
  SUCCEEDED: "成功",
  FAILED: "失败",
  TIMEOUT: "超时",
};

const ACTION_LABELS = {
  approve: "通过并发布",
  redo: "重新生成",
  redo_with_note: "带备注重新生成",
  abandon: "放弃",
  recover_result: "取回结果",
};

const CALL_STAGE_LABELS = {
  prompt: "服装分析",
  one_shot: "一次生成",
  generate: "一次生成",
  qc: "成品质检",
  qc_no_face: "无脸成品质检",
  face_select: "选脸",
  watermark_remove: "去水印",
  watermark_audit: "水印审计",
  pilot_face_swap: "试换脸",
};

const CALL_STATE_LABELS = {
  prepared: "待发送",
  sent: "已发送",
  succeeded: "成功",
  failed_known: "已知失败",
  unknown: "计费不明",
};

const ALERT_KIND_LABELS = {
  model_missing: "缺模特图",
  model_too_few: "模特图数量不足",
  whole_missing: "缺整体图",
  detail_too_few: "细节图不足",
  clothing_too_few: "服装图不足",
  face_missing: "人脸库缺图",
  face_too_few: "人脸图不足",
  face_multiple: "人脸图过多",
  unknown_role: "未知细节目录",
  task_type_unknown: "无法判断上装/下装/套装",
  layout_legacy: "存在旧目录结构",
  nas_down: "NAS 不可访问",
  unknown_billing: "计费不明",
  confirm_copy_failed: "写确认图失败",
  deliver_failed: "写对比图失败",
};

const FILTERS = [
  ["all", "全部"],
  ["NEEDS_REVIEW", "待复核"],
  ["UNKNOWN_BILLING", "计费不明"],
  ["DONE", "已发布"],
  ["REDO_QUEUED", "重做中"],
];

let currentFilter = "NEEDS_REVIEW";
let currentProject = "";
let currentFrom = "";
let currentTo = "";
let currentDate = "";
let availableDates = [];
let projects = [];
let projectScope = null;
let scanPreview = null;
let scanSelected = new Set();
let scanSubmitting = false;
let stageSubmitting = false;
let jobPollSeq = 0;
let deciding = false;
let currentGroupGid = "";
let currentGroup = null;
let confirmOrderEditing = false;
let confirmOrderDraft = [];
let confirmOrderSaving = false;
let confirmOrderError = "";
let confirmOrderDragKey = "";
let activeFinish = null;
let finishNotice = null;

const CACHE_ROOT = `review:v2:${location.origin}`;

function cacheGet(name) {
  try {
    const raw = localStorage.getItem(`${CACHE_ROOT}:${name}`);
    if (!raw) return null;
    const value = JSON.parse(raw);
    return value && value.data !== undefined ? value : null;
  } catch (e) {
    return null;
  }
}

function cacheSet(name, data) {
  const key = `${CACHE_ROOT}:${name}`;
  const payload = JSON.stringify({ savedAt: Date.now(), data });
  try {
    localStorage.setItem(key, payload);
  } catch (e) {
    try {
      const keys = Object.keys(localStorage)
        .filter(k => k.startsWith(`${CACHE_ROOT}:detail:`))
        .sort();
      for (const oldKey of keys.slice(0, Math.max(0, keys.length - 20))) {
        localStorage.removeItem(oldKey);
      }
      localStorage.setItem(key, payload);
    } catch (_) { /* storage unavailable */ }
  }
}

function cacheDelete(name) {
  try { localStorage.removeItem(`${CACHE_ROOT}:${name}`); } catch (e) { /* ignore */ }
}

function cacheClearList() {
  try {
    for (const key of Object.keys(localStorage)) {
      if (key.startsWith(`${CACHE_ROOT}:list:`) || key === `${CACHE_ROOT}:overview`) {
        localStorage.removeItem(key);
      }
    }
  } catch (e) { /* ignore */ }
}

function cacheClearGroup(gid) {
  cacheDelete(`detail:${gid}`);
  cacheClearList();
}

function getCookie(name) {
  return document.cookie.split(";").map(s => s.trim()).find(s => s.startsWith(name + "="))?.split("=").slice(1).join("=") || "";
}

function esc(value) {
  return String(value == null ? "" : value)
    .replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}

function fmtTime(value) {
  if (!value) return "";
  const d = new Date(value);
  if (isNaN(d.getTime())) return String(value);
  const pad = n => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ` +
    `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

function csrfCookieName() {
  const port = location.port || (location.protocol === "https:" ? "443" : "80");
  return `review_csrf_${port}`;
}

async function api(path, options = {}) {
  const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
  const csrf = getCookie(csrfCookieName());
  if (csrf) headers["X-Review-Token"] = csrf;
  const response = await fetch(path, Object.assign({ credentials: "same-origin" }, options, { headers }));
  if (!response.ok) {
    let message = response.status + " " + response.statusText;
    try {
      const data = await response.json();
      if (data.error) message = data.error;
    } catch (e) { /* ignore */ }
    throw new Error(message);
  }
  const type = response.headers.get("content-type") || "";
  return type.includes("json") ? response.json() : response.text();
}

function statusBadge(status, label) {
  return `<span class="badge ${esc(status)}">${esc(label || STATUS_TEXT[status] || status)}</span>`;
}

function qcLabel(overall) {
  if (!overall) return "-";
  return QC_OVERALL_LABELS[overall] || overall;
}

function qcBadge(overall) {
  if (!overall) return '<span class="muted">-</span>';
  if (overall === "manual_pass") return '<span class="badge DONE">人工通过</span>';
  const cls = overall === "pass" ? "DONE" : overall === "fail" ? "UNKNOWN_BILLING" : "NEEDS_REVIEW";
  return `<span class="badge ${cls}">${esc(qcLabel(overall))}</span>`;
}

function openModal(src) {
  document.getElementById("modal-img").src = src;
  document.getElementById("modal").classList.remove("hidden");
}

function closeModal(event) {
  if (event && event.target && event.target.id === "modal-img") return;
  document.getElementById("modal").classList.add("hidden");
}

function anyModalOpen() {
  return ["modal", "scan-modal"].some(id => {
    const el = document.getElementById(id);
    return el && !el.classList.contains("hidden");
  });
}

function closeScanModal(event) {
  if (event && event.target && event.target.id !== "scan-modal") return;
  document.getElementById("scan-modal").classList.add("hidden");
  scanSubmitting = false;
}

async function openScanModal() {
  scanPreview = null;
  scanSelected = new Set();
  scanSubmitting = false;
  document.getElementById("scan-modal").classList.remove("hidden");
  document.getElementById("scan-body").innerHTML = '<div class="muted">正在扫描 NAS…</div>';
  await loadScanPreview();
}

async function loadScanPreview() {
  const body = document.getElementById("scan-body");
  try {
    const data = await api("/api/scan/preview");
    scanPreview = data;
    scanSelected = new Set((data.ready || []).map((_, i) => i));
    body.innerHTML = renderScanPreview(data);
    updateScanSelection();
  } catch (e) {
    scanPreview = null;
    body.innerHTML = `<div class="banner red">扫描失败：${esc(e.message)}</div>`;
  }
}

function renderScanPreview(data) {
  const scope = ((data.scope && data.scope.projects) || []).join("、") || "未配置";
  const ready = data.ready || [];
  const blocked = data.blocked || [];
  const warnings = data.warnings || [];
  let html = `<div class="scan-meta">扫描范围：<b>${esc(scope)}</b>` +
    (data.existing ? ` · 已有任务货号 ${data.existing} 个` : "") + `</div>`;
  html += warnings.map(w => `<div class="banner amber">${esc(w)}</div>`).join("");
  if (ready.length) {
    html += `<div class="table-wrap"><table class="scan-table">
      <thead><tr>
        <th><input type="checkbox" id="scan-all" checked onchange="toggleScanAll(this.checked)"></th>
        <th>日期</th><th>货号</th><th>类型</th><th>模特图</th><th>服装图</th><th>预计调用</th>
      </tr></thead><tbody>
      ${ready.map((r, i) => `<tr>
        <td><input type="checkbox" class="scan-check" data-index="${i}" checked onchange="updateScanSelection()"></td>
        <td>${esc(r.date || "无日期")}</td>
        <td><b>${esc(r.sku)}</b>${(r.unknown_roles || []).length ? `<div class="muted small">未知目录：${esc((r.unknown_roles || []).join("、"))}</div>` : ""}</td>
        <td>${esc(r.task_type)}</td>
        <td>${r.models}</td>
        <td>${r.whole} 整体 / ${r.detail} 细节</td>
        <td>${r.estimated_image_calls} 图片 / ${r.estimated_text_calls} 文本${r.existing_tasks != null ? `<div class="muted small">已有任务 ${r.existing_tasks}，将新增 ${r.new_tasks}</div>` : ""}</td>
      </tr>`).join("")}
      </tbody></table></div>
      <div class="banner amber scan-warning">确认后后台 Worker 会立即开始生成，会产生图片和文本调用费用。可先只勾选部分货号。</div>
      <div class="scan-actions">
        <span class="scan-estimate" id="scan-estimate"></span>
        <span>
          <button onclick="closeScanModal()">取消</button>
          <button class="primary" id="scan-submit" onclick="submitScan()">确认创建并开始生成</button>
        </span>
      </div>`;
  } else {
    html += '<div class="banner">NAS 上没有发现未建任务且素材齐全的新货号目录。</div>';
  }
  if (blocked.length) {
    html += `<details><summary>素材不完整 / 已暂缓（${blocked.length}）</summary>
      <div class="table-wrap"><table class="scan-table">
        <thead><tr><th>日期</th><th>货号</th><th>类型</th><th>原因</th></tr></thead>
        <tbody>${blocked.map(r => `<tr>
          <td>${esc(r.date || "无日期")}</td><td>${esc(r.sku)}</td>
          <td>${esc(r.task_type)}</td><td>${esc((r.reasons || []).join("；"))}</td>
        </tr>`).join("")}</tbody>
      </table></div>
    </details>`;
  }
  return html;
}

function toggleScanAll(checked) {
  document.querySelectorAll(".scan-check").forEach(box => { box.checked = checked; });
  updateScanSelection();
}

function updateScanSelection() {
  const boxes = Array.from(document.querySelectorAll(".scan-check"));
  scanSelected = new Set(
    boxes.filter(box => box.checked).map(box => Number(box.dataset.index))
  );
  const ready = (scanPreview && scanPreview.ready) || [];
  const rows = ready.filter((_, i) => scanSelected.has(i));
  const tasks = rows.reduce((sum, r) => sum + (r.estimated_tasks || r.models || 0), 0);
  const image = rows.reduce((sum, r) => sum + (r.estimated_image_calls || 0), 0);
  const text = rows.reduce((sum, r) => sum + (r.estimated_text_calls || 0), 0);
  const estimate = document.getElementById("scan-estimate");
  if (estimate) {
    estimate.textContent = rows.length
      ? `将创建 ${tasks} 个子任务，预计图片调用 ${image} 次、文本调用 ${text} 次`
      : "未选择货号";
  }
  const all = document.getElementById("scan-all");
  if (all) {
    all.checked = rows.length > 0 && rows.length === ready.length;
    all.indeterminate = rows.length > 0 && rows.length < ready.length;
  }
  const button = document.getElementById("scan-submit");
  if (button) {
    button.disabled = scanSubmitting || rows.length === 0;
    button.textContent = scanSubmitting ? "创建中…" : "确认创建并开始生成";
  }
}

async function submitScan() {
  if (scanSubmitting) return;
  const ready = (scanPreview && scanPreview.ready) || [];
  const rows = ready.filter((_, i) => scanSelected.has(i));
  if (!rows.length) return;
  const tasks = rows.reduce((sum, r) => sum + (r.estimated_tasks || r.models || 0), 0);
  const image = rows.reduce((sum, r) => sum + (r.estimated_image_calls || 0), 0);
  const text = rows.reduce((sum, r) => sum + (r.estimated_text_calls || 0), 0);
  if (!confirm(
    `将创建 ${tasks} 个子任务，预计图片调用 ${image} 次、文本调用 ${text} 次。\n` +
    "确认后后台 Worker 会立即开始生成并产生费用，继续吗？"
  )) return;
  scanSubmitting = true;
  updateScanSelection();
  try {
    const targets = rows.map(r => ({
      project: r.project, date: r.date, sku: r.sku,
    }));
    const res = await api("/api/scan", {
      method: "POST",
      body: JSON.stringify({ targets }),
    });
    scanSubmitting = false;
    if (!res.created) {
      const detail = (res.dropped || []).map(x => `${x.sku}: ${x.reason}`).join("\n");
      alert(`没有创建新任务：${detail || "素材已有任务或已发生变化"}`);
      await loadScanPreview();
      return;
    }
    const dropped = (res.dropped || []).length;
    if (dropped) alert(`已创建 ${res.created} 个子任务，另有 ${dropped} 个已跳过。`);
    closeScanModal();
    currentProject = "";
    currentGroupFilter = "all";
    cacheClearList();
    await loadOverview(true);
    await loadGroupList(true);
  } catch (e) {
    scanSubmitting = false;
    updateScanSelection();
    alert("创建任务失败: " + e.message);
  }
}

function renderOverview(data) {
  const counts = data.counts || {};
  projectScope = Array.isArray(data.project_scope) ? data.project_scope : null;
  if (projectScope !== null) {
    currentProject = projectScope.length === 1 ? projectScope[0] : "";
    const title = projectScope.length
      ? `${projectScope.join("、")} · 审核台`
      : "审核台 · 无可用项目";
    const heading = document.getElementById("page-title");
    if (heading) heading.textContent = title;
    document.title = title;
  }
  projects = data.projects || [];
  const total = Object.values(counts).reduce((a, b) => a + b, 0);
  document.getElementById("overview").innerHTML = `
    <span>总任务 <b>${total}</b></span>
    <span>待复核 <b>${counts.NEEDS_REVIEW || 0}</b></span>
    <span>计费不明 <b>${counts.UNKNOWN_BILLING || 0}</b></span>
    <span>已发布 <b>${counts.DONE || 0}</b></span>
    <span>今日付费调用 <b>${data.paid_calls_today || 0}</b></span>`;
  const openAlerts = (data.alerts || []).length;
  const app = document.getElementById("app");
  const old = document.getElementById("alert-banner");
  if (old) old.remove();
  if (openAlerts) {
    const banner = document.createElement("div");
    banner.id = "alert-banner";
    banner.className = "banner amber";
    const kinds = [...new Set((data.alerts || []).map(a => a.kind))]
      .map(kind => ALERT_KIND_LABELS[kind] || kind)
      .join("、");
    banner.textContent = `有 ${openAlerts} 条未解决告警：${kinds}（缺图/缺脸请补齐素材）`;
    app.prepend(banner);
  }
}

async function loadOverview(force = false) {
  if (!force) {
    const cached = cacheGet("overview");
    if (cached) {
      renderOverview(cached.data);
      return;
    }
  }
  try {
    const data = await api("/api/overview");
    cacheSet("overview", data);
    renderOverview(data);
  } catch (e) {
    document.getElementById("overview").textContent = "概览加载失败: " + e.message;
  }
}

function setFilter(value) {
  currentFilter = value;
  document.querySelectorAll("[data-filter]").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.filter === value);
  });
  loadList();
}

function setProject(value) {
  currentProject = value;
  loadList();
}

function projectSelectorHtml() {
  if (projectScope !== null) {
    const label = projectScope.length ? projectScope.join("、") : "无可用项目";
    return `<span class="project-tag">项目：${esc(label)}</span>`;
  }
  const projectOptions = projects.map(p =>
    `<option value="${esc(p)}" ${p === currentProject ? "selected" : ""}>${esc(p)}</option>`
  ).join("");
  return `<select onchange="setProject(this.value)">
    <option value="">全部项目</option>${projectOptions}
  </select>`;
}

function setDateRange() {
  currentFrom = byId("filter-from").value;
  currentTo = byId("filter-to").value;
  loadList();
}

async function loadList() {
  const app = document.getElementById("app");
  const toolbar = `<div class="toolbar">
    ${FILTERS.map(([value, label]) =>
      `<button data-filter="${value}" class="${value === currentFilter ? "active" : ""}" onclick="setFilter('${value}')">${label}</button>`
    ).join("")}
    <span class="sep"></span>
    ${projectSelectorHtml()}
    <span class="small muted">更新于</span>
    <input type="date" id="filter-from" value="${esc(currentFrom)}" onchange="setDateRange()">
    <span class="small muted">至</span>
    <input type="date" id="filter-to" value="${esc(currentTo)}" onchange="setDateRange()">
    <span class="spacer"></span>
    <button onclick="loadOverview().then(loadList)">刷新</button>
  </div>`;

  const params = new URLSearchParams({ status: currentFilter, limit: "200" });
  if (currentProject) params.set("project", currentProject);
  if (currentFrom) params.set("from", currentFrom);
  if (currentTo) params.set("to", currentTo);
  try {
    const data = await api(`/api/tasks?${params.toString()}`);
    const tasks = data.tasks || [];
    const rows = tasks.map(t => {
      const thumbSlot = t.has_final ? "final" : "model";
      return `<tr class="clickable" onclick="location.href='/task/${t.id}'">
        <td><img class="thumb" src="/img/${t.id}/${thumbSlot}" loading="lazy" onerror="this.style.visibility='hidden'"></td>
        <td><div><b>${esc(t.project)}</b> / ${esc(t.sku)}</div>
            <div class="muted small mono">${esc(t.model_name)}</div></td>
        <td>${statusBadge(t.status, t.status_label)}</td>
        <td>${t.attempt + 1}</td>
        <td>${qcBadge(t.qc_overall)}</td>
        <td class="error-text" title="${esc(t.last_error || "")}">${esc(t.last_error || "")}</td>
        <td class="small muted">${esc(fmtTime(t.updated_at))}</td>
      </tr>`;
    }).join("");
    app.innerHTML = toolbar + `<div class="table-wrap"><table>
      <thead><tr><th>预览</th><th>项目 / 货号</th><th>状态</th><th>轮次</th><th>质检</th><th>错误</th><th>更新时间</th></tr></thead>
      <tbody>${rows || `<tr><td colspan="7" class="muted" style="text-align:center;padding:40px">暂无任务。把素材放进根目录后等待扫描。</td></tr>`}</tbody>
    </table></div>`;
  } catch (e) {
    app.innerHTML = toolbar + `<div class="banner red">加载失败: ${esc(e.message)}</div>`;
  }
}

function figure(src, label) {
  return `<figure>
    <img src="${src}" loading="lazy" decoding="async" onclick="openModal('${src}')" onerror="this.style.opacity='.25'">
    <figcaption>${esc(label)}</figcaption>
  </figure>`;
}

function renderQc(qc) {
  if (!qc || !qc.items) return '<div class="muted">暂无质检结果</div>';
  const rows = Object.entries(QC_LABELS).filter(([key]) => qc.items[key]).map(([key, label]) => {
    const item = qc.items[key] || {};
    return `<tr>
      <td>${label}</td>
      <td class="verdict ${esc(item.verdict || "")}">${esc(QC_VERDICT_LABELS[item.verdict] || item.verdict || "-")}</td>
      <td>${esc(item.severity == null ? "" : item.severity)}</td>
      <td>${esc(item.reason || "")}</td>
      <td class="small muted">${esc(item.evidence || "")}</td>
    </tr>`;
  }).join("");
  const advice = qc.retry_advice ? `<div class="small" style="margin-top:8px"><b>重试建议：</b>${esc(qc.retry_advice)}</div>` : "";
  return `<table class="qc-table">
    <thead><tr><th>检查项</th><th>判定</th><th>严重度</th><th>理由</th><th>证据</th></tr></thead>
    <tbody>${rows}</tbody></table>${advice}`;
}

function renderCalls(calls) {
  if (!calls || !calls.length) return '<div class="muted">暂无调用记录</div>';
  return `<div class="table-wrap"><table>
    <thead><tr><th>#</th><th>阶段</th><th>模型</th><th>状态</th><th>HTTP</th><th>发送时间</th><th>错误</th></tr></thead>
    <tbody>${calls.map(c => `<tr>
      <td>${c.id}</td><td>${esc(CALL_STAGE_LABELS[c.stage] || c.stage)}</td><td class="mono">${esc(c.model)}</td>
      <td>${esc(CALL_STATE_LABELS[c.state] || c.state)}</td><td>${esc(c.http_status || "")}</td>
      <td class="small">${esc(fmtTime(c.sent_at))}</td>
      <td class="small error-text" title="${esc(c.error || "")}">${esc((c.error || "").slice(0, 160))}</td>
    </tr>`).join("")}</tbody></table></div>`;
}

function renderDecisions(decisions) {
  if (!decisions || !decisions.length) return '<div class="muted">暂无人工操作</div>';
  return `<div class="table-wrap"><table>
    <thead><tr><th>时间</th><th>操作</th><th>备注</th></tr></thead>
    <tbody>${decisions.map(d => `<tr>
      <td class="small">${esc(fmtTime(d.created_at))}</td>
      <td>${esc(ACTION_LABELS[d.action] || d.action)}</td>
      <td class="small">${esc(d.note || "")}</td>
    </tr>`).join("")}</tbody></table></div>`;
}

function redoLimits(t) {
  const limits = t.redo_limits || {};
  const plain = limits.plain || { used: 0, max: 1, remaining: 1 };
  const note = limits.note || { used: 0, max: 2, remaining: 2 };
  return { plain, note };
}

function actionBar(t) {
  const id = t.id;
  if (t.confirmed_locked) {
    return `<div class="actionbar"><span class="muted">该子任务已确认，不能重新生成或放弃。</span></div>`;
  }
  const limits = redoLimits(t);
  const plainOff = limits.plain.remaining <= 0 ? "disabled" : "";
  const noteOff = limits.note.remaining <= 0 ? "disabled" : "";
  if (t.status === "NEEDS_REVIEW" && !t.final_path) {
    return `<div class="actionbar">
      <span class="error-text" style="max-width:none">该任务没有生成成品（模特图人脸不可用或素材不足）。请换模特图/人脸图后重新生成，或放弃。</span>
      <span class="spacer"></span>
      <button class="warn" ${plainOff} onclick="decide(${id}, 'redo', null, 'prompt')">换图后重新生成（普通 ${limits.plain.used}/${limits.plain.max}）</button>
      <button class="danger" onclick="decide(${id}, 'abandon')">放弃</button>
    </div>`;
  }
  if (t.status === "NEEDS_REVIEW") {
    return `<div class="actionbar">
      <button class="primary" onclick="decide(${id}, 'approve')">通过并发布</button>
      <button class="warn" ${plainOff} onclick="decide(${id}, 'redo', null, 'generate')">重新生成（普通 ${limits.plain.used}/${limits.plain.max}）</button>
      <textarea id="note-input" rows="2" placeholder="给下一轮的具体要求，例如：纽扣要 3 组双排；领口要圆领包边；不要改背景"></textarea>
      <button class="warn" ${noteOff} onclick="decide(${id}, 'redo_with_note', byId('note-input').value, 'generate')">带备注重新生成（${limits.note.used}/${limits.note.max}）</button>
      <span class="spacer"></span>
      <button class="danger" onclick="decide(${id}, 'abandon')">放弃</button>
    </div>`;
  }
  if (t.status === "UNKNOWN_BILLING") {
    return `<div class="actionbar">
      <span class="error-text" style="max-width:none">上次付费请求结果不明，系统可能已按配置重试/切模型，仍无法确认。请先到 88API 控制台核对用量，再决定。</span>
      <span class="spacer"></span>
      <button class="warn" ${plainOff} onclick="decide(${id}, 'redo', null, 'generate')">确认失败，授权重新生成（普通 ${limits.plain.used}/${limits.plain.max}）</button>
      <button class="danger" onclick="decide(${id}, 'abandon')">放弃</button>
    </div>`;
  }
  return "";
}

function byId(id) { return document.getElementById(id); }

async function loadDetail(id) {
  const app = document.getElementById("app");
  try {
    const t = await api(`/api/tasks/${id}`);
    const urls = t.image_urls || {};
    const clothingUrls = urls.garment || (t.clothing_paths || []).map((_, i) => `/img/${id}/garment/${i}`);
    const clothing = clothingUrls.map((url, i) => {
      const r = (t.clothing_roles || [])[i] || {};
      const label = r.role
        ? `${r.part || ""}${r.role}${r.group === "整体" ? "整体" : "细节"}`
        : `衣服图 ${i + 1}`;
      return figure(url, label);
    }).join("");
    const faces = (t.face_paths && t.face_paths.length)
      ? t.face_paths
      : (t.face_path ? [t.face_path] : []);
    const faceUrls = urls.face || faces.map((_, i) => `/img/${id}/face/${i}`);
    const faceFigures = faceUrls.map((url, i) =>
      figure(url, `人脸图 ${i + 1}`)
    ).join("");
    const p = t.prompt_json || {};
    const glassesText = ({sunglasses: "墨镜", eyeglasses: "普通眼镜", none: "无"})[p.glasses] || "未知";
    let banner = "";
    if (t.status === "UNKNOWN_BILLING") {
      banner = `<div class="banner red"><b>计费不明：</b>${esc(t.last_error || "上次付费请求结果未知")}。系统可能已按配置重试/切模型，仍无法确认，请人工处置。</div>`;
    } else if (t.status === "NEEDS_REVIEW" && t.last_error) {
      banner = `<div class="banner amber"><b>需要处理：</b>${esc(t.last_error)}</div>`;
    }

    app.innerHTML = `
      ${banner}
      <div class="detail-head">
        <h2>${esc(t.project)} / ${esc(t.task_type || "")} / ${esc(t.sku)} ${statusBadge(t.status, t.status_label)}</h2>
        <div class="detail-meta">
          <span>任务 #${t.id}</span>
          <span>类型 ${esc(t.task_type || "-")}</span>
          <span>轮次 ${t.attempt + 1}</span>
          <span>质检 ${esc(qcLabel(t.qc_overall))}</span>
          <span>换脸 ${p.skip_face ? "否" : "是"}</span>
          <span>眼镜 ${glassesText}</span>
          ${p.face_view ? `<span>角度 ${esc(p.face_view)}</span>` : ""}
          <span class="mono">任务键 ${esc(t.task_key)}</span>
          <span>更新 ${esc(fmtTime(t.updated_at))}</span>
          <span><a href="/">← 返回列表</a></span>
        </div>
      </div>
      <div class="card compare-card">
        <h3>换脸前后对比</h3>
        <div class="compare-grid">
          ${figure(urls.model || `/img/${id}/model`, "原模特图")}
          ${urls.final ? figure(urls.final, "最终成品（换脸后）") : '<div class="compare-empty">尚未同步到 NAS 或暂无成品</div>'}
        </div>
      </div>
      <div class="grid2">
        <div class="card"><h3>目标人脸参考</h3><div class="img-grid">
          ${faceFigures || '<span class="muted">无</span>'}
        </div></div>
        <div class="card"><h3>衣服图（${(t.clothing_paths || []).length} 张）</h3><div class="img-grid">${clothing}</div></div>
      </div>

      <div class="card" style="margin-top:16px"><h3>成品质检（8 项）</h3>${renderQc(t.qc_json)}</div>

      <div class="card" style="margin-top:16px"><h3>服装分析 / 参考图计划</h3>
        <details><summary>换脸参考选择</summary><pre>${esc(JSON.stringify({
          face_visible: (t.prompt_json || {}).face_visible,
          face_view: (t.prompt_json || {}).face_view,
          generation_face: (t.prompt_json || {}).generation_face,
          reason: (t.prompt_json || {}).face_select_reason,
          confidence: (t.prompt_json || {}).face_select_confidence,
          warning: (t.prompt_json || {}).face_select_warning,
        }, null, 2))}</pre></details>
        <details><summary>服装关键词与长度</summary><pre>${esc(JSON.stringify({garment_keywords: t.garment_keywords, length_hint: t.length_hint}, null, 2))}</pre></details>
        <details><summary>参考图计划</summary><pre>${esc(JSON.stringify((t.prompt_json || {}).reference_plan || [], null, 2))}</pre></details>
        <details><summary>一次生成提示词 / 原始 JSON</summary><pre>${esc((t.prompt_json || {}).one_shot_prompt || JSON.stringify(t.prompt_json || {}, null, 2))}</pre></details>
      </div>

      <div class="card" style="margin-top:16px"><h3>API 调用台账</h3>${renderCalls(t.api_calls)}
        <details><summary>原始质检 JSON</summary><pre>${esc(JSON.stringify(t.qc_json || {}, null, 2))}</pre></details>
      </div>

      <div class="card" style="margin-top:16px"><h3>人工操作记录</h3>${renderDecisions(t.decisions)}</div>
      ${actionBar(t)}
    `;
  } catch (e) {
    app.innerHTML = `<div class="banner red">加载详情失败: ${esc(e.message)}</div>`;
  }
}

async function decide(id, action, note, fromStage, after) {
  if (deciding) return;
  if (action === "redo_with_note" && !String(note || "").trim()) {
    alert("带备注重新生成必须填写备注");
    return;
  }
  const messages = {
    approve: "确认通过并发布到 AI成品？",
    abandon: "确认放弃这个任务？",
    redo: "重新生成会产生 1 次付费调用，确认继续？",
    redo_with_note: "带备注重新生成会产生 1 次付费调用，确认继续？",
  };
  if (messages[action] && !confirm(messages[action])) return;
  deciding = true;
  try {
    await api(`/api/tasks/${id}/decision`, {
      method: "POST",
      body: JSON.stringify({ action, note: note || null, from_stage: fromStage || null }),
    });
    cacheClearList();
    if (after) {
      await after();
    } else await loadDetail(id);
  } catch (e) {
    alert("操作失败: " + e.message);
    cacheClearList();
    if (after) await after();
    else await loadDetail(id);
  } finally {
    deciding = false;
  }
}

const GROUP_FILTERS = [
  ["review", "待人工"],
  ["running", "进行中"],
  ["redo", "重做排队"],
  ["approved", "待后段"],
  ["complete", "已完成"],
  ["all", "全部"],
  ["no_usable", "无可用图"],
];
let currentGroupFilter = "review";

function groupStageBadge(stage, label) {
  return `<span class="badge group-${esc(stage)}">${esc(label || stage)}</span>`;
}

function groupProgress(g) {
  const c = g.counts || {};
  const u = g.usable || {};
  const p = g.post || {};
  return `<div class="group-progress">
    <span>通过 <b>${c.done || 0}</b>/${c.total || 0}</span>
    <span>待人工 <b>${c.review || 0}</b></span>
    <span>重做 <b>${c.redo || 0}</b></span>
    <span>放弃 <b>${c.abandoned || 0}</b></span>
    <span>确认图 <b>${u.confirm_images || 0}</b></span>
    <span>比例 <b>${(p.ratios && p.ratios.complete) ? "✓" : "-"}</b></span>
    <span>详情 <b>${(p.detail && p.detail.done) ? "✓" : "-"}</b></span>
    <span>切片 <b>${(p.slices && p.slices.complete) ? "✓" : "-"}</b></span>
  </div>`;
}

function renderGroupCard(g) {
  const thumbs = (g.thumb_urls || []).map(src =>
    `<img src="${esc(src)}" loading="lazy" onclick="event.preventDefault();openModal(this.src)">`
  ).join("");
  return `<a class="group-card" href="${esc(g.href)}">
    <div class="group-head">
      <div><b>${esc(g.project)}</b> · ${esc(g.date || "无日期")} / <b>${esc(g.sku)}</b>
        <span class="muted small">${esc(g.task_type || "")}</span></div>
      ${groupStageBadge(g.stage, g.stage_label)}
    </div>
    <div class="group-thumbs">${thumbs || '<span class="muted">暂无图</span>'}</div>
    ${groupProgress(g)}
    <div class="group-foot muted small">
      子任务 ${g.counts.total} · 更新 ${esc(fmtTime(g.updated_at))}
      ${g.status_sync_required ? " · 历史确认待同步" : ""}
    </div>
  </a>`;
}

function groupToolbarHtml() {
  const dateOptions = availableDates.map(d =>
    `<option value="${esc(d)}" ${d === currentDate ? "selected" : ""}>${esc(d)}</option>`
  ).join("");
  return `<div class="toolbar">
    ${GROUP_FILTERS.map(([value, label]) =>
      `<button data-group-filter="${value}" class="${value === currentGroupFilter ? "active" : ""}" onclick="setGroupFilter('${value}')">${label}</button>`
    ).join("")}
    <span class="sep"></span>
    ${projectSelectorHtml()}
    <label class="small muted">日期</label>
    <select onchange="setGroupDate(this.value)">
      <option value="">全部日期</option>${dateOptions}
    </select>
    <button class="primary" onclick="openScanModal()">扫描新任务</button>
    <span class="spacer"></span>
    <button onclick="refreshGroupList()">刷新</button>
  </div>`;
}

async function refreshGroupList() {
  cacheClearList();
  await loadOverview(true);
  await loadGroupList(true);
}

function setGroupDate(value) {
  currentDate = value;
  loadGroupList();
}

async function loadGroupList(force = false) {
  const app = document.getElementById("app");
  const params = new URLSearchParams({ status: currentGroupFilter, limit: "200" });
  if (currentProject) params.set("project", currentProject);
  if (currentDate) params.set("date", currentDate);
  const cacheName = `list:${params.toString()}`;
  try {
    let data = null;
    if (!force) {
      const cached = cacheGet(cacheName);
      if (cached) data = cached.data;
    }
    if (!data) {
      const fetchParams = new URLSearchParams(params);
      if (force) fetchParams.set("refresh", "1");
      data = await api(`/api/skus?${fetchParams.toString()}`);
      cacheSet(cacheName, data);
    }
    if (Array.isArray(data.dates)) availableDates = data.dates;
    const toolbar = groupToolbarHtml();
    const groups = data.groups || [];
    const s = data.summary || {};
    document.getElementById("overview").innerHTML = `
      <span>货号组 <b>${s.total || 0}</b></span>
      <span>待人工 <b>${s.review || 0}</b></span>
      <span>重做 <b>${s.redo || 0}</b></span>
      <span>待后段 <b>${s.approved || 0}</b></span>
      <span>已完成 <b>${s.complete || 0}</b></span>
      <span>无可用图 <b>${s.no_usable || 0}</b></span>`;
    app.innerHTML = toolbar + `<div class="group-grid">${groups.map(renderGroupCard).join("") ||
      '<div class="banner">暂无货号组。</div>'}</div>`;
  } catch (e) {
    app.innerHTML = groupToolbarHtml() + `<div class="banner red">加载失败: ${esc(e.message)}</div>`;
  }
}

function setGroupFilter(value) {
  currentGroupFilter = value;
  document.querySelectorAll("[data-group-filter]").forEach(btn => {
    btn.classList.toggle("active", btn.dataset.groupFilter === value);
  });
  loadGroupList();
}

function renderTimeline(t) {
  const decisions = t.decisions || [];
  const hasRedo = decisions.some(d => String(d.action || "").startsWith("redo"));
  const hasApprove = decisions.some(d => d.action === "approve") ||
    t.status === "DONE" || t.stage === "confirmed_historical";
  const hasAbandon = t.status === "ABANDONED" ||
    decisions.some(d => d.action === "abandon");
  const qcDone = Boolean(t.qc_overall || (t.qc && t.qc.items));
  const humanActive = t.stage === "review" || t.stage === "confirmed_historical";
  const redoQueued = t.status === "REDO_QUEUED";
  const steps = [
    ["开始", "done"],
    ["生成", redoQueued ? "active" : ((Boolean(t.has_final) || t.stage === "running") ? "done" : "active")],
    ["QC", qcDone ? "done" : "active"],
    ["人工", (hasApprove || hasRedo || hasAbandon) ? "done" : (humanActive ? "active" : "")],
    ...(hasRedo ? [["二次生成", Boolean(t.has_final) ? "done" : "active"], ["二次QC", qcDone ? "done" : "active"]] : []),
    [hasAbandon ? "放弃" : (hasApprove ? "通过" : "待定"), (hasAbandon || hasApprove) ? "done" : "active"],
  ];
  return `<ol class="timeline">${steps.map(([label, state]) =>
    `<li class="${state}">${esc(label)}</li>`
  ).join("")}</ol>`;
}

function renderTaskCard(t, gid) {
  const noteId = `note-${t.id}`;
  const historical = t.stage === "confirmed_historical";
  const limits = redoLimits(t);
  const plainOff = limits.plain.remaining <= 0 ? "disabled" : "";
  const noteOff = limits.note.remaining <= 0 ? "disabled" : "";
  const refresh = `refreshGroup('${gid}')`;
  const actions = [];
  if (t.status === "NEEDS_REVIEW" && !historical) {
    actions.push(`<button class="primary" onclick="decide(${t.id}, 'approve', null, null, () => ${refresh})">通过并进确认图</button>`);
    actions.push(`<button class="warn" ${plainOff} onclick="decide(${t.id}, 'redo', null, 'generate', () => ${refresh})">重新生成（普通 ${limits.plain.used}/${limits.plain.max}）</button>`);
    actions.push(`<button class="warn" ${noteOff} onclick="decide(${t.id}, 'redo_with_note', document.getElementById('${noteId}').value, 'generate', () => ${refresh})">带备注重新生成（${limits.note.used}/${limits.note.max}）</button>`);
    actions.push(`<button class="danger" onclick="decide(${t.id}, 'abandon', null, null, () => ${refresh})">放弃</button>`);
  }
  const finalFigure = t.images && t.images.final
    ? figure(t.images.final, "最终成品")
    : '<div class="compare-empty">尚未同步到 NAS 或暂无成品</div>';
  const status = historical
    ? statusBadge("DONE", "已确认（历史）")
    : statusBadge(t.status, t.status_label);
  return `<article class="card task-card">
    <div class="task-media">
      <div class="task-compare">
        ${t.images && t.images.model ? figure(t.images.model, "原模特图") : ""}
        ${finalFigure}
      </div>
    </div>
    <div class="task-side">
      <div class="task-head">
        <div><b>${esc(t.model_name)}</b> ${status}
          ${qcBadge(t.qc_overall)} ${t.sunglasses_manual ? '<span class="badge NEEDS_REVIEW">墨镜需人工</span>' : ""}</div>
        <div class="muted small">轮次 ${t.attempt + 1} · <a href="/task/${t.id}">完整记录</a></div>
      </div>
      <div class="task-actions">${actions.join("")}</div>
      ${historical ? '<div class="muted small">已确认的历史子任务，不能重新生成或放弃。</div>' : ""}
      ${t.status === "NEEDS_REVIEW" && !historical ? `<textarea id="${noteId}" rows="2" placeholder="给下一轮的具体要求"></textarea>` : ""}
      ${renderTimeline(t)}
      ${t.last_error ? `<div class="banner amber">${esc(t.last_error)}</div>` : ""}
      <details><summary>成品质检</summary>${renderQc(t.qc)}</details>
      <details open><summary>人工操作记录</summary>${renderDecisions(t.decisions)}</details>
    </div>
  </article>`;
}

const FINISH_STAGE_LABELS = {
  ratios: "主图比例",
  detail: "详情页",
  slices: "切片",
  done: "收尾",
};

function confirmKey(item) {
  return String(item.key || String(item.name || "").split("_AI")[0]);
}

function confirmItems(g) {
  return (g.artifacts && g.artifacts.confirm) || [];
}

function orderedConfirmItems(g) {
  const items = confirmItems(g);
  if (!confirmOrderEditing) return items;
  const byKey = new Map(items.map(item => [confirmKey(item), item]));
  const out = [];
  for (const key of confirmOrderDraft) {
    const item = byKey.get(key);
    if (item) {
      out.push(item);
      byKey.delete(key);
    }
  }
  for (const item of items) {
    if (byKey.has(confirmKey(item))) out.push(item);
  }
  return out;
}

function startOrderEdit() {
  if (!currentGroup) return;
  confirmOrderDraft = confirmItems(currentGroup).map(confirmKey);
  confirmOrderError = "";
  confirmOrderDragKey = "";
  confirmOrderEditing = true;
  renderGroupView(currentGroupGid, currentGroup);
}

function cancelOrderEdit() {
  confirmOrderEditing = false;
  confirmOrderSaving = false;
  confirmOrderDraft = [];
  confirmOrderError = "";
  confirmOrderDragKey = "";
  renderGroupView(currentGroupGid, currentGroup);
}

function onOrderDragStart(event) {
  if (!confirmOrderEditing) {
    event.preventDefault();
    return;
  }
  const key = event.currentTarget.dataset.key || "";
  confirmOrderDragKey = key;
  event.dataTransfer.effectAllowed = "move";
  try { event.dataTransfer.setData("text/plain", key); } catch (e) { /* ignore */ }
  event.currentTarget.classList.add("dragging");
}

function onOrderDragOver(event) {
  if (!confirmOrderEditing) return;
  event.preventDefault();
  event.dataTransfer.dropEffect = "move";
}

function onOrderDrop(event) {
  if (!confirmOrderEditing) return;
  event.preventDefault();
  const targetKey = event.currentTarget.dataset.key || "";
  let sourceKey = confirmOrderDragKey;
  if (!sourceKey) {
    try { sourceKey = event.dataTransfer.getData("text/plain"); } catch (e) { sourceKey = ""; }
  }
  confirmOrderDragKey = "";
  if (!sourceKey || sourceKey === targetKey) return;
  const from = confirmOrderDraft.indexOf(sourceKey);
  const to = confirmOrderDraft.indexOf(targetKey);
  if (from < 0 || to < 0) return;
  confirmOrderDraft.splice(from, 1);
  confirmOrderDraft.splice(to, 0, sourceKey);
  renderGroupView(currentGroupGid, currentGroup);
}

function onOrderDragEnd(event) {
  event.currentTarget.classList.remove("dragging");
  confirmOrderDragKey = "";
}

async function saveConfirmOrder(gid) {
  if (confirmOrderSaving) return;
  confirmOrderSaving = true;
  confirmOrderError = "";
  renderGroupView(gid, currentGroup);
  try {
    await api(`/api/skus/${gid}/confirm-order`, {
      method: "POST",
      body: JSON.stringify({ keys: confirmOrderDraft }),
    });
    confirmOrderSaving = false;
    confirmOrderEditing = false;
    confirmOrderDraft = [];
    confirmOrderDragKey = "";
    finishNotice = { kind: "info", text: "确认图顺序已保存；请点击一键生成更新详情页。" };
    cacheClearGroup(gid);
    await loadGroup(gid, true);
  } catch (e) {
    confirmOrderSaving = false;
    confirmOrderError = e.message || String(e);
    renderGroupView(gid, currentGroup);
  }
}

function usableGalleryHtml(gid, g) {
  const items = orderedConfirmItems(g);
  if (!items.length) {
    return '<div class="muted">暂无确认图，后段不可执行。</div>';
  }
  const editing = confirmOrderEditing;
  return `<div class="usable-gallery ${editing ? "ordering" : ""}">${items.map((item, index) => {
    const key = confirmKey(item);
    const src = item.url;
    const dragAttrs = editing
      ? `draggable="true" data-key="${esc(key)}" ondragstart="onOrderDragStart(event)" ondragover="onOrderDragOver(event)" ondrop="onOrderDrop(event)" ondragend="onOrderDragEnd(event)"`
      : "";
    const click = editing ? "" : `onclick="openModal('${esc(src)}')"`;
    return `<figure class="order-item ${editing ? "draggable" : ""}" ${dragAttrs}>
      <span class="order-num">${index + 1}</span>
      <img src="${esc(src)}" loading="lazy" decoding="async" ${click} onerror="this.style.opacity='.25'">
      <figcaption>${esc(item.name)}</figcaption>
    </figure>`;
  }).join("")}</div>`;
}

function orderControlsHtml(gid, g) {
  if (!confirmItems(g).length) return "";
  if (!confirmOrderEditing) {
    if (confirmItems(g).length < 2) return "";
    return `<button onclick="startOrderEdit()">调整顺序</button>`;
  }
  return `<button class="primary" ${confirmOrderSaving ? "disabled" : ""} onclick="saveConfirmOrder('${gid}')">${confirmOrderSaving ? "保存中…" : "保存顺序"}</button>
    <button ${confirmOrderSaving ? "disabled" : ""} onclick="cancelOrderEdit()">取消</button>`;
}

function postStaleNotice(g) {
  const p = g.post || {};
  const parts = [];
  if (p.ratios && p.ratios.stale) parts.push("主图比例");
  if (p.detail && p.detail.stale) parts.push("详情页");
  if (p.slices && p.slices.stale) parts.push("切片");
  if (!parts.length) return "";
  return `<div class="banner amber">${parts.join("、")} 与当前确认图/顺序不一致，请点击“一键生成主图比例/详情页/切片”更新。</div>`;
}

function finishStatusHtml(gid, g) {
  const parts = [];
  const jobs = (g.jobs || []).filter(j => j.stage === "finish");
  const job = jobs[0];
  if (activeFinish && activeFinish.gid === gid && activeFinish.status === "RUNNING") {
    const stage = FINISH_STAGE_LABELS[activeFinish.progress] || "准备中";
    parts.push(`<div class="finish-status running" id="finish-status">
      <span class="badge RUNNING">生成中</span>
      <span>一键生成中：主图比例 → 详情页 → 切片（当前：${esc(stage)}）… 请稍候，不要重复点击</span>
      ${activeFinish.logUrl ? `<a class="small" href="${esc(activeFinish.logUrl)}" target="_blank">查看日志</a>` : ""}
    </div>`);
  } else if (job) {
    const status = String(job.status || "");
    let text = "";
    let cls = "info";
    if (status === "RUNNING") {
      text = "一键生成中：主图比例 → 详情页 → 切片…";
      cls = "running";
    } else if (status === "SUCCEEDED") {
      text = g.complete ? "已生成，当前货号已完成" : "已生成";
      cls = "success";
    } else if (status === "TIMEOUT") {
      text = `一键生成超时${job.error ? `：${job.error}` : ""}`;
      cls = "error";
    } else {
      text = `一键生成失败${job.error ? `：${job.error}` : ""}`;
      cls = "error";
    }
    parts.push(`<div class="finish-status ${cls}" id="finish-status">
      ${statusBadge(status)}
      <span>${esc(text)}</span>
      ${job.log_url ? `<a class="small" href="${esc(job.log_url)}" target="_blank">查看日志</a>` : ""}
    </div>`);
  }
  if (finishNotice) {
    const cls = finishNotice.kind === "error" ? "error" : (finishNotice.kind === "success" ? "success" : "info");
    parts.push(`<div class="finish-status ${cls}" id="finish-notice">${esc(finishNotice.text)}${finishNotice.logUrl ? ` <a class="small" href="${esc(finishNotice.logUrl)}" target="_blank">查看日志</a>` : ""}</div>`);
  }
  return parts.join("");
}

function refreshFinishStatusDom(gid) {
  const wrap = document.getElementById("finish-status-wrap");
  if (wrap && currentGroup && currentGroupGid === gid) {
    wrap.innerHTML = finishStatusHtml(gid, currentGroup);
  }
}

function writeClipboardFallback(text) {
  const area = document.createElement("textarea");
  area.value = text;
  area.style.position = "fixed";
  area.style.opacity = "0";
  document.body.appendChild(area);
  area.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
  document.body.removeChild(area);
  return ok;
}

function copyNasPath() {
  const el = document.getElementById("nas-path-text");
  if (!el) return;
  const text = el.textContent || "";
  const msg = document.getElementById("nas-copy-msg");
  const done = () => { if (msg) msg.textContent = "已复制，粘贴到资源管理器地址栏打开"; };
  const fallback = () => {
    if (writeClipboardFallback(text)) {
      done();
      return;
    }
    try {
      const range = document.createRange();
      range.selectNodeContents(el);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
    } catch (e) { /* ignore */ }
    if (msg) msg.textContent = "浏览器不允许自动复制，已选中路径，请按 Ctrl+C 复制";
  };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(text).then(done).catch(fallback);
  } else {
    fallback();
  }
}

function nasPathHtml(g) {
  if (!g.nas_confirm_dir) return "";
  return `<div class="nas-path">
    <span class="muted">NAS 确认图路径：</span>
    <code id="nas-path-text">${esc(g.nas_confirm_dir)}</code>
    <button onclick="copyNasPath()">复制路径</button>
    <span class="small muted" id="nas-copy-msg">复制后粘贴到资源管理器地址栏打开</span>
  </div>`;
}

function finishButtonHtml(gid, g) {
  const usable = (g.usable && g.usable.confirm_images) || 0;
  const groupRunning = (g.jobs || []).some(j => j.status === "RUNNING");
  const running = groupRunning || (activeFinish && activeFinish.gid === gid && activeFinish.status === "RUNNING");
  if (running) {
    const finishRunning = (activeFinish && activeFinish.gid === gid) ||
      (g.jobs || []).some(j => j.stage === "finish" && j.status === "RUNNING");
    const label = finishRunning ? "一键生成中…" : "后段任务运行中…";
    return `<button class="primary" disabled>${label}</button>`;
  }
  const disabled = (!usable || stageSubmitting || confirmOrderEditing) ? "disabled" : "";
  const label = stageSubmitting ? "提交中…" : "一键生成主图比例/详情页/切片";
  return `<button class="primary" ${disabled} onclick="runFinish('${gid}')">${label}</button>`;
}

async function pollFinishJob(gid, statusUrl, jobId, seq) {
  while (jobPollSeq === seq) {
    await new Promise(resolve => setTimeout(resolve, 3000));
    if (jobPollSeq !== seq || !location.pathname.startsWith(`/sku/${gid}`)) return;
    let st;
    try {
      st = await api(statusUrl);
    } catch (e) {
      if (jobPollSeq !== seq) return;
      activeFinish = null;
      finishNotice = { kind: "error", text: "查询一键生成状态失败: " + e.message };
      if (currentGroupGid === gid && currentGroup) renderGroupView(gid, currentGroup);
      return;
    }
    if (st.status === "RUNNING") {
      activeFinish = {
        gid, jobId, statusUrl, status: "RUNNING",
        progress: st.progress_stage || "",
        logUrl: st.log_url || "",
      };
      refreshFinishStatusDom(gid);
      continue;
    }
    activeFinish = null;
    finishNotice = null;
    cacheClearGroup(gid);
    if (currentGroupGid === gid) await loadGroup(gid, true);
    return;
  }
}

function resumeFinishPollIfNeeded(gid, g) {
  const job = (g.jobs || []).find(j => j.stage === "finish" && j.status === "RUNNING");
  if (!job) return;
  if (activeFinish && activeFinish.gid === gid && activeFinish.jobId === job.id) return;
  const statusUrl = job.status_url || `/api/skus/${gid}/jobs/${job.id}/status`;
  activeFinish = {
    gid, jobId: job.id, statusUrl, status: "RUNNING",
    progress: "", logUrl: job.log_url || "",
  };
  refreshFinishStatusDom(gid);
  const seq = ++jobPollSeq;
  pollFinishJob(gid, statusUrl, job.id, seq);
}

async function runFinish(gid) {
  if (stageSubmitting) return;
  if (confirmOrderEditing) {
    finishNotice = { kind: "info", text: "请先保存或取消确认图排序，再一键生成。" };
    refreshFinishStatusDom(gid);
    return;
  }
  stageSubmitting = true;
  finishNotice = null;
  if (currentGroup && currentGroupGid === gid) renderGroupView(gid, currentGroup);
  let res;
  try {
    res = await api(`/api/skus/${gid}/stage`, {
      method: "POST",
      body: JSON.stringify({ stage: "finish", force: true }),
    });
  } catch (e) {
    stageSubmitting = false;
    finishNotice = { kind: "error", text: "一键生成失败: " + e.message };
    cacheClearGroup(gid);
    await loadGroup(gid, true);
    return;
  }
  stageSubmitting = false;
  activeFinish = {
    gid, jobId: res.job_id, statusUrl: res.status_url, status: "RUNNING",
    progress: "", logUrl: res.log_url || "",
  };
  const seq = ++jobPollSeq;
  cacheClearGroup(gid);
  await loadGroup(gid, true);
  pollFinishJob(gid, res.status_url, res.job_id, seq);
}

async function refreshGroup(gid) {
  confirmOrderEditing = false;
  confirmOrderSaving = false;
  confirmOrderDraft = [];
  confirmOrderError = "";
  confirmOrderDragKey = "";
  finishNotice = null;
  cacheClearGroup(gid);
  await loadGroup(gid, true);
}

async function syncConfirm(gid) {
  if (stageSubmitting) return;
  stageSubmitting = true;
  try {
    await api(`/api/skus/${gid}/sync-confirm`, { method: "POST", body: "{}" });
    cacheClearGroup(gid);
    await loadGroup(gid, true);
  } catch (e) {
    alert("补确认失败: " + e.message);
  } finally {
    stageSubmitting = false;
  }
}

function renderGroupView(gid, g) {
  const app = document.getElementById("app");
  if (!app || !g) return;
  const c = g.counts || {};
  const u = g.usable || {};
  const items = orderedConfirmItems(g);
  const banners = [];
  if (!g.fs_ok) banners.push(`<div class="banner red">SKU 目录不可访问。</div>`);
  if (g.status_sync_required) banners.push(`<div class="banner amber">已有确认图，但部分子任务状态仍是待复核；以后段产物为准，可人工核对后补状态。</div>`);
  if (u.missing_confirm) banners.push(`<div class="banner amber">有 ${u.missing_confirm} 个已通过任务缺确认图。<button onclick="syncConfirm('${gid}')">补写确认图</button></div>`);
  const orderHint = confirmOrderEditing
    ? "拖动图片调整顺序：第 1 张用于详情页首屏，后面的顺序用于模特展示；保存后请点击一键生成更新详情页。"
    : "默认按名称序号排列；可点击“调整顺序”拖动调整，顺序会影响详情页首屏和模特展示。";
  app.innerHTML = `
    <div class="detail-head">
      <h2>${esc(g.project)} / ${esc(g.date || "无日期")} / ${esc(g.sku)} ${groupStageBadge(g.stage, g.stage_label)}</h2>
      <div class="detail-meta">
        <span>子任务 ${c.total || 0}</span><span>通过 ${c.done || 0}</span>
        <span>待人工 ${c.review || 0}</span><span>重做 ${c.redo || 0}</span><span>放弃 ${c.abandoned || 0}</span>
        <span>确认图 ${u.confirm_images || 0}</span>
        <span><a href="/">← 返回货号列表</a></span>
        <button onclick="refreshGroup('${gid}')">刷新</button>
      </div>
      ${groupProgress(g)}
    </div>
    ${banners.join("")}
    ${postStaleNotice(g)}
    <div class="card usable-card">
      <div class="usable-head">
        <h3>最终可用图（确认图 ${items.length} 张）</h3>
        <div class="usable-actions">
          ${orderControlsHtml(gid, g)}
          ${finishButtonHtml(gid, g)}
        </div>
      </div>
      <div class="small muted order-hint">${esc(orderHint)}</div>
      ${confirmOrderError ? `<div class="banner red">${esc(confirmOrderError)}</div>` : ""}
      ${nasPathHtml(g)}
      ${usableGalleryHtml(gid, g)}
      <div id="finish-status-wrap">${finishStatusHtml(gid, g)}</div>
    </div>
    <h3 class="section-title">子任务（${(g.tasks || []).length}）</h3>
    <div class="task-list">${(g.tasks || []).map(t => renderTaskCard(t, gid)).join("")}</div>`;
}

async function loadGroup(gid, force = false) {
  const app = document.getElementById("app");
  try {
    let g = null;
    if (!force) {
      const cached = cacheGet(`detail:${gid}`);
      if (cached) g = cached.data;
    }
    if (!g) {
      g = await api(`/api/skus/${gid}${force ? "?refresh=1" : ""}`);
      cacheSet(`detail:${gid}`, g);
    }
    if (currentGroupGid !== gid) {
      currentGroupGid = gid;
      confirmOrderEditing = false;
      confirmOrderSaving = false;
      confirmOrderDraft = [];
      confirmOrderError = "";
      confirmOrderDragKey = "";
      activeFinish = null;
      finishNotice = null;
    }
    currentGroup = g;
    renderGroupView(gid, g);
    resumeFinishPollIfNeeded(gid, g);
  } catch (e) {
    app.innerHTML = `<div class="banner red">加载货号失败: ${esc(e.message)}</div>`;
  }
}

async function boot() {
  if (location.search.includes("token=")) {
    const url = new URL(location.href);
    url.searchParams.delete("token");
    history.replaceState(null, "", url.pathname + url.search + url.hash);
  }
  const taskMatch = location.pathname.match(/^\/task\/(\d+)/);
  const groupMatch = location.pathname.match(/^\/sku\/([^/]+)/);
  await loadOverview();
  if (taskMatch) {
    await loadDetail(Number(taskMatch[1]));
  } else if (groupMatch) {
    await loadGroup(decodeURIComponent(groupMatch[1]));
  } else {
    await loadGroupList();
  }
}

boot();
