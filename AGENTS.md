# AI Agent Onboarding Instructions (`AGENTS.md`)

Welcome, AI Agent (Claude Code / Codex / Cursor / Antigravity / Windsurf / etc.)!

This project (**LazyPlotter**) is an **Agent-Native, Vision-Guided Universal Pen Plotter Platform** (*Calibrate Once · Clamp Anywhere · Layout Freely*). The human user relies on **you** to handle installation, hardware discovery, one-time bed ArUco calibration, Z-depth probing, and structured layout generation — while the human only handles physical actions (sticking markers once, clamping paper, mounting pens, watching the power switch).

## Mandatory Reading Order

1. **First-time Setup, Serial/Camera Connection & One-Time Hardware Calibration**:
   👉 Read and follow **[AGENT_SETUP_AND_CALIBRATION.md](./AGENT_SETUP_AND_CALIBRATION.md)** step by step.
   - Do **NOT** skip the safety red lines (never send `$H`, `G28`, or EEPROM `$n=` writes; never guess another machine's Z depth; always use `Dry-Run -> Arm -> Run`).
2. **Daily Document Layout & Visual Self-Review (MCP)**:
   👉 Read **[AGENT_MCP_SKILL.md](./AGENT_MCP_SKILL.md)**.
3. **Human User Overview**:
   👉 See **[README.md](./README.md)**.

## Technical Note
Internal Python package names currently remain `sciscribe_workbench` and `sciscribe` (and layout files use `.sciscribe.json`) for backward compatibility — always invoke the exact module commands documented in `AGENT_SETUP_AND_CALIBRATION.md` and `AGENT_MCP_SKILL.md`.

## Privacy Hygiene
Never commit or share the user's local `config/`, `runs/`, or `state/` folders (they contain machine-specific Z profiles, LAN camera IPs, bed photos, and local auth tokens).
