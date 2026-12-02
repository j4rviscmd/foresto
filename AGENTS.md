# AGENTS.md

Guidance for coding agents. Human-facing detail lives in [CONTRIBUTING.md](CONTRIBUTING.md); this file restates only what an agent must not get wrong.

## What this is

`foresto` is a Python CLI (3.11+, single runtime dependency `psutil`) that creates isolated git worktree copies of a project for parallel AI-assisted development. Subcommands: `start`, `finish`, `list`.

## Layout

- `src/foresto/cli.py` — argparse parser and `main()`, which dispatches to the `cmd_*` functions in `core`.
- `src/foresto/core.py` — all behavior. Every failure path goes through `_error(msg, code)`: `error: <msg>` on stderr, process exits with the documented code.
- `src/foresto/config.py` — `.foresto.toml` loading (`load_config`, `Config`, `StepConfig`, `SharePatterns`); invalid configuration exits with `13`.
- `.github/workflows/` — CI/CD (see below).
- `site/` — project website: a static Astro page. `npm run build` inside it writes `site/dist/`.
- `.githooks/pre-push` — rejects any direct push to `main`.

## Commands

```bash
uv sync                              # install
uv run foresto --version             # must print the version in pyproject.toml
uv run ruff check .                  # lint
uv run ruff format --check .         # format
uv build                             # sdist + wheel
cd site && npm ci && npm run build   # build the website
git config core.hooksPath .githooks  # once per clone
```

## Verification

There is no test suite; CI is the only automated gate and runs the same checks as the commands above, so run them all before requesting a review. For behavior changes, also exercise the affected subcommand on a throwaway git repository — `finish` deletes branches and directories, so never try it on a checkout you cannot afford to lose.

## CI/CD

All workflows live in `.github/workflows/` and run on `ubuntu-latest` only. Dependabot opens monthly update PRs for GitHub Actions, Python dependencies and the npm dependencies under `site/`.

| Workflow | Runs on | Purpose |
| --- | --- | --- |
| `ci.yml` | PR, push to `main` | `uv sync --locked`, `ruff check`, `ruff format --check`, `uv build`, and a smoke check that `--version` matches `pyproject.toml` |
| `codeql.yml` | PR, push to `main`, weekly | Static analysis of Python and of the workflows themselves (`actions` language) |
| `gitleaks.yml` | PR, push to `main`, daily | Secret scan of the pushed range (full history on schedule); fails the PR and comments when it finds a leak |
| `release.yml` | push to `main` | release-please release PR and PyPI publish (see Releases) |
| `add-to-project.yml` | issue opened | Adds the issue to the project board |
| `pages.yml` | PR and push to `main` touching `site/` or this workflow, manual | Builds `site/` with Astro and deploys it to GitHub Pages. Pull requests only build. |

CodeQL and gitleaks are skipped on the `release-please--branches--main` branch.

### Releases

Fully automated by release-please. Never tag, create a GitHub release, or edit the version in `pyproject.toml`, `uv.lock` or `.release-please-manifest.json` by hand.

1. A push to `main` that contains at least one release-worthy commit opens or updates a `chore(main): release X.Y.Z` pull request listing those commits.
2. PRs are squash-merged, so each merged PR title becomes the commit message. Its Conventional Commits type decides whether a release happens and how far it bumps:

   | Commit type | Effect |
   | --- | --- |
   | `!` or a `BREAKING CHANGE:` footer (any type) | major |
   | `feat` | minor |
   | `fix`, `perf`, `docs`, `deps`, `revert` | patch |
   | `chore`, `ci`, `refactor`, `test`, `build`, `style` | no release PR |

3. Merging the release PR tags the commit, creates the GitHub release with the notes, and publishes to PyPI through Trusted Publishing (environment `pypi`, no API token). `skip-changelog` is set, so release notes live only on the GitHub release — there is no `CHANGELOG.md` to maintain.

### Editing workflows

- Pin every action to a commit SHA with a `# vX.Y.Z` comment, as the existing workflows do.
- Give each job the least `permissions:` it needs, and check out with `persist-credentials: false` unless the job must push.

## Rules

- One PR, one change. Issues, PRs and commits are written in English (`.language`).
- Keep `README.md` in sync with user-facing behavior: commands, options, configuration keys and the exit-code table. A new exit code gets a new table row and must never reuse an existing number.
- stdout is a machine-readable contract: `start` prints only the worktree path, `list` only names. Everything else, including progress, goes to stderr.
- Windows, macOS and Linux are all supported, but CI runs Linux only. `core.py` imports `psutil` optionally and has Windows-only paths (symlink fallback, locked-file detection) that no workflow exercises — keep them intact.
- Keep the runtime dependency list at `psutil`; prefer the standard library for anything new. Run `uv lock` after touching dependencies (CI syncs with `--locked`).
- Keep `site/` in step with `README.md` when commands, options or configuration keys change.
