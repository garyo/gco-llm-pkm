# PKM Bridge — Claude Code Project Guide

AI-powered Personal Knowledge Management bridge: natural language access to
Markdown notes, Google Calendar, and TickTick via Claude, with a modern web UI
and Claude.ai MCP integration.

## Architecture

- **Backend**: Python 3.11+ / Flask, serving on port 8000
  - `pkm-bridge-server.py` — main server (PEP-723 inline deps, run directly with uv)
  - `pkm_bridge/` — modules: auth, database, tools, embeddings, voice, integrations
  - `config/` — settings validation, system prompts, user context template
- **MCP Server**: Python, serving on port 8001
  - `mcp_server/` — MCP protocol server exposing PKM tools to Claude.ai
  - Shares `pkm_bridge/` modules with the main server
- **Frontend**: Astro 5 + TypeScript + Tailwind CSS 4, built with Bun
  - `frontend/src/pages/` — index.astro (chat+editor UI), settings.astro
  - `frontend/src/components/` — ChatInterface, EditorInterface, LoginForm
  - `frontend/src/utils/VoiceInput.ts` — VAD + Whisper voice input
  - Build output goes to `templates/` (served by Flask in production)
- **Editor SPA**: Vite + TypeScript standalone editor
  - `frontend-editor/` — file editor accessible from both interfaces
- **Database**: PostgreSQL 16 + pgvector (embeddings for RAG)
- **Docker**: multi-stage Dockerfile (Node for frontend build, Python for runtime)

## Dual Interface Architecture

The PKM Bridge has two user-facing interfaces, both running in the same Docker container
and sharing the same backend modules, database, and org files:

### 1. Custom Web App (`pkm.oberbrunner.com`)
- Flask + Astro frontend + Editor SPA
- Uses Anthropic API key (server-side)
- System prompt: `config/system_prompt.txt`
- **Advantages**: interactive checkboxes, deep editor integration,
  voice input (VAD + Whisper), web search, self-contained UI

### 2. Claude.ai MCP Server (`mcp.oberbrunner.com`)
- Accessed via Claude.ai desktop/mobile apps
- Uses the user's Claude subscription (Opus-capable)
- System prompt: `config/system_prompt_mcp.txt`, sent as the server's `instructions`
  (Claude.ai loads those into every chat); `read_prompt_context` adds user context,
  learned patterns and recent journals
- **Advantages**: Claude.ai UX, mobile app, no API key cost,
  access to latest Claude models via subscription

### Shared between both
- `pkm_bridge/` modules, tool implementations, skills, learned rules
- PostgreSQL database + pgvector embeddings
- Notes: ORG (all current notes, Markdown) and LOGSEQ (read-only pre-2026 archive)
- Note-writing tools `journal_append` / `edit_note` (merge-safe writes via `FileEditor`)
- Self-improvement agent

### Key differences
- System prompts are **separate** files — core PKM behavior should stay aligned,
  but interface-specific features (file links, checkboxes, web search) are intentionally different
- Neither interface injects RAG context automatically; both call `semantic_search` as a tool.
  The web app's auto-injection still exists behind `RAG_AUTO_INJECT=true` (off by default).
- Both must be tested when changing tools or backend logic

## Development

```bash
# Backend (terminal 1)
./pkm-bridge-server.py          # Flask on :8000

# Frontend (terminal 2)
cd frontend && bun run dev      # Astro dev server on :4321 with HMR

# Or use the helper script (opens both):
./RUNME-dev.sh
```

The Astro dev server proxies `/api`, `/query`, `/transcribe`, `/sessions`, etc.
to the Flask backend (configured in `frontend/astro.config.mjs`).

Frontend build: `cd frontend && bun run build` (outputs to `../templates/`).

## Deployment

Run `./DEPLOY.sh` to deploy. This SSHs to `docker-server`, pulls latest code,
and runs `docker compose up -d --build` with a 30s log tail.

## Code Style

- **Python**: ruff + black, line-length 100, target py311. Use type hints. Use `uv` for deps.
  - Lint rules: E, F, I (see `pyproject.toml`)
- **TypeScript**: strict mode. Use Bun (not npm).
- Frontend uses Tailwind utility classes; no separate CSS files except `global.css`.

## Key Directories

| Path | Purpose |
|------|---------|
| `pkm-bridge-server.py` | Main Flask server (~1300 lines) |
| `pkm_bridge/` | Backend modules (auth, DB, tools, embeddings, voice, integrations) |
| `pkm_bridge/tools/` | Tool registry + implementations (shell, search, calendar, etc.) |
| `pkm_bridge/embeddings/` | Voyage AI embeddings, incremental pipeline, chunking |
| `pkm_bridge/self_improvement/` | Self-improvement agent (daily analysis, skills/rules management) |
| `pkm_bridge/queries/` | Query blocks: live journal views inside pages (stdlib-only engine, also run by Emacs; see `doc/query-blocks-design.md`) |
| `pkm_bridge/directives/` | `@pkm` directives: instructions typed into notes, carried out by a background agent (see `doc/pkm-directives-design.md`) |
| `mcp_server/` | MCP protocol server for Claude.ai integration (port 8001) |
| `config/` | Settings validation, system prompts (custom app + MCP), user context |
| `frontend/src/` | Astro pages, components, utils (custom app UI) |
| `frontend-editor/` | Vite + TypeScript standalone file editor SPA |
| `templates/` | Built frontend output (gitignored, generated by `bun run build`) |
| `docker/` | Dockerfile, docker-compose.yml, entrypoint, postgres-init |
| `Documentation/` | README, PROJECT, GETTING_STARTED, AUTH_SETUP, etc. |
| `tests/` | Committed tests |
| `tests_local/` | Local integration tests (gitignored) |

## Environment

Config via `.env` (or `.env.local` for local dev overrides). Key variables:

- `ANTHROPIC_API_KEY` — required
- `ORG_DIR`, `LOGSEQ_DIR` — paths to knowledge base
- `DATABASE_URL` — PostgreSQL connection string
- `GROQ_API_KEY` + `STT_PROVIDER=groq` — voice transcription (Whisper)
- `VOYAGE_API_KEY` — RAG embeddings
- `AUTH_ENABLED`, `JWT_SECRET`, `PASSWORD_HASH` — authentication
- Google Calendar / TickTick OAuth keys — see `Documentation/` for setup

## Testing

```bash
# Run committed tests
pytest tests/

# Local integration tests (not in git)
pytest tests_local/
```

## Common Tasks

- **Add a new tool**: Create a class in `pkm_bridge/tools/` extending `BaseTool`, it auto-registers via the registry.
- **Add a proxy route for dev**: Add to `frontend/astro.config.mjs` → `vite.server.proxy`.
- **Voice input**: Client-side VAD (`@ricky0123/vad-web`) detects speech, encodes WAV, POSTs to `/transcribe` endpoint which proxies to Groq Whisper.
- **Embeddings**: Run `python scripts/embed_notes.py` for manual embedding, or let the hourly APScheduler job handle it.
