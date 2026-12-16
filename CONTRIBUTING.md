# Contributing to StudyLoop

Thank you for helping improve an AuDHD-aware learning tool. The full contributor guide lives in the
documentation: **[docs/contributing.md](docs/contributing.md)**. It covers the development environment,
repository layout, how changes are made and tested, CI, documentation standards, the changelog, pull
requests, issues, prioritisation, AI usage and models through a LiteLLM gateway, and security.

The short version:

First contribution? Start with the [fork-to-PR walkthrough](docs/contributing.md#your-first-contribution),
then use the [code map](docs/contributor-code-map.md) and
[testing cookbook with runnable examples](docs/contributor-testing.md).
For topic-specific integrations, read the [optional-module proposal](docs/contributor-modules.md);
it is a design discussion, not an available plugin API.

```bash
git clone https://github.com/NetDevAutomate/StudyLoop.git studyloop
cd studyloop
uv sync --all-packages --all-extras
uv run playwright install chromium
uv run pre-commit install
just preflight
```

- Branch from `main` with a `feat/`, `fix/`, `docs/` or `test/` prefix; never `lane/`.
- Tests first; docs and changelog in the same change; `just preflight` green before you push.
- Run one test file while you work: `uv run --group dev pytest packages/studyloop/tests/test_docs_drift.py -q`.
- Commit subjects and pull-request titles use the Conventional Commits form,
  `<type>(<scope>): <imperative description>`, with `feat`, `fix`, `docs`, `test`, `chore` or `ci`:
  see [Raising a Pull Request](docs/contributor-pull-requests.md).
- Each user-visible change gets one learner-facing line under `[Unreleased]` in `CHANGELOG.md`:
  see [Changelog Process](docs/contributor-changelog.md).
- Never include credentials, session transcripts, personal hostnames or unredacted local configuration in
  issues, fixtures, screenshots or logs.
- Conduct: [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) (Contributor Covenant 2.1).
- Licensing: contributions are accepted under the repository's [MIT License](LICENSE)
  (inbound = outbound; no CLA, no DCO).
- Security concerns go through [GitHub's private advisory form](https://github.com/NetDevAutomate/StudyLoop/security/advisories/new), never a public issue.

StudyLoop is a pre-1.0 pre-release with seven first-party mentor harnesses (Kiro CLI, Codex, Claude Code and pi are
core; OpenCode, Grok Build and Antigravity CLI are preview). Proposals for another harness start with an issue, not a pull request.
