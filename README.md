<p align="center">
  <img src="icons/studyloop-banner.png" alt="StudyLoop — an agentic study platform for AuDHD minds" width="100%">
</p>

# StudyLoop

StudyLoop is a local-first study companion for people who learn better by doing,
explaining, and being asked the next useful question. It pairs a browser workspace
with AI mentors such as Kiro, keeps track of where you left off, and turns real
practice into evidence you can revisit.

**[www.studyloop.dev](https://www.studyloop.dev/)** — what StudyLoop is, who it is
for, and what it honestly cannot do yet.

![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)
![License MIT](https://img.shields.io/badge/license-MIT-green)
![CI](https://github.com/NetDevAutomate/StudyLoop/actions/workflows/ci.yml/badge.svg)

<p align="center">
  <img src="docs/images/studyloop-kiro-demo.gif" alt="StudyLoop Study Session and Body Double modes using Kiro as the mentor" width="960">
</p>

<p align="center"><em>A real StudyLoop session with live Kiro responses; the topic and learner reply were supplied when recording.</em></p>

## Project status

Development is ad hoc for the foreseeable future, for personal reasons. Expect
updates to arrive irregularly, and replies to issues and pull requests to take a
while. The project is not abandoned.

Work is in progress to improve session monitoring: how study and coding sessions
are captured, searched and synced between machines. It will be integrated into
StudyLoop once it is finished.

## What studying with it feels like

- **Study Session** gives you a live mentor that asks short Socratic questions,
  adapts to your energy, and leaves space for you to reason.
- **Body Double** gives you a calm workspace, a visible timer, and an agent beside
  you while you work through one task.
- **Today, flashcards, and quizzes** help you return to useful work without having
  to reconstruct the whole plan in your head.
- **Sessions and teach-backs** preserve what you actually practised. Notes can add
  context, but they are optional and are not treated as proof that something was
  learned.

| Study Session | Body Double |
| --- | --- |
| ![A Kiro mentor asking a learner about Python decorators in Study Session](docs/images/studyloop-study-session.png) | ![A focused Python decorators Body Double session with Kiro](docs/images/studyloop-body-double.png) |

StudyLoop was built by a neurodivergent learner moving from networking into data
engineering. Its AuDHD support is part of the workflow: smaller starting steps,
energy-aware pacing, visible closure, a parking lot for tangents, and prompts that
challenge without shaming.

## Is it for me?

You do not need to be a software developer to use the study workspace. You do need
someone comfortable with a terminal for the current source installation, plus at
least one supported AI command-line agent. If that setup is unfamiliar, the
[step-by-step setup guide](docs/setup-guide.md) is the best place to start—and
reports about confusing instructions are genuinely useful contributions.

The current release is best suited to:

- self-directed learners who want an active study partner rather than an answer bot;
- AuDHD learners who benefit from low-friction starts and explicit session endings;
- technical learners using Kiro CLI, Codex, Claude Code, OpenCode, pi, Grok Build, or Antigravity CLI;
- contributors interested in learning tools, accessibility, documentation, or Python.

## Try one study session

StudyLoop currently installs from source on macOS or Linux. Python 3.12 or
3.13 (both tested in CI): the installer defaults to 3.12 through
`.python-version` and downloads it with uv if needed; set
`UV_PYTHON=3.13 ./scripts/install.sh` to choose another. 3.14 installs but is
checked only by the nightly install job; the installer refuses anything else.

```bash
git clone https://github.com/NetDevAutomate/StudyLoop.git studyloop
cd studyloop
./scripts/install.sh
studyloop setup
studyloop doctor --fix
studyloop web
```

Open the URL printed in the terminal, choose **Study Session**, enter a topic,
select your installed agent, and start. The browser workspace runs locally; your
study database, plans, and generated materials stay on your machine unless you
choose to sync or export them. The selected AI agent may still send conversation
content to its own model provider; its privacy and billing terms apply.

Prefer the terminal? Start the same kind of session with:

```bash
studyloop study "Python decorators" --energy 6
```

Follow [Your First Week](docs/first-week.md) for a gentle path through study,
review, and session history.

For the session-memory reliability candidate, see
[conversation memory, repair and sync](docs/session-memory.md). The guide covers
recovering missing local transcripts and the limits of sharing a database;
release acceptance is still pending.

## Common tasks

Each command below works from a terminal once `./scripts/install.sh` has finished.
The [CLI reference](docs/cli-reference.md) has every command and flag.

Ask for one next study action that fits the energy and time you have:

```bash
studyloop now --energy low --time 15
```

See what is due for spaced-repetition review:

```bash
studyloop review
```

Close the day with one win, one thing to repair, one due item and one next action:

```bash
studyloop recap today
```

Search your past agent conversations, across every supported harness:

```bash
session-query search "python decorators"
```

Check the local session database and whether a sync is running:

```bash
session-sync status
```

Install or refresh the mentor definitions for one harness:

```bash
studyloop install agents --tool codex
```

See what an uninstall would remove, without changing anything:

```bash
studyloop uninstall --dry-run
```

## How it fits together

StudyLoop is two Python packages in one repository. `studyloop` is the study
application: the `studyloop` command, the local web server and browser workspace,
an MCP server that lets a mentor read and record your study state, and the
installer that puts mentor definitions into each supported agent CLI.
`agent-session-tools` is the session memory: it exports conversations from those
agent CLIs into one local SQLite database, searches them, and can replicate them
between your own machines over SSH or through an optional PostgreSQL hub. The
[architecture overview](docs/architecture.md) draws this at the C4 system-context,
container and component levels.

## Project layout

| Path | What it holds |
| --- | --- |
| `packages/studyloop/` | The study application: CLI, web server and browser app, MCP server, agent installer, and its tests |
| `packages/agent-session-tools/` | Session export, search, sync, repair and the session-memory MCP server, and its tests |
| `agents/` | Mentor definitions, shared prompts and MCP configuration that `studyloop install agents` installs |
| `skills/` | The `studyloop-study-notes` skill, installable on its own |
| `docs/` | The documentation site (`mkdocs.yml`), architecture decision records in `docs/adr/`, and architecture records in `docs/architecture/` |
| `openspec/` | Behaviour specifications and the change proposals that amend them |
| `scripts/` | Install, release and maintainer scripts; `scripts/install.sh` is the install entry point |
| `docker/` | Compose files for the optional PostgreSQL hub and the Kokoro voice server |
| `playwright/` | A hermetic local server for interactive browser testing |
| `releases/` | Release notes for each tagged version |
| `icons/` | Brand artwork and the sources of the web app's icons |
| `Justfile` | Task runner; `just preflight` is the gate a change must pass |

## What is ready—and what is not

StudyLoop is an early open-source release, so the boundaries are worth making
clear:

- installation is from a Git checkout; there is no current PyPI or Homebrew release;
- the Web UI is built for laptop and tablet layouts. Phone widths get a usable
  bottom tab bar rather than a broken one, but a phone is not a supported layout
  and no journey is tested at that size;
- the Web UI needs the local StudyLoop server and does not work offline;
- voice uses a configured Kokoro-compatible server, then falls back to operating
  system voices when available;
- study plans can be created in the Web UI form, the CLI, or through the agent-led
  architect interview (Web UI, CLI, or MCP); an active plan biases the next-action
  recommendation but is never bound to a live study session;
- practice-task generation and verification are currently CLI workflows.

Those limits are tracked openly in the [roadmap](docs/roadmap.md). If one blocks
you, an issue describing the real workflow is more helpful than a feature wishlist
without context.

## Help shape StudyLoop

Contributions do not have to be code. Clear bug reports, setup notes, accessibility
feedback, screenshots, documentation fixes, and descriptions of where a study flow
became overwhelming are all welcome.

For code changes, small pull requests with a focused test are easiest to review.
The [contributing guide](CONTRIBUTING.md) covers the development setup, checks, and
pull request process.

- [Open an issue](https://github.com/NetDevAutomate/StudyLoop/issues)
- [Browse pull requests](https://github.com/NetDevAutomate/StudyLoop/pulls)
- [Read the contribution guide](CONTRIBUTING.md)

## Guides

The project website, [www.studyloop.dev](https://www.studyloop.dev/), is the
shortest way to decide whether StudyLoop suits you. The guides below are the
detail.

- [Setup Guide](docs/setup-guide.md) — install and configure the current release
- [Your First Week](docs/first-week.md) — reach a useful first routine gradually
- [Web UI Guide](docs/web-ui-guide.md) — Study Session, Body Double, review, and access
- [Study Plans](docs/study-plans.md) — create and use plans without over-planning
- [Content Pipeline](docs/content-pipeline.md) — make local cards and practice material
- [Troubleshooting](docs/troubleshooting.md) — recover from common setup problems
- [CLI Reference](docs/cli-reference.md) — complete command details
- [AuDHD Learning Philosophy](docs/audhd-learning-philosophy.md) — why the workflow is designed this way

## License and acknowledgements

MIT — see [LICENSE](LICENSE). Participation is covered by the
[Code of Conduct](CODE_OF_CONDUCT.md); report a security concern privately as
[SECURITY.md](SECURITY.md) describes. Changes are recorded in the
[changelog](CHANGELOG.md).

StudyLoop's study-plan shape (mission first, learning records kept like
decision records, primary sources over recalled knowledge) is adapted from
Matt Pocock's [`teach` skill](https://github.com/mattpocock/skills/tree/main/skills/productivity/teach),
published under the MIT License, Copyright (c) 2026 Matt Pocock. The ideas
were re-implemented rather than copied; his copyright notice and the MIT
permission notice are kept in [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)
so they travel with any portion that is ever reused verbatim.

Vendored fonts and JavaScript libraries, with their licences, are listed in the
same file.
