# Agent 自动安装指南

适用于 Antigravity 以及其他可执行本地命令的编码 Agent。安装过程全程在本地完成，不改动 Antigravity 安装包，不修改其他插件、账号配置或聊天记录。

## 目标安装路径

必须安装到标准简短目录名 **`gcp-monitor`**（避免过长目录名触达 MCP 工具 64 字符上限）：

- **Windows (PowerShell)**：`"$HOME\.gemini\config\plugins\gcp-monitor"`（Windows PowerShell 5.1 不会为外部命令展开 `~`，请使用 `$HOME` 或 `$env:USERPROFILE`）
- **macOS / Linux**：`~/.gemini/config/plugins/gcp-monitor`

## 安装步骤

### 1. 检查运行环境（`uv`）

执行 `uv --version` 检查是否已安装 [`uv`](https://docs.astral.sh/uv/)（本插件已预构建 `ui/dist/dashboard.html`，**不需要 Node.js**，也不需要本地 `gcloud` CLI）。

若未安装 `uv`：
- **Windows (PowerShell)**：
  ```powershell
  powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
  $env:Path = "$HOME\.local\bin;$env:Path"
  uv --version
  ```
- **macOS / Linux**：
  ```sh
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
  uv --version
  ```

### 2. 下载或更新插件文件

- **Windows (PowerShell)**：
  ```powershell
  New-Item -ItemType Directory -Force "$HOME\.gemini\config\plugins" | Out-Null
  git clone https://github.com/AMDinside/antigravity-gcp-monitor.git "$HOME\.gemini\config\plugins\gcp-monitor"
  ```
- **macOS / Linux**：
  ```sh
  mkdir -p ~/.gemini/config/plugins
  git clone https://github.com/AMDinside/antigravity-gcp-monitor.git ~/.gemini/config/plugins/gcp-monitor
  ```

### 3. 预热 Python 依赖环境

- **Windows (PowerShell)**：
  ```powershell
  uv --directory "$HOME\.gemini\config\plugins\gcp-monitor\server" sync
  ```
- **macOS / Linux**：
  ```sh
  uv --directory ~/.gemini/config/plugins/gcp-monitor/server sync
  ```

### 4. 离线冒烟校验

- **Windows (PowerShell)**：
  ```powershell
  uv --directory "$HOME\.gemini\config\plugins\gcp-monitor\server" run python -c "import json, pathlib, server; root=pathlib.Path(server.PLUGIN_ROOT); m=json.loads((root/'plugin.json').read_text(encoding='utf-8')); assert m['name']=='gcp-monitor' and (root/'mcp_config.json').exists() and (root/'ui/dist/dashboard.html').exists(); print('OK', m['version'])"
  ```
- **macOS / Linux**：
  ```sh
  uv --directory ~/.gemini/config/plugins/gcp-monitor/server run python -c "import json, pathlib, server; root=pathlib.Path(server.PLUGIN_ROOT); m=json.loads((root/'plugin.json').read_text(encoding='utf-8')); assert m['name']=='gcp-monitor' and (root/'mcp_config.json').exists() and (root/'ui/dist/dashboard.html').exists(); print('OK', m['version'])"
  ```

确认输出 `OK <版本号>` 且退出码为 `0` 后，提醒用户重启 Antigravity 并在面板连接 GCP Service Account / OAuth2 / ADC。
