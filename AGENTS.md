# AGENTS.md

This file provides guidance to AI coding agents when working with code in this repository.

## 仓库状态

已完成 Stage 1 核心编排后端与 Stage 2 NiceGUI 本地浏览器工作台落地及离线验证（2026-12-24 更新）：

- 本机环境：Python 3.15.2（`.venv/` 虚拟环境已建立）、CodeBuddy CLI 2.191.6、`codebuddy-agent-sdk==0.3.314`（wheel 内置 `codebuddy-headless` 二进制）、`nicegui==4.2.0`。
- 核心后端服务：多项目注册与双模资产核验（Git CLI / 非 Git 本地 SHA-1 基线 + `difflib`）、官方 `.codebuddy/{rules,skills,agents}` Frontmatter 兼容与 `memory` 剥离、内置 7 预设子代理与 4/7 阶段可自定义流水线模板、渐进式披露上下文编译器（`globs` 剪枝 + 字符预算降级 + 冻结只读快照目录）、Git `worktree` 并行隔离与非 Git 路径重叠分片锁 + 写前备份回滚、SQLite 账本、确定性骨架与 AST 同构闸门、SDK 适配层与 `FakeRunner`。
- 本地浏览器工作台（`src/autodeme/ui/`）：基于 NiceGUI 原生 Quasar 组件构建，严格与核心服务解耦（所有状态读写与流转统一经 `OrchestratorService`），支持多项目/多并行会话切换、项目配置弹窗（资产核验 + 自定义阶段编排）、对话流 + 阶段产物冻结推进、人工授权提交/非 Git 回滚、工程细节抽屉与 `--demo` 离线演示模式。

## 项目定位

`autodeme`（源自 *auto code for me*）是建立在 CodeBuddy Python SDK（`codebuddy-agent-sdk`）之上的**确定性可控开发工作流编排器**，面向研发人员与受控框架下的业务人员，而非 CLI 包装器。

它针对的是 code agent CLI 的三个结构性问题：

1. 长会话下不可预期的会话压缩，以及用户/项目默认记忆污染导致的跨成员结果漂移；
2. 子代理调度不积极、不稳定，“照猫画虎”复制参考模块时容易自由发挥走样；
3. 规约（rules）与技能（skills）由模型自由选用，同类任务每次执行不一致。

核心判断：LLM 是无状态的。可复现性应来自**应用侧编排**——可自定义但确定性推进的工作流阶段、每阶段显式装配且渐进式披露的冻结上下文、前置确定性骨架、运行时硬边界拦截、可判定出口闸门与结构化回执——而不是更长的 transcript、更强的系统提示或更聪明的压缩。

## 设计公理

以下约束直接来自项目目标。实现时不要违背；如需修订，先改本文件并说明理由。

1. **状态在账本，不在对话。** 节点输入来自账本中的产物路径、冻结快照与上游回执，不依赖上一段 transcript。
2. **一节点一 session。** 每个工作流节点启动独立 SDK 会话，结束即释放；必须显式设置 `persist_session=False`。跨节点只传结构化回执与产物路径；禁止靠 compact 维持长会话。
3. **编排者不干活。** 调度层不读业务代码、不写业务文件、不跑长命令。需要读写的步骤必须下发给声明了工具与路径边界的子代理。UI 表现层严禁包含状态机、SQLite 或 SDK 底层逻辑。
4. **上下文按节点装配，不继承。** 每个节点显式声明所需 rules、skills、agent 定义、工具白名单、可读/可写路径和验收条件。保持 `setting_sources=None`，解析项目 Agent Frontmatter 时显式剥离 `memory` 字段，禁止隐式加载宿主的 `.codebuddy` 配置、历史 skills 或全局 MCP。
5. **模型不拥有调度权。** 节点顺序、跳过、重试、闸门、挂起/恢复由应用状态机决定。子代理只能由编排器按名派发，不靠模型自主拉起。
6. **闸门必须可判定。** 每阶段退出时用脚本/断言检查证据（退出码、AST 签名同构、文件存在且非空、schema 校验）。能脚本化的规则不要留给模型判断；闸门不过不得前进。
7. **权限 = 工具白名单 + 真实路径边界。** 通过 `CodeBuddyAgentOptions.tools` 硬裁剪内置工具集，配合 `PreToolUse` hook（`HookMatcher(matcher=None)`）与 `can_use_tool` 在运行时强制执行。提示词里的「只允许改 X」不算数。写目标先解析绝对路径，再拒绝 `..`、符号链接越界与只读快照目录写入；默认不使用 `bypassPermissions`。
8. **回执小、日志大。** 子代理只回结构化回执（结论、产物路径、证据、未决项）；原始日志、完整 diff、搜索结果落文件，不回流编排上下文。
9. **失败不静默。** 回执缺失/非法、闸门未通过、资产断链/越界、环境缺失一律转 `waiting_input` / `blocked` / `failed`，绝不标成功。
10. **不自动提交。** commit / push / merge 需要显式授权，且只提交任务声明的文件；绝不自动 push。

## 当前目录结构与架构分层

```text
pyproject.toml                        # 依赖与构建/测试/ruff 配置（入口 autodeme）
docs/
  mvp-prototype.html                  # 交互式 MVP 对齐原型
src/autodeme/
  models.py                           # Pydantic v2 核心模型（ProjectConfig / StageDefinition / AssetBinding / AssetLink / PlanIR / FrozenSnapshot / Receipt / TaskRecord）
  assets/
    resolver.py                       # 安全路径与软链校验 + 官方 Frontmatter 解析（剥离 memory）+ .codebuddy/ 扫描 + 只读快照目录冻结
    git_verify.py                     # Git CLI / 非 Git 本地哈希 + difflib 双模核验（clean / dirty / committed_ahead / untracked / broken_link / out_of_bounds）
    git_conventions.py                # 项目级 Git 分支命名与 Commit 规范解析/渲染
    presets.py                        # 7 个内置预设子代理 + 默认 4 阶段 / 完整 7 阶段模板
  workspace/
    isolation.py                      # Git worktree 并行隔离、声明文件提交/安全 rebase 推送与归档 ref + 非 Git 路径重叠分片锁与写前备份/一键回滚
    git_safety.py                     # Commit 前物理安全闸门（敏感文件/密钥扫描与体积阈值拦截）
  ledger/
    store.py                          # aiosqlite 多项目账本（projects / asset_baselines / tasks / messages / stage_artifacts / receipts + 大日志落盘）
  compiler/
    compiler.py                       # PathGuard（含只读快照目录保护）+ 渐进式披露 NodeCompiler（globs 剪枝 / inline / index_only / Skill references）
    scaffold.py                       # 确定性 Python 骨架生成（照猫画虎填槽）+ Jinja2 模板 + AST 同构闸门
  sdk_adapter/
    adapter.py                        # AgentRunner 协议 + CodeBuddyRunner（封装 SDK/PreToolUse/can_use_tool/进程内 MCP）+ 离线 FakeRunner
  semantic/
    spec.py                           # LspConfig / LspServerSpec / 只读语义查询结果模型与 MCP 工具常量
    env_detect.py                     # 多源只读环境探测（JDK / Maven / Gradle / Lombok / jdt.ls / Node / vtsls）
    providers.py                      # 语言 Provider 启动规范（P0: jdtls, vtsls），借鉴 MIT solidlsp 参数设计
    base.py                           # ReadOnlyLspClient（封装 pygls v2 BaseLanguageClient，只读 4 原语）
    manager.py                        # LspClientManager（按 (project_id, cwd, server_id) 隔离缓存与回收）
    mcp_tools.py                      # 基于 create_sdk_mcp_server 的进程内只读 MCP 工厂（双重 PathGuard 校验）
  db/
    spec.py                           # DbProfile / DbAccessMode / DbHealthCode / 只读 DB MCP 工具常量
    vault.py                          # SecretVault（OS keyring 优先 + 本地 Fernet vault.enc 降级 + env: 只读引用）
    guard.py                          # sqlglot AST 只读 SQL 校验、LIMIT 注入、敏感列/URI 脱敏与零泄露错误分桶
    connector.py                      # ReadOnlyDbClient（内置 SQLite mode=ro，按需 PyMySQL/psycopg 只读连接）
    mcp_tools.py                      # 基于 create_sdk_mcp_server 的只读 DB 进程内 MCP 工厂（按模式裁剪工具）
  e2e/
    spec.py                           # NetworkExposurePolicy / RuntimeTarget / ServiceSpec / AuthProfile / E2EPolicy
    loopback.py                       # 默认 loopback_only / 可选 lan_allowed、静态命令/Compose 审计与跨平台 Loopback Gate
    guard.py                          # allowed_origins 白名单、高危认证路由拦截与 Header/HAR/JWT 脱敏
    runtime.py                        # RuntimeManager（Build-Once、动态端口、零依赖 SPA+反代托管、进程组回收、Compose 审计）
    mcp_tools.py                      # 基于 create_sdk_mcp_server 的窄 E2E MCP 工厂（封装 agent-browser & Hurl）
  workflow/
    machine.py                        # python-statemachine 状态机 + OrchestratorService（多项目、自定义阶段引擎、冻结推进、授权提交与回滚）
  ui/
    app.py                            # NiceGUI 主入口（build_ui / run_ui / create_demo_runner）
    state.py                          # 纯视图状态与徽标/模式映射辅助
    components/
      sidebar.py                      # 多项目目录接入、资产摘要徽标与多并行会话切换
      project_config_dialog.py        # 项目配置弹窗（资产链接核验 + 自定义阶段与子代理/规则/技能绑定）
      stage_workspace.py              # 对话主工作区、动态阶段进度条、产物确认卡、交付授权区与工程细节抽屉
  cli.py                              # CLI 入口（verify-assets / tasks / ui）
tests/
  test_assets_and_git.py              # Git / 非 Git 核验、软链逃逸拦截、官方 Frontmatter 解析与预设模板测试
  test_compiler_and_scaffold.py       # PathGuard、编译器基础隔离、骨架与 AST 同构闸门测试
  test_compiler_progressive.py        # 渐进式披露、globs 剪枝、预算降级与快照目录读写隔离测试
  test_worktree_and_nongit.py         # Git worktree 并行/选择性提交 + 非 Git 路径重叠分片锁与备份回滚测试
  test_workflow_orchestrator.py       # 多项目隔离、自定义阶段、跳过、阻断与端到端离线编排测试
  test_ui_smoke.py                    # NiceGUI 路由初始化、Git / 非 Git 渲染、配置弹窗与演示模式离线冒烟测试
  test_semantic_lsp.py                # 只读多语言 LSP 底座单元测试（Mock stdio LSP、环境探测、Provider、双重 PathGuard）
  test_semantic_integration.py        # LSP 与 models/compiler/workflow 主链集成与生命周期回收测试
  test_db_broker.py                   # 只读 DB 凭证代理单元测试（vault.enc、sqlglot AST、脱敏、零泄露探测、SQLite 端到端）
  test_db_integration.py              # 只读 DB 代理主链集成测试（向后兼容、Bash DB CLI 防火墙、会话级提权不污染默认配置）
  test_e2e_loopback.py                # 网络可见性策略（loopback_only 默认 / lan_allowed 可选）与 Loopback Gate 测试
  test_e2e_runtime.py                 # 两套并行前后端独立会话动态端口、SPA 回退、/api 反代与编译失败阻断测试
  test_e2e_guard_mcp.py               # E2E URL 白名单、高危认证路由拦截、HAR 脱敏、敏感文件封锁与窄 MCP 预算测试
```

关键架构能力与开源选型：

- **自定义阶段引擎**：每个项目默认基于 4 阶段模板 `default_4`（需求对齐→方案设计→自主实现→自动验收）创建，也可自由增删改排自定义阶段，按阶段指定执行模式（`interactive_readonly` / `autonomous_write` / `gate_verify` / `git_action`）、是否允许跳过、子代理来源（系统预设或项目 `.codebuddy/agents/*.md`）与 Rules/Skills 绑定；会话创建瞬间深拷贝冻结阶段定义。
- **渐进式披露上下文编译器**：`NodeCompiler` 按 `globs` 过滤无关模块规约，支持每条绑定的 `auto` / `inline` / `index_only` 策略；超字符预算或 `alwaysApply: false` 自动降级为路径索引，Skill 附属 `references/`/`scripts/`/`assets/` 永不内联并随资产硬拷贝至只读快照目录（`0o444` + `PathGuard` 禁止写入），供模型按需 `Read`。
- **工作区并行隔离双模方案**：
  - Git 仓库：为每个并行会话自动创建独立 `git worktree`（`.autodeme/worktrees/<task_id>` + 分支 `autodeme/<task_id>`，通过 `.git/info/exclude` 避免污染仓库），人工授权提交时仅 `git add` 任务声明的目标文件，执行物理安全闸门（`git_safety.py` 敏感路径/密钥/体积扫描）、Per-Repo Merge Lock 下的 `fetch → rebase → 冲突处理 → 重跑验收 → push`，严禁 `--force`。
  - 非 Git 目录：降级为基于写路径白名单的 `PathOverlapLockManager`（目录不重叠可并发，路径重叠自动排队互斥）+ `LocalBackupManager` 写前备份、`difflib` 改动预览与一键回滚。
- **会话可靠性与修订管理**：支持启动自动对账（重启后残留运行态任务转为 `PAUSED`）、手动暂停/终止（可选保留或清理 worktree）/继续恢复、原地小修微调（`apply_patch_turn`，不退回上游并记录 `patch_count`）、回退上游重做（`rewind_to_stage`，归档 `snapshot_history` / `artifact_history`、升级修订号 `vN`、标记下游 `stale` 并支持 `keep_changes` 或 `reset_to_base` 隐藏归档 ref）。
- **开源选型**：`python-statemachine` + `aiosqlite` + `pydantic`、`python-frontmatter` + `watchfiles`、异步系统 `git` CLI、`jinja2`、`nicegui`（本地浏览器工作台，默认 `native=False`，零前端构建链）。

## CodeBuddy Python SDK 实测事实

基于 `codebuddy-agent-sdk==0.3.314` 与本机 CodeBuddy CLI `2.191.6` 的真实探针核验结果（升级 SDK 时须重新跑探针）：

- 包名：`codebuddy-agent-sdk`（PyPI）；import 名：`codebuddy_agent_sdk`；Python >= 3.10；全异步；macOS wheel 内置 `codebuddy-headless` 二进制。
- 文档：<https://www.codebuddy.cn/docs/cli/sdk-python>（API 参考）与 <https://www.codebuddy.cn/docs/cli/sdk>（隔离与权限语义）。
- 入口：
  - `query(*, prompt, options=None, transport=None) -> AsyncIterator[Message]`，在第一个 `ResultMessage` 停止，并会禁用后台任务。
  - `CodeBuddySDKClient`：多轮会话与后台任务事件，支持同一 `asyncio` 进程中并行运行多个独立实例。
- **关键实测陷阱（必守）**：
  1. **`setting_sources` 默认是 `None`**：不加载任何文件系统配置（settings、`CODEBUDDY.md`、rules、skills、agents、MCP）。由 `NodeCompiler` 显式编译冻结资产写入 `system_prompt` / `agents`。
  2. **`persist_session` 默认为 `True`**：为贯彻「一节点一 session」，编译参数时必须显式设 `persist_session=False`。
  3. **`tools` vs `allowed_tools`**：真正硬裁剪内置工具白名单的字段是 **`tools`**（配合 `disallowed_tools`）；`allowed_tools` 只是**自动放行列表**，把写工具放进 `allowed_tools` 或使用 `acceptEdits` 会跳过 `can_use_tool`。
  4. **`PreToolUse` 的 `HookMatcher` 必须传 `matcher=None`**：实测 `matcher="*"` 不会触发；`matcher=None` 可拦截全量工具调用，并在执行前通过返回 `hookSpecificOutput.permissionDecision = "deny"` 硬阻断越界写入与越界读取。
  5. **企业专有/私有化端点路由**：在 `setting_sources=None` 下，若走企业专有端点，需在 `env` 中显式注入 `CODEBUDDY_INTERNET_ENVIRONMENT` 与带 `/v2` 路径的 `CODEBUDDY_BASE_URL`（例如 `https://<enterprise>.copilot.qq.com/v2`），并指定企业策略允许的模型 ID（如 `auto` / `hy4`）。
  6. **跨会话代理协同**：SDK 原生不支持两个独立 session 点对点互聊，`AgentDefinition` 子代理仅支持父→子单向委派。后续前后端并行协同通过「多 `CodeBuddySDKClient` 实例 + 进程内自定义 MCP 工具（`@tool` + `create_sdk_mcp_server`）中介邮箱 + `git worktree`」实现。

## 工程约定

- 真实 SDK 探针只在临时目录、最小权限、单步任务上跑；不要对用户工作区执行写入型探针。
- 测试优先用 `FakeRunner` / fake 消息流与 NiceGUI 内存 `user_simulation` 覆盖状态机、闸门、权限、回执校验与 UI 渲染，避免测试依赖真实网络、凭据或端口占用。
- 不在日志、回执、测试夹具或提交里写 token。
- 新增依赖需说明理由并锁定范围；SDK 升级必须附真实探针结果。
- 工作流/资产 schema 变化属于破坏性变更：旧任务保留入队快照，运行期不得用新 schema 解释旧任务。
- 代码与文档默认使用中文，API 名称、路径与命令保留英文原文。

## 常用命令

以下命令已在当前仓库 `.venv` 实测通过：

```bash
# 安装 / 同步依赖（含开发与测试工具）
.venv/bin/python -m pip install -e ".[dev]"

# 运行全部离线测试（零警告严格模式）
.venv/bin/pytest -v -W error

# 运行单个测试文件或单个用例
.venv/bin/pytest tests/test_workflow_orchestrator.py -v
.venv/bin/pytest tests/test_ui_smoke.py -v
.venv/bin/pytest tests/test_assets_and_git.py -k test_symlink_escape -v

# 代码规范检查与格式化
.venv/bin/ruff check src tests
.venv/bin/ruff format src tests

# 启动 NiceGUI 本地浏览器工作台（真实 CodeBuddy SDK 模式）
.venv/bin/autodeme ui --host 127.0.0.1 --port 8765 --db .autodeme/ledger.sqlite3

# 启动离线演示模式（使用 FakeRunner，无需网络与凭据即可完整试玩工作台）
.venv/bin/autodeme ui --demo --port 8765

# 仅启动服务不自动弹浏览器 / 可选本地桌面窗口模式
.venv/bin/autodeme ui --no-show --port 8765
.venv/bin/autodeme ui --native --port 8765

# 使用 CLI 核验项目内链接资产的边界与 Git / 本地状态
.venv/bin/autodeme verify-assets --project /path/to/repo .codebuddy/rules/style.md

# 查看本地账本中的任务 / 会话列表
.venv/bin/autodeme tasks --db .autodeme/ledger.sqlite3

# 只读探测目标项目的 LSP 工具链与可用服务器
.venv/bin/autodeme lsp-doctor --project /path/to/repo --json
```
