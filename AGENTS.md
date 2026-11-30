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

- Work targets `main`.
- Work is tracked in GitHub issues, grouped in milestones. A milestone is a release: its title is the version (`v0.3.0`), and its description gives the theme and the issues in build order.
- Issues without a milestone are the backlog. Issues labelled `track: decorators` are not scheduled. Don't start either unless asked.
- The issue body is the spec: problem, proposal, acceptance criteria, notes. Read all of it, and its comments, before starting.

**Labels**
- `type:` feature, bug, docs or chore. It sets the commit prefix: `feat:`, `fix:`, `docs:`, and `chore:`, `refactor:`, `test:` or `ci:` for chores.
- `area:` the part of the library: jobs, endpoints, tasks, images, core, ops, integrations. `area: docs` is the docs site as a whole: navigation, search, build.
- `priority:` critical, must-have, should-have, nice-to-have.
- `breaking`: the PR body has an "Upgrading" note with the old and the new call.
- `needs: decision`: don't start. Ask the maintainer.
- `needs: live-check`: the PR lists the exact steps for the maintainer. Don't run them yourself.
- `blocked`: don't start. The reason is in a comment.

**Picking the next item**
1. Take the open milestone with the lowest version.
2. Take the first open issue in its order whose dependencies ("after #n", "Depends on #n") are closed and that has no `needs: decision` or `blocked` label.
3. If none can start, stop and say what blocks each one.
4. An issue too thin to build from: ask, or comment on the issue. Don't guess.

**One issue per branch and PR**
- Branch from `origin/main`. Name it `<issue number>-<short-slug>`.
- Open the PR against `main`. The body starts with `Closes #<number>` and lists the acceptance criteria as a checklist, ticked where done.
- If the issue needs a live check on Nebius, list the exact steps for the maintainer. Don't run them yourself.
- Commit messages follow the history: `feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `ci:`, `chore:`.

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

## When asked to release a milestone

1. Check: no open `priority: critical` or `priority: must-have` issue in the milestone, and no issue labelled `needs: live-check` or `needs: decision`. Otherwise stop and list them. Ask which other open issues move to the next milestone.
2. Branch `release/vX.Y.Z` from `origin/main`. Set `[project].version` in `pyproject.toml`, then run `uv lock` without `--upgrade`.
3. Add `.github/release-notes/vX.Y.Z.md` from the milestone's closed issues: highlights, fixes, and an "Upgrading" table for `breaking` issues. Update `docs/whats-new.md`.
4. Run every check, and `mkdocs build --strict`. Commit `chore: release vX.Y.Z`. Show the notes and wait for an OK. Push and open the PR. No `Closes`.
5. After the maintainer merges it: show the tag commands and wait for an OK. Tag `origin/main` and push the tag. The Publish workflow does the rest. Its PyPI step waits for the maintainer's approval.
6. Never move a tag after PyPI has the version. Release the next patch instead.
7. When the GitHub Release exists, close the milestone.

## Rules

- **No compatibility with 0.1.0.** Decided 27 Nov 2026. Remove or rename old APIs. Don't add aliases or deprecation warnings.
- **Never start billed work.** Don't create real jobs, endpoints, images or buckets on Nebius without the maintainer's explicit OK in the conversation. That includes "quick checks" with the CLI or a script.
- **Secrets stay out of output.** Env values, tokens and keys never appear in logs, `repr`, dry-run output, error messages or tests.
- **Docs and examples change with the code.** README snippets and examples are tested (`tests/test_readme_links.py`, `tests/test_example_scripts.py`, `tests/test_examples_hygiene.py`).
- **Keep the existing style.** Docs use short, plain sentences. Error messages say what happened and what to do next (`recovery=`).
- Ask before adding a dependency, unless the issue names it.
- A release PR adds `.github/release-notes/vX.Y.Z.md`. The publish workflow fails without it and uses it as the GitHub Release notes.
