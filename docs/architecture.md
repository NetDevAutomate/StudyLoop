# Architecture Overview

StudyLoop is a local-first Python application. It runs on the learner's own
machine, launches the AI agent the learner chose as a separate process, and
keeps study records and a searchable memory of agent sessions in one SQLite
file. This page describes it with the [C4 model](https://c4model.com/) at three
levels: system context, containers, and components.

## How to read the diagrams

The diagrams are Mermaid flowcharts that use C4 notation. Each box carries its
name, its C4 type in square brackets, and one line on what it does.

| Notation | Meaning |
| --- | --- |
| `[Person]` | Someone who uses the system |
| `[Software System]` | StudyLoop as a whole, or another instance of it |
| `[External System]` | Software StudyLoop talks to but does not ship |
| `[Container: technology]` | A separately running or separately stored part of StudyLoop: a process, a database, a set of files |
| `[Component: path]` | A module or package inside one container, with its path under `packages/` |
| Cylinder | A data store |
| Arrow label | What passes along the arrow, then the protocol in square brackets |
| Dashed arrow | An optional path that is off until the learner configures it |

## Level 1: System context

Who uses StudyLoop and which other systems it depends on.

```mermaid
flowchart TB
    learner["Learner<br/>[Person]<br/>Studies with a mentor and reviews<br/>what they practised"]

    system["StudyLoop<br/>[Software System]<br/>Runs study sessions, records learning evidence,<br/>and keeps a searchable memory of agent sessions"]

    harness["Mentor harness<br/>[External System]<br/>Kiro CLI, Codex, Claude Code, pi,<br/>OpenCode, Grok Build or Antigravity CLI"]
    models["Model provider<br/>[External System]<br/>Chosen, authenticated and billed<br/>by the harness"]
    gen["Content-generation provider<br/>[External System]<br/>OpenAI, OpenRouter, Google Gemini,<br/>Anthropic, AWS Bedrock or Ollama"]
    speech["Speech server<br/>[External System]<br/>Kokoro-compatible"]
    vault["Obsidian vault<br/>[External System]<br/>The learner's own notes"]
    peers["StudyLoop on the learner's<br/>other machines<br/>[Software System]"]

    learner -->|"Studies and reviews<br/>[terminal, browser]"| system
    system -->|"Launches the mentor and carries the session<br/>[child process: PTY or ACP over stdio]"| harness
    harness -->|"Reads and records study state,<br/>searches session memory<br/>[MCP over stdio]"| system
    harness -->|"Sends the conversation<br/>[the harness's own API]"| models
    system -.->|"Requests flashcards and quizzes<br/>[provider HTTP API]"| gen
    system -.->|"Requests speech audio<br/>[HTTP, OpenAI-compatible]"| speech
    system -.->|"Writes session notes and plan projections<br/>[Markdown files]"| vault
    system -.->|"Exchanges scoped session history<br/>[SSH]"| peers
```

StudyLoop does not embed a model. The harness the learner selects owns the
model conversation, so provider authentication, billing and data handling are
the harness's. Kiro CLI, Codex, Claude Code and pi are the core harnesses;
OpenCode, Grok Build and Antigravity CLI are preview.

## Level 2: Containers

The processes and data stores that make up StudyLoop, and how they reach the
systems outside it.

```mermaid
flowchart TB
    learner["Learner<br/>[Person]"]

    subgraph sl["StudyLoop [Software System]"]
        cli["studyloop CLI<br/>[Container: Python, Click]<br/>Study sessions, review, plans, content,<br/>setup, doctor, agent installer"]
        spa["Browser app<br/>[Container: HTML, JavaScript,<br/>Alpine.js, htmx, xterm.js]<br/>Study Session, Body Double, review, plans"]
        web["Web server<br/>[Container: Python, FastAPI, uvicorn]<br/>JSON API, WebSocket, server-sent events;<br/>serves the browser app"]
        smcp["studyloop-mcp<br/>[Container: Python, FastMCP]<br/>Study tools for the mentor"]
        dbmcp["session-db-mcp<br/>[Container: Python, FastMCP]<br/>Session search and memory tools"]
        tools["Session tools<br/>[Container: Python command-line tools]<br/>session-export, session-query, session-sync,<br/>session-maint, session-repair, session-context"]
        db[("sessions.db<br/>[Container: SQLite, schema 51]<br/>Sessions, messages, full-text index,<br/>study progress, reviews, evidence")]
        files[("Local files<br/>[Container: file system]<br/>config.yaml, study plans in Markdown,<br/>generated study material")]
        hub[("Hub<br/>[Container: PostgreSQL 17 + pgvector]<br/>Optional shared copy of scoped sessions")]
    end

    harness["Mentor harness<br/>[External System]"]
    gen["Content-generation provider<br/>[External System]"]
    speech["Speech server<br/>[External System]"]
    vault["Obsidian vault<br/>[External System]"]
    peers["StudyLoop on another machine<br/>[Software System]"]

    learner -->|"Runs commands<br/>[terminal]"| cli
    learner -->|"Uses the workspace<br/>[browser]"| spa
    spa -->|"Calls the API and streams the session<br/>[HTTP, WebSocket, SSE]"| web
    cli -->|"Starts<br/>[studyloop web]"| web

    cli -->|"Launches in a terminal multiplexer<br/>[tmux or herdr]"| harness
    web -->|"Launches and carries the live session<br/>[PTY, or ACP JSON-RPC over stdio]"| harness
    cli -->|"Installs mentor definitions, MCP registrations<br/>and session-end export hooks<br/>[files in the harness's config folder]"| harness
    harness -->|"Calls study tools<br/>[MCP over stdio]"| smcp
    harness -->|"Calls memory tools<br/>[MCP over stdio]"| dbmcp
    harness -->|"Runs session-export when a session ends<br/>[hook or plugin]"| tools
    tools -->|"Reads the harness's own session files<br/>[file system]"| harness

    cli --> db
    web --> db
    smcp --> db
    dbmcp --> db
    tools -->|"Imports, searches, maintains<br/>[SQLite]"| db
    cli --> files
    web --> files
    smcp --> files

    web -.->|"Speech audio<br/>[HTTP, OpenAI-compatible]"| speech
    cli -.->|"Flashcards and quizzes<br/>[provider HTTP API]"| gen
    web -.->|"Flashcards and quizzes<br/>[provider HTTP API]"| gen
    cli -.->|"Plan and study projections<br/>[Markdown files]"| vault
    tools -.->|"Session notes<br/>[Markdown files]"| vault
    tools -.->|"Scoped session history, both directions<br/>[SSH, forced command]"| peers
    tools -.->|"Scoped sessions<br/>[PostgreSQL over loopback, an SSH forward, or TLS]"| hub
```

| Container | Entry point | Notes |
| --- | --- | --- |
| `studyloop` CLI | `studyloop.cli:cli` | Also starts the web server (`studyloop web`) and installs or removes the harness integrations (`studyloop install agents`, `studyloop uninstall`) |
| Web server | `studyloop.web.app.create_app` | Binds `127.0.0.1` unless `--bind ADDRESS` is given; a non-loopback address requires HTTP Basic Auth |
| Browser app | `packages/studyloop/src/studyloop/web/static/` | Served by the web server; needs it to stay reachable |
| `studyloop-mcp` | `studyloop.mcp.server:main` | Registered in each harness that supports MCP; pi uses the command-line tools instead |
| `session-db-mcp` | `agent_session_tools.mcp_server:main` | Registered beside `studyloop-mcp` |
| Session tools | the `[project.scripts]` table of `packages/agent-session-tools/pyproject.toml` | Usable without the study application |
| `sessions.db` | `~/.config/studyloop/sessions.db` | One file for the conversation archive, the learning records and the evidence records |
| Local files | `~/.config/studyloop/config.yaml`, the plans folder, `~/study-materials` by default | Plans in Markdown are the source of truth for a plan |
| Hub | `docker/hub/docker-compose.yml` | Optional; published on loopback only |

`studyloop` depends on `agent-session-tools`; the dependency does not run the
other way.

## Level 3: Components

### Session store and sync

Inside the session tools container: how sessions get into `sessions.db`, how
they are searched, and how they move to another machine or to the hub.

```mermaid
flowchart TB
    harness["Harness session files<br/>[External System]"]
    peers["session-sync serve on a peer<br/>[Software System]"]

    subgraph tools["Session tools [Container]"]
        export["Export<br/>[Component: agent_session_tools/export_sessions.py]<br/>session-export"]
        exporters["Exporters<br/>[Component: agent_session_tools/exporters/]<br/>One reader per harness session format"]
        migrations["Migrations<br/>[Component: agent_session_tools/migrations.py]<br/>Brings the file to schema 51"]
        query["Search<br/>[Component: agent_session_tools/query_sessions.py, retrieval.py]<br/>session-query"]
        maint["Maintenance<br/>[Component: agent_session_tools/maintenance.py, tiering.py]<br/>session-maint slim, prune, embed"]
        sync["Sync command<br/>[Component: agent_session_tools/sync.py]<br/>session-sync"]
        coordinator["Coordinator<br/>[Component: replication/coordinator.py]<br/>Runs one exchange with one peer"]
        ssh["SSH transport<br/>[Component: replication/ssh.py, wire.py]<br/>Dedicated key, framed JSON over the pipe"]
        server["Receiver<br/>[Component: replication/server.py]<br/>The forced command a peer's key is bound to"]
        endpoint["Endpoint<br/>[Component: replication/endpoint.py]<br/>Answers and applies protocol requests"]
        policy["Scope policy<br/>[Component: replication/policy.py]<br/>Negotiates which scopes a peer may carry"]
        snapshot["Projection<br/>[Component: replication/snapshot.py]<br/>Selects the rows a scope may send"]
        stream["Row stream and staging<br/>[Component: replication/stream.py, staging.py]<br/>Frames a projection in chunks; stages a large one"]
        ledger["Ledger<br/>[Component: replication/ledger.py]<br/>Offers, receipts and retirements"]
        hubsync["Hub sync<br/>[Component: hub/sync.py]<br/>push, pull, search, status, prune"]
        hubscope["Hub scope<br/>[Component: hub/scope.py]<br/>Selects the sessions the hub may carry"]
        hubtransport["Hub transport rule<br/>[Component: hub/transport.py]<br/>Refuses an unencrypted remote connection"]
        hubschema["Hub schema<br/>[Component: hub/schema.py]<br/>Creates the PostgreSQL tables"]
    end

    db[("sessions.db<br/>[Container: SQLite, schema 51]")]
    hub[("Hub<br/>[Container: PostgreSQL 17 + pgvector]")]

    export --> exporters
    exporters -->|"Reads transcripts"| harness
    export -->|"Migrates, then writes sessions and messages"| db
    export --> migrations
    query -->|"Full-text search, optional hybrid search"| db
    maint -->|"Compacts, prunes, embeds"| db

    sync --> coordinator
    sync --> server
    sync --> hubsync
    coordinator --> ssh
    coordinator --> policy
    coordinator --> endpoint
    coordinator --> ledger
    ssh -->|"Protocol frames<br/>[SSH]"| peers
    server --> endpoint
    endpoint --> policy
    endpoint --> stream
    endpoint --> ledger
    ledger --> snapshot
    snapshot -->|"Reads the scoped projection"| db
    ledger -->|"Commits a received projection in one transaction"| db

    hubsync --> hubscope
    hubsync --> hubtransport
    hubsync --> hubschema
    hubscope -->|"Uses the same selection as a peer"| snapshot
    hubsync -->|"Scoped sessions and learner rows<br/>[PostgreSQL]"| hub
```

What the code enforces:

- **One file, one schema.** `sessions.db` is at schema 51
  (`migrations.CURRENT_VERSION`). Sync refuses a peer whose database is at
  another schema version, in either direction.
- **A lean local store.** Since schema 50 the message full-text index is an
  external-content index over the `messages` table, so message text is stored
  once; the evidence index covers conversation messages only; `session-export`
  caps stored tool output; and `local_retention_state` stops an export from
  re-importing a transcript that was pruned locally. `session-maint slim` and
  `session-maint prune --local` keep a single-machine database small.
- **Replication is peer to peer and scoped.** `session-sync` connects to a peer
  over SSH with a dedicated key. On the receiver that key is bound to
  `session-sync serve`, which takes no peer name, path or configuration from
  the wire. Both sides negotiate scopes from their own configuration before any
  content is read. A received projection is staged, checked against its hashes
  and committed in one transaction; a staged transfer carries at most 2,000,000
  rows.
- **The hub is optional and narrower than a peer.** `session-sync hub` carries
  only sessions whose scope is listed in `database.hub_allowed_scopes`
  (`personal` unless configured). The client refuses a hub host that is not
  loopback unless the connection URL requires TLS; a remote machine reaches a
  loopback hub through an SSH port-forward.

The learner-facing guide is [Session Memory](session-memory.md).

### Web server

Inside the web server container: how a browser request becomes a study record
or a live agent session.

```mermaid
flowchart TB
    spa["Browser app<br/>[Container]"]

    subgraph web["Web server [Container]"]
        app["Application factory<br/>[Component: studyloop/web/app.py]<br/>Builds the FastAPI app, mounts routers and static files"]
        auth["Basic Auth middleware<br/>[Component: studyloop/web/auth.py]<br/>Added when a password is configured"]
        origin["WebSocket origin check<br/>[Component: studyloop/web/ws_origin.py]"]
        sessroutes["Session routes<br/>[Component: studyloop/web/routes/session/]<br/>Start, state, event stream, live socket"]
        transports["Agent transports<br/>[Component: studyloop/session/transports/]<br/>PTYTransport and ACPTransport"]
        studyroutes["Study routes<br/>[Component: studyloop/web/routes/]<br/>now, cards, history, mastery, backlog,<br/>plans, notes, parking"]
        services["Study logic<br/>[Component: studyloop/services/, learning/, planning/, history/]<br/>Shared with the CLI and studyloop-mcp"]
        genroutes["Content-generation routes<br/>[Component: studyloop/web/routes/content_gen/]"]
        generators["Generators<br/>[Component: studyloop/content/generators/]<br/>One class per provider protocol"]
        ttsroute["Speech route<br/>[Component: studyloop/web/routes/tts.py]"]
    end

    harness["Mentor harness<br/>[External System]"]
    gen["Content-generation provider<br/>[External System]"]
    speech["Speech server<br/>[External System]"]
    db[("sessions.db<br/>[Container: SQLite]")]
    files[("Local files<br/>[Container]")]

    spa -->|"[HTTP, WebSocket, SSE]"| app
    app --> auth
    app --> sessroutes
    app --> studyroutes
    app --> genroutes
    app --> ttsroute
    sessroutes --> origin
    sessroutes --> transports
    transports -->|"Terminal bytes<br/>[PTY]"| harness
    transports -->|"Structured chat<br/>[ACP JSON-RPC over stdio]"| harness
    studyroutes --> services
    services --> db
    services --> files
    genroutes --> generators
    generators -.->|"[provider HTTP API]"| gen
    ttsroute -.->|"[HTTP, OpenAI-compatible]"| speech
```

The session routes pick a transport by harness: Kiro CLI and Grok Build speak
ACP and get the chat surface; the others run in a pseudo-terminal that the
browser renders with xterm.js. The learner-facing guide is the
[Web UI Guide](web-ui-guide.md).

### Agent installer

`studyloop install agents` is part of the `studyloop` CLI
(`studyloop/installers.py`, called from `studyloop/cli/_install.py`). For each
harness it finds, or each one named with `--tool`, it:

1. links or copies the mentor definitions, shared protocols and skills from
   `agents/` into the harness's configuration folder;
2. registers `studyloop-mcp` and `session-db-mcp` in the harness's MCP
   configuration (pi has no MCP support, so it uses `session-query` and
   `session-context` from the command line instead);
3. adds a session-end hook or plugin that runs `session-export`, so a finished
   session reaches `sessions.db` without the learner doing anything;
4. writes the session-memory instructions into the harness's steering file.

`studyloop install sweep` adds a scheduled export (a launchd agent on macOS, a
systemd user timer on Linux) for sessions a hook missed. `studyloop doctor`
checks the installed definitions against the hashes in `agents/manifest.json`, and
`studyloop uninstall` removes every integration and then the two uv tools,
keeping the learner's data unless asked to purge it. The learner-facing guide
is [Agent Installation](agent-install.md).

## The important boundaries

### StudyLoop owns the learning workflow

StudyLoop chooses the session shape, records progress and review evidence, keeps
plans and parked thoughts, and renders the browser workspace. It does not embed
one model provider as its intelligence layer.

### The selected agent owns the model conversation

Kiro CLI, Codex, Claude Code, OpenCode, pi, Grok Build, and Antigravity CLI launch
as separate processes.
StudyLoop connects the chosen agent to the session through
a terminal or structured chat transport. Provider authentication, billing, and
data handling therefore depend on that agent.

### Local files are authoritative

Study plans and generated learning material are readable local files. Session,
review, and checkpoint history are stored in SQLite. Optional Obsidian export is
a mirror, not a requirement for the core workflow. A peer or the hub holds a
copy of scoped session history; neither replaces the local file.

### The browser is a view onto the local service

`studyloop web` starts the FastAPI service that powers the browser app. Live
updates use normal local HTTP, WebSocket, and server-sent-event connections. The
app has no offline service worker, so the server must remain reachable.

## Why there are two live agent surfaces

Agents with a compatible structured protocol can use a chat-like surface with
Markdown and status events. Other command-line agents use an xterm.js terminal
connected to a pseudo-terminal over a WebSocket. Both enter the same StudyLoop
session lifecycle and save the same learning evidence.

There is no learner-facing ttyd iframe. Installing ttyd does not enable a hidden
fallback in the current Web UI.

## Repository layers

| Area | Responsibility |
| --- | --- |
| `packages/studyloop` | CLI, Web UI, planning, review, content, adapters, session runtime, MCP server, agent installer |
| `packages/agent-session-tools` | export, query, sync, hub, repair and maintenance for agent sessions, their MCP server, and optional note mirroring |
| `agents` | mentor definitions and shared learning protocols for supported harnesses |
| `docs` | public guides, plus architecture decision records and architecture records that stay out of the published site |
| `openspec` | behaviour specifications and the change proposals that amend them |
| `scripts` and `Justfile` | installation, verification, release, and media workflows |
| `docker` | compose files for the optional hub and the optional speech server |

The repository also keeps architecture decision records (`docs/adr/`) and
dated architecture records (`docs/architecture/`). They remain available to
contributors in the source tree, but are deliberately outside the published
user documentation.

## Where to continue

- [Web UI Guide](web-ui-guide.md) for the learner-facing browser workflow
- [Agent Installation](agent-install.md) for supported harness setup
- [Session Memory](session-memory.md) for export, search, repair and sync
- [Content Pipeline](content-pipeline.md) for generated learning material
- [CLI Reference](cli-reference.md) for exact commands
- [Code Map](contributor-code-map.md) for where each part lives in the source
- [Contributing](contributing.md) for repository setup and pull requests
