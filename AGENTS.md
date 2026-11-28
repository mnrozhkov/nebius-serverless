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

- `src/nebius_serverless/` has feature packages: `core`, `ui`, `jobs`, `endpoints`, `images`, `tasks`, `integrations`.
- Layer rules are enforced by `tests/test_boundaries.py`:
  - `core` and `ui` import no feature package.
  - `images` and `tasks` may use `jobs`. `tasks` may use `images`. `endpoints` uses neither.
  - Integrations import only the package root, `errors` and `tasks.driver`.
  - The task runner that runs inside a job (`tasks/runtime/runner.py`) uses only the standard library.
  - The core never imports or mentions an orchestrator (Prefect and others).
- The public API is pinned in `tests/public_api.json`. The supported imports are listed in `docs/reference/index.md`. A change to the public API updates both.
- Offline tests use fakes (`tests/fakes.py`) through the `transport=` injection. No test calls Nebius.

## How work is organized

- Work targets the branch `release/0.2.0`.
- Each piece of work has a spec. The specs are the source of truth:
  `~/dev/nebius-ai-pm/⚡ serverless-product/06-build/YAPF-1739 Python decorators and SDK/specs/`
  - One folder per phase: `phase-1-…` to `phase-4-…`, plus `decorators/` (not scheduled).
  - Within a phase folder, the number at the start of a file name is the order to implement in.
  - `tasks-specs-index.md` lists the phases, the order, dependencies and status.
  - A spec's `issue:` line gives its GitHub issue, when one exists. File numbers are not issue numbers.
- When a spec has a GitHub issue, the issue body is the same spec. Read all of it before starting.
- GitHub milestones `Phase 1` to `Phase 4` list the same order, once they exist.
- Specs and issues in `decorators/` or labelled `track: decorators` are not scheduled. Don't start them unless asked.

**Picking the next item**
1. Take the lowest phase that isn't done (see the status in `tasks-specs-index.md`).
2. Go through its spec files in number order. Skip specs whose issue is closed or whose status says done.
3. Take the first one whose dependencies ("Depends on") are all done.
4. If the next one is blocked, stop and say what blocks it.

**Until 0.2.0 is released: no push, no PR** (decided 28 Nov 2026)
- Work on the local `release/0.2.0`, one commit per spec, in the phase order. Don't create branches from `origin`: it is behind.
- Don't push and don't open PRs until phase 2 is done and the maintainer says so. Then push `release/0.2.0` and open one PR to `main`, as the phase 2 plan says (`specs/phase-2-no-duplicate-jobs-and-release/PLAN-phase-2.md`).
- Put what a PR body would hold in the commit message: the acceptance criteria as a checklist, the live-check steps for the maintainer, and any proposal the code shows doesn't work.
- This overrides the branch and PR rules below and steps 4 and 7 of "do the next item".

**One issue per branch and PR**
- Branch from `origin/release/0.2.0`. Name it `<issue number>-<short-slug>`, or `<short-slug>` when the spec has no issue.
- Open the PR against `release/0.2.0`. When there is an issue, the body starts with `Closes #<number>`.
- The PR body lists the issue's acceptance criteria as a checklist, ticked where done.
- If the issue needs a live check on Nebius, list the exact steps for the maintainer. Don't run them yourself.
- Commit messages follow the history: `feat:`, `fix:`, `docs:`, `test:`, `refactor:`.

**Decisions in issues**
- Issue bodies mark what is **agreed** and what is **proposed**.
- Implement agreed decisions as written.
- Follow proposals too, but list in the PR any place where the code shows a proposal doesn't work.
- Don't settle an issue's open questions silently. Ask, or put them in the PR body.

## When asked to "do the next item" or "do the next issue"

1. Find the item with "Picking the next item" above. If the request names a spec or an issue number, use that one.
   - `gh issue view <n> --repo mnrozhkov/nebius-serverless --json number,title,state,body` reads an issue.
2. Read the whole spec, or the issue body.
3. Reply with the issue number and title, a plan of at most 8 lines, and the open questions that affect the code. Wait for an OK.
4. `git fetch origin`, then create the branch from `origin/release/0.2.0`.
5. Implement with tests. Run every check above and fix until all pass.
6. Commit. Show the diff summary and the check results. Wait for an OK.
7. Push and open the PR as described above.

## Rules

- **No compatibility with 0.1.0.** Decided 27 Nov 2026. Remove or rename old APIs. Don't add aliases or deprecation warnings.
- **Never start billed work.** Don't create real jobs, endpoints, images or buckets on Nebius without the maintainer's explicit OK in the conversation. That includes "quick checks" with the CLI or a script.
- **Secrets stay out of output.** Env values, tokens and keys never appear in logs, `repr`, dry-run output, error messages or tests.
- **Docs and examples change with the code.** README snippets and examples are tested (`tests/test_readme_links.py`, `tests/test_example_scripts.py`, `tests/test_examples_hygiene.py`).
- **Keep the existing style.** Docs use short, plain sentences. Error messages say what happened and what to do next (`recovery=`).
- Ask before adding a dependency, unless the issue names it.
