# LazyPlotter — AI Agent 自动化安装与一次标定手册 (`AGENT_SETUP_AND_CALIBRATION.md`)

> **适用对象**：拥有终端 / 文件读写权限的 AI Agent（Claude Code、Codex、Cursor、Antigravity、Windsurf 等）。  
> **核心理念**：**一次标定，多次使用；随意固定，自动纠偏。** 写字机首次接入涉及坐标系映射、软限位、底板 ArUco 单应矩阵、逐级 Z 深度试探与视觉断墨判定，普通人类手动配置门槛很高。**请由你（AI Agent）全程主导安装、探测、标定与写配置**；人类用户只负责动手操作（贴一次底板码、放纸、装笔、固定手机摄像头、盯紧电源急停开关）。

---

## 0. 不可逾越的硬件安全红线（每次操作前必读）

1. **严禁破坏固件或盲目回零**：
   - 绝对禁止发送 `$H`、`G28` 或任何写 EEPROM 的 `$n=...` 指令；
   - 打开串口时禁止触发不必要的 DTR/RTS 硬件复位（工作台已内置保护）。
2. **严禁照搬别人的 Z 深度或装笔高度**：
   - **Z 是步进/舵机指令量，不是绝对纸面测高**。换一次笔、换一次装笔高度（哪怕差 1 mm），旧 Z 参数立刻作废；
   - 试探 Z 深度时必须从浅到深，**单步递增不超过 `0.15 mm`**，严禁未测先下压、严禁外推未测区域。
3. **强制三段式安全门禁（无裸 G-code）**：
   - 所有实机运动必须通过工作台 API / CLI 严格走完 **`Dry-Run`（结构化编译+软限位预检+冻结哈希）→ `Arm`（短期单次授权）→ `Run`（前置 WCO 全零校验 + 运动 + 后拍视觉评分）**；
   - 真机运行前必须确认人类在机台旁且手边可随时物理断电（GRBL `!` 为进给暂停，不可替代物理断电急停）。
4. **真机严禁混用 Mock 相机，且必须检查 WCO 全零**：
   - 实机串口模式下禁止使用 Mock 相机；
   - 部分 GRBL 控制器（如 CH340 + Grbl_Esp32）只在每 ~10 帧 `?` 查询中间歇上报一次 `WCO`，工作台已内置最长 32 帧轮询确认 `Idle` 且 `MPos`/`WCO` 全零，严禁绕过 `verify-startup`。
5. **安全区与夹子避让**：
   - 顶部金属纸夹区（典型 `Y < 35 mm`）与左侧进出笔通道（典型 `X <= 15 mm`）设为禁写区；
   - **裸板外观边界 ≠ 笔尖真实可达承载边界**；未做整页验收前，先在保守内缩安全区内试排；
   - 回程习惯：抬笔（Z=0）后先退横轴再退纵轴，避免蹭纸或撞夹。

---

## 1. 环境安装与启动（由 Agent 自动完成）

### 方式 A：用户已下载 Windows 便携包（推荐）
用户解压 `LazyPlotter-v0.7.0-alpha-win64-portable.zip` 后，工作目录即为解压目录：
- 人类日常使用：双击 `LazyPlotter.exe`（亮色界面 + 桌面急停控制卡）；
- Agent 后台标定调试：可用无窗口模式启动服务（默认监听 `127.0.0.1:8790`，首次启动自动在 `config/` 生成默认安全配置，默认 **MOCK 仿真模式**，不会擅自打开串口）：
  ```bash
  ./LazyPlotter.exe --headless --no-browser
  ```

### 方式 B：从源码运行（Python 3.11+）
```bash
pip install -r requirements.txt
python -m sciscribe_workbench.server --host 127.0.0.1 --port-http 8790
```

### 验证服务就绪（Agent CLI）
> 注：内部 Python 模块名暂保持 `sciscribe_workbench` 以维持接口稳定。

工作台提供紧凑单行 JSON CLI（极省上下文 Token），所有配置、任务与视觉评分均可通过它驱动：
```bash
python -m sciscribe_workbench.cli status
```
看到 `"ok": true` 与 `"is_mock": true` 即启动成功。

---

## 2. 第一阶段：串口与摄像头接入探测（先不动笔！）

### 2.1 引导人类准备硬件并扫描端口
1. 让人类接通写字机 USB 数据线并上电，但**先不要装笔**（或把笔高高抬起脱离纸面）；
2. 调用接口扫描本机可用串口（或让用户在亮色界面「3. 机台高级设置」查看）：
   - `GET /ports`（需带 `X-Workbench-Token`，存放在本地 `state/.workbench_token`）。
3. **摄像头接入（强烈推荐，零 LLM 额度本地 OpenCV 评分）**：
   - **手机方案（推荐）**：让人类在手机装 IP Webcam（局域网或电脑开移动热点防校园网客户端隔离），开启服务后记下 `http://<LAN-IP>:8080/shot.jpg`；
   - **USB 摄像头方案**：插上电脑记下 `usb_index`（通常 `0` 或 `1`）；
   - 将支架固定在能**完整俯拍整个底板与四周 ArUco 码**的位置（关掉自动变焦）。
4. 更新 `config/vision_profile.json`（或调 `PUT /profiles/vision`）测试抓拍 `POST /capture`：
   - 检查画面清晰度与方向：如果手机横拍导致画面倒了 90°，设置 `"camera_rotate_deg": 90`（支持 `0 / 90 / 180 / 270`）。

### 2.2 切换真机串口与原点/轴向核验
1. 取得人类明确确认后，在 `config/machine_profile.json` 填入真实串口（如 `COM3` / `/dev/ttyUSB0`、波特率 `115200`）并重启服务；
2. 先让人类按原厂软件或物理归零把笔架停在原点，然后运行探测：
   - `POST /probe` 与 `POST /verify-startup`（确认 `Idle`、`MPos = 0,0,0`、`WCO = 0,0,0`）；
3. **抬笔走框（Air Run）核验坐标系方向与行程**：
   - **仍不装笔！** 先跑一个很小的抬笔走框任务，确认 X/Y 正负方向与纸面坐标一致、不撞限位：
   ```bash
   python -m sciscribe_workbench.cli dry-run --type dry_frame
   python -m sciscribe_workbench.cli arm <job_id>
   python -m sciscribe_workbench.cli run <job_id> --confirm --wait
   ```
   - 询问人类观察到的运动范围，将真实软限位（`x_min_mm`, `x_max_mm`, `y_min_mm`, `y_max_mm`）与顶部纸夹禁区（`clip_y_page_min_mm`）写入 `config/machine_profile.json`。

---

## 3. 第二阶段：底板永久 ArUco 标定（一次贴码，长期复用！）

> **核心原理**：永久贴在底板外圈的 ArUco 码只负责**跟踪相机视角（把歪斜照片 1:1 透视拉直到毫米底板平面）**；以后无论用户怎么随手固定纸张，软件再结合**纸张外黑框 / 纸边**自动算出本次放纸的 `(Δx, Δy, Δθ)` 刚体纠偏，彻底告别精密夹具。

1. **打印并贴码（只需做这一次）**：引导人类打印一组 OpenCV `DICT_4X4_50` 黑白定位码（单枚约 10–14 mm，留白边），**永久贴在写字机底板书写区外侧的四周**（建议上、左、下三边共贴 8–12 枚，确保放上常见纸张后**至少有 5 枚不共线的底板码完整露在外面**，纸边离黑码留 3–5 mm 间隙，别压住码！）。
2. **测量标定坐标**：
   - 引导人类用直尺量出每枚贴好的底板码中心在页面/底板坐标系下的 `(X_mm, Y_mm)`（或用抬笔点动笔尖对准码中心读取 `?` 坐标，精度最高！）；
   - 写入 `config/vision_profile.json` 的 `bed_markers_mm`（格式 `{"12": [x, y], ...}`）。
3. **冗余校验（必须通过！）**：
   - 调用 `POST /capture-rectified`；
   - 核对返回字段：`registered == true`、`markers_matched >= 5`、重投影 `error_mm < 1.0`、留一交叉验证 `loo_max_error_mm < 2.0`。
   - **重要边界**：像素配准 RMS < 0.3 mm **不等于**实际落笔精度，后续仍须通过实写校验。

---

## 4. 第三阶段：装笔与 Z 深度标定（Agent 主导、本地视觉零额度评判）

1. **标准装笔**：
   - 在底板放好一张普通白纸（固定稳妥，防止书写过程中纸张滑动）；
   - 让人类按写字机说明书标准高度装入 **0.5 mm 黑色中性笔**（典型笔尖悬空纸面 `3–4 mm`），锁紧后记住此装笔高度。
2. **浅→深 `z_ladder` 自动寻优（严禁一步到位！）**：
   - 先用极保守的浅档试探（例如先试 `[1.5, 2.0, 2.5]` 或根据说明书行程分批，找到刚接触纸面见墨的区间后再以 `0.1~0.15 mm` 步长精扫）；
   - 每次通过 CLI 走完整三段门禁并带摄像头前后对比：
   ```bash
   python -m sciscribe_workbench.cli dry-run --type z_ladder --z-levels 2.0,2.2,2.4 --sheet-id cal_01
   python -m sciscribe_workbench.cli arm <job_id>
   python -m sciscribe_workbench.cli run <job_id> --confirm --wait
   ```
   - 运行完后读取结果 JSON：工作台内置 **100% 本地 OpenCV 算法**（局部光照归一化抗阴影 + 逐笔覆盖率 `coverage` + 最大断墨长度 `max_gap_mm`），**完全不消耗 LLM 视觉额度**！
   - 调用 `POST /calibrate/recommend-z` 获取推荐的最浅连续可靠 Z 值。
3. **两段轻触落笔（强烈推荐，防砸笔尖与飞白）**：
   - 找到稳定落笔深度 `z_down` 后，在 `config/pen_profiles.json` 中配置快速预接近 `z_approach_mm`（比 `z_down` 浅约 `1.0~1.6 mm`，快下 `F240`）+ 轻触落笔 `z_down`（慢落 `F60`）+ 抬笔 `F400`，大幅提升书写稳定性与笔芯寿命。
4. **九宫格平坦度检查 (`grid_matrix`)**：
   - 底板各区域 Z 高度可能有轻微浮动（±0.2~0.5 mm）；用 `grid_matrix` 在全页 3×3 点位实写小十字，核对边缘是否断墨、划定首版保守可写区（ROI）。
   - 注意：如果某次测试发现整片偏移或断口，**先让人类确认纸是否滑动或笔墨干涸**，不要盲目加压 Z！

---

## 5. 第四阶段（可选）：双笔（黑笔 + 0.5 mm 弹性自动铅笔）标定

如果人类需要「黑笔写正文 + 铅笔画表格/拟合图/原理图」：
1. 停机换笔：`POST /pens/park-swap` → 人类保持纸张不动，换上 **0.5 mm 弹性护芯自动铅笔**（露芯 ~1.2 mm，同样按 3–4 mm 高度装笔）→ `POST /pens/confirm-swap`（系统会自动递增 `verification_epoch` 并清空旧黑笔授权，防止用错 Z！）；
2. **铅笔浅→深试条 (`pencil_z_probe`)**：找到清晰不压断铅芯的安全 Z，并设置 `pause_every_mm`（如 `1200 mm` 自动分段提醒按芯）与 `min_hatch_spacing_mm`（`>= 0.7 mm` 防划烂纸）；
3. **双十字换笔偏心补偿**：同一张纸不拆纸，用黑笔和铅笔各画一对对角十字（`pen_reg_crosses`），量出偏差后调用 `POST /pens/compute-offset` 自动解算 `(offset_dx_mm, offset_dy_mm)` 写入 `pen_2_pencil`。

---

## 6. 标定完成后的日常交接（一次标定，长期复用！）

标定全部落盘到 `config/` 后，日常书写各种纸张就彻底轻松了：
1. **人类在亮色 `LazyPlotter.exe` 中自由 DIY 套模版**：
   - 点击 `＋ 新套` → `📸 拍新子页` / `🖼️ 传图加子页` 把手头的空白纸（作文纸、笔记纸、表格纸、实验报告的 1/2/3/4 页等）分别拍成 1:1 半透明底图；
   - 像 PPT 一样点 `➕ 拖画写字框` / `🚫 拖画禁写区`，对着原纸拉好框、调好「首行起笔缩进」避开印刷标题，保存套模版（`.sciscribe.json`）。
2. **Agent 接手内容填写与图表排版**：
   - 通过 MCP Server（见 **[AGENT_MCP_SKILL.md](./AGENT_MCP_SKILL.md)**）读取用户画好的套模版，填入正文/公式/表格/拟合图/单线图，渲染双色预览 PNG 亲眼复核无误后保存。
3. **每次上机前「随意固定 → 拍一张自动纠偏」**：
   - 人类把纸随手固定在底板上（注意别压住外圈底板码，稍微偏一点或歪几度都没关系）→ 点 **`📸 拍照对齐` / `🖼️ 传实拍对齐`** → 自动匹配对应子页并算出本次 `(Δx, Δy, Δθ)` → 肉眼核对半透明叠图无误 → 一键走框预演并开写！
