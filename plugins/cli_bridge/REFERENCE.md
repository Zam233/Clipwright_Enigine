# Clipwright CLI Complete Reference

All commands accept global flags in any position:

- `--url <BASE_URL>` (fallback: `CLIPWRIGHT_API_URL`, `~/.clipwright/cli.json`, `http://localhost:8080`)
- `--token <TOKEN>` (fallback: `CLIPWRIGHT_API_TOKEN`, `~/.clipwright/cli.json`)
- `--timeout <SECONDS>` (default `120`)
- `--json` (emit strict single-line JSON envelope on stdout; errors emit `{"ok": false, "error": {...}}`)
- `-q` / `--quiet` (suppress stdout on success)

JSON flags (`--params`, `--inputs`, `--args`, `--body`, `--extra`) accept raw JSON, `@path/to/file.json`, or `-` (stdin).

## Command Matrix

| Domain | Subcommands | Notes |
|---|---|---|
| `status` / `health` / `doctor` | `cw doctor --json` | Checks `/health`, stages, tool surface, and plugin health |
| `task` | `create`, `list`, `get`, `result`, `events [--since-seq N] [--stream]`, `wait [--stream]`, `pause`, `resume`, `cancel`, `inject --text`, `questions`, `answer --question-id [--option-id] [--text]`, `to-project` | Default `create` is `--plan-only`; pass `--start` to launch full MasterAgent |
| `agent` | `list`, `run <stage> --task <id> [--brief] [--inputs] [--input-refs ...] [--args] [--dry-run] [--no-merge] [--refresh]`, `blackboard --task <id> [--include-values]`, `runs --task <id>`, `inspect --task <id> --run <rid>`, `message --task <id> --run <rid> --text`, `replay --task <id> --run <rid>`, `subagents --task <id>` | Direct stage orchestration over `requirements`, `structure`, `material`, `edit`, `animation`, `audio`, `quality` |
| `tool` | `list [--tier read\|write_local\|costly] [--available-only]`, `schema`, `run <name_or_capability> --params <json\|@file>`, `jobs` | `dangerous` tier tools are blocked (`exit 3`) |
| `skill` | `list`, `run <skill_name> --params <json\|@file>` | Runs composable skills such as `generate_captions`, `dub_script` |
| `project` | `list`, `get <id>`, `create --name <name> [--extra]`, `delete <id>`, `timeline <id>`, `memory <id> [--append <text>]` | Project lifecycle, timeline inspection, and project memory |
| `workspace` | `tree <ws_id>`, `media-tree <ws_id>`, `upload <ws_id> <file> [--kind video\|audio\|image] [--overwrite]`, `index <ws_id>`, `artifacts <ws_id>`, `read-artifact <ws_id> <path>` | Workspace files, media upload, content indexing, and artifact reading |
| `edit` | `proposals list\|create\|apply\|undo --project <id> [--proposal-id <pid>] [--body]`, `speech-plan get\|patch --task <id> [--body]` | Non-destructive localized edit proposals and speech edit planning |
| `render` | `presets`, `backends`, `queue`, `start [--project <id>] [--body]`, `status <render_id>`, `wait <task_id> [--stream]`, `download <filename> -o <dest>` | Render queue, streaming SSE progress, and downloading final MP4 |
| `persona` / `voice` / `type` / `material` / `subtitle` | `persona list\|get <id>`, `voice list`, `type list`, `material search <q> [--top-k N] [--media-type all\|video\|photo]`, `subtitle get <project_id>` | Read creative catalogs, voices, stock/local material search, and subtitles |
| `plugin` / `provider` | `plugin list\|health\|contributions [--kind] [--slot] [--owner]\|enable <id>\|disable <id>`, `provider list\|schemas` | Plugin lifecycle and LLM/TTS/vision provider inspection |
| `skill-doc` / `prompt` | `skill-doc path\|print\|install [--target <dir>] [--force]`, `prompt [--agent generic\|claude\|codex\|openclaw\|stage]` | Print or install `SKILL.md` + `REFERENCE.md`, or generate ready-to-paste takeover prompts |

## Recommended Visual Inspection Pattern (`video_timeline_grid`)

```bash
# Step 1: Coarse overview (4x4 adaptive contact sheet)
cw tool run video_timeline_grid --params '{"video_path":"materials/video/interview.mp4","workspace_root":"<WS_ROOT>"}' --json

# Step 2: Zoom into target range [120s, 160s) at 2s step
cw tool run video_timeline_grid --params '{"video_path":"materials/video/interview.mp4","start_sec":120,"end_sec":160,"interval_sec":2.0,"workspace_root":"<WS_ROOT>"}' --json
```
