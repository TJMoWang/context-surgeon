# Context Surgeon（上下文手术台）

[English](README.en.md)

**在本机原地截断 Orca 和独立版 Antigravity 会话，保留会话 ID 与选定位置之前的记录。**

核心逻辑只用标准库。本地服务仅监听 `127.0.0.1`，不上传会话数据。

> [!WARNING]
> **Windows 预览版。** 写入前请保存工作、完全退出相关应用，并独立备份完整数据目录。恢复快照会覆盖其中的共享数据库，可能回退其他会话的新内容。**恢复前不会自动另存当前状态。** 建议先运行[离线测试](#离线测试)。

## 核心能力

- **真·原地截断（双端支持）**
  - **独立版 Antigravity**：同步截断会话 `.db`（`steps`、`gen_metadata`、`executor_metadata`）、`conversation_summaries.db`（`raw_summary` 与 FTS5 `conversations_fts`）、`agyhub_summaries_proto.pb`、`chapter_titles/<id>.pb`、`transcript*.jsonl`、`logs/chunks/` 100KB 分片与孤儿 `steps/` 目录。
  - **Orca 桌面端**：同步截断 Antigravity 底层会话与 Orca `agent-session-domain.db`（`journal_items`、`journal_events`、`journal_chat_state` 及关联索引表），保留原会话 ID 和截断点之前的记录。
- **防僵尸复活与历史倒灌防误删锁**
  - 每次截断均同步重建 `logs/chunks/transcript*/` 100KB 分片，避免重启时旧分片把已删消息重新拼回引发“起死回生”。
  - 自动体检重号僵尸记录、底库不存在的残留步、缺失对话步及分片字节不一致；对 Orca 聊天流中的 `continued-outside` 导入项增加严格双锁——仅当**属于当前底层会话**且**位于队尾**时才亮红灯并允许自动清理，历史中段旧痕迹绝不误删。
- **关键词高亮摘录**
  - 自动标记疑似拒答/风控命中轮次（如 `safety filter`、`policy`、常见拒答句式），直接在卡片内拎出命中段落摘录并高亮标出关键词（回复与思维链均支持），供人工核对。
- **时光机快照与脱离执行器**
  - 通过界面执行截断或清理时，写入前自动保存快照（默认位于 `~/.context-surgeon/snapshots/`）。
  - `detached_runner.py` 可等待手动退出或自动关停目标应用，完成操作后可选重启。自动关停超时会强制结束残留进程。
- **可选中译思考摘要读取**
  - 严格只读：自动提取会话内 `step_type=101` 的 Hook 中译思考块，或只读匹配本地 `*cot-zh-fast*/storage.json` 缓存（未安装时静默跳过，零报错）。
- **独立桌面窗口 + Orca 侧边栏插件**
  - 自带无黑框桌面启动器（优先使用本机 Chrome/Edge `--app=` 独立窗口外壳，专属多尺寸图标）与「↻ 刷新」前端版本自动检测（`ui_version`）。
  - 附带 `orca-plugin/` 原生侧边栏插件，选中回合即可预览并拉起脱离手术。

## 快速上手

### 环境要求

- **Python 3.10+**（标准库即可，无需 `pip install`）
- **Node.js 22+ 和 Orca 1.4.248+**（仅使用可选的 Orca 侧边栏插件时需要）
- **平台说明**：本预览面向 **Windows 10/11**。macOS / Linux 仅预留路径探测，未实现占用进程检测，请勿在这些平台执行写入。

### 1. 启动独立桌面窗口（推荐）

Windows 下直接双击仓库根目录的 `launch-windows.cmd`，或在终端运行：

```powershell
python app_launcher.py
```

如需在桌面生成带专属图标的快捷方式（并顺手为 Orca 插件登记本仓库路径）：

```powershell
powershell -ExecutionPolicy Bypass -File .\create-desktop-shortcut.ps1
```

### 2. 命令行直接启动本地 Web 服务

```powershell
python server.py
```

默认监听 `http://127.0.0.1:18765/`（若端口被占用则自动在 `18765..18785` 中选取）。本地健康探测默认绕过系统代理。关闭窗口后服务仍可能在后台运行。如需控制退出，请先用 `python server.py` 在前台启动，结束时按 `Ctrl+C`。

### 3. 安装可选 Orca 侧边栏插件

先运行一次 `app_launcher.py`、`server.py` 或 `create-desktop-shortcut.ps1`（会在 `~/.context-surgeon/runtime.json` 自动登记引擎目录与 Python 路径），然后执行：

```powershell
orca plugin validate .\orca-plugin --json
orca plugin install .\orca-plugin --json
```

第一次安装会返回 `approval_required` 与绑定的审批指纹，核对权限后按提示加上 `--approve <fingerprint>` 即可。

## 自动探测与环境变量覆盖

运行时通过环境变量、`PATH`、Windows 注册表或平台默认目录探测路径，无需配置个人目录。如需自定义，可设置以下环境变量：

| 环境变量 | 作用 | 默认自动探测 |
| --- | --- | --- |
| `CONTEXT_SURGEON_PYTHON` | 指定真实 Python 3 可执行文件 | 跳过商店占位符后的 `sys.executable` / `PATH` / 常见安装目录 |
| `CONTEXT_SURGEON_ROOT` | 供 Orca 插件定位主程序目录 | 相邻目录或 `~/.context-surgeon/runtime.json` |
| `CONTEXT_SURGEON_DATA_DIR` | 快照、任务日志与独立窗口配置目录 | `~/.context-surgeon`（若上级存在 `backups/context-surgeon` 则自动兼容沿用） |
| `ORCA_USER_DATA_PATH` | Orca 用户数据目录 | Windows `%APPDATA%\orca` / macOS `~/Library/Application Support/orca` / Linux `~/.config/orca` |
| `ORCA_CLI_COMMAND` | Orca CLI 可执行文件 | `PATH` 中的 `orca` |
| `CONTEXT_SURGEON_ORCA_EXE` | Orca 桌面主程序路径 | 由 CLI 路径推导 / 注册表 / 常见安装目录 |
| `ANTIGRAVITY_DATA_DIR` | 独立版 Antigravity 数据目录 | `~/.gemini/antigravity` |
| `CONTEXT_SURGEON_ANTIGRAVITY_EXE` | Antigravity 主程序路径 | 注册表 / 常见安装目录 / `PATH` |

## 离线测试

测试套件完全使用内存/临时目录中生成的合成数据，**不读取、不修改任何真实会话文件**：

```powershell
python tests/test_synthetic_e2e.py
```

覆盖范围：独立版 Antigravity 全链路截断与逐字节回滚、Orca 双库同步截断与回滚、队尾僵尸分片体检与清洗、历史中段 `continued-outside` 防误删锁、自动探测自检、Web API 与高亮/中译字段冒烟验证。

## 安全提醒

- 多文件写入可能部分完成。操作中断时请先检查数据和备份，勿直接重试。
- 只恢复本机可信快照。恢复会按清单里的原路径写入，写入前核对已登记文件的大小与 SHA-256，写入后对恢复的 SQLite 数据库执行 `PRAGMA quick_check`。校验无法证明快照来源可信。
- 本仓库 `.gitignore` 已默认屏蔽 `*.db`、`*.jsonl`、`*.pb`、`*.log`、`backups/` 等文件，请勿将真实会话记录提交至公共仓库。

## 致谢

本项目为独立从零实现，未直接复用外部项目代码；在前期分析 Antigravity 底层存储盲区与截断思路时，受到了社区项目 [ilyassbourass/antigravity-rewind](https://github.com/ilyassbourass/antigravity-rewind) 的启发。

## 许可证

原创代码采用 [MIT License](LICENSE)。
