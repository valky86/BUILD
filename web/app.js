"use strict";

const $ = (id) => document.getElementById(id);
let cur = null;          // 当前项目名
let segsMeta = [];       // 段列表 {n, title, raw}
let answers = {};        // 澄清问答答案
let intakeData = null;   // 需求分类结果
let es = null;           // SSE
let pollTimer = null;
let categories = [];
let planBaseline = "";   // 规划文本基线(用于脏检测)
let manualReady = false;

async function api(url, opts = {}) {
  const r = await fetch(url, {
    headers: opts.body && !(opts.body instanceof FormData) ? { "Content-Type": "application/json" } : {},
    ...opts,
  });
  if (!r.ok) {
    let msg = r.statusText;
    try { msg = (await r.json()).detail || msg; } catch (e) {}
    throw new Error(`${url} -> ${msg}`);
  }
  return r.json();
}

function downscale(file, maxSide = 2048) {
  return new Promise((resolve, reject) => {
    const img = new Image();
    const url = URL.createObjectURL(file);
    img.onload = () => {
      URL.revokeObjectURL(url);
      const scale = Math.min(1, maxSide / Math.max(img.width, img.height));
      if (scale >= 1) { resolve(file); return; }
      const cv = document.createElement("canvas");
      cv.width = Math.round(img.width * scale);
      cv.height = Math.round(img.height * scale);
      cv.getContext("2d").drawImage(img, 0, 0, cv.width, cv.height);
      cv.toBlob((b) => resolve(new File([b], file.name.replace(/\.[^.]+$/, ".png"), { type: "image/png" })), "image/png");
    };
    img.onerror = reject;
    img.src = url;
  });
}

// ---- 项目列表 ------------------------------------------------------------
async function loadProjects() {
  const { projects } = await api("/api/projects");
  const ul = $("project-list");
  ul.innerHTML = "";
  for (const name of projects) {
    const li = document.createElement("li");
    li.innerHTML = `
      <span class="dot">●</span><span class="pname">${name}</span>
      <span class="pops">
        <button class="small" data-act="rename" title="改名">✎</button>
        <button class="small" data-act="del" title="删除">✕</button>
      </span>`;
    li.onclick = (e) => {
      if (e.target.closest("[data-act]")) return;
      selectProject(name);
    };
    li.querySelector('[data-act="rename"]').onclick = async () => {
      const newName = prompt("新项目名称 (英文/数字)", name);
      if (!newName || newName.trim() === name) return;
      try {
        const r = await api(`/api/projects/${name}`, { method: "PATCH", body: JSON.stringify({ new_name: newName.trim() }) });
        if (cur === name) { cur = null; await selectProject(r.name); }
        await loadProjects();
      } catch (e) { alert(e.message); }
    };
    li.querySelector('[data-act="del"]').onclick = async () => {
      if (!confirm(`确定删除项目 ${name}? 所有视频和规划将被永久删除!`)) return;
      try {
        await api(`/api/projects/${name}`, { method: "DELETE" });
        if (cur === name) { cur = null; clearProjectUI(); }
        await loadProjects();
      } catch (e) { alert(e.message); }
    };
    if (name === cur) li.classList.add("active");
    ul.appendChild(li);
  }
}

async function nextDefaultProjectName() {
  const { projects } = await api("/api/projects");
  const used = new Set(projects);
  let n = 1;
  while (used.has(`PROJECT_${String(n).padStart(3, "0")}`)) n++;
  return `PROJECT_${String(n).padStart(3, "0")}`;
}

async function ensureProject() {
  if (cur) return true;
  const def = await nextDefaultProjectName().catch(() => "");
  const name = (prompt("未选择项目, 请输入新项目名称 (英文/数字)", def) || "").trim();
  if (!name) return false;
  try {
    const body = new FormData();
    body.append("name", name);
    await api("/api/projects", { method: "POST", body });
    await loadProjects();
    await selectProject(name);
    return true;
  } catch (e) { alert(e.message); return false; }
}

$("np-create").onclick = async () => {
  const def = await nextDefaultProjectName().catch(() => "");
  const name = (prompt("输入新项目名称 (英文/数字)", def) || "").trim();
  if (!name) return;
  try {
    const body = new FormData();
    body.append("name", name);
    await api("/api/projects", { method: "POST", body });
    await loadProjects();
    await selectProject(name);
  } catch (e) { alert(e.message); }
};

function setBtnText(btn, text) {
  const span = btn.querySelector("span:not(.btn-icon)");
  if (span) span.textContent = text;
  else btn.textContent = text;
}

function setStatus(el, text, type) {
  el.textContent = text;
  el.classList.remove("status-ok", "status-err");
  if (type) el.classList.add(type);
}

function syncRangeFill(el) {
  const pct = ((el.value - el.min) / (el.max - el.min)) * 100;
  el.style.setProperty("--range-pct", pct + "%");
}

function clearProjectUI() {
  disarmAutoRun();
  $("proj-title").textContent = "选择一个项目，或新建一个开始";
  $("theme").value = "";
  $("plan-text").value = "";
  planBaseline = "";
  $("plan-segments").innerHTML = "";
  $("btn-save-plan").classList.add("hidden");
  $("intake-box").classList.add("hidden");
  $("questions").innerHTML = "";
  $("segments").innerHTML = "";
  $("log").textContent = "";
  $("video-list").innerHTML = "";
  if ($("tail-preview")) $("tail-preview").innerHTML = "";
  setStatus($("upload-status"), "");
  $("pv-timeline").innerHTML = "";
  $("pv-info").textContent = "";
  const pvv = $("pv-video");
  if (pvv) { pvv.removeAttribute("src"); pvv.dataset.src = ""; pvv.load(); }
  const pn = $("pv-final-note");
  if (pn) pn.remove();
  $("pv-wave").classList.add("hidden");
  $("pv-time").textContent = "0:00 / 0:00";
  $("btn-play").classList.remove("hidden");
  $("btn-pause").classList.add("hidden");
  $("tab-manual").disabled = true;
  $("tab-final").disabled = true;
  $("manual-segments").innerHTML = "";
  if ($("manual-status")) $("manual-status").textContent = "自动流程完成后可以修改 PROMPT 并重新生成";
  stopMusic();
  pv.musicBuf = null;
  pv.wave = null;
  pv.segs = [];
  pv.finalMode = false;
  intakeData = null;
  answers = {};
  stopStream();
}

// ---- 项目切换 ------------------------------------------------------------
async function selectProject(name) {
  cur = name;
  document.querySelectorAll("#project-list li").forEach((li) =>
    li.classList.toggle("active", (li.querySelector(".pname") || {}).textContent === name));
  $("proj-title").textContent = name;
  clearProjectUI();
  $("proj-title").textContent = name;
  try {
    const detail = await api(`/api/projects/${name}`);
    $("run-status").textContent = "";
    manualReady = !!detail.manual_ready;
    $("tab-manual").disabled = !manualReady;
    $("tab-final").disabled = !detail.completed;
    renderManualSegments(detail.segments || []);
    await loadPlan();
    await loadVideos();
    if (!detail.has_workflow) setStatus($("upload-status"), "默认 workflow 为空, 请先到全局设置上传 workflow 文件", "status-err");
  } catch (e) { console.warn(e); }
}

// ---- 标签页 --------------------------------------------------------------
document.querySelectorAll("#tabs button").forEach((b) => {
  b.onclick = () => {
    if (b.disabled) return;
    document.querySelectorAll("#tabs button").forEach((x) => x.classList.toggle("active", x === b));
    document.querySelectorAll(".view").forEach((v) => v.classList.add("hidden"));
    $(`view-${b.dataset.view}`).classList.remove("hidden");
    if ((b.dataset.view === "run" || b.dataset.view === "plan") && cur) {
      pollStatus();
      startStream();
      startBuildPolling();
    }
    if (b.dataset.view === "final") stopStream();
  };
});

$("btn-settings").onclick = () => {
  document.querySelectorAll("#tabs button").forEach((x) => x.classList.remove("active"));
  document.querySelectorAll(".view").forEach((v) => v.classList.add("hidden"));
  $("view-settings").classList.remove("hidden");
  loadSettings();
};

// ---- 规划工作台 ----------------------------------------------------------
let autoRunTimer = null;

function disarmAutoRun() {
  if (autoRunTimer) { clearTimeout(autoRunTimer); autoRunTimer = null; }
}

function startBuildPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = setInterval(pollStatus, 4000);
}

function showView(name) {
  document.querySelectorAll("#tabs button").forEach((x) => x.classList.toggle("active", x.dataset.view === name));
  document.querySelectorAll(".view").forEach((v) => v.classList.add("hidden"));
  $(`view-${name}`).classList.remove("hidden");
}

async function finishBuild() {
  if (!cur) return;
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  stopStream();
  const detail = await api(`/api/projects/${cur}`);
  manualReady = !!detail.manual_ready;
  $("tab-manual").disabled = !manualReady;
  $("tab-final").disabled = !detail.completed;
  await loadVideos();
  showView("final");
}

async function startBuild() {
  disarmAutoRun();
  $("tab-final").disabled = true;
  try {
    await api(`/api/projects/${cur}/build/start`, { method: "POST" });
    setStatus($("save-status"), "已开始生成, 实时日志在下方显示", "status-ok");
    pollStatus();
    startStream();
    startBuildPolling();
  } catch (e) {
    setStatus($("save-status"), e.message, "status-err");
  }
}

function renderIntake() {
  if (!intakeData) return;
  $("ik-category").textContent = intakeData.category || "未知";
  $("ik-strategy").textContent = intakeData.strategy;
  $("ik-segments").textContent = intakeData.suggested_segments;
  $("ik-flow").textContent = (intakeData.craft_flow || []).join(" → ");
  $("ik-rationale").textContent = intakeData.rationale || "";
  const sel = $("ik-edit-category");
  sel.innerHTML = "";
  const cats = categories.length ? categories : [intakeData.category, "其他"];
  for (const c of cats) {
    const o = document.createElement("option");
    o.textContent = c; o.value = c;
    if (c === intakeData.category) o.selected = true;
    sel.appendChild(o);
  }
  $("ik-edit-segments").value = intakeData.suggested_segments;
  const qs = $("questions");
  qs.innerHTML = "";
  answers = {};
  (intakeData.questions || []).forEach((q) => {
    const d = document.createElement("div");
    d.className = "q-item";
    d.innerHTML = `<div class="q">${q}</div><input data-q placeholder="回答 (可选)">`;
    qs.appendChild(d);
  });
}

$("btn-intake-edit").onclick = () => {
  $("intake-view").classList.add("hidden");
  $("intake-edit").classList.remove("hidden");
};

$("btn-intake-apply").onclick = () => {
  intakeData.category = $("ik-edit-category").value;
  intakeData.suggested_segments = Math.max(3, Math.min(16, parseInt($("ik-edit-segments").value) || intakeData.suggested_segments));
  $("intake-view").classList.remove("hidden");
  $("intake-edit").classList.add("hidden");
  renderIntake();
};

$("image").onchange = async () => {
  const f = $("image").files[0];
  if (!f || !cur) return;
  setStatus($("upload-status"), "缩放上传中...");
  try {
    const scaled = await downscale(f, 2048);
    const fd = new FormData();
    fd.append("file", scaled);
    fd.append("role", "auto");
    const r = await api(`/api/projects/${cur}/image`, { method: "POST", body: fd });
    const sizeDesc = scaled === f ? "" : ` (已缩放至 ${scaled.size / 1024 | 0}KB)`;
    setStatus($("upload-status"), `已存为 ${r.role === "first" ? "起点图" : "目标成品图"}${sizeDesc}`, "status-ok");
    loadPlan();
  } catch (e) { setStatus($("upload-status"), e.message, "status-err"); }
  $("image").value = "";
};

$("btn-reset-image").onclick = async () => {
  if (!cur) return;
  try {
    await api(`/api/projects/${cur}/image`, { method: "DELETE" });
    setStatus($("upload-status"), "图片已重置", "status-ok");
    loadPlan();
  } catch (e) { setStatus($("upload-status"), e.message, "status-err"); }
};

$("btn-plan").onclick = async () => {
  const theme = $("theme").value.trim();
  if (!theme) { setStatus($("upload-status"), "请先输入视频主题", "status-err"); return; }
  if (!(await ensureProject())) return;
  $("btn-plan").disabled = true;
  setBtnText($("btn-plan"), "规划生成中...");
  document.querySelectorAll(".q-item input").forEach((i) => {
    if (i.value.trim()) answers[i.dataset.q] = i.value.trim();
  });
  const body = { theme, answers: Object.keys(answers).length ? answers : null };
  if (intakeData) {
    body.category = intakeData.category;
    body.suggested_segments = intakeData.suggested_segments;
    if (intakeData.craft_flow) body.craft_flow = intakeData.craft_flow;
  }
  try {
    const r = await api(`/api/projects/${cur}/plan`, { method: "POST", body: JSON.stringify(body) });
    await loadPlan();
    await startBuild();
  } catch (e) { alert(e.message); }
  $("btn-plan").disabled = false;
  setBtnText($("btn-plan"), "生成规划");
};

// ---- 规划编辑器 ----------------------------------------------------------
async function loadPlan() {
  const { meta, text, segments } = await api(`/api/projects/${cur}/plan`);
  $("plan-text").value = text;
  planBaseline = text;
  segsMeta = segments;
  $("btn-save-plan").classList.add("hidden");
  setStatus($("save-status"), "");
  const box = $("plan-segments");
  box.innerHTML = "";
  for (const s of segments) {
    const chip = document.createElement("button");
    chip.className = "seg-chip";
    chip.textContent = `M${s.n} ${s.title}`;
    box.appendChild(chip);
  }
  if (segments.length && $("tail-preview")) {
    $("tail-preview").innerHTML =
      `<span class="dim">首帧:</span><img src="/media/${cur}/first.png" onerror="this.style.display='none'">` +
      `<span class="dim">目标:</span><img src="/media/${cur}/product.png" onerror="this.style.display='none'">`;
  }
}

$("plan-text").oninput = () => {
  const dirty = $("plan-text").value !== planBaseline;
  $("btn-save-plan").classList.toggle("hidden", !dirty);
  disarmAutoRun();
};

$("btn-save-plan").onclick = async () => {
  disarmAutoRun();
  try {
    await api(`/api/projects/${cur}/plan`, { method: "PUT", body: JSON.stringify({ text: $("plan-text").value }) });
    planBaseline = $("plan-text").value;
    $("btn-save-plan").classList.add("hidden");
    setStatus($("save-status"), "已保存并替换 ✓", "status-ok");
  } catch (e) { setStatus($("save-status"), e.message, "status-err"); }
};

// ---- 运行控制台 ----------------------------------------------------------
function startStream() {
  if (!cur || es) return;
  es = new EventSource(`/api/projects/${cur}/build/stream`);
  es.onmessage = (e) => {
    if (e.data) {
      const log = $("log");
      const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 60;
      const line = e.data.line;
      log.textContent += (line || "") + "\n";
      const lines = log.textContent.split("\n");
      if (lines.length > 600) log.textContent = lines.slice(-500).join("\n");
      if (atBottom) log.scrollTop = log.scrollHeight;
    }
  };
  es.onerror = () => { es.close(); es = null; };
}

function stopStream() {
  if (es) { es.close(); es = null; }
  if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
}

async function pollStatus() {
  if (!cur) return;
  try {
    const st = await api(`/api/projects/${cur}/build/status`);
    const badge = $("run-status");
    badge.className = "badge" + (st.running ? (st.paused ? " paused" : " running") : "");
    badge.textContent = st.running ? (st.paused ? "已暂停" : "运行中") : "空闲";
    if (st.last_lines && st.last_lines.length && !$("log").textContent.trim()) {
      $("log").textContent = st.last_lines.join("\n");
    }
    const detail = await api(`/api/projects/${cur}`);
    renderSegments(detail.segments || []);
    manualReady = !!detail.manual_ready;
    $("tab-manual").disabled = !manualReady;
    renderManualSegments(detail.segments || []);
    if (!st.running && detail.completed) {
      await finishBuild();
    }
  } catch (e) { /* 忽略轮询错误 */ }
}

function renderManualSegments(list) {
  const box = $("manual-segments");
  if (!box) return;
  box.innerHTML = "";
  if (!list.length) {
    box.innerHTML = '<p class="dim">自动流程完成后, 每个镜头的首帧和 PROMPT 会显示在这里。</p>';
    return;
  }
  for (const s of list) {
    const card = document.createElement("div");
    card.className = "manual-seg-card";
    card.innerHTML = `
      <div class="manual-seg-head"><b>M${s.i} ${escapeHtml(s.title || "")}</b><span class="dim">${escapeHtml(s.video || "")}</span></div>
      <div class="manual-seg-body">
        <img src="/media/${cur}/${encodeURIComponent(s.frame || "")}" onerror="this.style.display='none'">
        <textarea class="manual-prompt" rows="10" spellcheck="false"></textarea>
      </div>
      <button class="primary manual-generate">手动生成此镜头</button>`;
    card.querySelector(".manual-prompt").value = s.prompt || "";
    card.querySelector(".manual-generate").onclick = () => manualGenerate(s.i, card.querySelector(".manual-prompt").value);
    box.appendChild(card);
  }
}

function escapeHtml(text) {
  return String(text).replace(/[&<>"']/g, (c) => ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}[c]));
}

async function manualGenerate(n, prompt) {
  if (!prompt.trim()) return setStatus($("manual-status"), "PROMPT 不能为空", "status-err");
  const changeMore = confirm(`当前操作会替换 M${n} 及其之后的所有视频。是否需要先修改其他 PROMPT?`);
  if (changeMore) {
    setStatus($("manual-status"), "请先修改其他镜头 PROMPT, 再点击对应的手动生成按钮", "status-ok");
    return;
  }
  try {
    $("tab-final").disabled = true;
    await api(`/api/projects/${cur}/build/manual`, { method: "POST", body: JSON.stringify({ n, prompt }) });
    setStatus($("manual-status"), `已启动 M${n} 手动生成`, "status-ok");
    startStream();
    startBuildPolling();
  } catch (e) { setStatus($("manual-status"), e.message, "status-err"); }
}

function renderSegments(list) {
  const box = $("segments");
  box.innerHTML = "";
  if (!list.length) { box.innerHTML = '<p class="dim">暂无完成的分段, 启动构建后状态会在此更新</p>'; return; }
  for (const s of list) {
    const card = document.createElement("div");
    card.className = "seg-card";
    const tail = s.video.replace(/\.mp4$/, "_tail.png");
    const cls = s.status ? (s.status.includes("失败") || s.status.includes("错误") ? "err" : "") : "pending";
    card.innerHTML = `
      <div class="head"><b>段 ${s.i}${s.title ? ': ' + s.title : ''}</b>
        <span class="status ${cls}">${s.decision || ''}</span></div>
      <p>${s.video}</p>
      ${s.rationale ? `<p>${s.rationale}</p>` : ''}
      ${s.status ? `<p>审核: ${s.status}</p>` : ''}
      <img src="/media/${cur}/${tail}" onerror="this.style.display='none'">`;
    box.appendChild(card);
  }
}

// ---- 成品库 ----------------------------------------------------------------
// 播放器状态: 视频轨(纯视频) + Web Audio 实时混音音乐, 预览不落盘
let pv = { ctx: null, gain: null, musicBuf: null, musicSrc: null, segs: [], musicOn: false, vol: 1, offset: 0, wave: null, finalMode: false };

function stopMusic() {
  if (pv.musicSrc) {
    try { pv.musicSrc.stop(); } catch (e) {}
    pv.musicSrc = null;
  }
}

function startMusic() {
  if (pv.finalMode || !pv.musicOn || !pv.musicBuf) return;
  const v = $("pv-video");
  if (!pv.ctx) pv.ctx = new (window.AudioContext || window.webkitAudioContext)();
  pv.ctx.resume();
  const dur = pv.musicBuf.duration || 1;
  const off = isFinite(v.currentTime) ? ((pv.offset + v.currentTime) % dur) : (pv.offset % dur);
  if (!pv.gain) {
    pv.gain = pv.ctx.createGain();
    pv.gain.connect(pv.ctx.destination);
  }
  pv.gain.gain.value = pv.vol;
  const src = pv.ctx.createBufferSource();
  src.buffer = pv.musicBuf;
  src.loop = true;
  src.connect(pv.gain);
  src.start(0, off);
  pv.musicSrc = src;
}

async function ensureTrack() {
  const v = $("pv-video");
  if (v.dataset.src && v.dataset.src.endsWith("_video_track.mp4")) return;
  $("pv-info").textContent = "正在准备视频轨(首次拼接, 稍候)...";
  try {
    const r = await api(`/api/projects/${cur}/track`, { method: "POST" });
    v.dataset.src = `/media/${cur}/${r.track}`;
    v.src = v.dataset.src;
    $("pv-info").textContent = "";
  } catch (e) {
    $("pv-info").textContent = e.message;
    throw e;
  }
}

async function loadMusic() {
  stopMusic();
  pv.musicBuf = null;
  if (!pv.musicOn) return;
  try {
    const resp = await fetch(`/media/${cur}/music.mp3`);
    if (!resp.ok) { pv.musicOn = false; return; }
    const arr = await resp.arrayBuffer();
    if (!pv.ctx) pv.ctx = new (window.AudioContext || window.webkitAudioContext)();
    pv.musicBuf = await pv.ctx.decodeAudioData(arr);
  } catch (e) {
    $("pv-info").textContent = "音乐解码失败: " + e.message;
  }
}

function renderTimeline() {
  const tl = $("pv-timeline");
  tl.innerHTML = "";
  if (!pv.segs.length) return;
  const total = pv.segs.reduce((a, s) => a + s.duration, 0) || 1;
  let acc = 0;
  for (const s of pv.segs) {
    const start = acc;
    acc += s.duration;
    const seg = document.createElement("div");
    seg.className = "tl-seg";
    seg.style.width = (s.duration / total * 100) + "%";
    seg.title = `${s.name} (${s.duration.toFixed(1)}s)`;
    seg.onclick = (e) => {
      const rect = seg.getBoundingClientRect();
      const frac = rect.width ? (e.clientX - rect.left) / rect.width : 0;
      $("pv-video").currentTime = Math.min(start + frac * s.duration, acc - 0.01);
    };
    tl.appendChild(seg);
  }
}

async function loadVideos() {
  if (!cur) return;
  const s = await api(`/api/projects/${cur}/videos`);
  pv.musicOn = s.music;
  pv.vol = s.music_volume ?? 1;
  pv.offset = s.music_offset ?? 0;
  pv.finalMode = !!s.final.exists;
  pv.segs = s.segments || [];
  setStatus($("audio-status"), s.music ? "已有背景音乐 (播放预览实时混音)" : "");
  $("btn-remove-audio").style.display = s.music ? "" : "none";
  $("btn-reset-audio").style.display = "";
  const vr = $("volume-row");
  vr.classList.toggle("hidden", !s.music);
  const or = $("offset-row");
  or.classList.toggle("hidden", !s.music);
  if (s.music) {
    const pct = Math.max(10, Math.min(300, Math.round((s.music_volume ?? 1) * 100)));
    $("music-volume").value = pct;
    $("music-volume-label").textContent = pct + "%";
    syncRangeFill($("music-volume"));
    $("music-offset").value = Math.round((s.music_offset ?? 0) * 10) / 10;
  }
  renderTimeline();
  loadWaveform();
  const v = $("pv-video");
  if (s.final.exists) {
    v.dataset.src = `/media/${cur}/final_output.mp4`;
    v.src = v.dataset.src;
  } else if (s.track_ready) {
    v.dataset.src = `/media/${cur}/_video_track.mp4`;
    const keep = v.currentTime;
    v.src = v.dataset.src;
    if (keep) v.currentTime = keep;
  } else {
    v.dataset.src = "";
    v.removeAttribute("src");
    v.load();
  }
  $("pv-info").textContent = s.final.exists
    ? "已加载最终成片, 点击播放按钮预览"
    : (s.track_ready
    ? (s.music ? "播放预览 = 视频轨 + 背景音乐实时混音; 点「保存视频」才合成成片" : "预览 = 分段原声拼接")
    : "点击播放将自动拼接视频轨 (首次稍候)");
  loadMusic().catch(() => {});
  const fp = $("final-player");
  if (s.final.exists) {
    if (!$("pv-final-note")) {
      const n = document.createElement("div");
      n.id = "pv-final-note";
      n.className = "dim";
      n.style.cssText = "margin-top:6px";
      fp.appendChild(n);
    }
    $("pv-final-note").textContent = `已保存成片: final_output.mp4 (${(s.final.size / 1048576).toFixed(1)} MB), 重新保存将按当前设置覆盖`;
  }
  const vl = $("video-list");
  vl.innerHTML = "";
  if (!s.videos.length) { vl.innerHTML = '<p class="dim">尚无分段视频</p>'; return; }
  for (const vd of s.videos) {
    const d = document.createElement("div");
    d.className = "vid-card";
    const src = vd.preview || vd.name;
    d.innerHTML = `
      <video controls preload="none" src="/media/${cur}/${src}"></video>
      ${vd.tail ? `<img src="/media/${cur}/${vd.tail}" title="尾帧">` : ""}
      <div class="name">${vd.name} (${vd.duration.toFixed(1)}s)${vd.preview ? " · 带音频" : ""}</div>`;
    vl.appendChild(d);
  }
}

function fmtTime(s) {
  if (!isFinite(s) || s < 0) s = 0;
  return Math.floor(s / 60) + ":" + (Math.floor(s % 60)).toString().padStart(2, "0");
}

function drawWaveform() {
  const cv = $("pv-wave");
  const wd = pv.wave;
  if (!wd || !wd.peaks || !wd.peaks.length) { cv.classList.add("hidden"); return; }
  cv.classList.remove("hidden");
  const dpr = window.devicePixelRatio || 1;
  const w = cv.clientWidth || 720;
  const h = cv.clientHeight || 48;
  cv.width = w * dpr;
  cv.height = h * dpr;
  const ctx = cv.getContext("2d");
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, w, h);
  const mid = h / 2;
  const n = wd.peaks.length;
  const step = w / n;
  ctx.fillStyle = "#4a4239";
  for (let i = 0; i < n; i++) {
    const ph = Math.max(1, wd.peaks[i] * (h - 4));
    ctx.fillRect(i * step, mid - ph / 2, Math.max(1, step - 0.5), ph);
  }
  if (pv.musicOn && pv.offset > 0) {
    const x = Math.min(w - 1, pv.offset / (wd.duration || 1) * w);
    ctx.fillStyle = "#c2410c";
    ctx.fillRect(x, 0, 1.5, h);
    ctx.font = "10px sans-serif";
    ctx.fillText("起点", x + 3, 10);
  }
  $("pv-wave-title") && ($("pv-wave-title").textContent = `音乐波形 (全长 ${fmtTime(wd.duration)})`);
}

async function loadWaveform() {
  pv.wave = null;
  if (!pv.musicOn) { drawWaveform(); return; }
  try {
    pv.wave = await api(`/api/projects/${cur}/music/waveform`);
  } catch (e) { pv.wave = null; }
  drawWaveform();
}

function syncPlayerButtons(playing) {
  $("btn-play").classList.toggle("hidden", playing);
  $("btn-pause").classList.toggle("hidden", !playing);
}

$("btn-play").onclick = async () => {
  const v = $("pv-video");
  if (pv.finalMode) {
    if (!v.src) {
      v.dataset.src = `/media/${cur}/final_output.mp4`;
      v.src = v.dataset.src;
    }
  } else if (!v.dataset.src || !v.dataset.src.endsWith("_video_track.mp4")) {
    await ensureTrack().catch(() => {});
  }
  if (!$("pv-video").src) return;
  const vv = $("pv-video");
  if (vv.ended || !isFinite(vv.currentTime) || vv.currentTime >= (vv.duration || 0)) {
    vv.currentTime = 0;
  }
  try { await vv.play(); } catch (e) { $("pv-info").textContent = "播放失败: " + e.message; }
};

$("btn-pause").onclick = () => {
  const v = $("pv-video");
  v.pause();
  syncPlayerButtons(false);
};

$("btn-stop").onclick = () => {
  const v = $("pv-video");
  v.pause();
  v.currentTime = 0;
  stopMusic();
  syncPlayerButtons(false);
  $("pv-time").textContent = `0:00 / ${fmtTime(v.duration)}`;
};

window.addEventListener("keydown", (e) => {
  const t = e.target;
  if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT")) return;
  if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
  const v = $("pv-video");
  if (!v.src) return;
  e.preventDefault();
  const dt = e.key === "ArrowLeft" ? -5 : 5;
  v.currentTime = Math.max(0, Math.min((v.duration || 0) - 0.05, v.currentTime + dt));
  $("pv-info").textContent = `已跳转 ${dt > 0 ? "+" : ""}${dt}s (${fmtTime(v.currentTime)})`;
  setTimeout(() => { if (v.paused) $("pv-info").textContent = ""; }, 1500);
});

$("pv-video").onplay = () => {
  syncPlayerButtons(true);
  startMusic();
};
$("pv-video").onpause = () => {
  syncPlayerButtons(false);
  stopMusic();
};
$("pv-video").onended = () => {
  syncPlayerButtons(false);
  stopMusic();
};
$("pv-video").onseeked = () => { if (!$("pv-video").paused) startMusic(); };
$("pv-video").ontimeupdate = () => {
  const v = $("pv-video");
  if (isFinite(v.duration)) $("pv-time").textContent = `${fmtTime(v.currentTime)} / ${fmtTime(v.duration)}`;
};

$("music-offset").onchange = async () => {
  const val = Math.max(0, parseFloat($("music-offset").value) || 0);
  $("music-offset").value = val;
  pv.offset = val;
  drawWaveform();
  setStatus($("audio-status"), `音乐起点已设为 ${val}s, 从头播放预览`, "status-ok");
  try {
    await api(`/api/projects/${cur}/audio/offset`, {
      method: "PUT",
      body: JSON.stringify({ volume: val }),
    });
  } catch (e) { setStatus($("audio-status"), e.message, "status-err"); }
  const v = $("pv-video");
  if (v.src) {
    v.currentTime = 0;
    v.play().catch(() => {});
  }
};

$("music-volume").oninput = () => {
  const pct = parseInt($("music-volume").value) || 100;
  $("music-volume-label").textContent = pct + "%";
  syncRangeFill($("music-volume"));
  if (pv.gain) pv.gain.gain.value = pct / 100;
};

$("music-volume").onchange = async () => {
  const pct = parseInt($("music-volume").value) || 100;
  pv.vol = pct / 100;
  syncRangeFill($("music-volume"));
  if (pv.gain) pv.gain.gain.value = pv.vol;
  try {
    await api(`/api/projects/${cur}/audio/volume`, {
      method: "PUT",
      body: JSON.stringify({ volume: pv.vol }),
    });
    setStatus($("audio-status"), `音量已调整为 ${pct}% (预览即时生效, 保存时写入成片)`, "status-ok");
  } catch (e) { setStatus($("audio-status"), e.message, "status-err"); }
};

$("audio-file").onchange = async () => {
  const f = $("audio-file").files[0];
  if (!f || !cur) return;
  setStatus($("audio-status"), "上传中...");
  try {
    const fd = new FormData();
    fd.append("file", f);
    const r = await api(`/api/projects/${cur}/audio`, { method: "POST", body: fd });
    pv.musicOn = true;
    await loadMusic().catch(() => {});
    await loadWaveform();
    setStatus($("audio-status"), "背景音乐已上传, 点击播放即可预览混音效果 ✓", "status-ok");
    $("btn-remove-audio").style.display = "";
    $("volume-row").classList.remove("hidden");
    $("offset-row").classList.remove("hidden");
    $("pv-info").textContent = "播放预览 = 视频轨 + 背景音乐实时混音; 点「保存视频」才合成成片";
  } catch (e) { setStatus($("audio-status"), e.message, "status-err"); }
  $("audio-file").value = "";
};

$("btn-remove-audio").onclick = async () => {
  setStatus($("audio-status"), "移除中...");
  try {
    const r = await api(`/api/projects/${cur}/audio`, { method: "DELETE" });
    pv.musicOn = false;
    stopMusic();
    pv.musicBuf = null;
    await loadWaveform();
    $("audio-status").textContent = "音频已移除, 预览即时静音 ✓";
    $("btn-remove-audio").style.display = "none";
    $("volume-row").classList.add("hidden");
    $("offset-row").classList.add("hidden");
    $("pv-info").textContent = "已移除音乐, 保存视频时按当前设置覆盖成片";
  } catch (e) { setStatus($("audio-status"), e.message, "status-err"); }
};

$("btn-reset-audio").onclick = async () => {
  if (!confirm("重置将移除背景音乐与音量设置, 还原到最初的分段拼接状态?")) return;
  setStatus($("audio-status"), "重置中...");
  try {
    const r = await api(`/api/projects/${cur}/audio/reset`, { method: "POST" });
    pv.musicOn = false;
    pv.vol = 1;
    pv.offset = 0;
    stopMusic();
    pv.musicBuf = null;
    await loadWaveform();
    $("audio-status").textContent = "已重置为原始拼接状态 ✓";
    $("btn-remove-audio").style.display = "none";
    $("volume-row").classList.add("hidden");
    $("offset-row").classList.add("hidden");
    $("pv-info").textContent = "已重置, 预览 = 分段原声拼接; 保存视频时按当前设置覆盖成片";
  } catch (e) { setStatus($("audio-status"), e.message, "status-err"); }
};

$("btn-merge").onclick = async () => {
  $("btn-merge").disabled = true;
  setBtnText($("btn-merge"), "保存中(后台合成)...");
  try {
    const r = await api(`/api/projects/${cur}/merge`, { method: "POST" });
    alert("视频已保存 ✓ (视频轨缓存复用, 仅合成音频)");
    loadVideos();
  } catch (e) { alert(e.message); }
  $("btn-merge").disabled = false;
  setBtnText($("btn-merge"), "保存视频");
};

// ---- 设置 ----------------------------------------------------------------
let providersUI = [];  // [{base_url, keys: [], models: [], picked: Set}]
let modelPresets = []; // [{name, base_url}]
let setupWfUploaded = false;

function esc(s) {
  return String(s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

// 拉取某卡片的模型列表: 成功后更新 p.models 并保留已有勾选; 失败返回 false 并显示手动输入区
async function fetchModelsFor(card, p, auto) {
  const url = card.querySelector(".prov-url").value.trim();
  const key = card.querySelector(".prov-key1").value.trim();
  if (!url) return false;
  const errBox = card.querySelector(".prov-err");
  const doFetch = async () => {
    const r = await api("/api/settings/fetch-models", {
      method: "POST",
      body: JSON.stringify({ base_url: url, api_key: key }),
    });
    return r.models || [];
  };
  try {
    if (auto) errBox.textContent = "正在获取模型列表...";
    const list = await doFetch();
    const keep = new Set(p.picked);
    p.models = list;
    p.picked = new Set(list.filter((m) => keep.has(m)));
    card.querySelector(".prov-manual-row").classList.add("hidden");
    card.querySelector(".prov-manual").value = [...p.picked].join(",");
    errBox.textContent = "";
    if (card._refresh) card._refresh();
    return true;
  } catch (e) {
    errBox.textContent = `自动获取模型列表失败: ${e.message}`;
    card.querySelector(".prov-manual-row").classList.remove("hidden");
    return false;
  }
}

function renderProviders() {
  const box = $("providers");
  box.innerHTML = "";
  providersUI.forEach((p, i) => {
    const card = document.createElement("div");
    card.className = "prov-card";
    card.innerHTML = `
      <div class="prov-head">
        <b>服务商 ${i + 1}${i === 0 ? ' (默认)' : ''}</b>
        <div class="row">
          <button class="small prov-fetch">↻ 从服务拉取模型</button>
          <button class="ghost small prov-del" ${i === 0 ? 'disabled title="默认服务商不可删除"' : ''}>删除</button>
        </div>
      </div>
      <label>常用服务商
        <select class="prov-preset"></select>
      </label>
      <label>Base URL (输入后自动拉取该地址的 /models 模型列表)
        <input class="prov-url" placeholder="https://api.example.com/v1" value="${esc(p.base_url)}">
      </label>
      <div class="row">
        <label class="prov-key-field">API Key 1
          <input class="prov-key1" type="password" autocomplete="off" placeholder="sk-... (可选, 部分服务公开)" value="${esc(p.keys[0] || '')}">
        </label>
        <label class="prov-key-field">API Key 2 (备用轮询)
          <input class="prov-key2" type="password" autocomplete="off" placeholder="sk-... (可选)" value="${esc(p.keys[1] || '')}">
        </label>
      </div>
      <div class="row">
        <input class="prov-search" placeholder="搜索模型...">
        <span class="prov-count dim"></span>
      </div>
      <div class="prov-models"></div>
      <div class="prov-manual-row hidden">
        <label>手动输入模型 (逗号分隔, 失焦后生效)
          <textarea class="prov-manual" rows="2" spellcheck="false" placeholder="model-a,model-b,model-c"></textarea>
        </label>
      </div>
      <div class="prov-err dim"></div>
      <textarea class="prov-models-raw hidden" spellcheck="false"></textarea>`;
    box.appendChild(card);

    const modelsBox = card.querySelector(".prov-models");
    const search = card.querySelector(".prov-search");
    const raw = card.querySelector(".prov-models-raw");
    const count = card.querySelector(".prov-count");

    const refreshModels = () => {
      const q = search.value.trim().toLowerCase();
      const sel = p.picked;
      modelsBox.innerHTML = "";
      let shown = 0;
      for (const m of p.models) {
        if (q && !m.toLowerCase().includes(q)) continue;
        shown++;
        const chip = document.createElement("button");
        chip.type = "button";
        chip.className = "model-chip" + (sel.has(m) ? " picked" : "");
        chip.textContent = m;
        chip.onclick = () => {
          if (sel.has(m)) sel.delete(m); else sel.add(m);
          chip.classList.toggle("picked", sel.has(m));
          raw.value = [...sel].join(",");
          count.textContent = `已选 ${sel.size}/${p.models.length}`;
        };
        modelsBox.appendChild(chip);
      }
      if (!shown) modelsBox.innerHTML = '<span class="dim">无匹配模型</span>';
      raw.value = [...sel].join(",");
      count.textContent = `已选 ${sel.size}/${p.models.length}`;
    };
    search.oninput = refreshModels;
    card._refresh = refreshModels;

    // 常用服务商下拉框
    const presetSel = card.querySelector(".prov-preset");
    presetSel.innerHTML = '<option value="">自定义 (手动填写 Base URL)</option>' +
      modelPresets.map((pr) => `<option value="${esc(pr.base_url)}">${esc(pr.name)} (${esc(pr.base_url)})</option>`).join("");
    presetSel.value = modelPresets.some((pr) => pr.base_url === p.base_url) ? p.base_url : "";
    presetSel.onchange = () => {
      if (!presetSel.value) return;
      card.querySelector(".prov-url").value = presetSel.value;
      fetchModelsFor(card, p, true).catch(() => {});
    };

    // Base URL 输入完成(失焦)自动拉取模型列表
    let autoRan = false;
    const urlInput = card.querySelector(".prov-url");
    urlInput.onchange = () => {
      if (!urlInput.value.trim()) return;
      fetchModelsFor(card, p, true).catch(() => {});
    };

    // 手动输入模型: 失焦应用
    const manual = card.querySelector(".prov-manual");
    manual.onchange = () => {
      const items = manual.value.split(",").map((s) => s.trim()).filter(Boolean);
      if (!items.length) return;
      for (const m of items) if (!p.models.includes(m)) p.models.push(m);
      p.picked = new Set(items);
      card.querySelector(".prov-manual-row").classList.add("hidden");
      refreshModels();
    };

    card.querySelector(".prov-fetch").onclick = async (e) => {
      const url = card.querySelector(".prov-url").value.trim();
      const key = card.querySelector(".prov-key1").value.trim();
      if (!url) { alert("请先填写 Base URL"); return; }
      e.target.disabled = true;
      e.target.textContent = "拉取中...";
      const ok = await fetchModelsFor(card, p, false);
      e.target.disabled = false;
      e.target.textContent = ok ? `✓ ${p.models.length} 个模型` : "↻ 重试拉取";
      setTimeout(() => { e.target.textContent = "↻ 从服务拉取模型"; }, 2000);
    };

    card.querySelector(".prov-del").onclick = () => {
      providersUI.splice(i, 1);
      renderProviders();
    };

    refreshModels();

    // 已有 base_url 时自动拉取一次 (保留用户已勾选模型, 失败自动进入手动输入模式)
    if (!autoRan && urlInput.value.trim()) {
      autoRan = true;
      fetchModelsFor(card, p, true).catch(() => {});
    }
  });
}

async function loadSettings() {
  const s = await api("/api/settings");
  categories = s.categories || [];
  modelPresets = s.model_presets || [];
  setupWfUploaded = !!s.workflow_uploaded;
  $("auto-out-dir").textContent = s.auto_out_dir || "未检测到 (无法自动定位输出目录)";
  $("custom-out-dir").value = (s.env && s.env["COMFYUI_OUTPUT_DIR"]) || "";
  setStatus($("dir-pick-status"), "");
  setStatus($("wf-status"), s.workflow_uploaded ? "已有默认工作流 (新建项目自动复制)" : "尚未上传默认工作流");
  providersUI = (s.providers || []).map((p) => ({
    base_url: p.base_url || "",
    keys: p.keys || [],
    models: p.models || [],
    picked: new Set(p.models || []),
  }));
  if (!providersUI.length) providersUI = [{ base_url: "", keys: [], models: [], picked: new Set() }];
  renderProviders();
}

$("btn-add-provider").onclick = () => {
  providersUI.push({ base_url: "", keys: [], models: [], picked: new Set() });
  renderProviders();
};

$("btn-pick-dir").onclick = () => {
  $("dir-picker").click();
};

$("dir-picker").onchange = () => {
  const files = $("dir-picker").files;
  if (!files || !files.length) return;
  const first = files[0];
  const rel = first.webkitRelativePath || "";
  const parts = rel.split("/");
  const folder = parts.length > 1 ? parts[0] : "";
  const input = $("custom-out-dir");
  if (folder) {
    input.value = folder;
    setStatus($("dir-pick-status"), `已选择: ${folder} — 补充完整路径 (如 D:/${folder}) 后保存`, "status-ok");
  } else {
    setStatus($("dir-pick-status"), "无法识别路径, 请手动输入", "status-err");
  }
  $("dir-picker").value = "";
};

$("btn-save-all").onclick = async () => {
  const env = {};
  const dir = $("custom-out-dir").value.trim();
  if (dir) env["COMFYUI_OUTPUT_DIR"] = dir;
  const providers = providersUI.map((p, i) => {
    const card = document.querySelectorAll("#providers .prov-card")[i];
    const url = card ? card.querySelector(".prov-url").value.trim() : p.base_url;
    const k1 = card ? card.querySelector(".prov-key1").value.trim() : (p.keys[0] || "");
    const k2 = card ? card.querySelector(".prov-key2").value.trim() : (p.keys[1] || "");
    const models = card ? (card.querySelector(".prov-models-raw").value || "")
      .split(",").map((s) => s.trim()).filter(Boolean) : p.models;
    return { base_url: url, keys: [k1, k2].filter(Boolean), models };
  });
  try {
    const r = await api("/api/settings", { method: "PUT", body: JSON.stringify({ env, providers }) });
    setStatus($("env-status"), r.synced_projects
      ? `已保存 ✓ 并同步到 ${r.synced_projects} 个项目 (重启 webui 生效)`
      : "已保存 ✓ (重启 webui 生效)", "status-ok");
  } catch (e) { setStatus($("env-status"), e.message, "status-err"); }
};

$("wf-file").onchange = async () => {
  const f = $("wf-file").files[0];
  if (!f) return;
  setStatus($("wf-status"), "上传中...");
  try {
    const fd = new FormData();
    fd.append("file", f);
    await api("/api/settings/workflow", { method: "POST", body: fd });
    setStatus($("wf-status"), "默认工作流已更新 (新建项目自动复制)", "status-ok");
  } catch (e) { setStatus($("wf-status"), e.message, "status-err"); }
  $("wf-file").value = "";
};

$("btn-reset-wf").onclick = async () => {
  try {
    await api("/api/settings/workflow", { method: "DELETE" });
    setStatus($("wf-status"), "默认工作流已移除", "status-ok");
  } catch (e) { setStatus($("wf-status"), e.message, "status-err"); }
};

// ---- 首次配置引导 --------------------------------------------------------
let setupStep = 1;
const SETUP_TOTAL = 3;
let setupModels = [];
let setupPicked = new Set();

function setupPrefill() {
  const p = providersUI[0] || {};
  $("setup-base-url").value = p.base_url || "https://api-inference.modelscope.cn/v1";
  $("setup-key1").value = (p.keys || [])[0] || "";
  $("setup-key2").value = (p.keys || [])[1] || "";
  $("setup-auto-dir").textContent = $("auto-out-dir").textContent || "未检测到";
  $("setup-out-dir").value = $("custom-out-dir").value || "";
  $("setup-wf-hint").textContent = setupWfUploaded
    ? "已有默认工作流 (新建项目自动复制), 可跳过或替换"
    : "尚未上传默认工作流, 建议在此上传 MinimaxH3 workflow";
  setupModels = [];
  setupPicked = new Set(p.models || []);
  $("setup-model-box").classList.add("hidden");
  renderSetupModels();
  setStatus($("setup-test-status"), "");
}

function renderSetupModels() {
  const list = $("setup-model-list");
  list.innerHTML = "";
  const all = [...setupModels];
  for (const m of setupPicked) if (!all.includes(m)) all.push(m);
  for (const m of all.slice(0, 80)) {
    const label = document.createElement("label");
    label.className = "setup-model-item";
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = setupPicked.has(m);
    cb.onchange = () => {
      if (cb.checked) setupPicked.add(m); else setupPicked.delete(m);
      setStatus($("setup-model-count"), "");
    };
    label.appendChild(cb);
    label.appendChild(document.createTextNode(m));
    list.appendChild(label);
  }
  $("setup-model-count").textContent = all.length > 80
    ? `已选 ${setupPicked.size} 个 (列表过长仅显示前 80, 可在全局设置中补充)`
    : `已选 ${setupPicked.size} 个`;
}

$("setup-pick-all").onclick = () => {
  for (const m of setupModels.slice(0, 80)) setupPicked.add(m);
  renderSetupModels();
};
$("setup-pick-none").onclick = () => {
  setupPicked.clear();
  renderSetupModels();
};

function setupGo(n) {
  setupStep = n;
  document.querySelectorAll(".setup-pane").forEach((p) =>
    p.classList.toggle("hidden", p.dataset.pane !== String(n)));
  document.querySelectorAll(".setup-dot").forEach((d) => {
    const s = parseInt(d.dataset.step, 10);
    d.classList.toggle("active", s === n);
    d.classList.toggle("done", s < n);
  });
  $("setup-prev").classList.toggle("hidden", n === 1);
  $("setup-next").classList.toggle("hidden", n === SETUP_TOTAL);
  $("setup-finish").classList.toggle("hidden", n !== SETUP_TOTAL);
  setStatus($("setup-hint"), "");
}

async function openSetupGuide() {
  try { await loadSettings(); } catch (e) { /* 设置面板数据加载失败也不阻塞引导 */ }
  setupPrefill();
  $("setup-guide").classList.remove("hidden");
  setupGo(1);
}

$("btn-reopen-setup").onclick = openSetupGuide;

$("setup-prev").onclick = () => { if (setupStep > 1) setupGo(setupStep - 1); };
$("setup-next").onclick = () => { if (setupStep < SETUP_TOTAL) setupGo(setupStep + 1); };

$("btn-setup-test").onclick = async () => {
  const base_url = $("setup-base-url").value.trim();
  const key = ($("setup-key1").value.trim() || $("setup-key2").value.trim());
  if (!base_url) { setStatus($("setup-test-status"), "请先填写 Base URL", "status-err"); return; }
  setStatus($("setup-test-status"), "测试连接中...");
  try {
    const r = await api("/api/settings/fetch-models", {
      method: "POST",
      body: JSON.stringify({ base_url, api_key: key }),
    });
    setupModels = r.models || [];
    setupPicked = new Set((providersUI[0] || {}).models || []);
    $("setup-model-box").classList.remove("hidden");
    renderSetupModels();
    setStatus($("setup-test-status"), `连接成功 ✓ 拉取到 ${setupModels.length} 个模型, 请勾选规划模型`, "status-ok");
  } catch (e) { setStatus($("setup-test-status"), e.message, "status-err"); }
};

$("setup-wf-file").onchange = async () => {
  const f = $("setup-wf-file").files[0];
  if (!f) return;
  $("setup-wf-file").value = "";
  setStatus($("setup-wf-status"), "上传中...");
  try {
    const fd = new FormData();
    fd.append("file", f);
    const r = await api("/api/settings/workflow", { method: "POST", body: fd });
    setStatus($("setup-wf-status"), `已上传 ✓ 同步到 ${r.synced_projects} 个项目`, "status-ok");
  } catch (e) { setStatus($("setup-wf-status"), e.message, "status-err"); }
};

$("setup-finish").onclick = async () => {
  const env = {};
  const dir = $("setup-out-dir").value.trim();
  if (dir) env["COMFYUI_OUTPUT_DIR"] = dir;
  const base_url = $("setup-base-url").value.trim();
  if (base_url) env["OPENAI_BASE_URL"] = base_url;
  const k1 = $("setup-key1").value.trim();
  const k2 = $("setup-key2").value.trim();
  if (k1) env["OPENAI_API_KEY"] = k1;
  if (k2) env["OPENAI_API_KEY2"] = k2;
  if ((k1 || k2) && !setupPicked.size) {
    setStatus($("setup-hint"), "请先在步骤 1 勾选至少 1 个规划模型 (测试连接后自动加载列表)", "status-err");
    setupGo(1);
    return;
  }
  if (setupPicked.size) env["REVIEW_MODELS"] = [...setupPicked].join(",");
  setStatus($("setup-hint"), "保存中...");
  try {
    if (Object.keys(env).length) {
      await api("/api/settings", { method: "PUT", body: JSON.stringify({ env }) });
    }
    await api("/api/settings/setup-done", { method: "POST", body: JSON.stringify({ done: true }) });
    $("setup-guide").classList.add("hidden");
    location.reload();
  } catch (e) { setStatus($("setup-hint"), e.message, "status-err"); }
};

// ---- 轮询 ----------------------------------------------------------------
setInterval(() => {
  const active = !document.getElementById("view-run").classList.contains("hidden");
  if (active && cur) pollStatus();
}, 4000);

// ---- 首次配置引导检测 ----------------------------------------------------
(async () => {
  try {
    const s = await api("/api/settings");
    setupWfUploaded = !!s.workflow_uploaded;
    if (!s.setup_done) {
      await openSetupGuide();
    }
  } catch (e) { /* 设置读取失败时静默, 不阻塞页面 */ }
})();

loadProjects().catch((e) => alert(e.message));
