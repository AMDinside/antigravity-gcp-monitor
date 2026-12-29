<div align="center">

<img src="assets/logo.svg" alt="GCP Compute Monitor Logo" width="88" height="88" />

<h1>GCP Compute Monitor</h1>

<p>
  <strong>面向 Antigravity 的独立 Google Cloud Compute Engine 插件与迎新赠金算力工作台</strong><br />
  <sub>免 gcloud CLI · 按需建机跑渲染/仿真 · Spot 省 70% · 多货币与 BigQuery 赠金同步 · 内置 SSH/SFTP 控制台</sub>
</p>

<p>
  <img src="https://img.shields.io/badge/version-v0.2.0-1a73e8?style=flat-square" alt="Version" />
  <img src="https://img.shields.io/badge/Antigravity-Plugin%20%2B%20MCP%20App-4285f4?style=flat-square&logo=google&logoColor=white" alt="Antigravity Plugin" />
  <img src="https://img.shields.io/badge/Python-3.12%2B-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python 3.12+" />
  <img src="https://img.shields.io/badge/managed%20by-uv-de5fe9?style=flat-square" alt="uv" />
  <img src="https://img.shields.io/badge/license-MIT-16a34a?style=flat-square" alt="MIT License" />
</p>

</div>

---

## ✨ 核心亮点

| 能力模块 | 痛点解决与体验亮点 |
| :--- | :--- |
| ⚡ **彻底脱离 `gcloud` CLI** | 纯 Python 直连 Compute Engine REST API、Service Usage、Cloud Billing 与 BigQuery API；自动生成 Ed25519 SSH 密钥并基于 `paramiko` 实现 SSH/SFTP 命令执行与目录同步 |
| 💰 **迎新赠金与到期日看板** | 追踪 90 天迎新赠金余额、到期倒计时、每日推荐可用预算与实时每小时烧钱速率，内置 `rules/AGENTS.md` 成本守卫规则 |
| 💴 **多货币支持（含日区 `JPY`）** | 原生支持 `JPY (¥)`、`USD ($)`、`EUR (€)`、`GBP (£)`、`TWD (NT$)`、`HKD (HK$)`、`SGD (S$)`、`KRW (₩)`、`CNY (¥)` 与自定义汇率 |
| 📊 **BigQuery 账单自动同步** | 对接 Google Cloud 标准使用费用导出表（`gcp_billing_export_v1_*`），自动汇总 `PROMOTION` 赠金真实抵扣额并防止与本地实时计费重复扣减 |
| 🎬 **专为渲染 / 仿真优化** | 提供 `run_gcp_workload` 一条龙工具（自动建机 → 上传工程 → 预装 Blender/FFmpeg/Docker → 运行 → 回传输出 → 自动停机/删机），支持 CPU 高核（`n2` / `c3` / `c2`）与 GPU（`T4` / `L4` / `A100`） |
| 🛡️ **防忘关机三重保险** | 默认优先 Spot 抢占式（省约 70%）；支持 GCE 原生 `maxRunDuration` 定时自动停机；支持空闲超时顶部预警与一键停机/彻底删除 |
| 🔐 **本地加密凭据隔离** | 支持 **Service Account JSON**、**OAuth2 桌面客户端** 与 **gcloud ADC** 三种登录方式；使用 OS 凭据管理器保存 Fernet 主密钥，加密存储凭据于 `${PLUGIN_DATA}` |
| 🗄️ **一键挂载 GCS 存储桶 (`gcsfuse`)** | 新增 `list_gcp_buckets` / `mount_gcp_storage` / `unmount_gcp_storage` 与实例卡片「挂载 GCS」按钮，自动安装官方 `gcsfuse` 将存储桶挂载至 `/mnt/gcs`，无需上传长期密钥 |
| 🌐 **Keep-Alive 连接池与抗断连重试** | 按账号复用 `AuthorizedSession`（凭证更新/退出时自动清理），只读接口遇 `SSLEOFError` / 代理抖动自动轮换连接并限时重试，HTTP 401/403 不浪费重试，并将底层 TLS 堆栈转为简明中文诊断 |
| ✅ **建机前硬件兼容与配额校验** | `c3-*` 自动切换 `pd-ssd` 系统盘、`g2-*` / `a2-*` 专属加速器家族自动规范化避免 HTTP 400；新增 `cpu-c2-8` / `cpu-c2d-16` 并在建机卡片实时标注配额状态与 `Spot=0` 提示 |

---

## 📦 快速安装

> **环境要求**：已安装 [Antigravity](https://antigravity.google/) 与 [`uv`](https://docs.astral.sh/uv/getting-started/installation/)。仓库已预构建 `ui/dist/dashboard.html`，普通用户**无需安装 Node.js 或 `gcloud` CLI**。

### Windows (PowerShell)
```powershell
git clone https://github.com/AMDinside/antigravity-gcp-monitor.git "$HOME\.gemini\config\plugins\gcp-monitor"
uv --directory "$HOME\.gemini\config\plugins\gcp-monitor\server" sync
```

### macOS / Linux
```bash
git clone https://github.com/AMDinside/antigravity-gcp-monitor.git ~/.gemini/config/plugins/gcp-monitor
uv --directory ~/.gemini/config/plugins/gcp-monitor/server sync
```

安装后重启 Antigravity，从左侧边栏或右侧 `+` 菜单打开 **GCP Compute**，在面板粘贴 **Service Account JSON**（或选择 OAuth2 / ADC）即可开始使用。

---

## 🧰 内置 MCP 工具一览

- **监控与赠金**：`open_gcp_monitor`、`get_gcp_status`、`set_credit_config`、`sync_gcp_credits_from_bigquery`、`get_gcp_console_url`
- **渲染与仿真执行**：`run_gcp_workload`、`run_gcp_shell`、`run_gcp_python`
- **文件同步 (SFTP) 与 GCS 存储**：`gcp_list_files`、`gcp_upload_file`、`gcp_download_file`、`gcp_delete_file`、`list_gcp_buckets`、`mount_gcp_storage`、`unmount_gcp_storage`
- **实例生命周期**：`create_gcp_instance`、`inspect_gcp_instance`、`start_gcp_instance`、`stop_gcp_instance`、`delete_gcp_instance`

---

## 🛠️ 二次开发

构建前端单文件 MCP App (`ui/dist/dashboard.html`)：
```bash
cd ui
npm ci
npm run build
```

运行后端单元测试：
```bash
cd server
uv sync --extra dev
uv run pytest -v
```
