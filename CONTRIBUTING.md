# Contributing

## Development

```bash
uv sync
uv run foresto --version
uv build
```

The website under `site/` is an Astro site. Preview it locally with `cd site && npm ci && npm run dev`.

Activate the git hooks once per clone (uv has no `prepare` script equivalent):

```bash
git config core.hooksPath .githooks
```

`pre-push` rejects any direct push to `main` (create, update, or delete) — `main` accepts PR merges only. The server-side `Main Branch Protection` ruleset enforces the same and requires one approving review, so the repository owner merges with `gh pr merge --squash --admin`.

## Pull Requests

- Keep each PR to a single change.
- Use [Conventional Commits](https://www.conventionalcommits.org/) for the title, e.g. `fix: ...` or `feat: ...`. release-please derives the next version from them (`feat` bumps the minor, `fix` the patch, `!` or a `BREAKING CHANGE:` footer the major), so do not bump `version` by hand.
- Update `README.md` when user-facing behavior changes.
- Confirm `uv build` succeeds and `uv run foresto --version` prints the version in `pyproject.toml` before requesting a review.
- When `site/` changes, `cd site && npm ci && npm run build` succeeds (Node 24 or later).

## Releasing

Releases are automated by [release-please](https://github.com/googleapis/release-please) through the `release.yml` workflow. Every push to `main` opens or updates a `chore(main): release X.Y.Z` pull request that updates `pyproject.toml`, `uv.lock` and `.release-please-manifest.json`.

1. Register the pending publisher on PyPI once: repository `j4rviscmd/foresto`, workflow `release.yml`, environment `pypi`.
2. Merge the release pull request. release-please tags the commit and creates the GitHub release, then the workflow builds the package and publishes it to PyPI with Trusted Publishing. No API token is needed.
