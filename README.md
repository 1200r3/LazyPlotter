# 🐱 LazyPlotter — 一次标定、随意固定、像 PPT 一样自由排版的 AI 视觉写字机平台

> **Calibrate Once. Clamp Anywhere. Layout Freely.**  
> 一个面向 AI Agent 用户的通用视觉写字/绘图机开源平台——无论写作文、抄笔记、填表单还是写实验报告画图表，把繁琐标定一次交给你的 AI Agent，以后放纸随手一夹、拍一张照就能自动纠偏写正。

![Status](https://img.shields.io/badge/Status-Early%20Alpha%20(v0.7.0)-orange)
![Target](https://img.shields.io/badge/Built%20For-AI%20Agent%20Users%20(MCP%20%2F%20CLI)-indigo)
![Platform](https://img.shields.io/badge/Platform-Windows%2011%20%7C%20Python%203.11%2B-blue)
![Safety](https://img.shields.io/badge/Default%20Mode-MOCK%20Safe%20Simulation-brightgreen)

---

> ### 🚧 早期开发版重要说明（下载前必读！）
> 1. **本项目正处于早期公开预览阶段（`v0.7.0-alpha`），仍在持续高频开发中**，暂不适合期待「插电点一下就零配置直接开写」的纯新手用户。
> 2. **本项目目前专为「手头有 AI Agent（Claude Code / Codex / Cursor / Antigravity 等）」的用户设计**：不同写字机的行程、坐标系、Z 轴深度与底板平整度差异很大，**首次接入一台新机器需要由你的 AI Agent 驱动标定（流程相对耗时）**。
> 3. **你完全不需要自己啃底层配置文件**——直接把本仓库的 **[`AGENT_SETUP_AND_CALIBRATION.md`](./AGENT_SETUP_AND_CALIBRATION.md)** 交给你的 AI Agent，让它全程主导安装、探测与标定，你只需要在需要时动手贴码、放纸、装笔和盯电源！

---

## ✨ 为什么做 LazyPlotter？（解决传统写字机的 4 大痛点）

传统写字机上位机大多只适合「白纸硬写纯文本」：每次放纸必须靠死夹具拿尺子对齐、纸歪 1° 整页就写飞、碰到自带表格或横线的纸全靠盲猜坐标、遇到图文混排和公式更是无从下手。

**LazyPlotter 换了一套为“懒人 + AI Agent”设计的通用路线**：

### 1. ⚡ 一次标定，多次使用（打印一次底板码，长期复用）
- 只需要打印一次黑白 ArUco 定位贴纸，永久贴在写字机底板书写区外侧；
- 首次把机器交给你的 AI Agent，按 [`AGENT_SETUP_AND_CALIBRATION.md`](./AGENT_SETUP_AND_CALIBRATION.md) 跑完底板标定与安全 Z 深度标定后，所有参数全部持久化保存；
- **从此以后不用反复调机**，换纸、换内容、日常开写全部复用这套底板标定！

### 2. 🎯 随意固定，无视标准夹具（怎么夹都能自动写正）
- **不需要精密定位治具，也不需要强迫症式严丝合缝放纸**；
- 哪怕本次纸张上下挪了几毫米、或者随手夹歪了几度，只要外圈底板码露在外面，开写前拍一张照片（支持手机 IP 摄像头 / USB 摄像头 / 直接上传手机相片），LazyPlotter 会通过**纯本地 OpenCV（零 LLM 视觉额度）**自动算出本次放纸的二维刚体偏移与旋转 `(Δx, Δy, Δθ)`，把所有笔迹与图形 1:1 跟着纸面纠偏落笔！

### 3. 🎨 像 PPT 一样自由 DIY 排版（全场景通用，不限纸张）
- **不绑定任何特定学校的纸或特定学科**：无论是横线作文纸、空白笔记本、打卡表单、还是多页实验报告，都能拍一张空白纸自动 1:1 拉直成**可调透明度的真实原纸底图**；
- 支持**一套模版下挂多个子页面**（比如封面页、内页、尾页），下次拍照还能自动匹配对应子页；
- 在半透明原纸上像做 PPT 一样自由拖拽画**写字框**、**图表框**、**红框禁写区**，并支持**首行起笔缩进**（精准紧跟纸上印刷标题后起笔，次行自动左对齐），字号、行距、字距、写或不写全由你或你的 Agent 自由掌控。

### 4. ✒️ 真单线手写 + 全能图表 + 双笔不拆纸 + Agent 原生闭环
- **全场景书写与绘图**：真单线自然中文手写形变、数学公式（LaTeX `$...$` / `$$...$$`）、化学式与上下标、三线/全框数据表、最小二乘拟合曲线、力学/原理单线图，以及 **PDF 一键导入排版**；
- **双笔不拆纸分层**：支持黑笔写正文 + 0.5 mm 弹性自动铅笔画图，带换笔防误授权锁与双十字偏心补偿；
- **Agent 原生接口**：内置紧凑 JSON CLI 与只读/排版层 MCP Server（[`AGENT_MCP_SKILL.md`](./AGENT_MCP_SKILL.md)），让你的 AI Agent 自动读模版、填内容、出预览图**亲眼视觉复核**，防止排歪排爆；
- **清爽亮色桌面端**：Windows 提供免安装便携包，双击 `LazyPlotter.exe` 零命令行启动（含独立急停控制卡），默认处于 **MOCK 安全仿真模式**，绝不擅自驱动真机。

---

## 🚀 3 步快速开始

### 第 1 步：下载软件（先在安全仿真模式下体验）
- **Windows 免安装便携包（推荐）**：前往本仓库右侧 **[Releases](../../releases)** 下载最新的 `LazyPlotter-v0.7.0-alpha-win64-portable.zip`，解压到任意本地目录，双击 **`LazyPlotter.exe`** 即可直接打开亮色工作台界面（默认处于 MOCK 仿真模式，无需连机器也能体验全部 DIY 排版与纠偏预览）。
- **源码运行（Python 3.11+）**：
  ```bash
  git clone https://github.com/1200r3/LazyPlotter.git
  cd LazyPlotter
  pip install -r requirements.txt
  python -m sciscribe_workbench.launcher
  ```

### 第 2 步：把装机与首次标定整包交给你的 AI Agent！

> **直接复制下面这段话发给你的 AI Agent（Claude Code / Codex / Cursor / Antigravity 等）**：
>
> ```text
> 请打开我当前目录的 LazyPlotter 项目，完整阅读 AGENT_SETUP_AND_CALIBRATION.md。
> 请由你全程主导帮我完成写字机的串口与摄像头接入检查、底板 ArUco 永久码标定、以及安全 Z 深度试写标定。
> 需要我动手贴码、放纸、装笔或确认开关时，请再明确一步步指示我，并严格遵守文档中的所有安全红线（严禁发送 $H / G28 / 写 EEPROM，严禁跳过 Dry-Run -> Arm -> Run 三段式门禁）。
> ```

### 第 3 步：一次标定完成后，日常 30 秒开写
1. **给常用纸张建一次套模版（以后一直复用）**：在 `LazyPlotter.exe` 左侧点 `＋ 新套` → 用 `📸 拍新子页` / `🖼️ 传图加子页` 把空白纸变成半透明 1:1 底图 → 像 PPT 一样拖画写字框/禁写区并保存；
2. **自己写或交给 Agent 排版**：手动输入文字 / 导入 PDF，或按 [`AGENT_MCP_SKILL.md`](./AGENT_MCP_SKILL.md) 让 Agent 帮你填好全文、公式与矢量图并看图自检；
3. **随手夹纸 → 拍一张自动纠偏 → 开写**：把纸放上去随手固定（别遮住外圈底板码，放歪没关系）→ 点 **`📸 拍照对齐` / `🖼️ 传实拍对齐`** → 看着半透明实拍叠图确认笔迹稳稳压在横线/格子里 → 点 **`▶ 走框预演并开写`**！

---

## 📚 仓库文档导航

| 文档 | 面向谁 | 用途 |
| :--- | :--- | :--- |
| **[`README.md`](./README.md)** | 人类用户 | 项目定位、核心特性与 3 步快速上手 |
| **[`AGENT_SETUP_AND_CALIBRATION.md`](./AGENT_SETUP_AND_CALIBRATION.md)** | **AI Agent** | **核心标定手册**：串口/摄像头探测、底板永久 ArUco 码标定、本地零额度 OpenCV Z 深度寻优、双笔偏心补偿与安全红线 |
| **[`AGENT_MCP_SKILL.md`](./AGENT_MCP_SKILL.md)** | **AI Agent** | 日常排版 MCP Server 接入方式、自由排版与多模态看图自检闭环 |
| **[`AGENTS.md`](./AGENTS.md)** | **AI Agent** | Agent 自动发现入口（Claude Code / Codex / Cursor 自动读取） |

> 💡 **说明**：为了保持早期版本内部接口与测试脚本稳定，仓库内的 Python 包名暂保留为 `sciscribe_workbench` / `sciscribe`、布局文件后缀保留 `.sciscribe.json`，不影响桌面端 `LazyPlotter.exe` 的使用体验。

---

## 🗺️ 开发状态与路线图

- ✅ **已完成（v0.7.0-alpha）**：亮色 PPT-DIY 桌面工作台、套模版多子页管理、半透明 1:1 原纸叠图、首行起笔缩进、单照底板 ArUco + 纸框 `SE(2)` 随意固定自动纠偏、本地零额度 OpenCV 视觉评分、三段式安全门禁、双笔分层与 PDF 导入。
- 🚧 **开发中 / 规划中**：
  - 将底层核心引擎已实现的单线电路图、Mermaid 流程图/方框图、ASCII DXF CAD 导入、以及**厚本子免粘贴可复用定位框架去视差（`ALIGN-040`）**全面接入桌面 UI；
  - 更丝滑的交互式首次标定向导与更多写字机固件预设（GRBL / Marlin / AxiDraw EBB）；
  - 更丰富的笔迹风格库、化学结构式与跨页智能续写。

---

## ⚠️ 安全与合规声明

- **实机安全**：写字机属于带电运动机械，软件急停（GRBL `!`）仅触发进给暂停，**不能替代物理断电急停**；真机运行期间必须保持人工在场监护。
- **使用边界**：本项目仅用于个人笔记整理、手写感文创与卡片、科研工程图表绘制及自动化/视觉控制技术学习；在涉及课程考核或机构明确要求本人亲笔手写的场景下，请严格遵守所在学校与机构的相关规定。

## 📄 License

MIT License（第三方单线字库素材遵循各自开源协议，详见 `sciscribe/data/third_party/` 与 `OFL-NOTICE.txt`）。
