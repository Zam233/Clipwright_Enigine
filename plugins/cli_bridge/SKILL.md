---
name: clipwright-cli
description: Orchestrates the local Clipwright AI video production engine via `clipwright-cli` (`cw`) to manage projects, workspaces, timelines, visual grid inspection, individual stage subagents (structure, material, edit, animation, audio, quality), atomic tools, skills, and rendering. Use when the user asks an agent to take over Clipwright, edit or produce videos with Clipwright, dispatch Clipwright stage agents, inspect footage with `video_timeline_grid`, or render timelines via CLI.
---

# Clipwright CLI (`cw` / `clipwright-cli`)

Use `cw` (full name `clipwright-cli`, fallback `python -m clipwright.cli`) to control a running Clipwright backend over HTTP + SSE. Always pass `--json` for machine-readable output (`{"ok": true, "command": "...", "data": ...}`). Global flags (`--url`, `--token`, `--timeout`, `--json`) can appear before or after any subcommand.

## Quick start

```bash
export CLIPWRIGHT_API_URL="http://localhost:8080"
export CLIPWRIGHT_API_TOKEN="<your-token-if-configured>"

# Verify backend health, auth, stage agents, tools, and plugins
cw doctor --json
cw agent list --json
```

## Core workflows

### Mode A: Direct stage orchestration (recommended when you act as director)

Take direct control over each Clipwright stage subagent while sharing one task blackboard and workspace:

1. Create a task container without auto-running the whole pipeline:
   ```bash
   cw task create --topic "Your video topic" --plan-only --json
   ```
2. Upload local footage and inspect long clips visually before editing:
   ```bash
   cw workspace upload <WORKSPACE_ID> ./raw.mp4 --kind video --json
   cw tool run video_timeline_grid --params '{"video_path":"materials/video/raw.mp4"}' --json
   ```
3. Dispatch only the stages you need, in any order, inspecting the blackboard between steps:
   ```bash
   cw agent run structure --task <TASK_ID> --brief "Split into 6 scenes" --json
   cw agent run material  --task <TASK_ID> --brief "Prefer workspace footage; use web pool for B-roll" --json
   cw agent blackboard    --task <TASK_ID> --include-values --json
   cw agent run edit      --task <TASK_ID> --brief "Cut to narration rhythm" --json
   cw agent run animation --task <TASK_ID> --brief "Add data charts at key claims" --json
   cw agent run audio     --task <TASK_ID> --brief "Mix voiceover, BGM, and captions" --json
   cw agent run quality   --task <TASK_ID> --json
   ```
4. Follow up or replay a specific run if quality flags issues:
   ```bash
   cw agent runs --task <TASK_ID> --json
   cw agent message --task <TASK_ID> --run <RUN_ID> --text "Fix scene 3 pacing" --json
   cw agent replay  --task <TASK_ID> --run <RUN_ID> --json
   ```
5. Convert to project and render:
   ```bash
   cw task to-project <TASK_ID> --json
   cw render start --project <PROJECT_ID> --json
   cw render wait <RENDER_TASK_ID> --stream
   cw render download <FILENAME> -o ./output.mp4 --json
   ```

### Mode B: Managed full-pipeline execution (delegate to MasterAgent)

```bash
cw task create --topic "Your video topic" --start --json
cw task wait <TASK_ID> --stream          # NDJSON SSE stream; exits 5 if waiting_user
cw task questions <TASK_ID> --json       # If paused for user clarification
cw task answer <TASK_ID> --question-id <QID> --option-id <OID> --json
cw task result <TASK_ID> --json
```

## Exit codes & JSON error handling

- `0`: success (`{"ok": true, "data": ...}`)
- `2`: invalid CLI arguments or malformed JSON (`--params @file.json` avoids shell quoting bugs)
- `3`: auth failure (`401`/`403`) or blocked `dangerous` tool
- `4`: backend unreachable or timeout (check `CLIPWRIGHT_API_URL` and server status)
- `5`: task failed, `waiting_user` requires an answer, or `cli_bridge` plugin is disabled

## Safety & domain guardrails

- Never invoke `dangerous` tier tools directly via `cw tool run` (`run_shell`, `run_python` are blocked).
- Respect `local_only` / `project_only` scope policies and never use public web stock for `role="proof"` claims.
- Use `cw tool run video_timeline_grid` (coarse overview → sub-range zoom-in) instead of guessing timestamps.

## Full command reference

See [REFERENCE.md](REFERENCE.md) for all 20 top-level commands (`status`, `health`, `doctor`, `task`, `agent`, `tool`, `skill`, `project`, `workspace`, `edit`, `render`, `persona`, `voice`, `type`, `material`, `subtitle`, `plugin`, `provider`, `skill-doc`, `prompt`).
