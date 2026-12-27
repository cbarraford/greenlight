# Web & Full-Stack PR/MR lifecycle

For web apps, APIs, and full-stack Docker repositories (`package.json` dev servers, Vite / Next / Nuxt / Astro,
`compose.yaml` / `docker-compose.yml`, or a `.greenlight.json` `"web"` block). `scripts/web_env.py` gives every worktree
its own deterministic block of ports (`GREENLIGHT_PORT`, `GREENLIGHT_API_PORT`, `GREENLIGHT_DB_PORT`, plus `PORT` for the
dev server) and its own `COMPOSE_PROJECT_NAME=gl-<slug>`, runs the dev server or Compose stack in a Basement pane, and
captures Playwright screenshots plus browser console, uncaught page and network errors as a verification evidence pack,
so parallel agents never fight over `localhost:3000` or one Compose project.

1. `mr_open` — An MR/PR exists for the branch. Owner: agent. Implement the goal, run the repo's own unit tests via `python3 ~/.claude/skills/greenlight/scripts/lifestage.py selftest -- <the repo's test command>`, start the isolated dev server with `python3 ~/.claude/skills/greenlight/scripts/web_env.py start` and confirm it answers its healthcheck, run `python3 ~/.claude/skills/greenlight/scripts/greenlight.py scan`, then `python3 ~/.claude/skills/greenlight/scripts/audit.py gate push --execute` from the clean worktree. Put the draft PR/MR's exact title, body, and target branch in JSON outside the worktree and run `python3 ~/.claude/skills/greenlight/scripts/audit.py gate pr <metadata.json> --execute`.
2. `ci_green` — Every CI check on the head commit passed (or there is no CI). Owner: CI while running; agent when failed.
3. `no_conflicts` — No merge conflicts. Owner: agent (merge the target in; rebase a stack or a linear-history repo; regenerate lockfiles with the repo's package manager rather than hand-merging them).
4. `verified` — A fresh verifier started the worktree's isolated dev server on the current head commit, captured the evidence pack (`web_env.py verify --routes <the routes the diff touches>`: light and dark, desktop and mobile, zero `console.error`, zero uncaught page errors, zero failed requests with status >= 400), inspected the screenshots, and recorded the graded verdict with `greenlight.py verify <project> <iid> auto --score ... --grade-file <grade_file> --evidence <evidence>`, with a `--quality` for each quality it checked (bugs, reliability, security, speed, design, clean code, UX).
5. `ready` — Not a draft. Owner: greenlight, unless the goal says to keep it as a draft. Then ask the user.
6. `threads` — No unresolved review threads. Owner: agent (verify, then fix or reply, and resolve).
7. `approved` — The required approvals are in. Owner: reviewers.
8. `merge` — The forge reports it mergeable. Owner: me (asks you first by default; opt in with `auto_merge` / `automerge` in `Options:` or `"auto_merge": true` in config.json).

## Rules

- Always run dev servers and Compose stacks through `python3 ~/.claude/skills/greenlight/scripts/web_env.py start` (or `greenlight.py web start`) so each worktree uses its own ports and `COMPOSE_PROJECT_NAME`; never hard-code `localhost:3000` or a fixed host port in config, tests, or Compose files: read `PORT` / `GREENLIGHT_PORT` / `GREENLIGHT_API_PORT` / `GREENLIGHT_DB_PORT` (e.g. `"${GREENLIGHT_PORT:-3000}:3000"`).
- Never write ports into the user's `.env`; `web_env.py env --write` generates the gitignored `.env.greenlight` for tools that read dotenv files.
- Configure what the generic detection can't guess in `.greenlight.json`'s `"web"` block: `start` (a shell string or argv list, with `{port}`, `{api_port}`, `{db_port}`, `{project}` placeholders), `health_url`, `ports`, `routes`, `ready_timeout`, `env`, and `ignore` (regexes for known-noise console text or request URLs).
- Stop what you start: `web_env.py stop` when done, so idle servers don't hold ports and memory; worktree removal runs `web_env.py cleanup` automatically.
- Never claim a web UI change works from a build or unit tests alone: load it in a browser through `web_env.py snap` / `verify`, look at the light and dark, desktop and mobile screenshots, and fix every console, page, and network error the pack reports.
- When fixing a bug that slipped past earlier verification, add a matching trigger to `## Checklist`.

## Checklist

- `**/*.{tsx,jsx,vue,svelte,astro,html,css,scss}` (UI): Run `web_env.py verify --routes <touched routes>`; inspect the light, dark, desktop, and mobile screenshots and confirm zero console, page, and network errors.
- API routes, handlers, or server code: Start the stack with `web_env.py start`, exercise the changed endpoints against `$GREENLIGHT_WEB_URL` / `$GREENLIGHT_API_PORT`, and confirm error paths return the intended status codes.
- `compose.yaml`, `docker-compose.yml`, `Dockerfile*`: Confirm published host ports come from `GREENLIGHT_*_PORT` variables, then `web_env.py start` and `web_env.py stop` cleanly with `docker compose down` under the worktree's project name.
- `package.json`, lockfiles: Reinstall with the repo's package manager and confirm `web_env.py start` reaches a healthy dev server.
- Migrations or seed data: Run them against the worktree's isolated database (`GREENLIGHT_DB_PORT`, `COMPOSE_PROJECT_NAME`), never a shared one.
