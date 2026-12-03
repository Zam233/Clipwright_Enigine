<div align="center">

<img src="docs/assets/readme-banner.png" alt="帧艺 Clipwright Engine" width="100%" />

# 帧艺 · Clipwright Engine

**The orchestration engine behind 帧艺 Clipwright.**

One main agent dispatching stage subagents, capability-resolved tools, and a plugin surface for everything else.

[English](README.md) · [简体中文](README.zh-CN.md)

<br/>

![Version](https://img.shields.io/badge/version-0.1.0-4F6BED)
![License](https://img.shields.io/badge/license-MPL--2.0-8B5CF6)

</div>

## Overview

**Clipwright Engine** is the Python backend of the Clipwright AI video-creation system: a FastAPI service where
**one main agent** plans the work and dispatches **stage subagents** to turn a topic into a rendered video — and
keeps a receipt for every step.

The loop is deliberately human-in-the-loop:

> Agent drafts → you review on the timeline → a revised instruction continues the same task → render when it feels right.

This is not a hidden prompt chain. Every round is a real `Task` with goals, limits, events and degradation
receipts; every stage result is an `AgentResult` with run/attempt identity, handoff summary and evidence.

The engine knows *how* to run agents, tools and plugins; **what** those plugins are and how they behave belongs
to the plugins themselves.

<br/>

![Clipwright editor — the engine powers this timeline](docs/assets/readme-main-ui.png)

<p align="center"><sub>The engine powers the Clipwright web editor: every clip on this timeline came from a real Agent run.</sub></p>

## Key Features

- **One main agent, stage subagents** — a single main agent owns the plan and calls
  `delegate_agent(stage=…)` to dispatch structure → material → edit → animation → audio → quality. Each stage
  has structured inputs/outputs, its own run record and writes back to a shared blackboard; failures return to
  the main agent, which decides whether to redo, skip or accept. The retired six-stage pipeline is no longer an
  execution path — goals, soft-landing/closeout, the `capped` terminal state, pause/resume, continuation and
  deterministic recovery live in the task kernel.
- **Capability-resolved tools** — atomic tools and skills are resolved by semantic capability names at call time,
  so plugins can take over without touching agent code. Tools self-declare permission tiers; a missing capability
  is a first-class state, not an exception.
- **Pluggable plugin surface** — tools, skills, hooks, prompts, UI slots, export presets, display specs and
  provider families (LLM, TTS, embedding, rerank, STT) are all plugin contributions. Providers are plugin-owned:
  the engine exposes protocols, registries and capability bits (tool result style, vision format, model listing,
  audio refs) instead of vendor-name branches. Disable a plugin and its capability disappears — no hidden
  built-in back-fill.
- **Workspace & media pipeline** — per-task workspaces, `materials/` as the only writable area, FFmpeg rendering,
  subtitle burn-in, motion-graphics/hyperframes, render queues with priorities and resumable artifacts.
- **Realtime by SSE** — task events, agent runs, tool calls, subagent rounds, degradations, closeout and progress
  share one sequencing model; reconnecting resumes from `since_seq`.
- **Evidence over claims** — degradation receipts, closeout reports, run/attempt addressing and golden
  replay make every delivered video reproducible and every failure explainable.
- **Tested where it hurts** — pytest coverage for kernels, stages and contracts, strict prompt lint, and a ruff
  error gate in CI.

## Quick Start

Clipwright runs as two processes: the **engine** (this repo, port 8080) and the **web editor**
(Vite, port 5173).

### Prerequisites

- **Python 3.12+** and pip
- **MongoDB** (engine metadata) and **ffmpeg** on `PATH`
- **Node.js 20+** and npm (only for the web editor)

### 1. Start the engine

```bash
git clone https://github.com/Zam233/Clipwright_Enigine.git
cd Clipwright_Enigine

python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env          # Windows: copy .env.example .env
# make sure MongoDB (mongod) is running
python -m clipwright.main     # serves http://localhost:8080
```

On Windows you can skip the manual steps and start everything at once:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

`scripts\start.ps1` checks `ffmpeg` and the model cache, starts MongoDB, the engine on `:8080`
and the web editor on `:5173` (add `-NoFrontend` to run the engine only).

It looks for the editor at `..\Clipweight-Client` (a sibling of this repo). If your frontend lives
elsewhere, point `CLIPWRIGHT_FRONTEND_ROOT` at it before starting:

```powershell
$env:CLIPWRIGHT_FRONTEND_ROOT = "D:\code\Clipweight_Client"
powershell -ExecutionPolicy Bypass -File scripts\start.ps1
```

### 2. Start the web editor (optional)

```bash
git clone https://github.com/Zam233/Clipweight_Client.git
cd Clipweight_Client

npm ci
npm run dev
```

Open <http://localhost:5173>. The Vite dev server proxies `/api` to the engine (`:8080`).

> 2026-11-08: the account/market service (`ClipWright Server`, `:8090`) has been removed from this repository
> and the editor — no accounts, login, CREADIT or marketplace. For local authentication, set the API token in
> **Settings → Backend connection**.

## Tech Stack

| Layer | Choice |
| --- | --- |
| Runtime | Python 3.12 + FastAPI (pinned `>=0.115,<0.162`) |
| Data | Pydantic v2 + MongoDB (pymongo) |
| Agents | In-house task kernel: one main agent + stage subagents, `AgentResult` v2 |
| Tools | `ToolRegistry` + capability resolution + per-tool permission tiers |
| Plugins | Unified contribution contract, signed manifests, enable/disable rollback |
| Media | FFmpeg (render, trim, subtitle burn-in), motion graphics / hyperframes |
| Retrieval | ChromaDB + plugin-provided embedding/rerank providers |
| Realtime | SSE (task events / session timeline / render progress / agent stream) |
| Testing | pytest, prompt lint (strict), ruff error gate |

## Roadmap

- **Backend Future Plan**: [docs/future-plan-backend-2026-12-03.md](docs/future-plan-backend-2026-12-03.md) — prioritized roadmap covering video type bundles, main/subagent tool & lineage completion, Harness workflow optimization, visual direction planning, scene-level subagent teams, prompt governance, two-stage LLM animation planning → codegen, pluggable subtitles, and animation upgrades.
- **Frontend Future Plan**: [Clipweight_Client · future-plan-frontend-2026-12-03.md](https://github.com/Zam233/Clipweight_Client/blob/doc/zam_future_plan/docs/future-plan-frontend-2026-12-03.md) ([`master`](https://github.com/Zam233/Clipweight_Client/blob/master/docs/future-plan-frontend-2026-12-03.md)).

## License

[Mozilla Public License 2.0](LICENSE) © Clipwright contributors.
