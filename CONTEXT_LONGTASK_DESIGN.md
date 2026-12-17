# 上下文工程、长任务与大项目代码读取：最终实现方案

- 状态：**Final v2（已按本方案 clean cut 落地于 v1.2.1）**
- 基线版本：v1.2.0 → 落地版本：v1.2.1
  - `SCHEMA_VERSION = 12`（26 张业务表）→ 本方案 **clean cut 到 schema 13**
  - `CAPABILITY_VERSION = 3` → **4**，`CONTEXT_POLICY = "persisted-v2"` → **只保留 `kernel-v3`**
  - 20 个内置工具 → **23 个**，Standard / Deep 双运行引擎，`unified` harness
- 适用入口：CLI、REST API（`transports/api.py`）、Web 实例（`transports/web.py`）、Electron 桌面端
- 关联文档：`ARCHITECTURE.md`（现状架构）、`IMPLEMENTATION_SPEC.md`（不变量）、`DEVELOPMENT.md`（能力与 parity 记录）

本文把上一轮方案落到可实施的接口、数据模型、算法、状态机和验收标准。所有实现必须服从 `IMPLEMENTATION_SPEC.md` 中的执行权、回执、对账与审批不变量；新能力只增加“投影、规划、索引”三类可重建或可审计状态，不改变“模型提议、宿主裁决”的边界。

> **已锁定的最终决策（本轮确认）**
>
> 1. **`summary_mode` 默认 `extractive`**：确定性抽取作为唯一默认；`hybrid` 保留为显式配置的可选项，带缓存、次数上限与失败回退。
> 2. **`stop_gate.enabled` 默认 `true`**：适用于所有会话（含交互会话）；仅当会话存在 Task Ledger 或配置了 `verification_command` 时产生实际拦截，普通问答/无台账会话无额外行为。
> 3. **作业 `retry_stage` 允许 `force=true`**：可突破最大 attempt 数与失败指纹限制，但**不可**绕过硬总预算上限与未决 `dispatched` effect；必须写审计事件（操作员、理由、`forced=true`）。
> 4. **归档默认且强制排除 `index/`**：`archives.py` 不打包工作区索引目录；恢复后索引不存在，按需后台重建，不进入备份一致性保证。
> 5. **不支持历史对话 / 旧状态目录兼容（clean cut）**：删除 `LegacyContextProjector`、`persisted-v2`、v4 快照兼容、v12 迁移与旧游标/旧摘要格式；仅支持 schema 13 新基线。旧状态目录启动时明确拒绝，不自动修改或删除。

---

## 1. 背景、现状锚点与目标

### 1.1 现状锚点（源码核对）

| 领域 | 现有实现 | 具体问题 |
| --- | --- | --- |
| 上下文预算 | `application/config.py::ExecutionSettings`、`server.yaml` 的 `execution.max_context_characters = 96000`；`runtime/guard.py::_identity/_project`、`runtime/standard.py::_model` 各自投影；模型侧 `LangChainModel.context_budget_bytes = (window - reserve) * 4` | 预算单位是字符/字节近似，不是 token；两套投影逻辑（Guard 删尾部并只汇总用户消息，Standard 归档整轮）行为不一致；`ContextProjector` 只在溢出后归档，没有阈值前治理 |
| 压缩 | `runtime/context.py`：`summarize()` 取用户消息前 512 字；`micro_compact()` 替换除最后一条外的全部工具消息为占位并附 `domain/evidence_ledger.py` 账本；`clip_tool_outputs()` 首尾裁剪 | 没有分级漏斗；摘要丢失助手结论、文件变更、命令结果和未决问题；`summary_version` 恒为 1；只有 `context.compacted` 单一事件 |
| 已具备但未接线 | `domain/context_workbench.py`（BudgetBlock、ContinuationPackage、check_integrity、budget_from_limits）、`domain/prompt_layers.py`（assemble_prefix、append_dynamic）、`domain/cache_metrics.py`（CacheMeter、INVALIDATION_CAUSES）、`infrastructure/knowledge.py`（render_prompt_layered、render_skill_tier2）、`application/repo_map.py::render_prefix()` | 纯领域能力未进入运行时请求路径；`bootstrap.py` 仍用 `render_prompt` 生成单层 `session.prompt`；`RuntimeState.observe_prefix` 只记录指纹，不汇总缓存命中/失效原因 |
| 长任务 | `application/jobs.py`：`StagePlan` 含 `title/goal/acceptance/group/read_only/verify/verification_command/step`；`enqueue()` 把前序阶段报告截成 `stage_report.handoff_summary_chars = 250` 和最多 2 个 artifact；`JobLedger.attach()` 固定写 `attempt=1`；预算按 `value // count` 静态均分 | 阶段间信息断崖；没有跨阶段/跨 attempt 的结构化任务状态；预算耗尽走 `partial_coding_result → interrupted → blocked`，不能自动续跑；没有阶段依赖 DAG；`domain/schedule.py` 没有宿主循环 |
| 大项目读取 | `application/workspace.py`：`search_files()` 先尝试 `rg_search()`，仅当候选文件 < 48 且总量 < 1MB 才走 ripgrep，否则 Python 逐文件扫描，`workspace.search_max_files = 200`；`search_context()` 只取前 3 个命中片段 | 大仓库几乎总退回慢路径且易触发 `file_limit`；游标每页从根开始遍历；只支持字面搜索；没有“一次调用打包多文件上下文”的工具 |
| 仓库地图 | `application/repo_map.py::RepoMapService._files_signature()` 每次调用 `workspace.rglob("*")` 全量扫描（不跳目录）；结果只在内存；`render_prefix()` 无调用方 | 大仓库首次/刷新成本高；没有跨会话复用；符号索引不落盘；`symbols` 只支持 Python AST 扫描且最多 200 文件 |
| 导航与指令 | `infrastructure/lsp.py::navigate()` 每次请求新起语言服务器进程并在结束时杀掉；`project_instructions()` 每次遍历读取 `AGENTS.md` | 无进程复用与文档同步；大仓库重复扫描项目指令 |
| 循环检测 | `runtime/loops.py` 已有 `repeated_batch/path_oscillation/repeated_read/read_saturation`，Standard 接入；Deep `guard.py` 部分接入 | 缺少“重复搜索”“无新信息轮次”“只读不推进”检测；检测与上下文预算未联动 |

### 1.2 目标

1. **上下文工程**：统一 Standard/Deep 的投影入口；token 预算；L0–L4 渐进压缩；结构化 Summary V2；ContinuationPackage；压缩全程可审计、可重放、不丢权威事实；前缀稳定且缓存可观测；技能按需加载。
2. **长任务**：引入任务级 Task Ledger；阶段交接由结构化延续包驱动；预算软阈值自动交接为同阶段下一 attempt；失败指纹约束重试；Stop Gate 阻止“未完成/未验证就宣告完成”；作业阶段支持显式 `depends_on`；定时调度接入宿主循环。
3. **大项目代码读取**：工作区外可重建的持久符号索引；`search_files` 改为真正的流式 ripgrep 检索；新增只读 `context_pack` 工具合并“搜索 + 定位 + 片段读取”为一次有界调用；`repo_map`/`symbols` 使用索引增量刷新；LSP 进程池；读取登记与变更感知；循环检测扩展。

### 1.3 非目标

- 不引入向量数据库或跨仓库全局服务；不把源码全文写入索引或业务库。
- 不改变工具审批模型（`ask/auto/full`、7 类 scope）、不放松路径/敏感文件限制。
- 不改变“已派发但结果未知的效果绝不自动重试”的规则，不改变对账协议。
- 不把上下文压缩变成物理删除：`messages`、`context_archives`、`events`、`checkpoints.db` 始终保留完整记录。
- 不在本设计中实现多 worker、OTel SDK/OTLP、A2A、多模型路由或远程云端执行（属于其他工作包）。

### 1.4 硬不变量（实现必须保持）

| 编号 | 不变量 | 落实点 |
| --- | --- | --- |
| I1 | 压缩只改写“投影视图” | 只新增 `context_heads`/`context_archives`/`context_compactions` 记录与投影结果，不删除/改写 `messages` 行 |
| I2 | 工具调用与结果配对永不被破坏 | L1/L2 只替换 `tool` 消息的 `content`，保留消息槽位与 `tool_call_id`；L3 只归档完整轮次 |
| I3 | 回放确定性 | 投影是 `(policy_version, head.revision, persisted messages, tool specs, prompt prefix, workspace 投影输入)` 的纯函数（除已持久化的摘要缓存）；同一输入必须产生同一 digest |
| I4 | 冻结策略优先于当前配置 | 会话创建时冻结工具 schema、模型、执行、上下文与续跑配置；运行期不因配置修改漂移；已创建会话按其冻结快照运行，不做跨版本旧对话兼容 |
| I5 | 模型提议、宿主裁决 | 新工具（`context_pack`/`task_plan`/`load_skill`）全部经过 `ToolGateway` 校验、计数与事件审计；`task_plan` 的宿主状态修改必须在 `assert_claim` 事务内完成 |
| I6 | 不自动重派未知效果 | 续跑、Stop Gate 拒绝、压缩都不能跨过 `effects.status = 'dispatched'`；存在未决派发时只允许对账，不允许续跑 |
| I7 | 摘要不成为事实来源 | 审批决定、effect 回执、文件哈希、退出码、计划状态的事实来源始终是台账；摘要只做描述性补充，并经 integrity 校验 |
| I8 | 索引不是真相源 | `WorkspaceIndex` 只存路径/符号/引用元数据；返回给模型的任何源码片段必须现场读盘并校验哈希，索引不可用或过期时透明回退到 live 搜索 |

---

## 2. 总体设计

### 2.1 新增模块与职责

| 模块 | 类型 | 职责 |
| --- | --- | --- |
| `infrastructure/migrations.py` | 新增 | 前向 schema 迁移框架（供 v13 之后的版本使用）：注册表、单步事务、校验和、备份；v12 不做迁移 |
| `domain/context_policy.py` | 新增 | 纯函数：预算计算、分级判定、消息分段、token/字符/字节三重约束、投影计划数据结构 |
| `domain/task_state.py` | 新增 | 纯函数：任务计划步骤状态机、失败指纹、期待步骤校验、续接包内容整理 |
| `runtime/context_kernel.py` | 新增 | 统一投影内核：token 计量、L0–L4 漏斗执行、ObservationIndex、Summary V2 提取、完整性校验 |
| `runtime/context.py`（改造） | 改造 | `ContextProjector` 门面：读取/写入 `context_heads`、事务提交 L3/L4；唯一实现 `kernel-v3`，不再保留 `persisted-v2` 投影器 |
| `runtime/continuation.py` | 新增 | 作业 attempt 预算软阈值判定、交接信号生成、Stop Gate 反馈消息构造与调用计数 |
| `runtime/stop_gate.py` | 新增 | 完成前检查：计划未完成步骤、验收命令回执、证据引用；返回拒绝原因与反馈文本 |
| `application/tasks.py` + `infrastructure/tasks.py` | 新增 | Task Ledger 服务与持久化；计划更新、证据归并、attempt 记录、续接包构建 |
| `application/schedules.py` + `infrastructure/schedules.py` | 新增 | 持久化调度表、宿主轮询循环、触发与幂等提交、重叠跳过策略 |
| `infrastructure/workspace_index.py` | 新增 | 独立 SQLite 索引：清单、符号、引用、导入、文档标题；增量刷新；符号/字面候选查询 |
| `application/context_pack.py` | 新增 | `context_pack` 工具实现：查询词规划、候选召回、排序、片段读取与 token 预算打包 |
| `infrastructure/lsp_pool.py` | 新增（或并入 `lsp.py`） | 按 Profile/工作区/语言复用语言服务器进程，文档同步、超时、重启退避、空闲回收 |
| `application/config.py` / `server.yaml` | 改造 | 新增 `context`、`continuation`、`stop_gate`、`workspace_index`、`lsp_pool` 配置段与边界；新增分组 Pydantic 模型 |
| `application/capabilities.py` / `application/tools.py` / `application/workspace.py` | 改造 | 注册 `context_pack`、`task_plan`、`load_skill`；增强 `search_files`/`repo_map`/`symbols`；工具 schema 冻结回放 |
| `application/jobs.py` / `infrastructure/jobs.py` | 改造 | 任务台账联动、attempt 编号、续跑、DAG 就绪判定、预算剩余汇总 |
| `bootstrap.py` / `application/session_runtime.py` / `runtime/*` | 改造 | 装配 ContextKernel、冻结策略与工具 schema、Stop Gate/Continuation、调度循环启停 |
| `transports/api.py` / `transports/web.py` / `cli.py` | 改造 | 上下文检查/压缩/续跑、任务与作业状态、调度管理 |

依赖方向保持现有约束：`domain/*` 不依赖 LangChain/FastAPI/SQLAlchemy；`runtime/*` 可以使用框架适配但业务裁决在 application/infrastructure；新工具执行仍通过 `ToolGateway`。

### 2.2 请求路径与组件关系

```
                       ┌────────────────────────── ProfileApplication ──────────────────────────┐
                       │ SessionRuntime: 冻结 tools/context_policy/model/execution；校验绑定       │
                       │ ProfileHost: RunSlots、ModelSlots、Task/Job/Schedule 服务、WorkspaceIndex  │
                       └───────────────┬───────────────────────────────┬──────────────────────────┘
                                       │                               │
                    ┌──────────────────▼───────────────┐   ┌───────────▼──────────────────────┐
                    │ StandardRuntime / HarnessRuntime │   │ JobService                        │
                    │  同一 ContextProjector 门面        │   │  Task Ledger / attempts / DAG     │
                    │  同一 StopGate + Continuation     │   │  continuation → 新 session+admission│
                    └──────┬───────────────────────────┘   └───────────┬──────────────────────┘
                           │                                           │
          ┌────────────────▼─────────────────┐            ┌────────────▼─────────────────────┐
          │ ContextKernel (token, L0-L4,     │            │ ToolGateway (权限/审批/回执)      │
          │ SummaryV2, ObservationIndex)     │            │  context_pack / task_plan / ...   │
          └───────┬───────────────┬──────────┘            └───────┬──────────────────┬────────┘
                  │               │                               │                  │
       ┌──────────▼─────┐ ┌───────▼────────┐            ┌─────────▼───────┐  ┌───────▼────────┐
       │ business.db    │ │ checkpoints.db │            │ WorkspaceIndex  │  │ LSP Pool       │
       │ schema 13      │ │ (状态图, 不改)  │            │ 独立 sqlite     │  │ (可选复用)      │
       └────────────────┘ └────────────────┘            └─────────────────┘  └────────────────┘
```

关键边界：

- `ContextKernel` 是同步纯函数集合为主，`ContextProjector` 负责异步读取/事务持久化。两套 runtime 只通过 `ContextProjector.project(...)` 获取 `ProjectedContext`，不再各自实现投影。
- `Task Ledger` 属于业务库，与 `jobs`/`admissions` 同一事务域；`WorkspaceIndex` 属于可丢弃缓存库，与业务库无外键/事务耦合。
- 所有从上下文投影进入模型的消息必须经过同一 `canonicalize_messages`（按字段固定顺序、稳定 JSON），保证 digest 一致。

### 2.3 版本边界：clean cut（不做历史兼容）

本方案**明确不兼容历史对话与旧状态目录**，以换取单一实现路径、更低的维护成本与更干净的契约：

1. **上下文投影**：全系统只存在 `CONTEXT_KERNEL_VERSION = "kernel-v3"` 一套投影实现。
   - 删除 `CONTEXT_POLICY` / `persisted-v2` 分支、`LegacyContextProjector` 与按快照字符串/对象双形态分发逻辑；`context_heads.policy_version` 仅写 `kernel-v3`。
   - 会话创建时把 `ContextPolicy` 及 `UsageReport` 相关设置冻结进 `context_projection` 对象；所有读取路径都按对象解析。不存在旧会话，因此不需要为字符串旧值保留分支或 golden 投影器。
   - 不再支持 `summary_version = 1`；结构化摘要统一为 `summary-v2`。
2. **工具 schema 冻结**：
   - 会话快照 `version = 5` 为唯一版本；不保留 v4 快照兼容分支，不保留 `preserve_tool_binding()` 等历史逻辑。
   - 工具 schema 仍在会话创建时冻结，并在运行时从绑定读取发送给模型（用于保证同一会话跨重启/回放的确定性）；但校验不再以“当前代码 regenerated schema == 冻结 schema”为条件，而是要求冻结 schema 的每个工具名当前存在可执行器且参数可被当前 Pydantic 模型接受。
3. **数据库与归档**：
   - 业务库基线直接改为 **schema 13**：全新库按 `metadata` 建 v13；`user_version` 为 `1..12` 的旧库（包括 v12）→ `DomainError("schema_unsupported", "Clean-cut release requires a new state directory (schema v13).")`，不修改文件、不尝试迁移。
   - `archives.py` 只接受当前 schema 版本（13）的归档；旧版本归档拒绝恢复并提示新建 Profile。
   - 迁移框架（`infrastructure/migrations.py`）保留，用于 **v13 → 未来版本** 的升级；本版本迁移注册表为空（或仅注册 v13 基线记录），测试用注入的合成迁移验证机制。
4. **明令删除的旧路径**：`context.kernel_enabled`、`summary_mode` 以外的 legacy 摘要渲染、`search_files` 游标 v1、`stage_report.handoff_summary_chars` 时代的 250 字交接、`run.stage` 旧兼容分支、v12 状态目录升级逻辑、旧版归档迁移。相关旧测试同步改写为新契约测试，不保留“旧行为并存”的双测试集。

---

## 3. 数据模型与迁移（schema v13）

### 3.1 版本基线与前向迁移框架（`infrastructure/migrations.py`）

本版本 **clean cut 到 schema 13**，不实现 `12 → 13` 迁移：

| `user_version` | 判定 | 行为 |
| --- | --- | --- |
| 0 且无业务表 | 新库 | 按当前 `metadata` 建表、建 FTS/触发器/热索引、写 `user_version = SCHEMA_VERSION = 13`，并插入 `schema_migrations` 基线记录 |
| 0 且有非空表 | 未知目录 | `DomainError("schema_unsupported", "Use a new state directory for this release")`，不修改文件 |
| `1..12`（含 v12） | 旧版本库 | **拒绝启动**：`DomainError("schema_unsupported", "Clean-cut release requires a new state directory (schema v13).")`；不备份、不迁移、不删除任何文件 |
| `13` | 当前库 | 校验必需表、列超集、FTS/热索引存在（与现有 `validate_tables` 等价） |
| `>13` | 过新库 | `DomainError("schema_too_new", ...)` |

迁移框架仍保留，供 **v13 → 后续版本** 使用（当前 `MIGRATIONS = ()`，启动路径在版本等于 `SCHEMA_VERSION` 时不触发迁移；测试通过注入合成注册表验证下列机制）：

```python
@dataclass(frozen=True)
class Migration:
    to_version: int
    checksum: str                       # 由 steps 的规范化 SQL 文本计算，防止脚本被静默改动
    steps: tuple[str | Callable, ...]   # SQL 或接收 AsyncConnection 的幂等 Python 步骤
```

未来存在 `SCHEMA_VERSION > user_version` 时（`user_version >= 13`）的执行流程：

1. 读取 `PRAGMA user_version`、表集合、`PRAGMA journal_mode`；`PRAGMA wal_checkpoint(TRUNCATE)`；启动早期尚无其他连接。
2. 使用 SQLite 在线备份 API 生成 `<profile_home>/backups/business-pre-v{from}-to-v{to}-{utc}.db`；校验备份 SHA-256 并检查磁盘剩余空间至少为库大小 2 倍，否则抛 `schema_backup_failed`，不迁移。
3. 单连接 `BEGIN IMMEDIATE` 下逐步执行：每步 DDL/DML + `PRAGMA user_version = n` + `INSERT INTO schema_migrations(...)` 同一事务提交；某步失败回滚该步并抛 `DomainError("schema_migration_failed", ...)`。
4. 全部步骤完成后执行结构校验（表、列、FTS、热索引）再释放；记录启动审计（from/to、耗时、备份路径、checksum）。
5. `archives.py` 恢复归档时 **仅接受 manifest 中 schema 版本 == 13（当前版本）**；低于 13 的旧归档明确拒绝（`schema_unsupported`），更高版本拒绝（`schema_too_new`）。恢复后不调用迁移器。

### 3.2 新增/变更表（schema 13 全新基线，SQLAlchemy Core 声明于 `schema.py`）

由于不兼容旧库，**所有新增列直接写入对应 `Table` 定义**，不写 `ALTER TABLE` 升级脚本，也不做旧行回填/默认值兼容。以下 DDL 为 v13 最终结构的等价示意。

**A. 任务台账**

```sql
CREATE TABLE task_states (
  id TEXT PRIMARY KEY,
  job_id TEXT REFERENCES jobs(id) ON DELETE CASCADE,
  session_id TEXT REFERENCES sessions(id) ON DELETE CASCADE,
  status TEXT NOT NULL DEFAULT 'active',        -- active | blocked | completed | abandoned
  goal TEXT NOT NULL,
  acceptance JSON NOT NULL,                    -- list[str]
  plan JSON NOT NULL,                          -- list[StepState]，见 §6.1
  facts JSON NOT NULL,                         -- 结构化事实，见 §6.1
  revision INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  CHECK ((job_id IS NOT NULL) + (session_id IS NOT NULL) = 1)
);
CREATE UNIQUE INDEX ux_task_states_job ON task_states(job_id) WHERE job_id IS NOT NULL;
CREATE UNIQUE INDEX ux_task_states_session ON task_states(session_id) WHERE session_id IS NOT NULL;

CREATE TABLE task_step_attempts (
  task_id TEXT NOT NULL REFERENCES task_states(id) ON DELETE CASCADE,
  step_id TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  admission_id TEXT,
  session_id TEXT,
  status TEXT NOT NULL,                        -- started | completed | failed | handoff | blocked | abandoned
  reason TEXT,
  failure_fingerprint TEXT,
  evidence JSON,
  started_at REAL NOT NULL,
  ended_at REAL,
  PRIMARY KEY (task_id, step_id, attempt)
);
CREATE INDEX ix_task_step_attempts_admission ON task_step_attempts(admission_id);
CREATE INDEX ix_task_step_attempts_failure ON task_step_attempts(task_id, failure_fingerprint);
```

**B. 作业尝试扩展（`job_stage_attempts` 仍保留“会话+预算分配”职责）**

`job_stage_attempts` 的 v13 最终列在 `schema.py` 中直接声明：在现有 `job_id/position/attempt/session_id/limits` 基础上增加：

```sql
status TEXT NOT NULL DEFAULT 'attached',      -- attached | handoff | completed | failed | blocked
failure_fingerprint TEXT,
continuation_reason TEXT,
started_at REAL,
ended_at REAL
```
（索引 `ix_job_stage_attempts_admission ON job_stage_attempts(job_id, position, attempt)` 直接随表创建。）

- `JobLedger.attach()` 改为在同一事务中 `SELECT COALESCE(MAX(attempt), 0) + 1` 取下一 attempt，写入新行（`status='attached'`），不再硬编码 `attempt=1`。`job_stages` 唯一行对应阶段，attempt 明细在 `job_stage_attempts`。不存在需要解释的历史行。

**C. 上下文字典扩展与压缩审计**

`context_heads` 的 v13 最终列（`schema.py` 直接声明）：

```sql
-- context_heads: session_id PK, revision, dropped_ids, summary, summary_version
policy_version TEXT NOT NULL DEFAULT 'kernel-v3',
summary_version INTEGER NOT NULL DEFAULT 2,   -- 仅支持 2
compaction_level TEXT,
summary_json JSON,                            -- Summary V2
summary_digest TEXT,
facts_digest TEXT,
updated_at REAL
```

```sql
CREATE TABLE context_compactions (
  id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
  revision INTEGER NOT NULL,
  admission_id TEXT,
  level TEXT NOT NULL,                         -- L3 | L4（L1/L2 为请求期纯变换，见 §5.4）
  reason TEXT NOT NULL,                        -- compact_ratio | overflow | operator_soft | operator_reset | continuation
  policy_version TEXT NOT NULL,
  tokens_before INTEGER NOT NULL,
  tokens_after INTEGER NOT NULL,
  estimated INTEGER NOT NULL DEFAULT 1,        -- 1=估算, 0=精确
  archived_messages INTEGER NOT NULL DEFAULT 0,
  summary_digest TEXT,
  facts_digest TEXT,
  summary_json JSON,
  created_at REAL NOT NULL,
  UNIQUE (session_id, revision)
);
CREATE INDEX ix_context_compactions_session ON context_compactions(session_id, revision);
```

- `context_heads.summary`（非空文本）继续写入：由 `summary_json` 渲染的稳定文本，与 `summary_json` 保持一致；不存在旧格式写入路径。
- `policy_version` 只写 `kernel-v3`；读取时若遇到其他值（理论不会发生）抛 `context_integrity_failed` 而非回退。

**D. 调度表**

```sql
CREATE TABLE schedules (
  id TEXT PRIMARY KEY,
  target_type TEXT NOT NULL CHECK (target_type IN ('session','job')),
  target_id TEXT NOT NULL,                     -- session id 或 job 模板标识
  text TEXT NOT NULL,                          -- session 输入 / job 描述
  spec JSON NOT NULL,                          -- {interval_seconds, anchor_epoch, catch_up, overlap, template?}
  enabled INTEGER NOT NULL DEFAULT 1,
  last_fire REAL,
  next_fire REAL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX ix_schedules_due ON schedules(enabled, next_fire);
```

**E. 迁移记录表**（随 v13 新库创建）

```sql
CREATE TABLE schema_migrations (
  version INTEGER PRIMARY KEY,
  checksum TEXT NOT NULL,
  applied_at REAL NOT NULL,
  backup_path TEXT
);
```

- 新库建库时插入 `version=13` 基线记录（checksum 为迁移注册表基线常量）；后续版本升级追加记录。

**F. 模型回执的调用分类**

`model_receipts` 在 v13 中直接声明 `kind TEXT NOT NULL DEFAULT 'main'`（`main | summary`），并创建 `ix_model_receipts_admission_kind ON model_receipts(admission_id, kind)`。

用途：`runtime/inference.py::usage_totals()` 的 `model_calls` 只统计 `kind='main'`，保持 `execution.max_model_calls` 现有语义；token 仍合计所有 kind，避免摘要调用变成“免费预算”。摘要调用写入 `kind='summary'`，设置独立上限（见 §5.5）。

### 3.3 独立工作区索引库（非业务 schema）

- 路径：`<profile_home>/index/<fingerprint(workspace_realpath)[:16]>.sqlite3`；目录权限 0700、文件 0600（POSIX；Windows 继承 Profile 目录 ACL）。
- 不进入业务库；**`archives.py` 强制排除 `index/` 目录**（不作为可配置项，见 §2.3 决策 4）：索引是纯可丢弃缓存，不参与归档一致性；Profile 备份/恢复后索引缺失，按 §7.1 首次访问时后台重建。不写入工作区。
- 自带 `PRAGMA user_version = WORKSPACE_INDEX_VERSION = 1`；版本不符直接删除重建，不做兼容迁移。

详细表结构见 §7.1。

---

## 4. 配置设计

### 4.1 新增 `server.yaml` 配置段

沿用现有风格：默认值 + 扁平 `*_min/*_max` 边界键；数值校验由 `server_config._merge()` 与新增的 Pydantic 模型双重约束。所有新能力必须可关闭或回退；`CONTEXT_KERNEL_VERSION` 为代码常量，不写入配置，避免策略版本与代码实现错配。

```yaml
context:
  token_budget_ratio: 0.90      # 有效输入预算 = (context_window - output_reserve) * ratio
  token_budget_ratio_min: 0.50
  token_budget_ratio_max: 1.00
  soft_ratio: 0.65              # 达到软阈值触发 L1/L2
  soft_ratio_min: 0.30
  soft_ratio_max: 0.90
  compact_ratio: 0.80           # 达到归档阈值触发 L3
  compact_ratio_min: 0.50
  compact_ratio_max: 0.98
  keep_recent_turns: 2          # L3 后仍逐字保留的最近已完成轮数
  keep_recent_turns_min: 0
  keep_recent_turns_max: 8
  keep_recent_tool_outputs: 3   # L1/L2 不骨架化的最近工具结果数
  keep_recent_tool_outputs_min: 0
  keep_recent_tool_outputs_max: 16
  skeleton_head_chars: 400
  skeleton_tail_chars: 200
  evidence_ledger_tokens: 900
  summary_max_tokens: 1200
  summary_max_tokens_min: 256
  summary_max_tokens_max: 4000
  summary_mode: extractive     # extractive（已确认默认）| hybrid
  summary_model_calls_per_compaction: 1   # 仅 hybrid 生效
  summary_model_calls_per_compaction_max: 2
  summary_max_tokens_per_run: 4           # 每个 admission 摘要模型调用总上限
  pinned_facts_max_tokens: 800
  pinned_facts_max_tokens_min: 128
  pinned_facts_max_tokens_max: 2000
  estimated_safety_margin: 1.10           # 仅非精确 tokenizer 估算时上浮
  estimated_safety_margin_min: 1.00
  estimated_safety_margin_max: 1.50
  continuation_projection: dynamic        # dynamic | frozen（repo map 等动态块策略，见 §5.6/§5.7）
  max_context_characters: 0               # 0=仅用 token 预算；>0 时额外作为字符硬上限（防御畸形长文本）

continuation:
  enabled: true
  handoff_ratio: 0.85          # 作业 attempt 在预算达到该比例时于安全边界交接
  max_attempts_per_stage: 3
  max_attempts_per_stage_max: 8
  max_same_failure: 1          # 相同失败指纹最多再尝试次数；超过则 blocked
  min_attempt_model_calls: 2
  min_attempt_tool_calls: 4
  min_attempt_run_tokens: 1000
  package_max_tokens: 1800
  package_max_tokens_min: 400
  package_max_tokens_max: 4000
  package_max_chars: 12000
  interactive_auto_continue: false

stop_gate:
  enabled: true                # 已确认默认：所有会话生效；仅当存在任务台账或验收命令时实际拦截
  max_rejections: 2
  max_rejections_max: 5
  require_open_steps_closed: true
  require_verification: true   # 仅当会话/阶段配置了 verification_command 时生效
  feedback_max_chars: 1200

workspace_index:
  enabled: true
  max_files: 20000
  max_files_min: 1000
  max_files_max: 200000
  max_file_bytes: 524288
  max_file_bytes_min: 65536
  max_file_bytes_max: 4194304
  max_total_bytes: 268435456
  batch_files: 2000            # 单次增量刷新处理的文件上限，超出则后台继续
  refresh_debounce_seconds: 2
  manifest_ttl_seconds: 5      # 短 TTL 内避免每次工具调用 stat 全仓
  context_pack_default_tokens: 2500
  context_pack_max_tokens: 8000
  context_pack_context_lines: 12

lsp_pool:
  enabled: true
  max_servers: 4
  idle_seconds: 300
  max_restarts: 3
  request_timeout_seconds: 12
```

并补充现有段：

```yaml
workspace:
  search_rg_timeout_seconds: 5
  search_rg_max_output_bytes: 1000000
  search_rg_max_matches: 1000
repo_map:
  max_total_bytes: 8388608
  focus_paths_max: 8
  cache_ttl_seconds: 300
jobs:
  # 保留现有 parallelism/parallelism_max；新增：
  explicit_dag_enabled: true
```

### 4.2 配置加载与校验

- `application/config.py` 新增 `ContextSettings`、`ContinuationSettings`、`StopGateSettings`、`WorkspaceIndexSettings` 四组 Pydantic 模型，使用 `defaults_for(section, fields)` + `_operator_section` 读取；校验 `soft_ratio < compact_ratio <= 1`、`token_budget_ratio <= 1.0`、`context_pack_default_tokens <= context_pack_max_tokens`、`stop_gate.max_rejections >= 1`。
- `server_config._merge()` 对未知键仍拒绝；新增段必须完整声明默认与边界键，避免部署配置因键名错误静默失效。
- 配置变更对会话的影响：
  - `context.*`、`continuation.*`、`stop_gate.*`、`workspace_index.*` 属于**进程级默认值**；会话创建时把 `ContextSettings`、`ContinuationSettings`（作业创建时）冻结进各自的快照/任务记录，后续配置修改不影响已存在会话或已创建 job（`JobService.planned_runtime` 的 `runtime_hash` 已检查 job 配置漂移，扩展包含 continuation 快照）。
  - **clean cut 删除旧配置键**：`context.kernel_enabled`、`execution.summary_characters`、`execution.max_context_characters`、`context_governance.evidence_ledger_chars`、`stage_report.handoff_summary_chars` 以及仅服务旧投影器/250 字交接的键全部从 `server.yaml`、Pydantic 模型与读取点移除；新代码不再读取它们。字符硬上限统一由 `context.max_context_characters` 承担（0=仅用 token 预算，>0 时额外限制字符数；token 预算是权威约束）。

### 4.3 预算公式（新策略）

设模型快照 `model.context_window_tokens = W`，`model.context_output_reserve_tokens = R_out`（默认 2048），`harness_report.finalization_output_tokens = R_fin`（默认 640，仅在启用收尾/交接的 harness 中预留；取 `max(R_out, R_fin)` 作为输出预留）。

```
effective_input_tokens = floor((W - max(R_out, R_fin)) * context.token_budget_ratio)
soft_trigger_tokens    = floor(effective_input_tokens * context.soft_ratio)
compact_trigger_tokens = floor(effective_input_tokens * context.compact_ratio)
```

- 所有模型配置必须能给出 `context_window_tokens`（`ModelCatalog`/模型配置默认 32768；Ollama 等按模型配置读取）；不再从字符数反推 token 预算。缺失时启动校验失败（`model_config_invalid`），不允许静默估算窗口。
- 估算规则：`infrastructure/tokenizer.py::count_tokens/count_messages`；若返回 `exact=True`（tiktoken 编码已知）则直接使用；否则乘以 `estimated_safety_margin` 并标记 `estimated=true`。工具 schema 用规范化 JSON 单独计数；消息计数包含每消息固定 framing 开销（沿用现有 +4/+5 近似并说明非计费）。
- 硬上限：`estimated_tokens <= effective_input_tokens` 且（若 `context.max_context_characters > 0`）`projected_chars <= context.max_context_characters` 且 `projected_bytes <= provider_byte_cap`（若模型提供 `context_budget_bytes`）。任何一级压缩后仍不满足且无法继续 → `DomainError("context_budget_exhausted", ...)`，绝不静默截断用户消息。
- 预算报告 `UsageReport` 字段：`window_tokens, output_reserve_tokens, effective_input_tokens, fixed_tokens(prefix+tools+overhead), pinned_tokens, summary_tokens, history_tokens, projected_total_tokens, chars, bytes, estimated, encoding, level, components: {prefix, tools, pinned, summary, working}`。用于事件、API 和测试断言。

### 4.4 会话快照冻结

`SessionRuntime.snapshot()` 当前写入 `context_projection = CONTEXT_POLICY`（来自 `harness_spec.py`）。改造为：

- 常量 `CONTEXT_KERNEL_VERSION = "kernel-v3"` 为唯一策略版本；删除 `CONTEXT_POLICY` / `"persisted-v2"`。`snapshot(..., context_policy=None)`：
  - 创建会话时传入 `freeze_context_settings()` 的结果：`{"version": "kernel-v3", "settings": {...ContextSettings.model_dump()...}, "capability_version": 4, "model": {...冻结模型参数...}}` 并写入快照 `context_projection` 对象（仅对象形态，不保留字符串形态）。
  - `validate()` 从 `binding["snapshot"]` 读取该对象参与重算/比较；它不是“当前配置漂移”检查项。
  - 不存在 `kernel_enabled=false` 分支与旧投影器选择逻辑；运行期始终 `kernel-v3`。
- `continuation` 配置在 `JobService.planned_runtime()` 返回的哈希中包含作业级 `continuation` 快照与 `stop_gate` 开关；作业运行中修改这些配置会使 `runtime_hash` 变化并按现有规则 `blocked`（Runtime configuration has changed）。
- 工具 schema 冻结与快照 `version=5` 见 §8.2。

---

## 5. 工作包 A：上下文工程

### 5.1 核心数据结构（`domain/context_policy.py`）

```python
KERNEL_VERSION = "kernel-v3"

@dataclass(frozen=True)
class ContextPolicy:
    version: str
    token_budget_ratio: float
    soft_ratio: float
    compact_ratio: float
    keep_recent_turns: int
    keep_recent_tool_outputs: int
    skeleton_head_chars: int
    skeleton_tail_chars: int
    summary_max_tokens: int
    summary_mode: str
    pinned_facts_max_tokens: int
    estimated_safety_margin: float

@dataclass(frozen=True)
class UsageReport:
    window_tokens: int | None
    effective_input_tokens: int
    fixed_tokens: int
    pinned_tokens: int
    summary_tokens: int
    history_tokens: int
    projected_total_tokens: int
    chars: int
    bytes_limit: int | None
    estimated: bool
    encoding: str | None
    level: str                    # L0..L4
    components: dict[str, int]

@dataclass(frozen=True)
class ProjectedContext:
    prompt: str                   # 静态系统前缀（已装配）
    tools: list[dict] | None      # 冻结工具 schema（由调用方传入）
    messages: list[dict]          # 发给模型的投影消息
    digest: str                   # 规范化投影指纹
    usage: UsageReport
    level: str
    applied_ops: tuple[str, ...]  # select / compact / skeleton / ledger / archive / reset
    prefix_fingerprint: str
    dynamic_fingerprint: str
    archived_ids: tuple[str, ...] = ()
    summary: "SummaryV2 | None" = None
    requires_commit: bool = False
```

纯函数入口：

```python
def plan_projection(
    *,
    policy: ContextPolicy,
    messages: list[dict],
    head: HeadView | None,           # dropped_ids, revision, summary, summary_json
    prompt_tokens: int,
    tools_tokens: int,
    pinned_blocks: list[PinnedBlock],
    continuation: ContinuationPackage | None = None,
    force: str | None = None,        # None | "soft" | "reset"
) -> ProjectionPlan
```

`ProjectionPlan` 包含目标投影消息、要归档的完整轮次 id、是否产生新 revision、目标 level、usage、摘要候选、`requires_commit`。保持纯函数便于对 L0–L4 做表驱动测试。

### 5.2 ContextKernel 与 ContextProjector 责任

`runtime/context_kernel.py`：

- `TokenAccountant`：包装 tokenizer，提供 `count_messages/count_prompt/count_tools`，统一估算标记与安全系数。
- `ObservationIndex`：从 `messages` + `effects` 回执派生当前 admission 的文件观察（`path -> {ranges:[(start,end)], sha256, reads, changed}`）、命令退出码、搜索结果、审批/验证事实。用于 L1/L2 账本、摘要提取、完整性校验、读取登记提示。
- `SummaryV2Builder`：纯提取式构建；可选 hybrid 模型补全由 runtime 执行并回填缓存。
- `ProjectionEngine`：执行 §5.4 漏斗，返回 `ProjectionPlan`。

`runtime/context.py`（改造后）：

- 保留 `ContextProjector` 类名与对外方法 `async project(claim, prompt, tools, messages, *, max_context_bytes=None)`；内部无分支，始终按会话冻结的 `context_projection` 对象（`kernel-v3`）与 `head` 执行：
  - 读取 `context_heads` + 当前 admission 的 `runtime_state`（摘要调用计数与层级观测），调用 `plan_projection`；
  - 若 `plan.requires_commit`：在单个 `store.transaction()` 中 `executions.assert_claim(conn, claim)` → 乐观校验 `context_heads.revision == plan.expected_revision` → 更新 `context_heads`、插入 `context_archives`、插入 `context_compactions`、追加 `context.compacted` 事件；失败则整笔回滚并抛 `context_conflict`/`lease_lost`，由上层按既有恢复路径处理。
- `project()` 读取 `context_heads` 后一次性返回；不把摘要文本重复写入 `messages` 表。
- 提供 `async commit_reset(claim, package, mode)` 供 `/compact` 与作业续跑使用（同样事务 + claim；手动操作要求会话空闲，见 §5.8）。
- 返回给调用方的消息列表是**临时投影**，任何写入后续图状态的消息（如新的 assistant/tool 消息）仍是原始消息；图状态与消息表始终保存原文。

两个引擎的统一接入：

- **Standard**：`runtime/standard.py::_model` 删除本地的预算/摘要判断，仅调用统一 `self.context.project(...)`；`project` 内部完成 L0–L4 和最终摘要命令（如需）。`_tools` 循环不变。
- **Deep**：删除 `runtime/guard.py::_project` 与 `_identity` 中的两套裁剪逻辑；`HarnessGuardMiddleware` 只负责模型调用边界守卫（owner/暂停/预算/回执）和调用 kernel 获得投影。模型请求的系统提示与消息由 middleware 在 `awrap_model_call` 前通过共享适配器构造：`LangChainMessage ↔ dict` 使用 `runtime.models` 中已有转换函数（抽出公共 `to_wire/from_wire`），投影在 wire dict 上执行，避免 LangChain 消息额外元数据扰动 digest。
- `RuntimeState`（`runtime/state.py`）新增字段：`context_revision: int`、`compaction_level: str`、`context_tokens: int`、`context_estimated: bool`、`summary_calls: int`、`prefix_observations: list[dict]`（有界）、`stop_gate_rejections: int`、`handoff_requested: bool`。`as_dict()` 输出到审计/测试；不替代 LangGraph 状态。

### 5.3 工具消息与轮次边界定义

- **消息槽位**：每条持久化消息有稳定 `id`；assistant 工具调用消息含 `tool_calls`（每项有 `id`、`name`、`args`）；tool 结果消息含 `tool_call_id`、`name`、`content`。压缩不得改变这些字段与相对顺序。
- **完整轮次（completed turn）**：从一个 `role="user"` 消息开始（不包含系统提示），到下一个 `role="user"` 消息之前（或消息末尾）。若该轮最后一条为 assistant 且无 `tool_calls`，且轮内每个 assistant `tool_calls` 的 id 都有对应 tool 结果消息，且不存在以 `tool_calls` 结尾的悬空交换，则它是“可归档的完整轮次”。
- **当前活动轮次**：最后一条 user 消息及其后的消息，可能处于工具循环中；L3 永不归档当前活动轮次；L1/L2 可压缩其中较旧的工具结果，但始终保留“受保护后缀”（见下）。
- **受保护消息**：
  - 所有 `user` 消息（用户输入、剪贴板图像引用、host 生成的续接/Stop Gate 消息按各自规则保留，见 §5.6/§6.3）；
  - 最后一条消息；
  - 最近 `keep_recent_tool_outputs` 条 tool 结果；
  - 与未完成 `tool_calls` 配对的 tool 消息（理论上不完整轮次才会出现；保留原样）；
  - 当前用户消息里含图片引用的消息（`image_ids` 非空）。

### 5.4 四级渐进压缩漏斗（L0–L4）

触发与执行顺序（每次投影都从持久化原文 `remaining = messages - head.dropped_ids` 重新计算，不累积修改原文）：

| 级别 | 条件 | 操作 | 是否持久化 | 事件 |
| --- | --- | --- | --- | --- |
| L0 | 投影后 token ≤ `soft_trigger_tokens` 且满足字符/字节硬上限 | 原样返回（可能附加 pinned 块/续接包） | 否 | 无 |
| L1 工具结果骨架化 | 超过 soft，且存在可压缩的旧工具结果 | 对“非受保护旧工具结果”做确定性骨架化；重算，若 ≤ `compact_trigger_tokens` 则停在 L1 | 否（请求期纯变换） | 本 admission 首次进入/变更 level 时发 `context.compacted(level=L1)` 观测事件 |
| L2 证据账本 | L1 后仍 > `compact_trigger_tokens`，或没有可骨架化结果但可压缩 | 对旧工具结果（保留受保护后缀）替换为 `"[compacted; see evidence ledger]"`，并在其末尾追加一条 synthetic user 消息 `evidence-ledger:<digest>`（聚合 ObservationIndex + `domain/evidence_ledger.py` 扩展）；保持每条 tool 槽位与 `tool_call_id` | 否 | 同上（level 变化时发事件） |
| L3 整轮归档 | L1/L2 后仍 > `compact_trigger_tokens`，或达到 `compact_ratio` 且存在可归档轮次 | 从最旧开始归档完整轮次，直到投影 ≤ `compact_trigger_tokens`，或没有可归档轮次；同时把保留的最近 `keep_recent_turns` 轮排除在归档外（从更旧的轮次开始）。可选：对仍保留的旧工具结果再做一次 L1/L2。生成/合并 Summary V2 并持久化（见 §5.5） | **是**：单事务写 `context_heads` revision+1、`context_archives`、`context_compactions`、`context.compacted` | 每次 L3 必发 |
| L4 续接重建 | 显式 `mode=soft/reset`、作业跨 attempt 续跑、上下文损坏恢复、或 L3 后仍无法满足硬上限且存在 ContinuationPackage | 从 `ContinuationPackage` + 钉住事实 + 任务头 + 最近 `keep_recent_turns` 轮重建投影；旧历史全部进入归档；`context_heads` 写 `compaction_level='L4'`、`summary_json` 为续接包（见 §5.6） | 是 | 每次 L4 必发 `context.reset` + `context.compacted` |

补充规则：

- **阈值判定顺序**：先检查硬上限（token/字符/字节）。若 ≤ soft 直接 L0；否则按 L1→L2→L3 逐步尝试，任一步满足 ≤ `compact_trigger_tokens` 即停止（避免不必要归档）。若执行到 L3 且没有完整可归档轮次，则尝试对当前轮执行 L1/L2 的更强变体（保留最近 `keep_recent_tool_outputs` 条，其余压缩；若仍超限则保留最后一条工具结果，其余压缩）；仍超硬上限时：交互会话抛 `context_budget_exhausted`，作业会话若存在续接条件（§6.2）可转 handoff，否则同样抛错并带引导（“缩小读取范围/新建会话”）。
- **为何 L1/L2 不持久化**：它们是 `messages + head + policy` 的确定性函数；持久化会制造与 L3 的竞态并膨胀表。为保证审计与可观测，在一次 admission 内当有效 level 首次达到 L1/L2/变化时追加事件（`context.compacted` 带 `persisted=false`），并在 final `context.projected`/usage 中报告实际 level。
- **防止反复抖动**：同一 admission 内多次模型调用，`head.revision` 只在 L3/L4 变化；L1/L2 每次重算结果稳定。若某次投影触发 L3，修订后下一次投影从新 head 计算通常回到 L0/L1，不会重复归档（`dropped_ids` 已排除）。
- **压缩与工具配对**：L2 把工具内容改成占位但消息仍在原位；随后若 L3 归档轮次，整轮（含 assistant tool_calls 与所有 tool 消息）一起移动，投影中不会残留孤立 tool_call。投影后必须运行 `validate_pairing(projected)`：任何存在的 assistant `tool_calls` 必须在其后找到对应 `tool` 消息（synthetic 账本消息不伪装成 tool 结果）。不通过则 `DomainError("context_integrity_failed", ...)`。
- **当前轮无完整轮次时的兜底**：L1/L2 对当前轮工具输出仍可生效，保留最近 K 条与最后一条，确保长探索循环（单轮几十次工具调用）不会必然撑爆预算；这也修复了“单轮工具输出膨胀直接预算失败”的现状。

### 5.5 Summary V2 与完整性检查

**JSON 结构**（存 `context_heads.summary_json`、`context_compactions.summary_json`，文本存 `context_heads.summary`）：

```json
{
  "schema": "summary-v2",
  "goal": "…",
  "acceptance": ["…"],
  "constraints": ["…"],
  "confirmed_facts": [{"text": "…", "ref": "path:line|effect_id|interaction_id", "source": "user|tool|assistant|host"}],
  "decisions": [{"text": "…", "ref": "…"}],
  "files_read": [{"path": "src/a.py", "ranges": [[1, 240]], "sha256_prefix": "a1b2c3d4"}],
  "files_changed": [{"path": "src/a.py", "effect_id": "…", "mode": "write|edit|patch"}],
  "commands": [{"command": "pytest -q", "exit_code": 0, "tool_call_id": "…", "purpose": "verify"}],
  "approvals": [{"interaction_id": "…", "decision": "approve", "tool": "bash"}],
  "open_questions": ["…"],
  "next_step": "…",
  "source": {"archived_revisions": [1, 2], "message_count": 14, "digest": "…"}
}
```

构建规则：

- **默认 extractive（确定性）**：从 `ObservationIndex`、工具回执（`effects`/`model_receipts`）、`Task Ledger`（若有）和上一版 `summary_json` 合并生成；去重键：文件路径、命令（command+exit_code）、ref。`confirmed_facts` 只收录带可解析 `ref` 的条目；无 `ref` 的陈述放入 `open_questions` 或丢弃（不伪造事实）。
- **hybrid（可选）**：仅当 `summary_mode=hybrid` 时，用一次模型调用在 extractive 结果基础上补全 `decisions/open_questions/constraints` 三个字段；模型调用：
  - key = `f"{admission_id}:summary:{revision}:{source_digest[:16]}"`，通过 `model_receipts`（`kind='summary'`）缓存；
  - 调用前检查每 admission `summary_model_calls_per_run` 与单次压缩 `summary_model_calls_per_compaction`；超限或调用失败/超时则回退 extractive，不阻塞主流程；
  - 输入只包含已归档摘要与结构化的 `ObservationIndex`/事实，不发送原始大段工具输出；输出受 JSON Schema 约束（`summary_max_tokens`）。
- **合并策略**：`summary_json` 从旧 head 继承并叠加新归档轮次；`files_changed` 取 effect 最新结果，`commands` 保留最近 N 条（默认 16），`open_questions` 以新轮次覆盖旧值（除非新 summary 缺失则保留旧值）。
- **完整性检查**：调用 `domain/context_workbench.py::check_integrity`（扩展其 `ContinuationPackage` 可承载 `summary_json` 字段）并执行额外断言：
  1. `goal` 与 `acceptance` 非空（来自用户消息或 task ledger）；
  2. 若 Task Ledger 存在 `status='active'` 且当前步骤未完成，投影必须含任务头（plan 状态）或续接包中的对应字段；
  3. 存在已批准审批或成功写回执时，`files_changed`/`approvals` 中必须至少出现对应 `effect_id`/`interaction_id`（不得因压缩丢失）；
  4. 若配置了验收命令且其回执已被归档，`commands` 中必须仍含该命令与退出码（摘要文本中也出现）；
  5. 投影消息配对合法（§5.4）。
  任一项失败抛 `DomainError("context_integrity_failed", "missing: ...")`，不发送超预算或丢关键事实的请求。

### 5.6 ContinuationPackage 与 L4

扩展现有 `domain/context_workbench.py::ContinuationPackage`（保留现有字段与 `render()`，新增 `summary`、`files_read`、`files_changed`、`commands`、`facts_digest` 的可选承载；新增 `render_bounded(token_budget)` 按优先级裁剪）：

优先级（从高到低，裁剪时低优先级先省略，带省略说明）：`goal` → `acceptance` → `next_step` → `blockers/open_questions` → 计划步骤及状态 → 已变更文件及 hash → 关键命令/验收结果 → 已读文件登记 → 约束/背景事实 → 审批记录 → 预算剩余。

生成来源（全部来自数据库，不靠模型自述）：

- `task_states`（job/session）：goal、acceptance、plan 步骤状态、facts；
- `context_heads.summary_json`（历史摘要）；
- 当前/最近 admission 的 `effects`（已批准/已完成写操作）、`interactions`（审批）、`model_receipts` 的验证命令回执；
- 会话权限模式、剩余预算（job 或 admission limits - usage）。

三种使用场景：

1. **手动软压缩** `POST /sessions/{id}/compact {"mode":"soft"}`：仅在会话无活动 admission（无 `started/waiting_approval/job_paused/queued`）时允许；强制归档除最近 `keep_recent_turns` 外的完整轮次，生成/更新 Summary V2，revision+1；不改变任务事实。
2. **手动/自动上下文重置** `mode=reset`：归档所有完整轮次与当前旧历史，生成 ContinuationPackage（保留最近 1 条用户输入原文，若存在）并作为 L4 头；后续模型看到 `摘要（文本）+ 续接包渲染 + 最近用户输入`；revision+1；记录 `context.reset` 与 `context.compacted(level=L4, reason=operator_reset)`。
3. **作业跨 attempt 续跑**（§6.2）：新 attempt 使用**新会话**，不读取旧会话消息/checkpoint；创建会话时首条输入为 host 生成的续接消息（见 §6.2 的消息标记），其内容由 ContinuationPackage 渲染；旧 attempt 的 `interrupted` 终态与归档保留审计。

`continuation_projection=dynamic|frozen` 配置控制动态上下文块（repo map/技能索引）是否随作业每轮重算还是沿用创建时摘要；默认 dynamic。

### 5.7 静态前缀、缓存观测与技能按需加载

**静态前缀组成**（真正保持字节稳定，按会话冻结）：

```
system_prompt = harness 基础提示（session.prompt 已含的知识/技能 tier-1 索引）
                + 固定顺序的附加说明（deep harness 的 coding 指令保持不变，但移出随请求变化的项目信息）
```

- 工具 schema 不作为文本嵌入系统提示，而是随模型 API 的 tool 参数发送；但计算 `prefix_fingerprint` 时包含规范化排序后的工具 schema（因为 provider 前缀缓存包含 tools 定义）。
- **repo map 不进入静态前缀**：仓库内容随编辑变化，放入前缀会让每次改动使全部缓存失效。改为投影期的动态块 `PinnedBlock(kind="repo_map", digest=...)`，追加在固定前缀之后（`domain/prompt_layers.py::append_dynamic` 的语义：`static_prefix` + `\n\n` + 动态块列表）。`UsageReport.dynamic_fingerprint` 单独记录；`CacheObservation.invalidation` 可标 `repo_map_changed`，但 `prefix_fingerprint` 保持不变。
- 技能：`session.prompt` 仅包含 tier-1 名称/描述；新增只读工具 `load_skill(name)`（见 §7 工具变更）在会话冻结的 knowledge 快照中读取正文（不读当前磁盘/当前配置），返回前校验名称存在与正文长度上限；正文中的 `allowed-tools` 若引用未授予工具，明确标注“未授权，不可调用”，不得扩大工具集。技能正文以工具结果形式进入消息历史（属于动态尾部），不写入静态前缀。
- `bootstrap.ProfileApplication.create_session` 中 `render_prompt(prompt, knowledge)` 改为 `render_prompt_layered(...)`（`skills_runtime.dynamic_layers=true` 时）：生成基础提示 + tier1 索引，并冻结进 `session.prompt`；后续不再重渲染。

**缓存观测接线**：

- 每次成功投影后计算 `prefix_fingerprint = fingerprint({static_prompt, sorted_tool_schema, model_id})` 与 `dynamic_fingerprint`。
- `RuntimeState` 持有 `CacheMeter`（来自 `domain/cache_metrics.py`）；若前缀首次出现或变化，发 `context.prefix` 事件：`{fingerprint, previous_fingerprint, hit, invalidation: cause|None, dynamic_fingerprint}`；cause 由变化来源判定：模型切换（本应被快照禁止，防御性记录 `model_switch`）、工具集合变化（`tool_list_changed/tool_order_changed`）、基础提示变化（`system_prompt_changed`）、repo map 变化（`repo_map_changed`）、技能层变化（`skill_layer_changed`）、未知变化 `unknown`。
- 从模型响应的 `usage`/`response_metadata` 提取 provider 缓存字段（如 `cached_tokens`、`cache_read_input_tokens`、`prompt_eval_count` 等，按 provider 适配器归一化为 `cache_read_tokens`/`cache_creation_tokens`），写入 `model_receipts.response.response_metadata.cache`，并在事件 `model.completed` 或新 `model.usage` 中记录（不记录内容）。
- `GET /sessions/{id}/context` 输出 `cache` 汇总（借用 `CacheMeter.summary()`：observations/hits/hit_rate/invalidations）。该观测不得影响执行与审批语义，仅用于审计与优化决策。
- 现有 `context_governance.cache_metrics_enabled` 控制事件/汇总采集；默认 true。

### 5.8 上下文 API 与 CLI

在现有 API（`transports/api.py` 的 `/profiles/{profile_id}/...` 与 Web 实例对应路由）新增：

| 方法与路径 | 请求 | 响应 | 约束 |
| --- | --- | --- | --- |
| `GET /profiles/{pid}/sessions/{sid}/context` | — | `{policy_version, revision, level, tokens:{...UsageReport}, summary:{...SummaryV2}, plan: {...}, cache:{...}, pending_handoff: {...}|null}` | 只读 |
| `POST /profiles/{pid}/sessions/{sid}/compact` | `{mode: "soft"\|"reset"}` | 同上 | 会话必须空闲（无 queued/started/waiting_approval/job_paused admission），否则 `execution_busy`；与 `executions` 校验在同一事务中复核；审计事件 `context.compacted` |
| `POST /profiles/{pid}/sessions/{sid}/continue` | `{reason?: string}` | 新 admission（含 `submission_id` 派生） | 仅当最近 admission 为 `interrupted`（或有 handoff 记录）、会话空闲、无 `dispatched` effect；若 `context_has_unknown_effects` 则拒绝；构造 L4 头 + 提交续接输入，默认要求显式调用（`continuation.interactive_auto_continue=false`） |
| `GET /profiles/{pid}/sessions/{sid}/task` | — | Task Ledger 视图（plan/facts/attempts） | 只读；无任务返回 `null` |

`transports/console.py` / `cli.py`：新增 `deep-harness context <session-id> [--state-dir ...]`（输出 inspect 结果）与 `deep-harness compact <session-id> --mode soft|reset`；复用现有 CLI 的 state-dir/owner 锁初始化路径；具体子命令名以实现时的 CLI 风格为准，但必须复用同一 application 服务方法，不直接写库。

---

## 6. 工作包 B：长任务

### 6.1 Task Ledger 与 `task_plan` 工具

**数据模型**（`task_states.plan` JSON 的步骤结构）：

```json
{
  "id": "step-1",
  "title": "定位影响文件",
  "status": "pending",            // pending | in_progress | blocked | done | failed | skipped
  "depends_on": [],
  "evidence_refs": ["src/a.py:10-40", "effect:..."],
  "attempt": 0,
  "blocker": null,
  "updated_at": 0.0
}
```

`facts` JSON 固定键（便于渲染与合并）：`files_read`、`files_changed`、`commands`、`approvals`、`decisions`、`blockers`、`open_questions`、`next_step`、`budget_snapshot`。宿主在每个工具执行完成后自动归并（从 `ToolGateway` 结果/`ObservationIndex`/`effects` 抽取），不依赖模型自述。

**创建时机**：

- Job 创建时：`JobService.create()` 在同一事务创建 `task_states`（`job_id`，plan 由 stages 生成：每阶段一个 step，`id=f"stage:{position}"`，`depends_on` 来自阶段定义；goal/acceptance 来自 job/stage）。
- 交互会话：首次模型调用 `task_plan(action="set_plan")` 时懒创建（`session_id`）；没有任务台账的普通会话不强制建账，Stop Gate 仅做“存在任务/配置验收命令”时的检查。

**服务接口**（`application/tasks.py`）：

```python
class TaskService:
    async def get_for_session(session_id) -> dict | None
    async def get_for_job(job_id) -> dict | None
    async def create_for_job(job, stages) -> dict
    async def update_plan(task_id, expected_revision, ops, *, claim_or_job) -> dict
    async def record_step_attempt(task_id, step_id, attempt, admission_id, session_id, status, reason, failure_fingerprint, evidence)
    async def sync_from_receipts(task_id, admission_id) -> None
    async def build_continuation(task_id, *, reason, next_attempt) -> ContinuationPackage
    async def bind_admission(task_id, step_id, admission_id) -> ...
```

所有修改在 `store.transaction()` 内执行，带 `revision` 乐观锁；若由会话工具触发，先 `executions.assert_claim(conn, claim)`，`lease_lost` 时不得写入。每次变更加 `task.updated`/`task.step_completed`/`task.blocked` 事件（同一事务）。读取不缓存。

**`task_plan` 工具**（新增内置工具，所有会话创建时授予）：

- 参数（Pydantic 严格）：

```json
{
  "action": "get | set_plan | add_step | update_step | block | unblock",
  "steps": [{"id": "...", "title": "...", "status": "pending", "depends_on": ["..."], "evidence_refs": []}],
  "step_id": "...",
  "status": "pending | in_progress | blocked | done | failed | skipped",
  "title": "...",
  "blocker": "...",
  "expected_revision": 0
}
```

- 校验：步骤数 ≤ 20，标题 ≤ 200 字符；`update_step` 必须带 `expected_revision`；步骤依赖不能成环、不能引用未知 id；状态转换合法（`done` 只能从 `in_progress`，`blocked` 必须给 `blocker`）。
- **防伪完成**：`update_step(status="done")` 时宿主检查 `evidence_refs`/回执：若该步骤声明了 `requires_evidence=true`（默认 true），必须有至少一条可解析证据（当前 admission/任务内写操作成功回执，或带 `exit_code == 0` 的验证命令回执，或匹配 `files_changed`/`files_read` 的引用）；否则拒绝并抛 `DomainError("task_evidence_missing", ...)`。模型不能仅凭文本把步骤设为完成。
- 执行路径：`task_plan` 是宿主控制工具，不产生工作区写入，不作为 external effect 派发；在 `ToolGateway.execute` 的分类中标记为 `local_control`：校验 schema → 计入 `max_tool_calls`（通过 `reserve_tools`）→ 在事务中更新任务台账/必须 `assert_claim` → 返回 JSON 状态；不写 `effects` 行（没有外部副作用、不会出现未知结果）。审计仍通过事件 + `tool_attempts` 记录。
- 工具返回包含完整 plan/facts 摘要（受 `pinned_facts_max_tokens` 约束），模型无需再调用 `get` 才知道状态。

### 6.2 作业阶段交接与预算续跑

**现状改造点**：

- `JobLedger.attach()`：不再固定 `attempt=1`，计算下一 attempt；新行写 `status='attached'`、`started_at`。
- `JobService.enqueue(job, stage)`：不再向前序阶段汇总 250 字报告，改为调用 `TaskService.build_continuation(...)`，把 `ContinuationPackage.render_bounded(package_max_tokens)` 与阶段目标/验收一起写入新 attempt 的初始输入。`stage_report.handoff_summary_chars` 配置键已删除（§4.2），不再读取。
- 新 attempt 会话的 `create_session(request_id=f"job-stage:{job_id}:{position}:attempt:{n}")`；首条消息（admission text）由 host 生成：

```
[Host continuation package — task <task_id>, stage <position>+1, attempt <n>]
<ContinuationPackage.render_bounded(...)>
[End host continuation package]

Job objective: ...
Stage: ...
Goal: ...
Acceptance: ...
```

消息以普通 `user` 文本提交（`submission_id=f"stage:{position}:attempt:{n}"`），保证所有入口（API/桌面/CLI）一致；在 `messages.payload` 中附带顶层标记 `"host_generated": true, "kind": "continuation", "task_id": ..., "attempt": n`（不改变 role/文本对模型可见性；UI 可据此渲染为系统卡片而不是用户输入）。`store.admit` 接收可选 metadata 扩展（JSON payload 原样存储即可，不需要新列）。

**Attempt 生命周期**：

```
stage pending
  └─(依赖满足 & 并行槽位)→ attempt n: session + admission created
         ├─ admission completed & report accepted → task step done → stage verified
         ├─ budget soft boundary → handoff → admission interrupted(result=handoff) → attempt.status=handoff
         │        └─ JobService: 预算/次数/指纹允许 → attempt n+1 (新 session)
         │                        否则 → job blocked（notice=原因）等待 retry_stage / accept
         ├─ admission interrupted(其他原因)/unknown/reconciled/cancelled → attempt failed/unknown
         │        └─ 若存在 dispatched effect → job blocked 等待对账（不自动续跑）
         │        └─ 若验证失败且失败指纹可重试 → 进入 handoff/重试判定
         └─ admission completed 但报告不完整/未验证 → Stop Gate 在运行中已尽量阻止；结束后视为 failed（不产生新 attempt 除非允许重试）
```

**预算切分与硬上限**：

- `JobService` 维护 `job.budget` 为全局硬上限（wall/model/tool/tokens）。已用 = 该 job 所有 attempt 对应 admission 的 `usage_totals`/wall 合计（`JobService.detail.used` 改为跨所有 attempt 聚合；现有只统计每 stage 当前 admission，需更新）。
- 每个新 attempt 分配：

```
base_share[d] = job.budget[d] // max(1, stage_count)        # 沿用现有均分语义，保持可预期
remaining[d]  = max(0, job.budget[d] - used_so_far[d])
attempt_limits[d] = min(base_share[d], remaining[d])
```

若任一维度 `attempt_limits` 低于 `continuation.min_attempt_*` 门槛（model_calls/tool_calls/run_tokens/wall_seconds 的最小值，wall 用 `min(60, remaining)` 或单独下限），不再创建新 attempt，job 转 `blocked`（`notice="job_budget_exhausted"`）。`attempt_limits` 记录在 `job_stage_attempts.limits`，并传入 `ProfileApplication.runtime(..., stage_limits=attempt_limits)`（现有路径）。这样单 attempt 最多拿 `base_share`，多次 attempt 不会越过 job 总预算。为降低第一次 attempt 就耗尽的风险，已通过 `handoff_ratio` 在 85% 处提前交接；handoff 时已消耗的实际用量计入 job 已用。

**交接触发（安全边界）**：

- 仅在 job 托管会话（`runtime` 有 `job_id` 且 `continuation.enabled` 且 task 存在未完成步骤）启用。
- `ContinuationController` 在每个模型调用前与每批工具完成后检查：
  1. `claim` 仍有效、未暂停；
  2. 本 attempt 已用预算比例 ≥ `continuation.handoff_ratio`（四个维度任一达到即触发；复用现有 `usage_totals` 与墙钟/工具计数）；
  3. 没有待审批交互、没有正在执行的工具（天然在边界上）、`effects` 中无 `dispatched` 状态记录；
  4. 存在未完成步骤（plan 中 `pending/in_progress`），且距离上次交接有新的证据或 attempt < `max_attempts_per_stage`。
- 触发方式：
  - Standard：`_model` 在计算模型调用前返回一个 synthetic assistant 消息（无 `tool_calls`，内容为简短的“Paused at safe boundary for handoff”），带元数据 `{"handoff": true, "reason": ...}`，图走到 END；`run()` 看到 `handoff` 标记后返回 `{"status": "interrupted", "result": ..., "handoff": {...}}`，bootstrap 将 admission 终结为 `interrupted`（现有状态机允许 `started → interrupted`），并在同一事务写事件 `run.handoff`。
  - Deep：`HarnessGuardMiddleware` 在 `awrap_model_call` 返回同样的 synthetic 响应，不进入工具执行；`HarnessRuntime.run` 在 `ainvoke` 返回后识别标记走同一 termination 路径。不得通过抛通用异常中断图，避免 checkpoint 处于半更新状态。
  - Handoff 不执行任何写工具，不消耗额外模型调用（或计为 0）；它不需要模型生成文本，`result` 由 host 依据任务状态生成确定性说明（“阶段在预算安全边界交接，下一 attempt 继续 step …”）。
  - 在 `executions` 终态写入时，事件 payload：`{"task_id","job_id","position","attempt","reason":"budget_soft_boundary","next_step","package_digest"}`。`job_stage_attempts.status='handoff'` 的更新在 JobService 观察到终态后幂等执行（若进程崩溃，JobService/启动恢复从 `run.handoff` 事件与 admission 状态重建；不依赖内存标志）。
- **绝不交接的情形**：存在 `dispatched` effect（先走未知效果对账，job blocked）；当前等待审批（先完成审批流程或取消）；会话被暂停/取消；`job.deadline` 已过。

**重试与失败指纹**：

```
failure_fingerprint = fingerprint({
  "task_id": task_id,
  "step_id": step_id,
  "kind": "verification_failed" | "attempt_interrupted" | "stage_incomplete",
  "verify": {"command": ..., "exit_code": int, "failing_tests_digest": fingerprint(规范化失败摘要)},
  "changed_files_digest": fingerprint(sorted((path, sha256) for files_changed)),
})
```

- 失败摘要从验证命令输出的末尾/错误行提取（测试名、失败断言行等，去除时间戳/临时路径），稳定化后哈希。
- `JobService.advance()` 对 `handoff` 或可重试失败创建新 attempt 前检查：
  - `attempt < continuation.max_attempts_per_stage`；
  - 相同 `failure_fingerprint` 的历史 attempt 数 ≤ `max_same_failure`（默认 1：相同失败只允许原有一次，不允许用同样证据再次重试；若 `changed_files_digest` 变化则指纹不同，可重试）；
  - 预算门槛满足。
  否则 job → `blocked`，`notice` 说明原因；`POST /jobs/{id}/commands` 支持 `retry_stage`（见 §6.5）由操作员显式再试：`retry_stage` 解除该阶段当前的阻塞并生成下一 attempt，仍受最大尝试次数限制。**已确认**：`force=true` 允许操作员突破 `max_attempts_per_stage` 与 `max_same_failure` 限制，但**不可**突破 job 硬总预算（`attempt_limits` 仍按剩余预算计算，不足则 `blocked`）且**不可**绕过未决 `dispatched` effect；每次 `force=true` 必须写 `job.stage_retry` 审计事件并记录 `operator` 与 `reason`（缺失理由拒绝请求）。
- 新的 attempt 不重放旧 attempt 的工具调用：新会话 messages 为空，只包含续接包文本；旧 attempt 的 `started` 会话不再复用。Task Ledger 的 `files_read` 允许模型不重读未变更文件（续接包列出路径+sha+范围，并提示“需要内容请 read/read_files，文件已变更会返回新 sha”），但写工具仍要求先 `read`（现有 `write/edit/apply_patch` 的 `expected_sha256` 校验不变）。

**交接包与阶段报告的职责**：

- 阶段最终 `StageResult`（`status/summary/artifacts/next_step`）仍用于 `verify` 验收与 API 展示；下一阶段的 prompt 不嵌入前序 `StageResult.summary` 全文，而是使用 ContinuationPackage（包含阶段已完成事实与证据引用）。`stage_report.handoff_summary_chars` 已删除，不保留兼容读取。
- `JobService.detail()` 返回新增字段：`task`（Task Ledger 视图）、`attempts`（每阶段 attempt 列表：attempt/status/session_id/admission_id/limits/used/failure_fingerprint/continuation_reason）、`handoff`（最近一次包摘要与 next_step）。旧的 `used/remaining` 字段保持且改为全 attempt 聚合。

### 6.3 Stop Gate（完成前验证门）

在模型给出最终答案（assistant 无 `tool_calls`）且运行时准备把 admission 标为 `completed` 之前，运行 `runtime/stop_gate.py::StopGate.evaluate(runtime, state)`：

| 检查 | 条件 | 失败动作 |
| --- | --- | --- |
| 计划未完成 | 存在 Task Ledger 且 `plan` 有 `in_progress`/`pending` 步骤（且不是全部被明确 `blocked` 且用户目标是分析类只读任务？——只检查 `in_progress` 与有依赖的 `pending`；对只读/问答会话若未主动建账则跳过） | 返回拒绝反馈：列出未完成步骤与建议（完成、标记 blocked 并说明原因，或调用 `task_plan` 更新） |
| 验收证据 | 会话/阶段配置了 `verification_command` 且 `require_verification=true`：最近一次验证回执必须晚于最后一次写操作，且 `exit_code == 0`；若从未运行、失败或已过期（工作区 revision 变化） | 拒绝反馈：给出机器可读的缺失项（例如 `verification:not_run`/`stale`/`failed`）与建议命令；不得要求模型“编造通过” |
| 证据引用 | 若 Task Ledger 有 `done` 步骤但 `evidence_refs` 无宿主可解析记录（防御性，正常被 `task_plan` 拦截） | 拒绝：要求补证据或撤回完成状态 |
| 交付格式 | 对 `verify` 阶段（job）要求最终报告符合既有 JSON 契约（`StageResult`）；正在运行中的作业 attempt 由 `JobService.accepted` 再检查一次 | 拒绝反馈：要求按契约输出 |

拒绝流程：

- 不直接把结果当错误失败；构造一条 host 反馈消息（`max_chars=feedback_max_chars`，列出失败项与下一步），作为消息追加到图状态并持久化到 `messages`（`id=f"stop-gate:{admission_id}:{n}"`，顶层 `"host_generated": true, "kind": "stop_gate_feedback"`），然后继续运行一次模型步骤（同一 admission，不新建 admission）。
- `stop_gate_rejections` 计数存入 `RuntimeState` 并从事件/图状态恢复；超过 `max_rejections` 后不再循环：
  - 作业 attempt：若是预算软阈值可交接则走 handoff；否则 admission 终结为 `interrupted`，reason `stop_gate_open_steps` / `verification_failed`，JobService 按失败指纹规则处理（通常 blocked/重试判定）。
  - 交互会话：终结为 `interrupted`，`result` 用确定性文本说明未通过检查的项与已收集证据（不伪装 completed）；UI 显示部分结果状态（现有 `interrupted` 展示路径）。
- Stop Gate 不执行任何写操作，不调用验证命令本身（验证命令由 `coding_verification.py` 的固定验收图在用户/阶段配置时运行，复用现有审批与 `bash purpose=verify` 回执）。若需要自动运行，继续由 `coding_verification.py` 负责，不在 gate 中临时执行。
- 配置 `stop_gate.enabled=false` 时跳过 Stop Gate 检查（仅保留 `JobService.accepted` 的验收判断），作为可关闭开关与灰度手段。

**与收尾模型调用（finalization）的关系**：

- 现有 Standard `_should_finalize`/Deep Guard 的 85% 预算收尾调用继续保留给**非作业会话**；若配置了 Stop Gate，收尾后仍需通过 gate（收尾输出应基于已有证据；若 open steps 未闭合则按拒绝流程处理，受拒绝次数上限约束）。
- 作业会话在达到交接阈值时优先执行 handoff（不消耗模型收尾调用）；只有任务无未完成步骤时才允许走普通收尾。

### 6.4 作业阶段 DAG（`depends_on`）

- `StagePlan` 新增字段：`depends_on: list[int] = Field(default_factory=list, max_length=number("jobs.stages_max_length"))`，值为其他阶段的 0-based 位置（与 `position` 一致）。校验：
  - 不能包含自身、越界、重复；依赖图必须无环（拓扑排序检测）；
  - 现有 `group` 校验保留：`group` 必须非降序，同一 group 多阶段时只能 `read_only=true`（写阶段不得并行）；
  - `verification_command` 仍要求 `verify=true`。
- **调度语义**：若整个 plan 所有阶段 `depends_on` 都为空 → 按 group 屏障语义执行（每个 group 所有阶段验证完成后才进入下一 group）。若任一阶段声明了非空 `depends_on` → 进入显式 DAG 模式：未声明 `depends_on` 的阶段视为无依赖（根节点）；阶段就绪条件 = 所有依赖阶段已验证（`JobService.verified(stage)` 为真）且未被取消。`group` 在 DAG 模式下仅作为展示/校验分组，不再强制屏障。
- 调度：`JobService.advance()` 改为：
  1. 计算就绪阶段列表；
  2. 只允许 `read_only` 阶段并行：对写阶段（`read_only=false`）全局互斥，任一写阶段活跃时不再启动其他阶段（含只读），写阶段之间严格串行；只读阶段最多 `job.parallelism` 个并发（现有上限 2 保持不变）；
  3. 同一阶段同一时刻只允许一个活跃 attempt；已有活跃 admission 的阶段跳过；
  4. 全部阶段验证通过 → job `completed`；任一阶段进入 `unknown/reconciled/interrupted/cancelled/blocked` 且没有可自动续跑路径 → job `blocked`（保持现有语义，但 handoff 是可自动续跑的例外）。
- `jobs.parallelism` 仍只能 1 或 2；显式 DAG 允许不同分支只读并行（例如两个分析阶段依赖同一根阶段），不引入无界并行。

### 6.5 作业 API / 命令扩展与定时调度

**扩展 `POST /profiles/{pid}/jobs/{job_id}/commands`** 支持动作：

| action | 额外参数 | 行为 |
| --- | --- | --- |
| `pause` / `resume` / `cancel` / `accept` | 同现有 | 保持现有语义；`resume` 前仍校验 `blocked` 阶段与未决派发 |
| `retry_stage` | `position: int, force?: bool=false, reason?: str` | 仅当该阶段当前 attempt 处于 `blocked`/`interrupted`（含 handoff 超限）且无 `dispatched` effect；检查最大尝试次数与失败指纹；创建下一 attempt（预算按 §6.2 重算）；记录审计事件 `job.stage_retry`。`force=true` 可超过尝试次数/失败指纹限制，但不可超过 job 总预算与未决派发限制；`force=true` 时必须提供 `reason` |
| `steer_stage`? | 复用现有 `steer` 路径 | 不在本期新增；作业阶段仍只通过新 attempt 交接 |

**定时调度**：

- 复用 `domain/schedule.py` 的 `Schedule`（固定间隔 + 锚点 + `submission_key`）与 `ScheduleRegistry.due()` 语义；持久化在 `schedules` 表。
- 新 `application/schedules.py::ScheduleService`：
  - `create/update/delete/list`（校验 interval ≥ 1s、锚点 > 0、目标存在/模板合法、`overlap ∈ {skip,queue}`、`catch_up ∈ {skip,once}`）；
  - `tick(now)`: 读取 `enabled=1 AND next_fire <= now` 的行；对每行按 `Schedule.next_after` 计算应触发的时间点（跳过因停机错过的多次，`catch_up=once` 时补最近一次），生成 `submission_key`（含 schedule id、fire epoch、schedule revision 防文本/目标漂移）；
  - 触发前的重叠检查（`overlap=skip`）：若目标 session 有 `queued/started/waiting_approval/job_paused` admission，或目标 job 仍在运行，记录 `schedule.skipped` 事件并推进 `next_fire` 不提交；
  - 成功提交（`submit`/`jobs.create`）后在同一事务/随后幂等更新 `last_fire`、`next_fire`；若提交前崩溃，重启后按同一 `submission_key` 重试：admission `(session_id, principal, submission_id)` 唯一约束保证不会重复创建，job `request_id` 唯一保证不会重复创建。`submission_key` 不包含当前时间，只包含调度触发点；
  - `next_fire` 计算为严格大于当前时间的下一次（与 `Schedule.next_after` 一致），避免同一 tick 重复触发。
- 宿主循环：`ProfileApplication` / `ProjectHost` 启动时创建 `asyncio.Task`，每 `schedule_poll_seconds`（默认 15，配置于 `application` 或新 `schedules` 段）tick 一次；关闭流程（`lifecycle` mutation/drain）先取消循环并等待退出，再释放 Profile；tick 自身取 `ScheduleService.lock` 串行，单次错误记录日志不杀死循环。多 worker 不支持的前提下，单进程循环加数据库唯一键已足够；未来多 worker 需行级租约（不属本期）。
- API：`GET/POST /profiles/{pid}/schedules`、`PATCH/DELETE /profiles/{pid}/schedules/{schedule_id}`（管理接口仅 operator token）；CLI 可后续补充。Web 实例配置中的 `workflows` 等静态配置不强制改为动态调度，动态调度作为可选入口。

---

## 7. 工作包 C：大项目代码读取

### 7.1 WorkspaceIndex 设计与增量刷新

**位置与连接**：

- 路径 `<profile_home>/index/<hash>.sqlite3`；`hash = fingerprint(str(workspace.resolve()))[:16]`。每个 Profile 每工作区一个索引库，索引库使用 `PRAGMA journal_mode=WAL`、`busy_timeout=5000`、`foreign_keys=ON`。
- 进程内每索引库一个 `WorkspaceIndex` 实例，写操作受 `asyncio.Lock` + 文件锁（放在索引目录的 `.lock`，使用现有 `filelock` 依赖）保护；读查询通过线程池打开短连接（`asyncio.to_thread`），WAL 允许并发读。所有构建/刷新在独立线程池执行（`local_io` 或专用 executor，避免占用事件循环）。
- 索引版本不符/损坏：关闭连接，删除文件（或重命名 `.bad`），重建；记录日志。Profile 删除/工作区移动后旧索引文件由 Profile 清理逻辑回收（按 `index/` 目录清理，不影响业务数据）。

**表结构（index schema v1）**：

```sql
PRAGMA user_version = 1;

CREATE TABLE meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);  -- index_version, workspace_root, workspace_hash, parser_version,
    -- git_head, manifest_digest, indexed_at, partial, partial_reason

CREATE TABLE files (
  path TEXT PRIMARY KEY,             -- workspace-relative POSIX path
  lang TEXT NOT NULL,                -- py, ts, tsx, js, jsx, md, json, ...
  size INTEGER NOT NULL,
  mtime_ns INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  parse_ok INTEGER NOT NULL DEFAULT 1,
  is_test INTEGER NOT NULL DEFAULT 0,
  symbol_count INTEGER NOT NULL DEFAULT 0,
  line_count INTEGER NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL
);

CREATE TABLE symbols (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  path TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
  name TEXT NOT NULL,
  kind TEXT NOT NULL,                -- function/class/method/variable/interface...
  signature TEXT NOT NULL DEFAULT '',
  line INTEGER NOT NULL,
  end_line INTEGER NOT NULL DEFAULT 0,
  container TEXT NOT NULL DEFAULT '',
  exported INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX ix_symbols_name ON symbols(name);
CREATE INDEX ix_symbols_path_line ON symbols(path, line);

CREATE VIRTUAL TABLE symbols_fts USING fts5(
  name, signature, path UNINDEXED, line UNINDEXED,
  tokenize = 'unicode61'
);
-- 由写入代码在刷新事务内同步插入/重建：删除文件时 DELETE FROM symbols_fts WHERE path = ?（fts5 列过滤可用扫描或维护 rowid 映射）
-- 若实现成本高，可用普通表 + name/签名前缀索引 + LIKE 查询；FTS 仅作为加速器，缺失时仍可工作。

CREATE TABLE refs (
  path TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
  line INTEGER NOT NULL,
  name TEXT NOT NULL,
  kind TEXT NOT NULL                 -- reference | call | import
);
CREATE INDEX ix_refs_name ON refs(name);
CREATE INDEX ix_refs_path ON refs(path);

CREATE TABLE imports (
  src_path TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
  target_path TEXT,                  -- 解析到的内部文件；外部库为 NULL
  module TEXT NOT NULL,
  names JSON NOT NULL DEFAULT '[]',
  line INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX ix_imports_src ON imports(src_path);
CREATE INDEX ix_imports_target ON imports(target_path);

CREATE TABLE doc_heads (
  path TEXT NOT NULL REFERENCES files(path) ON DELETE CASCADE,
  line INTEGER NOT NULL,
  level INTEGER NOT NULL,
  text TEXT NOT NULL
);
CREATE INDEX ix_doc_heads_path ON doc_heads(path);
```

不存源码正文；不存绝对路径；不存被跳过/敏感路径（索引中不存在其任何行，避免通过索引探测敏感文件）。

**文件收集与过滤**：

- 遵循 `SKIP_DIRECTORIES`（`workspace.skip_directories`）、`application.permissions.sensitive_path`、忽略符号链接/Junction、忽略二进制文件（含 NUL 字节）与解码失败文件；文件大小 > `workspace_index.max_file_bytes` 或总字节 > `max_total_bytes` 不入索引（记录在 `meta.partial`）。
- git 仓库（`git rev-parse --is-inside-work-tree` 返回 true 且根目录匹配）：使用 `git ls-files -z --cached --others --exclude-standard`（stdout 流式/限大小、`command_environment()` 清理环境变量、超时终止进程组/Windows Job）获得工作区可见文件清单；用 `git status --porcelain=v1 -z` 得到变更/删除集合；`git_head` 写入 meta。若 git 命令失败则回退目录遍历。
- 非 git：`os.scandir` 深度优先、按路径排序的确定性遍历，跳过跳过目录与特殊文件；按 `max_files` 截断时把剩余未访问标记 `partial=true, partial_reason="file_limit"`（不乱序挑选，按路径序前 N 个保证可复现）。
- 敏感/排除文件不进入索引，`git ls-files` 输出先过滤再入库。

**增量刷新算法**：

1. 若 `meta.manifest_digest` 最近刷新时间在 `manifest_ttl_seconds` 内且 `force=false`，直接返回 `fresh`。
2. 取得当前清单（git 或目录 scan）；与 `files` 表比对 `(size, mtime_ns)`：
   - 新增路径 → 解析入索引；
   - 变更（size/mtime 不同，或 git 标记 changed）→ 重新读取、哈希、解析，事务删除该 path 的旧 symbols/refs/imports/doc_heads 并插入新行、更新 files 行；
   - 删除路径 → 事务删除 files 行（外键级联或显式删子表）。
3. 解析：按扩展名选语言；`tree-sitter-language-pack` 解析（复用/抽离 `infrastructure/repo_map.py` 的符号抽取逻辑），失败或语言包不支持时回退正则提取（函数/类/接口/顶层定义）；Python 可辅以已优化的正则/ast（注意不要对每个文件启动进程）。提取符号、引用名（标识符集合）、import 目标（相对/同仓库路径能解析到 `files` 则填 `target_path`，否则 NULL）与 Markdown 标题（`#` 行）写入。
4. 批量限制：单次 `refresh()` 最多处理 `batch_files` 个变更文件；若还有剩余，先提交已处理批并保持 `meta.partial_reason='refreshing'`，标记后台继续任务（单飞）；下一次查询可触发续批，或后台线程自动循环直到干净（受 Profile 关闭取消）。
5. 更新 `meta.manifest_digest`（基于排序后的 `(path,size,mtime_ns,sha256)` 摘要）、`indexed_at`、`partial`、`git_head`。写入全部在一个 SQLite 事务中提交（大仓可按批事务，每批原子）；崩溃后下次按差异继续，不产生半文件行（每文件删除+插入在同一事务）。
6. 失败/超时：保留旧索引行但将 `meta` 标记 `stale`；查询层检查 `index_state` 并走 live 回退。

**查询与正确性契约**：

- `status()` 返回 `{state: fresh|refreshing|stale|unavailable, partial, partial_reason, indexed_at, file_count, digest}`。
- `lookup_symbols(terms, path_filter, limit)`：先查 `symbols` 精确/前缀 + `symbols_fts` 匹配（若可用），按定义优先/`is_test` 降权/路径深度排序。
- `lookup_refs(name, path_filter, limit)`；`neighbors(paths)` 通过 imports 双向一跳。
- **片段验证**：任何要返回给模型的代码片段，读取调用方负责从工作区当前文件读取行并计算 `sha256`；与 `files.sha256` 不一致则不返回该索引片段（丢弃并触发一次 `refresh()` 或回退 live 搜索）。索引只提供候选路径/行号，不直接作为证据。`symbols`/`context_pack`/`repo_map` 输出应带 `sha256`（片段）或说明为符号元数据。

### 7.2 `search_files` v2（流式 `rg` + v2 游标）

新增可选参数（`SearchFilesArgs`），默认值保持与现有调用兼容：

```python
mode: Literal["literal", "regex"] = "literal"
case_sensitive: bool = True
include: list[str] = []      # 额外 glob（相对工作区），最多 16
exclude: list[str] = []      # 排除 glob，最多 16
prefer: Literal["any", "symbol", "test", "docs"] = "any"  # 仅影响排序提示
context_lines: int = 0       # 0..3，命中行上下文（会增加输出）
```

- 保留现有 `path/pattern/query/max_results/cursor` 字段与 `"matches": [{path,line,text}]`、`truncated`、`truncated_reason`、`guidance`、`next_cursor`、`scanned_files` 兼容；新增 `backend: "rg" | "python" | "index"`、可选 `rank_reason`。
- **backend 选择**：
  1. `mode=literal` 或 `regex` 且系统有 `rg`（`shutil.which("rg")`）→ 直接对 `root` 启动 `rg --no-config --json --sort path --no-messages --hidden?`（不启用 hidden；不跟随链接默认）：
     - 参数：`--fixed-strings`（literal）或正则（regex 需校验 `query` 长度/复杂度上限，避免灾难回溯；超时/输出上限强制终止）；
     - `--glob` 形式加入 include/exclude 与排除 `SKIP_DIRECTORIES`（以及默认跳过 `.git` 等；rg 自身也遵守 .gitignore，若需要搜索被忽略但权限允许的文件，由 `workspace` 配置控制；默认遵守 `.gitignore` 与现有行为接近）；
     - `--max-count` 不设置全局单文件上限（需要跨文件分页），使用流式读取 stdout JSON 行；事件只处理 `match`，跳过 `begin/end`；`text` 取 `lines.text` 截断到 `match_preview_chars`；`path` 转为工作区相对路径并通过 `candidate_path` 校验（拒绝越界/敏感路径——虽然 rg 在工作区内运行，仍逐条校验防御符号链接/竞态）；
     - 达到 `max_results`、`output_max_bytes`、`search_rg_max_matches` 或超时（`workspace.search_rg_timeout_seconds`）时终止子进程（清理进程组/Windows Job），返回当前页并设置截断原因；`max_results` 默认为现有 `workspace.max_results`（`files.max_results`? 现由 `ListFilesArgs.max_results` 默认 `workspace.max_results`，检查配置并沿用，不改变默认上限）。
     - 使用 `asyncio.create_subprocess_exec`，`stdin=DEVNULL`，`stderr=DEVNULL`（或独立排空），`cwd=root`，`env=command_environment()`；不要在事件循环中阻塞读。
  2. `rg` 不可用（或 regex 模式无 rg）→ 回退现有 Python 扫描，但扩展为：`mode=regex` 时用 `re.compile` 有界执行（仅 `mode=regex` 且无 rg 时允许，带超时/文件大小限制，或直接返回 `DomainError("search_backend_unavailable", ...)`；设计选择：无 rg 的 regex 拒绝，避免 ReDoS）；字面模式保留 Python walker 作为降级，并明确返回 `backend="python"`、`truncated_reason="backend_fallback"` 与提示安装 ripgrep。
- **游标**：只存在 v2 游标（无 v1 兼容）：
  - 统一编码 `{"v":2,"identity":...,"backend":"rg"|"python","after":...}`（Base64 URL-safe JSON，长度上限 32KB）：
    - `rg` 后端：`after={"path": ..., "line": ...}`；下一页启动同一 rg 命令并跳过 `(path,line) <= after` 的命中（按 `--sort path` 顺序，line 同文件递增）。跳过阶段不累计结果但计入超时；若超时发生在跳过阶段则明确报错 `search_cursor_timeout`，不返回重复/漏项。
    - `python` 后端：`after={"position": [dir_stack...], "file": path, "line": line}`，或实现为稳定的文件序号+行号；必须能从上次位置继续，不每次从根重扫。
  - 游标 identity 包含 root、backend 兼容集合、pattern、query、mode、case_sensitive、include/exclude、排序选项；参数变化返回 `search_cursor` 错误（沿用现有错误码）。
  - 测试与文档只按 v2 游标验收；携带非法/v1 游标返回 `search_cursor_invalid`。
- **排序**：默认路径字典序（与 `--sort path` 一致，保证游标稳定）；`prefer` 不作为重排（会破坏游标），而是为每条命中增加 `rank_reason` 提示并在 `guidance` 中建议下一步；真正的相关性排序由 `context_pack` 承担。这是有意的取舍：`search_files` 是确定性分页原语，`context_pack` 是相关性检索。
- 匹配路径校验失败时跳过该条并计数；不泄漏工作区外/敏感路径信息（不返回其存在）。

### 7.3 `context_pack` 工具（一次调用打包多文件证据）

**工具定义**（只读，加入 `file_read` capability）：

```python
class ContextPackArgs(BaseModel):
    question: str | None = None            # 与 terms 至少给一个；长度 ≤ 2000
    terms: list[str] = []                  # 最多 12 个，每个 1..64 字符
    focus_paths: list[str] = []            # 最多 8 个，工作区相对路径
    max_tokens: int = Field(default=2500, ge=300, le=8000)
    include_tests: bool = True
    max_sections: int = Field(default=12, ge=1, le=24)
```

**确定性规划算法**（宿主侧，不调用模型）：

1. **查询词生成**：`terms` 为空时从 `question` 提取标识符（正则 `[A-Za-z_][A-Za-z0-9_.]{1,63}` 与 CJK 连续片段 2..16 字，去掉中英文停用词与常见泛词如 “the/code/file/查看/分析”，取出现次数/长度排序前 12，去重）；显式 `terms` 优先并与 question 提取合并（上限 12）。`focus_paths` 校验为工作区相对路径且候选路径合法。
2. **候选召回与打分**（各来源独立权重，结果去重）：
   - 符号定义命中（索引 `symbols`/FTS，支持所有已索引语言）：`+3.0`，签名/名称完全匹配额外 `+2.0`；
   - 文档标题命中（`doc_heads`）：`+1.0`；
   - 字面命中文件（若索引不可用或作为补充，使用与 `search_files` 相同的 rg 流式查询但只取有界前 `search_max_candidates=30` 个文件及命中行，不暴露全文）：每个不同命中文件 `+0.5`，命中密度（命中数/文件行数）归一化后 `+0..1.0`；
   - `focus_paths` 本身及其 1 跳 imports 邻居：`+2.0`/`+1.0`；
   - 命中文件的 1 跳 imports 邻居（前 2 个最高分）：`+0.4`；
   - 使用 `domain/repo_map.py` 的个性化 PageRank（若已有实现/可复用）在候选子图上以 focus+命中为 restart 向量微调 `+0..1.0`；图小（≤30 节点）计算有界。
   - 文件级得分 = 上述加权和；同分按路径字典序，保证确定性。`include_tests=false` 时对 `is_test` 文件降权 `×0.3` 或排除（除非被 focus 指定）。
3. **片段选择**：
   - 每个候选文件选取命中点：符号定义行（含容器/邻接签名，取 `line-2 .. end_line` 的有界片段，单符号最多 `context_pack_context_lines + 8` 行）、字面命中行（`line ± context_pack_context_lines`）、文件开头（无命中但为 focus 时前 40 行）；
   - 同一文件多个命中合并重叠区间；每文件最多 2 个片段（定义片段优先），每片段最多 `2*context_lines + 1` 行且不超过 `max_snippet_lines`（默认 60）；
   - 读取当前文件：校验 `candidate_path`、大小（≤ `workspace_index.max_file_bytes` 或 `files.max_bytes`）、UTF-8、非二进制；计算当前 `sha256`；若索引记录存在且与当前 sha 不一致 → 丢弃索引定位，退化为对该文件现场字面搜索/全文件开头定位（或跳过），不返回过期内容。片段文本直接来自当前盘上内容，不来自索引缓存。
4. **预算打包**：按排序依次加入片段；使用 `infrastructure/tokenizer.py` 计算内容 token（`estimated` 按规则上浮），计入 output 头部/元数据预留 `reserve_tokens`（约 200）；超过 `max_tokens` 时停止并设 `truncated=true`；单个片段超预算时按行截取能容纳的前若干行（保持起始行号准确），仍无法容纳则跳过该片段。总输出字符/字节同时受 `workspace.output_max_bytes` 等硬上限约束。
5. **返回结构**：

```json
{
  "sections": [
    {"path": "src/a.py", "start_line": 10, "end_line": 52, "sha256": "…",
     "reason": "symbol|literal|focus|import_neighbor|doc", "text": "…"}
  ],
  "symbols": [{"path": "src/a.py", "name": "run", "kind": "function", "line": 12, "signature": "def run(x)", "reason": "…"}],
  "unread_candidates": [{"path": "src/b.py", "score": 4.2, "reason": "import_neighbor"}],
  "estimated_tokens": 2310,
  "estimated": true,
  "truncated": false,
  "index_state": "fresh | refreshing | stale | unavailable",
  "backend": "index+rg | rg | python",
  "guidance": "…下一步建议…",
  "next_actions": ["read_files", "search_files"]
}
```

- 所有 `sections[].path` 均为相对路径；不返回工作区外/敏感路径（候选生成阶段过滤）。
- 审批：与 `search_files` 同属只读工作区内工具，按现有 `approval_reason`/`approval_scope` 处理（工作区内 `ask/auto` 免逐项批准；`full` 模式同理；越界路径在校验阶段即 `path_denied`）。返回内容进入模型上下文仍受 `context` 预算约束：工具结果本身由 `ToolGateway` 限额（`workspace.output_max_bytes`）并可选按 `context` 的 L1/L2 处理。
- 当 `workspace_index.enabled=false` 或索引损坏/构建中：使用 live `rg`（候选文件 + 命中行）+ 对候选文件现场符号抽取（现有 `repo_map` 抽符号函数），返回 `index_state="unavailable|refreshing"`、`backend="rg"`；功能不退化，仅性能下降。
- 索引尚未构建时首次调用不应阻塞整个构建：触发后台刷新并立即用 live 路径给出结果；后台完成后后续调用使用索引。

### 7.4 `repo_map`、`symbols` 与项目指令

**RepoMapService（改造）**：

- 注入 `WorkspaceIndex`（可选）：`refresh()` 从索引读取 `files` + `symbols` + `refs`（不是重新解析整个工作区）；`_files_signature()` 改为 `index.manifest_digest()`，不再 `rglob("*")`。仅当索引不可用且配置允许时回退到有界目录遍历（补上跳目录/符号链接/总文件数上限，修复当前缺陷）。
- 结果缓存：节点内 LRU（按索引 digest + focus_paths hash）；可选磁盘缓存 `<profile_home>/index/repo_maps/<digest>-<focus_digest>.json`（纯文本渲染结果），索引变化/版本变化自动失效；缓存大小上限与清理策略（每工作区最多保留 20 个，按 mtime 淘汰）。缓存只是加速，不参与正确性：返回前渲染结果来自索引元数据，不包含源码内容。
- 支持 `focus_paths`（最多 `repo_map.focus_paths_max=8`），PPR restart 向量集中于 focus 文件与高相关符号；渲染受 `repo_map.token_budget`（默认 1024）与 `symbols_per_file` 约束，输出开头标注 `scope: full|partial`、`digest`、`focus_paths`、`index_state`，被截断时诚实说明。
- **进入上下文的方式**（修订 §5.7）：`render_prefix()` 保留 API 但不再拼接到静态系统提示；若 `repo_map.inject_prefix=true`，由 host 作为动态 `PinnedBlock(kind="repo_map")` 注入投影（受 `pinned_facts_max_tokens`/各自 token 预算约束），模型也可以显式调用 `repo_map` 工具刷新（`focus_paths` 参数新增，`refresh=true` 强制刷新索引/地图）。

**`symbols` 工具**：

- 优先走 WorkspaceIndex：`query` 在 `symbols.name`/FTS 和 `refs.name` 中精确/前缀匹配（受 `pattern` glob 过滤路径、`max_results` 限制），返回字段 `{matches:[{path,line,kind}], truncated, next_cursor}`，新增 `backend` 字段。索引不可用时回退 Python AST/正则扫描。游标统一为 v2（编码 backend、identity、offset/after），不兼容旧游标。
- `kind` 取值为 `definition | reference | call | import`（类/函数定义输出 `definition`，非定义引用输出 `reference`，其余按 `call`/`import` 输出；内部细分类放可选 `symbol_kind` 字段）。

**`code_navigation` + LSP 进程池**：

- 新 `LspPool`（配置 `lsp_pool.enabled` 时启用；默认启用但无配置服务器时 `navigate()` 立即返回 None，与现状一致）：
  - key = `(workspace_realpath, language)`；每语言至多一个活跃 server（或每 key 一个）；池总上限 `max_servers`，LRU 空闲回收（`idle_seconds`）；
  - 首次创建按现有 `configured_server(language)` 启动，初始化 `initialize/initialized`；维护 `documents`：文件 URI → 已同步版本与内容哈希；请求前读取当前文件，若与上次同步内容不同则发送 `textDocument/didChange`（变更全文，版本号递增）或关闭重开；请求后再次校验磁盘内容未变（沿用现有防御），若变则丢弃结果；
  - 每个 server 一个请求锁（单请求串行），请求超时 `request_timeout_seconds`；超时/进程退出/协议错误：杀掉进程树（Windows Job/进程组清理），按退避（1s/2s/4s，最多 `max_restarts`）重启，下次请求重试一次；Profile 关闭时关闭全部进程；
  - 所有返回位置仍经 `permitted_location` 过滤（工作区内、非敏感路径、`candidate_path` 校验）；不读取工作区外文件。
  - 回退：LSP 不可用/失败时，`code_navigation` 调用索引的 symbols/refs 查询或现有 Python 扫描回退，并在结果中标注 `backend`；写文件后不主动发送诊断，只在模型显式调用 `operation=diagnostics` 时读取（可选返回诊断摘要作为验证证据，不改变权限）。

**项目指令缓存**：

- `project_instructions()` 路径发现不变（逐级向上 `AGENTS.md`），增加 admission/会话级缓存：以 `(workspace, directory, (path, size, mtime_ns, ctime_ns, ino))` 为键，缓存解析后的指令文件文本/metadata（LRU，有界大小）；命中后用相同 version 校验，内容变化即失效。缓存只避免重复解析，不改变“写前 `_require_project_instructions` 仍校验”的规则。
- 系统提示/工具描述中的指令提示改为：“存在项目指令时用 `project_instructions(path)` 按需读取”；不在每次请求把整棵树的 `AGENTS.md` 塞进上下文。`PROJECT_PROMPT` 增补大项目读取策略三句（见 §7.6）。

### 7.5 读取登记、变更感知与循环检测

**ObservationRegistry / 读取登记**：

- 每次投影，`ObservationIndex` 生成当前 admission 已读文件范围（path → ranges list, sha256, 最近顺序）；作为 `PinnedBlock(kind="observed_files")` 以极简形式注入（≤300 tokens，超出按最近优先截断）：`已读且未变更: src/a.py:1-120 (sha a1b2c3d4), ...`。
- **重复读取提示**：`ToolGateway._invoke` 处理 `read`/`read_files` 前（非阻塞）查询本 admission ObservationIndex：
  - 若同一 path 同一行范围、且磁盘 sha 未变、且原内容仍在当前投影中（未归档/未 L2 替换）：结果仍正常返回但附加 `duplicate_read: true, guidance: "该范围已读且未变更，可直接引用已有内容"`；若原内容已被压缩掉：返回 `duplicate_read: true, previously_read: {path,ranges,sha256}, archived: true`，仍返回所请求的当前内容（不阻止合法重读，模型可能已丢失细节），但计为重复读供 loops 统计。
  - 若文件自上次读取后发生变化（sha 与记录不同）：正常返回新内容并附加 `changed_since_last_read: true, previous_sha256: ...`，提醒模型之前基于旧内容的结论可能过期。写工具的 `expected_sha256` 校验不变。
- `read`/`read_files` 返回的 `sha256` 继续保留；索引/上下文观察使用同一哈希。

**循环检测扩展（`runtime/loops.py`）**：

新增纯函数检测器，两引擎共享、统计按当前 admission 的 canonical dict 消息：

| 检测器 | 判定 | 默认阈值 | 动作/事件 |
| --- | --- | --- | --- |
| `repeated_batch` / `path_oscillation` / `repeated_read` / `read_saturation` | 既有 | 保持现有配置 | 既有收尾/信号路径扩展 |
| `repeated_search` | 同一 query/pattern（忽略 cursor）连续 ≥N 次，或不同查询但结果路径集合高度重叠（Jaccard ≥0.9）连续 K 次 | `loops.repeated_search_threshold=3` | `LoopSignal("repeated_search", ...)`；引导改用 `context_pack` 或定点 `read_files` |
| `no_new_info` | 连续工具批次返回结果的规范化摘要（路径集合 + 命中数 + 文件 sha + 退出码）哈希完全一致，无新证据 | `loops.no_new_info_threshold=2` | `LoopSignal("no_new_info", ...)`；与 L2 压缩/收尾联动 |
| `read_without_progress` | 连续多轮（≥N）只有读类工具，ObservationIndex 无新文件/无新范围且无写/验证回执 | `loops.no_progress_threshold=6` | `LoopSignal("read_without_progress", ...)`；提示总结并收尾 |

- 接入：Standard 在 `_model` 前调用 `detect_loops`（已接入），新增返回信号传给收尾判断；Deep Guard 的 `coding_loop_signal` 扩展上述检测器（仍受 `loops.enabled` 控制）。检测命中不直接强制失败：进入收尾/要求重新规划；当作业有未完成步骤且可交接时，循环信号可在安全边界触发 handoff 或 Stop Gate 引导，而不是空转到预算耗尽。
- 事件：命中时写 `loop.detected` 事件（`{kind, detail, step, tool}`）并写入 `RuntimeState`，便于评测统计“无效重复”。

### 7.6 提示契约更新与性能/安全

**提示更新**（`application/workspace.py::PROJECT_PROMPT`，会话创建时冻结进 `session.prompt`，后续不重渲染）：

在现有三段协议基础上增加（简洁、不膨胀）：

- “大型或陌生仓库优先调用 `context_pack(question=...)` 获取有界的关键片段与符号位置，再对具体文件调用 `read_files`；需要单次字面/正则检索时用 `search_files`，不要用 bash grep/find 替代文件工具。”
- “项目结构概览使用 `repo_map(focus_paths=[...])`；已读且 sha 未变的文件不要重复整段读取，只读未读区间或变更文件。”
- “技能/规则：当系统列出可按需加载的技能时，仅在任务需要时调用 `load_skill(name)`；不要把技能全文默认并入上下文。”
- “每次完成一个工作步骤后用 `task_plan` 更新计划状态；无法继续时标记 blocked 并说明原因，不要伪报完成。”

`deep.py` 中追加的 coding 指南同步加入“读已登记文件/使用 context_pack”的提示；具体文本实现时保持精炼。

**性能目标与基准**（`scripts/benchmark_coding.py` 扩展生成合成仓库，默认 10k 文件/约 100 万行，含多语言混合与测试目录；另加单文件 5MB/嵌套目录/符号密集场景）：

| 指标 | 目标（设计验收线） | 测量方法 |
| --- | --- | --- |
| `context_pack` 目标文件命中 | 预置 30 个“问题→期望文件”（直接定义 + 间接依赖），top-5 召回 ≥ 85%，top-1 命中 ≥ 65% | 合成仓库标注查询集；确定性打分可复现 |
| 热 `context_pack` 延迟 | P50 < 400ms，P95 < 1.5s（索引已新鲜、查询词 3–8 个、预算 2500 tokens） | 本地基准，排除首次索引构建 |
| 全仓 `search_files` | 有 `rg` 时 backend=rg（不再因 48 文件/1MB 退回 Python）；简单字面查询 P95 < 800ms；不因 200 文件上限意外失败 | 注入大仓库，断言 backend 与 `truncated_reason` |
| `repo_map` 增量刷新 | 修改/新增 1 个文件后 `refresh` P95 < 500ms（索引存在），不出现全仓 `rglob` | 计数器/调用桩断言不存在原生全量遍历 |
| 索引首次构建 | 10k 文件后台构建 < 60s（4 核本地 SSD，目标非 CI 硬门槛）；构建期间检索可用并标注 `refreshing` | 单独基准，CI 只用小仓库做功能测试 |
| 多文件分析任务 | 同题重复读次数下降 ≥ 30%，完成任务总 token 下降 ≥ 15–25%，工具轮次下降 ≥ 20% | 固定脚本/录制模型轨迹回放（无真实模型依赖）对比基线 |
| 长任务压缩/续跑 | 脚本化 100+ 步任务跨 ≥3 次 L3 压缩与 ≥1 次 attempt 交接完成；未决派发数为 0；重复写回执数为 0 | 确定性脚本模型 + 断言事件/回执 |
| 压缩质量 | Summary V2 保留验收/变更/命令事实的断言通过率 100%（单元测试集）；摘要 token 不超过 `summary_max_tokens` | 单元测试 |

**安全与资源控制**：

- 索引构建和 rg 查询都使用 `candidate_path`/敏感路径过滤；索引不保存源码，降低泄漏面；索引文件位于 Profile 状态目录，不暴露给模型访问（模型路径工具拒绝 state_root）。
- `rg` 子进程：参数数组调用、不经过 shell；`command_environment()` 剥离密钥环境变量；超时/上限强制终止并清理进程树；Windows 使用现有 `WindowsJob`，POSIX 独立进程组。
- 索引构建的 I/O 并发受 `local_io` 信号量/Backpressure 限制；同一索引单飞刷新，避免多个工具调用同时遍历；Profile 关闭时取消后台刷新任务并等待线程/子进程退出。
- 跳过符号链接/Junction，防越界；git 命令在 workspace root 执行且限时。
- LSP 池子进程有总上限和空闲回收，Profile 生命周期内统一清理。

---

## 8. 接口、工具与事件清单

### 8.1 工具变更

| 工具 | 变更 | 授权/风险 |
| --- | --- | --- |
| `search_files` | 新增可选参数 `mode/case_sensitive/include/exclude/prefer/context_lines`；新增返回字段 `backend`（可选 `rank_reason`）；rg 直接流式执行 + v2 游标 | 只读，沿用工作区读规则（`file_read`） |
| `context_pack` | 新增只读工具（参数与返回见 §7.3） | 只读核心，`file_read` capability |
| `symbols` | 后端可选索引查询，输出新增 `backend`，现有字段保持不变 | 只读 |
| `repo_map` | 新增 `focus_paths`、`max_tokens` 参数（`refresh` 已有）；输出 `scope/digest/index_state/focus_paths` | 只读 |
| `code_navigation` | 后端使用 LSP 进程池，失败回退索引/Python；输出可带 `backend` | 只读 |
| `read`/`read_files` | 结果可选新增 `duplicate_read`、`changed_since_last_read`、`previously_read` 提示字段 | 只读，现有字段保持不变 |
| `task_plan` | 新增宿主控制工具（§6.1）；不写工作区，不生成 external effect，但计入工具调用并写任务事件 | 新核心 capability `task_control`（`risk="read"` 的宿主状态类别，审批语义由宿主 claim 保护） |
| `load_skill` | 新增只读工具（`{name}` → 冻结知识快照中的技能正文/元数据） | 只读；`skills`/知识 capability |

- 更新 `application/capabilities.py`：`ALL_BUILTIN_TOOLS` 增加 `context_pack`、`task_plan`、`load_skill`（共 23）；`CAPABILITY_VERSION` 升至 4；`READ_ONLY_CORE` 包含 `context_pack`、`load_skill`；新 capability 描述加入 `manifest()`/`/capabilities`。所有会话创建时 `derive_grants()` 自动授予全部 23 个内置工具（`load_skill` 同样授予，无技能时返回空列表，避免按知识变化引起工具集漂移）。
- 工具描述/schema 在会话创建时冻结并从绑定读取（§8.2）；后续代码中新增/修改的工具 schema 只对之后创建的会话生效。

### 8.2 工具 schema 冻结（会话内确定性）

工具 schema 在会话创建时冻结并随会话运行，保证同一会话跨重启/回放的模型请求确定：

1. `SessionRuntime.snapshot()` 把 `tools: tool_definitions(...)` 写入快照；`version=5` 为唯一版本，包含 `context_projection` 对象（§4.4）、`capability_version=4`；工具按 `name` 排序冻结。
2. `runtime` 装配时（`bootstrap.ProfileApplication.runtime()` 与 `InstanceHost` 路径）从 `binding = await self.sessions.policies.get(session.id)` 取 `binding["snapshot"]["tools"]` 作为 `tool_specs` 传入；**缺失即抛 `runtime_mismatch`，不回退当前生成**。
   - Deep：`HarnessRuntime.__init__` 接受 `frozen_tool_specs`，按冻结 schema 的 `name` 绑定执行器（执行器为当前 `ToolGateway`/`TOOL_ARGUMENTS`）。
   - Standard：`StandardRuntime.tool_specs` 使用同一冻结列表；模型侧 `LangChainModel.with_tool_specs`/`complete` 使用传入定义。
3. `SessionRuntime.validate()`：
   - 校验 `snapshot.version == 5`，否则 `runtime_mismatch`；
   - 工具名集合必须等于 `session.tools`；MCP 工具名必须存在于当前发现目录且绑定一致；`model`、`execution` 等字段严格比较；
   - **不比较**冻结 `tools` 的 JSON 与当前 `tool_definitions()` 的输出；改为 `assert_tool_schemas_supported(binding.snapshot.tools)`：每个冻结 schema 的 `name` 必须有当前执行器（内置工具在 `TOOL_ARGUMENTS`，MCP 在发现目录），且其 JSON Schema 可被当前 Pydantic 模型接受（参数只增不删、新增参数必须可选或带默认值）。
4. `capabilities` manifest/UI 显示冻结的 23 工具列表。
5. 开发约束：内置工具参数只增不删、不改必填性；破坏性参数变化必须走新工具名或新的 capability 版本，且不承诺对旧会话兼容（clean cut）。

### 8.3 事件清单（追加式 JSON）

| 事件 | 触发点 | 主要 payload 字段 | 事务 |
| --- | --- | --- | --- |
| `context.compacted` | L1/L2 有效级别变化（`persisted=false`）；L3/L4 提交（`persisted=true`） | `revision, level, reason, persisted, policy_version, tokens_before, tokens_after, estimated, archived_messages, summary_version, summary_digest, facts_digest, admission_id` | L3/L4 与 head/archive/compaction 同事务；L1/L2 在投影后追加（不含 claim 修改也可用 append_event 独立事务，或随下一次写入） |
| `context.reset` | 显式 reset 或作业 L4 | `revision, mode, package_digest, reason` | 与 commit_reset 同事务 |
| `context.integrity_failed` | 完整性校验失败 | `revision, missing, level` | 审计日志/事件（不改变数据） |
| `context.prefix` | 静态/动态前缀首次或变化 | `fingerprint, previous_fingerprint, hit, invalidation, dynamic_fingerprint` | 独立/随投影后 |
| `task.created` / `task.updated` / `task.step_completed` / `task.blocked` | Task Ledger 变更 | `task_id, revision, step_id, status, evidence_refs`（按类型裁剪） | 与任务状态更新同事务 |
| `run.handoff` | 作业 attempt 安全边界交接 | `task_id, job_id, position, attempt, reason, next_step, package_digest` | 与 admission 终态写入同事务（由 runtime/executions 写入） |
| `run.continued` | 新 attempt admission 创建 | `task_id, job_id, position, attempt, previous_attempt, package_digest` | 与 admission 创建/attach 同事务或随后事件 |
| `job.stage_retry` | 操作员 `retry_stage` | `job_id, position, attempt, reason, operator, forced` | 审计事件（`forced=true` 必含 `reason`） |
| `schedule.fired` / `schedule.skipped` | 调度触发/重叠跳过 | `schedule_id, fire_epoch, submission_key, target, reason` | 随提交/跳过记录 |
| `stop_gate.rejected` | Stop Gate 拒绝最终答案 | `admission_id, checks, rejection_count` | 随反馈消息写入/事件 |

事件为追加式 JSON；`context.compacted` 等事件的字段只增不改。clean cut 后不存在旧版本事件，`telemetry.py` 直接按本表字段派生 span（可将 `context.compacted`/`run.handoff` 映射为事件属性），保持默认关闭内容捕获。

### 8.4 新增错误码（`DomainError.code`）

| code | 含义/触发 |
| --- | --- |
| `schema_backup_failed` | 迁移前备份/磁盘检查失败（未修改库，仅 v13 之后的迁移） |
| `schema_migration_failed` | 某迁移步骤失败并已回滚该步（v13 之后的迁移） |
| `schema_unsupported` | v12 及更早状态目录、未知非空目录、旧版本归档（clean cut：提示使用新状态目录） |
| `context_conflict` | 上下文 revision 乐观锁冲突（保留现有错误码语义） |
| `context_integrity_failed` | 压缩/续接后缺失权威事实或消息配对损坏 |
| `context_budget_exhausted` | 经过可用压缩级别后仍超硬预算（保留现有错误码） |
| `context_operation_invalid` | 非法 compact/reset 参数或会话非空闲 |
| `task_not_found` / `task_revision_conflict` / `task_evidence_missing` / `task_invalid_transition` | Task Ledger 校验 |
| `continuation_blocked` | 续跑被未决派发、预算下限、次数或失败指纹规则阻止（返回结构化原因；通常体现为 job blocked/命令响应） |
| `search_backend_unavailable` | regex 模式无 ripgrep 等 |
| `workspace_index_unavailable` | 不对外报错：工具返回降级结果并带 `index_state`；仅在索引写权限/目录不可创建时记录日志并禁用索引 |
| `schedule_*` | 复用 `schedule_invalid`，新增 `schedule_not_found`、`schedule_target_missing` |

---

## 9. 故障、并发与一致性

| 场景 | 窗口 | 恢复/保证 |
| --- | --- | --- |
| L3 压缩提交 | 更新 head/archive/compaction/event 之间 | 单 SQLite 事务 + `assert_claim` + revision 比较；失败全回滚；下个模型调用重新计算投影；不会出现 head 指向未归档消息 |
| 模型调用前崩溃 | 压缩已提交、模型回执未保存 | 重启后从 checkpoint 恢复，投影由持久化 head 确定重建，digest 相同（回放确定性） |
| 投影后、执行工具前崩溃 | 无写入 | 现有 claim/generation 恢复逻辑不变 |
| 手动 compact/reset | 与运行中 admission 并发 | 服务校验会话空闲 + 事务内复核活跃 admission，非空闲拒绝；运行中 runtime 的 claim 校验防止并发写 head |
| 作业 handoff | 触发信号与 admission 终态/事件 | 安全边界内先检查无 `dispatched` effect；admission `started→interrupted` 与 `run.handoff` 同事务（若现有 `executions` 终态接口只更新 admission，则扩展同一事务接口写事件）；JobService 幂等根据事件/attempt 状态决定是否新建 attempt；崩溃后启动恢复重新 `kick` job，依据持久化状态继续，不重复创建（request_id 唯一） |
| 新 attempt 创建 | 会话创建/attach/admission 提交之间 | 按现有 `request_id`/`submission_id` 幂等；若中途崩溃，`JobService.advance` 重新 enqueue 时复用或重建新 attempt（`job_stage_attempts` 唯一键 job/position/attempt 防重）；不携带旧 attempt 的任何工具调用 |
| 未决派发遇到续跑 | 任意 | `effects.status='dispatched'` 检查阻断 handoff 与 retry；只允许 reconcile/新分支，维持 I6 |
| 调度触发 | 提交成功与更新 `last_fire/next_fire` 之间 | `submission_key` 幂等 + Admission `(session, principal, submission_id)` 唯一 + jobs.request_id 唯一；重复 tick 不会重复建 admission/job |
| 索引刷新 | 分批/崩溃 | 每批事务原子，下次按清单差异续做；损坏版本不符直接重建；查询现场校验 sha 并用 live 回退 |
| 迁移中途崩溃 | 每步事务已提交到某版本 | 重启后从该版本的 `user_version` 继续；备份保留；单步失败回滚到该步之前 |
| 旧状态目录 / 旧归档 | 启动或恢复 | v12 及更早状态目录直接拒绝（`schema_unsupported`，不修改文件、不迁移）；v12 归档拒绝恢复；用户需新建状态目录 |
| 模型回执与摘要 | 摘要模型调用重放 | 摘要以 `kind='summary'` 缓存于 `model_receipts`；相同 key/digest 重放直接读缓存，不重复调用/计费；token 计入 run 预算 |

并发约束：仍基于单实例单 worker + Profile owner 锁 + 每 session 串行 admission。新增的索引后台刷新与调度循环是 Profile 内的辅助任务，不持有 admission 执行权，不修改业务执行状态（调度仅创建标准 admission/job）；Profile 关闭顺序：先停止调度循环/后台索引任务并等待，再走现有 mutation/drain/owner 释放。

---

## 10. 测试与验收

### 10.1 测试清单

| 文件（新增或扩展） | 覆盖点 |
| --- | --- |
| `tests/test_migrations.py`（新） | 新库直接建 schema 13；v12/v11 状态目录拒绝且文件字节不变；`user_version > 13` 拒绝；合成 `13→14` 迁移成功/失败回滚与备份校验；`schema_migrations` checksum；归档仅接受 v13，v12 归档拒绝 |
| `tests/test_context_kernel.py`（新） | token 预算公式（精确/估算上浮）；L0–L4 阈值表驱动；软阈值前不归档；L1/L2 保持 tool 槽位与 pairing；L2 证据账本不丢路径/退出码/哈希；当前轮压缩不破坏最近工具；hard cap 三约束；估算标记 |
| `tests/test_context_compaction.py`（新/扩展 `test_context_budget.py`、`test_context_governance.py`） | L3 事务/租约丢失回滚；`summary_json` 合并与确定性；默认 extractive 输出确定；hybrid 摘要缓存/限额/失败回退；integrity 失败场景（丢验收/丢变更/配对损坏）；`context.compacted` 字段；重启后同输入投影 digest 稳定 |
| `tests/test_tool_schema_freeze.py`（新） | 快照 `version=5` 唯一；运行时发送冻结 schema 而非当前生成；冻结 schema 与当前执行器兼容性校验；缺失快照/未知版本抛 `runtime_mismatch`；所有会话 23 工具；MCP 绑定校验严格 |
| `tests/test_task_ledger.py`（新） | 任务创建/计划更新/乐观锁；done 需证据；blocked 需原因；失败指纹规范化；续接包内容与预算裁剪优先级 |
| `tests/test_job_continuation.py`（新） | 脚本模型触发 handoff→新 attempt→完成；预算硬上限跨 attempt；相同失败指纹阻断；`retry_stage force=true` 突破次数/指纹但写审计、且不能突破总预算或未决派发；无新派发/重复写；未决派发阻断 handoff；old attempt 会话不复用；detail 聚合 used |
| `tests/test_stop_gate.py`（新） | 默认 `enabled=true` 下：无任务/无验收命令的普通会话不拦截；有未完成步骤拒绝完成并注入反馈；验证命令 not_run/stale/failed 拒绝；拒绝次数上限→interrupted；关闭开关跳过检查；作业阶段验证仍由 accepted 兜底 |
| `tests/test_archives_index.py`（新/扩展归档测试） | 归档包内不存在 `index/`；恢复后索引目录为空/缺失；首次检索触发后台重建并正确降级 |
| `tests/test_job_dag.py`（新/扩展 `test_jobs.py`） | depends_on 校验（环/越界/自身）；未声明 `depends_on` 时按 group 屏障；显式 DAG 只读并行、写串行；未就绪不启动；失败传播 blocked |
| `tests/test_schedule_host.py`（新/扩展 `test_schedule.py`） | 持久化调度触发一次；引擎重启不重复；overlap skip；catch_up once/skip；幂等 key 崩溃重试；关闭时循环取消 |
| `tests/test_workspace_index.py`（新） | 增量增/改/删；跳过目录/敏感/符号链接/二进制；git 与目录两种收集；预算批处理；损坏重建；并发单飞；manifest digest |
| `tests/test_search_files_v2.py`（新） | 大仓库不再 48 文件/1MB 回退；rg 流式分页与 v2 游标（rg/python 双后端续页）；max_results/output/timeout 截断；regex 无 rg 拒绝；路径校验；backend 字段；v1 游标拒绝 |
| `tests/test_context_pack.py`（新） | 合成仓库命中；预算与截断；sha 现场校验（索引过期时丢弃/回退）；focus/imports 权重；敏感路径排除；索引不可用回退 |
| `tests/test_repo_map_index.py` / `test_symbols_index.py`（新/扩展） | 不再全仓 rglob（调用桩/计数）；repo_map 使用索引增量；focus_paths；符号查询多语言回退；现有返回字段保持 |
| `tests/test_lsp_pool.py`（新） | 服务复用（进程只启动一次）；didChange 同步；超时/崩溃重启与次数上限；Profile 关闭清理；权限过滤 |
| `tests/test_read_observations.py` / `test_loops.py`（扩展） | 重复读/变更提示；ObservationIndex 渲染；repeated_search/no_new_info/read_without_progress；与 compaction 事件联动 |
| 现有测试更新 | `test_capabilities.py`（工具枚举 20→23、CAPABILITY_VERSION=4）、`test_harness_architecture.py`、`test_jobs.py`、`test_schedule.py`、`test_context_*`、`test_database.py`、`test_model_config.py`、`test_api.py`、`test_permissions.py` 等；全部按 clean-cut 新契约改写（不保留旧行为并存的双测试集） |
| 性能/基准脚本 | 扩展 `scripts/benchmark_coding.py`：生成模式参数；输出 JSON 指标；`scripts/evaluate_coding.py` 增加大仓库定位与长任务脚本用例（不依赖真实模型） |

### 10.2 验收标准（实现完成的定义）

1. 所有现有测试按新契约改写后通过（clean cut，不保留旧行为并存断言）；ruff 全绿；`scripts/run_tests.sh` 使用 Conda 解释器与临时状态目录。
2. 版本边界：新目录建出 schema 13；v12/v11 状态目录被拒绝且文件未被修改；`archives` 仅接受 v13、包内无 `index/`；迁移框架经合成 `13→14` 测试验证成功、失败回滚与备份；`schema.py` 声明与运行时结构一致。
3. 上下文：脚本化长会话（100+ 轮）token 始终不超硬预算；跨 ≥3 次 L3 压缩保留验收/变更/命令事实；`summary_max_tokens` 遵守；默认 `extractive` 输出确定、无模型摘要调用；`hybrid` 缓存/限额/回退通过；L1/L2/L3/L4 事件可追溯；重启后同输入投影 digest 一致。
4. 长任务：脚本化 job 在预算耗尽前 handoff，下一 attempt 以续接包继续并最终完成；无重复写；每个 job 总用量不超过 `job.budget`；相同失败不循环；`retry_stage force=true` 仅在提供理由时执行、写审计且不越过总预算/未决派发；未决派发永远进入 blocked 对账。
5. Stop Gate：默认开启下，普通无台账会话不误拦；有未完成步骤/未验证命令时拒绝 `completed` 并在上限后 `interrupted`；作业验证由 `accepted` 兜底。
6. 大仓库：合成 10k 文件基准达到 §7.6 的目标（至少所有确定性断言：backend=rg、无全量 rglob、命中率与预算）；索引不可用/损坏时功能透明降级；归档恢复后索引可重建。
7. 安全：所有新读写路径经过 `candidate_path`/`sensitive_path` 校验的测试通过；索引不包含敏感路径；rg/LSP 子进程环境剥离密钥、超时清理；审批 scope 测试覆盖新只读工具。
8. 文档：`ARCHITECTURE.md`、`DEVELOPMENT.md` 增量记录新模块、配置、实验/缺口（如 hybrid 摘要、自动调度、索引规模上限等），并明确记录 clean-cut 版本边界，保持如实描述。

---

## 11. 分期实施与 PR 拆分

每一期都可独立合并与回归；前置依赖明确。所有新能力默认开启（`stop_gate.enabled=true`、`workspace_index.enabled=true`、`continuation.enabled=true`、`lsp_pool.enabled=true`、`summary_mode=extractive`）；灰度开关仅用于运行时关闭能力，不存在旧投影/旧会话路径。clean cut 意味着 P0 合入后旧状态目录（schema ≤12）不再可启动，发布说明必须显著提示。

| 期 | PR/内容 | 主要文件 | 前置 | 完成标志 |
| --- | --- | --- | --- | --- |
| **P0 基座** | schema 13 全新基线（任务/上下文/调度/回执 kind/attempt 列，无 ALTER 迁移）；v12 拒绝启动；前向迁移框架（v13→未来）；新配置段与校验（删除旧配置键）；冻结上下文策略与工具 schema（v5 唯一，无 legacy 分支） | `migrations.py`、`database.py`、`schema.py`、`config.py`、`server.yaml`、`session_runtime.py`、`context.py`、`bootstrap.py`、`tests/test_migrations.py`、`tests/test_tool_schema_freeze.py` | 无 | 新库建 v13；v12 拒绝且不改文件；冻结契约与配置加载测试通过 |
| **P1 上下文内核** | `context_policy.py`、`context_kernel.py`、ContextProjector 门面 L0–L4 + Summary V2 + ObservationIndex + integrity；Standard/Deep 统一投影；prefix/cache 事件；`load_skill`；compact/context API（先 soft/reset）；`context.compacted` 事件 | `domain/context_policy.py`、`runtime/context_kernel.py`、`runtime/context.py`、`runtime/standard.py`、`runtime/deep.py`、`runtime/guard.py`、`runtime/state.py`、`application/tools.py`、`api.py`、`server.yaml`、上下文测试 | P0 | 长会话投影/压缩测试通过（仅 `kernel-v3` 路径）；事件与预算断言通过 |
| **P2 长任务** | Task Ledger（表/服务/`task_plan` 工具/事件）；续接包与 job handoff/续跑/失败指纹/预算聚合；Stop Gate（默认开启）；DAG `depends_on`；调度表 + 宿主循环 + API；`/sessions/{id}/continue`、`retry_stage force=true` 审计 | `domain/task_state.py`、`application/tasks.py`、`infrastructure/tasks.py`、`runtime/continuation.py`、`runtime/stop_gate.py`、`application/jobs.py`、`infrastructure/jobs.py`、`application/schedules.py`、`bootstrap.py`、`api.py`、`cli.py` | P0（P1 可并行，但 Stop Gate 集成需 P1 的 ContextProjector） | 脚本化长任务续跑/防循环/防伪完成测试通过；Stop Gate 默认语义与 force 审计测试通过 |
| **P3 大仓库读取** | WorkspaceIndex + 增量刷新；`search_files` v2（仅 v2 游标）；`context_pack` 工具；`repo_map`/`symbols` 接索引与持久缓存；LSP 池；读取登记/重复读提示；loops 扩展；提示更新 | `infrastructure/workspace_index.py`、`application/context_pack.py`、`application/workspace.py`、`application/repo_map.py`、`application/symbols.py`、`application/tools.py`、`infrastructure/lsp.py`/`lsp_pool.py`、`runtime/loops.py`、`PROJECT_PROMPT`、索引/检索/导航测试 | P0（可与 P1/P2 部分并行） | 10k 仓库基准达标；检索/context_pack/导航测试通过；无索引时回退正常；归档排除 `index/` |
| **P4 收尾与验收** | 基准脚本完善；评测用例（轨迹回放/大仓库/长任务）；配置调优；文档更新；clean-cut 迁移说明与 release note | `scripts/benchmark_coding.py`、`evaluate_coding.py`、`DEVELOPMENT.md`、`ARCHITECTURE.md`、`README.md` | P1–P3 | 全量门禁、基准指标、文档与 parity 记录完成 |

建议每个 PR 的硬规则：`schema.py` 的改动只能追加**新版本迁移**（不得修改 v13 基线，除非同 PR 仍是未发布的 v13 开发期）；工具 schema 冻结仅在会话创建时生效，参数只增不删、新增必填参数需能力版本升级；涉及事务/回执的改动必须增加崩溃点/回滚测试；不得把测试依赖真实模型/网络。


---

## 12. 风险、取舍与已确认决策

| 风险/取舍 | 说明 | 缓解/决策建议 |
| --- | --- | --- |
| token 估算精度 | 本地 Ollama 等未知编码只能估算；估算偏低会导致超窗，偏高浪费预算 | 保守上浮 10%（可配置）；可用 provider `usage` 回归校准后续版本；`UsageReport.estimated` 显式标记，不冒充计费；tiktoken 已知编码精确计数 |
| 摘要模型调用 | hybrid 摘要会引入额外成本、延迟和非确定性 | 默认 extractive 确定性；hybrid 需缓存+限次+失败回退；摘要输出仅进入 `kind='summary'` 回执，token 计预算但不算主模型调用数 |
| 工具 schema 冻结 | 会话冻结 schema 长期可调用要求执行器只增不删 | 写入开发约束与冻结测试；破坏性参数变化走新工具名/新 capability 版本；不承诺跨版本旧会话兼容 |
| Clean cut 切换 | v12 状态目录无法启动，用户需新建目录；旧对话不可访问 | 启动错误信息明确指向新目录；发布说明记录 clean cut；不做静默删除或自动迁移；如需保留旧数据由用户自行导出/归档 |
| L1/L2 不持久化 | 审计粒度低于逐次落盘；同一 step 重算依赖策略冻结 | 事件记录有效级别变化；任何改变持久语义的决策（L3/L4）都落库；测试覆盖重启后同输入 digest 一致 |
| 索引过期/一致性 | 文件在索引读取后被修改、符号行号漂移 | 返回片段前现场读盘校验 sha；过期即回退 live；索引只作候选定位，不作为证据来源 |
| 大仓库索引构建耗时/资源 | 10k+ 文件首次构建可能数分钟；非 git 目录遍历有上限 | 后台增量构建 + 查询先走 live rg；`max_files/max_total_bytes` 限界并标记 partial；单飞/可取消；Windows 文件系统性能需实测调参 |
| `rg` 依赖与行为差异 | rg 的忽略规则、Windows 路径/编码与 Python walker 可能不同；极端查询参数 | 参数数组调用、超时与输出上限；无 rg 时字面模式回退 Python 并标注 backend；regex 无 rg 显式拒绝；路径逐条校验；测试覆盖 CRLF/Unicode |
| LSP 进程池稳定性 | 语言服务器泄漏、卡死、Windows 进程清理 | 总上限、空闲回收、请求超时、重启退避、Job 清理、Profile 关闭统一回收；不可用即回退索引/Python |
| 作业自动续跑成本 | 多 attempt 可能消耗更多总预算/时间；模型反复失败 | 硬总预算 + `handoff_ratio` 提前交接 + 最大 attempt 数 + 失败指纹 + 未决派发阻断；交互默认不自动续跑 |
| 显式 DAG 与 group 语义 | 两套调度规则增加理解成本 | 未声明 `depends_on` 的计划沿用 group 屏障；声明后进入显式 DAG；文档与报错明确，测试同时覆盖两模式 |
| 调度循环与多 worker | 单宿主循环依赖单进程；未来多实例会重复触发 | 本期明确单 worker；幂等 submission key 兜底；未来多 worker 前实现租约（沿用 Profile 锁思路） |
| 新增工具触发模型行为变化 | 23 个工具与新提示可能改变模型策略/成本 | 所有会话授予 23 工具；提示精炼；通过脚本化轨迹/真实模型基线评估工具选择、重复读、任务完成率；配置可关闭 Stop Gate/索引/续跑 |
| 已确认决策（本轮锁定） | 1) `summary_mode` 默认 `extractive`；2) `stop_gate.enabled` 默认 `true`（仅在有任务台账或验收命令时拦截，普通会话不误伤）；3) `retry_stage force=true` 允许突破次数/失败指纹，但必须 `reason` + 审计，且不得越过总预算与未决派发；4) `archives` 强制排除 `index/`，恢复后重建；5) clean cut，不兼容历史对话与 v12 状态目录 | 直接按本表实现；不保留待确认开关或旧兼容分支 |

---

以上为 Final v2 实现方案（clean cut，无历史兼容）。实现顺序从 **P0（schema 13 基线 + 配置/策略/工具 schema 冻结）** 开始；P1 上下文内核与 P2 长任务共享 ContinuationPackage/任务头语义，建议先完成 P1 的投影门面再接入 Stop Gate 与 handoff；P3 的索引/检索独立于业务事务，可在 P2 期间并行开发，但工具 schema 变化必须等 P0 的冻结机制合入。所有实现与测试按本方案的 clean-cut 契约执行，不保留旧投影器、旧快照版本或 v12 迁移路径。
