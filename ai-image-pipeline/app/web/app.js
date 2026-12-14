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
let projects = [];
let pollTimer = null;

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

async function api(path, options = {}) {
  const headers = Object.assign({ "Content-Type": "application/json" }, options.headers || {});
  const csrf = getCookie("review_csrf");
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
  return `<span class="badge ${esc(status)}">${esc(label || status)}</span>`;
}

function qcBadge(overall) {
  if (!overall) return '<span class="muted">-</span>';
  if (overall === "manual_pass") return '<span class="badge DONE">人工通过</span>';
  const cls = overall === "pass" ? "DONE" : overall === "fail" ? "UNKNOWN_BILLING" : "NEEDS_REVIEW";
  return `<span class="badge ${cls}">${esc(overall)}</span>`;
}

function openModal(src) {
  document.getElementById("modal-img").src = src;
  document.getElementById("modal").classList.remove("hidden");
}

function closeModal(event) {
  if (event && event.target && event.target.id === "modal-img") return;
  document.getElementById("modal").classList.add("hidden");
}

async function loadOverview() {
  try {
    const data = await api("/api/overview");
    const counts = data.counts || {};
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
      const kinds = [...new Set((data.alerts || []).map(a => a.kind))].join("、");
      banner.textContent = `有 ${openAlerts} 条未解决告警：${kinds}（缺图/缺脸请补齐素材）`;
      app.prepend(banner);
    }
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

function setDateRange() {
  currentFrom = byId("filter-from").value;
  currentTo = byId("filter-to").value;
  loadList();
}

async function loadList() {
  const app = document.getElementById("app");
  const projectOptions = projects.map(p =>
    `<option value="${esc(p)}" ${p === currentProject ? "selected" : ""}>${esc(p)}</option>`
  ).join("");
  const toolbar = `<div class="toolbar">
    ${FILTERS.map(([value, label]) =>
      `<button data-filter="${value}" class="${value === currentFilter ? "active" : ""}" onclick="setFilter('${value}')">${label}</button>`
    ).join("")}
    <span class="sep"></span>
    <select onchange="setProject(this.value)">
      <option value="">全部项目</option>${projectOptions}
    </select>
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
    <img src="${src}" loading="lazy" onclick="openModal('${src}')" onerror="this.style.opacity='.25'">
    <figcaption>${esc(label)}</figcaption>
  </figure>`;
}

function renderQc(qc) {
  if (!qc || !qc.items) return '<div class="muted">暂无质检结果</div>';
  const rows = Object.entries(QC_LABELS).filter(([key]) => qc.items[key]).map(([key, label]) => {
    const item = qc.items[key] || {};
    return `<tr>
      <td>${label}</td>
      <td class="verdict ${esc(item.verdict || "")}">${esc(item.verdict || "-")}</td>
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
      <td>${c.id}</td><td>${esc(c.stage)}</td><td class="mono">${esc(c.model)}</td>
      <td>${esc(c.state)}</td><td>${esc(c.http_status || "")}</td>
      <td class="small">${esc(fmtTime(c.sent_at))}</td>
      <td class="small error-text" title="${esc(c.error || "")}">${esc((c.error || "").slice(0, 160))}</td>
    </tr>`).join("")}</tbody></table></div>`;
}

function renderDecisions(decisions) {
  if (!decisions || !decisions.length) return '<div class="muted">暂无人工操作</div>';
  return `<div class="table-wrap"><table>
    <thead><tr><th>时间</th><th>操作</th><th>从</th><th>到</th><th>备注</th></tr></thead>
    <tbody>${decisions.map(d => `<tr>
      <td class="small">${esc(fmtTime(d.created_at))}</td><td>${esc(d.action)}</td>
      <td>${esc(d.from_status || "")}</td><td>${esc(d.to_status || "")}</td>
      <td class="small">${esc(d.note || "")}</td>
    </tr>`).join("")}</tbody></table></div>`;
}

function actionBar(t) {
  const id = t.id;
  if (t.status === "NEEDS_REVIEW" && !t.final_path) {
    return `<div class="actionbar">
      <span class="error-text" style="max-width:none">该任务没有生成成品（模特图人脸不可用或素材不足）。请换模特图/人脸图后重新生成，或放弃。</span>
      <span class="spacer"></span>
      <button class="warn" onclick="decide(${id}, 'redo', null, 'prompt')">换图后重新生成</button>
      <button class="danger" onclick="decide(${id}, 'abandon')">放弃</button>
    </div>`;
  }
  if (t.status === "NEEDS_REVIEW") {
    return `<div class="actionbar">
      <button class="primary" onclick="decide(${id}, 'approve')">通过并发布</button>
      <button class="warn" onclick="decide(${id}, 'redo', null, 'generate')">重新生成（1 次付费）</button>
      <textarea id="note-input" rows="2" placeholder="给下一轮的具体要求，例如：纽扣要 3 组双排；领口要圆领包边；不要改背景"></textarea>
      <button class="warn" onclick="decide(${id}, 'redo_with_note', byId('note-input').value, 'generate')">带备注重新生成</button>
      <span class="spacer"></span>
      <button class="danger" onclick="decide(${id}, 'abandon')">放弃</button>
    </div>`;
  }
  if (t.status === "UNKNOWN_BILLING") {
    return `<div class="actionbar">
      <span class="error-text" style="max-width:none">上次付费请求结果不明，系统可能已按配置重试/切模型，仍无法确认。请先到 88API 控制台核对用量，再决定。</span>
      <span class="spacer"></span>
      <button class="warn" onclick="decide(${id}, 'redo', null, 'generate')">确认失败，授权重新生成</button>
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
    const clothing = (t.clothing_paths || []).map((_, i) => {
      const r = (t.clothing_roles || [])[i] || {};
      const label = r.role
        ? `${r.part || ""}${r.role}${r.group === "整体" ? "整体" : "细节"}`
        : `衣服图 ${i + 1}`;
      return figure(`/img/${id}/garment/${i}`, label);
    }).join("");
    const faces = (t.face_paths && t.face_paths.length)
      ? t.face_paths
      : (t.face_path ? [t.face_path] : []);
    const faceFigures = faces.map((_, i) =>
      figure(`/img/${id}/face/${i}`, `人脸图 ${i + 1}`)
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
          <span>质检 ${esc(t.qc_overall || "-")}</span>
          <span>换脸 ${p.skip_face ? "否" : "是"}</span>
          <span>眼镜 ${glassesText}</span>
          ${p.face_view ? `<span>角度 ${esc(p.face_view)}</span>` : ""}
          <span class="mono">key ${esc(t.task_key)}</span>
          <span>更新 ${esc(fmtTime(t.updated_at))}</span>
          <span><a href="/">← 返回列表</a></span>
        </div>
      </div>
      <div class="card compare-card">
        <h3>换脸前后对比</h3>
        <div class="compare-grid">
          ${figure(`/img/${id}/model`, "原模特图")}
          ${t.final_path ? figure(`/img/${id}/final`, "最终成品（换脸后）") : '<div class="compare-empty">尚未生成成品</div>'}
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
  const messages = {
    approve: "确认通过并发布到 AI成品？",
    abandon: "确认放弃这个任务？",
    redo: "重新生成会产生 1 次付费调用，确认继续？",
    redo_with_note: "带备注重新生成会产生 1 次付费调用，确认继续？",
  };
  if (messages[action] && !confirm(messages[action])) return;
  try {
    await api(`/api/tasks/${id}/decision`, {
      method: "POST",
      body: JSON.stringify({ action, note: note || null, from_stage: fromStage || null }),
    });
    if (after) {
      lastGroupSig = "";
      await after();
    } else await loadDetail(id);
  } catch (e) {
    alert("操作失败: " + e.message);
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
let groupPollTimer = null;
let lastGroupSig = "";
const AUTO_REFRESH_MS = 60000;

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

async function loadGroupList(force = false) {
  const app = document.getElementById("app");
  const projectOptions = projects.map(p =>
    `<option value="${esc(p)}" ${p === currentProject ? "selected" : ""}>${esc(p)}</option>`
  ).join("");
  const toolbar = `<div class="toolbar">
    ${GROUP_FILTERS.map(([value, label]) =>
      `<button data-group-filter="${value}" class="${value === currentGroupFilter ? "active" : ""}" onclick="setGroupFilter('${value}')">${label}</button>`
    ).join("")}
    <span class="sep"></span>
    <select onchange="setProject(this.value)">
      <option value="">全部项目</option>${projectOptions}
    </select>
    <span class="spacer"></span>
    <button onclick="loadOverview();loadGroupList(true)">刷新</button>
  </div>`;
  const params = new URLSearchParams({ status: currentGroupFilter, limit: "200" });
  if (currentProject) params.set("project", currentProject);
  if (force) params.set("refresh", "1");
  try {
    const data = await api(`/api/skus?${params.toString()}`);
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
    app.innerHTML = toolbar + `<div class="banner red">加载失败: ${esc(e.message)}</div>`;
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
  const actions = [];
  if (t.status === "NEEDS_REVIEW") {
    if (!historical) {
      actions.push(`<button class="primary" onclick="decide(${t.id}, 'approve', null, null, () => loadGroup('${gid}'))">通过并进确认图</button>`);
    }
    actions.push(`<button class="warn" onclick="decide(${t.id}, 'redo', null, 'generate', () => loadGroup('${gid}'))">重新生成</button>`);
    actions.push(`<button class="warn" onclick="decide(${t.id}, 'redo_with_note', document.getElementById('${noteId}').value, 'generate', () => loadGroup('${gid}'))">带备注重新生成</button>`);
    actions.push(`<button class="danger" onclick="decide(${t.id}, 'abandon', null, null, () => loadGroup('${gid}'))">放弃</button>`);
  }
  const finalFigure = t.images && t.images.final
    ? figure(t.images.final, "最终成品")
    : '<div class="compare-empty">无最终成品</div>';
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
      ${t.status === "NEEDS_REVIEW" ? `<textarea id="${noteId}" rows="2" placeholder="给下一轮的具体要求"></textarea>` : ""}
      ${renderTimeline(t)}
      ${t.last_error ? `<div class="banner amber">${esc(t.last_error)}</div>` : ""}
      <details><summary>成品质检</summary>${renderQc(t.qc)}</details>
      <details><summary>人工操作记录</summary>${renderDecisions(t.decisions)}</details>
    </div>
  </article>`;
}

function stageCard(g, stage, title, body, canRun, canForce) {
  const jobs = (g.jobs || []).filter(j => j.stage === stage);
  const job = jobs[0];
  const disabled = canRun ? "" : "disabled";
  const runBtn = `<button class="primary" ${disabled} onclick="runStage('${g.group_id}','${stage}',false)">执行</button>`;
  const forceBtn = (canForce && canRun)
    ? `<button class="warn" onclick="runStage('${g.group_id}','${stage}',true)">重新生成</button>` : "";
  const log = job ? `<a class="small" href="${esc(job.log_url)}" target="_blank">查看日志（${esc(job.status)}）</a>` : "";
  return `<div class="card stage-card">
    <div class="stage-head"><h3>${esc(title)}</h3>${job ? statusBadge(job.status, job.status) : ""}</div>
    <div class="stage-meta">${body}</div>
    <div class="stage-actions">${runBtn}${forceBtn}${log}</div>
  </div>`;
}

function renderPostStages(g) {
  const p = g.post || {};
  const a = g.artifacts || {};
  const ratios = p.ratios || {};
  const detail = p.detail || {};
  const slices = p.slices || {};
  const ratioBody = Object.entries(ratios.by_ratio || {}).map(([r, n]) =>
    `${esc(r)} ${n}/${ratios.expected || 0}`
  ).join(" · ") || "无确认图";
  const detailBody = detail.done
    ? `jpg ${detail.jpg ? "✓" : "-"} · psd ${detail.psd ? "✓" : "-"}`
    : "未生成";
  const sliceBody = `${slices.done || 0}/${slices.expected || 15} 张`;
  const detailPreview = (a.detail && a.detail.jpg_url)
    ? `<a href="${esc(a.detail.jpg_url)}" target="_blank"><img class="stage-thumb" src="${esc(a.detail.jpg_url)}" loading="lazy"></a>` : "";
  const slicePreview = (a.slices || []).slice(0, 5).map(s =>
    `<img class="stage-thumb" src="${esc(s.url)}" loading="lazy" onclick="openModal(this.src)">`
  ).join("");
  return `<div class="post-grid">
    ${stageCard(g, "ratios", "主图比例", ratioBody, Boolean(g.usable.confirm_images), ratios.complete || ratios.stale)}
    ${stageCard(g, "detail", "详情页", detailBody + detailPreview, Boolean(g.usable.confirm_images), detail.done || detail.stale)}
    ${stageCard(g, "slice", "切片", sliceBody + `<div class="stage-thumbs">${slicePreview}</div>`, Boolean(detail.done), slices.complete || slices.stale)}
  </div>`;
}

async function runStage(gid, stage, force) {
  if (!confirm(`确认执行 ${stage}${force ? "（强制重做）" : ""}？`)) return;
  try {
    await api(`/api/skus/${gid}/stage`, {
      method: "POST",
      body: JSON.stringify({ stage, force }),
    });
    lastGroupSig = "";
    await loadGroup(gid);
  } catch (e) {
    alert("执行失败: " + e.message);
  }
}

async function syncConfirm(gid) {
  try {
    await api(`/api/skus/${gid}/sync-confirm`, { method: "POST", body: "{}" });
    lastGroupSig = "";
    await loadGroup(gid);
  } catch (e) {
    alert("补确认失败: " + e.message);
  }
}

async function loadGroup(gid, force = false) {
  const app = document.getElementById("app");
  try {
    if (force) lastGroupSig = "";
    const g = await api(`/api/skus/${gid}${force ? "?refresh=1" : ""}`);
    const sig = JSON.stringify({
      id: g.group_id, stage: g.stage, counts: g.counts, usable: g.usable, post: g.post,
      jobs: (g.jobs || []).map(j => [j.id, j.status]),
      tasks: (g.tasks || []).map(t => [t.id, t.status, t.stage, t.qc_overall, t.has_final, t.attempt]),
    });
    if (!force && sig === lastGroupSig) return;
    lastGroupSig = sig;
    const c = g.counts || {};
    const u = g.usable || {};
    const usable = (g.artifacts && g.artifacts.confirm) || [];
    const banners = [];
    if (!g.fs_ok) banners.push(`<div class="banner red">SKU 目录不可访问。</div>`);
    if (g.status_sync_required) banners.push(`<div class="banner amber">已有确认图，但部分子任务状态仍是待复核；以后段产物为准，可人工核对后补状态。</div>`);
    if (u.missing_confirm) banners.push(`<div class="banner amber">有 ${u.missing_confirm} 个已通过任务缺确认图。<button onclick="syncConfirm('${gid}')">补写确认图</button></div>`);
    if ((c.second_pending || 0) > 0) banners.push(`<div class="banner amber">有 ${c.second_pending} 张待二次调整，请先处理。</div>`);
    app.innerHTML = `
      <div class="detail-head">
        <h2>${esc(g.project)} / ${esc(g.date || "无日期")} / ${esc(g.sku)} ${groupStageBadge(g.stage, g.stage_label)}</h2>
        <div class="detail-meta">
          <span>子任务 ${c.total || 0}</span><span>通过 ${c.done || 0}</span>
          <span>待人工 ${c.review || 0}</span><span>重做 ${c.redo || 0}</span><span>放弃 ${c.abandoned || 0}</span>
          <span>确认图 ${u.confirm_images || 0}</span>
          <span><a href="/">← 返回货号列表</a></span>
          <button onclick="loadGroup('${gid}', true)">刷新</button>
        </div>
        ${groupProgress(g)}
      </div>
      ${banners.join("")}
      <div class="card usable-card">
        <h3>最终可用图（确认图 ${usable.length} 张）</h3>
        <div class="usable-gallery">${usable.map(x =>
          figure(x.url, x.name)
        ).join("") || '<div class="muted">暂无确认图，后段不可执行。</div>'}</div>
      </div>
      ${renderPostStages(g)}
      <h3 class="section-title">子任务（${(g.tasks || []).length}）</h3>
      <div class="task-list">${(g.tasks || []).map(t => renderTaskCard(t, gid)).join("")}</div>`;
    if (groupPollTimer) clearInterval(groupPollTimer);
    groupPollTimer = setInterval(() => {
      if (document.hidden) return;
      if (!document.getElementById("modal").classList.contains("hidden")) return;
      const tag = document.activeElement && document.activeElement.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA") return;
      loadGroup(gid);
    }, AUTO_REFRESH_MS);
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
    if (pollTimer) clearInterval(pollTimer);
    if (groupPollTimer) clearInterval(groupPollTimer);
    await loadDetail(Number(taskMatch[1]));
  } else if (groupMatch) {
    if (pollTimer) clearInterval(pollTimer);
    await loadGroup(decodeURIComponent(groupMatch[1]));
  } else {
    if (groupPollTimer) clearInterval(groupPollTimer);
    await loadGroupList();
    if (pollTimer) clearInterval(pollTimer);
    pollTimer = setInterval(() => {
      if (document.hidden) return;
      loadOverview();
      loadGroupList();
    }, AUTO_REFRESH_MS);
  }
}

boot();
