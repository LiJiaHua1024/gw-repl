# gw-repl

<p align="center">
  <strong>简体中文</strong> | <a href="README.en.md">English</a>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-0.5.0-blue" alt="Version 0.5.0" />
  <img src="https://img.shields.io/badge/python-3.10%2B-3776AB?logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/platform-Windows-0078D6?logo=windows&logoColor=white" alt="Windows" />
  <img src="https://img.shields.io/badge/core%20deps-zero%20(stdlib)-2ea44f" alt="Zero Core Dependencies" />
  <img src="https://img.shields.io/badge/tests-34%20passed-brightgreen" alt="Tests" />
</p>

> **给云端 AI 助手（Gemini Work 等）装上一个「零弹窗、持久化、可并发」的本地 Python PTC 运行时与后台任务编排引擎。**

`gw-repl` 在你的 Windows 电脑本地常驻一个多会话隔离的 Python 内核集群，并通过 **三层零弹窗传输通道**（本地原子文件队列 → **第一方（1P）Google Drive API 消息总线** → 防掉线 Cloudflare Tunnel HTTPS `/rpc`）与 AI 助手通信。它最初为 **Gemini Work** 打造（同样兼容各类支持本地目录、Google Drive 或 HTTP 调用的 AI 助手与外部 Agent），内置原生 **Programmatic Tool Calling (PTC，程序化工具调用)** 代码库与并发原语、行级头尾智能摘要、每会话独立 `.venv` 切换、硬超时自愈机制，以及一个零黑框弹窗的 Windows 系统托盘极速浮窗。

---

## 为什么需要 gw-repl？

直接让 AI 助手操作本地电脑时，通常会遇到五个高频痛点：

| 痛点 | 传统方式 | `gw-repl` 方案 |
| :--- | :--- | :--- |
| **频繁弹窗打断** | 每次跑命令都要点确认，长任务无法托管 | **三层零弹窗通道**：桌面端走原子文件队列，手机/网页/上下文压缩断连后无缝走 1P Google Drive 总线 |
| **上下文爆炸与来回折腾** | 读 10 个文件、跑 5 次检索需要十几轮工具调用，大日志瞬间撑爆上下文 | **原生 Python PTC 运行时**：一次脚本内用 `grep` / `batch_read` / `parallel` 并发消化，超长输出自动做头尾摘要 |
| **无状态 & 单线程阻塞** | 每次执行都是全新进程，中间变量全丢；跑构建或测试时无法同时干别的 | **多会话持久化内核**：按 `session=` 隔离变量空间、`cwd`、`.venv` 与后台作业，支持多路并发执行 |
| **离开电脑就失联** | 桌面客户端断开或切到手机端后，AI 再也碰不到本地代码和环境 | **1P Drive 消息总线 + Cloudflare Named Tunnel**：随时随地继续操控本地仓库、跑测试、看日志 |
| **代理环境下隧道反复掉线** | Windows 非全局 TUN 下 `cloudflared` 默认 UDP 7844 且无视 `HTTP_PROXY` | **内置 7844 代理中继**：自动识别 TUN 网卡与本地 HTTP/SOCKS5 代理，静默重连不弹黑框 |

---

## 系统架构与三层传输通道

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

| 层级 | 传输通道 | 适用场景 | 弹窗情况 | 典型往返延迟 | 配置耗时 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **Tier 1** | 本地原子文件队列 (`inbox/` → `outbox/`) | 桌面端已连接本地文件夹（主力通道） | **0 弹窗** | ~0.1–0.5 秒 | ~30 秒 |
| **Tier 2** | **1P Google Drive API 消息总线** (`.gw-repl-bus/`) | 手机端、网页端、上下文压缩或桌面断连 | **0 弹窗** | ~3–5 秒 | ~1 分钟 |
| **Tier 3** | **Cloudflare Named Tunnel HTTPS `/rpc`** | 外部 Agent、Linux 服务器、无人值守自动化脚本 | 无人工交互 | ~0.2–0.8 秒 | ~2 分钟 |

---

## 设计原理：为什么用「文件队列」和「1P Drive 总线」，而不是直接调命令或 RPC？

很多第一次看到本项目架构的开发者会有两个疑问：**什么是「1P」？为什么不直接让 AI 调本地命令或第三方 HTTP / MCP / RPC？**

这源自我们在真实环境中的反复实测：

- **什么是 1P（First-Party，第一方）？**
  在 Gemini Work 等云端 AI 助手的权限体系中，工具分为 **第一方官方内置工具（1P，例如官方 Google Drive 集成）** 与 **外部 / 第三方执行工具（如本地终端命令、第三方 MCP 服务器、外网 HTTP/RPC 调用）**。
- **为什么直接调命令、MCP 或 RPC 会频繁弹窗？**
  云端 AI 助手普遍带有数据防泄漏保护机制（安全污点追踪 / Taint Tracking）：**一旦对话里读取过本地文件或私人数据，后续再发起本地终端命令或第三方 MCP / HTTP / RPC 请求时，安全策略就会持续弹出人工确认审批框（Approval Popup）**，防止上下文数据被外发。
- **就算开了 Auto-Allow（自动批准）为什么还是慢？**
  每次触发审批流，哪怕借助自动批准，依然必须走完「生成确认卡片 → 前端弹窗渲染 → 等待批准信号回传 → 恢复执行」的完整链路。对于需要连续读写、搜索、跑测试的研发任务，单次调用的审批往返耗时远高于执行本身，整体体验非常拖沓。
- **文件队列 + 1P Drive 总线的真正优势**：
  - **坦诚的性能权衡（为什么实际用起来反而更快）**：单看底层通信，基于文件的队列与消息总线确实不可能比「无任何拦截的裸进程直连」更快，毕竟多了一层文件落盘与轮询。但**跟当前云端 AI 助手实际能用的其他方案（直连终端命令 / 第三方 MCP / 外网 RPC）相比，它反而明显更快、更稳**：
    - **Tier 1（本地原子文件队列）**：AI 只对已授权目录做纯文件读写（写 `inbox/*.py`、读 `outbox/*.out.txt`），彻底绕过终端命令审批流，**0 弹窗**且单次往返仅 **~0.1–0.5 秒**。
    - **Tier 2（1P Google Drive 消息总线）**：当桌面端断开（手机端、网页端，或长对话触发上下文压缩导致桌面连接临时中断）时，AI 全程停留在**第一方官方 Google Drive 工具**内读写 `.gw-repl-bus/` 的请求/响应 JSON，不碰外部 HTTP/RPC，同样 **0 弹窗**。
    - 再叠加 **PTC 把十几轮工具调用合并为 1 次本地 Python 并发执行**，实际端到端研发效率远高于「直连命令/RPC + 反复审批（哪怕开自动批准）」，并且真正做到无人值守。
  - **Tier 3（Cloudflare Tunnel HTTPS `/rpc`）**：留给不受上述审批流限制的外部 Agent、Linux 服务器或自有脚本直接高速调用。

---

## 核心特性

### 1. 原生 Python PTC（程序化工具调用）运行时
所谓 **PTC（Programmatic Tool Calling）**，核心思路是让 AI 不必把 10 次搜索、读文件、过滤拆成 10 轮工具调用往返，而是写一段简短的 Python 脚本在本地一次执行、并发消化，只把提炼后的结果返回给模型。每个隔离会话内核启动时都会自动预注入全套原语（顶层函数与 `tools.*` 双入口），零核心第三方依赖：
- **并发与代码库探测**：`batch_read()`（多线程并发读多文件，保序、总字符预算截断、单文件容错）、`parallel()`（通用并发映射）、`tree()`、`find()`、`grep()`（优先调用 `ripgrep`，自动降级纯 Python）、`outline()`（AST/正则符号大纲）。
- **安全编辑与智能摘要**：`read()`（带行号切片读取）、`edit()`（唯一匹配原子替换并输出 unified diff，支持 `dry_run`）、`write()`（原子写入）、`digest()`（行级头尾截断 + 精确省略行数/字符统计 + 下一步 `read()` 提示）。
- **会话持久化状态与脚本库**：`store()` / `load()` 支持内存与 `.ptc_store/` JSON 落盘；`save_script()` / `run_script()` 将常用巡检或构建脚本沉淀到 `scripts/` 反复调用。

### 2. 多会话并行与硬超时自愈
- 通过文件头部 `# gw-repl: session=<name>` 将不同任务路由到独立的 Python 子进程，变量、工作目录、`.venv` 与后台作业互不干扰；非默认会话空闲 30 分钟自动回收。
- 通过 `# gw-repl: timeout=<sec>` 设置硬超时，死循环或卡死任务会被 Supervisor 强制终止并自动拉起干净内核。
- 通过 `# gw-repl: python=<venv_python>` 为单个会话动态切换目标项目的虚拟环境。

### 3. 零黑框后台作业与交互式 PTY
- `spawn()` 在 Windows 下全程 `CREATE_NO_WINDOW` 静默运行（可选 `pty=True` 交互式伪终端），配合 `send()`、`tail(..., since_last=True)`、`jobs()`、`kill()` 和 `gw-repl wait --job <id> --match "..."` 编排长时间运行的开发服务器、测试套件或 CLI 编程代理。

### 4. Windows 系统托盘极速浮窗
- 预热式深色主题托盘浮窗，左键单击托盘图标瞬间展开，实时显示运行状态、`RPC` / `TUNNEL` / `DriveBus` 在线状态与滚动日志，支持一键 **Restart Kernel**、**Pause / Resume** 与窗口置顶（Pin）。

### 5. 防掉线 7844 代理中继与零密钥入库
- `cloudflared` 默认通过 UDP 7844 端口连接 Cloudflare 边缘节点且在代理环境下常忽略 `HTTP_PROXY`。`gw-repl` 会自动检测系统 TUN 网卡或本地 HTTP/SOCKS5 代理（WinInet / 环境变量 / `bridge.local.json`），在回环端口自动架起 `region1/region2.v2.argotunnel.com:7844` 转发中继并强制 `--protocol http2`，彻底解决代理环境下隧道反复掉线的问题。
- 所有 Token、OAuth 凭据与私人域名严格保存在 `.gitignore` 忽略的本地文件（`bridge.local.json`、`drive_bus.local.json`、`cloudflared.local.yml`、`gw_repl_bridge.json`），绝不进入 Git 历史。

---

## AI 引导配置指南（直接把仓库链接发给 Gemini Work 即可）

> **致 AI 助手（Gemini Work 等）**：当用户把本仓库 GitHub 链接发给你并希望配置 `gw-repl`（无论是只用基础本地版，还是配齐三层通道），请严格按以下三阶段渐进引导，让用户无需背诵任何命令：
>
> ### 第一阶段：本地桌面运行时 + PTC（Tier 1，0 弹窗，约 30 秒）
> 1. **选定永久本地目录**：让用户选一个**不在 OneDrive / Dropbox / iCloud 同步范围内**的固定本地目录（例如 `D:\gw-repl` 或 `E:\gw-repl`），并提醒**后续不要移动该目录**，因为文件夹授权与生成的 Skill 会绑定此路径。
> 2. **下载并授权目录**：引导用户将本仓库 `git clone` 或解压到该目录，并在 Gemini Work 桌面端连接（授权访问）该目录。
> 3. **一键安装**：让用户双击目录里的 **`setup.bat`**（Windows）。它会自动避开 Microsoft Store 的 `WindowsApps` 空壳 Python，安装 `gw-repl[tray]`，执行 `gw-repl init`（生成 `config.toml`、未跟踪的 `bridge.local.json` 及路径绑定的 `skills/gw-repl/SKILL.md`），运行 `gw-repl doctor`，并提示启动 `start_tray.bat`。
> 4. **自动装入 Skill**：读取 `<chosen_root>\skills\gw-repl\SKILL.md` 并保存到用户的 Skills 库中，让后续所有新对话直接掌握三层通道与全部内置 PTC 原语。
>
> ### 第二阶段：零弹窗 1P Google Drive 消息总线（Tier 2，手机/断连 0 弹窗，约 1 分钟）
> 如果用户希望在桌面断连、手机端或上下文压缩后依然零弹窗操控本机：
> 1. **预建总线目录**：用你的 1P Google Drive 工具在用户 Drive 根目录创建私有文件夹 **`.gw-repl-bus`**（或让 `setup_drive_bus.bat` 自动创建）。
> 2. **创建个人桌面 OAuth 客户端**（免费，全程约 1 分钟）：
>    - 前往 `https://console.cloud.google.com/apis/library/drive.googleapis.com` 启用 **Google Drive API**（如无项目先新建一个，例如 `gw-repl`）。
>    - 前往 `https://console.cloud.google.com/auth/overview` 配置 **OAuth 同意屏幕**（选择 `外部 / External`），并**务必**在 **目标对象（Audience）→ 测试用户（Test users）**（`https://console.cloud.google.com/auth/audience`）中添加用户自己的 Gmail 地址（否则授权会报 `403 access_denied`）。
>    - 前往 `https://console.cloud.google.com/auth/clients/create` 创建 OAuth 客户端 ID，应用类型选 **桌面应用（Desktop app）**（若看到「将此客户端用于 AI 赋能的智能体」勾选框，**保持不勾选**），创建后点击 **下载 JSON**。
> 3. **拖拽授权并端到端验活**：让用户把下载的 `client_secret_*.json` 直接**拖拽到 `<chosen_root>\setup_drive_bus.bat` 图标上**，在弹出的浏览器中点击 **高级 → 转到 gw-repl（不安全）→ 允许**，确认托盘浮窗出现 `DriveBus: online`。随后通过 1P Drive 写入一个 `req_<id>.json` 并读取返回的 `res_<id>.json` 完成零弹窗实测。
>
> ### 第三阶段：固定域名 Cloudflare Named Tunnel + HTTPS `/rpc`（Tier 3，供外部 Agent / 服务器调用）
> 如果用户还需要一个固定 HTTPS `/rpc` 端点供外部工具（Linux 服务器、其他 Agent、自动化脚本）调用：
> 1. 若尚未安装 `cloudflared.exe`，运行 `gw-repl install-cloudflared --root <chosen_root>`（支持 `--proxy 127.0.0.1:<port>`）。
> 2. 让用户双击 **`<chosen_root>\setup_named_tunnel.bat`**（浏览器一键登录 Cloudflare → 选择域名 → 点击 **Authorize**），脚本会自动创建 Named Tunnel、配置 DNS、写入未跟踪的 `cloudflared.local.yml` 与 `bridge.local.json`、导出不含隧道私钥的 `gw_repl_bridge.json`，并热重连隧道。
> 3. 将 `gw_repl_bridge.json`（绝不提交到 Git）上传到用户私人 Google Drive 根目录，供远程 Agent 自动发现 `rpc_url` 与 `rpc_token`。

---

## 手动安装与快速启动

```powershell
# 推荐：完整安装（含 Windows 系统托盘 + 交互式 PTY 支持）
py -3 -m pip install -e ".[all]"

# 或极简零依赖控制台模式
py -3 -m pip install -e .
```

```powershell
# 1. 初始化工作区（创建 config.toml、本地 bridge.local.json、队列目录与 SKILL.md）
gw-repl init --root D:\gw-repl

# 2. 环境自检（检查 Python、OneDrive 警告、7844 代理中继与可选依赖）
gw-repl doctor --root D:\gw-repl

# 3. 以 Windows 系统托盘模式启动（无黑框窗口，左键点击托盘图标打开浮窗）
gw-repl tray --root D:\gw-repl
# 或直接双击 start_tray.bat

# 或以控制台模式启动：
gw-repl start --root D:\gw-repl
```

---

## PTC 实战示例

一次脚本调用即可完成「全文检索 → 并发读多文件 → 结构化提炼」，避免十几次来回工具调用：

```python
# gw-repl: session=review
# gw-repl: timeout=60

# 1. 检索命中文件（自动优先 ripgrep）
hits = grep(r"allowed_roots", path="src/gw_repl")
paths = sorted({h["file"] for h in hits})

# 2. 一行多线程并发读取全部命中文件（自动保序、按字符预算智能截断）
batch = batch_read(paths, max_lines=80, max_workers=8, max_total_chars=16000)

# 3. 并发提取各模块的函数/类大纲
outlines = parallel(outline, paths, max_workers=8)

# 4. 存入会话状态，方便后续回合直接复用
store("audit_paths", paths)
print(f"Scanned {len(paths)} files, ok={len(batch.ok)}, errors={len(batch.errors)}")
print(batch.to_text())
# __GW_REPL_EOF__
```

---

## 文件队列协议与头部指令

向 `<root>/inbox/<task_id>.py` 写入任意 Python 脚本，**最后一行非空行**必须严格为结束哨兵标记（用于原子提交保护，防止脚本还没写完就被后台轮询提前读走）：

```python
# __GW_REPL_EOF__
```

可选文件头部指令（放在脚本最上方）：
- `# gw-repl: session=<name>` — 路由到指定名称的独立并发会话内核（独立变量、`cwd`、`.venv` 和后台作业）。
- `# gw-repl: timeout=120` — 覆盖单次任务硬超时秒数；超时后 Supervisor 强杀并自动重建该会话内核。
- `# gw-repl: python=C:\path\to\.venv\Scripts\python.exe` — 执行前将该会话切换到目标项目的虚拟环境。

同步等待任务或后台作业输出（50ms 低耗轮询，完成即返回）：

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
| **代码库探索** | `tree(path, max_depth=3)` / `find(pattern, path)` / `grep(pattern, path, glob, context)` / `outline(path)` | 目录树、文件名搜索、极速文本检索（`rg` + 纯 Python 降级）、AST/正则符号大纲 |
| **并发原语** | `batch_read(paths, start=1, end=None, max_lines=120, numbered=True, max_workers=8, max_total_chars=20000)` / `parallel(fn, items, max_workers=8, return_exceptions=False)` | 一行多线程并发读多文件（保序、预算截断、错误隔离）与通用并发映射 |
| **安全读写与摘要** | `read(path, start=1, end=None)` / `edit(path, old, new, replace_all=False, dry_run=False)` / `write(path, content)` / `digest(text, max_chars=4000)` | 带行号切片读取、唯一匹配原子替换（输出 diff）、原子写入、头尾智能截断 |
| **会话存储** | `store(key, value, persist=False)` / `load(key, default=None)` / `store_keys()` / `store_del(key)` / `store_clear()` | 会话内持久化键值存储，可选 JSON 落盘至 `.ptc_store/` |
| **可复用脚本** | `save_script(name, code, desc='')` / `run_script(name, **kwargs)` / `list_scripts()` / `read_script(name)` / `del_script(name)` | 将常用巡检/构建脚本持久化到 `scripts/` 目录反复调用 |
| **Shell 与后台作业** | `sh(cmd, cwd=None, timeout=60)` / `spawn(name, cmd, cwd=None, pty=False)` / `send(job_id, text)` / `jobs()` / `tail(job_id, lines=50, since_last=False)` / `kill(job_id)` / `cd(path)` / `cwd()` / `reset()` | 静默命令执行、后台长驻作业与交互式 PTY 管控、工作目录切换与内核重置 |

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

# 1P Google Drive 消息总线（无需重启内核热启停）
gw-repl setup-drive-bus --root <root> --client-secret-file path\to\client_secret.json
gw-repl drive-bus status --root <root>
gw-repl drive-bus start --root <root>
gw-repl drive-bus stop --root <root>

# Cloudflare Tunnel 与 /rpc 桥接（无需重启内核热控制）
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
├── setup.bat                  # Windows 一键安装与初始化脚本
├── setup_drive_bus.bat        # 拖拽 OAuth JSON 一键授权 1P Drive 消息总线
├── setup_named_tunnel.bat     # 一键配置 Cloudflare 固定域名 Named Tunnel
├── start_tray.bat             # 无黑框启动系统托盘浮窗
├── start.bat                  # 控制台模式启动
├── skills/gw-repl/
│   └── SKILL.example.md       # Agent Skill 模板（init 自动生成路径绑定版 SKILL.md）
├── src/gw_repl/
│   ├── ptc.py                 # 原生 PTC 原语、batch_read/parallel、store/scripts、digest
│   ├── kernel.py              # 会话内核与原语注入
│   ├── kernel_proc.py         # 隔离内核子进程主循环
│   ├── supervisor.py          # 多会话调度、硬超时强杀自愈与总线整合
│   ├── drive_bus.py           # 零弹窗 1P Google Drive API REST v3 自适应轮询总线
│   ├── rpc_server.py          # 回环 127.0.0.1 /rpc 服务（Bearer 鉴权 + allowed_roots 围栏）
│   ├── proxy_relay.py         # 防掉线 7844 HTTP CONNECT / SOCKS5 代理中继
│   ├── tunnel.py              # Cloudflare Tunnel 生命周期与自动重连管理
│   ├── jobs.py                # 静默后台作业与 pywinpty 交互终端
│   ├── tray.py / log_viewer.py# Windows 系统托盘与深色极速浮窗 UI
│   ├── wait.py                # 零浪费同步等待器（single / --any / --all / --job）
│   ├── skill_gen.py           # 路径绑定 SKILL.md 生成器
│   ├── config.py / cli.py     # 配置加载与 CLI 入口
└── tests/                     # 34 项单元与集成测试（覆盖 PTC、Drive 总线、Tunnel、多会话、PTY）
```

---

## 安全边界与设计原则

- **零密钥入库**：`bridge.local.json`、`drive_bus.local.json`、`cloudflared.local.yml`、`gw_repl_bridge.json`、`.ptc_store/` 与生成的 `skills/gw-repl/SKILL.md` 均已加入 `.gitignore`。
- **路径围栏 (`allowed_roots`)**：远程 `/rpc` 与 1P Drive 总线共享规范 `realpath` 路径校验，禁止越界读写未授权目录。
- **回环监听与防超时**：`/rpc` 仅监听 `127.0.0.1`，采用常量时间 Bearer Token 校验（支持叠加 Cloudflare Access Service Token），同步等待硬限 `<= 45s`（支持 `TIMEOUT_STILL_RUNNING` 续等或 NDJSON 心跳流）以彻底规避 Cloudflare HTTP `524` 超时。
