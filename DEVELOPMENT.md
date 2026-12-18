# v1.2.2 开发状态

## 跨平台终端契约（v1.2.2）

- 工具 `bash` 整体更名为 `terminal`，移除模型可见的 `shell` 参数与 `auto` 推导；新增 `domain/shell_contract.py` 的 `ShellContract` 唯一事实源，按执行作用域（非宿主 OS）解析：本地 Windows 优先 `pwsh`（PowerShell 7，支持 `&&`/`||`）否则 Windows PowerShell 5.1（禁用 `&&`/`||`），本地 POSIX 使用 `bash`/`sh`，服务端沙箱即使宿主为 Windows 也固定 POSIX。
- 会话快照（`SNAPSHOT_VERSION=6`、`CAPABILITY_VERSION=6`）冻结 `shell_contract`；同一契约生成 `terminal` 工具描述、系统提示、执行 argv（`TerminalArgs`）与失败 hint。明显方言错配（如 PowerShell 下 `grep/find`、PS5.1 下 `&&`、POSIX 下 PowerShell cmdlet）且退出码非零时，在结果 JSON 追加 `hint` 字段；不自动改写、不自动重试。按要求不做历史会话与旧数据兼容：旧快照版本会被 `validate` 拒绝并要求新建会话。
- 验证：新增 `tests/test_shell_contract.py`（覆盖解析优先级、沙箱固定 POSIX、guidance 方言差异、工具 schema 无 `shell` 属性、`mismatch_hint` 中英文/PS5.1 `&&`/POSIX 判定、deep 系统提示与快照契约一致、失败结果携带 `hint`）；既有测试同步改名与契约参数。Python `scripts/run_tests.sh` 569 passed / 3 skipped（3 项显式 Docker smoke），`ruff check src tests scripts` 通过。桌面端未引用被移除的 `bash` 工具名，无需改动。

## 生成文件输出目录与时间戳命名（v1.2.2）

- 生成类交付物统一落到工作区 `outputs/`（`outputs.directory` 可配置，必须为工作区相对路径），文件名由宿主生成 `outputs/<slug>-<YYYYMMDD-HHMMSS>.<ext>`（时间戳格式与 `local`/IANA 时区可配置），同秒同名冲突依次追加 `-2`、`-3`（`outputs.collision_limit`），通过 `O_EXCL` 占位避免并发覆盖。
- 新增工具 `write_output(name, content)`：模型只提供语义名称与内容，不接受目录、时间戳或哈希；宿主完成目录解析、slug 清洗（NFKC、去路径与非法字符、截断 `outputs.max_slug_chars`、空名回落 `output`）、扩展名白名单（`.md .markdown .html .htm .svg .txt .json .csv`，默认 `.md`）并原子写入，返回与 `write` 同构的 `path`/`sha256`/`bytes_written`。该工具永不覆盖已有文件，不需要 `expected_sha256`，从根上避免 `file_conflict`。
- 生成文件与代码编辑分流：报告/分析/架构图/导出一律走 `write_output`；项目源码、配置、用户明确指定的已有路径仍走 `write`/`edit`/`apply_patch`（覆盖规则不变）。`write_output` 纳入 `PROJECT_WRITERS`、`MUTATING_TOOLS`、`CORE_TOOLS`、`ALL_BUILTIN_TOOLS`（23 项）、权限 `file_write:workspace`、交付守卫 `_WRITE_TOOLS`、交付物登记与证据/上下文事实提取；`outputs/` 默认加入递归枚举与搜索跳过目录，显式 `read` 仍可访问。
- 提示词 `DELIVERABLE_GUIDE`、`PROJECT_PROMPT`、`_DELIVERABLE_REMINDER` 与各 harness 指南统一改为调用 `write_output`，并要求回复使用工具返回的相对路径。`CAPABILITY_VERSION` 与 `SNAPSHOT_VERSION` 由 6 升至 7，旧会话快照被拒绝，需新建会话。
- 新增 `tests/test_outputs.py`（slug/文件名清洗、时间戳注入、路径穿越、同秒冲突、参数拒绝、权限分类、网关执行并登记 deliverable）。验证：Python `scripts/run_tests.sh` 582 passed / 3 skipped（3 项显式 Docker smoke），`ruff check src tests scripts` 通过。桌面端无需改动。

## 产物预览、Mermaid 图表与内置浏览器（v1.2.2）

- 模型仍只通过 `write_output`（或显式路径的 `write`/`edit`/`apply_patch`）写文件一次；宿主在 `ToolGateway.execute` 的工具租约内调用 `MarkdownDeliveries.capture`，按结果 JSON 的路径与 SHA-256 核对文件后复制到 artifact 存储，登记为 `origin = 'deliverable'`。交付登记不修改工具结果；任何登记失败只记录警告。支持 `.md/.markdown/.html/.htm/.svg/.txt/.json/.csv`，超限、非 UTF-8、含 NUL、工作区外文件忽略。
- `artifacts` 表新增 `origin`、`workspace_path`、`source_path`、`root_kind`、`tool_call_id`，并增加仅针对 `origin = 'deliverable'` 的部分唯一索引 `(run_id, tool_call_id, workspace_path)`；同一工具调用重复登记幂等回查，重试不会重复计数。旧结构 `artifacts` 表在启动时以 `artifact_schema` 拒绝并要求新状态目录（本轮不做历史兼容或迁移）。
- 新增 `GET /api/v1/workspaces/{workspace}/sessions/{id}/deliverables` 与 `GET .../deliverables/{artifact_id}/raw`。raw 端点仅接受 deliverable 文本产物，固定返回 `text/plain; charset=utf-8`，附带 `Cache-Control: no-store`、`X-Content-Type-Options: nosniff` 与 `Content-Disposition: inline`，不开 HTML MIME，避免 API 源上的存储型脚本执行；下载原件仍走已有 `/artifacts/{id}`。`deliverables` 按 `created_at DESC, rowid DESC` 返回（同秒多版本按写入顺序稳定），并附路径级 `versions` 计数。
- 提示词在项目提示与显式写入工具的会话中追加交付约定：用户要求保存 Markdown 时用 `write` 写完整内容到指定路径（未指定则工作区根目录的主题 `.md`），回复仅给摘要与相对路径；图表优先 Mermaid 围栏；交互页面写单文件 HTML；未成功不得声称保存。Web 会话默认 prompt 改为 `PROJECT_PROMPT`。
- 桌面工作台右侧升级为多标签 Dock（任务 / 产物 / 内置浏览器 / 新标签页），宽度 320–720 可拖拽、按会话持久化；会话级“产出文件”折叠条、每轮产出卡片、同路径历史版本下拉切换、`artifact_ids` 引用到下一轮对话、复制路径/另存为/在文件夹中显示/默认应用打开/添加到对话、新产物自动打开标签开关（按会话记忆）。
- `Markdown` 接管 ` ```mermaid ` 围栏为图卡：按需动态加载独立构建的 `diagram.js`（mermaid 11 + DOMPurify，`securityLevel: 'strict'`、`htmlLabels: false`，SVG 清洗），Electron 与 Web 构建共用 `web_static/diagram.js`；提供复制源码、下载 SVG/.mmd、语法错误时重试或把源码与错误交给助手修复。桌面与 Web 的 `index.html` 增加 `frame-src 'self' blob:`。
- 修正 Mermaid 图卡显示：不再自定义 DOMPurify 的 `ALLOWED_URI_REGEXP`——该选项也会作用于 SVG 几何属性，清除 `width`/`height`/`viewBox`/`x`/`y`，导致图被压成默认 300×150、只露出一条线；现保留默认 URI 过滤（配合页面 CSP 阻止远程资源）。mermaid 启用 `suppressErrorRendering` 并在渲染异常后清理临时节点，语法错误只显示在图卡内（含“让助手修复此图”），不再向 `document.body` 追加 `Syntax error in text` 错误图。提示词补充 Mermaid 语法约束（闭合 subgraph/alt/erDiagram 实体花括号、含标点的标签加引号）。真实 Electron 复现验证：合法图的 SVG 保留 `viewBox` 并按比例显示，错误图不再残留 DOM 节点。
- HTML/SVG 产物在侧栏内用 `sandbox` iframe 预览：默认不启用脚本，点击“运行交互”才加 `allow-scripts`，始终无 `allow-same-origin`，文档内注入禁止连接与表单的 CSP。**已知限制**：srcdoc iframe 会继承宿主页面 CSP（桌面 `script-src 'self'`、Web 响应 CSP），因此内联脚本在侧栏内仍可能被宿主 CSP 拦截；需要完整交互时使用桌面内置浏览器打开该 HTML 文件。此项尚未做跨平台真实浏览器验收。
- Electron 主进程新增受限 IPC：`reveal-path`/`open-path`（`realpath` 必须位于已登记项目工作区或状态目录内、普通文件，打开仅允许 `.md/.markdown/.txt/.html/.htm/.svg/.json/.csv/.png/.jpg/.jpeg/.webp/.pdf`，拒绝脚本与可执行扩展名）、`save-file`（文件名净化、≤8MB、系统另存为对话框）、`browser`（每个标签一个 `WebContentsView`：`sandbox: true`、`contextIsolation: true`、无 preload、独立 `persist:harness-browser` 分区，拒绝权限请求与下载，`window.open` 仅 http/https 转新标签，地址栏仅接受并规范化 http/https，本地预览仅 HTML/SVG 且走工作区内路径白名单）。`routes.ts` 与 `runtime.ts` 的 GET/二进制白名单同步加入交付物路由。
- 分析/架构/图表类请求的交付守卫：`unified` 不再把要求架构图或文档输出的请求降为只读焦点集；在 `loops.deliverable_write_after_batches`（默认 2）批探索后若尚未写出交付物，宿主仅向模型提供 `write` 与 `project_instructions`（后者满足项目指令前置校验），追加“必须写 Markdown + Mermaid”的即时提醒，并在工具层拒绝其它读取调用（`deliverable_write_required`），避免小模型分页读取触发提前收尾而只留下简短 JSON。即使仍进入无工具收尾，系统提示也会要求把 Mermaid 图放进 `summary`。`loops.deliverable_no_progress_threshold` （12）与 `loops.deliverable_repeated_read_threshold`（8）允许文档任务读够证据。真实 Ollama `qwen3.5:9b` 验证：`详细分析项目，给出项目的整体架构` 生成含 3 个 Mermaid 图的 `PROJECT_ARCHITECTURE.md`（deliverable 已登记）。
- 验证：`desktop npm run typecheck` 通过；`desktop npm test` 20 项中 13 通过、7 项需真实后端/Electron 跳过（新增 `tests/dock.test.ts` 与 Mermaid 围栏 SSR 断言）；`npm run build` 产出 `app.js`、`diagram.js`、`main.cjs`、`preload.cjs` 并复制到 `web_static`。Python `scripts/run_tests.sh` 537 passed / 3 skipped（3 项显式 Docker smoke；新增交付守卫与架构请求集成测试），`ruff check src tests` 通过。真实 Electron 窗口内的内置浏览器、另存为与路径授权仅完成类型检查与构建，未进行本机 GUI 手工验收。

## Coding Agent 优化

- 编码首答符合报告 schema 时继续按结构化报告交付。可读文本直接作为 Markdown 降级交付，避免为格式转换额外请求模型。读过的证据路径、文件变化和固定验收由宿主提供。旧报告仍可查看。
- Coding 文本查询在匹配页附带少量优先片段和文件哈希，续页游标仍按原查询遍历。受权的文件修改和补丁会核对模型是否已经读取目标路径当前适用的项目指令。项目指令读取沿用原有审批。压缩长输出时保留命令退出码及错误尾部，并为项目指令保留较大篇幅。
- 模型回执区分探索和收尾，记录模型等待和请求耗时。工具与审批事件带时间，实验评测可以区分主动运行、等待和包含 CLI 恢复在内的墙钟时间。
- `scripts/evaluate_live_coding.py` 是显式真实模型评测。首批 24 个生成任务覆盖 Python、TypeScript、定位、修复、诊断和重构。读任务使用事实匹配及可验证路径判分。写任务同时比较非目标改动、固定验收及临时工作区外的隐藏断言。生成夹具可重跑，真实仓库和长期多会话覆盖仍待积累。
- Windows 隔离副本发布遇到共享拒绝时，只在当前尝试的副本仍存在且目标尚未发布的条件下进行有限重试。任务写入和未知效果继续由原有回执与对账机制处理。
- CLI 支持 `chat --focus FILE --focus-line LINE`，编辑器可从活动文件发起任务并通过现有 CLI 审阅。常驻 LSP、增量索引、GitHub PR 与 CI 原生集成仍待基于使用数据评估。当前工作区检索和固定验收可独立使用。

本机 Ollama `qwen3.5:9b` 首轮使用 150 秒逐题墙钟上限，共通过 22/24 题。23 个完成的任务均交付可读 Markdown。一次 TypeScript 跨文件任务超时，一次路径诊断未取得完整来源回执。使用 210 秒上限复跑时，TypeScript 任务在 16 次模型调用内完成执行，固定验收和隐藏断言均失败。路径诊断仍缺少数据文件的读取回执。已记录耗时的任务墙钟 P50 为 39.0 秒、P95 为 83.4 秒。后端回归同时覆盖三个真实 Docker smoke。生成任务用于本地回归，真实仓库与长任务还需要更广泛的数据。

## 共享工作台与执行

- 共用工作台的会话菜单支持置顶、取消置顶、重命名和彻底删除。展示元数据与清理状态通过 Profile 业务库中的独立扩展表保存，既有 schema 12 Profile 按需创建该表。删除会清除排队及待审批的输入。仍在执行的运行、无法证明为只读的未决派发和依赖会话会阻止删除。清理中断时可从工作区侧栏查询状态。Profile 归档会等待清理完成。
- Electron 和服务器 Web 发布同一份 React 工作台，共用 FastAPI 装配和 `/api/v1`。会话、历史搜索、审批、图文及附件、产物下载、对账、分支、子任务和长任务从共享页面调用。服务器支持登记的工作流和自定义只读长任务，知识管理由工作区显式启用。宿主交付、本机权限修改和运行设置通过桌面部署提供。旧本机 API 为外部调用保留。
- [架构与技术实现](ARCHITECTURE.md)记录 Profile 所有权、双库、审批、恢复、模型运行时和外部集成。
- 新状态目录直接初始化当前业务 schema。运行快照校验工具、模型和工作区，未知派发保留待对账状态。归档和还原用于当前 Profile，接收端验证文件完整性及数据库格式。
- CLI、REST 与桌面按 Harness 派生会话授权。general 使用 Standard，专业档位使用 Deep。两套运行路径共享工具与回执，分别采用持久上下文压缩与请求投影。
- 通用、研究、联网研究和编码会话默认接受文字与图片。默认 Ollama `qwen3.5:9b` 支持图文。图片在 Profile 下按会话授权，单条消息最多 4 张 PNG 或 JPEG，每张 8 MiB、2000 万像素。原图随归档保存，模型上下文优先保留较新的图片。
- 长任务和配置式工作流的创建表单目前使用文字目标。进入普通会话后可发送图片。纯文本模型以及显式选用的离线诊断模式仅接受文字。
- 本地 Coding 会话按输入保存有界工作区基线和最终差异，覆盖可观测路径中的受管编辑、Shell 和同步子任务修改。Git 仓库枚举已跟踪和未忽略的路径。敏感文件、状态目录、链接、被忽略的路径和依赖目录排除在快照覆盖范围外。大型或非文本文件可能只有哈希，限制导致的部分结果会显式标出。差异属于工作区观察结果，同期用户或外部进程的变更也可能出现。验收状态绑定到交付时的观测版本。
- Deep Agents 主图通过受管委派调用独立子图。Coding 的调查与审查子 Agent 保持仓库只读，支持同步与后台执行，编码实施子 Agent 在父轮次内同步执行。子图共享父轮次预算、审批和回执，模型调用经过共享锁。单文件和多文件补丁支持基线核验、创建、修改和 UTF-8 文件删除，成对的创建与删除可表达文本移动。部分写入进入对账。
- 本地 Coding 会话默认在当前项目工作，纯读取不创建隔离目录或扫描整项目基线。显式选择 Git worktree、受管副本或自动隔离时，准备状态通过活动事件报告，工作区跨轮次保留。Git worktree 从已提交基线创建，当前未提交改动留在源目录。交付和撤销逐文件检查预期哈希和模式，部分派发进入对账，显式核对不会重做写入。Profile 归档保存任务历史和交付元数据，活跃 checkout 需单独备份。原地工作区差异是文件系统观测，可能包含其他进程同时产生的改动。锁协调 deep-harness 管理的写入，外部编辑器和手工启动的进程可以独立修改文件。
- Coding 继续使用 Deep Agents。工作区工具支持浅层枚举、批量分段读取和可选的 ripgrep 搜索。目录超时可回退浅层结果。递归枚举和内容搜索使用可终止的受限工作进程。已经启动的单文件 Python I/O 在返回超时后仍可能占用其名额，直到底层操作返回。未安装 ripgrep、搜索超出加速范围或需要连续分页时走 Python 路径。
- Windows 本机 qwen3.5:9b 热模型验收使用临时 Python 项目，其中 README 与项目入口配置不一致。三次模型调用完成总结，使用浅层枚举和批量读取，无需终端审批。该用例只验证这条短路径，实际耗时和质量取决于模型和项目规模。
- Coding 的专用汇总最多 45 秒，并受模型请求上限与本轮剩余时间约束。超时时从已读清单及效果回执提取项目事实。已进入汇总且没有待核对效果的输入，可以在原会话内仅重试汇总。重试使用已保存的证据，避免重复读取或派发工具。
- 普通终端批准逐条生效。命令输出在进入模型和工作流账本前过滤常见凭据赋值和私钥块。桌面原生命令仍以宿主进程身份运行，过滤不能辨认任意编码或变换后的秘密。需要操作系统级敏感路径隔离时，使用现有的受管沙箱和经过筛选的任务副本。历史记录不会被重新写入。
- 编码子 Agent 可以使用独立副本并登记有基线的补丁。宿主根据已完成委派 ID 组装补丁，合并经过既有审批和冲突校验。审查子 Agent 只读，并记录所审查的工作区版本。模型调用槽仍按现有预算控制。保留受管委派台账与 SDK 子图，多模型和 SDK 原生委派迁移取决于后续实测收益。
- 编码任务支持在模型和工具边界暂停与继续。项目验收命令由用户固定时，成功记录须匹配该命令和任务版本。未取得匹配回执时，宿主验证图在最终报告前请求授权执行。本地代码导航支持受信配置的 Python、TypeScript LSP 和有界回退。目前每次请求独立启动服务器，协议测试使用可重复的替身服务，长周期真实模型质量基准仍待积累。
- 变更包以内容摘要标识。Web 导出、桌面和 CLI 导入均校验清单和文件内容，应用与撤销由 LangGraph 交付步骤调用耐久写入台账。部分写入可逐文件核对，核对不会重新执行写入。部署边界继续禁止 Web 直接回写宿主项目。
- 桌面开发进程支持用户显式启动、日志、停止与超时。正常关闭 Profile 会清理受管进程，异常退出后未知状态不会自动重启，仍需手动核对。
- 长任务使用分阶段预算、独立会话和模型调用槽。阶段可要求最后一次独立验收命令。通用 DAG 和常驻调度已于 v1.2.1 落地（见下文）。
- Pi 搜索为实验集成。Profile 复用 Node 工作进程，公网供应商可用性须独立验证。研究只读范围覆盖内置工具，显式 MCP 的行为由服务实现决定。
- 本地 Shell 以当前系统用户权限运行。Web Shell 仅在部署者配置 Docker 的工作区开放。
- 离线测试使用专用 Conda Python 3.12 和临时状态。真实模型、公网后端及全新 Windows 便携包验收独立执行。
- `scripts/benchmark_coding.py` 测量临时仓库的检索与比较延迟。`scripts/evaluate_coding.py` 输出固定工作流的用例状态、耗时以及单 Agent、多 Agent 的审批次数、非目标变更和 token 用量。离线脚本模型的结果用于流程回归。

## Web 实例与业务扩展

- Web 服务使用同源 REST/SSE 和 SQLite，并行客户端共享实例状态。默认回环，限制 Host、跨站状态变更与上传大小。原本的本机接口仍由 Electron 或 CLI 提供。
- 共享 LangChain 工厂接入 Ollama、DeepSeek 和标准兼容端点。会话保存模型 ID、配置修订和能力约束。千问使用其 OpenAI-compatible 端点。真实云模型测试取决于供应商密钥与可用性。
- Ollama 默认 `keep_alive = 30m`（`server.yaml` 的 `model.keep_alive`），通过 ChatOllama 转发到 `/api/chat`，让本地模型在轮次间保持驻留，避免默认约 5 分钟空闲卸载后的多秒重载。可用 `[model] keep_alive` 覆盖（如 `-1` 常驻）；该值仅为驻留性能参数，不计入模型配置修订，调整它不会使已有模型回执失效。
- 单次工具 await 有独立上限 `execution.tool_execution_timeout_seconds`（默认 150 秒，高于单条 bash 的 120 秒上限），避免某个工具挂起时耗尽整轮墙钟预算。派发后的只读工具超时返回错误结果（可重试），变更类/MCP 工具超时转为 `unknown_effect`（须人工对账，绝不自动重试）。模型边界（含共享并发信号量的等待与报告修复）同样纳入 `request_timeout` 保护，防止信号量持有者失联时后续模型调用静默挂起。工具派发/完成会写 `tool.started`/`tool.completed` 进度事件，活动流实时显示执行中的工具，不再出现长时间空白。
- 工作流复用现有长任务及阶段台账，实现顺序 agent、verify、tool 步骤。配置的写工具在实际派发前审批，未知结果可查询外部状态并人工对账。附件、结果及沙箱差异可按 ID 下载。
- Web 编码会话为任务保留受管文件副本。Docker 命令及 Web 开发进程只挂载该副本，均禁用网络并限制资源。重启后可重新挂载任务副本，遗留进程由实例检查和清理，结果未知的进程不会自动重启。Web 可下载编码 diff 和变更包。
- 服务器首版支持单 worker。配置由运维维护，工作流采用静态顺序定义，文件产物采用本地状态卷。
- Web 工作台提供对话、工作流、审批、附件和结果下载。桌面端保留本机文件选择、运行配置及原有管理界面。

## Harness 能力演进（v1.2.0）

以下能力按 P0 → P1 分期落地，每期以 `scripts/run_tests.sh` 全量回归为门禁。原则是纯增量、领域类型独立于框架、默认关闭时无行为变化。

### P0-A 可观测性（已接入）

- `domain/telemetry.py` 定义框架无关的 Span/Trace 类型、W3C `traceparent` 编解码与脱敏；`infrastructure/telemetry.py` 从既有审计事件账本**只读派生** `invoke_agent → chat → execute_tool` span 树，不修改运行时、不侵入模型调用。
- 属性遵循 OTel GenAI 语义约定（`gen_ai.system`、`gen_ai.request.model`、`gen_ai.usage.*`、`gen_ai.tool.name`）；trace_id 由 session+admission 指纹稳定派生。内容捕获默认关闭，开启时仍按凭据关键字递归脱敏。
- `ProfileApplication.trace()` 与 `GET /sessions/{id}/admissions/{id}/trace` 暴露单条 admission 的派生轨迹。导出默认写入 `scope.home/telemetry/traces.jsonl`（`JsonLinesExporter`），由 `[telemetry]` 配置段控制（`enabled`、`capture_content`）。
- **Parity 缺口**：当前环境仅安装 OTel API，未装 SDK/OTLP exporter，因此使用自有 Span 类型 + JSONL 导出，尚未直接产出 OTLP 信号或标准 Jaeger 后端。语义约定版本未作为契约常量锁定，后续接 OTLP 时需处理属性名漂移。

### P0-B 标准 Skills（已接入）

- `domain/skills.py` 兼容 agentskills.io 的 `SKILL.md` + YAML frontmatter（`name`/`description`/`allowed-tools`/`license`/`compatibility`），支持 metadata 常驻、body 触发载入、`references/` 三级渐进披露。
- `install_skill()` 安装时用 `parse_standard_skill()` 解析校验，`allowed-tools` 必须属于已知工具全集；旧的两字段格式保持兼容（legacy body 视为无工具绑定）。
- **实现方式**：完整规范化文档存于现有 body 列，无 schema 迁移。**Parity 缺口**：工具绑定在**安装时**对全工具集校验，未在会话创建时对已冻结的授权子集再校验；渐进披露目前是解析层能力，模型提示渲染尚未按层级动态加载。

### P0-C 上下文工作台（领域层，未接入运行时）

- `domain/context_workbench.py` 形式化 SELECT/WRITE/COMPRESS/ISOLATE 四操作、显式 Context Budget 表（`budget_from_limits` 复用现有固定开销会计）、Continuation Package 结构化续行与压缩后完整性校验。
- **Parity 缺口**：以纯领域模块 + 单测交付，尚未改造 `ContextProjector` 采用预算表与 80% 触发线；`budget_from_limits` 从 `server_config` 读取 `prompt_overhead_chars`（不新增 ExecutionSettings 字段）。

### P1-A MCP 发现缓存（已接入）

- `domain/mcp_cache.py` 提供配置绑定的 TTL 发现缓存；`McpRegistry._discover` 按 server 缓存工具目录。调用的 `cache_mode="refresh"` 零信任重校验保持不变，避免陈旧 schema 被派发。
- **Parity 缺口**：未做完整协议版本协商或 MRTR `inputRequired` 审批流重接（SDK 2.3 已处理协议层；重接审批台账涉及流程重设计，收益需实测）。

### P1-B LLM-as-Judge 评测（领域/应用层，未接入脚本）

- `domain/evaluation.py` 定义 rubric 评分类型；`application/evaluation.py` 的 `JudgeService` 通过 judge 模型端口打分，支持确定性 rubric 渲染、采样率、prompt 版本与人工校准记录，评测对象为模型+Harness 整体并纳入 token/延迟/成本指标。
- **Parity 缺口**：尚未接入 `scripts/evaluate_*` 作为回归门禁，judge prompt 未纳入版本库管理，测试使用替身模型（不依赖在线模型）。

### P1-C Steer 与定时（部分接入）

- `ProfileApplication.steer()` 将转向作为后续 admission 注入，经正常受理路径在下一安全轮次生效（非推理中途改写），并暴露 `POST /sessions/{id}/steer`。
- `domain/schedule.py` 提供 cron 风格 spec 解析、next-fire 计算、幂等 submission key 与 last-fired 去重。
- **Parity 缺口**：调度器仍为领域层模块，尚未接入宿主后台循环与持久化；cron 定时触发尚未真正驱动 admission。

### P2 — AutoHarness Trace 驱动自改进（已实现，operator 驱动）

- `domain/autoharness.py` 从已派生的 Trace **只读**识别四类失败模式（工具超时、工具失败、预算压力、上下文压力），仅检查 span 元数据（status、error_code、finish_reasons），不读取提示词或工具内容。
- 提案被严格限定：只有 `ALLOWED_KEYS` 中的 7 个数值预算键可被调整，按 `max_ratio`（默认 1.25）与绝对 `ceiling` 取更严者约束幅度；需至少 `min_evidence`（默认 2）条不同 trace 佐证；`max_proposals` 限制数量。权限模式、模型、提示词、工具授权**永不**进入提案。提案指纹确定、证据绑定到 trace/span id，可审计可重放。
- `application/autoharness.py` 实现 `observe → approve → apply → verify_and_accept` 门禁：审批 token 绑定提案与 owner、单次有效、可过期；`apply` 只把补丁交给 `PatchSink` 端口并记录结果，**不直接修改运行配置**；未知写入结果被冻结、禁止自动重试，须 `reconcile_unknown` 由人显式确认；`verify_and_accept` 必须注入回归验证回调（如由 `scripts/run_tests.sh` 支撑）通过才接受，验证异常一律视为失败。每次状态迁移写入 `AuditLog` 端口。
- **Parity / 边界**：AutoHarness 是 operator 驱动的库，**未**把 approve/apply 暴露为 HTTP 或桌面端点——那会绕过人工审批门禁。未提供持久化审批台账与分支隔离沙箱（补丁由 sink 决定如何落地），也未接入调度器自动 observe。与「未知写入不重试、显式 owner、可审计」原则保持一致。

### P2 探索项（未实现）

A2A 外部 Agent 协作、多模型智能路由与提示缓存尚未实现（本轮未选择）。

## 对标 Claude Code / Codex 的 Agent 工程基建（v1.2.0）

依据 VILA-Lab 对 Claude Code v2.1.88 源码的分析（arXiv 2604.14228）：51.2 万行代码中仅 1.6% 是 AI 决策逻辑，98.4% 是权限网关、上下文管理、工具路由、错误恢复等确定性基建。因此本轮对标重点是补齐工程基建，而非替换模型。以下八阶段以 `scripts/run_tests.sh` 全量回归为门禁（终态 488 passed / 3 skipped），全部新增能力默认可配置、以纯增量方式接入。新增依赖经 `scripts/dependencies.py add` 安装：`tiktoken`、`tree-sitter`、`tree-sitter-language-pack`、`networkx`，已写入 `pyproject.toml` 并刷新 lock。

### 01 精确 token 计量与提示动静分层（已接入）

- `infrastructure/tokenizer.py` 用 tiktoken 对已知 encoding 精确计数，未知模型（含本地 Ollama）回退到带 `exact=False` 标记的字节估算，绝不冒充账单。`runtime/inference.py` 的 `normalized_usage`/`estimated_input` 改用该计数，provider 自报用量仍优先；`tokenizer.enabled` 可关闭回退到旧估算。
- `domain/prompt_layers.py` 显式区分静态前缀（基础提示 + 排序后的工具 schema + 仓库地图 + skill tier-1）与 append-only 动态尾部，提供 `prefix_fingerprint` 供缓存观测。
- **Parity 缺口**：未改动 provider 侧缓存 API 调用（Ollama 前缀缓存、OpenAI prompt cache 由服务端自动处理）；本模块只保证前缀字节稳定并提供指纹，未实测真实命中率收益。

### 02 Repo Map（已接入，作为 `repo_map` 工具）

- `domain/repo_map.py` 实现框架无关的 tree-sitter 符号抽象与个性化 PageRank（焦点文件/显著标识符加权、阻尼 0.85）、token 预算内二分式渲染；`infrastructure/repo_map.py` 解析源码（tree-sitter + grammar，缺失时正则回退）；`application/repo_map.py` 提供 auto/always/files/manual 刷新与内容寻址缓存。
- 已注册为只读核心工具 `repo_map`，输出排序后的签名地图（不含实现体），供模型先定位再 `read_files` 定点展开。对本仓库 top-20 能命中核心符号。
- **Parity 缺口**：PageRank 为自实现简化版，未用 networkx 的 identifier 级图；多语言 grammar 依赖 `tree-sitter-language-pack` 的可用性，缺失时退化为 Python 友好的正则抽取；缓存仅内存态，未持久化到磁盘。Aider 报告的 70.3% 文件命中率为其整体栈数据，未在本项目做消融测量。

### 03 三段式渐进披露 + LSP（已接入）

- `PROJECT_PROMPT` 改为 LOCATE → EXPAND → STOP 三段协议，要求浅层枚举、批量定点读取、证据足够即停、禁止重复相同参数调用。`list_files`/`search_files`/`shallow_files` 的截断结果新增 `guidance` 字段，引导转向搜索而非扩大枚举。
- `search_context()` 命中片段从 coding 门控中解耦，由 `workspace.search_context_enabled` 控制；符号级问题继续走既有 `code_navigation`（LSP）。
- **取舍**：未改 `DirectoryListArgs.recursive` 默认值——coding harness 的递归超时浅层回退机制依赖默认 `True`，改默认值会破坏既有契约，故以提示协议 + guidance 实现浅层优先。

### 04 上下文治理（已接入证据账本，缓存指标为领域层）

- `domain/evidence_ledger.py` 在压缩时保留 path:line、命令退出码、命中数等紧凑证据；`runtime/context.py` 新增 `micro_compact()`，在整轮归档前优先用证据账本替换冗长工具输出（保留工具消息槽位以维持 tool_call 配对），原文仍留在 `context_archives`。
- `domain/cache_metrics.py` 提供缓存命中率与 8 类失效原因 taxonomy 的纯逻辑模块。
- **Parity 缺口**：micro-compact 已接入 `ContextProjector`；collapse / context reset 两层仍依赖既有整轮压缩；缓存指标为领域模块，尚未在运行时埋点写入 telemetry 事件。

### 05 循环检测与优雅收尾（已接入，直接修复 budget_exhausted 事故）

- `runtime/loops.py` 统一三类检测：连续重复工具批次、list_files 路径振荡、单轮读饱和；支持 dict 与 LangChain 消息两种格式。检测为连续判定，容忍"失败后修正重试"这类合理行为。
- `runtime/standard.py` 的 `_model()` 在预算守卫前检测循环信号或 85% 预算临界，改走 `_finalize()`：一次无工具的受限调用产出最终答案并以 `status=completed` 返回，桌面不再显示"有输入未正常完成"。集成测试覆盖重复 list_files 循环收敛为 completed。
- **Parity 缺口**：Standard 的收尾为通用 Markdown 文本，未采用 coding 引擎的 JSON 报告 schema；收尾仍消耗一次模型调用，极端情况下受 `max_model_calls` 约束。

### 06 子 Agent 编排（部分接入）

- `domain/orchestration.py` 定义 fork/teammate/worktree 三模式契约、研究摘要回传 schema（files/findings/limitations，带字符与文件数上限）与执行者/检查者分离的对抗验证计划。`delegate_task` 新增可选 `mode` 参数（默认 fork 语义，向后兼容），工具提示引导 20+ 文件探索委派 research 子 Agent 且只回传摘要。
- **Parity 缺口**：三模式为契约层 + 参数层接入；worktree 模式的 git 工作树隔离、teammate 的文件通信车道、对抗验证的自动二次检查尚未在委派执行链中完整编排（既有 `background`/`isolate` 独立预算与 worktree 基础设施可用，但未与新契约贯通）。研究摘要 schema 为约束定义，未强制子 Agent 输出解析校验。

### 07 Hooks / Skills 分层 / Plan Mode（已实现为服务与领域层）

- `domain/hooks.py` + `application/hooks.py` 提供 PreToolUse/PostToolUse/PreModel/PostModel/PreCompact/Stop 事件注册表与 fail-closed 决策（`hooks.enabled` 默认关闭）。
- `infrastructure/knowledge.py` 新增 `render_prompt_layered`/`skill_tier1`/`render_skill_tier2`：tier-1 元数据常驻、tier-2 激活时加载，减少前缀 churn（不改动旧 `render_prompt`）。
- `domain/plan.py` 定义只读规划契约：Plan 步骤/风险/验证/证据的 Markdown 渲染与稳定 digest，只读工具集合明确。
- **Parity 缺口**：HookBus 为独立服务，尚未接入 ToolGateway 的实际派发路径（需 operator 注册 handler 才生效）；Plan Mode 为领域契约，未暴露为会话模式或 HTTP 端点；skill tier-2 的动态激活未接到模型工具调用。

### 08 记忆与回滚（已实现为服务与领域层）

- `runtime/state.py` 把一轮运行的状态（step/tool_count/turn_count/auto-compact 跟踪/收尾标记/缓存前缀/待处理中断）升格为显式 `RuntimeState` 对象，可从图状态重建。
- `application/rewind.py` 提供文件级内容寻址快照与 rewind（原子写恢复），拒绝越界路径与未知收集；快照数受限，只恢复已确认写入的文件，不触碰 unknown effect。`domain/session_memory.py` 从事件账本只读派生结构化会话记忆（状态/文件/错误/修正/工作日志），无证据的章节留空。
- **Parity 缺口**：RuntimeState 为显式对象但未替换 LangGraph 图状态作为唯一真相源；RewindLedger 为内存态、未持久化，未绑定 admission 的实际写入路径自动采集；会话记忆派生未写入会话状态或暴露端点。

### 总体边界

- 全程未改版本号以外的既有 API 契约；版本号按用户要求升至 v1.2.0，已同步 `pyproject.toml`、`__init__.py`、`desktop/package.json`、`package-lock.json`（顶层与 `packages[""]`）、`desktop/README.md` 与四份文档标题，并重新 `npm run build`。第三方依赖 `cross-dirname` 仍为 0.1.0，未做全局替换。
- 新增行为均可用 `[repo_map]/[tokenizer]/[loops]/[finalization]/[context_governance]/[hooks]/[plan_mode]/[rewind]/[skills_runtime]` 配置段控制；离线测试与真实模型无关，收益类指标（缓存命中、repo map 命中率）需以本机 `qwen3.5:9b` 实测，不把厂商自评数字当作本项目结论。
- 未做：云端异步 Agent、A2A、真正的 `/responses/compact` 加密记忆、多模型智能路由、Hook 沙箱隔离、worktree 自动编排。这些为明确的 parity 缺口而非隐含能力。

## v1.2.0 执行链贯通（06/07/08 从服务层接入运行时）

上一节记录的 06/07/08 以领域契约与服务层为主。本轮把三项贯通到实际执行链，新增 10 项测试（终态 498 passed / 3 skipped），ruff 全绿。新增行为默认关闭或以可选参数启用，既有结果形态不变。

### 06 子 Agent 编排贯通

- `domain/orchestration.py` 新增 `parse_research_summary`（有界 JSON 摘要解析）、`parse_checker_verdict`、`mode_prompt_suffix`、`should_verify`。`DelegateTaskArgs` 增加 `mode`（fork/teammate/worktree）与 `verify` 两个可选字段，默认与旧行为一致。
- `runtime/deep.py` 在委派分支解析 mode 并校验 worktree 的受管 coding 约束；模式后缀（研究摘要契约、teammate 文件通信、worktree 隔离说明）注入子 Agent 冻结提示。返回路径新增 `_apply_return_contract`：`orchestration.strict_summaries` 开启时研究类结果必须匹配有界摘要契约，`orchestration.verification_enabled` + `verify=true` 时对 coding 结果附加独立 checker 提示（仅数据，不额外消耗模型调用）。
- **Parity 缺口**：worktree 模式当前复用受管任务副本并注入隔离说明，未逐字映射到 `TaskWorkspaces` 的 git worktree 布局；对抗验证只产出 checker 提示，未自动派发第二个模型执行判定；研究摘要严格校验为 opt-in。

### 07 扩展机制贯通

- `application/tools.py` 的 `ToolGateway` 新增 `set_hook_bus`，`execute()` 在工具边界派发 PreToolUse（deny→`hook_denied`，fail-closed）与 PostToolUse（只读审计注解）。`bootstrap.py` 的 `ProfileApplication` 持有 `HookBus`、暴露 `register_hook`，并在 runtime 构造时注入，处理器由 operator 运行时注册、默认关闭。
- `domain/plan.py` 的规划契约暴露为 HTTP：`POST /profiles/{id}/plans` 渲染可审查的 Markdown 计划与稳定 digest（纯计算、零副作用），`GET /profiles/{id}/plan/tools` 返回只读规划工具集。
- Skills 仍保留 `render_prompt_layered`/`skill_tier1`/`render_skill_tier2` 领域实现与测试（现有 `render_prompt` 为兼容未改成延迟加载）。
- **Parity 缺口**：HookBus 只接了工具边界，PreModel/Stop/PreCompact 未派发；Plan 端点是纯渲染，未绑定会话的只读探索执行；skill tier-2 未接到模型主动激活。

### 08 记忆与回滚贯通

- `runtime/standard.py` 持有显式 `RuntimeState`：`_should_finalize` 的触发原因（预算比例 / 调用上限 / 循环类型）与 step/tool_count 写入该对象，投影后记录静态前缀指纹供缓存健康观测，`runtime_snapshot()` 暴露审计视图。图状态字段保持不变，兼容 replay。
- `application/rewind.py` 的 `RewindLedger` 新增 `save()`/`load()`，快照以 base64 落到 `state_root/rewind/rewind.json`，支持进程重启后恢复。`ToolGateway` 在已批准写操作执行前对 write/edit/apply_patch 自动 capture（bash 因目标不可静态判定而排除），capture 失败不影响写入。`ProfileApplication` 暴露 `rewind()`/`rewind_history()`，`bootstrap` 构造并注入账本。
- `domain/session_memory.py` 的派生记忆通过 `GET /profiles/{id}/sessions/{sid}/memory` 暴露，只读、无证据章节留空。
- **Parity 缺口**：RuntimeState 未替换图状态为唯一真相源，仅为显式观测/审计层；rewind 快照仍为全量字节（大文件成本），未做增量差分；会话记忆未写入会话状态或参与下一轮提示。

### 本轮边界

- 版本号保持 v1.2.0（本轮为贯通增强，未再做版本升级）。测试基线由 488 升至 498 passed / 3 skipped。
- 新增配置键在 `orchestration`（strict_summaries / verification_enabled）；hooks/plan/rewind 沿用既有配置段。所有新行为默认关闭或需显式参数，不改变既有结果形态与工具清单。
- 未做：Hook 的 PreModel/Stop 派发、对抗验证自动二次模型检查、plan 只读探索执行闭环、RuntimeState 完全替代图状态、rewind 增量差分——均为明确的 parity 缺口。

## v1.2.0 项目分析预算失败修复（Deep 收尾与循环检测）

桌面端一次 coding 分析任务以 `部分结果 [budget_exhausted]。未生成完整答复。` 结束并暂停后续输入。事件链为 `正在执行工具 · bash → 工具未完成 → 正在汇总证据 → message.committed → execution.interrupted`：收尾回复已经生成并落库，但随后被预算守卫推翻。终态 504 passed / 3 skipped（3 项显式 Docker smoke），ruff 全绿，桌面已重新 `npm run build`。版本号保持 v1.2.0（功能修复，非版本变更）。

### 根因

- `runtime/guard.py` 的 `HarnessGuardMiddleware._call` 在 85% 预算阈值触发 `closing=True` 后，仍执行调用前与回执保存后的硬预算检查。累计探索 token 一旦越过 `execution.max_run_tokens`，已提交的收尾回执被 `budget_exhausted` 覆盖，`HarnessRuntime.run()` 转为 `partial_coding_result("budget_exhausted")` → `interrupted` → 桌面「有输入未正常完成」。`runtime/standard.py::_finalize` 原本就用 `enforce_budget=False`，两条引擎的收尾语义不一致。
- 循环检测不对该任务生效：`exploration_exhausted()` 仅在 `focused_coding_turn()` 为真时执行，而「检查失败原因并给出修改方案」含 `_ACTION` 词（修改）；其批次指纹也要求参数完全相同。模型因此反复 `read ARCHITECTURE.md`（不同 offset）直至预算耗尽。v1.2.0 新增的 `runtime/loops.py` 只接入了 Standard，未接入 Deep guard，且 `read_saturation` 只数不同路径，抓不到同一文件重复读取。

### 修改

- `runtime/loops.py` 新增 `repeated_read()`：单轮内同一路径连续多次读取即报 `repeated_read`，遇到写操作重置（避免误判 read→edit→read）；加入 `detect_loops()`，由 `loops.repeated_read_threshold`（默认 5）控制。
- `runtime/guard.py` 新增 `coding_loop_signal()`，对所有 coding 轮次运行连续重复批次、路径振荡与重复读取检测，只有宽口径的 `read_saturation` 保留给 focused 分析轮。接入 `closing` 判定，不再依赖 `_ANALYSIS`/`focused`。
- `runtime/guard.py` 的两处硬预算检查在 `closing=True` 时跳过，与 Standard 的 `enforce_budget=False` 对齐；收尾调用仍受 `harness_report.finalization_output_tokens` 与 `finalization_timeout_seconds` 约束，且 `tools=[]`（不能继续调用工具）。
- `runtime/standard.py` 也传入 `repeated_read_threshold`，两引擎检测口径一致。
- 已有 `[budget_exhausted]` 部分结果的恢复：`bootstrap.retry_summary` 白名单与桌面 `retrySummary` 正则加入该前缀；`claim_summary_retry` 仍要求存在 `phase=finalizing` 的 `model.started` 事件且无 dispatched effect，才允许「仅重试汇总」。
- 新增 `tests/test_coding_budget_finalization.py`（3 项集成测试：重复读取提前收尾、收尾回复跨越硬预算仍 completed、预算中断可仅重试汇总）与 `tests/test_loops.py` 3 项直接检测测试。

### Parity 缺口

- `repeated_read` 只看单一路径的连续读取，不同文件交替读取的环形循环仍依赖 `read_saturation`（仅 focused 轮启用）。
- 收尾预算豁免适用于所有 coding 引擎收尾调用；若模型在收尾阶段仍请求工具，仍按 `coding_finalization_tool_request` 中断，不做二次重试。
- 桌面「仅重试汇总」对 `[budget_exhausted]` 生效的前提是该次运行确实进入过 finalizing 阶段；在探索阶段直接耗尽预算的运行仍提示新建会话。

## v1.2.0 统一对话模式（取消任务类型与只读研究）

按用户要求把四种任务类型合并为单一 `unified` 档位：桌面不再显示任务类型下拉与工具勾选，所有新会话默认获得全部 20 个内置工具，模型按任务提示词自行选择工具。版本号保持 v1.2.0。终态 508 passed / 3 skipped（Docker smoke），ruff 全绿，桌面 `npm run build` 成功。

### 修改

- `domain/models.py` 新增 `Harness="unified"` 与 `is_coding_like()`；`harness_spec.py` 新增 `SPECS["unified"]`、`PUBLIC_HARNESSES=("unified",)`、`normalize_harness()`（旧档位归一化，`general` 保留为诊断逃生口）。
- `capabilities.py` 新增 `ALL_BUILTIN_TOOLS`（20 个内置工具的字面集合，避免与 tools.py 循环导入），`derive_grants()` 对所有档位返回全集；`manifest()` 只发布 `unified`，更新硬边界文案。无只读研究档位。
- `bootstrap.py` / `instance.py` / `api.py` / `console.py` / `web.py`：会话创建统一归一化；工作区与验收命令 gate 用 `is_coding_like()`；Standard 引擎剔除委派工具；无聊天模型的诊断后端在未显式指定档位时回退 Standard；`WebSession` 默认 `unified`。
- `runtime/deep.py` / `guard.py`：20+ 处 `harness == "coding"` 改为 `is_coding_like()`；`harnesses.py` 新增 `GUIDES["unified"]`（本地分析/联网研究/实现三套策略 + 容错报告）。
- 桌面 `components.tsx` 删除任务类型、工具勾选与扩展开关，`main.tsx` 报告卡片中性化并支持 unified；`protocol.ts` 增加 `all_builtin_tools`。
- 新增 `tests/test_unified_harness.py`，改写 `test_capabilities.py` 等旧契约测试。

### Parity 缺口

- 权限批准仍是逐项确认的同步流程；全集工具会让分析类任务在模型误触写工具时弹出批准提示，靠提示词而非工具集约束。
- MCP 工具仍需 Profile 配置并显式授予，未随内置全集自动开放。
- `general`+Standard 路径仅为诊断兼容保留；若未来移除 diagnostic 后端，可一并删除该分支。


## v1.2.1 上下文工程、长任务与大项目代码读取落地（设计文档 Final v2）

按 `CONTEXT_LONGTASK_DESIGN.md`（Final v2，已锁定 4 项默认决策 + clean cut 不兼容历史）完整落地三个工作包，版本号升至 v1.2.1。终态 529 passed / 3 skipped（3 项显式 Docker smoke），`ruff check src tests` 全绿。注意本轮为 clean cut：旧状态目录（schema 12 及更早、会话快照 v4、`persisted-v2`、旧搜索游标与旧摘要格式）启动时明确拒绝，不做自动迁移或兼容。

### A 上下文工程

- 新增 `domain/context_policy.py` 纯函数内核（`CONTEXT_KERNEL_VERSION = "kernel-v3"`，删除 `CONTEXT_POLICY` / `persisted-v2`）与 `runtime/context_kernel.py`；重写 `runtime/context.py` 为 `ContextProjector` 门面，读写 `context_heads` 并在单事务提交 L3/L4。L0 原样、L1 骨架化、L2 证据账本（`COMPACTED_TOOL_TEXT`）为请求期投影，L3 整轮归档（`keep_recent_turns`）、L4 显式 reset/续接持久化 `context_heads`（`revision+1`、`policy_version=kernel-v3`、`compaction_level`、`summary_json`）、`context_archives`、`context_compactions` 与 `context.compacted` / `context.reset` 事件。
- Token 预算公式 `effective = max(1, int((window - output_reserve) * token_budget_ratio))`，`soft` / `compact` 阈值比例校验 `soft_ratio < compact_ratio <= 1.0`；`context.max_context_characters=0` 表示仅用 token 预算。Summary V2 默认 `extractive`，`hybrid` 为显式可选并带缓存与失败回退。
- `PinnedBlock.message()` 固定块以 `role="system"` 参与前缀装配（顺序 `summary` → `pinned_blocks` → `history`），静态前缀按摘要指纹计量并记录 `context.prefix`（`CacheMeter`）。
- 新增 `load_skill` 工具：分层提示 `render_prompt_layered()` 仅注入技能 tier-1 元数据与 memories，正文按需加载；`ContinuationPackage.render_bounded` 提供有界续接包。
- API：`GET /sessions/{id}/context`、`POST /sessions/{id}/compact`、`POST /sessions/{id}/continue`、`GET /sessions/{id}/task`；CLI `context` / `compact`。

### B 长任务

- schema 13 新增 `task_states`、`task_step_attempts`、`schedules` 等表；`migrations.py` 前向迁移框架以显式 `BEGIN IMMEDIATE` 单事务执行每步（失败整体回滚 DDL/版本/审计）。旧状态目录拒绝，空目录直接初始化 schema 13。
- `application/tasks.py` + `infrastructure/tasks.py` 提供 `TaskService` 与 `task_plan` 工具；步骤完成需带 `evidence_refs`，否则 `task_evidence_missing`。`runtime/stop_gate.py` 的 `StopGate` 默认启用，仅在存在 Task Ledger 或配置 `verification_command` 时拦截未完成步骤/未运行或失败验收（作业阶段会计豁免，由 `JobService` 兜底）。
- 作业阶段交接改为 `ContinuationPackage`（取代 250 字 `handoff_summary_chars`），attempt 编号递增，预算软阈值经 `continuation.py` 触发 handoff（`run.handoff` 事件、`job_stage_attempts.status='handoff'`）。`retry_stage` 支持失败指纹与 `force=true`（不可越过 job 硬预算与未决 `dispatched` effect）。
- Job DAG 支持显式 `depends_on`（自环/越界/环校验为 `ValidationError`），`advance()` 以各前序阶段 `verified()` 结果计算就绪集合。`schedules` 表 + `ScheduleService` 宿主调度循环支持周期触发、missed/skip 记录 `schedule.skipped`、overlap 跳过；REST 暴露 schedules CRUD。

### C 大项目代码读取

- 独立 `WorkspaceIndex`（SQLite，`<profile_home>/index/<hash>.sqlite3`，`WORKSPACE_INDEX_VERSION=1`，仅存索引不存源码，损坏时关闭连接并改名/重建）；`archives.py` 强制排除 `index/`。`open_index` / `shared_index` 支持 fresh/refreshing/unavailable/stale 状态与增量刷新。
- `search_files` v2：流式 ripgrep、仅接受 v2 游标（拒绝旧格式为 `search_cursor_invalid`）、支持 `case_sensitive/mode/include/exclude/prefer/context_lines/backend/rank_reason`。`symbols` 接到索引并保留基于 position/offset v2 游标的 Python 回退分页。`repo_map` / `symbols` 支持 `focus_paths`、`max_tokens`。
- 新增 `context_pack` 工具（`context.max_snippet_lines` 控制片段，返回 sections/sha256/symbols）；`infrastructure/lsp_pool.py` 提供 LSP 进程池，无服务器时回退文本/语法路径。
- 读取登记与 `runtime/loops.py` 新检测器：`duplicate_read`、`changed_since_last_read`、`repeated_search`、`no_new_info`、`read_without_progress`；`PROJECT_PROMPT` 同步更新。

### 能力版本、快照与内置工具

- `SCHEMA_VERSION` 12 → **13**；`CAPABILITY_VERSION` 3 → **4**；会话快照 `version=5`；内置工具 20 → **23**（新增 `context_pack`、`load_skill`、`task_plan`，统一授予所有 harness）。
- 版本号同步：`pyproject.toml`、`src/deep_harness/__init__.py`、`desktop/package.json`、`desktop/package-lock.json`（顶层与 `packages[""]`）、`desktop/README.md`、`README.md`、`ARCHITECTURE.md`、`IMPLEMENTATION_SPEC.md`、`DEVELOPMENT.md`、`AGENTS.md`。未触碰第三方依赖版本（如 `cross-dirname 0.1.0`、`gopd/pvutils 1.2.0`、`filetype 1.2.0`）。

### 新增测试

- `tests/test_migrations.py`（6）：v13 基线、旧目录拒绝且字节不变、未来版本拒绝、合成迁移与失败回滚、缺失步骤。
- `tests/test_workspace_index.py`（5）：增量刷新与排除规则、无源码列、损坏重建、v2 游标与 v1 拒绝、索引版 symbols/context_pack 与归档排除 `index/`。
- `tests/test_tasks_and_schedules.py`（5）：Task Ledger 证据要求、Stop Gate 拦截与放行/验收失败、调度触发/overlap/missed 与校验。
- `tests/test_job_dag.py`（2）：`depends_on` 校验与 DAG 顺序验证。
- `tests/test_context_api.py`（1）：context/task 视图初始状态与 compact/reset 事件、revision 递增。
- 桌面端本轮未改动，未执行 `npm run build` / `npm test`。

### Parity 缺口

- LSP 进程池与真实语言服务器长周期运行质量未做实测基准；无服务器时回退路径为文本/语法检索。
- `hybrid` 摘要依赖模型调用，离线回归仅覆盖确定性的 `extractive` 默认路径与失败回退。
- 旧状态目录不提供迁移工具，需新建状态目录；工作区索引不进入归档，恢复后按需重建。
- 调度循环在单 worker 进程内运行；多实例/高可用调度未实现，仍按单实例状态卷边界交付。

## v1.2.2 budget_exhausted 复发修复（预测式预算预留与最终答复不可撤销）

桌面端一次「全面分析项目，绘制出项目的架构图」运行再次以 `部分结果 [budget_exhausted]。未生成完整答复。` 结束（admission `491bdbaa-3fde-4bfa-99a8-28ec0a80354a`）。终态 541 passed / 3 skipped（3 项显式 Docker smoke），ruff 全绿。版本号保持 v1.2.2。

### 现场数据与根因

- 共 11 次模型调用，前 10 次累计 84,242 tokens；`execution.max_run_tokens=100000`、`finalization.budget_ratio=0.85` 的收尾触发线为 85,000，仅差 758 tokens 未触发。
- 第 11 次调用输入 16,937 + 输出 285 = 17,222 tokens，模型返回无工具调用的完整最终答复并已写入 `message.committed` / `model_receipts`；随后的硬检查 `post_totals > max_run_tokens`（101,464 > 100,000）抛出 `budget_exhausted`，`deep.run()` 转为 `partial_coding_result("budget_exhausted")` → `interrupted`，已落库的最终答复被丢弃。
- 上轮修复只豁免 `closing=True` 的收尾调用，但固定 85% 比例预留的余量（15,000）小于一次全上下文调用的真实成本（约 17,000），穿越硬上限的那次调用必然以 `closing=False` 执行并命中事后检查；Standard 的 `_should_finalize` / `_model` 存在同样缺口。
- 桌面「仅重试汇总」虽对该结果显示，但 `claim_summary_retry` 要求存在 `phase=finalizing` 事件；探索阶段耗尽预算的运行没有该事件，点击会被 `summary_retry_denied` 拒绝。

### 修改

- **最终答复不可撤销**：`runtime/guard.py` 在提交回执前按 `totals + 本次 usage` 判断越界；无工具调用的最终答复即使越界也照常提交并完成（Deep 与 Standard 一致），只有仍要调用工具的响应受硬预算约束。
- **预测式预算预留**：`runtime/inference.py` 新增 `last_call_tokens()`（按 rowid 取该 admission 最近一次 `kind=main` 回执的总 token）；Deep `HarnessGuardMiddleware._call` 与 Standard `_should_finalize` 在调用前判断 `total_tokens + last_call_tokens >= max_run_tokens`，命中即进入有界收尾（无工具、`finalization_output_tokens`、`finalization_timeout_seconds`、豁免预算）。`finalization.budget_ratio` 改读配置，不再硬编码 0.85。
- **越界工具批次兜底**：探索调用若仍低估而越界且带工具调用，Deep 不提交、不执行该批次，直接转入有界收尾，运行仍以 `completed` 结束。
- **恢复路径对齐**：`infrastructure/executions.py::claim_summary_retry` 对 `部分结果 [budget_exhausted]` 不再要求 finalizing 事件（仍要求无 dispatched effect，证据校验保留）。
- 新增 4 项回归：无工具最终答复越界仍完成（30+80/100 复现现场）、预留触发提前收尾（40+40+预留）、越界工具批次不执行改收尾、`[budget_exhausted]` 无 finalizing 事件也可仅重试汇总。

### Parity 缺口

- Standard 对带工具调用的越界批次仍以 `budget_exhausted` 中断（预测预留已使其罕见）；统一编码任务实际走 Deep 引擎。
- 预算仍按累计 input+output 计费式统计；本地 Ollama 每轮重发上下文，`max_run_tokens=100000` 约够 8–11 次正常调用，需要更长探索时上调该值或接受收尾摘要。
- 修改仅影响新运行；已中断的旧运行可点「仅重试汇总」恢复为完成，或新建会话；桌面端需重启以加载新代码。

## v1.2.2 运行预算对齐主流 Agent（token 不设限 + 单次输出与工具输出上限）

按上一轮全网调研结论一次性落盘：`max_run_tokens` 改为「0 = 不限」，`max_model_calls=500`，补上单次调用 `num_predict` 与工具输出落盘阈值，并同步放大本地超时/墙钟。终态 546 passed / 3 skipped（显式 Docker smoke），ruff 全绿。版本号保持 v1.2.2。

### `server.yaml` 新默认值

| 配置项 | 旧值 | 新值 |
|---|---|---|
| `execution.max_run_tokens` | 100000 | **0（不限）**，`max_run_tokens_min` 同步为 0 |
| `execution.max_model_calls` / `_max` | 16 / 128 | **500 / 1024** |
| `execution.max_tool_calls` | 64 | **512** |
| `execution.wall_seconds` / `_max` | 600 / 3600 | **7200 / 28800** |
| `job_budget` wall / model / tool / tokens | 1800 / 48 / 192 / 300000 | **14400 / 500 / 512 / 0**（`max_run_tokens_min: 0`） |
| `model.request_timeout_seconds` | 180 | **420**（450–600 见客户 CPU 场景可调） |
| `model.context_window_tokens` | 32768 | **40960**（与 8K 输出预留配套，保持 ~32K 输入上限） |
| `model.context_output_reserve_tokens` | 2048 | **8192** |
| `model.max_output_tokens` | 无 | **8192**（min 256 / max 65536，映射 Ollama `num_predict`） |
| `harness_report.finalization_timeout_seconds` | 45 | **120** |
| `tools.output_spill_bytes` / preview | 无 | **32768** / head 8192 + tail 2048 字符 |

`execution.tool_execution_timeout_seconds` 保持 150 不变（单次工具 await 上限，不随墙钟放大）。

### 代码改动

- **0 = 不限的语义**：`runtime/guard.py`、`runtime/standard.py`、`runtime/inference.py`、`runtime/continuation.py` 中所有累计 token 熔断（85% 触发、预测预留、调用前/后硬检查）在 `max_run_tokens == 0` 时跳过；Deep/Standard 的运行仍受 `max_model_calls`、`wall_seconds`、循环检测、上下文压缩和单次输出上限约束。
- **任务预算**：`application/jobs.py` 的 `JobBudget.max_run_tokens` 允许 0；`validate_plan` 不再把 0 视为「分不到每个阶段」；`attempt_limits` 对 0 透传为不限（应用宿主机限制），并对正数 `max_run_tokens` 仍按阶段拆分并取 `min(共享上限, 份额, 剩余)`。
- **单次输出上限**：`ModelSettings` 新增 `max_output_tokens`；`runtime/models.py::ollama_model` 传入 `ChatOllama(num_predict=max_output_tokens)` 并记录到模型 identity；`application/instance_config.py` 的实例模型默认窗口/超时改读 `server.yaml`。
- **工具输出落盘**：`ToolGateway.execute` 在结果超过 `tools.output_spill_bytes` 时把完整输出发布为 artifact（`origin=result`，`text/plain`），模型只收到头/尾预览与 artifact id。JSON 对象结果走结构化裁剪（保留 `path`/`sha256`/`exit_code` 等字段，只截断超长字符串），`coding_evidence`、guard 的 bash 摘要等解析路径不受影响；artifact 存储不可用时退化为纯文本预览并标注未持久化。
- **测试**：`test_model_config.py` 断言新默认值与 `num_predict`；`test_coding_budget_finalization.py` 新增 `max_run_tokens=0` 下百万 token 探索不触发收尾；新增 `test_tool_output_spill.py` 覆盖 JSON 结构保留与纯文本头尾预览两种落盘路径；更新 `test_context_budget.py` 的输出预留断言。

### Parity / 运维提示

- 旧会话的 `runtime` 快照里保存着创建时的 `model` identity（不含 `max_output_tokens`）与旧 `execution` 快照；正在进行的旧会话需新建，或重启桌面端后新开会话使用新值。
- 本地 Ollama 的 420s 请求超时是整次 prefill+decode 的上限；若机器为纯 CPU 或模型部分 offload 导致 8K 输出超过 420s，可在 `server.yaml` 调高到 600（上限 `request_timeout_seconds_max: 1800`）。
- `max_run_tokens=0` 时真正节流的是 `wall_seconds=7200`（约 120–240 次实测调用）与 `max_model_calls=500`；云端付费模型建议改回正整数作为成本熔断。

## v1.2.2 编码任务无结论修复（Markdown 最终答复 + 收尾保留上下文 + 移除交付物硬门）

桌面端一次「全面分析项目，绘制出项目的架构图」在 52 秒、6 次模型调用后以「未取得可用答复」结束（会话 `c66f9f6e-1156-423f-9d72-68bd4d6c060f`）。不考虑旧会话兼容，按主流 Agent 的做法重做最终答复与收尾链路。终态 554 passed / 3 skipped（显式 Docker smoke），ruff 全绿；桌面 `npm run build`、`npm run typecheck`、`npm test`（13 passed / 7 skipped）均通过。版本号保持 v1.2.2。

### 根因（三处叠加）

1. `guard.py` 的 `deliverable_write_required` 硬门在 `awrap_tool_call` 中拒绝读取，且 `exploration_batches` 把正在执行的当前 AI 消息也算成已完成批次，导致「列目录后的第一次 `read_files`」就被拒；错误提示又引导模型调用需逐次审批的 `project_instructions`，模型在 `list_files`/`project_instructions` 之间反复重试，3 次后触发 `path_oscillation` 强制收尾。
2. 收尾调用把完整对话替换成 9K 证据片段并把 Ollama 输出硬压到 `finalization_output_tokens=640`；模型生成的「summary + mermaid + evidence」JSON 在 `eval_count=640, done_reason=length` 处被截断。
3. `coding_report_body` 对解析失败的 ` ```json ` 直接清空，产出 `"Coding report could not be formatted."` / `unavailable`，已生成的架构结论被整体丢弃。

### 修改

- **最终答复改为 Markdown**：`runtime/harnesses.py` 的 `coding`/`unified` GUIDES 删除 JSON 信封与示例，改为自然语言 Markdown（图表请求包含 fenced mermaid，引用实际读取的路径）；`coding_report_body` 仅做长度有界截断，不再解析或清空 JSON；`deep.py::_coding_report` 直接以模型正文为 `summary`，`evidence` 由实际 reads 回执生成，`changes` 取工作区 diff，`tests` 取命令回执，`limitations` 由运行时验收状态生成，正文为空时用 `project_facts` 兜底，`report_status` 恒为 `markdown`。`research`/`research_web` 的严格 JSON 契约保持不变。
- **收尾调用共享正常上下文与额度**：`guard.py::finalization_instruction` 取代 `finalization_messages` 的证据摘要；`_finalize_call` 保留已投影的完整对话并追加一条收尾指令，`tools=[]`，删除 `num_predict=640` 覆盖，沿用 `model.max_output_tokens=8192`；`harness_report.finalization_timeout_seconds` 120 → **420**，删除 `harness_report.finalization_output_tokens`（`context.py` 不再保留 640 fallback）。响应 `done_reason`/`finish_reason == "length"` 时保留正文并写入 `response_metadata.harness_truncated=true`。`deep.py::retry_summary` 复用同一收尾指令，经 `ContextProjector` 投影完整历史后调用模型。
- **移除交付物硬门**：删除 `awrap_tool_call` 的拒绝与 `_call` 的工具收窄；`exploration_batches` 只统计已有 ToolMessage 的已完成批次；达到 `loops.deliverable_write_after_batches` 后仅在系统提示追加一次非阻塞 `DELIVERABLE_REMINDER`（不隐藏工具、不强制写文件），真正的循环由现有 loop 检测与有界收尾处理。
- **项目指令审批复用**：`capabilities.py` 新增只读作用域 `instructions:workspace`（包含在 `file_operations` 与 `READ_ONLY_SCOPES`，`ask`/`auto` 均为 `per_round` 且加入 `REUSABLE_SCOPES`）；`permissions.py::classify` 将工作区内的 `project_instructions` 归入该作用域，工作区外仍归 `outside:workspace`，同一 admission 的后续读取不再重复弹窗。
- **桌面端**：删除「已保留模型答复」「未取得可用答复」两条降级提示分支，`CodingReport.report_status` 收敛为 `'markdown'`；重新构建 `desktop/dist` 与 `src/deep_harness/transports/web_static`。
- **清理**：移除不再使用的 `is_observed_reference`、`coding_tool_excerpt` 等死代码。

### 测试

- 新增/更新：列目录后紧接 `read_files` 正常执行且带 mermaid 的 Markdown 答复以 `markdown` 状态完成；截断响应（`done_reason=length`）保留正文并记录 `harness_truncated`；收尾调用保留完整工具上下文并追加指令；`project_instructions` 同一 admission 第二次读取复用批准；`exploration_batches` 不计正在执行的当前消息；审批作用域矩阵与配置默认值断言。
- 旧行为断言更新：coding 报告 `unavailable` → `markdown`、运行时证据 source 带行范围、架构请求不再断言工具收窄为 `["write"]`。

### 运维提示

- 运行快照中的 `harness_contract` 指纹因 GUIDES 变化而更新，旧会话需新建（已按需求不考虑旧会话兼容）；重启桌面端加载新 Python 与服务端配置。
- 收尾调用现在与普通调用共用 420s 超时与 8K 输出上限；若本地纯 CPU 仍超时，可继续调高 `model.request_timeout_seconds` 与 `harness_report.finalization_timeout_seconds`。

## v1.2.2 移除 project_instructions 专用工具，改为自动加载项目指令

按“读取项目是通用能力，不应是单独工具”的结论重构：删除 `project_instructions` 工具、`instructions:workspace` 权限作用域和 `project_instructions_required` 写入硬门；每个 admission 构造运行时自动把工作区根 `AGENTS.md` 注入系统提示词，嵌套目录指令由通用 `read_files` 按需读取。`CAPABILITY_VERSION` 4 → 5。终态 558 passed / 3 skipped，ruff 全绿；桌面 `npm run typecheck`、`npm test`（13 passed / 7 skipped）、`npm run build` 通过。版本号保持 v1.2.2。

### 实现细节

- **新模块** `application/project_instructions.py`：迁入原 `instruction_paths`/`instruction_version`；`load_project_instructions` 按 `workspace.project_instructions_max_chars`（`server.yaml`，默认 24000）有界读取，UTF-8 解码失败/越界/读取期间变化会跳过并告警，不阻塞 session；超上限截断并标记 `incomplete`；返回指令 digest 与版本快照。`render_project_instructions` 生成带来源/版本/“从属于用户与宿主权限”声明的系统提示词章节；`with_project_instructions` 将其追加到运行时系统提示词。
- **运行时**：`runtime/deep.py` 在 `__init__` 生成 `prompt = with_project_instructions(system_prompt_for(...), workspace, gateway.path)`，子代理运行时自动继承同一加载逻辑；删除 `_require_project_instructions` 与 `write/edit/apply_patch` 调用点；`runtime/standard.py` 构造 `self.system_prompt` 并用于投影；`runtime/inference.py` 新增 `_system_prompt(runtime)`，优先使用 `runtime.system_prompt`（deep/standard 共用），避免 `Inference` 绕过自动注入。指令位于 system prompt，不进入消息投影，`context.compacted` 后仍保留；下一 admission 重新读取最新版本。
- **工具/权限清理**：`tools.py`、`workspace.py`、`domain/plan.py`、`capabilities.py` 移除 `project_instructions` 参数模型、描述、分发、只读/编码工具集合与 `SCOPE_INSTRUCTIONS`；`permissions.py` 移除专用分类分支，并从 `SENSITIVE_NAMES` 去掉 `agents.md`/`claude.md`，使通用 `read_files` 读指令文件归普通 `file_read:workspace` 免受审批；`.env`/密钥/`.git` 等敏感边界保持不变。
- **提示词**：`workspace.py::PROJECT_PROMPT` 说明根项目指令已自动加载，进入子目录时用 `read_files` 查看适用的 `AGENTS.md`；`deep.py` 的 apply_patch/verify 说明改为按 coding-like harness 附加，不再依赖已删除工具。
- **兼容性**：能力清单与工具集变化使旧会话快照不兼容，按既有策略需新建会话；无数据库 schema 变更。

### 测试

- 新增 `tests/test_project_instructions.py`：deep/standard 运行时自动注入根指令且不含嵌套指令；不调用专用工具直接 `write` 分析 Markdown 成功；嵌套 `AGENTS.md` 可经 `read_files` 读取；下一 admission 重新加载更新的指令；`context.compacted` 后指令仍在 system prompt；超限截断/非 UTF-8/缺失文件降级不阻塞；祖先顺序；缺失指令保持 prompt 不变。
- 删除旧 `project_instructions` 审批与硬门测试；更新 `test_approval_reuse.py`（`AGENTS.md` 读取归 `file_read:workspace`、移除 `instructions:workspace`）、`test_capabilities.py`（工具集合 22 个、`ALL_BUILTIN_TOOLS == TOOL_ARGUMENTS`）。
