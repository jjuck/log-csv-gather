// 로그 수집기 대시보드
// 상태는 서버 API에서 주기적으로 받아 state에 모으고, render*() 함수들이 화면을 다시 그린다.

const state = {
  role: document.body.dataset.role || "uploader",
  activeJobId: null,
  pollingMs: 2000,
  configurationPollingMs: 30000,
  collectionPollingMs: 60000,
  operationalRefreshInFlight: false,
  configurationRefreshInFlight: false,
  collectionRefreshInFlight: false,
  actionRequestInFlight: false,
  doctorVerificationRequired: document.body.dataset.setupRequired === "true",
  folderTarget: null,
  currentFolder: null,
  activeConfig: null,
  schedulerIntervalDirty: false,
  schedulerBusy: false,
  status: null,
  scheduler: null,
  collection: null,
  fieldStatus: null,
  job: null,
  lastFinishedJob: null,
  setupStep: 1,
};

const maxSchedulerIntervalHours = 23;

const ACTION_LABELS = {
  "upload-once": "업로드",
  "download-once": "다운로드",
  "upload-dry-run": "업로드 미리보기",
  "download-dry-run": "다운로드 미리보기",
  doctor: "연결 점검",
  auth: "Google 로그인",
};

const PROFILE_LABELS = {
  legacy_summary: "기존 성능검사기",
  current_mes_daily: "Current MES",
  ranc_daily: "RANC 자동 검사기",
};

const ROLE_LABELS = {
  uploader: "현장 PC · 업로드",
  downloader: "관리 PC · 다운로드",
};

// ---------- 공통 ----------

async function fetchJson(url, options = {}) {
  const { headers = {}, ...rest } = options;
  const response = await fetch(url, {
    ...rest,
    headers: { Accept: "application/json", ...headers },
  });
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = typeof payload.detail === "string" ? payload.detail : JSON.stringify(payload.detail || payload);
    throw new Error(detail || `HTTP ${response.status}`);
  }
  return payload;
}

function postJson(url, body) {
  return fetchJson(url, {
    method: "POST",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
}

function $(selector) {
  return document.querySelector(selector);
}

function setText(selector, value) {
  const target = $(selector);
  if (target) target.textContent = value;
}

function setValue(selector, value) {
  const target = $(selector);
  if (target && value !== null && value !== undefined) target.value = value;
}

function getInputValue(selector) {
  const target = $(selector);
  return target ? target.value.trim() : "";
}

function escapeHtml(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

let toastTimer = null;
function showToast(message, kind = "info") {
  const toast = $("[data-toast]");
  if (!toast) return;
  toast.textContent = message;
  toast.className = `toast show${kind === "error" ? " error" : ""}`;
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    toast.className = "toast";
  }, kind === "error" ? 6000 : 3500);
}

function parseTime(value) {
  if (!value) return null;
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? null : date;
}

function relativeTime(value) {
  const date = parseTime(value);
  if (!date) return "-";
  const diff = Math.round((Date.now() - date.getTime()) / 1000);
  if (diff < 45) return "방금 전";
  if (diff < 3600) return `${Math.round(diff / 60)}분 전`;
  if (diff < 86400) return `${Math.round(diff / 3600)}시간 전`;
  return `${Math.round(diff / 86400)}일 전`;
}

function clockTime(value) {
  const date = parseTime(value);
  if (!date) return "-";
  const today = new Date();
  const hm = date.toLocaleTimeString("ko-KR", { hour: "2-digit", minute: "2-digit", hour12: false });
  if (date.toDateString() === today.toDateString()) return `오늘 ${hm}`;
  const tomorrow = new Date(today.getTime() + 86400000);
  if (date.toDateString() === tomorrow.toDateString()) return `내일 ${hm}`;
  return `${date.getMonth() + 1}/${date.getDate()} ${hm}`;
}

function minutesText(minutes) {
  const hours = Math.floor(minutes / 60);
  const rest = minutes % 60;
  if (!hours) return `${rest}분`;
  return rest ? `${hours}시간 ${rest}분` : `${hours}시간`;
}

function sumValues(counts) {
  return Object.values(counts || {}).reduce((total, value) => total + Number(value || 0), 0);
}

// 작업 결과(payload)를 사람이 읽는 한 줄로 바꾼다.
function describeResult(action, result) {
  if (!result) return "";
  const payload = result.payload || {};
  if (result.status === "failed") {
    return `실패: ${result.error || result.message || "원인을 알 수 없습니다"}`;
  }
  if (action === "doctor") {
    if (payload.ok === true) return "설정과 Drive 연결이 정상입니다";
    if (payload.ok === false) return `문제 발견: ${payload.error || result.message || ""}`;
  }
  if (action === "auth") return "로그인되어 있습니다";
  if ("processed_count" in payload || "success_count" in payload) {
    const parts = [];
    const verb = action.startsWith("download") ? "받음" : "올림";
    const dry = action.endsWith("dry-run");
    if (dry) {
      parts.push(`처리할 파일 ${payload.processed_count || 0}개`);
    } else {
      parts.push(`${verb} ${payload.success_count || 0}`);
    }
    if (payload.skipped_count) parts.push(`변경 없음 ${payload.skipped_count}`);
    if (payload.unstable_deferred_count) parts.push(`기록 중이라 대기 ${payload.unstable_deferred_count}`);
    if (payload.conflict_count) parts.push(`보류 ${payload.conflict_count}`);
    if (payload.failed_count) parts.push(`실패 ${payload.failed_count}`);
    if (payload.invalid_name_count) parts.push(`이름 규칙 밖 ${payload.invalid_name_count}`);
    return parts.join(" · ");
  }
  return result.message || "";
}

// ---------- 작업 실행 ----------

async function startAction(action) {
  if (state.actionRequestInFlight || state.activeJobId) return;
  if (state.doctorVerificationRequired && ["upload-once", "download-once"].includes(action)) {
    const ok = window.confirm("설정을 바꾼 뒤 아직 연결 점검을 하지 않았습니다. 그래도 실행할까요?");
    if (!ok) return;
  }
  state.actionRequestInFlight = true;
  state.job = { action, status: "queued", latest_progress: null };
  setButtonsDisabled(true);
  renderJob();
  renderHero();
  try {
    const payload = await fetchJson(`/api/actions/${action}`, { method: "POST" });
    state.activeJobId = payload.job_id;
  } catch (error) {
    state.job = null;
    showToast(`${ACTION_LABELS[action] || action} 실행 실패: ${error.message}`, "error");
  } finally {
    state.actionRequestInFlight = false;
    if (!state.activeJobId) setButtonsDisabled(false);
    renderJob();
    renderHero();
  }
}

async function refreshJob() {
  let job = null;
  if (state.activeJobId) {
    job = await fetchJson(`/api/jobs/${state.activeJobId}`);
  } else {
    const payload = await fetchJson("/api/jobs/active");
    job = payload.job || null;
    if (!job) {
      if (!state.actionRequestInFlight) state.job = null;
      setButtonsDisabled(state.actionRequestInFlight);
      return;
    }
    state.activeJobId = job.id;
  }
  const finished = ["succeeded", "failed"].includes(job.status);
  setButtonsDisabled(state.actionRequestInFlight || !finished);
  if (finished) {
    state.activeJobId = null;
    state.job = null;
    if (job.action === "doctor" && job.status === "succeeded" && job.result?.ok === true) {
      state.doctorVerificationRequired = false;
    }
    announceFinishedJob(job);
  } else {
    state.job = job;
  }
}

function announceFinishedJob(job) {
  const label = ACTION_LABELS[job.action] || job.action;
  const result = { status: job.status, payload: job.result || {}, error: job.error, message: job.error };
  const text = describeResult(job.action, result);
  const failed = job.status === "failed" || job.result?.ok === false;
  showToast(`${label} ${failed ? "실패" : "완료"}${text ? ` — ${text}` : ""}`, failed ? "error" : "info");
  refreshStatus().then(renderAll).catch(() => undefined);
  if (["upload-once", "download-once"].includes(job.action)) {
    refreshCollection().catch(() => undefined);
  }
  if (job.action === "download-once") refreshFieldStatus().catch(() => undefined);
}

function setButtonsDisabled(disabled) {
  document.querySelectorAll("[data-action]").forEach((button) => {
    button.disabled = disabled;
  });
}

// ---------- 데이터 새로고침 ----------

async function refreshFeed() {
  const payload = await fetchJson("/api/feed?limit=40");
  const target = $("[data-feed]");
  if (!target) return;
  const events = payload.events || [];
  target.textContent = events.length
    ? events.map((event) => `${(event.at || "").replace("T", " ").slice(5, 19)}  ${ACTION_LABELS[event.action] || event.action || ""}  ${event.message || ""}`).join("\n")
    : "아직 기록이 없습니다.";
}

async function refreshStatus() {
  state.status = await fetchJson("/api/status?details=true");
}

async function refreshScheduler() {
  state.scheduler = await fetchJson("/api/scheduler");
}

async function refreshActiveConfig() {
  renderActiveConfig(await fetchJson("/api/config/active"));
}

async function refreshLogTail() {
  if (!isAdminTabOpen()) return;
  const payload = await fetchJson("/api/logs/tail?lines=120");
  const target = $("[data-log-tail]");
  if (!target) return;
  const lines = payload.lines || [];
  target.textContent = lines.length ? lines.join("\n") : "아직 로그가 없습니다.";
}

async function refreshCollection() {
  if (state.collectionRefreshInFlight) return;
  state.collectionRefreshInFlight = true;
  try {
    const days = Number(getInputValue("[data-collection-days]") || 14);
    state.collection = await fetchJson(`/api/collection?days=${days}`);
    renderCollection();
    renderHero();
  } catch (error) {
    const target = $("[data-collection]");
    if (target) target.innerHTML = `<div class="empty">수집 현황을 불러오지 못했습니다: ${escapeHtml(error.message)}</div>`;
  } finally {
    state.collectionRefreshInFlight = false;
  }
}

async function refreshFieldStatus() {
  if (state.role !== "downloader" || !$("[data-field-status]")) return;
  try {
    state.fieldStatus = await fetchJson("/api/field-status");
    renderFieldStatus();
  } catch (error) {
    $("[data-field-status]").innerHTML = `<div class="empty">현장 PC 상태를 불러오지 못했습니다: ${escapeHtml(error.message)}</div>`;
  }
}

const FIELD_STATE = {
  ok: { tone: "ok", label: "정상" },
  late: { tone: "warn", label: "늦음" },
  error: { tone: "error", label: "실패 있음" },
  stopped: { tone: "error", label: "멈춤" },
};

function renderFieldStatus() {
  const target = $("[data-field-status]");
  if (!target) return;
  const rows = state.fieldStatus?.uploaders || [];
  if (!rows.length) {
    target.innerHTML = `<div class="empty">아직 현장 PC 상태가 없습니다. [지금 받아오기]를 하면 함께 가져옵니다.</div>`;
    return;
  }
  target.innerHTML = rows
    .map((row) => {
      const info = FIELD_STATE[row.state] || FIELD_STATE.ok;
      const kind = [PROFILE_LABELS[row.source_profile], row.pc_id !== row.machine_id ? `PC ${row.pc_id}` : ""].filter(Boolean).join(" · ");
      let detail = `${Math.round(row.interval_minutes / 60) || 1}시간마다 실행`;
      if (row.state === "stopped") detail = "하루 넘게 실행 기록이 없습니다. PC 전원과 자동 실행을 확인해 주세요.";
      else if (row.state === "late") detail = "예정보다 늦어지고 있습니다.";
      else if (row.state === "error") detail = `실패 ${row.failed_count}건${row.conflict_count ? ` · 충돌 ${row.conflict_count}건` : ""}${row.last_error ? ` · ${row.last_error}` : ""}`;
      return `<div class="field-row-item">
        <div><strong>${escapeHtml(row.machine_id)}</strong><small>${escapeHtml(kind || "-")}</small></div>
        <div class="field-when"><span>${escapeHtml(relativeTime(row.last_run_at))}</span><small>${escapeHtml(clockTime(row.last_run_at))}</small></div>
        <div class="field-detail" title="${escapeHtml(detail)}">${escapeHtml(detail)}</div>
        <span class="badge ${info.tone}">${info.label}</span>
      </div>`;
    })
    .join("");
  const hint = $("[data-field-status-hint]");
  if (hint && state.fieldStatus.synced_at) hint.textContent = `현장 PC가 마지막으로 업로드를 실행한 시각 · ${relativeTime(state.fieldStatus.synced_at)} 받아오기 때 갱신`;
}

async function refreshOperational() {
  if (state.operationalRefreshInFlight) return;
  state.operationalRefreshInFlight = true;
  try {
    await settleRefreshes([refreshJob(), refreshFeed(), refreshStatus(), refreshLogTail()]);
  } catch (error) {
    console.warn("refresh failed", error);
  } finally {
    state.operationalRefreshInFlight = false;
    renderAll();
  }
}

async function refreshConfiguration() {
  if (state.configurationRefreshInFlight) return;
  state.configurationRefreshInFlight = true;
  try {
    await settleRefreshes([refreshScheduler(), refreshActiveConfig()]);
  } catch (error) {
    console.warn("configuration refresh failed", error);
  } finally {
    state.configurationRefreshInFlight = false;
    renderAll();
  }
}

async function refreshAll() {
  await Promise.all([refreshOperational(), refreshConfiguration(), refreshCollection(), refreshFieldStatus()]);
}

async function settleRefreshes(promises) {
  const results = await Promise.allSettled(promises);
  const failure = results.find((result) => result.status === "rejected");
  if (failure) throw failure.reason;
}

// ---------- 화면 그리기 ----------

function renderAll() {
  renderHero();
  renderJob();
  renderTiles();
  renderIssues();
  renderHistory();
  renderActionStatuses();
  renderScheduler();
}

function mainAction() {
  return state.role === "uploader" ? "upload-once" : "download-once";
}

function issueRows() {
  const status = state.status || {};
  return [
    ...(status.upload_conflicts || []).map((row) => ({ ...row, kind: "upload-conflict" })),
    ...(status.download_conflicts || []).map((row) => ({ ...row, kind: "download-conflict" })),
    ...(status.excel_notices || []).map((row) => ({ ...row, kind: "excel-saved" })),
    ...(status.upload_failed || []).map((row) => ({ ...row, kind: "upload-failed" })),
    ...(status.download_failed || []).map((row) => ({ ...row, kind: "download-failed" })),
  ];
}

function collectionGapDays() {
  const entries = state.collection?.entries || [];
  return entries.filter((entry) => (entry.gaps || []).length).length;
}

// 맨 위 상태 카드: 가장 중요한 문제 하나만 고른다.
function computeHero() {
  const config = state.activeConfig;
  const scheduler = state.scheduler;
  const lastRun = state.status?.actions?.[mainAction()];
  const issues = issueRows();
  const verb = state.role === "uploader" ? "업로드" : "다운로드";

  if (state.job) {
    return { tone: "busy", title: `${ACTION_LABELS[state.job.action] || "작업"} 중입니다`, detail: "끝날 때까지 이 창을 닫지 않아도 됩니다. 백그라운드에서 계속 진행됩니다." };
  }
  if (document.body.dataset.firstSetup === "true" || config?.setup_required) {
    return { tone: "setup", title: "초기설정이 필요합니다", detail: "오른쪽 위 [설정]에서 이 PC의 역할과 폴더를 지정해 주세요.", setup: true };
  }
  if (lastRun && (lastRun.status === "failed" || lastRun.tone === "red")) {
    return { tone: "error", title: `마지막 ${verb}가 실패했습니다`, detail: describeResult(mainAction(), lastRun) };
  }
  if (issues.length) {
    return { tone: "warn", title: `확인이 필요한 파일이 ${issues.length}개 있습니다`, detail: "아래 '확인이 필요한 항목'을 봐 주세요. 나머지 파일은 정상적으로 처리되고 있습니다." };
  }
  if (scheduler && scheduler.supported && !(scheduler.registered && scheduler.enabled)) {
    return { tone: "warn", title: "자동 실행이 꺼져 있습니다", detail: `켜 두면 정해진 간격마다 자동으로 ${verb}합니다. 아래 '자동 실행' 스위치를 켜 주세요.` };
  }
  if (state.doctorVerificationRequired) {
    return { tone: "warn", title: "연결 점검이 필요합니다", detail: "설정을 바꾼 뒤 아직 점검하지 않았습니다. [관리자] 탭에서 연결 점검을 실행해 주세요." };
  }
  if (scheduler?.registered && lastRun?.ended_at) {
    const intervalMinutes = Number(scheduler.interval_minutes || scheduler.configured_interval_minutes || 60);
    const ageMinutes = (Date.now() - parseTime(lastRun.ended_at).getTime()) / 60000;
    if (ageMinutes > intervalMinutes * 3 + 30) {
      return { tone: "warn", title: "한동안 실행되지 않았습니다", detail: `마지막 ${verb}가 ${relativeTime(lastRun.ended_at)}입니다. PC가 꺼져 있었거나 예약 작업이 멈췄을 수 있습니다.` };
    }
  }
  const gapDays = collectionGapDays();
  if (!lastRun) {
    return { tone: "ok", title: "준비되었습니다", detail: `아직 ${verb} 기록이 없습니다. [지금 ${state.role === "uploader" ? "업로드" : "받아오기"}]로 바로 시작할 수 있습니다.` };
  }
  const gapNote = gapDays ? ` 단, 최근 기록 중 ${gapDays}건에 2시간 이상 공백이 있습니다.` : "";
  return { tone: "ok", title: "정상 작동 중입니다", detail: `마지막 ${verb}: ${relativeTime(lastRun.ended_at)} · ${describeResult(mainAction(), lastRun)}.${gapNote}` };
}

function renderHero() {
  const hero = $("[data-hero]");
  if (!hero) return;
  const view = computeHero();
  hero.dataset.tone = view.tone;
  setText("[data-hero-title]", view.title);
  setText("[data-hero-detail]", view.detail || "");
  const button = hero.querySelector("[data-action]");
  if (button) {
    button.textContent = view.setup ? "초기설정 시작" : state.role === "uploader" ? "지금 업로드" : "지금 받아오기";
    button.dataset.heroSetup = view.setup ? "true" : "false";
  }
}

function renderJob() {
  const box = $("[data-job]");
  if (!box) return;
  const job = state.job;
  box.classList.toggle("hidden", !job);
  if (!job) return;
  const progress = job.latest_progress || (job.progress && job.progress.length ? job.progress[job.progress.length - 1] : null);
  const current = Number(progress?.current) || 0;
  const total = Number(progress?.total) || 0;
  const percent = total > 0 ? Math.max(2, Math.min(100, Math.round((current / total) * 100))) : 2;
  const bar = $("[data-job-progress-bar]");
  if (bar) bar.style.width = `${percent}%`;
  setText("[data-job-summary]", job.status === "queued" ? "시작하는 중…" : `${ACTION_LABELS[job.action] || job.action} 진행 중`);
  setText("[data-job-progress-text]", total > 0 ? `${current} / ${total}` : "");
  const counts = [];
  if (progress?.success) counts.push(`완료 ${progress.success}`);
  if (progress?.skipped) counts.push(`변경 없음 ${progress.skipped}`);
  if (progress?.conflict) counts.push(`보류 ${progress.conflict}`);
  if (progress?.failed) counts.push(`실패 ${progress.failed}`);
  setText("[data-job-counts]", counts.join(" · ") || "파일 목록을 확인하고 있습니다");
}

function renderTiles() {
  const status = state.status;
  const lastRun = status?.actions?.[mainAction()];
  const lastRunEl = $("[data-last-run]");
  if (lastRunEl) {
    lastRunEl.textContent = lastRun ? relativeTime(lastRun.ended_at) : "-";
    lastRunEl.className = `tile-value${lastRun ? (lastRun.tone === "red" || lastRun.status === "failed" ? " error" : lastRun.tone === "green" ? "" : " warn") : ""}`;
  }
  const source = lastRun?.payload?.source === "scheduler" ? "자동" : lastRun ? "직접" : "";
  setText("[data-last-run-detail]", lastRun ? `${source} · ${describeResult(mainAction(), lastRun)}` : "아직 실행 기록이 없습니다");

  const counts = state.role === "uploader" ? status?.uploads : status?.downloads;
  const doneKey = state.role === "uploader" ? "uploaded" : "downloaded";
  setText("[data-done-count]", status ? `${Number(counts?.[doneKey] || 0).toLocaleString("ko-KR")}개` : "-");

  const issues = issueRows();
  const issueEl = $("[data-issue-count]");
  if (issueEl) {
    issueEl.textContent = status ? `${issues.length}건` : "-";
    issueEl.className = `tile-value${issues.length ? " warn" : status ? " ok" : ""}`;
  }
  setText("[data-issue-sub]", issues.length ? "아래 목록에서 확인" : "문제 없음");
}

function describeIssue(row) {
  const name = (row.drive_path || row.local_path || row.source_path || "").split(/[\\/]/).pop();
  const where = [row.machine_id, row.log_type, row.target_date_yymmdd && formatYymmdd(row.target_date_yymmdd)].filter(Boolean).join(" · ");
  const error = row.last_error || "";
  if (row.kind === "upload-conflict") {
    return { level: "warn", title: `${name} 업로드 보류`, text: `Drive에 같은 이름인데 내용이 다른 파일이 있어 덮어쓰지 않았습니다. (${where})` };
  }
  if (row.kind === "excel-saved") {
    return {
      level: "warn",
      title: `${name} 엑셀로 저장된 흔적`,
      text: `이 로그를 엑셀로 열고 저장해 앞쪽 ${row.excel_rows}행의 시각(초)과 중국어 항목명이 바뀌었습니다. 업로드는 계속되며, 관리 PC가 합칠 때 원래 행을 우선합니다. 확인했으면 [확인함]을 눌러 주세요. (${where})`,
      ack: true,
    };
  }
  if (row.kind === "download-conflict") {
    return { level: "warn", title: `${name} 다운로드 보류`, text: `이 PC에 있는 파일이 Drive 파일과 달라 덮어쓰지 않았습니다. 로컬 파일을 직접 고친 적이 있는지 확인해 주세요. (${where})` };
  }
  return {
    level: "error",
    title: `${name} ${row.kind === "upload-failed" ? "업로드" : "다운로드"} 실패`,
    text: `다음 실행 때 다시 시도합니다. 계속 실패하면 네트워크와 Google 로그인을 확인해 주세요. (${where}${error ? ` · ${error}` : ""})`,
  };
}

function renderIssues() {
  const card = $("[data-issues-card]");
  const list = $("[data-issue-list]");
  if (!card || !list) return;
  const rows = issueRows();
  card.hidden = rows.length === 0;
  list.innerHTML = rows.map((row) => {
    const issue = describeIssue(row);
    const path = row.local_path || row.source_path || row.drive_path || "";
    const ack = issue.ack ? `<button type="button" class="btn sm issue-ack" data-excel-ack="${escapeHtml(row.source_path)}">확인함</button>` : "";
    return `<li class="issue ${issue.level}"><span class="issue-dot"></span><span class="issue-title">${escapeHtml(issue.title)}</span><span class="issue-text">${escapeHtml(issue.text)}</span><span class="issue-path">${escapeHtml(path)}</span>${ack}</li>`;
  }).join("");
  if (!list.dataset.ackBound) {
    // 목록은 새로고침마다 다시 그려지므로, 버튼마다가 아니라 목록에 한 번만 연결한다.
    list.dataset.ackBound = "true";
    list.addEventListener("click", (event) => {
      const button = event.target.closest("[data-excel-ack]");
      if (button && !button.disabled) acknowledgeExcelNotice(button);
    });
  }
}

async function acknowledgeExcelNotice(button) {
  button.disabled = true;
  try {
    await postJson("/api/excel-notices/ack", { source_path: button.dataset.excelAck });
    await refreshOperational();
  } catch (error) {
    button.disabled = false;
    alert(`확인 처리에 실패했습니다: ${error.message}`);
  }
}

function renderHistory() {
  const target = $("[data-history]");
  if (!target || !state.status) return;
  const actions = Object.values(state.status.actions || {})
    .filter((result) => result.ended_at)
    .sort((a, b) => String(b.ended_at).localeCompare(String(a.ended_at)));
  if (!actions.length) {
    target.innerHTML = '<li><span></span><span class="muted">아직 실행 기록이 없습니다.</span></li>';
    return;
  }
  target.innerHTML = actions.map((result) => {
    const label = ACTION_LABELS[result.action] || result.action;
    const source = result.payload?.source === "scheduler" ? " (자동)" : "";
    const tone = result.status === "failed" ? "red" : result.tone || "gray";
    return `<li><span class="dot ${escapeHtml(tone)}"></span><span class="what">${escapeHtml(label + source)}</span><span class="detail" title="${escapeHtml(result.message || "")}">${escapeHtml(describeResult(result.action, result))}</span><time title="${escapeHtml(result.ended_at)}">${escapeHtml(clockTime(result.ended_at))}</time></li>`;
  }).join("");
}

function renderActionStatuses() {
  const actions = state.status?.actions || {};
  document.querySelectorAll("[data-action-status]").forEach((dot) => {
    const action = dot.dataset.actionStatus;
    const result = actions[action];
    const tone = state.job?.action === action ? "blue" : result ? (result.status === "failed" ? "red" : result.tone) : "gray";
    dot.className = `action-dot ${tone || "gray"}`;
    const message = document.querySelector(`[data-action-message="${action}"]`);
    if (message && result) {
      message.textContent = `${clockTime(result.ended_at)} · ${describeResult(action, result)}`;
      message.title = result.message || "";
    }
  });
}

function renderScheduler() {
  const payload = state.scheduler;
  if (!payload) return;
  const registered = Boolean(payload.registered);
  const enabled = registered && Boolean(payload.enabled ?? payload.configured_enabled);
  const toggle = $("[data-auto-toggle]");
  if (toggle && !state.schedulerBusy) {
    toggle.checked = enabled;
    toggle.disabled = !payload.supported;
  }
  setText("[data-auto-label]", payload.supported ? (enabled ? "켜짐" : "꺼짐") : "사용 불가");

  const intervalInput = $("[data-scheduler-interval]");
  if (intervalInput && payload.configured_interval_minutes && !isSchedulerIntervalFocused() && !isSchedulerIntervalDirty()) {
    const hours = schedulerMinutesToHours(payload.configured_interval_minutes);
    if (![...intervalInput.options].some((option) => Number(option.value) === hours)) {
      intervalInput.add(new Option(`${hours}시간마다`, String(hours)));
    }
    intervalInput.value = String(hours);
  }

  let next = "꺼져 있으면 직접 눌러야 처리됩니다";
  if (!payload.supported) next = payload.error || "이 PC에서는 작업 스케줄러를 쓸 수 없습니다";
  else if (enabled && payload.next_run_time) next = `다음 실행 ${clockTime(payload.next_run_time)}`;
  else if (enabled) next = "예약됨";
  setText("[data-next-run]", next);

  setText("[data-scheduler-state]", !payload.supported ? "사용 불가" : enabled ? "켜짐" : registered ? "등록됨 · 꺼짐" : "미등록");
  setText("[data-scheduler-registered]", registered ? `등록됨 (${schedulerMinutesToHours(payload.interval_minutes || payload.configured_interval_minutes)}시간 간격)` : "등록 안 됨");
  const lastResult = payload.last_run_time
    ? `${clockTime(payload.last_run_time)} · ${String(payload.last_task_result) === "0" ? "정상 종료" : `종료 코드 ${payload.last_task_result}`}`
    : "-";
  setText("[data-scheduler-last-result]", lastResult);
  setText("[data-scheduler-task-name]", payload.task_name || "-");
  setText("[data-scheduler-command]", payload.command || "-");
}

function formatYymmdd(value) {
  if (!/^\d{6}$/.test(value || "")) return value || "";
  return `20${value.slice(0, 2)}-${value.slice(2, 4)}-${value.slice(4, 6)}`;
}

function dateLabel(value) {
  const iso = formatYymmdd(value);
  const date = new Date(`${iso}T00:00:00`);
  if (Number.isNaN(date.getTime())) return { main: value, sub: "" };
  const weekday = ["일", "월", "화", "수", "목", "금", "토"][date.getDay()];
  const today = new Date();
  const isToday = date.toDateString() === today.toDateString();
  const yesterday = new Date(today.getTime() - 86400000);
  const sub = isToday ? `오늘 (${weekday})` : date.toDateString() === yesterday.toDateString() ? `어제 (${weekday})` : `${weekday}요일`;
  return { main: `${date.getMonth() + 1}월 ${date.getDate()}일`, sub, isToday };
}

function renderCollection() {
  const target = $("[data-collection]");
  if (!target) return;
  const entries = state.collection?.entries || [];
  if (!entries.length) {
    target.innerHTML = `<div class="empty">${state.role === "uploader" ? "로그 폴더에서 검사 로그를 찾지 못했습니다. [설정]의 로그 폴더를 확인해 주세요." : "아직 받은 로그가 없습니다. [지금 받아오기]를 눌러 보세요."}</div>`;
    return;
  }
  const scale = `<div class="coverage-scale"><span>날짜</span><span>설비 · 종류</span><span style="text-align:right">검사 수</span><span class="scale-ticks"><span>0시</span><span>6시</span><span>12시</span><span>18시</span><span>24시</span></span><span>상태</span></div>`;
  let previousDate = null;
  const rows = entries.map((entry) => {
    const label = dateLabel(entry.date);
    const firstOfDay = entry.date !== previousDate;
    previousDate = entry.date;
    const segments = (entry.segments || []).map(([start, end]) => {
      const left = (start / 1440) * 100;
      const width = Math.max(((end - start) / 1440) * 100, 0.25);
      return `<span class="seg" style="left:${left}%;width:${width}%" title="${minuteLabel(start)} ~ ${minuteLabel(end)}"></span>`;
    }).join("");
    const gaps = (entry.gaps || []).map(([start, end]) => {
      const left = (start / 1440) * 100;
      const width = ((end - start) / 1440) * 100;
      return `<span class="gap" style="left:${left}%;width:${width}%" title="${minuteLabel(start)} ~ ${minuteLabel(end)} 기록 없음 (${minutesText(end - start)})"></span>`;
    }).join("");
    let now = "";
    if (label.isToday) {
      const current = new Date();
      now = `<span class="now" style="left:${((current.getHours() * 60 + current.getMinutes()) / 1440) * 100}%" title="지금"></span>`;
    }
    const badges = [];
    if (!entry.rows) badges.push('<span class="badge">검사 기록 없음</span>');
    else if (entry.pending_parts) badges.push(`<span class="badge info">업로드 대기 ${entry.pending_parts}</span>`);
    if ((entry.gaps || []).length) {
      const longest = Math.max(...entry.gaps.map(([start, end]) => end - start));
      badges.push(`<span class="badge warn" title="${escapeHtml(entry.gaps.map(([s, e]) => `${minuteLabel(s)}~${minuteLabel(e)}`).join(", "))}">공백 ${minutesText(longest)}</span>`);
    }
    if (entry.rows && !badges.length) badges.push(`<span class="badge ok">${state.role === "uploader" ? "업로드 완료" : "정상"}</span>`);
    const note = entry.parts > 1 ? `<small>${state.role === "uploader" ? `나눠진 폴더 ${entry.parts}개` : `조각 ${entry.parts}개 합침`}</small>` : "";
    const range = entry.first_time ? `${entry.first_time} ~ ${entry.last_time}` : "-";
    return `<div class="coverage-row${firstOfDay ? " first-of-day" : ""}">
      <div class="coverage-date">${firstOfDay ? `${escapeHtml(label.main)}<small>${escapeHtml(label.sub)}</small>` : ""}</div>
      <div class="coverage-name"><strong title="${escapeHtml(entry.machine)}">${escapeHtml(entry.machine)}</strong><small>${escapeHtml(entry.log_type)} · ${escapeHtml(range)}</small></div>
      <div class="coverage-count">${Number(entry.rows || 0).toLocaleString("ko-KR")}<small>${entry.parts > 1 ? "합계" : "건"}</small></div>
      <div class="timeline" role="img" aria-label="${escapeHtml(`${label.main} 검사 시간대 ${range}`)}">${gaps}${segments}${now}</div>
      <div class="coverage-status">${badges.join("")}${note}</div>
    </div>`;
  }).join("");
  target.innerHTML = scale + rows;
}

function minuteLabel(minute) {
  const hours = String(Math.floor(minute / 60)).padStart(2, "0");
  const minutes = String(minute % 60).padStart(2, "0");
  return `${hours}:${minutes}`;
}

// ---------- 자동 실행 ----------

function schedulerMinutesToHours(minutes) {
  const value = Number(minutes);
  if (!Number.isFinite(value) || value <= 0) return 1;
  return Math.max(1, Math.min(maxSchedulerIntervalHours, Math.ceil(value / 60)));
}

function schedulerHoursToMinutes(hours) {
  return Number(hours) * 60;
}

function isSchedulerIntervalFocused() {
  const intervalInput = $("[data-scheduler-interval]");
  return Boolean(intervalInput && document.activeElement === intervalInput);
}

function isSchedulerIntervalDirty() {
  return state.schedulerIntervalDirty;
}

async function registerScheduler() {
  if (state.doctorVerificationRequired) {
    const ok = window.confirm("설정을 바꾼 뒤 아직 연결 점검을 하지 않았습니다. 그래도 자동 실행을 켤까요?");
    if (!ok) return false;
  }
  const intervalHours = Number(getInputValue("[data-scheduler-interval]") || 1);
  if (!Number.isInteger(intervalHours) || intervalHours < 1 || intervalHours > maxSchedulerIntervalHours) {
    showToast(`자동 실행 간격은 1시간부터 ${maxSchedulerIntervalHours}시간까지 정할 수 있습니다.`, "error");
    return false;
  }
  return runSchedulerRequest("/api/scheduler/register", {
    interval_minutes: schedulerHoursToMinutes(intervalHours),
    enabled: true,
  }, `자동 실행을 켰습니다 (${intervalHours}시간마다)`);
}

async function runSchedulerRequest(url, body, successMessage) {
  state.schedulerBusy = true;
  setSchedulerControlsDisabled(true);
  try {
    state.scheduler = await postJson(url, body);
    if (url === "/api/scheduler/register") state.schedulerIntervalDirty = false;
    showToast(successMessage);
    return true;
  } catch (error) {
    showToast(`자동 실행 설정 실패: ${error.message}`, "error");
    return false;
  } finally {
    state.schedulerBusy = false;
    setSchedulerControlsDisabled(false);
    renderScheduler();
    renderHero();
  }
}

function setSchedulerControlsDisabled(disabled) {
  document.querySelectorAll("[data-auto-toggle], [data-scheduler-interval], [data-scheduler-register], [data-scheduler-unregister]").forEach((element) => {
    element.disabled = disabled;
  });
}

async function onAutoToggle(event) {
  const wantOn = event.target.checked;
  if (wantOn) {
    const ok = await registerScheduler();
    if (!ok) event.target.checked = false;
    return;
  }
  if (!state.scheduler?.registered) return;
  await runSchedulerRequest("/api/scheduler/disable", null, "자동 실행을 껐습니다");
}

async function onIntervalChange() {
  state.schedulerIntervalDirty = true;
  const toggle = $("[data-auto-toggle]");
  if (toggle?.checked) {
    await registerScheduler();
  }
}

async function unregisterScheduler() {
  if (!window.confirm("자동 실행 예약을 Windows 작업 스케줄러에서 삭제할까요?")) return;
  await runSchedulerRequest("/api/scheduler/unregister", null, "자동 실행 예약을 삭제했습니다");
}

// ---------- 설정 정보 ----------

function renderActiveConfig(payload) {
  if (!payload) return;
  state.activeConfig = payload;
  state.doctorVerificationRequired = Boolean(payload.doctor_verification_required ?? payload.setup_required);
  if (!payload.setup_required) document.body.dataset.firstSetup = "false";
  setText("[data-current-role]", ROLE_LABELS[payload.role] || payload.role || "-");
  setText("[data-active-role]", payload.role === "uploader" ? "현장 PC 업로드" : "관리 PC 다운로드");
  setText("[data-context-pc-id]", payload.pc_id || "-");
  // 현장 PC는 검사기 이름이 곧 이 PC의 이름이다.
  setText("[data-display-name]", (payload.role === "uploader" ? payload.machine_id : payload.pc_id) || payload.pc_id || "-");
  setText("[data-config-path]", payload.config_path || "-");
  setText("[data-drive-root]", payload.drive_root_folder_id || "-");
  setText("[data-source-profile]", PROFILE_LABELS[payload.source_profile] || payload.source_profile || "-");
  setText("[data-source-root]", payload.source_root || "-");
  setText("[data-download-root]", payload.download_root || "-");
  setText("[data-group-name]", payload.group_name || "-");
  setText("[data-machine-id]", payload.machine_id || "-");
  if (!isSetupModalOpen()) fillSetupForm(payload);
  if (payload.role && payload.role !== state.role) {
    // 다른 창에서 역할이 바뀌었으면 화면 구성이 달라지므로 새로 불러온다.
    window.setTimeout(() => window.location.reload(), 500);
  }
}

async function resetActiveConfig() {
  if (!window.confirm("설정을 초기화할까요?\n자동 실행 예약도 해제되고, 다음에 run.bat을 실행할 때 역할을 다시 고릅니다.")) return;
  try {
    const payload = await fetchJson("/api/config/active/reset", { method: "POST" });
    showToast(`설정을 초기화했습니다.${payload.scheduler_unregistered ? " 자동 실행 예약도 해제했습니다." : ""}`);
    await refreshConfiguration();
  } catch (error) {
    showToast(`설정 초기화 실패: ${error.message}`, "error");
  }
}

async function resetLocalState() {
  if (!window.confirm("처리 기록(state.sqlite)을 초기화할까요?\n기존 기록은 백업해 두며, 설정·로그인 정보·원본 로그·Drive 파일은 그대로입니다.\n다음 실행 때 모든 파일을 다시 비교하므로 시간이 조금 더 걸립니다.")) return;
  try {
    const payload = await fetchJson("/api/state/reset", { method: "POST" });
    showToast(`처리 기록을 초기화했습니다.${payload.backup_path ? ` 백업: ${payload.backup_path}` : ""}`);
    await refreshOperational();
  } catch (error) {
    showToast(`처리 기록 초기화 실패: ${error.message}`, "error");
  }
}

// ---------- 초기설정 마법사 ----------

function fillSetupForm(payload) {
  document.querySelectorAll("[data-setup-role]").forEach((radio) => {
    radio.checked = radio.value === (payload.role || "uploader");
  });
  setValue("[data-setup-pc-id]", payload.pc_id || "");
  setValue("[data-setup-drive-root]", payload.drive_root_folder_id || "");
  setValue("[data-setup-source-profile]", payload.source_profile || "legacy_summary");
  setValue("[data-setup-machine-id]", payload.machine_id || "성능검사기_1");
  setValue("[data-setup-source-root]", payload.source_root || "E:\\");
  setValue("[data-setup-download-root]", payload.download_root || "../runtime/downloads");
  updateSetupRoleFields();
}

function isSetupModalOpen() {
  const modal = $("[data-setup-modal]");
  return modal ? !modal.classList.contains("hidden") : false;
}

function openSetupModal() {
  const modal = $("[data-setup-modal]");
  if (!modal) return;
  if (state.activeConfig) fillSetupForm(state.activeConfig);
  modal.classList.remove("hidden");
  setSetupMessage("");
  showSetupStep(1);
}

function closeSetupModal() {
  const modal = $("[data-setup-modal]");
  if (modal) modal.classList.add("hidden");
  closeFolderBrowser();
}

function showSetupStep(step) {
  state.setupStep = step;
  document.querySelectorAll("[data-step]").forEach((panel) => {
    panel.classList.toggle("hidden", panel.dataset.step !== String(step));
  });
  document.querySelectorAll("[data-step-indicator]").forEach((item) => {
    const index = Number(item.dataset.stepIndicator);
    const numeric = step === "done" ? 4 : Number(step);
    item.classList.toggle("current", index === numeric);
    item.classList.toggle("done", index < numeric);
  });
  const isDone = step === "done";
  $("[data-step-prev]").classList.toggle("hidden", isDone || step === 1);
  $("[data-step-next]").classList.toggle("hidden", isDone || step === 3);
  $("[data-setup-save]").classList.toggle("hidden", step !== 3);
  $("[data-setup-close-done]").classList.toggle("hidden", !isDone);
  $("[data-setup-doctor]").classList.toggle("hidden", !isDone);
  if (step === 2) {
    updateSetupRoleFields();
    validateSelectedSetupPath().catch(() => undefined);
  }
  if (step === 3) renderSetupReview();
}

function nextSetupStep() {
  if (state.setupStep === 2) {
    const payload = collectSetupPayload();
    if (!payload.drive_root_folder_id) {
      setSetupMessage("Drive 폴더 ID를 입력해 주세요.");
      return;
    }
    if (!payload.pc_id) {
      setSetupMessage(payload.role === "uploader" ? "검사기 이름을 입력해 주세요." : "PC 이름을 입력해 주세요.");
      return;
    }
    if (!(payload.source_root || payload.download_root)) {
      setSetupMessage("폴더를 지정해 주세요.");
      return;
    }
  }
  setSetupMessage("");
  showSetupStep(Math.min(3, Number(state.setupStep) + 1));
}

function prevSetupStep() {
  setSetupMessage("");
  showSetupStep(Math.max(1, Number(state.setupStep) - 1));
}

function renderSetupReview() {
  const payload = collectSetupPayload();
  const rows = [["역할", ROLE_LABELS[payload.role]]];
  if (payload.role === "uploader") {
    rows.push(["검사기 이름", payload.machine_id], ["로그 종류", PROFILE_LABELS[payload.source_profile]], ["로그 폴더", payload.source_root]);
  } else {
    rows.push(["PC 이름", payload.pc_id], ["저장 폴더", payload.download_root]);
  }
  rows.push(["Drive 폴더 ID", payload.drive_root_folder_id]);
  const target = $("[data-setup-review]");
  if (target) target.innerHTML = rows.map(([key, value]) => `<dt>${escapeHtml(key)}</dt><dd>${escapeHtml(value || "-")}</dd>`).join("");
}

function updateSetupRoleFields() {
  const role = getSetupRole();
  document.querySelectorAll("[data-setup-role-panel]").forEach((panel) => {
    panel.classList.toggle("hidden", panel.dataset.setupRolePanel !== role);
  });
  document.querySelectorAll(".role-card").forEach((card) => {
    const input = card.querySelector("input");
    card.classList.toggle("selected", Boolean(input?.checked));
  });
}

function getSetupRole() {
  const checked = document.querySelector("[data-setup-role]:checked");
  return checked ? checked.value : "uploader";
}

function getSetupSourceProfile() {
  const select = $("[data-setup-source-profile]");
  return select ? select.value : "legacy_summary";
}

function collectSetupPayload() {
  const role = getSetupRole();
  const payload = {
    role,
    pc_id: getInputValue("[data-setup-pc-id]"),
    drive_root_folder_id: getInputValue("[data-setup-drive-root]"),
  };
  if (role === "uploader") {
    payload.source_profile = getSetupSourceProfile();
    payload.machine_id = getInputValue("[data-setup-machine-id]") || "성능검사기_1";
    // 현장 PC는 PC 이름을 따로 받지 않고 검사기 이름과 같게 저장한다(로그 경로에는 영향 없음).
    payload.pc_id = payload.machine_id;
    payload.source_root = getInputValue("[data-setup-source-root]");
  } else {
    payload.download_root = getInputValue("[data-setup-download-root]");
  }
  return payload;
}

async function saveSetup(event) {
  event.preventDefault();
  if (state.setupStep !== 3) return;
  setSetupMessage("저장하는 중…");
  const roleBefore = state.role;
  try {
    const payload = await postJson("/api/config/setup", collectSetupPayload());
    renderActiveConfig(payload);
    state.doctorVerificationRequired = true;
    setSetupMessage(payload.scheduler_unregistered ? "기존 자동 실행 예약은 해제했습니다." : "");
    showSetupStep("done");
    await refreshScheduler().catch(() => undefined);
    if (payload.role !== roleBefore) {
      setSetupMessage("역할이 바뀌어 화면을 새로 불러옵니다…");
      window.setTimeout(() => window.location.reload(), 900);
    }
  } catch (error) {
    setSetupMessage(`저장 실패: ${error.message}`);
  }
}

const VALIDATION_MESSAGES = {
  "log root folder was not found": "폴더를 찾을 수 없습니다.",
  "all expected source folders were found": "검사 로그 폴더를 모두 찾았습니다.",
  "only some expected source folders were found": "일부 검사 로그 폴더만 찾았습니다.",
  "no expected source folders were found": "이 폴더 안에서 검사 로그 폴더를 찾지 못했습니다.",
  "download root exists but is not a folder": "폴더가 아니라 파일입니다.",
  "download root is writable": "저장할 수 있는 폴더입니다.",
  "download root is not writable": "이 폴더에 저장할 권한이 없습니다.",
  "download root can be created": "폴더가 아직 없지만, 처음 받을 때 만들어집니다.",
  "download root cannot be created": "폴더를 만들 수 없는 위치입니다.",
};

async function validateSelectedSetupPath() {
  const role = getSetupRole();
  const path = role === "uploader" ? getInputValue("[data-setup-source-root]") : getInputValue("[data-setup-download-root]");
  if (!path) {
    renderPathValidation({ status: "error", message: "폴더를 지정해 주세요." });
    return;
  }
  const payload = await postJson("/api/local/validate-path", {
    role,
    path,
    source_profile: role === "uploader" ? getSetupSourceProfile() : undefined,
  });
  renderPathValidation(payload);
}

function renderPathValidation(payload) {
  const target = $("[data-path-validation]");
  if (!target || !payload) return;
  const status = payload.status || "error";
  target.className = `validation ${status}`;
  let text = VALIDATION_MESSAGES[payload.message] || payload.message || "";
  if (Array.isArray(payload.found) && payload.found.length) text += ` 찾은 폴더: ${payload.found.join(", ")}`;
  if (Array.isArray(payload.missing) && payload.missing.length) text += ` · 없는 폴더: ${payload.missing.join(", ")}`;
  target.textContent = text;
}

function setSetupMessage(value) {
  setText("[data-setup-message]", value);
}

// [찾아보기]: 윈도우 폴더 선택 창을 먼저 띄우고, 띄울 수 없을 때만 화면 안 폴더 탐색기를 연다.
async function pickFolder(targetName, button) {
  const selector = targetName === "source_root" ? "[data-setup-source-root]" : "[data-setup-download-root]";
  const label = button ? button.textContent : "";
  if (button) {
    button.disabled = true;
    button.textContent = "창 여는 중…";
  }
  setSetupMessage("윈도우 폴더 선택 창에서 폴더를 고른 뒤 [폴더 선택]을 눌러 주세요.");
  try {
    const payload = await fetchJson("/api/local/pick-folder", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target: targetName, initial: getInputValue(selector) || null }),
    });
    if (!payload.supported) {
      setSetupMessage(payload.message || "");
      await openFolderBrowser(targetName);
      return;
    }
    if (payload.cancelled) {
      setSetupMessage("폴더 선택을 취소했습니다.");
      return;
    }
    setValue(selector, payload.path);
    setSetupMessage("");
    await validateSelectedSetupPath().catch((error) => setSetupMessage(`폴더 확인 실패: ${error.message}`));
  } finally {
    if (button) {
      button.disabled = false;
      button.textContent = label;
    }
  }
}

async function openFolderBrowser(targetName) {
  state.folderTarget = targetName;
  const browser = $("[data-folder-browser]");
  if (browser) browser.classList.remove("hidden");
  const drivesPayload = await fetchJson("/api/local/drives");
  renderDrives(drivesPayload.drives || []);
  const initial = targetName === "source_root" ? getInputValue("[data-setup-source-root]") : getInputValue("[data-setup-download-root]");
  const firstDrive = (drivesPayload.drives || [])[0];
  await browseFolder(initial || (firstDrive ? firstDrive.path : "/"));
}

function closeFolderBrowser() {
  const browser = $("[data-folder-browser]");
  if (browser) browser.classList.add("hidden");
}

function renderDrives(drives) {
  const target = $("[data-folder-drives]");
  if (!target) return;
  target.innerHTML = drives.map((drive) => (
    `<button type="button" class="btn sm" data-drive-path="${escapeHtml(drive.path)}">${escapeHtml(drive.name)}</button>`
  )).join("");
  target.querySelectorAll("[data-drive-path]").forEach((button) => {
    button.addEventListener("click", () => browseFolder(button.dataset.drivePath));
  });
}

async function browseFolder(path) {
  const payload = await fetchJson(`/api/local/folders?path=${encodeURIComponent(path)}`);
  state.currentFolder = payload.path;
  setText("[data-folder-current]", payload.path || "-");
  const target = $("[data-folder-list]");
  if (!target) return;
  const rows = [];
  if (payload.parent) rows.push(`<button type="button" class="folder-row" data-folder-path="${escapeHtml(payload.parent)}">↑ 상위 폴더</button>`);
  rows.push(...(payload.folders || []).map((folder) => (
    `<button type="button" class="folder-row" data-folder-path="${escapeHtml(folder.path)}">${escapeHtml(folder.name)}</button>`
  )));
  if (payload.error) rows.push(`<div class="folder-row muted">${escapeHtml(payload.error)}</div>`);
  target.innerHTML = rows.length ? rows.join("") : '<div class="folder-row muted">하위 폴더가 없습니다.</div>';
  target.querySelectorAll("[data-folder-path]").forEach((button) => {
    button.addEventListener("click", () => browseFolder(button.dataset.folderPath));
  });
}

async function chooseCurrentFolder() {
  if (!state.currentFolder || !state.folderTarget) return;
  setValue(state.folderTarget === "source_root" ? "[data-setup-source-root]" : "[data-setup-download-root]", state.currentFolder);
  closeFolderBrowser();
  await validateSelectedSetupPath().catch((error) => setSetupMessage(`폴더 확인 실패: ${error.message}`));
}

// ---------- 탭 ----------

function isAdminTabOpen() {
  const panel = $('[data-tab-panel="admin"]');
  return Boolean(panel && !panel.hidden);
}

function showTab(name) {
  document.querySelectorAll("[data-tab]").forEach((tab) => {
    tab.setAttribute("aria-selected", String(tab.dataset.tab === name));
  });
  document.querySelectorAll("[data-tab-panel]").forEach((panel) => {
    panel.hidden = panel.dataset.tabPanel !== name;
  });
  if (name === "admin") refreshLogTail().catch(() => undefined);
}

// ---------- 이벤트 연결 ----------

document.querySelectorAll("[data-action]").forEach((button) => {
  button.addEventListener("click", () => {
    if (button.dataset.heroSetup === "true") {
      openSetupModal();
      return;
    }
    startAction(button.dataset.action);
  });
});

document.querySelectorAll("[data-tab]").forEach((tab) => {
  tab.addEventListener("click", () => showTab(tab.dataset.tab));
});

document.querySelectorAll("[data-setup-open], [data-setup-edit]").forEach((button) => {
  button.addEventListener("click", openSetupModal);
});

document.querySelectorAll("[data-setup-close], [data-setup-close-done]").forEach((button) => {
  button.addEventListener("click", closeSetupModal);
});

$("[data-setup-form]")?.addEventListener("submit", saveSetup);
$("[data-step-next]")?.addEventListener("click", nextSetupStep);
$("[data-step-prev]")?.addEventListener("click", prevSetupStep);
$("[data-setup-doctor]")?.addEventListener("click", () => {
  closeSetupModal();
  startAction("doctor");
});

document.querySelectorAll("[data-setup-role]").forEach((radio) => {
  radio.addEventListener("change", updateSetupRoleFields);
});

$("[data-setup-source-profile]")?.addEventListener("change", () => validateSelectedSetupPath().catch(() => undefined));

document.querySelectorAll("[data-setup-source-root], [data-setup-download-root]").forEach((input) => {
  input.addEventListener("change", () => validateSelectedSetupPath().catch(() => undefined));
});

document.querySelectorAll("[data-folder-open]").forEach((button) => {
  button.addEventListener("click", () => pickFolder(button.dataset.folderOpen, button).catch((error) => setSetupMessage(`폴더 선택 실패: ${error.message}`)));
});

$("[data-folder-browser-close]")?.addEventListener("click", closeFolderBrowser);
$("[data-folder-choose]")?.addEventListener("click", chooseCurrentFolder);
$("[data-active-reset]")?.addEventListener("click", resetActiveConfig);
$("[data-state-reset]")?.addEventListener("click", resetLocalState);
$("[data-refresh-status]")?.addEventListener("click", () => refreshAll().then(() => showToast("새로고침했습니다")));
$("[data-auto-toggle]")?.addEventListener("change", onAutoToggle);
$("[data-scheduler-interval]")?.addEventListener("change", onIntervalChange);
$("[data-scheduler-register]")?.addEventListener("click", registerScheduler);
$("[data-scheduler-unregister]")?.addEventListener("click", unregisterScheduler);
$("[data-collection-days]")?.addEventListener("change", () => refreshCollection());

document.addEventListener("keydown", (event) => {
  if (event.key !== "Escape" || !isSetupModalOpen()) return;
  const browser = $("[data-folder-browser]");
  if (browser && !browser.classList.contains("hidden")) closeFolderBrowser();
  else closeSetupModal();
});

refreshAll();
setInterval(refreshOperational, state.pollingMs);
setInterval(refreshConfiguration, state.configurationPollingMs);
setInterval(refreshCollection, state.collectionPollingMs);
setInterval(refreshFieldStatus, state.collectionPollingMs);
// 상대 시간("3분 전")이 멈춰 보이지 않게 30초마다 다시 그린다.
setInterval(renderAll, 30000);

if (document.body.dataset.firstSetup === "true") {
  window.setTimeout(openSetupModal, 300);
}
