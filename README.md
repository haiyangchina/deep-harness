# deep-harness v1.2.2

deep-harness 是可在本机或服务器运行的 Python Agent 宿主，提供 CLI、Windows 桌面端、免登录浏览器工作台和 REST/SSE API。CLI 默认使用本机 Ollama 的 `qwen3.5:9b`。各入口复用统一的会话授权、审批、回执和恢复机制。

- [系统架构与技术实现](ARCHITECTURE.md)
- [Web 接口与业务扩展](IMPLEMENTATION_SPEC.md)
- [Windows 桌面端](desktop/README.md)
- [开发状态](DEVELOPMENT.md)
- [免登录服务器部署](deploy/README.md)

## 运行

使用专用 `deep-harness` Conda Python 3.12 环境。Windows 下先准备环境，再按需启动桌面端。

项目有几种启动方式，取决于你想用哪个入口：

## 1. 首次准备环境（Windows PowerShell）

```powershell
.\scripts\bootstrap.ps1
```

会创建专用 `deep-harness` Conda 环境（Python 3.12）。

## 2. 桌面端

```powershell
.\scripts\start-desktop.ps1
```

后续启动可跳过依赖安装：

```powershell
.\scripts\start-desktop.ps1 -SkipInstall
```

手动方式：

```powershell
conda activate deep-harness
cd desktop
npm ci
npm start
```

启动后在桌面里选择 Python、工作目录、状态目录和 Profile。默认模型是本机 Ollama 的 `qwen3.5:9b`。

## 3. CLI

```powershell
conda activate deep-harness
deep-harness --state-dir .state --workspace . repl
```

单次提问：

```powershell
deep-harness --state-dir .state --workspace . chat "分析这个项目" --harness research
```

离线诊断（不依赖在线模型）：

```powershell
deep-harness --state-dir .state --workspace . --provider diagnostic chat "/read README.md"
```

## 4. REST 服务

```powershell
deep-harness --state-dir .state --workspace . serve
```

Bearer token 会保存在状态目录的 `operator.token`。

## 5. 浏览器工作台

先在 `desktop/` 构建前端：

```powershell
cd desktop
npm run build
cd ..
```

然后从仓库根目录启动：

```powershell
deep-harness --state-dir .state/web web --instance-config examples/instance.yaml
```

浏览器访问 `http://127.0.0.1:8765`。


桌面端启动时选择 Python、工作区、状态目录和 Profile。CLI 使用同一个 Python 环境。为不同工作区使用独立的状态目录。程序初始化空目录，使用现行数据库结构和会话契约。

桌面侧边栏的「项目」可以记住多个本机目录。「新增项目」打开系统文件夹选择器，并为新目录分配独立 Profile。切换项目会切换会话和任务列表，已启动的其他项目仍可继续运行。

```powershell
conda activate deep-harness
deep-harness --state-dir .state --workspace . repl
deep-harness --state-dir .state --workspace . chat "分析这个项目" --harness research
deep-harness --state-dir .state --workspace . chat --image screenshot.png "解释截图中的错误"
deep-harness --state-dir .state --workspace . chat --image screenshot.jpg
deep-harness --state-dir .state --workspace . repl --harness coding
deep-harness --state-dir .state --workspace . diff SESSION_ID ADMISSION_ID
deep-harness --state-dir .state --workspace . delivery SESSION_ID
deep-harness --state-dir .state --workspace . --provider diagnostic chat "/read README.md"
deep-harness --help
```

所有新会话统一使用 `unified` 档位与 Deep Agents，默认授予全部内置工具（文件读写、命令、联网、符号地图、子 Agent 等）。不再有任务类型选择，也不再有只读研究档位：安全边界由批准模式与路径权限承担，而不是靠隐藏工具。`general` 仅作为离线诊断后端（无 LangChain 聊天模型）的 Standard 逃生口保留，不再出现在桌面 UI；`--harness` 与 `--read-only` 仅作为兼容别名保留（前者归一化到 `unified`，后者为无操作）。工具集在创建会话时固定为全集，模型按任务自行选择使用。

调查与审查子 Agent 仍按 `research`/`coding`/`review` 类型收敛各自的工具与回传契约，承担修改的子 Agent 同步执行并继承父任务的审批、预算和工作区。模型在验收命令上设置 `purpose=verify`，宿主记录退出码和命令执行前后所观察到的文件版本。桌面可逐文件查看本轮差异，CLI 的 `diff` 可输出保存的文本差异。

本地新建编码任务默认使用当前项目目录，分析和修改可在同一会话完成。并行开发时可在桌面新建会话选择隔离方式，或使用 `--workspace-mode worktree|copy|auto`。Git 工作树从已有提交创建，当前未提交改动留在源目录。项目副本带入工作区中可观测的未提交改动。`auto` 在仓库根目录有可用提交时选择 worktree，否则使用项目副本。可用 `--verify-command "命令"` 指定验收命令。只有该命令在任务根目录执行并与当前版本匹配，才会得到通过状态。

在桌面报告中打开「审查任务交付」，或用 CLI 的 `delivery SESSION_ID` 预览整个任务的变更。应用、撤销和清理时，CLI 需要提供 `--action apply|undo|discard --revision REVISION`。源文件变化时交付会停在冲突。未知的交付结果可以用 `--action reconcile` 核对。工作区清理后仍可按交付回执撤销已应用的变更。

桌面编码任务支持在安全边界暂停并继续，也可以从「开发进程」手动启动本地 watch 或开发服务、查看输出和停止进程。CLI 的 `process SESSION_ID --command "命令" --request-id ID` 会保留当前 Profile owner，直到进程退出或用户中断。

### 从编辑器发起任务

用 `--focus` 和 `--focus-line` 把当前文件和行号交给 Coding Agent。入口会校验文件位于工作区内。Agent 通过原有工具读取文件。VS Code 可将 [任务模板](examples/vscode-coding-tasks.json) 复制到工作区的 `.vscode/tasks.json`。让 VS Code 从专用 Conda 环境找到 `deep-harness`，打开目标文件，再运行 `deep-harness: coding task at cursor`。模板使用工作区下的 `.state/editor`。

```powershell
deep-harness --state-dir .state --workspace . chat --harness coding --workspace-mode worktree --focus src/main.py --focus-line 42 "检查这里的边界条件并修复"
```

CLI 回传会话、输入和审批信息。从同一个工作区、状态目录及 Profile 调用 `approve` 继续，使用 `diff` 查看本轮差异，使用 `delivery` 查看或应用整个隔离任务的改动。

## 能力与权限

| 类别 | 工具 |
| --- | --- |
| 文件读取与检索 | `read`、`list_files`、`read_files`、`search_files`、`symbols`、`repo_map`、`code_navigation`、`context_pack` |
| 文件写入与编辑 | `write`、`write_output`、`edit`、`apply_patch` |
| 本机命令 | `terminal` |
| 联网研究 | `web_search`、`web_fetch`、`web_extract`、`web_research` |
| 上下文与任务 | `load_skill`、`task_plan` |
| 显式扩展 | `save_memory`、`delegate_task`、`check_delegation`、`merge_delegations`、已配置 MCP 工具 |

`ask` 对有风险的操作逐项确认。默认采用该模式。`auto` 允许同一次输入内复用工作区写入或终端批准，敏感路径、工作区外、联网和持久状态写入仍逐项审批。`full` 需要显式风险确认，只对会话已有授权生效。文件工具拒绝直接读取宿主状态目录，Shell 以当前系统用户权限运行。MCP 服务的实际行为由对应服务决定。

上下文由 `kernel-v3` 策略内核按 L0–L4 压缩漏斗管理：L1 骨架化与 L2 证据账本为请求期投影，L3 整轮归档与 L4 重置在单个事务中持久化 `context_heads` / `context_archives` / `context_compactions`。静态前缀按摘要指纹复用，`context.compact` 事件记录缓存与预算观测。CLI 提供 `context` / `compact` 子命令，REST 提供会话 `context`、`compact`、`continue`、`task` 与 `schedules` 端点。

`read` 返回内容、SHA-256 和行列游标。`write_output` 用于生成报告、分析、架构图等交付物：模型只提供语义名称与内容，宿主按 `outputs/<slug>-<YYYYMMDD-HHMMSS>.<ext>` 落盘，文件名由宿主生成时间戳且永不覆盖已有文件，无需 `expected_sha256`（同秒冲突追加 `-2`、`-3`）。`write` 覆盖已有文件时仍须提供基线哈希。`edit` 支持唯一文本匹配并保留其余内容。多文件补丁应用前检查全部基线，逐文件记录写入。`terminal` 不再暴露 shell 选择参数：会话创建时按执行作用域冻结 `ShellContract`（本地 Windows 为 PowerShell 7 或 Windows PowerShell 5.1，本地 POSIX 为 Bash，服务端沙箱始终为 POSIX），并据此生成系统提示、工具描述与执行 argv；失败时对明显的方言错配追加可操作 `hint`。限制时间和输出并清理受管进程树。

联网研究并发检索、去重、补抓正文并返回带来源的证据包。Python 管理权限、时间预算和外层回退，Pi 搜索工作进程管理其供应商路由。默认直接抓取只允许公网地址。抓取证据按不可信内容处理。

联网配置位于 `server.yaml` 的 `web` 段。默认 Pi 优先使用 Exa 和 Parallel，再由 Python 尝试可用的外层后端。独立 CLI 可用 `conda run --no-capture-output -n deep-harness python scripts/build_pi_worker.py` 构建搜索工作进程。外部 MCP 服务由 Profile 的 `mcp.toml` 定义，`mcp-list` 可查看工具标识，`--mcp-tool` 显式授予单个工具。

## 会话和任务

Profile 持久绑定一个工作区，同时持有一个执行 owner。每条输入有独立 admission 和幂等提交 ID。审批决定与派发回执持久化，已派发且结果未知的工具需要人工对账。业务和图状态分别存储于 `business.db` 和 `checkpoints.db`。完整 Profile 可归档，再还原至未使用的 Profile。

CLI 的 `sessions`、`inspect` 和 `usage` 用于查看状态，`approve` 用于提交决定，`fork` 从连续已完成的对话轮次建立新会话。长任务阶段有独立会话与预算，可配置最终验收命令。桌面提供进度、审批和回执界面。

## 配置和 API

`src/deep_harness/server.yaml` 提供公共默认值。`DEEP_HARNESS_SERVER_CONFIG` 可加载部署级 YAML，`--config` 可加载启动级 YAML 或 TOML。供应商凭据从环境读取。

`deep-harness --state-dir .state --workspace . serve` 启动回环 REST 服务，Bearer token 保存在状态目录的 `operator.token`。桌面与 Web 使用 `/api/v1/workspaces/{workspace_id}`，能力清单位于该前缀下的 `/capabilities`。旧 `/profiles/{profile}` 仍可用于已有本机客户端。事件支持游标分页及 SSE。[接口说明](IMPLEMENTATION_SPEC.md)

## 免登录 Web 与业务扩展

在 `desktop/` 运行 `npm run build` 后，从仓库根目录启动：

```powershell
deep-harness --state-dir .state/web web --instance-config examples/instance.yaml
```

浏览器访问 `http://127.0.0.1:8765`，使用与 Electron 相同的工作台，可选择服务器配置的工作区、模型、Agent 和工作流。服务器实例以单进程运行并使用自己的 SQLite 状态目录。远程客户端通过可信网络连接，访问同一实例的用户共享会话、审批和产物。

本机 Web 工作台可用「新增项目」浏览并选择运行 Web 服务的这台机器上的目录。项目保存在 Web 实例的状态目录，默认以只读模式打开。已有 Docker 沙箱工作区的实例也可为新项目选择沙箱。对外监听的 Web 实例使用部署者配置的工作区。

在 Docker 沙箱项目中新建「编码」会话后，受管读取、编辑、补丁、子 Agent 和沙箱命令共享一个跨轮次的任务副本。运行结果中可下载本轮 diff。宿主项目的源文件保留，交付使用下载的变更。

Web 还可下载整个任务的「变更包」。在桌面先切换到目标项目，再打开「导入变更包」，审查差异和基线冲突后应用。CLI 可用 `bundle FILE` 导入，使用输出中的完整 ID 执行 `bundle ID --action apply`、`undo` 或 `reconcile`。导入会校验内容摘要，验收记录来自包的生成实例。变更包上限为 8 MiB。

Docker 编码会话的「沙箱开发进程」支持在同一任务副本中启动 watch、构建或其他长命令，查看日志并停止。进程默认运行上限为一小时，容器禁用网络，服务端不提供端口预览。

本地可配置 Python 与 TypeScript 语言服务器。将 `DEEP_HARNESS_LANGUAGE_SERVERS` 设为 argv 映射，例如 `{"python":["pyright-langserver","--stdio"],"typescript":["typescript-language-server","--stdio"]}`。语言服务器须由操作员安装并位于 PATH。无可用服务器时，导航工具可回退到 Python 语法或文本检索。Web 沙箱使用内置回退。

用专用 Conda Python 执行 `scripts/evaluate_coding.py --docker`，可获取固定编码场景与单 Agent、多 Agent 的离线指标。

[实例示例](examples/instance.yaml)包含本机 Ollama、DeepSeek、千问兼容端点及采购、工单两个业务流程。业务 Agent 可选已有工具、HTTP 连接器和配置的 MCP。工作流执行草稿、JSON Schema 验收与审批提交，能查询未知写入的外部状态。服务器 Shell 可选择 Docker 隔离模式，详见[部署方式](deploy/README.md)。

## 测试

真实模型评测显式运行，默认走本机 Ollama。使用专用 Conda 环境，TypeScript 写任务还需要 PATH 中的 Node 24。每轮创建临时项目和状态。脚本只批准任务目标文件与固定验收命令。隐藏检查由评测脚本在 Agent 可见工作区之外定义，并以工作区为运行目录。JSON 包含逐题结果、耗时、审批次数、token 使用及失败原因。测试集未全部通过时返回状态码 1。

```powershell
conda run -n deep-harness python scripts/evaluate_live_coding.py --list
conda run -n deep-harness python scripts/evaluate_live_coding.py --case read-entry --case fix-coupon
conda run -n deep-harness python scripts/evaluate_live_coding.py --report "$env:TEMP/deep-harness-live.json"
```

实际仓库的 Python 符号定位与工作区重新观测耗时，可用只读微基准测量。

```powershell
conda run -n deep-harness python scripts/benchmark_coding.py --workspace . --query CodingWorkspace --runs 5
```

日常离线回归独立运行。

使用专用 Conda 解释器运行 `scripts/run_tests.sh`，设置 `Harness_PYTHON` 为该解释器的绝对路径。桌面在 `desktop/` 下运行 `npm test` 和 `npm run typecheck`。测试使用临时状态、离线模型和可控工具。不需要运行 Ollama 或访问真实搜索供应商。
