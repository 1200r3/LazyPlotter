# LazyPlotter — Agent 原生 MCP 排版接入规范 (`AGENT_MCP_SKILL.md`)

> 首次安装、连接硬件、标定底板永久 ArUco 码与测试 Z 深度，请先阅读并执行 **[AGENT_SETUP_AND_CALIBRATION.md](./AGENT_SETUP_AND_CALIBRATION.md)**。

LazyPlotter 提供**只读 / 排版层原生 MCP Server**（严格遵守零串口控制红线），让任意具备视觉能力的 AI Agent 自动设计各类文档排版（作文、笔记、表单、实验报告、图表与公式）、渲染真实手写笔迹并**亲眼看图复核**，最终保存布局文件交给人类在 `LazyPlotter.exe` 中自由微调或一键纠偏上机书写。

## 1. MCP 启动配置（stdio）

将 `/path/to/LazyPlotter` 替换为你本机的实际项目目录（Python 3.11+；内部模块名保持 `sciscribe_workbench.mcp_server`）：

```json
{
  "mcpServers": {
    "lazyplotter-layout": {
      "command": "python",
      "args": ["-m", "sciscribe_workbench.mcp_server"],
      "cwd": "/path/to/LazyPlotter"
    }
  }
}
```

## 2. 强制推荐的 Agent 排版工作流（自由排版 + 视觉自检 5 步闭环）

1. **查看能力、套模版与纸张/笔档**：调用 `list_styles_and_fonts`、`list_pen_profiles`、`list_paper_presets`、`list_stem_elements` 与 `list_layouts`，获取可用笔档（如 `pen_1_black` 黑中性笔 / `pen_2_pencil` 0.5mm 自动铅笔）、用户已 DIY 好的套模版线框（含半透明底图、`locked_zones` 禁写区、首行缩进 `first_line_indent_mm`）及单线元件目录。
2. **生成或填写 `.sciscribe.json` 多页布局（支持 `pages[]` 套模版子页）**：调用 `save_layout` 写入结构化区块：
   - **正文/笔记/公式块**（`kind: "text"`, `pen_layer: "pen_1_black"`, `plot_mode: "write"`）：支持纯文本、Markdown、LaTeX `$...$` / `$$...$$`、化学式与上下标，以及 `first_line_indent_mm`（紧跟印刷标题后起笔）；
   - **数据坐标拟合图**（`kind: "data_plot"`, `pen_layer: "pen_2_pencil"`, `plot_mode: "pen_layer"`）：传 `plot: {x_values, y_values, y_err, x_label, y_label, fit_mode: "linear"|"poly2"|"smooth", marker: "odot"|"x", grid: true}`；
   - **三线/全框数据表**（`kind: "data_table"`, `pen_layer: "pen_2_pencil"`, `plot_mode: "pen_layer"`）：传 `table: {style: "three_line"|"full_grid", headers, rows}`；
   - **材料力学梁受力/剪力/弯矩图**（`kind: "beam_diagram"`, `pen_layer: "pen_2_pencil"`, `plot_mode: "pen_layer"`）：传 `beam: {length_m, supports, loads, show_fbd, show_shear, show_moment}`；
   - **光学/力学/机械原理元件图**（`kind: "stem_diagram"`, `pen_layer: "pen_2_pencil"`, `plot_mode: "pen_layer"`）：按 `list_stem_elements` 组装单线矢量 `diagram: {elements: [...]}`；
   - **留白手绘/四角定位**：设 `plot_mode: "skip"`（0 笔）或 `"guide_marks"`（四角 3.5 mm L 标，留给人类自己补画）。
3. **逐页确定性几何与矢量预检**：对每页调用 `precheck_layout(page_index=...)`，必须修复所有 `CLIP_KEEPOUT`、`OUT_OF_BOUNDS`、`LOCKED_ZONE`、`HOLE_KEEPOUT` 报错，并消除 `TEXT_OVERFLOW` 与 `BLOCK_OVERLAP`。
4. **视觉模型亲眼看图复核（核心防翻车步骤）**：对每页调用 `render_layout_preview_png(page_index=...)` 生成黑/灰双色真实矢量预览 PNG，**务必用多模态视觉能力亲自查看图片**，确认排版美观、图文与公式无挤压、数字无重叠。
5. **分笔离线 Dry-Run 与交接**：分别调用 `compile_layout_dryrun(page_index=..., pen_id="pen_1_black")` 与 `pen_id="pen_2_pencil"` 验证两遍安全行程与铅笔补芯分段；真机落笔与换笔确认永远由人类在 `LazyPlotter.exe` 或经 `arm` 授权的本地工作台完成。
