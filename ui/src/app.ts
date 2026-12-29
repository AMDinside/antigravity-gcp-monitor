import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";
import type { CreditsSummary, GceInstance, RemoteEntry, Snapshot } from "./types.js";

const app = new App({ name: "GCP Compute Monitor", version: "0.1.0" }, {});

const state = {
  snapshot: null as Snapshot | null,
  tab: "overview" as "overview" | "console",
  authMode: "sa" as "sa" | "oauth" | "adc",
  saInput: "",
  saLabel: "",
  oauthClientInput: "",
  oauthLabel: "",
  oauthUrl: "",
  oauthCode: "",
  busy: false,
  toast: null as { msg: string; kind: "info" | "error" | "success" } | null,
  toastTimer: null as number | null,
  pollTimer: null as number | null,

  // Create drawer
  showCreate: false,
  createPreset: "cpu-render-8",
  createName: "",
  createZone: "us-central1-a",
  createSpot: true,
  createDiskGb: 50,
  createMaxRunMin: 180,
  createPkgBlender: false,
  createPkgFfmpeg: false,
  createPkgDocker: false,
  createGcsScope: false,
  createStartupScript: "",

  // GCS mount drawer
  showGcsModal: false,
  gcsTargetInstance: "",
  gcsTargetZone: "",
  gcsBucketInput: "",
  gcsMountPath: "/mnt/gcs",
  gcsReadOnly: false,
  gcsBuckets: [] as Array<{ name: string; location: string; storage_class: string }>,

  // Console & Files
  consoleInstance: "",
  consoleZone: "",
  consoleCwd: "~/workspace",
  consoleCmd: "lscpu | head -n 15 && free -h",
  activeJobId: null as string | null,
  jobStatus: "idle" as "idle" | "running" | "done" | "error" | "cancelled",
  jobStdout: "",
  jobStderr: "",
  jobElapsed: 0,
  jobExitCode: null as number | null,
  jobPollTimer: null as number | null,
  remotePath: "~",
  remoteEntries: [] as RemoteEntry[],
  localUploadPath: "",

  // Drawers
  showSettings: false,
  showAccounts: false,
  manualProjectId: "",
  draftCurrency: "USD",
  draftFxRate: "1",
  draftCreditTotal: "300",
  draftExpiryDate: "",
  draftSpentOffset: "0",
  draftBqTable: "",
  draftPollSec: "30",
  draftDefaultZone: "us-central1-a",
  draftDefaultPreset: "cpu-render-8",
  draftDefaultSpot: true,
  draftMaxRunMin: "180",
  draftIdleAlertMin: "20",
  draftLowCreditUsd: "30",
  draftHistoryLimit: "15",
};

function esc(v: unknown): string {
  return String(v ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function showToast(msg: string, kind: "info" | "error" | "success" = "info") {
  state.toast = { msg, kind };
  if (state.toastTimer) window.clearTimeout(state.toastTimer);
  state.toastTimer = window.setTimeout(() => {
    state.toast = null;
    render();
  }, 4500);
  render();
}

function isTyping(): boolean {
  const el = document.activeElement;
  return !!el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA" || el.tagName === "SELECT");
}

async function callTool<T = any>(name: string, args: Record<string, unknown> = {}): Promise<T> {
  const res = await app.callServerTool({ name, arguments: args });
  if (res.isError) {
    const msg = res.content?.map((c: any) => c.text || "").join("\n") || "调用失败";
    throw new Error(msg);
  }
  if (res.structuredContent) return res.structuredContent as T;
  const txt = res.content?.find((c: any) => c.type === "text")?.text;
  if (txt) {
    try {
      return JSON.parse(txt) as T;
    } catch {
      return txt as unknown as T;
    }
  }
  return {} as T;
}

function applySnapshot(snap: Snapshot) {
  state.snapshot = snap;
  if (snap.zone && !state.createZone) state.createZone = snap.zone;
  if (snap.preferences) {
    if (!state.createPreset) state.createPreset = snap.preferences.default_preset;
    syncPolling(snap.preferences.poll_interval_seconds);
  }
  const running = snap.instances.filter((i) => i.status === "RUNNING");
  if (running.length > 0 && !running.some((i) => i.name === state.consoleInstance)) {
    state.consoleInstance = running[0].name;
    state.consoleZone = running[0].zone;
  }
  render();
}

function syncPolling(sec: number) {
  if (state.pollTimer) {
    window.clearInterval(state.pollTimer);
    state.pollTimer = null;
  }
  if (sec > 0) {
    state.pollTimer = window.setInterval(() => {
      if (!state.busy && !isTyping()) void refreshStatus(true);
    }, sec * 1000);
  }
}

async function refreshStatus(silent = false) {
  try {
    if (!silent) {
      state.busy = true;
      render();
    }
    const snap = await callTool<Snapshot>("app_refresh_status", { check_quotas: !silent });
    applySnapshot(snap);
  } catch (e: any) {
    if (!silent) showToast(e.message || "刷新失败", "error");
  } finally {
    state.busy = false;
    render();
  }
}

function fmtMoney(val: number | undefined | null, c: CreditsSummary, extraDec = 0): string {
  const sym = c.symbol || "$";
  const dec = Math.max(0, (c.decimals ?? 2) + extraDec);
  return `${sym}${Number(val ?? 0).toLocaleString("en-US", { minimumFractionDigits: dec, maximumFractionDigits: dec })}`;
}

function openSettings() {
  const s = state.snapshot;
  if (!s) return;
  state.draftCurrency = s.credits.currency || "USD";
  state.draftFxRate = String(s.credits.fx_per_usd || 1);
  state.draftCreditTotal = String(s.credits.total ?? s.credits.total_usd);
  state.draftExpiryDate = s.credits.expiry_date || "";
  state.draftSpentOffset = String(s.credits.manual_spent_offset ?? s.credits.manual_spent_offset_usd);
  state.draftBqTable = s.credits.bigquery_export_table || "";
  state.draftPollSec = String(s.preferences.poll_interval_seconds);
  state.draftDefaultZone = s.preferences.default_zone;
  state.draftDefaultPreset = s.preferences.default_preset;
  state.draftDefaultSpot = s.preferences.default_spot;
  state.draftMaxRunMin = String(s.preferences.default_max_run_minutes);
  state.draftIdleAlertMin = String(s.preferences.idle_alert_minutes);
  state.draftLowCreditUsd = String(s.preferences.low_credit_threshold_usd);
  state.draftHistoryLimit = String(s.preferences.console_history_limit);
  state.showSettings = true;
  render();
}

async function runJobPolling(jobId: string) {
  if (state.jobPollTimer) window.clearInterval(state.jobPollTimer);
  const tick = async () => {
    try {
      const job = await callTool<any>("app_poll_console_job", { job_id: jobId });
      state.jobStatus = job.status;
      state.jobStdout = job.stdout || "";
      state.jobStderr = job.stderr || job.error || "";
      state.jobElapsed = job.elapsed_seconds || 0;
      state.jobExitCode = job.exit_code ?? null;
      render();
      if (job.status !== "running") {
        if (state.jobPollTimer) window.clearInterval(state.jobPollTimer);
        state.jobPollTimer = null;
        void refreshStatus(true);
      }
    } catch {
      if (state.jobPollTimer) window.clearInterval(state.jobPollTimer);
      state.jobPollTimer = null;
    }
  };
  await tick();
  if (state.jobStatus === "running") {
    state.jobPollTimer = window.setInterval(() => void tick(), 1200);
  }
}

async function loadFiles(path?: string) {
  const targetPath = path ?? state.remotePath;
  try {
    const res = await callTool<any>("app_list_remote_files", {
      path: targetPath,
      instance: state.consoleInstance,
      zone: state.consoleZone,
    });
    state.remotePath = res.path || targetPath;
    state.remoteEntries = res.entries || [];
    render();
  } catch (e: any) {
    showToast(e.message || "读取远端目录失败", "error");
  }
}

function renderOnboarding(snap: Snapshot): string {
  return `
  <div class="wrap">
    <div class="topbar">
      <div class="brand">☁️ GCP Compute Monitor <span class="brand-badge">迎新赠金算力工作台</span></div>
      <div class="muted">免 gcloud CLI · 直连 Compute Engine</div>
    </div>
    ${snap.error ? `<div class="banner banner-info">${esc(snap.error)}</div>` : ""}
    <div class="card">
      <div class="card-head">
        <div class="card-title">连接 Google Cloud 账号（三选一）</div>
        <div class="tabs">
          <button class="tab-btn ${state.authMode === "sa" ? "active" : ""}" data-authmode="sa">Service Account 密钥（推荐）</button>
          <button class="tab-btn ${state.authMode === "oauth" ? "active" : ""}" data-authmode="oauth">OAuth2 客户端</button>
          <button class="tab-btn ${state.authMode === "adc" ? "active" : ""}" data-authmode="adc">本机 gcloud ADC</button>
        </div>
      </div>

      ${state.authMode === "sa" ? `
        <div class="col">
          <div class="muted">
            在 GCP Console → <b>IAM 与管理 → 服务账号</b> 创建服务账号（授予 <b>Compute Admin</b> + <b>Billing Account Viewer</b>），生成并下载 JSON 密钥，直接粘贴全文或本地 <code>.json</code> 文件路径即可：
          </div>
          <input id="sa-label" placeholder="账号备注（可选，如：迎新赠金主力号）" value="${esc(state.saLabel)}" />
          <textarea id="sa-json" rows="6" placeholder='粘贴 Service Account JSON 内容，或填写文件路径如 C:\\Users\\...\\key.json'>${esc(state.saInput)}</textarea>
          <div class="row">
            <button class="btn-primary" id="btn-save-sa" ${state.busy ? "disabled" : ""}>保存密钥并连接</button>
            <button id="btn-open-sa-console">打开 GCP 服务账号页面</button>
          </div>
        </div>
      ` : state.authMode === "oauth" ? `
        <div class="col">
          <div class="muted">
            若你更偏好个人账号 OAuth 登录，在 GCP Console → <b>API 和服务 → 凭据</b> 创建 <b>桌面应用 (Desktop app)</b> OAuth 客户端并下载 JSON：
          </div>
          <input id="oauth-label" placeholder="账号备注（可选）" value="${esc(state.oauthLabel)}" />
          <textarea id="oauth-client" rows="4" placeholder="粘贴 OAuth Client JSON 内容或文件路径">${esc(state.oauthClientInput)}</textarea>
          <div class="row">
            <button class="btn-primary" id="btn-begin-oauth" ${state.busy ? "disabled" : ""}>1. 打开 Google 授权页</button>
          </div>
          ${state.oauthUrl ? `
            <div class="banner banner-info">
              <span>授权后会跳转到 <code>http://localhost/?code=...</code>（提示无法访问是正常的），请直接复制浏览器地址栏完整 URL 或 <code>code</code>：</span>
              <button class="btn-sm" id="btn-reopen-oauth">再次打开授权页</button>
            </div>
            <div class="row">
              <input id="oauth-code" class="grow" placeholder="粘贴完整回调 URL 或授权码 code" value="${esc(state.oauthCode)}" />
              <button class="btn-primary" id="btn-complete-oauth" ${state.busy ? "disabled" : ""}>2. 完成登录</button>
            </div>
          ` : ""}
        </div>
      ` : `
        <div class="col">
          <div class="muted">如果本机已安装 <code>gcloud</code> 并运行过 <code>gcloud auth application-default login</code>，或已设置环境变量 <code>GOOGLE_APPLICATION_CREDENTIALS</code>，可直接一键导入：</div>
          <div class="row">
            <button class="btn-primary" id="btn-import-adc" ${state.busy ? "disabled" : ""}>自动检测并导入 ADC 凭据</button>
          </div>
        </div>
      `}
    </div>
  </div>`;
}

function renderInstanceCard(inst: GceInstance, c: CreditsSummary): string {
  const isRun = inst.status === "RUNNING";
  const isStopped = inst.status === "TERMINATED";
  const pillCls = isRun ? "pill-running" : isStopped ? "pill-stopped" : "pill-pending";
  const specs = inst.specs;
  const specText = specs
    ? `${specs.cpu_count ?? "?"}C · RAM ${specs.ram_used_gb ?? "?"}/${specs.ram_total_gb ?? "?"}GB · 磁盘 ${specs.disk_used_gb ?? "?"}/${specs.disk_total_gb ?? "?"}GB` +
      (specs.gpu_name ? ` · GPU ${specs.gpu_name} (${specs.vram_used_gb ?? 0}/${specs.vram_total_gb ?? 0}GB, ${specs.gpu_util_pct ?? 0}%)` : "")
    : "点击「探针」读取实时 CPU / 内存 / GPU / 渲染器状态";
  const toolsList = specs?.tools
    ? Object.entries(specs.tools).filter(([, v]) => v).map(([k]) => k).join(", ")
    : "";
  const rateText = isRun
    ? `${fmtMoney(inst.total_hourly_local ?? inst.total_hourly_usd, c)}/hr`
    : `磁盘 ${fmtMoney(inst.disk_hourly_local ?? inst.disk_hourly_usd, c, c.decimals === 0 ? 1 : 2)}/hr`;

  const gcs = inst.gcs_mount;

  return `
  <div class="inst-card">
    <div class="inst-row">
      <div class="row">
        <strong>${esc(inst.name)}</strong>
        <span class="pill ${pillCls}">${esc(inst.status)}</span>
        ${inst.spot ? `<span class="pill pill-spot">Spot 抢占式</span>` : ""}
        ${gcs ? `<span class="pill pill-running">GCS 已挂载: ${esc(gcs.bucket)}</span>` : ""}
        <span class="muted">${esc(inst.zone)}</span>
      </div>
      <div class="row">
        <span class="mono">${rateText}</span>
      </div>
    </div>
    <div class="muted">${esc(inst.hardware_label)} · IP: <span class="mono">${esc(inst.nat_ip || "-")}</span> · 磁盘 ${inst.disk_gb} GB${inst.idle_minutes != null ? ` · 已空闲/运行 ${inst.idle_minutes} 分钟` : ""}</div>
    <div class="muted">${esc(specText)}${toolsList ? ` · 已装: <span class="mono">${esc(toolsList)}</span>` : ""}</div>
    <div class="row">
      ${isRun ? `
        <button class="btn-sm" data-inst-action="probe" data-name="${esc(inst.name)}" data-zone="${esc(inst.zone)}">探针</button>
        <button class="btn-sm btn-primary" data-open-console="${esc(inst.name)}" data-zone="${esc(inst.zone)}">打开控制台</button>
        ${gcs ? `
          <button class="btn-sm btn-success" data-open-gcs-files="${esc(inst.name)}" data-zone="${esc(inst.zone)}" data-path="${esc(gcs.mount_path)}">存储 (${esc(gcs.mount_path)})</button>
          <button class="btn-sm" data-unmount-gcs="${esc(inst.name)}" data-zone="${esc(inst.zone)}" data-path="${esc(gcs.mount_path)}">卸载 GCS</button>
        ` : `
          <button class="btn-sm" data-open-gcs-modal="${esc(inst.name)}" data-zone="${esc(inst.zone)}">挂载 GCS</button>
        `}
        <button class="btn-sm btn-warn" data-inst-action="stop" data-name="${esc(inst.name)}" data-zone="${esc(inst.zone)}">停机 (保留环境)</button>
      ` : isStopped ? `
        <button class="btn-sm btn-success" data-inst-action="start" data-name="${esc(inst.name)}" data-zone="${esc(inst.zone)}">启动实例</button>
      ` : ""}
      <button class="btn-sm btn-danger" data-inst-action="delete" data-name="${esc(inst.name)}" data-zone="${esc(inst.zone)}">彻底删除 (${c.symbol || "$"}0)</button>
    </div>
  </div>`;
}

function renderOverview(snap: Snapshot): string {
  const c = snap.credits;
  const presets = snap.presets || [];
  const cpuPresets = presets.filter((p) => p.category === "cpu");
  const gpuPresets = presets.filter((p) => p.category === "gpu");
  const gpuOk = snap.quotas?.gpu_quota_available !== false;
  const selPreset = presets.find((p) => p.id === state.createPreset) || presets[0];
  const estHrLocal = selPreset
    ? (state.createSpot ? (selPreset.hourly_spot_local ?? selPreset.hourly_spot_usd) : (selPreset.hourly_ondemand_local ?? selPreset.hourly_ondemand_usd))
    : 0;
  const bqSub = c.has_bq_sync
    ? `BigQuery 已同步 (${fmtMoney(c.bq_synced_spent, c)}) · 已用 ${fmtMoney(c.total_spent, c)}`
    : `已用约 ${fmtMoney(c.total_spent, c)}（${c.used_percent}%）· 点右上角 ⚙️ 可切货币 / 配 BigQuery`;

  return `
  ${snap.alerts.map((a) => `<div class="banner banner-${a.level === "warning" ? "warning" : a.level === "error" ? "error" : "info"}">${esc(a.message)}</div>`).join("")}
  ${snap.error ? `<div class="banner banner-error"><span>${esc(snap.error)}</span>${snap.api_status.compute_api_enabled === false ? `<div class="row"><button class="btn-sm btn-primary" id="btn-enable-api">一键启用 Compute Engine API</button><button class="btn-sm" id="btn-open-compute-api">去 GCP Console 手动启用</button></div>` : ""}</div>` : ""}
  ${snap.api_status.billing_api_enabled === false ? `<div class="banner banner-info"><span>当前项目尚未启用 Cloud Billing API（cloudbilling.googleapis.com），启用后可自动读取关联结算账号状态（不影响建机与跑任务）。</span><div class="row"><button class="btn-sm btn-primary" id="btn-enable-billing-api">一键启用 Billing API</button><button class="btn-sm" id="btn-open-billing-api">去 GCP Console 手动启用</button></div></div>` : ""}

  <div class="card">
    <div class="card-head">
      <div class="row">
        <span class="card-title">项目与可用区</span>
        <select id="sel-project">
          ${snap.projects.map((p) => `<option value="${esc(p.project_id)}" ${p.project_id === snap.project_id ? "selected" : ""}>${esc(p.name)} (${esc(p.project_id)})</option>`).join("")}
          ${!snap.projects.some((p) => p.project_id === snap.project_id) && snap.project_id ? `<option value="${esc(snap.project_id)}" selected>${esc(snap.project_id)}</option>` : ""}
        </select>
        <input id="input-project-manual" placeholder="或输入 Project ID" value="${esc(state.manualProjectId)}" style="width:150px" />
        <button class="btn-sm" id="btn-apply-project">切换项目</button>
        <select id="sel-zone">
          ${snap.default_zones.map((z) => `<option value="${esc(z)}" ${z === snap.zone ? "selected" : ""}>${esc(z)}</option>`).join("")}
        </select>
      </div>
      <div class="row">
        <span class="pill ${gpuOk ? "pill-running" : "pill-stopped"}">${gpuOk ? "GPU 配额可用" : "GPU 配额=0 (仅CPU)"}</span>
        ${snap.api_status.billing_display_name ? `<span class="pill pill-running">${esc(snap.api_status.billing_display_name)}</span>` : snap.api_status.billing_enabled === false ? `<span class="pill pill-pending">未关联结算账号</span>` : ""}
      </div>
    </div>

    <div class="grid-3">
      <div class="stat-box">
        <div class="row" style="justify-content:space-between">
          <div class="stat-label">迎新赠金预计剩余（总额 ${fmtMoney(c.total, c)} · ${esc(c.currency)}）</div>
          ${c.bigquery_export_table ? `<button class="btn-sm" id="btn-sync-bq" ${state.busy ? "disabled" : ""}>同步 BigQuery</button>` : `<button class="btn-sm" id="btn-cfg-bq">自动同步</button>`}
        </div>
        <div class="stat-val">${fmtMoney(c.remaining, c)}</div>
        <div class="stat-sub">${bqSub}</div>
        <div class="progress-track"><div class="progress-fill" style="width:${Math.min(100, 100 - c.used_percent)}%"></div></div>
      </div>
      <div class="stat-box">
        <div class="stat-label">赠金到期与每日推荐预算</div>
        <div class="stat-val">${c.days_until_expiry != null ? (c.expired ? "已过期" : `剩 ${c.days_until_expiry} 天`) : "未设置日期"}</div>
        <div class="stat-sub">${c.expiry_date ? `到期日 ${c.expiry_date}` : "在设置中填入到期日"}${c.daily_budget != null ? ` · 建议日均可用 ${fmtMoney(c.daily_budget, c)}/天` : ""}</div>
      </div>
      <div class="stat-box">
        <div class="stat-label">当前算力消耗速率</div>
        <div class="stat-val">${fmtMoney(c.hourly_rate_local, c)}/hr</div>
        <div class="stat-sub">运行中 ${c.running_count ?? 0} 台 · 计算 ${fmtMoney(c.compute_hourly_local ?? 0, c)}/hr${c.estimated_hours_remaining ? ` · 约可用 ${c.estimated_hours_remaining}h` : ""}</div>
      </div>
    </div>
  </div>

  <div class="card">
    <div class="card-head">
      <div class="card-title">云端算力实例 (${snap.instances.length})</div>
      <button class="btn-primary" id="btn-toggle-create">${state.showCreate ? "收起新建配置" : "+ 新建渲染 / 仿真实例"}</button>
    </div>

    ${state.showCreate ? `
      <div class="card" style="margin-bottom:12px;background:var(--bg-page)">
        <div class="card-head">
          <div class="card-title">配置新 GCE 实例</div>
          <label class="row"><input type="checkbox" id="chk-spot" ${state.createSpot ? "checked" : ""} /> 启用 Spot 抢占式（省 ~70%，推荐用于渲染/仿真）</label>
        </div>
        <div class="muted" style="margin-bottom:6px">CPU 高核/大内存算力（免费试用可直接启用）：</div>
        <div class="preset-grid">
          ${cpuPresets.map((p) => {
            const qBadge = p.quota_ok === false
              ? `<span class="pill pill-pending">配额不足: ${esc(p.quota_reason || "")}</span>`
              : (state.createSpot && p.spot_quota_ok === false ? `<span class="pill pill-stopped">Spot=0</span>` : `<span class="pill pill-running">可用</span>`);
            return `
            <button class="preset-card ${state.createPreset === p.id ? "selected" : ""}" data-preset="${esc(p.id)}">
              <div class="row" style="justify-content:space-between"><strong>${esc(p.label)}</strong>${qBadge}</div>
              <span class="mono">${fmtMoney(state.createSpot ? (p.hourly_spot_local ?? p.hourly_spot_usd) : (p.hourly_ondemand_local ?? p.hourly_ondemand_usd), c)}/hr · ${esc(p.machine_type)}</span>
              <span class="muted">${esc(p.best_for)}</span>
            </button>`;
          }).join("")}
        </div>
        <div class="muted" style="margin:10px 0 6px">GPU 加速算力（需正式结算账号且 GPU 配额 &gt; 0）：</div>
        <div class="preset-grid">
          ${gpuPresets.map((p) => {
            const qBadge = p.quota_ok === false
              ? `<span class="pill pill-pending">${esc(p.quota_reason || "配额不足")}</span>`
              : (state.createSpot && p.spot_quota_ok === false ? `<span class="pill pill-stopped">Spot=0</span>` : `<span class="pill pill-running">可用</span>`);
            return `
            <button class="preset-card ${state.createPreset === p.id ? "selected" : ""}" data-preset="${esc(p.id)}">
              <div class="row" style="justify-content:space-between"><strong>${esc(p.label)}</strong>${qBadge}</div>
              <span class="mono">${fmtMoney(state.createSpot ? (p.hourly_spot_local ?? p.hourly_spot_usd) : (p.hourly_ondemand_local ?? p.hourly_ondemand_usd), c)}/hr · ${esc(p.machine_type)}</span>
              <span class="muted">${esc(p.best_for)}</span>
            </button>`;
          }).join("")}
        </div>
        <div class="grid-3" style="margin-top:10px">
          <div class="col"><label class="muted">实例名（留空自动生成）</label><input id="inp-create-name" value="${esc(state.createName)}" placeholder="agy-render-01" /></div>
          <div class="col"><label class="muted">可用区 Zone</label><input id="inp-create-zone" value="${esc(state.createZone)}" /></div>
          <div class="col"><label class="muted">系统盘 GB / 防忘自动关机(分钟)</label>
            <div class="row"><input id="inp-create-disk" type="number" style="width:80px" value="${state.createDiskGb}" /><input id="inp-create-maxrun" type="number" style="width:90px" value="${state.createMaxRunMin}" /></div>
          </div>
        </div>
        <div class="row" style="margin-top:10px">
          <span class="muted">开机预装工具:</span>
          <label class="row"><input type="checkbox" id="chk-pkg-blender" ${state.createPkgBlender ? "checked" : ""} /> blender</label>
          <label class="row"><input type="checkbox" id="chk-pkg-ffmpeg" ${state.createPkgFfmpeg ? "checked" : ""} /> ffmpeg</label>
          <label class="row"><input type="checkbox" id="chk-pkg-docker" ${state.createPkgDocker ? "checked" : ""} /> docker.io</label>
          <label class="row"><input type="checkbox" id="chk-gcs-scope" ${state.createGcsScope ? "checked" : ""} /> 允许 GCS 存储桶读写（用于 gcsfuse 挂载）</label>
        </div>
        <div class="row" style="margin-top:10px;justify-content:space-between">
          <span class="muted">预估计算费用: <b>${fmtMoney(estHrLocal, c)}/hr</b>${estHrLocal > 0 ? `（按当前余量约可连续跑 <b>${(c.remaining / estHrLocal).toFixed(0)}</b> 小时）` : ""}</span>
          <button class="btn-primary" id="btn-confirm-create" ${state.busy ? "disabled" : ""}>确认创建并等待 SSH 就绪</button>
        </div>
      </div>
    ` : ""}

    <div class="col">
      ${snap.instances.length > 0 ? snap.instances.map((i) => renderInstanceCard(i, c)).join("") : `<div class="muted">当前项目暂无 GCE 实例。你可以点击右上角「+ 新建渲染 / 仿真实例」，或直接在对话中让 Antigravity 运行渲染/仿真（会自动按需建机并在跑完后关机）。</div>`}
    </div>
  </div>`;
}

function renderConsole(snap: Snapshot): string {
  const running = snap.instances.filter((i) => i.status === "RUNNING");
  return `
  <div class="card">
    <div class="card-head">
      <div class="row">
        <span class="card-title">SSH 直连控制台</span>
        <select id="sel-console-inst">
          ${running.map((i) => `<option value="${esc(i.name)}|${esc(i.zone)}" ${i.name === state.consoleInstance ? "selected" : ""}>${esc(i.name)} (${esc(i.zone)} · ${esc(i.hardware_label)})</option>`).join("")}
          <option value="|" ${!state.consoleInstance ? "selected" : ""}>自动复用或新建 (${esc(snap.preferences.default_preset)})</option>
        </select>
        <input id="inp-console-cwd" value="${esc(state.consoleCwd)}" placeholder="工作目录" style="width:140px" />
      </div>
      <div class="row">
        <button class="btn-sm" data-snippet="lscpu | head -n 15 && free -h && df -h /">系统硬件</button>
        <button class="btn-sm" data-snippet="nvidia-smi || echo 'No GPU'">GPU 状态</button>
        <button class="btn-sm" data-snippet="blender --version || true; ffmpeg -version | head -n 2 || true">检查渲染器</button>
      </div>
    </div>
    <textarea id="txt-console-cmd" rows="4" style="width:100%">${esc(state.consoleCmd)}</textarea>
    <div class="row" style="margin-top:8px;justify-content:space-between">
      <span class="muted">Ctrl+Enter 运行 · 任务状态: <b>${esc(state.jobStatus)}</b>${state.jobElapsed ? ` (${state.jobElapsed}s)` : ""}${state.jobExitCode != null ? ` · exit=${state.jobExitCode}` : ""}</span>
      <div class="row">
        ${state.jobStatus === "running" ? `<button class="btn-danger" id="btn-interrupt-job">中断执行</button>` : ""}
        <button class="btn-primary" id="btn-run-console" ${state.jobStatus === "running" ? "disabled" : ""}>运行命令</button>
      </div>
    </div>
    <div class="console-out" style="margin-top:8px">${esc((state.jobStdout + (state.jobStderr ? "\n[stderr]\n" + state.jobStderr : "")) || "等待执行输出...")}</div>
  </div>

  <div class="card">
    <div class="card-head">
      <div class="row">
        <span class="card-title">云端文件浏览器 (SFTP)</span>
        <input id="inp-remote-path" value="${esc(state.remotePath)}" style="width:220px" />
        <button class="btn-sm" id="btn-ls-remote">进入/刷新</button>
      </div>
      <div class="row">
        <input id="inp-local-upload" value="${esc(state.localUploadPath)}" placeholder="本机文件或文件夹路径" style="width:200px" />
        <button class="btn-sm" id="btn-upload-path">上传路径/目录</button>
        <label class="btn btn-sm">选择文件上传<input type="file" id="file-upload" style="display:none" /></label>
      </div>
    </div>
    <table class="file-table">
      <thead><tr><th>名称</th><th>类型</th><th>大小</th><th>操作</th></tr></thead>
      <tbody>
        ${state.remoteEntries.length === 0 ? `<tr><td colspan="4" class="muted">点击「进入/刷新」查看当前运行中实例的文件</td></tr>` : state.remoteEntries.map((e) => `
          <tr>
            <td class="mono">${e.type === "directory" ? `<a href="#" data-cd="${esc(e.path)}">📁 ${esc(e.name)}</a>` : `📄 ${esc(e.name)}`}</td>
            <td>${e.type}</td>
            <td>${e.type === "directory" ? "-" : `${(e.size / 1024).toFixed(1)} KB`}</td>
            <td class="row">
              <button class="btn-sm" data-dl-remote="${esc(e.path)}">下载</button>
              <button class="btn-sm btn-danger" data-rm-remote="${esc(e.path)}">删除</button>
            </td>
          </tr>
        `).join("")}
      </tbody>
    </table>
  </div>

  <div class="card">
    <div class="card-head"><span class="card-title">最近执行历史 (${snap.history.length})</span></div>
    <div class="col">
      ${snap.history.map((h) => `
        <div class="stat-box" style="cursor:pointer" data-refill-cmd="${esc(h.command)}">
          <div class="row" style="justify-content:space-between">
            <span class="mono">${esc(h.command.slice(0, 80))}</span>
            <span class="pill ${h.ok ? "pill-running" : "pill-pending"}">${h.ok ? "OK" : "ERR"} · ${h.elapsed_seconds ?? 0}s</span>
          </div>
          ${h.output_preview ? `<div class="muted mono" style="font-size:11px;margin-top:3px">${esc(h.output_preview)}</div>` : ""}
        </div>
      `).join("") || `<div class="muted">暂无执行记录</div>`}
    </div>
  </div>`;
}

function renderSettingsDrawer(snap: Snapshot): string {
  if (!state.showSettings) return "";
  const currencies = snap.currencies || [
    { code: "USD", symbol: "$", name: "美元 (USD)", decimals: 2, fx_per_usd: 1, default_credit: 300, default_low_threshold: 30 },
    { code: "JPY", symbol: "¥", name: "日元 (JPY)", decimals: 0, fx_per_usd: 150, default_credit: 45000, default_low_threshold: 4500 },
  ];
  const selCurr = currencies.find((c) => c.code === state.draftCurrency) || currencies[0];
  return `
  <div class="drawer-backdrop" id="backdrop-settings">
    <div class="drawer">
      <div class="row" style="justify-content:space-between">
        <strong>⚙️ 迎新赠金、货币与算力设置</strong>
        <button class="btn-sm" id="btn-close-settings">关闭</button>
      </div>
      <div class="grid-2">
        <div class="col"><label class="muted">结算货币</label>
          <select id="set-currency">
            ${currencies.map((cu) => `<option value="${esc(cu.code)}" ${cu.code === state.draftCurrency ? "selected" : ""}>${esc(cu.name)}</option>`).join("")}
          </select>
        </div>
        <div class="col"><label class="muted">换算汇率 (1 USD = ? ${esc(selCurr.code)})</label><input id="set-fx" type="number" step="0.01" value="${esc(state.draftFxRate)}" /></div>
      </div>
      <div class="col"><label class="muted">迎新赠金总额 (${esc(selCurr.code)})</label><input id="set-credit-total" type="number" step="${selCurr.decimals === 0 ? "1" : "0.01"}" value="${esc(state.draftCreditTotal)}" /></div>
      <div class="col"><label class="muted">赠金到期日期 (YYYY-MM-DD)</label><input id="set-expiry" type="date" value="${esc(state.draftExpiryDate)}" /></div>
      <div class="col"><label class="muted">已用金额校准偏移 (${esc(selCurr.code)}，未用 BigQuery 时填)</label><input id="set-spent-offset" type="number" step="${selCurr.decimals === 0 ? "1" : "0.01"}" value="${esc(state.draftSpentOffset)}" /></div>
      <div class="col">
        <div class="row" style="justify-content:space-between"><label class="muted">BigQuery 账单导出表（自动同步真实赠金消耗）</label><a href="#" id="link-open-bq-export" class="muted">去控制台开启导出</a></div>
        <input id="set-bq-table" placeholder="如：my-project.billing_export（或完整表名）" value="${esc(state.draftBqTable)}" />
        ${snap.credits.bq_last_synced_at ? `<div class="muted" style="font-size:11px">上次同步: ${esc(snap.credits.bq_last_synced_at)} · 已解析表: ${esc(snap.credits.bq_resolved_table || "-")}</div>` : `<div class="muted" style="font-size:11px">只需填 <code>项目ID.数据集名</code> 即可自动识别 <code>gcp_billing_export_v1_*</code></div>`}
      </div>
      <div class="col"><label class="muted">默认可用区 Zone</label><input id="set-zone" value="${esc(state.draftDefaultZone)}" /></div>
      <div class="col"><label class="muted">自动刷新间隔 (秒)</label>
        <select id="set-poll">
          <option value="15" ${state.draftPollSec === "15" ? "selected" : ""}>15 秒</option>
          <option value="30" ${state.draftPollSec === "30" ? "selected" : ""}>30 秒</option>
          <option value="60" ${state.draftPollSec === "60" ? "selected" : ""}>60 秒</option>
          <option value="0" ${state.draftPollSec === "0" ? "selected" : ""}>手动刷新</option>
        </select>
      </div>
      <label class="row"><input type="checkbox" id="set-spot" ${state.draftDefaultSpot ? "checked" : ""} /> 默认启用 Spot 抢占式实例</label>
      <div class="col"><label class="muted">默认防忘自动停机时长 maxRunDuration (分钟，0=关闭)</label><input id="set-maxrun" type="number" value="${esc(state.draftMaxRunMin)}" /></div>
      <div class="col"><label class="muted">空闲防忘提醒阈值 (分钟)</label><input id="set-idle" type="number" value="${esc(state.draftIdleAlertMin)}" /></div>
      <div class="col"><label class="muted">低赠金预警阈值 (${esc(selCurr.code)})</label><input id="set-lowcredit" type="number" value="${esc(state.draftLowCreditUsd)}" /></div>
      <div class="col"><label class="muted">控制台历史保留条数 (1~50)</label><input id="set-histlimit" type="number" value="${esc(state.draftHistoryLimit)}" /></div>
      <div class="row">
        <button class="btn-primary grow" id="btn-save-settings">保存设置</button>
        <button id="btn-save-and-sync-bq">保存并同步 BigQuery</button>
      </div>
      <div class="row">
        <button id="btn-clear-history">清空历史</button>
        <button class="btn-danger grow" id="btn-signout">退出并删除当前账号本地凭据</button>
      </div>
    </div>
  </div>`;
}

function renderGcsDrawer(): string {
  if (!state.showGcsModal) return "";
  return `
  <div class="drawer-backdrop" id="backdrop-gcs">
    <div class="drawer">
      <div class="row" style="justify-content:space-between">
        <strong>🗄️ 挂载 GCS 存储桶 (gcsfuse)</strong>
        <button class="btn-sm" id="btn-close-gcs">关闭</button>
      </div>
      <div class="muted">目标实例：<span class="mono">${esc(state.gcsTargetInstance)}</span> (${esc(state.gcsTargetZone)})。自动在 VM 上安装官方 <code>gcsfuse</code> 并挂载，无需上传长期密钥。</div>
      ${state.gcsBuckets.length > 0 ? `
        <div class="col">
          <label class="muted">从当前项目存储桶选择：</label>
          <select id="sel-gcs-bucket">
            <option value="">-- 选择存储桶 --</option>
            ${state.gcsBuckets.map((b) => `<option value="${esc(b.name)}" ${b.name === state.gcsBucketInput ? "selected" : ""}>${esc(b.name)} (${esc(b.location)})</option>`).join("")}
          </select>
        </div>
      ` : ""}
      <div class="col"><label class="muted">存储桶名称（不含 gs://）</label><input id="inp-gcs-bucket" placeholder="my-render-assets" value="${esc(state.gcsBucketInput)}" /></div>
      <div class="col"><label class="muted">VM 挂载路径</label><input id="inp-gcs-path" value="${esc(state.gcsMountPath)}" /></div>
      <label class="row"><input type="checkbox" id="chk-gcs-ro" ${state.gcsReadOnly ? "checked" : ""} /> 只读挂载 (read-only)</label>
      <div class="row">
        <button class="btn-primary grow" id="btn-confirm-mount-gcs" ${state.busy ? "disabled" : ""}>确认挂载</button>
      </div>
    </div>
  </div>`;
}

function renderAccountsDrawer(snap: Snapshot): string {
  if (!state.showAccounts) return "";
  return `
  <div class="drawer-backdrop" id="backdrop-accounts">
    <div class="drawer">
      <div class="row" style="justify-content:space-between">
        <strong>👥 Google Cloud 账号管理</strong>
        <button class="btn-sm" id="btn-close-accounts">关闭</button>
      </div>
      <div class="col">
        ${snap.accounts.items.map((a) => `
          <div class="stat-box">
            <div class="row" style="justify-content:space-between">
              <div><strong>${esc(a.label || a.email)}</strong><div class="muted">${esc(a.email)} · ${esc(a.project_id || "未选项目")}</div></div>
              ${a.active ? `<span class="pill pill-running">当前</span>` : `<button class="btn-sm btn-primary" data-switch-acct="${esc(a.id)}">切换</button>`}
            </div>
          </div>
        `).join("")}
      </div>
      <button class="btn-primary" id="btn-add-account">+ 添加新的 Google Cloud 账号 / 密钥</button>
    </div>
  </div>`;
}

function render() {
  const root = document.getElementById("app");
  if (!root) return;
  const snap = state.snapshot;
  if (!snap) {
    root.innerHTML = `<div class="wrap"><div class="card">正在加载 GCP Compute Monitor...</div></div>`;
    return;
  }

  if (!snap.authenticated) {
    root.innerHTML = renderOnboarding(snap) + (state.toast ? `<div class="toast ${state.toast.kind}">${esc(state.toast.msg)}</div>` : "");
    bindEvents(snap);
    return;
  }

  root.innerHTML = `
  <div class="wrap">
    <div class="topbar">
      <div class="row">
        <div class="brand">☁️ GCP Compute Monitor <span class="brand-badge">${esc(snap.project_id || "未选项目")}</span></div>
        <div class="tabs">
          <button class="tab-btn ${state.tab === "overview" ? "active" : ""}" data-tab="overview">算力与赠金</button>
          <button class="tab-btn ${state.tab === "console" ? "active" : ""}" data-tab="console">SSH 控制台 & 文件</button>
        </div>
      </div>
      <div class="toolbar">
        <button class="btn-sm" id="btn-accounts">${esc(snap.account_label || snap.email || "账号")}</button>
        <button class="btn-sm" id="btn-refresh" ${state.busy ? "disabled" : ""}>${state.busy ? "刷新中..." : "刷新"}</button>
        <button class="btn-sm" id="btn-settings">⚙️</button>
      </div>
    </div>
    ${state.tab === "overview" ? renderOverview(snap) : renderConsole(snap)}
  </div>
  ${renderSettingsDrawer(snap)}
  ${renderGcsDrawer()}
  ${renderAccountsDrawer(snap)}
  ${state.toast ? `<div class="toast ${state.toast.kind}">${esc(state.toast.msg)}</div>` : ""}`;

  bindEvents(snap);
}

function bindEvents(snap: Snapshot) {
  document.querySelectorAll<HTMLElement>("[data-authmode]").forEach((el) => {
    el.onclick = () => {
      state.authMode = el.dataset.authmode as any;
      render();
    };
  });

  document.getElementById("btn-open-sa-console")?.addEventListener("click", () => {
    void app.openLink({ url: "https://console.cloud.google.com/iam-admin/serviceaccounts" });
  });

  document.getElementById("btn-save-sa")?.addEventListener("click", async () => {
    const jsonEl = document.getElementById("sa-json") as HTMLTextAreaElement;
    const lblEl = document.getElementById("sa-label") as HTMLInputElement;
    state.saInput = jsonEl?.value || "";
    state.saLabel = lblEl?.value || "";
    if (!state.saInput.trim()) return showToast("请粘贴 Service Account JSON 或文件路径", "error");
    state.busy = true;
    render();
    try {
      const res = await callTool<any>("app_save_service_account", { json_text: state.saInput, label: state.saLabel });
      applySnapshot(res.snapshot);
      showToast("Service Account 连接成功", "success");
    } catch (e: any) {
      showToast(e.message, "error");
    } finally {
      state.busy = false;
      render();
    }
  });

  document.getElementById("btn-begin-oauth")?.addEventListener("click", async () => {
    const cliEl = document.getElementById("oauth-client") as HTMLTextAreaElement;
    const lblEl = document.getElementById("oauth-label") as HTMLInputElement;
    state.oauthClientInput = cliEl?.value || "";
    state.oauthLabel = lblEl?.value || "";
    state.busy = true;
    render();
    try {
      const res = await callTool<any>("app_begin_oauth", { client_json: state.oauthClientInput, label: state.oauthLabel });
      state.oauthUrl = res.auth_url;
      await app.openLink({ url: res.auth_url });
      render();
    } catch (e: any) {
      showToast(e.message, "error");
    } finally {
      state.busy = false;
      render();
    }
  });

  document.getElementById("btn-reopen-oauth")?.addEventListener("click", () => {
    if (state.oauthUrl) void app.openLink({ url: state.oauthUrl });
  });

  document.getElementById("btn-complete-oauth")?.addEventListener("click", async () => {
    const codeEl = document.getElementById("oauth-code") as HTMLInputElement;
    state.oauthCode = codeEl?.value || "";
    state.busy = true;
    render();
    try {
      const res = await callTool<any>("app_complete_oauth", { code_or_url: state.oauthCode });
      state.oauthUrl = "";
      state.oauthCode = "";
      applySnapshot(res.snapshot);
      showToast("OAuth2 登录成功", "success");
    } catch (e: any) {
      showToast(e.message, "error");
    } finally {
      state.busy = false;
      render();
    }
  });

  document.getElementById("btn-import-adc")?.addEventListener("click", async () => {
    state.busy = true;
    render();
    try {
      const res = await callTool<any>("app_import_adc", {});
      applySnapshot(res.snapshot);
      showToast("ADC 凭据导入成功", "success");
    } catch (e: any) {
      showToast(e.message, "error");
    } finally {
      state.busy = false;
      render();
    }
  });

  document.querySelectorAll<HTMLElement>("[data-tab]").forEach((el) => {
    el.onclick = () => {
      state.tab = el.dataset.tab as any;
      render();
      if (state.tab === "console" && state.consoleInstance) void loadFiles();
    };
  });

  document.getElementById("btn-refresh")?.addEventListener("click", () => void refreshStatus(false));
  document.getElementById("btn-settings")?.addEventListener("click", openSettings);
  document.getElementById("btn-accounts")?.addEventListener("click", () => { state.showAccounts = true; render(); });
  document.getElementById("btn-close-settings")?.addEventListener("click", () => { state.showSettings = false; render(); });
  document.getElementById("btn-close-accounts")?.addEventListener("click", () => { state.showAccounts = false; render(); });

  document.getElementById("sel-project")?.addEventListener("change", async (ev) => {
    const pid = (ev.target as HTMLSelectElement).value;
    state.busy = true;
    render();
    try {
      applySnapshot(await callTool<Snapshot>("app_select_project_zone", { project_id: pid }));
    } catch (e: any) {
      showToast(e.message, "error");
    } finally {
      state.busy = false;
      render();
    }
  });

  document.getElementById("btn-apply-project")?.addEventListener("click", async () => {
    const inp = document.getElementById("input-project-manual") as HTMLInputElement;
    const pid = inp?.value.trim() || "";
    if (!pid) return;
    state.manualProjectId = pid;
    state.busy = true;
    render();
    try {
      applySnapshot(await callTool<Snapshot>("app_select_project_zone", { project_id: pid }));
      showToast(`已切换项目 ${pid}`, "success");
    } catch (e: any) {
      showToast(e.message, "error");
    } finally {
      state.busy = false;
      render();
    }
  });

  document.getElementById("sel-zone")?.addEventListener("change", async (ev) => {
    const z = (ev.target as HTMLSelectElement).value;
    state.createZone = z;
    try {
      applySnapshot(await callTool<Snapshot>("app_select_project_zone", { zone: z }));
    } catch (e: any) {
      showToast(e.message, "error");
    }
  });

  document.getElementById("btn-enable-api")?.addEventListener("click", async () => {
    state.busy = true;
    render();
    try {
      applySnapshot(await callTool<Snapshot>("app_select_project_zone", { project_id: snap.project_id, enable_api: true }));
      showToast("Compute Engine API 已启用", "success");
    } catch (e: any) {
      showToast(e.message, "error");
    } finally {
      state.busy = false;
      render();
    }
  });

  document.getElementById("btn-open-compute-api")?.addEventListener("click", () => {
    void app.openLink({
      url: `https://console.cloud.google.com/apis/library/compute.googleapis.com?project=${encodeURIComponent(snap.project_id)}`,
    });
  });

  document.getElementById("btn-enable-billing-api")?.addEventListener("click", async () => {
    state.busy = true;
    render();
    try {
      applySnapshot(await callTool<Snapshot>("app_select_project_zone", { project_id: snap.project_id, enable_billing_api: true }));
      showToast("Cloud Billing API 已启用", "success");
    } catch (e: any) {
      showToast(e.message, "error");
    } finally {
      state.busy = false;
      render();
    }
  });

  document.getElementById("btn-open-billing-api")?.addEventListener("click", () => {
    void app.openLink({
      url: `https://console.cloud.google.com/apis/library/cloudbilling.googleapis.com?project=${encodeURIComponent(snap.project_id)}`,
    });
  });

  document.getElementById("btn-toggle-create")?.addEventListener("click", () => {
    state.showCreate = !state.showCreate;
    render();
  });

  document.getElementById("chk-spot")?.addEventListener("change", (ev) => {
    state.createSpot = (ev.target as HTMLInputElement).checked;
    render();
  });

  document.querySelectorAll<HTMLElement>("[data-preset]").forEach((el) => {
    el.onclick = () => {
      state.createPreset = el.dataset.preset || "cpu-render-8";
      render();
    };
  });

  document.getElementById("btn-confirm-create")?.addEventListener("click", async () => {
    state.createName = (document.getElementById("inp-create-name") as HTMLInputElement)?.value || "";
    state.createZone = (document.getElementById("inp-create-zone") as HTMLInputElement)?.value || snap.zone;
    state.createDiskGb = Number((document.getElementById("inp-create-disk") as HTMLInputElement)?.value || 50);
    state.createMaxRunMin = Number((document.getElementById("inp-create-maxrun") as HTMLInputElement)?.value || 180);
    state.createPkgBlender = (document.getElementById("chk-pkg-blender") as HTMLInputElement)?.checked || false;
    state.createPkgFfmpeg = (document.getElementById("chk-pkg-ffmpeg") as HTMLInputElement)?.checked || false;
    state.createPkgDocker = (document.getElementById("chk-pkg-docker") as HTMLInputElement)?.checked || false;
    state.createGcsScope = (document.getElementById("chk-gcs-scope") as HTMLInputElement)?.checked || false;
    const pkgs = [
      ...(state.createPkgBlender ? ["blender"] : []),
      ...(state.createPkgFfmpeg ? ["ffmpeg"] : []),
      ...(state.createPkgDocker ? ["docker.io"] : []),
    ];
    state.busy = true;
    render();
    try {
      const res = await callTool<any>("app_create_instance", {
        preset: state.createPreset,
        name: state.createName,
        zone: state.createZone,
        spot: state.createSpot,
        disk_size_gb: state.createDiskGb,
        max_run_minutes: state.createMaxRunMin,
        startup_packages: pkgs.length ? pkgs : null,
        enable_gcs_scope: state.createGcsScope,
      });
      state.showCreate = false;
      applySnapshot(res.snapshot);
      showToast(`实例 ${res.created?.name} 已就绪`, "success");
    } catch (e: any) {
      showToast(e.message, "error");
    } finally {
      state.busy = false;
      render();
    }
  });

  document.querySelectorAll<HTMLElement>("[data-inst-action]").forEach((el) => {
    el.onclick = async () => {
      const action = el.dataset.instAction!;
      const name = el.dataset.name!;
      const zone = el.dataset.zone!;
      state.busy = true;
      render();
      try {
        applySnapshot(await callTool<Snapshot>("app_instance_action", { action, instance: name, zone }));
        showToast(`实例 ${name} 操作完成 (${action})`, "success");
      } catch (e: any) {
        showToast(e.message, "error");
      } finally {
        state.busy = false;
        render();
      }
    };
  });

  document.querySelectorAll<HTMLElement>("[data-open-console]").forEach((el) => {
    el.onclick = () => {
      state.consoleInstance = el.dataset.openConsole || "";
      state.consoleZone = el.dataset.zone || "";
      state.tab = "console";
      render();
      void loadFiles();
    };
  });

  document.querySelectorAll<HTMLElement>("[data-open-gcs-files]").forEach((el) => {
    el.onclick = () => {
      state.consoleInstance = el.dataset.openGcsFiles || "";
      state.consoleZone = el.dataset.zone || "";
      state.remotePath = el.dataset.path || "/mnt/gcs";
      state.tab = "console";
      render();
      void loadFiles(state.remotePath);
    };
  });

  document.querySelectorAll<HTMLElement>("[data-open-gcs-modal]").forEach((el) => {
    el.onclick = async () => {
      state.gcsTargetInstance = el.dataset.openGcsModal || "";
      state.gcsTargetZone = el.dataset.zone || "";
      state.showGcsModal = true;
      render();
      try {
        const res = await callTool<any>("app_list_gcs_buckets", {});
        state.gcsBuckets = res.buckets || [];
        if (state.gcsBuckets.length > 0 && !state.gcsBucketInput) {
          state.gcsBucketInput = state.gcsBuckets[0].name;
        }
        render();
      } catch (e: any) {
        showToast(e.message || "读取存储桶列表失败，可手动输入桶名", "info");
      }
    };
  });

  document.querySelectorAll<HTMLElement>("[data-unmount-gcs]").forEach((el) => {
    el.onclick = async () => {
      state.busy = true;
      render();
      try {
        applySnapshot(await callTool<Snapshot>("app_unmount_gcs", {
          mount_path: el.dataset.path || "/mnt/gcs",
          instance: el.dataset.unmountGcs || "",
          zone: el.dataset.zone || "",
        }));
        showToast("已卸载 GCS 存储桶", "success");
      } catch (e: any) {
        showToast(e.message, "error");
      } finally {
        state.busy = false;
        render();
      }
    };
  });

  document.getElementById("btn-close-gcs")?.addEventListener("click", () => {
    state.showGcsModal = false;
    render();
  });

  document.getElementById("sel-gcs-bucket")?.addEventListener("change", (ev) => {
    const val = (ev.target as HTMLSelectElement).value;
    if (val) {
      state.gcsBucketInput = val;
      const inp = document.getElementById("inp-gcs-bucket") as HTMLInputElement;
      if (inp) inp.value = val;
    }
  });

  document.getElementById("btn-confirm-mount-gcs")?.addEventListener("click", async () => {
    state.gcsBucketInput = (document.getElementById("inp-gcs-bucket") as HTMLInputElement)?.value.trim() || "";
    state.gcsMountPath = (document.getElementById("inp-gcs-path") as HTMLInputElement)?.value.trim() || "/mnt/gcs";
    state.gcsReadOnly = (document.getElementById("chk-gcs-ro") as HTMLInputElement)?.checked || false;
    if (!state.gcsBucketInput) return showToast("请输入或选择 GCS 存储桶名称", "error");
    state.busy = true;
    render();
    try {
      const res = await callTool<any>("app_mount_gcs", {
        bucket: state.gcsBucketInput,
        mount_path: state.gcsMountPath,
        read_only: state.gcsReadOnly,
        instance: state.gcsTargetInstance,
        zone: state.gcsTargetZone,
      });
      state.showGcsModal = false;
      applySnapshot(res.snapshot);
      showToast(`已挂载 gs://${state.gcsBucketInput} 到 ${state.gcsMountPath}`, "success");
    } catch (e: any) {
      showToast(e.message, "error");
    } finally {
      state.busy = false;
      render();
    }
  });

  document.getElementById("sel-console-inst")?.addEventListener("change", (ev) => {
    const [n, z] = (ev.target as HTMLSelectElement).value.split("|");
    state.consoleInstance = n || "";
    state.consoleZone = z || "";
  });

  document.querySelectorAll<HTMLElement>("[data-snippet]").forEach((el) => {
    el.onclick = () => {
      state.consoleCmd = el.dataset.snippet || "";
      render();
    };
  });

  const runConsole = async () => {
    const cmdEl = document.getElementById("txt-console-cmd") as HTMLTextAreaElement;
    const cwdEl = document.getElementById("inp-console-cwd") as HTMLInputElement;
    state.consoleCmd = cmdEl?.value || "";
    state.consoleCwd = cwdEl?.value || "~/workspace";
    if (!state.consoleCmd.trim()) return;
    try {
      const res = await callTool<any>("app_start_console_job", {
        command: state.consoleCmd,
        instance: state.consoleInstance,
        zone: state.consoleZone,
        cwd: state.consoleCwd,
      });
      state.activeJobId = res.job.job_id;
      state.consoleInstance = res.instance?.name || state.consoleInstance;
      state.consoleZone = res.instance?.zone || state.consoleZone;
      state.jobStatus = "running";
      state.jobStdout = "";
      state.jobStderr = "";
      render();
      await runJobPolling(res.job.job_id);
    } catch (e: any) {
      showToast(e.message, "error");
    }
  };

  document.getElementById("btn-run-console")?.addEventListener("click", () => void runConsole());
  document.getElementById("txt-console-cmd")?.addEventListener("keydown", (ev) => {
    if (ev.ctrlKey && ev.key === "Enter") {
      ev.preventDefault();
      void runConsole();
    }
  });

  document.getElementById("btn-interrupt-job")?.addEventListener("click", async () => {
    if (state.activeJobId) await callTool("app_interrupt_console_job", { job_id: state.activeJobId });
  });

  document.getElementById("btn-ls-remote")?.addEventListener("click", () => {
    const p = (document.getElementById("inp-remote-path") as HTMLInputElement)?.value || "~";
    void loadFiles(p);
  });

  document.querySelectorAll<HTMLElement>("[data-cd]").forEach((el) => {
    el.onclick = (ev) => {
      ev.preventDefault();
      void loadFiles(el.dataset.cd!);
    };
  });

  document.getElementById("btn-upload-path")?.addEventListener("click", async () => {
    const p = (document.getElementById("inp-local-upload") as HTMLInputElement)?.value.trim();
    if (!p) return showToast("请输入本机文件或目录路径", "error");
    state.localUploadPath = p;
    try {
      await callTool("app_upload_local_path", {
        local_path: p,
        remote_path: state.remotePath,
        instance: state.consoleInstance,
        zone: state.consoleZone,
      });
      showToast("上传完成", "success");
      await loadFiles();
    } catch (e: any) {
      showToast(e.message, "error");
    }
  });

  document.getElementById("file-upload")?.addEventListener("change", async (ev) => {
    const file = (ev.target as HTMLInputElement).files?.[0];
    if (!file) return;
    if (file.size > 20 * 1024 * 1024) return showToast("面板选文件上限 20MB，大文件请填本机路径上传", "error");
    const reader = new FileReader();
    reader.onload = async () => {
      const b64 = String(reader.result || "").split(",")[1] || "";
      try {
        await callTool("app_upload_small_file", {
          filename: file.name,
          content_base64: b64,
          remote_dir: state.remotePath,
          instance: state.consoleInstance,
          zone: state.consoleZone,
        });
        showToast(`已上传 ${file.name}`, "success");
        await loadFiles();
      } catch (e: any) {
        showToast(e.message, "error");
      }
    };
    reader.readAsDataURL(file);
  });

  document.querySelectorAll<HTMLElement>("[data-dl-remote]").forEach((el) => {
    el.onclick = async () => {
      try {
        const res = await callTool<any>("app_download_to_downloads", {
          remote_path: el.dataset.dlRemote!,
          instance: state.consoleInstance,
          zone: state.consoleZone,
        });
        showToast(`已下载到 ${res.local_path}`, "success");
      } catch (e: any) {
        showToast(e.message, "error");
      }
    };
  });

  document.querySelectorAll<HTMLElement>("[data-rm-remote]").forEach((el) => {
    el.onclick = async () => {
      try {
        await callTool("app_delete_remote_file", {
          remote_path: el.dataset.rmRemote!,
          instance: state.consoleInstance,
          zone: state.consoleZone,
        });
        showToast("已删除远端文件", "success");
        await loadFiles();
      } catch (e: any) {
        showToast(e.message, "error");
      }
    };
  });

  document.querySelectorAll<HTMLElement>("[data-refill-cmd]").forEach((el) => {
    el.onclick = () => {
      state.consoleCmd = el.dataset.refillCmd || "";
      render();
    };
  });

  document.getElementById("btn-cfg-bq")?.addEventListener("click", openSettings);
  document.getElementById("btn-sync-bq")?.addEventListener("click", async () => {
    state.busy = true;
    render();
    try {
      applySnapshot(await callTool<Snapshot>("app_sync_bigquery", {}));
      showToast("BigQuery 真实赠金消耗已同步", "success");
    } catch (e: any) {
      showToast(e.message, "error");
    } finally {
      state.busy = false;
      render();
    }
  });

  document.getElementById("link-open-bq-export")?.addEventListener("click", (ev) => {
    ev.preventDefault();
    void app.openLink({
      url: `https://console.cloud.google.com/billing/export?project=${encodeURIComponent(snap.project_id)}`,
    });
  });

  document.getElementById("set-currency")?.addEventListener("change", (ev) => {
    const newCode = (ev.target as HTMLSelectElement).value;
    const currencies = snap.currencies || [];
    const oldMeta = currencies.find((c) => c.code === state.draftCurrency);
    const newMeta = currencies.find((c) => c.code === newCode);
    state.draftCurrency = newCode;
    if (newMeta) {
      state.draftFxRate = String(newMeta.fx_per_usd);
      const curTot = Number((document.getElementById("set-credit-total") as HTMLInputElement)?.value || state.draftCreditTotal);
      if (!oldMeta || Math.abs(curTot - oldMeta.default_credit) < 1e-6) {
        state.draftCreditTotal = String(newMeta.default_credit);
      }
      const curLow = Number((document.getElementById("set-lowcredit") as HTMLInputElement)?.value || state.draftLowCreditUsd);
      if (!oldMeta || Math.abs(curLow - oldMeta.default_low_threshold) < 1e-6) {
        state.draftLowCreditUsd = String(newMeta.default_low_threshold);
      }
    }
    state.draftExpiryDate = (document.getElementById("set-expiry") as HTMLInputElement)?.value || state.draftExpiryDate;
    state.draftSpentOffset = (document.getElementById("set-spent-offset") as HTMLInputElement)?.value || state.draftSpentOffset;
    state.draftBqTable = (document.getElementById("set-bq-table") as HTMLInputElement)?.value || state.draftBqTable;
    state.draftDefaultZone = (document.getElementById("set-zone") as HTMLInputElement)?.value || state.draftDefaultZone;
    render();
  });

  const collectAndSaveSettings = async (andSyncBq = false) => {
    const updated = await callTool<Snapshot>("app_save_settings", {
      currency: (document.getElementById("set-currency") as HTMLSelectElement).value,
      fx_rate_per_usd: Number((document.getElementById("set-fx") as HTMLInputElement).value),
      credit_total: Number((document.getElementById("set-credit-total") as HTMLInputElement).value),
      credit_expiry_date: (document.getElementById("set-expiry") as HTMLInputElement).value,
      manual_spent_offset: Number((document.getElementById("set-spent-offset") as HTMLInputElement).value),
      bigquery_export_table: (document.getElementById("set-bq-table") as HTMLInputElement).value,
      default_zone: (document.getElementById("set-zone") as HTMLInputElement).value,
      poll_interval_seconds: Number((document.getElementById("set-poll") as HTMLSelectElement).value),
      default_spot: (document.getElementById("set-spot") as HTMLInputElement).checked,
      default_max_run_minutes: Number((document.getElementById("set-maxrun") as HTMLInputElement).value),
      idle_alert_minutes: Number((document.getElementById("set-idle") as HTMLInputElement).value),
      low_credit_threshold_usd: Number((document.getElementById("set-lowcredit") as HTMLInputElement).value),
      console_history_limit: Number((document.getElementById("set-histlimit") as HTMLInputElement).value),
    });
    if (andSyncBq) {
      const synced = await callTool<Snapshot>("app_sync_bigquery", {});
      state.showSettings = false;
      applySnapshot(synced);
      showToast("设置已保存并完成 BigQuery 同步", "success");
    } else {
      state.showSettings = false;
      applySnapshot(updated);
      showToast("设置已保存", "success");
    }
  };

  document.getElementById("btn-save-settings")?.addEventListener("click", async () => {
    try {
      await collectAndSaveSettings(false);
    } catch (e: any) {
      showToast(e.message, "error");
    }
  });

  document.getElementById("btn-save-and-sync-bq")?.addEventListener("click", async () => {
    try {
      await collectAndSaveSettings(true);
    } catch (e: any) {
      showToast(e.message, "error");
    }
  });

  document.getElementById("btn-clear-history")?.addEventListener("click", async () => {
    applySnapshot(await callTool<Snapshot>("app_clear_history", {}));
    showToast("历史记录已清空", "success");
  });

  document.getElementById("btn-signout")?.addEventListener("click", async () => {
    state.showSettings = false;
    applySnapshot(await callTool<Snapshot>("app_sign_out", {}));
    showToast("已退出并清除当前账号本地凭据", "info");
  });

  document.querySelectorAll<HTMLElement>("[data-switch-acct]").forEach((el) => {
    el.onclick = async () => {
      state.showAccounts = false;
      applySnapshot(await callTool<Snapshot>("app_switch_account", { account_id: el.dataset.switchAcct! }));
    };
  });

  document.getElementById("btn-add-account")?.addEventListener("click", () => {
    state.showAccounts = false;
    if (state.snapshot) {
      state.snapshot = { ...state.snapshot, authenticated: false, error: null };
      render();
    }
  });
}

// Register handlers BEFORE connect()
app.ontoolinput = () => render();
app.ontoolresult = (result: any) => {
  if (result?.structuredContent) {
    applySnapshot(result.structuredContent as Snapshot);
  }
};
app.onhostcontextchanged = (ctx: any) => {
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

async function init() {
  await app.connect();
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  if (!state.snapshot) {
    await refreshStatus(true);
  }
}

void init();
