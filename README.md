# gw-repl

<p align="center">
  <strong>简体中文</strong> | <a href="README.en.md">English</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-0.5.0-blue" alt="Version 0.5.0" />
  <img src="https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/platform-Windows-0078D6?logo=windows&logoColor=white" alt="Windows" />
  <img src="https://img.shields.io/badge/core%20deps-zero%20(stdlib)-2ea44f" alt="Zero Core Dependencies" />
  <img src="https://img.shields.io/badge/tests-36%20passed-brightgreen" alt="Tests" />
</p>

本地常驻的多会话 Python PTC（Programmatic Tool Calling）运行时与后台任务编排工具，最初面向 **Gemini Work** 设计，也兼容其他支持本地目录、Google Drive 或 HTTP 的 AI 助手与外部 Agent。

`gw-repl` 在 Windows 本地维护多路隔离的 Python 内核进程，提供三层无弹窗传输通道（本地原子文件队列 → 第一方（1P）Google Drive API 消息总线 → Cloudflare Tunnel HTTPS `/rpc`）。其内置代码库与并发原语参考了 MiniMax 的 PTC 运行时设计，支持行级头尾摘要、每会话独立 `.venv` 切换、硬超时强杀重建，以及常驻 Windows 系统托盘的日志与状态浮窗。

---

## 问题背景与方案对比

| 场景 | 常规本地/远程调用 | `gw-repl` |
| :--- | :--- | :--- |
| **命令与外部调用审批** | 读过文件后调用终端或外部 RPC/MCP 会反复触发确认弹窗 | Tier 1 走本地文件队列、Tier 2 走第一方 Google Drive 总线，全程无弹窗 |
| **多步工具往返与大输出** | 多次读文件与检索需要多轮工具调用，大日志容易占满上下文 | 内置 PTC 原语，单次脚本内用 `grep` / `batch_read` / `parallel` 完成并发读取与过滤，超长输出自动做头尾摘要 |
| **状态持久化与并发** | 每次命令都是独立冷启动进程，中间变量无法保留 | 按 `session=` 隔离常驻子进程，独立维护变量、`cwd`、`.venv` 与后台作业 |
| **离开桌面后的远程访问** | 桌面端断开、切到手机端或上下文压缩后失去本地环境连接 | 通过 1P Google Drive 总线或 Cloudflare Named Tunnel 继续执行本地任务 |
| **代理环境下的隧道稳定性** | Windows 非全局 TUN 下 `cloudflared` 默认 UDP 7844 且忽略 `HTTP_PROXY` | 内置 7844 代理中继，自动识别 TUN 网卡与本地 HTTP/SOCKS5 代理并静默重连 |

---

## 架构与三层传输通道

```mermaid
flowchart LR
    AI["云端 AI 助手 / 外部 Agent"]
    T1["Tier 1: 本地原子文件队列<br/>inbox/*.py -> outbox/*.out.txt"]
    T2["Tier 2: 1P Google Drive 消息总线<br/>.gw-repl-bus/req_*.json -> res_*.json"]
    T3["Tier 3: Cloudflare Tunnel HTTPS /rpc<br/>内置 7844 代理中继 + Bearer 鉴权"]
    SUP["gw-repl Supervisor + Windows 托盘浮窗<br/>allowed_roots 路径围栏 / 多会话调度"]
    K1["Session: default<br/>独立进程 + PTC 原语"]
    K2["Session: build / test<br/>独立 .venv + 后台作业"]
    K3["Session: agent_a / b<br/>并发隔离执行"]

    AI --> T1
    AI --> T2
    AI --> T3
    T1 --> SUP
    T2 --> SUP
    T3 --> SUP
    SUP --> K1
    SUP --> K2
    SUP --> K3
```

| 层级 | 传输通道 | 适用场景 | 弹窗 | 典型往返延迟 | 配置耗时 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Tier 1** | 本地原子文件队列 (`inbox/` → `outbox/`) | 桌面端已连接本地文件夹（主力通道） | 0 | ~0.1–0.5 秒 | ~30 秒 |
| **Tier 2** | **1P Google Drive API 消息总线** (`.gw-repl-bus/`) | 手机端、网页端、上下文压缩或桌面断连 | 0 | ~3–5 秒 | ~1 分钟 |
| **Tier 3** | **Cloudflare Named Tunnel HTTPS `/rpc`** | 外部 Agent、Linux 服务器、自动化脚本 | 无 | ~0.2–0.8 秒 | ~2 分钟 |

---

## 设计取舍：为什么采用文件队列与 1P Drive 总线

在 Gemini Work 等云端 AI 助手的权限模型中，工具分为 **第一方内置工具（1P，First-Party，例如官方 Google Drive 集成）** 与 **外部执行工具（本地终端命令、第三方 MCP 服务器、外网 HTTP/RPC 请求）**。

实测中，只要会话读取过本地文件或私人数据，安全策略的污点追踪（Taint Tracking）就会在后续调用终端命令、第三方 MCP 或外网 HTTP/RPC 时反复弹出确认审批框。即便开启 Auto-Allow（自动批准），每次调用仍需走完「生成确认卡片 → 前端弹窗渲染 → 等待批准回传 → 恢复执行」的流程，在连续多步任务里耗时明显。

- **传输开销与实际耗时**：单看底层传输，基于文件落盘和轮询的队列确实比无拦截的裸进程直连慢。但与当前云端 AI 助手中可用的其他方案（直连终端命令 / 第三方 MCP / 外网 RPC）相比，绕过审批弹窗往返后，再配合 PTC 将多步操作合并为单次脚本执行，实际端到端耗时更短，且支持无人值守运行。
- **三层通道分工**：
  - **Tier 1（本地原子文件队列）**：仅在已授权目录内读写 `inbox/*.py` 与 `outbox/*.out.txt`，不经过终端审批流，0 弹窗，单次往返 ~0.1–0.5 秒。
  - **Tier 2（1P Google Drive 消息总线）**：桌面连接不可用（手机端、网页端或长对话上下文压缩）时，全程使用第一方 Google Drive 工具读写 `.gw-repl-bus/` 中的请求与响应 JSON，不触发外部调用审批，0 弹窗。
  - **Tier 3（Cloudflare Tunnel HTTPS `/rpc`）**：供不受交互式审批流限制的外部 Agent、Linux 服务器或脚本直接调用。
- **Google Drive 同名文件/目录去重**：Google Drive 以 `file_id` 为唯一键，允许同目录存在多个同名文件或同名文件夹。`gw-repl` 通过四层机制避免读写错位：（1）启动时检测同名 `.gw-repl-bus` 目录，迁移残留请求到主目录并将多余副本移入回收站；（2）`heartbeat.json` 与 `res_<id>.json` 写入前按名称查重，复用已有 `file_id` 原地 `PATCH` 覆盖并清理多余同名副本；（3）响应 JSON 内嵌 `request_file_id` 与请求 `file_id` 一一对应，且单次请求使用唯一时间戳文件名；（4）后台定期清理超过 24 小时的历史 `res_*.json`。

---

## 核心特性

### 1. 原生 Python PTC 运行时（参考 MiniMax PTC 设计）
参考 MiniMax 公布的 PTC 运行时设计，每个隔离会话内核启动时预注入结构化原语（顶层函数与 `tools.*` 双入口），核心零第三方依赖：
- **并发与代码库检索**：`batch_read()`（多线程并发读多文件，保序、按总字符预算截断、单文件错误隔离）、`parallel()`（通用并发映射）、`tree()`、`find()`、`grep()`（优先调用 `ripgrep`，缺失时降级纯 Python）、`outline()`（AST/正则符号大纲）。
- **文件编辑与输出摘要**：`read()`（带行号切片读取）、`edit()`（唯一匹配原子替换并输出 unified diff，支持 `dry_run`）、`write()`（原子写入）、`digest()`（行级头尾截断，附带精确省略行数/字符统计与 `read(...)` 提示）。
- **会话状态与脚本库**：`store()` / `load()` 支持内存存储与 `.ptc_store/` JSON 落盘；`save_script()` / `run_script()` 将常用脚本保存在 `scripts/` 复用。

### 2. 多会话并行与硬超时恢复
- 通过文件头部 `# gw-repl: session=<name>` 将任务路由到独立 Python 子进程，隔离变量、`cwd`、`.venv` 与后台作业；非默认会话空闲 30 分钟自动回收。
- 通过 `# gw-repl: timeout=<sec>` 设置单次任务硬超时，超时后 Supervisor 强杀并自动重建该会话内核。
- 通过 `# gw-repl: python=<venv_python>` 为单个会话动态切换目标项目的虚拟环境。

### 3. 无窗口后台作业与交互式 PTY
- `spawn()` 在 Windows 下以 `CREATE_NO_WINDOW` 静默运行（可选 `pty=True` 交互式伪终端），配合 `send()`、`tail(..., since_last=True)`、`jobs()`、`kill()` 和 `gw-repl wait --job <id> --match "..."` 管理开发服务器、测试套件或 CLI 工具。

### 4. Windows 系统托盘浮窗
- 预热式深色托盘浮窗，左键单击托盘图标展开，实时显示运行状态、`RPC` / `TUNNEL` / `DriveBus` 状态与滚动日志，支持 **Restart Kernel**、**Pause / Resume** 与窗口置顶（Pin），不弹出控制台窗口。

### 5. 7844 代理中继与本地密钥隔离
- `cloudflared` 默认经由 UDP 7844 端口连接 Cloudflare 边缘节点，且在代理环境下常忽略 `HTTP_PROXY`。`gw-repl` 会自动检测系统 TUN 网卡或本地 HTTP/SOCKS5 代理（WinInet / 环境变量 / `bridge.local.json`），在回环端口建立 `region1/region2.v2.argotunnel.com:7844` 转发中继并强制 `--protocol http2`，配合指数退避重连。
- 所有 Token、OAuth 凭据与私人域名保存在 `.gitignore` 忽略的本地文件（`bridge.local.json`、`drive_bus.local.json`、`cloudflared.local.yml`、`gw_repl_bridge.json`），不进入 Git 仓库。

---

## AI 引导配置指南（将仓库链接发给 Gemini Work）

> **给 AI 助手的配置流程**：当用户分享本仓库链接并希望配置 `gw-repl`（仅配置 Tier 1，或配齐 Tier 1 + Tier 2 + Tier 3）时，按以下三阶段逐步引导：
>
> ### 第一阶段：本地桌面运行时 + PTC（Tier 1，0 弹窗，约 30 秒）
> 1. **选定永久本地目录**：让用户选一个**不在 OneDrive / Dropbox / iCloud 同步范围内**的固定本地目录（例如 `D:\gw-repl` 或 `E:\gw-repl`），并提醒后续不要移动该目录（文件夹权限与生成的 Skill 绑定此路径）。
> 2. **下载并授权目录**：引导用户将仓库 `git clone` 或解压到该目录，并在 Gemini Work 桌面端连接该目录。
> 3. **运行安装脚本**：让用户双击目录里的 **`setup.bat`**（Windows）。脚本会自动跳过 Microsoft Store 的 `WindowsApps` 空壳 Python，安装 `gw-repl[tray]`，执行 `gw-repl init`（生成 `config.toml`、`bridge.local.json` 及路径绑定的 `skills/gw-repl/SKILL.md`），运行 `gw-repl doctor`，并提示启动 `start_tray.bat`。
> 4. **导入 Skill**：读取 `<chosen_root>\skills\gw-repl\SKILL.md` 并保存到用户的 Skills 库中。
>
> ### 第二阶段：1P Google Drive 消息总线（Tier 2，0 弹窗，约 1 分钟）
> 适用于希望在桌面断连、手机端或上下文压缩后继续操控本机的场景：
> 1. **创建总线目录**：用 1P Google Drive 工具在用户 Drive 根目录创建私有文件夹 **`.gw-repl-bus`**（或由 `setup_drive_bus.bat` 自动创建）。
> 2. **创建个人桌面 OAuth 客户端**（免费，约 1 分钟）：
>    - 前往 `https://console.cloud.google.com/apis/library/drive.googleapis.com` 启用 **Google Drive API**（无项目时新建一个，如 `gw-repl`）。
>    - 前往 `https://console.cloud.google.com/auth/overview` 配置 **OAuth 同意屏幕**（选择 `外部 / External`），并在 **目标对象（Audience）→ 测试用户（Test users）**（`https://console.cloud.google.com/auth/audience`）中添加用户自己的 Gmail 地址（未添加会返回 `403 access_denied`）。
>    - 前往 `https://console.cloud.google.com/auth/clients/create` 创建 OAuth 客户端 ID，应用类型选 **桌面应用（Desktop app）**（若出现「将此客户端用于 AI 赋能的智能体」勾选框，**不要勾选**），创建后点击 **下载 JSON**。
> 3. **拖拽授权并验证**：让用户把下载的 `client_secret_*.json` 直接**拖拽到 `<chosen_root>\setup_drive_bus.bat` 上**，在浏览器中点击 **高级 → 转到 gw-repl（不安全）→ 允许**，确认托盘浮窗显示 `DriveBus: online`。随后通过 1P Drive 写入 `req_<id>.json` 并读取 `res_<id>.json` 验证链路。
>
> ### 第三阶段：固定域名 Cloudflare Named Tunnel + HTTPS `/rpc`（Tier 3，外部 Agent / 服务器）
> 适用于需要固定 HTTPS `/rpc` 端点供外部工具调用的场景：
> 1. 如未安装 `cloudflared.exe`，执行 `gw-repl install-cloudflared --root <chosen_root>`（支持 `--proxy 127.0.0.1:<port>`）。
> 2. 让用户双击 **`<chosen_root>\setup_named_tunnel.bat`**（浏览器登录 Cloudflare → 选择域名 → 点击 **Authorize**）。脚本会自动创建 Named Tunnel、配置 DNS、写入 `cloudflared.local.yml` 与 `bridge.local.json`、导出不含隧道私钥的 `gw_repl_bridge.json`，并热重连隧道。
> 3. 将 `gw_repl_bridge.json`（不提交至 Git）上传到用户私人 Google Drive 根目录，供远程 Agent 发现 `rpc_url` 与 `rpc_token`。

---

## 手动安装与启动

```powershell
# 完整安装（含 Windows 系统托盘 + 交互式 PTY 支持）
py -3 -m pip install -e ".[all]"

# 或零依赖控制台模式
py -3 -m pip install -e .
```

```powershell
# 1. 初始化工作区（创建 config.toml、本地 bridge.local.json、队列目录与 SKILL.md）
gw-repl init --root D:\gw-repl

# 2. 环境检查（Python、OneDrive 警告、7844 代理中继与可选依赖）
gw-repl doctor --root D:\gw-repl

# 3. 启动 Windows 系统托盘（无控制台窗口，左键点击托盘图标打开浮窗）
gw-repl tray --root D:\gw-repl
# 或直接双击 start_tray.bat

# 或以控制台模式启动：
gw-repl start --root D:\gw-repl
```

---

## PTC 使用示例

```python
# gw-repl: session=review
# gw-repl: timeout=60

# 1. 检索命中文件（优先 ripgrep）
hits = grep(r"allowed_roots", path="src/gw_repl")
paths = sorted({h["file"] for h in hits})

# 2. 并发读取全部命中文件（保序、按字符预算截断）
batch = batch_read(paths, max_lines=80, max_workers=8, max_total_chars=16000)

# 3. 并发提取各模块符号大纲
outlines = parallel(outline, paths, max_workers=8)

# 4. 存入会话状态供后续轮次复用
store("audit_paths", paths)
print(f"Scanned {len(paths)} files, ok={len(batch.ok)}, errors={len(batch.errors)}")
print(batch.to_text())
# __GW_REPL_EOF__
```

---

## 文件队列协议与头部指令

向 `<root>/inbox/<task_id>.py` 写入 Python 脚本，**最后一行非空行**须为结束哨兵标记（防止文件未写完就被轮询读取）：

```python
# __GW_REPL_EOF__
```

可选文件头部指令：
- `# gw-repl: session=<name>` — 路由到独立并发会话内核（独立变量、`cwd`、`.venv` 和后台作业）。
- `# gw-repl: timeout=120` — 覆盖单次任务硬超时秒数；超时后 Supervisor 强杀并重建该会话内核。
- `# gw-repl: python=C:\path	o\.venv\Scripts\python.exe` — 执行前将该会话切换到目标项目的虚拟环境。

同步等待任务或后台作业输出（50ms 轮询，完成即返回）：

```powershell
gw-repl wait <task_id> --root <root> --timeout 60
gw-repl wait --any <id1> <id2> --root <root> --timeout 60
gw-repl wait --all <id1> <id2> --root <root> --timeout 120
gw-repl wait --job <job_id> --match "READY|PASSED|FAILED" --root <root> --timeout 30
gw-repl wait --job <job_id> --until-output --root <root> --timeout 30
```

---

## 内置 PTC & REPL 原语速查（顶层 & `tools.*`）

| 分类 | 内置原语 | 说明 |
| :--- | :--- | :--- |
| **代码库探索** | `tree(path, max_depth=3)` / `find(pattern, path)` / `grep(pattern, path, glob, context)` / `outline(path)` | 目录树、文件名匹配、全文检索（`rg` + 纯 Python 降级）、AST/正则符号大纲 |
| **并发原语** | `batch_read(paths, start=1, end=None, max_lines=120, numbered=True, max_workers=8, max_total_chars=20000)` / `parallel(fn, items, max_workers=8, return_exceptions=False)` | 多线程并发读多文件（保序、预算截断、错误隔离）与通用并发映射 |
| **文件编辑与摘要** | `read(path, start=1, end=None)` / `edit(path, old, new, replace_all=False, dry_run=False)` / `write(path, content)` / `digest(text, max_chars=4000)` | 带行号切片读取、唯一匹配原子替换（输出 diff）、原子写入、行级头尾截断 |
| **会话存储** | `store(key, value, persist=False)` / `load(key, default=None)` / `store_keys()` / `store_del(key)` / `store_clear()` | 会话内持久化键值存储，可选 JSON 落盘至 `.ptc_store/` |
| **可复用脚本** | `save_script(name, code, desc='')` / `run_script(name, **kwargs)` / `list_scripts()` / `read_script(name)` / `del_script(name)` | 将常用脚本保存至 `scripts/` 目录复用 |
| **Shell 与后台作业** | `sh(cmd, cwd=None, timeout=60)` / `spawn(name, cmd, cwd=None, pty=False)` / `send(job_id, text)` / `jobs()` / `tail(job_id, lines=50, since_last=False)` / `kill(job_id)` / `cd(path)` / `cwd()` / `reset()` | 静默命令执行、后台作业与交互式 PTY 控制、工作目录切换与内核重置 |

---

## 常用控制命令

```powershell
# 运行状态与日志
gw-repl status --root <root>
gw-repl logs --root <root>
gw-repl doctor --root <root>

# 生命周期控制
gw-repl pause --root <root>
gw-repl resume --root <root>
gw-repl restart-kernel --root <root>
gw-repl stop --root <root>

# 1P Google Drive 消息总线（热启停，不重启内核）
gw-repl setup-drive-bus --root <root> --client-secret-file path	o\client_secret.json
gw-repl drive-bus status --root <root>
gw-repl drive-bus start --root <root>
gw-repl drive-bus stop --root <root>

# Cloudflare Tunnel 与 /rpc 桥接（热控制，不重启内核）
gw-repl install-cloudflared --root <root> --proxy 127.0.0.1:7890
gw-repl tunnel status --root <root>
gw-repl tunnel start --root <root>
gw-repl tunnel reconnect --root <root>
gw-repl tunnel stop --root <root>
gw-repl export-bridge --root <root>
```

---

## 项目结构

```text
gw-repl/
├── setup.bat                  # Windows 安装与初始化脚本
├── setup_drive_bus.bat        # 拖拽 OAuth JSON 授权 1P Drive 消息总线
├── setup_named_tunnel.bat     # 配置 Cloudflare 固定域名 Named Tunnel
├── start_tray.bat             # 无窗口启动系统托盘浮窗
├── start.bat                  # 控制台模式启动
├── skills/gw-repl/
│   └── SKILL.example.md       # Agent Skill 模板（init 生成路径绑定版 SKILL.md）
├── src/gw_repl/
│   ├── ptc.py                 # PTC 原语（参考 MiniMax PTC 设计）、batch_read/parallel、store/scripts、digest
│   ├── kernel.py              # 会话内核与原语注入
│   ├── kernel_proc.py         # 隔离内核子进程主循环
│   ├── supervisor.py          # 多会话调度、硬超时重建与总线整合
│   ├── drive_bus.py           # 1P Google Drive API REST v3 自适应轮询总线
│   ├── rpc_server.py          # 回环 127.0.0.1 /rpc 服务（Bearer 鉴权 + allowed_roots 围栏）
│   ├── proxy_relay.py         # 7844 HTTP CONNECT / SOCKS5 代理中继
│   ├── tunnel.py              # Cloudflare Tunnel 生命周期与自动重连管理
│   ├── jobs.py                # 静默后台作业与 pywinpty 交互终端
│   ├── tray.py / log_viewer.py# Windows 系统托盘与日志浮窗 UI
│   ├── wait.py                # 同步等待器（single / --any / --all / --job）
│   ├── skill_gen.py           # 路径绑定 SKILL.md 生成器
│   ├── config.py / cli.py     # 配置加载与 CLI 入口
└── tests/                     # 36 项单元与集成测试（PTC、Drive 总线、Tunnel、多会话、PTY）
```

---

## 安全边界

- **密钥隔离**：`bridge.local.json`、`drive_bus.local.json`、`cloudflared.local.yml`、`gw_repl_bridge.json`、`.ptc_store/` 与生成的 `skills/gw-repl/SKILL.md` 均已加入 `.gitignore`。
- **路径围栏 (`allowed_roots`)**：远程 `/rpc` 与 1P Drive 总线共享规范 `realpath` 校验，限制任务在已授权目录内执行。
- **回环监听与防超时**：`/rpc` 仅监听 `127.0.0.1`，使用常量时间 Bearer Token 校验（可选叠加 Cloudflare Access Service Token），同步等待上限 `<= 45s`（支持 `TIMEOUT_STILL_RUNNING` 续等或 NDJSON 心跳流）以规避 Cloudflare HTTP `524` 超时。
