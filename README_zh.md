# autodeme

[English](./README.md) | 简体中文

`autodeme`（源自 *auto code for me*）是建立在 [CodeBuddy Python SDK](https://www.codebuddy.cn/docs/cli/sdk-python)（`codebuddy-agent-sdk`）之上的**确定性可控开发工作流编排器**。

它不是命令行包装器，而是通过**应用侧编排**实现可复现的研发流程：一节点一隔离会话、渐进式披露冻结上下文、运行时工具与路径硬边界拦截、可判定退出闸门、结构化回执，以及开箱即用的本地 NiceGUI 工作台。

## 核心特性

- **一节点一 Session**：每个工作流阶段启动独立 SDK 会话（`persist_session=False`、`setting_sources=None`），跨节点仅传递结构化回执与持久化产物路径，彻底隔绝上下文污染。
- **可自定义多阶段流水线**：内置默认 4 阶段模板（需求对齐 → 方案设计 → 自主实现 → 自动验收）与 7 个预设子代理。顶部阶段标签支持点击切换回看对应阶段的对话流与冻结产物，并可就近「回退至此阶段重做」。
- **运行时硬边界**：通过 `tools` 白名单、`PreToolUse` hook（`HookMatcher(matcher=None)`）、路径越界拦截、只读快照目录保护与敏感信息自动脱敏保障执行安全。
- **双模工作区隔离**：
  - **Git 仓库**：并行会话独立 `git worktree`、仅暂存任务声明文件、双栏多文件 Diff 审阅弹窗、结构化 Commit Message 表单（`type` / `scope` / `ticket` / `subject` / `body`，自动预填摘要并在文件较多时按目录聚合），须人工显式授权方可提交/推送。
  - **非 Git 目录**：基于写路径白名单的分片锁 + 写前本地备份与一键回滚。
- **跨仓只读参考与 LSP**：支持挂载多个只读参考仓库与独立只读 LSP（`jdtls`、`vtsls`），支持将阶段产物沉淀为本地参考知识卡片。
- **7 天诊断日志与跨平台桌面支持**：
  - 默认 `INFO`、可热切换 `DEBUG`，按天轮转保留最近 7 天（自动脱敏 + `crash.log` 崩溃捕获），支持一键导出诊断 `.zip` 包与打开日志目录。
  - Windows 安装包支持 **Windows 本机原生 / WSL2 后端**自由切换（含 WSL 环境自检与在线/离线一键初始化）；Linux 提供原生 `.deb` 安装包。

## 快速开始

### 环境要求
- Python `>= 3.10`
- Git（推荐使用，以启用 `worktree` 并行隔离）
- 可用的 CodeBuddy 账号或企业级 SDK 端点

### 本地安装与启动

```bash
python -m venv .venv
.venv/bin/python -m pip install -e ".[dev]"

# 启动离线演示模式（使用 FakeRunner，无需网络与凭据）
.venv/bin/autodeme ui --demo --port 8765

# 启动真实工作台（默认严格仅本机回环 127.0.0.1 可访问）
.venv/bin/autodeme ui --host 127.0.0.1 --port 8765 --no-show
```

### 常用命令

```bash
# 运行全部离线测试（零警告严格模式）
.venv/bin/pytest -q -W error

# 代码规范检查
.venv/bin/ruff check src tests

# 核验项目内资产边界与只读 LSP 工具链
.venv/bin/autodeme verify-assets --project /path/to/repo .codebuddy/rules/style.md
.venv/bin/autodeme lsp-doctor --project /path/to/repo --json
```

## 打包分发与 Release

推送 `v*` 标签后，[`.github/workflows/desktop-build.yml`](./.github/workflows/desktop-build.yml) 会自动构建并永久发布以下带版本号的安装包到 GitHub Release：

- **Windows 桌面端**：`autodeme-<version>-Setup-x64.exe`（免管理员安装，支持本机原生或一键切换 WSL2 后端）
- **Linux 桌面端（Debian/Ubuntu）**：`autodeme_<version>_amd64.deb`
- **WSL2 离线运行时包（内网可选）**：`autodeme-wsl-bundle-<version>-linux-x64.tar.gz`

### 大陆网络加速下载（GH-Proxy）

若直连 GitHub Release 下载较慢，可在任意下载链接前拼接可用的 GH-Proxy 加速前缀：

```text
https://<gh-proxy-域名>/https://github.com/<owner>/<repo>/releases/download/<tag>/<文件名>
```

### 用户数据存储位置（升级/卸载不丢失）

- Windows：`%LOCALAPPDATA%\autodeme`
- macOS：`~/Library/Application Support/autodeme`
- Linux / WSL2：`${XDG_DATA_HOME:-~/.local/share}/autodeme`

## 安全原则

- 本地工作台默认仅监听 `127.0.0.1`，桌面客户端禁止开启局域网可见。
- API Key、Token、密码与凭证库（`vault.enc`）严禁写入日志或打入诊断包。
- 绝不自动 `commit` / `push` / `merge`，所有提交操作均需人工显式确认。
