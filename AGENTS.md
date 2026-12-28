# AGENTS.md

Instructions for coding agents (Claude Code, Cursor) working in this repository.

`nebius-serverless` is an unofficial Python client for Nebius Serverless AI: jobs, endpoints, images and tasks.
Import name: `nebius_serverless`, used as `ns`.
Python 3.10 or later. Development uses 3.12 (`.python-version`).

## Checks

Run all of them before every commit you propose. CI runs the same on Python 3.10 and 3.12.

```bash
uv sync --locked
uv run ruff check src tests examples
uv run pytest -q
uv run mypy src/nebius_serverless tests/typing --ignore-missing-imports \
  --exclude '/(output|profile|sdk_transport)\.py$'
```

When you change `docs/` or `mkdocs.yml`:

```bash
uv sync --locked --only-group docs
uv run --no-sync mkdocs build --strict
```

## Code layout

- `src/nebius_serverless/` has feature packages: `core`, `ui`, `jobs`, `endpoints`, `images`, `secrets`, `tasks`, `integrations`.
- Layer rules are enforced by `tests/test_boundaries.py`:
  - `core` and `ui` import no feature package.
  - `images` and `tasks` may use `jobs`. `tasks` may use `images` and `secrets`. `endpoints` and `secrets` use none of them.
  - Integrations import only the package root, `errors` and `tasks.driver`.
  - The task runner that runs inside a job (`tasks/runtime/runner.py`) uses only the standard library.
  - The core never imports or mentions an orchestrator (Prefect and others).
- The public API is pinned in `tests/public_api.json`. The supported imports are listed in `docs/reference/index.md`. A change to the public API updates both.
- Offline tests use fakes (`tests/fakes.py`) through the `transport=` injection. No test calls Nebius.

## How work is organized

- Work targets `main`.
- Work is tracked in GitHub issues. Each phase is a milestone (`Phase 1`, `Phase 2`, ...). Its description lists the issues in the order to build them.
- The issue body is the spec: problem, proposal, acceptance criteria, notes. Read all of it, and its comments, before starting.
- Issues labelled `track: decorators` are not scheduled. Don't start them unless asked.

**Picking the next item**
1. Take the lowest open milestone.
2. Take the first open issue in its order whose dependencies ("Depends on #n") are closed.
3. If it is blocked, stop and say what blocks it.
4. An issue too thin to build from: ask, or comment on the issue. Don't guess.

**One issue per branch and PR**
- Branch from `origin/main`. Name it `<issue number>-<short-slug>`.
- Open the PR against `main`. The body starts with `Closes #<number>` and lists the acceptance criteria as a checklist, ticked where done.
- If the issue needs a live check on Nebius, list the exact steps for the maintainer. Don't run them yourself.
- Commit messages follow the history: `feat:`, `fix:`, `docs:`, `test:`, `refactor:`.

**Decisions in issues**
- Implement what the issue states.
- Where the code shows that part of an issue doesn't work, say so in the PR body.
- Don't settle an issue's open questions silently. Ask, or put them in the PR body.

## When asked to "do the next item" or "do the next issue"

1. Find the item with "Picking the next item" above, or the issue named in the request: `gh issue view <n> --repo mnrozhkov/nebius-serverless --comments`.
2. Reply with the issue number and title, a plan of at most 8 lines, and the open questions that affect the code. Wait for an OK.
3. `git fetch origin`, then create the branch from `origin/main`.
4. Implement with tests. Run every check above and fix until all pass.
5. Commit. Show the diff summary and the check results. Wait for an OK.
6. Push and open the PR as described above.

## Rules

- **No compatibility with 0.1.0.** Decided 27 Nov 2026. Remove or rename old APIs. Don't add aliases or deprecation warnings.
- **Never start billed work.** Don't create real jobs, endpoints, images or buckets on Nebius without the maintainer's explicit OK in the conversation. That includes "quick checks" with the CLI or a script.
- **Secrets stay out of output.** Env values, tokens and keys never appear in logs, `repr`, dry-run output, error messages or tests.
- **Docs and examples change with the code.** README snippets and examples are tested (`tests/test_readme_links.py`, `tests/test_example_scripts.py`, `tests/test_examples_hygiene.py`).
- **Keep the existing style.** Docs use short, plain sentences. Error messages say what happened and what to do next (`recovery=`).
- Ask before adding a dependency, unless the issue names it.
- A release PR adds `.github/release-notes/vX.Y.Z.md`. The publish workflow fails without it and uses it as the GitHub Release notes.
