# CLI Reference

## studyloop

Study pipeline management — content, review, sessions, and tracking.

```bash
# Study sessions (tmux + AI agent + Textual sidebar)
studyloop study "topic" --energy 7        # Full tmux environment in one command
studyloop study "topic" --mode co-study   # Co-study mode (user drives)
studyloop study --resume                  # Reattach to existing session
studyloop study --end                     # End session cleanly
studyloop study "topic" --web             # Also start web dashboard
studyloop park QUESTION [-t TOPIC]        # Park tangential topic

# Low-level session commands (used internally by study)
studyloop session start -t TOPIC -e 7    # Start session (DB + IPC files)
studyloop session status                  # Timer, topics, parking lot
studyloop session end [-n NOTES]          # End session, show summary
studyloop session effectiveness           # Persona effectiveness metrics

# Content pipeline
studyloop content split SOURCE            # Split PDF by chapters
studyloop content generate-cards DIR --course COURSE # Local quiz/flashcard JSON
studyloop content generate-practice DIR --course COURSE # Local hands-on practice JSON
studyloop content discover                # Preview configured study sources
studyloop content ingest --dry-run        # Plan source ingest
studyloop content import-review DIR --course COURSE  # Import existing JSON artefacts
studyloop content process SOURCE          # Legacy optional NotebookLM upload path
studyloop content from-obsidian DIR       # Legacy optional NotebookLM path
studyloop content index                   # Build/refresh the fast content index
studyloop content index --force           # Full re-index (ignore mtimes)

# Content pipeline -- NotebookLM podcast-syllabus subcommands (legacy, optional)
studyloop content syllabus -n NOTEBOOK_ID # Generate a podcast syllabus, save as a plan
studyloop content generate -n NOTEBOOK_ID -c "1-3" # Generate audio/video overviews for a chapter range
studyloop content autopilot               # Generate the next pending syllabus episode
studyloop content status                  # Show syllabus progress for chunked generation
studyloop content list                    # List notebooks, or sources within a notebook
studyloop content download -n NOTEBOOK_ID # Download audio/video artifacts from a notebook
studyloop content delete -n NOTEBOOK_ID --yes # Delete a notebook and all its contents

# Sync & topics
studyloop sync [TOPIC] --all --dry-run    # Legacy optional notebook sync
studyloop status [TOPIC]                  # Show sync status
studyloop topics                          # List configured topics
studyloop topic NAME [-s STATUS] [-n NOTE] # Log a topic to the session activity feed (used by AI agents)
studyloop audio TOPIC                     # Legacy optional audio overview
studyloop dedup [TOPIC] --all --dry-run   # Remove duplicate notebook sources

# Review
studyloop now                            # Recommend one next study action
studyloop now --energy low --time 15     # Smaller, lower-switching recommendation
studyloop now --modality hands-on --interleave adaptive
studyloop chat-note NOTE.md --mode recall      # Build a Socratic context pack
studyloop chat-note NOTE.md --mode diagram --voice
studyloop practice verify TASKS.json --task 1 --notes "what passed"
studyloop practice verify TASKS.json --task 1 --run-command --yes --workdir . --timeout 120
studyloop recap today                    # One win, repair target, due item, next action
studyloop recap today --speak            # Speak through study-speak
studyloop recap today --audio-file recap.wav
studyloop mastery graph --topic python   # Mermaid concept graph
studyloop mastery graph --topic python --format json
studyloop mastery weak-links --topic python
studyloop review                          # Check spaced repetition due dates
studyloop review --interleave adaptive --energy medium
studyloop progress                        # Summarize local course progress
studyloop progress --course python        # Summarize one course
studyloop progress --json                 # Machine-readable progress summary
studyloop progress CONCEPT -t TOPIC -c confident # Record concept confidence
studyloop teachback CONCEPT -t TOPIC --score 3,3,4,3,2 --type structured
studyloop teachback-history CONCEPT [-t TOPIC]
studyloop struggles --days 30             # Find recurring struggle topics
studyloop wins --days 30                  # Concepts mastered / confident (AuDHD wins)
studyloop resume                          # Where you left off (last session summary)
studyloop streaks                         # Study streak and consistency stats
studyloop backlog list                    # Pending study backlog (parked/struggled/manual)
studyloop bridge list                     # Network→DE (or cross-domain) knowledge bridges
studyloop clean --dry-run                 # Preview orphan tmux/session cleanup
studyloop extract-struggles --incremental --harness kiro --model MODEL_ID

# Study plans
studyloop plan interview                  # Interview questions + evidence-based seed suggestions
studyloop plan new --title TITLE [--why WHY] [--topic T] [--success S] [--milestone M]
studyloop plan new --title TITLE --activate  # Activate on create (refused if incomplete)
studyloop plan list [--status draft|active|paused|complete|abandoned] [--husks] [--json]  # `!` after the status marks an active plan that is not ready; --json rows carry `ready`
studyloop plan repair PLAN_ID [--agent A]  # Launch the architect on an active-but-unready plan with its blockers in the brief (writes nothing itself)
studyloop plan close PLAN_ID [--agent A]   # Launch the architect on a fully-checked plan with the closing review in the brief; status changes only when you agree (a paused/abandoned/draft plan: close or delete, your call)
studyloop plan show PLAN_ID [--markdown] [--json]
studyloop plan status PLAN_ID active      # Change lifecycle state
studyloop plan milestone PLAN_ID INDEX [--done|--undone]  # Toggle or set a milestone
studyloop plan evaluate PLAN_ID [--phase start|mid|end] [--record] [--study-id ID]
studyloop plan reindex                    # Rebuild the plan index in the sessions DB
studyloop plan path                       # Print the plan document directory

# Topic exercises — DEVELOPER PREVIEW (root `--dev` before `exercise` works; `--dev --help` omits it)
studyloop --dev exercise new --topic TOPIC [--plan ID] [--requirement R] [--reference FILE]
studyloop --dev exercise from-milestone PLAN_ID [--index N]  # Draft from a plan milestone
studyloop --dev exercise import PATH            # Import a hand-authored exercise document
studyloop --dev exercise list [--plan ID] [--topic T] [--json]
studyloop --dev exercise show SET_ID [--markdown]      # Learner-safe (answers withheld)
studyloop --dev exercise show SET_ID --with-answers    # Author use only
studyloop --dev exercise review SET_ID [--kind blank_slate|completion|multiple_choice]
studyloop --dev exercise review SET_ID --file ANSWER.py --record  # Score + write confidence
studyloop --dev exercise path                   # Print the exercise document directory

# Focus & retention
studyloop focus                           # Show current focus topics (max 3)
studyloop focus suggest [--days 30]       # Suggest focus from sessions, struggles, config
studyloop focus set "python" "sql window functions"  # Replace focus (1-3 topics)
studyloop focus set TOPIC --no-refocus    # Save focus only, skip the data movement
studyloop focus apply [--days 30] [--dry-run]  # Run/retry the deferred data movement
studyloop focus clear                     # Clear all focus topics
studyloop prune [--days 30]               # Preview trimming old local sessions (dry run)
studyloop prune --days 30 --apply         # Actually delete (only verified-in-full sessions)

# Configuration & health
studyloop setup                           # Interactive setup wizard
studyloop install tools [--repo-root PATH] [--sync|--skip-sync] [--force|--no-force]
                                          # Install global CLI entrypoints from repo
studyloop install agents [--repo-root PATH] [--uninstall]
                                          # Install (or remove) agent definitions for detected tools
studyloop install sweep [--uninstall]     # Schedule session-export every 2 h (launchd / systemd user timer)
studyloop config init                     # Advanced/legacy config initializer
studyloop config show                     # Display current configuration
studyloop self-test                       # Lightweight post-install smoke check
studyloop doctor                          # Full health check
studyloop update                          # Check for available updates
studyloop upgrade [--force]                # Apply all available updates (skip confirmation prompts)

# Backup & restore
studyloop backup [--tag NAME]             # Snapshot DB + config to backups/
studyloop restore                         # List available backups
studyloop restore BACKUP --confirm        # Restore from backup (safety backup first)

# Uninstall
studyloop uninstall --dry-run             # Print what would be removed; change nothing
studyloop uninstall                       # Remove integrations for every harness, then the uv tools; keep data
studyloop uninstall --purge-data          # Also remove config and databases, after a checked copy
studyloop uninstall --backup-db           # Take the checked copy without a purge

# Web
studyloop web [--port PORT] [--bind ADDRESS] [--password SECRET] # Launch study web app (PWA); prints the sign-in address
studyloop web --show-url                  # Print the running session dashboard's sign-in address again
studyloop web --dev                       # Dev mode: swap xterm.js for an alternative renderer
studyloop-mcp [--dev]                     # MCP server exposing studyloop's own tools
```

### Study Sessions

The primary entry point is `studyloop study`, which creates a complete tmux-based study environment:

```bash
studyloop study "Python Decorators" --energy 7          # Socratic mentor session
studyloop study "Spark Internals" --mode co-study       # User-driven co-study
studyloop study "topic" --timer pomodoro                # Override default timer
studyloop study "topic" --agent claude --web            # Explicit agent + web dashboard
studyloop study "topic" --agent codex                  # Explicit Codex CLI session
studyloop study "topic" --bind 100.64.0.5               # Also serve the dashboard on one VPN/LAN address of this machine (implies --web)
studyloop study "topic" --bind 100.64.0.5 --password SECRET  # Explicit Basic-auth password for that address
studyloop study "topic" --lan                           # Deprecated: every interface in cleartext; use --bind
studyloop study "topic" --agent opencode                # Preview OpenCode integration
studyloop study "topic" --agent pi                      # Preview pi integration
studyloop study "topic" --agent antigravity             # Preview Antigravity CLI integration
studyloop study --resume                                # Resume conversation (-r)
studyloop study --end                                   # End session cleanly
studyloop park "How does asyncio compare?"              # Park mid-session
```

Run `studyloop study` without a topic to open the textual picker for body double, topic directory, course vendor, or course.

**What `studyloop study` creates:**
- tmux session with agent pane (left) + Textual sidebar (right)
- AI agent launched with mode-specific persona (clean pane, no visible command)
- Persistent session directory at `~/.config/studyloop/sessions/{name}/` — preserves AI conversation history (`.claude/`, `.kiro/`, etc.)
- Sidebar shows timer, activity feed, counters (keyboard: `p` pause, `r` reset, `Q` end session)
- IPC files for dashboard viewports
- Optional web dashboard at `/session` via `--web`
- `--web` auto-opens a browser at the dashboard's sign-in address (`/session?token=…`): the token is new for each server and is what signs a browser in (ADR-0014). The address is printed before tmux takes the screen; `studyloop web --show-url` prints it again
- `--bind ADDRESS` also serves the dashboard on one IP address this machine has — a Tailscale/VPN address is the recommended one — behind HTTP Basic Auth, and prints that address with the token, the username and the password (implies `--web`). The server also listens on `127.0.0.1`, so `studyloop drill` and the local browser keep working. Wildcards (`0.0.0.0`, `::`) and addresses this machine lacks are refused. Password is auto-generated if not set via `--password` or `lan_password` in config
- `--lan` is deprecated (removed in the next release): every interface, in cleartext; use `--bind ADDRESS`
- `--password SECRET` sets the Basic-auth password for `--bind`/`--lan`

**Session lifecycle:**
- **Start:** `studyloop study "topic"` — creates tmux session, agent, sidebar. Refuses with "A session is already active" only when a prior session's owner is confirmed still alive (its tmux session, or — for a web session — its server process); a claim left behind by a crashed session is reclaimed automatically, with a warning logged naming the stale session, instead of refusing forever.
- **Exit:** quit Claude normally (`/exit`, Ctrl+C) — auto-cleans up tmux, IPC files, switches back to previous session. Session directory preserved.
- **Resume:** `studyloop study --resume` — if tmux alive, reattaches. If ended, rebuilds tmux and passes `-r` to the agent to continue the conversation from history.
- **End explicitly:** `studyloop study --end` or sidebar `Q` — same cleanup as quitting Claude

**Modes:**

| Mode | Flag | Timer default | Agent role |
|------|------|---------------|------------|
| Study | (default) | Elapsed | Socratic mentor drives |
| Co-study | `--mode co-study` | Pomodoro | User drives, agent available |
| Plan architect | `--mode plan-architect` | Elapsed | Interviews, drafts, and evaluates a study plan |

**Low-level session commands** (used internally by `studyloop study`):

```bash
studyloop session start -t "Decorators" -e 7    # Start session record
studyloop session status                         # Show current state
studyloop session end -n "Got through closures"  # End with notes
studyloop session effectiveness                  # Win rate per persona version
studyloop session effectiveness -p abc123...     # Filter by persona hash
```

### Health & Updates

```bash
studyloop self-test                       # Lightweight post-install smoke check
studyloop self-test --json                # JSON output for scripts/agents
studyloop self-test --quiet               # One-line summary
studyloop doctor                          # Full health check (Rich table)
studyloop doctor --json                   # JSON output (for AI agents and CI)
studyloop doctor --quiet                  # One-line summary
studyloop doctor --category core          # Check specific category only
studyloop doctor --category voice         # Check local Kokoro files, afplay, and the Kokoro server
studyloop doctor --fix                    # Apply safe automatic fixes
studyloop update --json                   # Machine-readable update info
studyloop upgrade --dry-run               # Preview what would change
studyloop upgrade --component packages    # Upgrade only packages
studyloop upgrade --component database    # Run DB migrations only
studyloop upgrade --component agents      # Update agent definitions only
```

Use `studyloop self-test` immediately after install when you only need to
confirm the CLI imports, config can be read, the sessions database path is
usable, and the web module imports. It is deliberately lightweight: it does
not run `doctor --fix`, start web servers, contact external services, or write
agent/harness files.

**Exit codes for `studyloop self-test`:**

| Code | Meaning |
|------|---------|
| `0` | All lightweight checks pass |
| `1` | One or more warnings, with no failures |
| `2` | One or more checks failed |

**Exit codes for `studyloop doctor`:**

| Code | Meaning |
|------|---------|
| `0` | All checks pass — installation is healthy |
| `1` | Warnings or failures reported; `--fix` resolves only checks marked auto-fixable — unresolved failures print their own manual remediation |
| `2` | Core failure — a fundamental component is broken (e.g. wrong Python version) |

**Check categories:** `core` (Python, packages, config, tmux), `database` (review DB, sessions DB, `embeddings_alignment`), `config` (Obsidian vault + `.obsidian/` marker, Obsidian export config, review dirs, pandoc, `active_topic_limit`, `unknown_config_keys`, and — when configured — `second_brain`), `deps` (optional packages, `query_encoder_artefact` — the pinned ONNX artefact `session-maint fetch-query-encoder` fetches), `agents` (AI tool definitions), `voice` (local Kokoro model files, `afplay`, and Kokoro-server reachability when configured), `harness` (session-export wiring, `exporter_schema`, `export_freshness`). There is no `updates` category yet — it would only ever report "no release found" until studyloop is actually published somewhere.

### Spaced Repetition Intervals

Review schedule: **1 → 3 → 7 → 14 → 30 days**

`studyloop review` shows what's due based on active learning evidence in `study_progress`, such as recorded concept progress and teach-back scores.

Use `studyloop review --interleave adaptive --energy low|medium|high` when you want review to show the active interleaving mix. Low energy keeps the mix close to current or due repair; medium and high energy allow more transfer and weak-link work.

### Active learning decision loop

`studyloop now` is the shared recommendation engine for the CLI and web API (`GET /api/now`). It returns one primary recommendation and up to two alternates. Each recommendation includes the concept, topic or course, reason, action type, estimated minutes, source, score, and the command to record evidence when done.

```bash
studyloop now
studyloop now --energy low --time 15
studyloop now --modality hands-on --interleave adaptive
studyloop now --json
studyloop now --speak
```

Default ranking is due review first, then struggling or low teach-back score, then active-course continuity, then modality match. Low energy suppresses hard context switching.

With an active study plan the same engine is plan-aware (see [Study Plans](study-plans.md#plan-aware-now)): plan-related work gets a bounded bias within its urgency class, a ready plan's next milestone is suggested when it is within your energy and no gathered candidate represents it, and a milestone above your current energy is deferred with a reason. Repair of a live struggle is deferred the same way at low energy (an older struggle or weak teach-back needs medium; a concept still being learned is never deferred, nor is a due review), and when nothing plan-related fits the day the panel proposes sitting with the plan — its command is the co-study door, `studyloop study "<plan>" --mode co-study`, labelled "Sit with the plan" rather than "Record evidence". The panel names the plan and milestone an action advances and prints one "Deferred for energy" line per deferred milestone and per deferred repair; `--json` adds `active_plans`, `energy_deferred`, `energy_deferred_repairs`, `completion_actions`, `warnings` and per-action `plan_refs` only when each is non-empty, so with no plan, no recorded struggle and nothing deferred the output is unchanged (two things happen without a plan: a struggle-repair action carries its `energy_demand` in `metadata`, and repair above the day's energy is deferred), and a plan that cannot be read shows up as a warning rather than a failure.

`studyloop chat-note` turns one markdown/text note into a compact Socratic context pack. V1 prints or speaks the mentor prompt; it does not run a separate chat backend.

```bash
studyloop chat-note ~/Obsidian/Personal/Study/Python/decorators.md
studyloop chat-note NOTE.md --mode diagram
studyloop chat-note NOTE.md --mode trace --json
```

Modes are `recall`, `diagram`, `trace`, `teachback`, and `repair`. The command validates that the note is inside configured vault/content roots, chunks by headings and code blocks, and ends with a suggested `studyloop progress` or `studyloop teachback` command.

`studyloop practice verify` records an attempt against a generated practice deck. Command verification only runs when `--run-command` is explicit; non-command tasks use notes plus expected-artifact checks as a rubric. Newer generated decks can also carry rubric items, evidence prompts, setup commands, and per-task command timeouts.

A command-verification task's command comes from the practice-deck JSON — possibly LLM-generated — so it is always printed before it runs. With `--run-command`, actually executing it additionally requires `--yes` (needed in non-interactive contexts such as scripts or CI) or an interactive `y` at the prompt; without either, the command is shown but nothing executes and the process exits with status 2.

```bash
studyloop practice verify course-practice.json --task 1 --notes "diagram matched"
studyloop practice verify course-practice.json --task 2 --run-command --yes --workdir . --timeout 120
```

`studyloop recap today` compresses the day into one win, one repair target, one due item, and one next action. `--speak` calls `study-speak`, so the local-Kokoro / Kokoro-server / macOS backend configuration is inherited. `--audio-file` saves the same recap as a local audio file, preferring the Kokoro server when configured and falling back to macOS `say`.

```bash
studyloop recap today
studyloop recap today --json
studyloop recap today --speak
studyloop recap today --audio-file ~/Desktop/studyloop-recap.wav
```

`studyloop mastery` exposes concept dependencies and blockers. The Web UI's
**Mastery** tab uses the same data through `GET /api/mastery/graph` and
`GET /api/mastery/weak-links`; those web endpoints accept `limit` so broad
topics stay fast to render in Mermaid.

```bash
studyloop mastery graph --topic python
studyloop mastery graph --topic python --format json
studyloop mastery weak-links --topic python
```

The graph seeds lightweight concept edges from headings, tags, backlinks, existing concept relations, and knowledge bridges, then renders Mermaid by default.

### Progress

`studyloop progress` has two modes:

- With no concept argument, it summarizes local course progress from `content.base_path` and the review database.
- With a concept argument, it records confidence for a study concept.

```bash
studyloop progress                                  # Course summary table
studyloop progress --course python                  # One course only
studyloop progress --json                           # JSON for scripts/agents
studyloop progress "list comprehensions" \
  --topic python \
  --confidence confident                           # Record concept confidence
```

The summary includes local source count, unique review cards, due cards, mastered cards, review sessions, and review accuracy. Course filtering uses the course slug, such as `python` or `data-engineering`.

### Wins, resume, and streaks (AuDHD progress)

These commands surface progress without opening the Web UI. Shipped mentor
definitions run the relevant checks at session start.

```bash
studyloop wins                    # Progress overview + recent mastered/confident concepts
studyloop wins --days 14          # Wins in the last N days (default 30)

studyloop resume                  # Last session source, topics, in-progress concepts, streak

studyloop streaks                 # Current/longest streak, weekly sessions, energy patterns
```

`studyloop resume` is **not** the same as `studyloop study --resume`: the latter reattaches a tmux/agent session; `studyloop resume` prints a text summary from session history.

### Struggles and extraction

```bash
studyloop struggles --days 30     # Topics mentioned in 3+ sessions (table)

studyloop extract-struggles --incremental --harness kiro --model MODEL_ID
studyloop extract-struggles --incremental --session-id ID --model MODEL_ID
studyloop extract-struggles --full --harness codex --model MODEL_ID
studyloop extract-struggles --dry-run --harness claude --model MODEL_ID
```

Extraction always calls the explicitly selected live Bedrock model. You can set
`STUDYLOOP_EXTRACTOR_MODEL` instead of repeating `--model`. There is no fixture
or fallback backend: missing model access fails without writing progress rows.
Latest-session and full-history runs require `--harness`; an explicit session ID
does not scan unrelated coding history.

### Study backlog

Cross-session backlog over parked topics, detected struggles, and manual entries (`parked_topics` store). Distinct from `studyloop topics`, which lists **configured course topics** in `config.yaml`.

```bash
studyloop backlog list
studyloop backlog list --tech Python --source struggled
studyloop backlog list --all                         # Include resolved/dismissed

studyloop backlog add "Python decorators" --tech Python --note "After Ch. 4"
studyloop backlog resolve 42

studyloop backlog suggest
studyloop backlog suggest --limit 5 --topic "Python Patterns"
```

Mid-session parking uses `studyloop park` (writes to the same backlog with source `parked`).

### Study plans

Structured, evaluable plans: a mission, topics, success criteria, and milestones. Plans live as Markdown documents (`studyloop plan path`) with a derived index in the sessions DB, so a plan is readable and editable outside the tool.

```bash
studyloop plan interview                  # What to ask, plus evidence-based seed suggestions
studyloop plan new --title "SQL window functions" \
  --why "Stop guessing at analytic queries" \
  --topic "sql" --success "Explain PARTITION BY unprompted" \
  --milestone "Frames (concepts: window frame, rows vs range)" \
  --target-date 2026-10-01 --energy-floor 4
studyloop plan list --status active
studyloop plan show PLAN_ID --markdown
studyloop plan milestone PLAN_ID 0 --done
studyloop plan evaluate PLAN_ID --phase mid --record
studyloop plan status PLAN_ID complete
studyloop plan record PLAN_ID --title T [--body B|--body-file F] [--status S] [--json]
                                          # Append a learning record (wind-down's "record first" step)
studyloop plan reindex                    # Rebuild the DB index from the documents
studyloop plan architect [--agent claude]  # Launch the study-plan-architect (studyloop study --mode plan-architect)
studyloop plan repair PLAN_ID              # Same launch chain, briefed with the blockers of an active plan that is not ready
studyloop plan close PLAN_ID               # Same launch chain, briefed with the closing review of a plan whose every milestone is checked
```

Omitted answers are left **explicitly blank** in the document rather than invented, and `readiness` reports what is still missing. Activation (`--activate`, or `plan status … active`) is **refused** while a plan lacks a mission, success criteria, or milestones — an unevaluable plan must not look active.

`studyloop plan interview` exists so an agent can learn what to ask before proposing a plan.

### Second brain

Publish projections of a plan and of today's study into wherever you already keep your thinking. Off by default; see the Second Brain guide.

```bash
studyloop brain status --json              # provider, whether it can publish, where notes land
studyloop brain enable obsidian --vault ~/Obsidian/Personal
studyloop brain publish                    # today's note plus every active plan
studyloop brain publish --today --dry-run  # show what would be written, write nothing
studyloop brain publish --plan python-decorators
studyloop brain pull python-decorators     # print your own notes for a plan
studyloop brain template --print "Study Plan.md"
studyloop brain template --install         # copy the templates into your vault
studyloop brain destination set --provider xtiles --url URL  # Retain a reviewed destination
studyloop brain destination clear --provider xtiles          # Clear a retained destination
studyloop brain wind-down [--connector NAME] [--json]         # Decide the one second-brain offer
```

Nothing is written anywhere until you opt in, and nothing ever writes back to the plan document — the plan Markdown stays the single source of truth. StudyLoop writes only files carrying its own `studyloop:` frontmatter marker, so a note you wrote by hand is never overwritten; `brain pull` reads the sibling `Study/Plans/<plan-id>.notes.md` that StudyLoop never touches.

`brain publish` with no selector means today's note plus every plan whose status is `active`. Use `--all` to include drafts and finished plans. Republishing an unchanged plan writes nothing and leaves the file's timestamp alone.

### Topic exercises

Each exercise set carries all three formats — **blank slate**, **completion**, and **multiple choice**. The completion exercise is sliced from the reference solution, so one authored task yields both code formats.

```bash
studyloop --dev exercise new --topic "generators" \
  --requirement "Yields lazily" --requirement "Handles empty input" \
  --reference solution.py --reveal 0.4 --language python
studyloop --dev exercise from-milestone PLAN_ID --index 0   # Seed from a plan milestone
studyloop --dev exercise import hand-written.md             # `- [x]` marks the correct option
studyloop --dev exercise list --plan PLAN_ID
studyloop --dev exercise show SET_ID --markdown             # Learner-safe: no answers
studyloop --dev exercise show SET_ID --with-answers         # Author use only
studyloop --dev exercise review SET_ID --kind completion --file attempt.py --record
studyloop --dev exercise review SET_ID --kind multiple_choice --answer 0:a --answer 1:b,c
```

`show` withholds reference solutions and marked-correct choices unless `--with-answers` is passed, so pasting the output into a study session cannot hand over the solution. `review` output carries questions, never the solution; a completion attempt is scored on what the learner **added**, with criteria the starter code already satisfied marked `given` and excluded. `--record` writes the derived confidence to `study_progress`.

Multiple-choice sets are authored in plain Markdown, so a set can be written in any text editor with no tooling. These commands are **CLI-only** — there is no browser panel for exercises yet.

### Focus and pruning

Focus shapes what `studyloop now` and review sessions recommend. It never deletes data on its own; `studyloop prune` is the age-based command that does.

```bash
studyloop focus                            # Show current focus (max 3 topics)
studyloop focus suggest --days 30          # Propose focus from sessions, struggles, config
studyloop focus set "python" "sql window functions"
studyloop focus set "python" --no-refocus  # Save focus only, skip the data movement
studyloop focus apply --dry-run            # Preview the deferred data movement
studyloop focus clear

studyloop prune --days 30                  # Dry run by default
studyloop prune --days 30 --apply          # Actually delete
```

Saving a focus is followed by the **refocus data movement**: focus-topic conversations newer than `--days` are pulled from the full DB into the local DB, then non-focus sessions older than `--days` are pruned. If the full DB is unreachable (external volume unmounted) the focus still saves and the movement is **deferred** — run `studyloop focus apply` later. On the current schema the movement itself stops with a legacy-sync refusal and moves nothing (it would copy sessions without the memory captured from them); the focus is saved before it runs, and `--no-refocus` skips it.

Both `prune` and the refocus prune obey one safety invariant: a session is deleted only when the configured full DB (`database.full_db_path`) holds the same session with a **matching content hash and every one of its messages**, and holds everything else `session-maint sync-full` copies from this database. Run `sync-full` before `prune`: anything captured since the last sync makes `prune` keep every session until the next one. Unverified sessions are skipped and reported. Learning data — progress, concepts, reviews — is never touched.

### Knowledge bridges

Record analogies between domains (e.g. networking → data engineering). Stored in the session/review database.

```bash
studyloop bridge add "ECMP" -s networking "Spark partitions" -t python -m "Both distribute load"
studyloop bridge list
studyloop bridge list --source-domain networking --target-domain python
```

### Uninstall

```bash
studyloop uninstall --dry-run                       # The plan, nothing changed
studyloop uninstall --yes                           # No prompt
studyloop uninstall --purge-data --backup-dir /Volumes/big/studyloop-out
studyloop uninstall --purge-data --no-backup-db     # Purge without a copy
studyloop uninstall --purge-data --purge-backups    # Also remove ~/.config/studyloop/backups/
```

Removes StudyLoop's agent definitions, skills, hooks, MCP servers, steering mandates, status
line and scheduled sweep from every supported harness, then the two uv tools. It needs no source
checkout. Files that only carry a StudyLoop name are moved to `~/studyloop-uninstall-<time>/kept/`
and not deleted. Data is kept unless `--purge-data` is given; a purge first writes a copy of the
databases and config to `~/studyloop-uninstall-<time>/data/`, checks it, and removes nothing if
that fails. Exit status 1 means something of StudyLoop's is still present, and the output names
it. See [Removing StudyLoop](agent-install.md#removing-studyloop).

### Session cleanup

```bash
studyloop clean --dry-run         # Preview zombie tmux sessions, orphan dirs, stale state
studyloop clean                   # Apply cleanup (respects lock; safe with --resume)
studyloop clean --all             # Also kill every study-* session, live or dead, not just zombies
```

Also runs automatically before `studyloop study` when zombies are detected.
`--all` is a deliberate, broader sweep: it ends every running study session
on the machine, not just orphaned ones — use it if you want a clean slate
rather than routine tidy-up.

### Web UI

`studyloop web` launches the browser workspace for flashcard and quiz review. It is installable as a PWA, but does not work offline — there is no service worker, so the StudyLoop server must stay reachable. It prints a sign-in address once (`http://127.0.0.1:8567/?token=…`); the token is new each time the server starts and is what signs a browser in. By default it binds to `127.0.0.1`; `--bind ADDRESS` also serves on one address this machine has (a Tailscale/VPN address, where the tunnel encrypts) behind HTTP Basic Auth, and keeps listening on `127.0.0.1`. `--lan` (every interface, cleartext) is deprecated. See [Remote Study](setup-guide.md#remote-study-ipad-on-the-bus).

```bash
studyloop web                    # Serve on 127.0.0.1:8567
studyloop web --port 9000        # Custom port
studyloop web --bind "$(tailscale ip -4)"   # Also serve on this VPN address, with auth
studyloop web --bind 192.168.1.20 --password SECRET
studyloop web --show-url         # Re-print the study session dashboard's sign-in address
studyloop web --lan              # Deprecated: every interface in cleartext
```

| Key | Action | When |
|-----|--------|------|
| `Space`/`Enter` | Flip card | Flashcard, before reveal |
| `Y` | I knew it | Flashcard, after reveal |
| `N` | Didn't know | Flashcard, after reveal |
| `1`-`4` | Select quiz option | Quiz mode |
| `S` | Skip card | During review |
| `T` | Read aloud (once) | During review |
| `R` | Retry wrong answers | After session |
| `Esc` | Back to home | Anywhere |

**Features:** Source/chapter filter, card count limiter (10/20/50/100/All), due cards badge, session history, Pomodoro timer (25min/5min), OpenDyslexic font toggle, dark/light theme, PWA installable.

**Live session dashboard** (`/session`): Real-time SSE activity feed, energy-adaptive timer, topic counters, and a **terminal panel** showing the live session. The panel renders one of two surfaces: **xterm.js** driven by a PTY streamed over a WebSocket (`transport: "pty"`), or **ACP chat** for structured-event agents (`transport: "acp"`). It is draggable (stacked or side-by-side), has a layout toggle and panel-swap buttons, and can be popped out to a separate window (pop-out auto-closes when returning inline). The panel reattaches by itself after a page refresh — it reads `GET /api/session/state` on init and adopts a live session it owns.

There is **no ttyd fallback of any kind**: ttyd has been fully retired.
Installing ttyd enables nothing — `studyloop` no longer spawns, proxies, or
accepts a `transport` value for it anywhere, server or browser.
`POST /api/session/start {"transport": "ttyd"}` and
`STUDYLOOP_TRANSPORT=ttyd` are both rejected with an error, not silently
downgraded to another transport.

**Voice:** Server-side Kokoro. The browser posts to StudyLoop's own authenticated `/api/tts/speak`, which proxies to the Kokoro server named by `tts.openvox_base_url`; with none reachable it falls back to the OS's Web Speech voices, then to silence. Off until enabled in the header.
- **Read once** — speaker icon on card or `T` key
- **Announcements** — header speaker toggle (Pomodoro transitions and confirmations). It does not read cards automatically; `V` is unbound
- **Stop** — header stop button interrupts playback mid-utterance

**Web + terminal config** (`~/.config/studyloop/config.yaml`):

```yaml
web_port: 8567       # web dashboard port (default 8567)
browser: ""          # auto-open browser: chrome, safari, firefox, brave, or empty for system default
lan_password: ""     # persistent Basic-auth password for --bind/--lan (auto-generated if empty)
```

**Agent priority config** (`~/.config/studyloop/config.yaml`):

```yaml
agents:
  priority: [kiro, codex, claude, opencode, pi, grok, antigravity]
```

### Modules and drills

Optional learning modules are directories of data (a manifest, practice decks, the scripts they
name) that StudyLoop validates against seventeen conformance rules and installs from a local path
as an immutable snapshot; nothing is fetched from the network and no module code is ever imported.
The full contract is on [Module contract (v1)](module-contract.md).

```bash
studyloop module new my-drills            # Scaffold a conforming module with one offline drill
studyloop module check ./my-drills        # MC001-MC017; exit 0 conforming, 1 findings, 2 not a dir
studyloop module check --json ./my-drills # The same findings as JSON, for CI
studyloop module add ./my-drills          # Check, then snapshot + modules.lock.json (only on success)
studyloop module list                     # What the lockfile says is installed
studyloop module remove my-drills         # Drop the entry and its snapshot
```

A drill is one task of one deck of an installed module, run one **phase** at a time. Each phase is
one executable under the module's `scripts/` plus literal arguments, run without a shell in a
per-attempt directory with an environment built from scratch. Every phase prints its exact
command and the script's sha256 and asks `Run this phase now?` before anything runs; there is
no `--yes`. After the result, one line says whether the mentor in your running study session was
told (`Mentor told.` / `Mentor not told: <reason>`).

```bash
studyloop drill setup my-drills/getting-started/ready-01    # Open an attempt; run setupCommand
studyloop drill check my-drills/getting-started/ready-01    # Run the check: exit 0 passed, 1 not yet, 2 could not run
studyloop drill cleanup my-drills/getting-started/ready-01  # Run cleanupCommand and close the attempt
```

In the Web UI, **Labs** appears in the sidebar only while a module is installed; it lists the
drills by module and starts one inside your study session, showing the commands above to run in
your own terminal. `studyloop doctor` reports each installed module's declared prerequisites
(`docker`, `kind`, `kubectl`) without installing or creating anything.

---

## agent-session-tools

AI session export, search, and cross-machine sync.

```bash
session-export [--sources SOURCE ...]    # Export AI sessions to SQLite
session-repair [--db PATH]              # Inspect existing imports; no apply
session-repair [--db PATH] --apply      # Back up and repair imports
session-repair --db PATH --from-db SNAPSHOT  # Preview conversation merge
session-export [--obsidian] [--obsidian-vault PATH] [--obsidian-backfill] [--obsidian-dry-run]
session-query search-cmd QUERY           # Full-text search across sessions
session-query list --since last-7-days   # List recent sessions
session-query show SESSION_ID            # Show session details
session-query context SESSION_ID         # Generate context for resuming
session-query continue SESSION_ID        # Continuation context for resuming work
session-query stats-cmd                  # Database statistics
session-query tag|note SESSION_ID        # Manage session tags / notes
session-query check-size                 # Check DB size against thresholds
session-query profiles                   # Manage export profiles/templates
session-sync push|pull|sync REMOTE       # Sync database across machines
                                          # REMOTE: memory.sync peer name (structured
                                          # protocol; --user NAME overrides the SSH user), or for the
                                          # legacy transport an endpoint name, user@host
                                          # (DB at ~/.config/studyloop/sessions.db),
                                          # or user@host:/path
                                          # --retries N (default 2; memory.sync peers only) re-runs the
                                          # whole exchange on a new connection after an optimistic
                                          # refusal, instead of failing outright
                                          # Progress (current phase, scope k of n, export/transfer
                                          # counters, remote wait) is shown on stderr on a real
                                          # terminal; STUDYLOOP_SYNC_PROGRESS=1/0 forces it on/off
                                          # --debug checks a memory.sync peer first (as `peer check`)
                                          # and prints OpenSSH's log if a check fails
session-sync all                         # Push all peers before pulling all peers
session-sync peer add NAME --scope SCOPE # Make NAME a memory.sync peer: replica key, pinned host key,
                                          # grant, then the peer's side over your ordinary SSH login.
                                          # --host/--user/--port/--node-id fill gaps in the inventory;
                                          # --fingerprint SHA256:... pins without a prompt;
                                          # --no-remote only prints the command to run on the peer
session-sync peer accept NODE --node-id NAME --key KEY --scope SCOPE [--project ID=SCOPE] [--root ID=PATH]
                                          # The peer's side (peer add runs or prints it): reciprocal grant,
                                          # shared projects, forced-command authorized_keys entry
session-sync peer check NAME [-v]        # Test grant, key, host key, address, local database, connection
                                          # and negotiation in order; names the first broken step and its fix
session-sync status|endpoints            # Show configured peers / listener status
                                          # status also reports whether a structured sync run holds
                                          # this database's run lock (pid, phase, elapsed); --json
                                          # prints just that, never blocks
session-sync hub init|push|pull|sync|status|prune|search
                                          # Sync with the optional PostgreSQL 17 + pgvector hub (docs/hub-deployment.md).
                                          # Carries only sessions in database.hub_allowed_scopes (default: personal)
                                          # and their rows; with no applied scope policy it sends nothing, says why
                                          # and exits 1. Refuses a hub host that is not loopback unless the URL has
                                          # sslmode=require: use an SSH local port-forward. status counts in-scope
                                          # rows only; prune is a dry run until --no-dry-run
session-sync hub push [--full]           # Also reports rows that belong to no session (they stay local) and in-scope
                                          # sessions the hub lacks; --full sends those. The first push to a hub is full
session-sync hub pull [--days N] [--full] # Keeps the body of a message already held here; learner rows are taken
                                          # only when the hub's copy is not older; retired objects are not imported
session-sync permission PEER --scope SCOPE --action withdraw|regrant  # Queue a peer permission change
session-sync forks PEER [--output PATH]  # Classify refused sessions with PEER; writes a decision sheet and two id lists
session-sync resolve PEER [IDS...] --keep peer [--from-file PATH] [--force]
                                          # Evict this machine's copy of refused sessions so PEER's copy can arrive; no tombstone
session-maint vacuum|reindex|schema      # Database maintenance
session-maint archive --days N           # DEPRECATED, not a drop-in for sync-full then prune; removed in the release
                                          # after the one that ships the mirror (sync-full now carries the context tier)
session-maint delete --days N --confirm   # Permanently delete old sessions; keeps sessions that own learner records
session-maint delete --days N --confirm --forget-learner-records
                                          # ...and also deletes those sessions and their learner records
session-maint delete ... --allow-unmigrated
                                          # Delete refuses a pre-41 (no tombstone) database; this flag allows it, with a warning
session-maint find-duplicates|fts-check|fix-perms|compact  # Integrity and rescue; fix-perms chmods existing snapshots/backups/sidecars to 0600 and their directories to 0700; --remote runs the per-endpoint ssh chmod it otherwise prints
session-maint sync-full                  # Mirror whole sessions and their context tier into database.full_db_path; the first run
                                          # binds an empty full DB to this one; a refusal prints a reason code and the fix
session-maint prune [--days 30]          # Evict only sessions the last sync-full verified in the full DB (dry run until --no-dry-run)
session-maint prune --days 90 --local [--no-dry-run] [--include-cited] [--drop-embeddings]
                                          # Standalone local prune without a full mirror; records local_retention_state.pruned_before.
                                          # The dry run reads only: it does not migrate an older database
session-maint slim [--max-tool-bytes N] [--drop-embeddings] [--no-dry-run]
                                          # Migrate to the current schema (51), cap oversized un-cited tool evidence (default:
                                          # database.max_tool_evidence_bytes), compact replication ledgers, and compact the file
                                          # in place with INCREMENTAL auto-vacuum; refuses while another process is writing
session-maint snapshot                   # Point-in-time copy of the full DB, rotated
session-maint embed [--model NAME] [--budget-seconds N] [--batch-size N] [--replace-model]
                                          # Migrate the DB if behind, then embed the backlog (doctor's embeddings_alignment remediation)
session-maint embed-check [--fix]        # Migrate the DB if behind, then audit/repair message_embeddings alignment
session-maint fetch-query-encoder [--model NAME]
                                          # Fetch + verify the pinned ONNX query-encoder artefact
session-context SESSION_ID               # Token-efficient excerpt for a session
tutor-checkpoint                         # Structured teach-back checkpoint tool
session-db-mcp                           # MCP server (stdio) for the session tools above
study-speak "text" [-b openvox|kokoro|qwen3|macos] [-v VOICE] [-s SPEED]
                                          # Speak text aloud using local TTS
```

**`session-maint sync-full`, then `prune`.** `sync-full` needs `database.full_db_path` and keeps the
full database as a one-way mirror of this one: it copies whole sessions together with the memory
captured from them, never this machine's own replication, access or policy state, and a run with
nothing new copies nothing. `prune` then removes from the everyday database only what the full
database verifiably holds. What the first run binds, and what each refusal means:
[Setup Guide](setup-guide.md#database-too-large) and
[Troubleshooting](troubleshooting.md#session-maint-sync-full-refuses).

**Exit codes for `session-maint fetch-query-encoder`:** deliberately outside
click's reserved 1 (hard failure) / 2 (usage error) range, so a wrapper script
never mistakes a typo'd option for a successful fetch.

| Code | Meaning |
|------|---------|
| `0` | Already cached and verified — nothing needed fetching |
| `1` | Failure — unknown model, sha256 verification mismatch, or missing dependency |
| `3` | Fetched (and verified) just now |
| `4` | Declined — `HF_HUB_OFFLINE=1` is set |

### Supported Sources

The reliability candidate's [conversation memory guide](session-memory.md)
covers repair and sync acceptance limits. Project filters are not work/personal
authorization; destinations must be permitted to receive the whole selected DB.

`session-query search` is the public search command; `search-cmd` remains a
compatibility alias. Database statistics use `session-query stats-cmd`.

The `--sources` values below are the complete set the CLI accepts — anything else is rejected with `Invalid sources: {...}`.

| Source | Tool |
|--------|------|
| `antigravity` | Antigravity CLI |
| `antigravity_desktop` | Antigravity Desktop (export-only: not a mentor harness; unverified against a real install, see [Agent Installation](agent-install.md#antigravity-cli)) |
| `claude` | Claude Code |
| `codex` | OpenAI Codex CLI |
| `grok` | Grok Build |
| `kiro` | Kiro CLI |
| `kirocrew` | KiroCrew transcripts (export-only: not a mentor harness) |
| `opencode` | OpenCode |
| `pi` | pi coding agent |

### Results & Incremental Behaviour

By default `session-export` runs **incrementally**: it only imports sessions
that are new or whose source file changed since the last export. The summary
reports four outcomes:

| Outcome | Meaning |
|---------|---------|
| `added` | New session imported for the first time |
| `updated` | Existing session re-imported because its source changed |
| `skipped` | Already up-to-date since last export (unchanged) — **not** re-read |
| `empty` | No extractable messages (header-only, content-less, or only tool-results) |

`skipped` is the steady-state for a repeat run — a large `skipped` count is
normal and means deduplication is working, not that anything failed. `empty`
is tracked separately so a session with no usable text is never mistaken for
one that was simply unchanged.

Use `--full` to ignore change-detection and re-import every session (every
unchanged session then re-imports as `updated` instead of `skipped`).

### Concurrent exports

Several things run `session-export` against the same database: the stop hooks of
Claude Code, Codex and Kiro after every turn, the launchd sweep, and a manual run
at the end of a session. Only one export runs per database at a time: each run
holds an advisory lock file beside the database (`sessions.db.lock`) and a run
that finds it held waits for the holder, naming it (`⏳ waiting for
session-export --claude-only (pid 4242) to finish`). Writers the lock file does
not cover (`session-sync`, `session-maint embed`, the MCP servers) are waited
for by SQLite's own busy wait with the same deadline. `--lock-timeout` (default
120 s) is that deadline; a lock still held at the end is one `❌` line naming the
writer to look for and exit code 1, with the batches already committed kept.
The installed stop hooks set it under their harness's hook timeout (Claude Code
`--lock-timeout 25` under 30 s, Kiro 8 under 10 s, Codex 15 under 20 s), so a
hook's export that cannot get the lock in time exits 1 and leaves its dated
`FAILED exit=1` line in `~/.config/studyloop/export-hook.log` instead of being
killed by the harness with nothing logged.

### Scheduled sweep

`studyloop install sweep` schedules a full `session-export` (every source) every
two hours as the safety net for what the stop hooks miss: a harness without a
hook, a hook its harness killed, a session closed while the machine slept. On
macOS it writes `~/Library/LaunchAgents/com.studyloop.export-sweep.plist`
(`StartInterval` 7200, `RunAtLoad` off because the hooks already export at
session end and a login burst is when exports collide), loads it with
`launchctl bootstrap gui/$UID` (falling back to `launchctl load`) and retires a
hand-made `com.sessionweaver.export-sweep` job where it finds one. On Linux it writes the systemd user units
`~/.config/systemd/user/studyloop-export-sweep.{service,timer}` (`OnBootSec`
15 min, `OnUnitActiveSec` 2 h, `Persistent`) and runs `systemctl --user
daemon-reload` and `enable --now`; on a headless host run `loginctl enable-linger
$USER` once, or the user timer only runs while you are logged in. Either way the
sweep runs the pinned
exporter with `--lock-timeout 600`, so it outwaits any hook run rather than
competing with it, and logs to
`~/.local/share/studyloop/logs/export-sweep.{log,err}`. Re-running the command
is a no-op when the definition on disk is current and loaded;
`--uninstall` unloads and removes it. `studyloop doctor` reports the sweep
under `harness` (`export_sweep`): a hand-made job still installed, or a
definition that differs from this release's, is a warning that names the
command to run; no sweep at all is informational.

`session-export --kiro-session sess_<uuid>` exports only that Kiro CLI chat,
which is what a stop hook wants: Kiro passes the chat's `session_id` to its
hooks, and reading one session folder replaces a scan of every session on the
machine (0.2 s instead of 4.7 s on a machine with 44,000 stored Kiro sessions).
Repeat the option for several chats. It cannot be combined with another source.
A targeted run skips the per-source totals and the semantic-index top-up; the
next full export (the sweep) does both, so until then a new message is found by
keyword search but not yet by meaning.

The full Kiro scan remembers which sessions it skipped as KiroCrew's, in
`sessions.db.kiro-crew-skips.json` beside the database, and does not open them
again until their metadata file changes. `--full` ignores that file; deleting
it costs one slower run.

### Install & Export Examples

```bash
studyloop install tools
studyloop install agents
studyloop install agents --tool codex
studyloop install agents --tool claude --tool kiro
studyloop install agents --tool opencode
studyloop install agents --tool pi
studyloop install agents --tool grok
studyloop install agents --tool antigravity
studyloop install sweep
studyloop install sweep --uninstall

session-export
session-export --sources claude --sources codex
session-export --sources opencode --sources pi
session-export --claude-only
session-export --codex-only
session-export --kiro-only
session-export --kirocrew-only
session-export --opencode-only
session-export --pi-only
session-export --grok-only
session-export --antigravity-only
session-export --antigravity-desktop-only
session-export --full
session-export --kiro-only --lock-timeout 300   # outwait a long-running export or sync
session-export --kiro-session sess_<uuid>       # one Kiro chat, from a stop hook
```

### Obsidian Vault Export (opt-in)

`session-export` can also write one Markdown "session-memory" note per session
into an Obsidian vault, alongside the SQLite export. Notes carry Dataview-ready
YAML frontmatter (`type: agent-memory`), `[[wikilink]]` backlinks to matching
vault topic notes, and per-project MOC index notes. Output lands in
`<vault>/AgentMemory/` (and `<vault>/AgentMemory/MOC/`).

Enable it per-run with `--obsidian`, or set `obsidian.export_enabled: true` in
`~/.config/studyloop/config.yaml` (see [Configuration](setup-guide.md#obsidian-session-memory-export)).

```bash
session-export --obsidian                      # write notes for sessions touched this run
session-export --obsidian --obsidian-vault ~/Obsidian/Personal  # override vault path
session-export --obsidian --obsidian-backfill  # write notes for ALL historical sessions (idempotent)
session-export --obsidian --obsidian-dry-run   # preview what would be written; write nothing
session-export --no-obsidian                   # force-disable even if config enables it
```

| Flag | Effect |
|------|--------|
| `--obsidian` / `--no-obsidian` | Enable/disable export for this run; overrides the `obsidian.export_enabled` config gate. |
| `--obsidian-vault PATH` | Override the vault root (default: `obsidian.vault_path`, falling back to `obsidian_base`). |
| `--obsidian-backfill` | Export every session in the DB, not just those touched this run. Idempotent — unchanged notes are skipped. |
| `--obsidian-dry-run` | Print the written/skipped/MOC counts without writing any files. |

Notes are **idempotent**: a content hash in each note's frontmatter means re-runs
skip unchanged sessions. A normal `--obsidian` run only writes sessions added or
updated in that run; use `--obsidian-backfill` for the one-time full history import.

### Optional Extras

agent-session-tools is not published, so these install from the workspace, not PyPI:

```bash
uv sync --all-packages --extra semantic               # Vector embeddings search
uv sync --package agent-session-tools --extra tokens   # Token counting
```
