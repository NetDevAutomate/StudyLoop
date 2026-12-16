# Setup Guide

Step-by-step installation and configuration for StudyLoop.

## Table of Contents

- [Prerequisites](#prerequisites)
  - [tmux-resurrect Compatibility](#tmux-resurrect-compatibility)
- [Installation](#installation)
- [Configuration](#configuration)
- [Obsidian Vault Setup](#obsidian-vault-setup)
- [Session Database](#session-database)
- [Content Pipeline](#content-pipeline)
- [Cross-Machine Sync](#cross-machine-sync)
- [Scheduling Status](#scheduling-status)
- [Troubleshooting](#troubleshooting)

## Prerequisites

- **Python 3.12 or 3.13** (both tested in CI). The installer defaults to 3.12
  through `.python-version` and downloads it with uv if needed; set
  `UV_PYTHON=3.13 ./scripts/install.sh` to choose another. 3.14 installs but
  is checked only by the nightly install job; the installer refuses anything
  else.
- **[uv](https://docs.astral.sh/uv/)** — Python package manager
- **tmux 3.1+** — required for `studyloop study` split-pane sessions (`brew install tmux` on macOS, `apt install tmux` on Linux)
- **Optional**: Obsidian or another Markdown folder for study notes. Notes are
  context, not a requirement; Study Session, review, and session history work
  without a notes folder.
- **Optional**: `sentence-transformers` for semantic search
- **Optional**: a Kokoro TTS server for voice output — [VoiceMode](https://github.com/mbailey/voicemode), [OpenVox](https://openvoxai.com/), or `docker/kokoro/docker-compose.yml`. Used by both `study-speak` and the web app. Without one, the web app uses your OS voices. See [Voice Output](voice-output.md#kokoro-server-backends)

> **tmux-resurrect / tmux-continuum users**: studyloop automatically cleans up
> zombie sessions on startup, so resurrect-restored sessions are handled
> gracefully. For the best experience, add the restore hook below to prevent
> resurrect from saving study sessions at all. See
> [tmux-resurrect compatibility](#tmux-resurrect-compatibility) for details.

### tmux-resurrect Compatibility

studyloop creates temporary `study-*` tmux sessions that should not persist
across tmux restarts. If you use **tmux-resurrect** or **tmux-continuum**,
these plugins may save and restore killed study sessions as zombies.

**Automatic handling (no action required):** `studyloop study` automatically
detects and kills zombie sessions before starting a new session. This works
out of the box — no configuration needed.

**Recommended: add a restore hook** to prevent resurrect from restoring
study sessions at all. Add this to your `~/.tmux.conf`:

```bash
# Kill any restored study-* sessions immediately after resurrect restore.
# studyloop sessions are temporary and should not survive tmux restarts.
set -g @resurrect-restore-hook 'for s in $(tmux list-sessions -F "#{session_name}" 2>/dev/null | grep "^study-"); do tmux kill-session -t "$s" 2>/dev/null; done'
```

After adding, reload your tmux config:

```bash
tmux source-file ~/.tmux.conf
```

Run `studyloop doctor` to verify tmux itself is installed and at a supported
version.

The restore hook above is a manual step. Add it yourself if you use one of
those two tmux plugins; `doctor` does not check for it.

## Installation

### User Install (recommended)

Install from a source checkout. There is no current PyPI or Homebrew release, so
source install is the supported path, and `scripts/install.sh` is the
primary installer because it installs both `studyloop` and the
`agent-session-tools` console scripts used by the session database workflow.

```bash
git clone https://github.com/NetDevAutomate/StudyLoop.git studyloop
cd studyloop
./scripts/install.sh
studyloop self-test
studyloop setup
studyloop doctor --fix
```

`studyloop self-test` is the fastest post-install confidence check. It verifies
that the CLI imports, config is readable if present, the sessions database path
is usable, and the web module imports. A warning exit (`1`) is acceptable before
first setup if `config.yaml` does not exist yet.

> If `studyloop doctor` reports `agent-session-tools not installed`, run
> `studyloop install tools` — it reinstalls the workspace tools with
> agent-session-tools wired into the studyloop tool venv.

### What the installer does

`./scripts/install.sh` will:
1. Verify the interpreter uv resolves is supported: Python 3.12 or 3.13 (both
   tested in CI). It defaults to 3.12 through `.python-version` and downloads
   it with uv if needed; set `UV_PYTHON=3.13 ./scripts/install.sh` to choose
   another. 3.14 installs but is checked only by the nightly install job; the
   installer refuses anything else
2. Install `uv` if not already available
3. Run `uv sync`
4. Delegate to `studyloop install tools` — installs `studyloop[all]` (web UI,
   content generation, Bedrock, MCP, NotebookLM, TUI) and
   `agent-session-tools[all]` (TTS, semantic session search), and always adds
   `agent-session-tools` into the `studyloop` tool venv too — that part is not
   gated behind any extra, so it happens on every source install. Both global
   `uv tool install` calls pass `--python` explicitly, pinned to the
   interpreter `uv sync` just used, so the globally-installed CLI tool cannot
   silently pick a different interpreter than the workspace it was built
   against
5. Delegate to `studyloop install agents`
6. Run lightweight installed CLI smoke checks

The typed CLI commands are available when you need to refresh one side of the
install:

```bash
studyloop install tools
studyloop install agents
studyloop self-test
studyloop doctor --fix
```

### Advanced Manual Tool Install

You can install the `studyloop` tool venv manually, but this only exposes the
`studyloop` entry point. Dependency console scripts from `agent-session-tools`
such as `session-export`, `session-query`, and `session-sync` may not appear on
`PATH` unless `agent-session-tools` is installed as its own tool.

```bash
uv sync --all-packages
uv tool install --editable './packages/studyloop[all]' \
  --with-editable './packages/agent-session-tools[all]'
uv tool install --editable './packages/agent-session-tools[all]'
```

The `[all]` on `--with-editable` matters: `studyloop web` runs the semantic
search layer inside the `studyloop` tool venv, so co-installing
`agent-session-tools` without its extras leaves the header chip reading
`semantic: failed`.

Prefer `./scripts/install.sh` or `studyloop install tools` for normal source
checkout installs because they keep the two tool venvs wired together.

### Optional Extras

These are `studyloop`'s own extras — every one of them installs from a bare
built wheel, with no workspace checkout required. There is no `sessions`
extra: `agent-session-tools` (the session DB / cross-harness knowledge base)
is not published anywhere, so it cannot be an installable extra of a wheel.
It is instead a hard dependency of the source-install path described above —
`studyloop install tools` and `./scripts/install.sh` always add it,
unconditionally, alongside whichever of these extras you choose.

| Extra | Use |
|-------|-----|
| `content` | PDF splitting and local content processing |
| `bedrock` | AWS Bedrock generator support |
| `notebooklm` | NotebookLM API workflow |
| `tui` | terminal UI dependencies |
| `web` | FastAPI web UI |
| `mcp` | MCP server integration |
| `all` | `content`, `bedrock`, `notebooklm`, `tui`, `web`, and `mcp` together |

Inside AWS, or anywhere you already have an AWS profile: install the `bedrock` extra and set
`backend: bedrock` under the top-level `card_generator:` block in `config.yaml`. Card and quiz generation then calls
Bedrock's Converse API with your profile's SigV4 credentials; no API key is stored by StudyLoop.


### Developer Install

If you are contributing to the repo or running from source, prefer `uv sync` in the checkout:

```bash
git clone https://github.com/NetDevAutomate/StudyLoop.git studyloop
cd studyloop
uv sync
```

Then use the repo-local commands directly, or install/editable tools only when you explicitly want global entrypoints.

For contributor setups, the cleanest flow is usually:

```bash
uv sync
uv run studyloop install agents
uv run studyloop self-test
uv run studyloop doctor --fix
```

### Legacy Script Modes

```bash
git clone https://github.com/NetDevAutomate/StudyLoop.git studyloop
cd studyloop

# Full bootstrap from a repo checkout
./scripts/install.sh

# Full install without prompts (for Ansible/CI compatibility)
./scripts/install.sh --non-interactive

# Just reinstall/upgrade CLI tools globally
./scripts/install.sh --tools-only

# Just reinstall agent definitions
./scripts/install.sh --agents-only

# Skip installed CLI smoke checks
./scripts/install.sh --no-smoke

# Direct typed commands
studyloop install tools
studyloop install agents
studyloop doctor --fix

# Install optional semantic search support (in-workspace form -- agent-session-tools
# is not published, so a bare `pip install`/`uv pip install` cannot resolve it)
uv sync --all-packages --extra semantic  # or: just sync-semantic
```

For **Ansible playbooks**, clone the repo then run the install script:

```yaml
- name: Install StudyLoop
  hosts: study_machines
  tasks:
    - name: Clone repo
      git:
        repo: https://github.com/NetDevAutomate/StudyLoop.git
        dest: ~/src/StudyLoop

    - name: Run installer
      command: ./scripts/install.sh --non-interactive
      args:
        chdir: ~/src/StudyLoop
```

## Configuration

### Interactive Setup (recommended)

Run the interactive wizard to configure your study environment:

```bash
studyloop setup
```

Two questions on the happy path, three at most, and every one of them accepts
Enter (blank is a valid, first-class answer, not a degraded one):

1. **Where do your study notes live?** A folder of `.md`/`.txt` files;
   sub-folders become topics. Leave it blank if you have none yet — your
   study sessions become the source instead, which the wizard treats as the
   better source anyway, not a fallback.
2. **Focus on up to 3 topics to start?** Asked only if question 1 found a
   notes folder with sub-folders to suggest — ranked by note count, offered
   as a comma-separated default you can edit or accept as-is.
3. **Which AI assistant should run your study sessions?** Asked only when
   more than one supported harness is detected on `PATH`. Exactly one found →
   used automatically, no prompt. None found → skipped; studyloop works
   standalone and you can install one later.

The wizard creates or updates `~/.config/studyloop/config.yaml` with your
answers, preserving everything else in the file untouched. You can re-run it
at any time — a second run defaults every prompt to what you answered last
time, so accepting every default changes nothing.

`studyloop config init` is a separate, older wizard with its own three
questions (knowledge bridging, Google NotebookLM integration, and an
Obsidian vault path) and its own defaults. `studyloop setup` is the
recommended first-run path; `config init` remains for the bridging/
NotebookLM/Obsidian options it alone asks about.

After you accept a vault path, `config init` asks one follow-up: whether to
publish your study plans and today's study into that vault as well. It defaults
to **no** and writes nothing when declined — pointing StudyLoop at a vault so a
mentor can read your notes is not the same as asking it to write into one. Saying
yes sets `second_brain.provider: obsidian`; see
[Second Brain](second-brain.md) for what is then written and where.

### Manual Configuration

All configuration lives in a single YAML file: `~/.config/studyloop/config.yaml`. This file is shared between `studyloop` and all `session-*` tools — use the same file on every machine.

`STUDYLOOP_CONFIG` can point at a different YAML file for testing, alternate profiles, or machine-specific overrides:

```bash
export STUDYLOOP_CONFIG=~/.config/studyloop/work.yaml
studyloop config show
```

TOML is not currently supported. Use YAML for the production config contract; adding TOML would require a deliberate parser, migration, and compatibility test pass.

Minimal production example:

```yaml
obsidian_base: ~/Obsidian/Personal
session_db: ~/.config/studyloop/sessions.db
state_dir: ~/.local/share/studyloop

content:
  base_path: ~/study-materials
  study_paths:
    - ~/Obsidian/Personal/Study
  inter_episode_gap: 30

# Opt-in: write one Markdown note per AI session into the vault.
# Coexists with the flat `obsidian_base` key above (which is for study sources).
obsidian:
  export_enabled: false          # off by default; --obsidian overrides per-run
  vault_path: ~/Obsidian/Personal # defaults to obsidian_base when omitted
  memory_dir: AgentMemory         # notes written under <vault>/AgentMemory/
  moc_dir: AgentMemory/MOC        # per-project index notes
  backlinks: true                 # inject [[wikilink]]s to matching topic notes
  granularity: both               # both | session (per-session notes ± MOC index)

topics:
  - name: Python
    slug: python
    obsidian_path: 2-Areas/Study/Python
    tags: [python, programming]

  - name: Data Engineering
    slug: data-engineering
    obsidian_path: ~/Obsidian/Work/Study/Data-Engineering
    tags: [data-engineering, analytics]
```

Path rules:

- Relative `topics[].obsidian_path` values are resolved under `obsidian_base`.
- Absolute `topics[].obsidian_path` values are used as-is.
- Relative `content.study_paths` values are resolved under `obsidian_base`.
- `content.study_paths` augments topic paths for `studyloop content discover` and `studyloop content generate-cards` when you do not pass source directories manually.

To make Codex CLI the default coding assistant for study sessions, set the agent priority explicitly:

```yaml
agents:
  priority: [codex, kiro, claude, opencode, pi, grok]
```

### Custom agents

Any CLI-based AI agent not already supported can be wired in via config,
without touching source: `agents.custom.<name>` builds an `AgentAdapter` at
runtime from a template (`packages/studyloop/src/studyloop/adapters/_custom.py`):

```yaml
agents:
  custom:
    my-agent:
      binary: my-agent
      strategy: cli-flag       # cli-flag | cwd-file
      launch: "{binary} --read {persona}"
      resume: "{binary} --read {persona} --resume"
      mcp:
        format: generic
```

`{binary}`, `{persona}` and `{session_dir}` are substituted shell-quoted (a
path with a space arrives as one argument), as are `env` values, so do not wrap
the placeholders in quotes yourself; a template that already quotes one
(`"{persona}"`) is substituted raw there and still works.

### Web PWA (recommended)

The study web app requires no extra dependencies — just run:

```bash
studyloop web
```

This starts a web server on `http://127.0.0.1:8567` and prints a sign-in address carrying a token that is new each time; open that address (the browser is signed in from then on). To reach it from another device see [Remote Study](#remote-study-ipad-on-the-bus) below: an `ssh -L` tunnel, or `studyloop web --bind <address>` on a Tailscale/VPN address.

**Add to home screen (iPadOS):** Open in Safari → Share → Add to Home Screen. `manifest.json` sets `display: standalone`, so it launches without browser chrome.

> **The web app does not work offline.** There is no service worker anywhere in
> the app, so no page and no asset is cached. Every launch — including from a
> home-screen icon — needs the `studyloop web` server reachable on the network.

Configure flashcard/quiz directories:

```yaml
# ~/.config/studyloop/config.yaml
review:
  directories:
    - ~/Desktop/ZTM-DE/downloads
    - ~/Desktop/Python/downloads
```

**Voice output** is synthesised by a Kokoro server you run, not in the browser. The page posts text to StudyLoop's own authenticated `/api/tts/speak`, which proxies it to whatever `tts.openvox_base_url` names; the device just plays the audio. That is why a tablet gets the same voice as the desktop. With no server reachable, the app falls back to your operating system's own voices — no install, lower quality — and failing that, to silence. Voice is off until you turn it on in the header.

Two ways to hear a card:
- **Read once** — tap the speaker icon on a card, or press `T`. Reads the current content once.
- **Announcements** — the header speaker toggle enables the app's own spoken announcements (Pomodoro transitions and confirmations) and reveals the voice selector. It does **not** read cards to you automatically; there is no auto-voice mode and `V` is not bound.
- **Stop** — a stop button appears while audio plays; it interrupts mid-utterance.

See [Voice Output § Web App Voice](voice-output.md#web-app-voice-server-side-kokoro) for the full picture, including which server to run and the LAN-exposure trade-off one of them carries.

**Accessibility:** The `Aa` button toggles [OpenDyslexic](https://opendyslexic.org) font. The sun icon toggles light/dark theme. Both are persisted across sessions.

### Remote Study (iPad on the Bus)

Reach the dashboard from a tablet or a second laptop. Three ways, safest first. Whichever you
use, a browser signs in once with the address `studyloop web` prints: it carries a token that is
new each time the server starts. On the other device you can also open the bare address and paste
the token (or the whole printed address) into the page that asks for it.

**1. An encrypted tunnel to loopback (`ssh -L`).** Nothing listens beyond this Mac:

```bash
# On the Mac
studyloop web
#   Local: http://127.0.0.1:8567/?token=<printed token>

# On the other laptop
ssh -L 8567:127.0.0.1:8567 <you>@<mac-address>
# then open http://127.0.0.1:8567/?token=<printed token> there
```

**2. A Tailscale (or other VPN) address with `--bind`.** The tunnel encrypts the traffic, and
StudyLoop serves on that one address plus this Mac's own loopback:

```bash
studyloop study "Python Decorators" --bind "$(tailscale ip -4)"   # implies --web
#   Dashboard: http://100.x.y.z:8567/session?token=<printed token>
#   Username:  study
#   Password:  <auto-generated>

# Or the dashboard alone, without a study session:
studyloop web --bind "$(tailscale ip -4)"
#   Address: http://100.x.y.z:8567/?token=<printed token>
#   Local:   http://127.0.0.1:8567/?token=<printed token>
```

Open the printed address on the iPad (signed in to the same tailnet) and use username `study` and
the displayed password when prompted. The terminal panel runs in the page itself — xterm.js over a
same-origin WebSocket — so nothing extra needs installing on either machine. `--bind` refuses an
address this Mac does not have and lists the ones it found; it refuses `0.0.0.0` and `::`, which
are every interface. A server bound to a non-loopback address **also listens on `127.0.0.1`**, so
`studyloop drill`'s result hop, the launcher's own browser and anything else on this Mac that
expects loopback keep working; both listeners apply the same `Host`, origin and password rules.
Nothing else on the Mac may hold port 8567 at the time, or the server refuses to start and says
so (`--port` picks another).

**Closed the tab?** The sign-in token is new for each server and is printed once, before tmux
takes the screen. `studyloop web --show-url` prints the current session's sign-in address again,
and refuses plainly when no server is up.

**3. `--lan` (deprecated; removed in the next release).** Binds `0.0.0.0`, every interface on every
network the Mac joins, in cleartext, and prints a deprecation notice with the caveats below:

```bash
studyloop study "Python Decorators" --energy 7 --lan
# Or set a known password:
studyloop study "Python Decorators" --energy 7 --lan --password '<strong-unique-password>'
```

**Password sources** (checked in order):
1. `--password` CLI flag
2. `lan_password` in `~/.config/studyloop/config.yaml`
3. Auto-generated (displayed in the terminal output, nowhere else)

`--lan`, and `--bind` with any non-loopback address, never serve without a password: when neither
source is set, one is generated. Basic authentication is a password gate on an already-private
link. It is not encryption and not a second factor: on an unencrypted link it protects nothing
against anyone who can watch the traffic.

**Security caveats.** `--lan` serves plain HTTP on every interface. Read these before using it:

- Basic authentication does **not** encrypt the password, requests, responses or terminal traffic.
- LAN peers or intermediaries able to observe traffic may steal credentials and study content; active intermediaries may tamper with traffic.
- Never reuse a password, expose this mode directly to the Internet, or treat public/shared Wi-Fi as trusted.
- Prefer loopback access through an authenticated encrypted tunnel, or a correctly configured HTTPS/WSS reverse proxy with the application bound to loopback.
- `0.0.0.0` exposes every IPv4 interface unless a firewall restricts access.

**Reach the Mac by its IP address**, as printed. The server answers only `localhost`, IP
addresses, and names you list, which is what stops a DNS-rebinding web page from reaching it. A
hostname such as `<mac-name>.local` gets HTTP 400 until you list it:

```bash
export STUDYLOOP_ALLOWED_ORIGINS=http://<mac-name>.local:8567
```

### Hosts — Cross-Machine Sync

#### Prerequisites: Passwordless SSH

Cross-machine sync uses SSH and rsync under the hood. **Passwordless SSH must be configured** between all machines before sync will work. If you're prompted for a password, sync will hang or fail.

Set up SSH key-based auth between each pair of machines:

```bash
# 1. Generate a key (if you don't have one)
ssh-keygen -t ed25519 -C "your-email@example.com"

# 2. Copy your public key to each remote machine
ssh-copy-id <user>@<remote-host>

# 3. Verify passwordless login works
ssh <user>@<remote-host> "echo ok"  # should print "ok" with no password prompt
```

Do this from **every machine** to **every other machine** you want to sync with. If machine A syncs with B and C, then A needs key access to B and C, B needs access to A and C, etc.

> **Platform limitation:** Cross-machine sync requires a native Unix/Linux SSH server on the remote host with direct access to the filesystem. This means sync **does not work** with:
>
> - **Windows hosts running WSL** — SSH connects to Windows, not the WSL filesystem where the database lives. The `$HOME` path and `sqlite3` binary won't resolve correctly.
> - **Docker containers** — unless SSH is exposed from the container (not recommended). The database path inside the container differs from the host path.
> - **Network-attached storage** — the remote needs `sqlite3` installed and SSH access.
>
> Supported targets: macOS, native Linux, any Unix system with SSH + sqlite3.

#### Host Configuration

The `hosts` section defines all your machines. The local machine is auto-detected by matching your system hostname, and everything else becomes a sync target.

```yaml
hosts:
  desktop:
    hostname: study-desktop           # must match socket.gethostname()
    ip_address:
      primary: 192.168.1.20           # wired / ethernet
      secondary: 192.168.1.21         # wifi (optional fallback)
    user: your-user
    state_json: ~/.config/studyloop/state.json
    sessions_db: ~/.config/studyloop/sessions.db

  laptop:
    hostname: study-laptop
    ip_address:
      primary: 192.168.1.30
    user: your-user
    state_json: ~/.config/studyloop/state.json
    sessions_db: ~/.config/studyloop/sessions.db
```

**One config file on all machines.** Deploy the same `config.yaml` everywhere — each machine auto-detects itself by hostname and treats the rest as remotes.

| Field | Description |
|-------|-------------|
| `hostname` | Must match `socket.gethostname()` on that machine |
| `ip_address.primary` | Wired/ethernet IP (tried first for rsync/SSH) |
| `ip_address.secondary` | Wifi IP (optional fallback if primary unreachable) |
| `user` | SSH username for this machine |
| `state_json` | Path to studyloop state file |
| `sessions_db` | Path to the AI session SQLite database |

Use `session-sync` for cross-machine database sync:

```bash
session-sync push macmini
session-sync pull macbookpro
session-sync sync work-macbook
session-sync endpoints            # list all remote hosts
```

These top-level `hosts` drive the legacy SQL transport only. A database that holds captured
memory refuses that transport; use memory peers (below) instead.

#### Memory peers and the host inventory

Captured memory moves between machines only through the structured replication protocol, which
`session-sync push|pull|sync <name>` uses when `memory.sync` names the peer. A `user@host:/path`
argument is never accepted for it.

**Set a peer up with one command.** On the machine that will start transfers, with ordinary SSH
access to the other machine and StudyLoop installed on both:

```bash
session-sync peer add macmini --scope personal   # add --host 192.168.1.12 if it is not in the inventory
session-sync push macmini
```

`peer add` does the following, and running it again changes nothing that is already in place:

1. Creates `~/.ssh/studyloop_replica` (ed25519, no passphrase) if it does not exist. The key is
   separate from your login key on purpose: the other machine binds it to one command, so it can
   never open a shell.
2. Pins the peer's host key in `~/.ssh/studyloop_known_hosts`. It pins without asking only when
   your own `~/.ssh/known_hosts` already holds that exact key; otherwise it shows the fingerprint
   and asks, or takes `--fingerprint SHA256:...`.
3. Adds the `memory.sync.peers.<name>` grant to `config.yaml`. Your comments and layout are kept
   and the previous file is saved beside it as `config.yaml.bak-<timestamp>`. A new grant needs
   `--scope`; an existing grant's scopes are left alone.
4. Logs in to the peer with your ordinary SSH and runs `session-sync peer accept` there. That
   names the machine (`memory.sync.node_id`), adds the reciprocal grant, creates any project the
   two sides must share, and adds the `authorized_keys` line that binds the replica key to
   `session-sync serve`. A project root is copied only when the same path under your home
   directory exists on the peer; check the roots it reports.
5. Runs `session-sync peer check` and prints the result.

If step 4 cannot run (no SSH access, or an older StudyLoop on the peer), `peer add` prints the
exact `session-sync peer accept ...` command to run on the peer yourself. `--no-remote` skips
the login and only prints it. Transfers start from the machine where you ran `peer add`; to
start them from the other machine too, run `peer add` there.

`session-sync peer check <name>` tests an existing peer step by step; see
[Troubleshooting](troubleshooting.md#session-sync-says-a-peer-ended-the-connection).

The rest of this section describes what those commands write, for setting a peer up by hand.
The inventory lives under `memory.sync`, beside the per-peer grants:

```yaml
memory:
  sync:
    node_id: macbook                          # this machine's peer name
    username: your-user                       # default SSH user for every host
    db_path: ~/.config/studyloop/sessions.db  # default database of each machine
    hosts:
      macmini:
        ip_address:
          primary: 192.168.1.12               # tried first
          secondary: 192.168.1.22             # used when the primary is unreachable
      laptop:
        ip_address: {primary: 192.168.1.15}
        username: other-user                  # per-host override
    peers:
      macmini:
        allowed_scopes: [personal]
        ssh:
          identity_file: ~/.ssh/studyloop_replica   # absolute path after ~ expansion
          known_hosts: ~/.ssh/studyloop_known_hosts
```

- **Host.** `ssh.host` if the grant sets one; otherwise `hosts.<peer>.ip_address.primary`, then
  `secondary`. With two addresses `session-sync` checks that the SSH port accepts a TCP
  connection before choosing; one address is passed straight to `ssh`.
- **Host key.** For a host taken from the inventory, `ssh` looks the key up in the
  `known_hosts` file under the peer name (`HostKeyAlias=<peer>`), not under the address, so one
  entry verifies the primary and the secondary. Record it once, after checking the fingerprint
  out of band, with the peer name in place of the address:

  ```bash
  ssh-keyscan -t ed25519 192.168.1.12 | sed 's/^[^ ]*/macmini/' >> ~/.ssh/studyloop_known_hosts
  ssh-keygen -lf ~/.ssh/studyloop_known_hosts   # compare with the fingerprint on macmini
  ```

  A grant that sets `ssh.host` keeps the usual lookup under that host name.
- **User**, lowest to highest precedence: `memory.sync.username`, `hosts.<peer>.username`,
  `ssh.user`, then `--user NAME` on `session-sync push`, `pull` or `sync`
  (`session-sync all` uses the inventory).
- **`db_path`** describes a machine's *own* database: its `hosts.<node_id>.db_path`, else the
  top-level `db_path`. Each side serves the database its own StudyLoop uses, so a client never
  chooses the remote file: a peer's `db_path` takes effect only in that peer's own config, and
  there is no command-line option for the remote database. When `db_path` names a different
  file from the one StudyLoop uses (`database.path`), replication is refused. `--db` selects a
  local database and skips that check.
- **The grant is explicit.** A host listed only in `hosts` is not a peer: it needs a
  `peers.<name>` entry with `allowed_scopes`, `ssh.identity_file` and `ssh.known_hosts`, and the
  far side needs the reciprocal grant plus an `authorized_keys` forced command that runs
  `session-sync serve --peer <this node_id>` for that key. `session-sync peer add <name>`
  creates all of it.

`session-sync endpoints` lists each peer with its addresses in try order and its resolved user.
When a peer hangs up before answering, the error names it and what to check there; see
[Troubleshooting](troubleshooting.md#session-sync-says-a-peer-ended-the-connection).

### Study Topics

```yaml
topics:
  - name: Python
    slug: python
    obsidian_path: 2-Areas/Study/Python
    tags: [python, programming]

  - name: SQL
    slug: sql
    obsidian_path: 2-Areas/Study/SQL
    tags: [sql, databases]
```

| Field | Description | Default |
|-------|-------------|---------|
| `topics[].name` | Display name for the topic | required |
| `topics[].slug` | URL-safe identifier | required |
| `topics[].obsidian_path` | Path relative to `obsidian_base` | required |
| `topics[].tags` | Keywords for session search matching | `[]` |

### Database & Search Settings

```yaml
database:
  path: ~/.config/studyloop/sessions.db
  backup_dir: ~/.config/studyloop/backups

thresholds:
  warning_mb: 100
  critical_mb: 500

semantic_search:
  model: all-mpnet-base-v2    # embedding model
  min_content_length: 50
  auto_embed: true
  hybrid: false  # explicit true/false always wins on every surface; omit the
                 # key entirely to take the calling surface's own default --
                 # see the mode-by-surface table in
                 # docs/architecture/session-memory/README.md
```

Embed the backlog with `session-maint embed` (`--model`, `--budget-seconds`,
`--batch-size`, `--replace-model`, `--lock-timeout` to outwait the export hook), audit alignment with `session-maint
embed-check [--fix]`; `studyloop doctor` reports the same state as
`embeddings_alignment`.

If `query_encoder` resolves to `onnx` (the fast query-side path, `auto` or
an explicit `onnx`), the query encoder also needs its own pinned artefact
(`onnx/model.onnx` + tokenizer files) in the local Hugging Face cache.
Nothing fetches it implicitly — not a search, not the SessionEnd export
hook — because a query must never trigger a download. Fetch and verify it
once with `session-maint fetch-query-encoder [--model NAME]`;
`studyloop doctor` reports the same state as `query_encoder_artefact` and
`doctor --fix` runs the fetch for you.

Environment variable overrides:
- `DATABASE_PATH` — override database location
- `LOG_LEVEL` — set logging level (DEBUG, INFO, WARNING, ERROR)
- `EMBEDDING_MODEL` — override embedding model
- `STUDYLOOP_RETRIEVAL_MODE` — override the retrieval mode (`lexical` or
  `hybrid`) for a single process, ahead of `semantic_search.hybrid`
- `WARNING_THRESHOLD_MB` — override `thresholds.warning_mb`
- `CRITICAL_THRESHOLD_MB` — override `thresholds.critical_mb`

### Web Terminal Settings

```yaml
# Web dashboard
web_port: 8567       # web dashboard port (default 8567)
browser: ""          # auto-open browser: chrome, safari, firefox, brave, or empty for system default
lan_password: ""     # persistent LAN password (auto-generated per session if empty)
```

> **`ttyd_port` is removed.** ttyd has been fully retired: nothing installs,
> starts, or reads a ttyd process any more, and the key is no longer
> recognised by `load_settings()`. The browser terminal is xterm.js over a
> same-origin WebSocket and never had a ttyd surface. If your `config.yaml`
> still has a `ttyd_port` line from before the retirement, it does nothing —
> `studyloop doctor` names it as an unknown/retired key so you know to
> delete it.

### TTS Voice Settings

```yaml
tts:
  backend: kokoro        # kokoro | openvox | qwen3 | macos
  voice: am_michael      # kokoro voice (am_michael, af_heart, bf_emma, etc.)
  speed: 1.5             # 0.5 = slow, 1.0 = normal, 1.5 = fast
  macos_voice: Samantha
```

Kokoro server profile — used by `study-speak` **and** by the web app:

```yaml
tts:
  backend: openvox
  openvox_base_url: http://127.0.0.1:8000/v1   # or :8880/v1 for VoiceMode / the container
  openvox_model: kokoro
  openvox_voice: bf_emma
  openvox_language: en
  openvox_response_format: wav
  openvox_timeout: 30

  # Kokoro/Qwen/macOS fallback settings still apply.
  voice: am_michael      # kokoro voice (am_michael, af_heart, bf_emma, etc.)
  speed: 1.5             # 0.5 = slow, 1.0 = normal, 1.5 = fast
  macos_voice: Samantha
```

The `openvox_*` keys are named that way for historical reasons and accept **any** OpenAI-compatible Kokoro endpoint — OpenVox, VoiceMode, or the container. Only the URL changes between them. To repoint for one command without editing the file:

```bash
STUDYLOOP_TTS_BASE_URL=http://127.0.0.1:8880/v1 \
  STUDYLOOP_TTS_VOICE=bf_lily studyloop recap today --speak
```

`STUDYLOOP_TTS_MODEL` works the same way. All three override the config **file** only.

Test the server voice:

```bash
study-speak "StudyLoop is speaking through a Kokoro server." -b openvox
studyloop doctor --category voice
```

If the server is not running or is busy, StudyLoop falls back to the existing local voice path so the study session can continue.

## Obsidian Vault Setup

studyloop expects your study notes in directories under your Obsidian vault. The structure is flexible — just point each topic's `obsidian_path` at the right directory.

Example vault layout:

```
~/Obsidian/
├── Personal/
│   ├── 2-Areas/
│   │   └── Study/
│   │       ├── Courses/
│   │       │   ├── ArjanCodes/       ← Python topic
│   │       │   └── DataCamp/         ← SQL topic
│   │       ├── Mentoring/
│   │       │   ├── Python/           ← AI-generated teaching moments
│   │       │   ├── Databases/
│   │       │   └── Data-Engineering/
│   │       └── Study-Plans/
│   └── AgentMemory/                  ← created by `session-export --obsidian`
│       ├── 2026-06-01-claude-code-myproject-1a2b3c4d.md
│       └── MOC/
│           ├── _index.md             ← project index
│           └── myproject.md          ← per-project session list
```

studyloop syncs `.md`, `.pdf`, and `.txt` files. It skips:
- Files under 100 bytes
- Obsidian metadata files (`.obsidian/`, index files)
- Common non-content directories (`node_modules`, `__pycache__`)

### Obsidian session-memory export

`session-export --obsidian` writes one Markdown note per AI coding session into
`<vault>/AgentMemory/`, in addition to the SQLite export. This is **opt-in** and
shared across the supported harnesses — Kiro CLI, Codex, Claude Code, OpenCode,
pi, Grok Build, and Antigravity CLI all flow into the same folder, keeping
curated study notes untouched.

Each note carries Dataview-ready frontmatter so vault dashboards pick them up:

```yaml
---
type: agent-memory
id: 2026-06-01-claude-code-myproject-1a2b3c4d
created: 2026-06-01
source_tool: claude_code
source_project: myproject
session_id: <full id>
tags: [agent-memory, claude_code]
date: 2026-06-01
content_hash: 39fa1138   # drives idempotent re-export
---
```

Enable it three ways:

1. **Per-run:** `session-export --obsidian` (or `--obsidian-backfill` for all history).
2. **Config:** set `obsidian.export_enabled: true` (see the `obsidian:` block under
   [Manual Configuration](#manual-configuration)).
3. **Setup wizard:** `studyloop setup` asks whether to enable export at the Obsidian step.

`studyloop doctor` validates the vault path, checks for the `.obsidian/` marker, and
(when export is enabled) confirms the memory directory is writable.


Legacy NotebookLM sync/audio commands are not part of the current session-memory
export path. Use `session-export --obsidian` for Obsidian memory notes and the
local content pipeline for flashcards and quizzes.

## Session Database

The session database stores exported AI conversations from all your tools. It powers spaced repetition, struggle detection, and session search.

### Populate the database

```bash
# Export from all detected sources
session-export

# Export specific sources
session-export --sources claude --sources codex
session-export --sources opencode --sources pi

# One-harness convenience flags
session-export --claude-only
session-export --kiro-only
session-export --codex-only
session-export --grok-only
session-export --opencode-only
session-export --pi-only
session-export --kirocrew-only   # KiroCrew transcripts (export-only source)

# Also write Obsidian session-memory notes (see Obsidian Vault Setup above)
session-export --obsidian
session-export --obsidian --obsidian-backfill   # one-time: all history
```

Supported `--sources` values: `kiro`, `codex`, `claude`, `grok`, `opencode`, and `pi`.
Repeat `--sources` when selecting more than one.

Exports of the same database queue behind each other: a run that finds another
`session-export` (a stop hook's, the launchd sweep's) holding the lock file beside
the database waits for it and says whom it waits for. `--lock-timeout` (default
120 s) bounds that wait and SQLite's own wait for other writers; a lock still held
at the deadline is one line naming the writer and exit code 1. The installed stop
hooks pass a `--lock-timeout` under their harness's hook timeout (Claude Code 25 s,
Kiro 8 s, Codex 15 s) so a queued hook export fails with a logged reason rather
than being killed silently. See the
[CLI reference](cli-reference.md#concurrent-exports).

The reliability candidate also adds `session-repair`: inspect an existing database
first, then explicitly apply recovery with a backup. Follow the
[conversation memory guide](session-memory.md) for repair, verification and limits.

### Schedule a sweep

The stop hooks export each session as it ends. For what they miss (a harness
without a hook, a hook its harness killed, a session closed while the machine
slept) schedule a full export every two hours:

```bash
studyloop install sweep              # launchd agent on macOS, systemd user timer on Linux
studyloop install sweep --uninstall  # unload and remove it again
```

On macOS this writes and loads `~/Library/LaunchAgents/com.studyloop.export-sweep.plist`
and retires a hand-made `com.sessionweaver.export-sweep`
job if one is there; on Linux it writes and enables
`~/.config/systemd/user/studyloop-export-sweep.{service,timer}` (on a headless host,
`loginctl enable-linger $USER` once so the timer runs without a login session). The
sweep logs to
`~/.local/share/studyloop/logs/export-sweep.{log,err}` and waits up to 600 s for a
running hook export instead of competing with it. `studyloop doctor` reports it under
`harness`. Details in the [CLI reference](cli-reference.md#scheduled-sweep).

### Verify it's working

```bash
session-query stats-cmd            # Show database statistics
session-query list --since last-7-days  # List recent sessions
session-query search-cmd "python"  # Search across all sessions
```

## Content Pipeline

The content pipeline converts local study sources into review artefacts that support interactive study sessions. The primary path is local quiz, flashcard, and hands-on practice generation.

### Install content dependencies

```bash
# Repo-local PDF splitting and local content processing
uv sync --all-packages --extra content

# Or refresh the global CLI with the documented feature set
studyloop install tools
```

### Configure study sources

The default study material source is `~/Obsidian/Personal/Study`.

```yaml
# ~/.config/studyloop/config.yaml
content:
  base_path: ~/study-materials
  study_paths:
    - ~/Obsidian/Personal/Study
```

### Typical workflow

```bash
# 1. Preview available sources
studyloop content discover

# 2. Generate local flashcards, quizzes, and hands-on practice
studyloop content generate-cards ~/Obsidian/Personal/Study/Python --course python
studyloop content generate-practice ~/Obsidian/Personal/Study/Python --course python

# 3. Review
studyloop web
```

See the [CLI Reference](cli-reference.md) for all available commands.

## Cross-Machine Sync

Both tools support syncing state across machines via SSH.

### Session database sync

```bash
session-sync push macmini        # Push sessions to a named host
session-sync pull macbookpro     # Pull sessions from a named host
session-sync sync work-macbook   # Two-way sync with a host
session-sync endpoints           # List all configured remote hosts
session-sync all                 # Push every peer, then pull every peer
```

These commands read host definitions from `~/.config/studyloop/config.yaml`
(the `hosts` section). See [Host Configuration](#host-configuration) for the schema.
`all` reconciles shared sessions as well as new ones, so repaired messages can
transfer without a changed session timestamp. Initial seeding can copy the whole
selected database. Only configure destinations allowed to receive all of it;
this transport has no enforced work/personal filter or propagated forgetting.
See [conversation memory and sync](session-memory.md#sync-permitted-databases).

## Scheduling Status

Scheduled sync is not currently shipped. Use system cron/launchd manually if
needed, or track scheduling in the roadmap. The scheduled *export* sweep is
shipped: `studyloop install sweep` (see [Schedule a sweep](#schedule-a-sweep)).

## Windows (WSL2)

The toolkit runs on Windows via WSL2 (Windows Subsystem for Linux).

### Prerequisites

1. Install WSL2 with Ubuntu: `wsl --install -d Ubuntu`
2. Inside WSL2, install uv (the installer then provides Python 3.12 itself; 3.12 and 3.13 are the tested versions):
   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```
3. Clone and install as normal (all commands run inside WSL2)

### What works

- All CLI tools (`studyloop`, `session-export`, `session-query`, etc.)
- kiro-cli and Claude Code (terminal-based)
- SQLite database, FTS5 search, session sync
- Cron scheduling (enable with `sudo service cron start` or systemd)
- Git, pre-commit, ruff, pyright, pytest

### Differences from macOS

| Feature | macOS | WSL2 |
|---------|-------|------|
| Scheduling | launchd (automatic) | cron (enable manually) |
| Calendar MCP | Apple Calendar or Google | Google Calendar only |
| Reminders | Apple Reminders (native notifications) | Google Calendar reminders |
| Obsidian vault | `~/Obsidian/` | `/mnt/c/Users/<name>/Obsidian/` |
| PDF rendering | `brew install pandoc mactex` | `sudo apt install pandoc texlive-xetex` |
| Claude Desktop | Native app | Runs on Windows side |

### Connecting WSL2 MCP servers to Claude Desktop (Windows)

Claude Desktop runs on Windows but can connect to MCP servers inside WSL2:

```json
{
  "mcpServers": {
    "study-tools": {
      "command": "wsl",
      "args": ["--", "npx", "-y", "your-mcp-server"]
    }
  }
}
```

### Obsidian vault path

If your Obsidian vault is on the Windows filesystem, configure the path in `~/.config/studyloop/config.yaml`:

```yaml
obsidian_base: /mnt/c/Users/YourName/Obsidian
```

For better performance, consider keeping the vault inside WSL2's native filesystem (`~/Obsidian/`) and syncing with Obsidian Sync or Git.

## Verify Installation

After installing and configuring, run the health check to make sure everything is working:

```bash
studyloop doctor
```

This checks Python version, installed packages, config validity, databases, optional dependencies, and AI agent definitions. You'll see a colour-coded table:

- Green tick = healthy
- Yellow ! = warning (often auto-fixable)
- Red cross = failure (needs attention)
- Blue i = informational (optional)

If issues are found:

```bash
studyloop doctor --fix         # Apply safe local repairs first
studyloop upgrade --dry-run    # Preview package/database/agent upgrades
studyloop upgrade              # Apply package/database/agent upgrades
```

For machine-readable output (used by CI pipelines and AI agents):

```bash
studyloop doctor --json
```

### AI-Guided Setup

If you're using an AI coding assistant, the **install-mentor agent** can guide you through the entire setup process conversationally. It automatically detects your environment, installs packages, runs `studyloop doctor`, and fixes issues.

The prompt lives at `agents/shared/install-mentor.md` and is intended for the
supported harnesses: Kiro CLI, Codex, Claude Code, OpenCode, pi, Grok Build, and
Antigravity CLI.

For example, in Claude Code or Codex:
```
Read agents/shared/install-mentor.md and follow its instructions to set up studyloop
```

## Troubleshooting

### First step: run `studyloop doctor`

Before investigating specific issues, always start with the health check:

```bash
studyloop doctor
```

This will identify most common problems and tell you how to fix them. Run
`studyloop doctor --fix` first for safe local repairs. Use
`studyloop upgrade --dry-run` before package/database/agent upgrades.

### `studyloop: command not found`

The package isn't on your PATH. Either:
- Run via `uv run studyloop` instead
- Or ensure `uv sync` completed successfully and your shell can find uv-installed scripts

### `ModuleNotFoundError: No module named 'studyloop'`

If `~/.local/bin/studyloop` exists but fails while importing `studyloop.cli`,
the generated launcher is present but its editable uv tool environment is stale
or no longer points at the checkout. This can happen after moving the repository,
renaming the package, or updating the workspace without refreshing the global
tool. Do not edit `~/.local/bin/studyloop`; uv generates that file.

From the repository root, use the project-owned repair first:

```bash
./scripts/install.sh --tools-only
```

This force-refreshes the workspace tools and runs the installed-CLI smoke checks.
To recreate only the StudyLoop tool environment, use the equivalent scoped
command:

```bash
uv sync --all-packages
uv tool install --editable './packages/studyloop[all]' \
  --with-editable './packages/agent-session-tools[all]' \
  --force
```

Verify that the global tool and the current checkout report the same version:

```bash
studyloop --version
uv run studyloop --version
```

Both versions should match `packages/studyloop/pyproject.toml`. If they do not,
run `uv tool list --show-paths` to identify which tool environment supplies the
global launcher.

### `session-export` finds no sessions

Check that the AI tool's data directory exists:
- Claude Code: `~/.claude/projects/`
- Kiro CLI: `~/Library/Application Support/kiro-cli/data.sqlite3` (macOS, older kiro-cli) and
  `~/.kiro/sessions/cli/` (kiro-cli 3.x, one `<uuid>.json` + `<uuid>.jsonl` per session); both
  are read under the same `kiro` source, and a directory-store session already exported by
  KiroCrew (see below) is skipped there to avoid a duplicate. kiro-cli 3.8 and later write each
  chat to `~/.kiro/sessions/<workspace id>/sess_<uuid>/` (`session.json` + `messages.jsonl`),
  which is read under the same source
- KiroCrew: `~/.kiro/crew/sessions/` (or `$KIROCREW_HOME/sessions/`); only transcripts with conversation rows are stored, cron stubs count as `empty`
- Codex CLI: exported from Codex transcript storage if present on this machine
- OpenCode: `~/.local/share/opencode/storage/`
- pi: `~/.pi/agent/sessions/`
- Grok Build: `~/.grok/sessions/`, searched recursively for `chat_history.jsonl`, or `$GROK_HOME/sessions/`
- Antigravity CLI: `~/.gemini/antigravity-cli/brain/*/.system_generated/logs/transcript.jsonl`
- Antigravity Desktop: `~/.gemini/antigravity/brain/...`, the same layout as the CLI — export-only, and unverified against a real Desktop install (see [Agent Installation § Antigravity CLI](agent-install.md#antigravity-cli))

For pi or OpenCode, run `studyloop doctor --category agents` first, then use the
general [Troubleshooting](troubleshooting.md) guide with the harness's own CLI
output.

### `studyloop review` shows nothing

The session database may be empty. Run `session-export` first to populate it, then `studyloop review` can check your study history.

### Config file not loading

studyloop looks for config at `~/.config/studyloop/config.yaml`. Override with:
```bash
export STUDYLOOP_CONFIG=/path/to/your/config.yaml
```

### Database too large

```bash
session-maint vacuum             # Reclaim space
session-query stats-cmd          # Check current size
session-maint sync-full          # Mirror whole sessions into the full database (needs database.full_db_path)
session-maint prune --days 30    # Preview what sync-full has verified there; add --no-dry-run to remove it
```

To move old sessions out of the everyday database, point `database.full_db_path` at a second
database file, usually on a larger or external disk:

```yaml
database:
  full_db_path: /Volumes/<external-drive>/StudyLoop/DB/sessions_full.db
```

`sync-full` keeps that file as a one-way mirror of the everyday database:

- **Before it runs.** `database.full_db_path` is set and names a different file from the everyday
  database, the everyday database is on the current schema, and it has never replicated with a
  peer (it holds no peer-replication history). A configuration that scopes memory (`memory.sync`,
  `memory.projects`, or a `memory.default_scope` other than `unclassified`) is refused as before:
  scoped memory moves only through the structured replication protocol.
- **Binding.** The first `sync-full` into an empty or missing full database binds it to this
  everyday database, and from then on it accepts only this one. A full database that already holds
  sessions but was never bound (made by an older StudyLoop, copied, or another machine's) is
  refused, and so is one bound to a different everyday database. Point `database.full_db_path` at a
  new file rather than reusing one, and keep the old file: it may hold sessions that are no longer
  anywhere else.
- **What it copies.** Whole sessions with their messages and file references; the memory captured
  from them (evidence, assertions, observations and the links between them); session notes, tags
  and learning metadata; your learner records (study sessions, teach-backs, parked topics, study
  notes, practice attempts, the parking board's columns) and the concept graph they point at.
  Deletions and permanent forgets reach the full database first, so a forgotten session is never
  brought back; deleting an owned record (a note, a parked topic) retires it, and the retirement is
  one of those controls, so the full database drops its copy too. An edit of a mutable record is
  mirrored as an update; a plain delete of an unowned row (a parking board column) leaves the old
  row in the full database — it is an archive.
  Captured memory is never overwritten: if the full database holds a different version of the same
  record, `sync-full` refuses instead.
- **What it never copies.** This machine's own state — access generations, replication receipts and
  peer history, policy and lifecycle mode, capture runs, retention origins, quarantine. The full
  database's search index follows the rows it receives; embeddings are not copied. StudyLoop's own
  application tables in the same file (card reviews and review sessions, study plans and their
  checkpoints, practice-check events) are not mirrored either: `prune` never touches them, and the
  full database is not their backup.
- **Repeated runs.** A run with nothing new copies nothing. With `database.full_db_path` set,
  StudyLoop also starts a quiet `sync-full` in the background after exports and study-session
  starts (`database.sync_mode`); it prints nothing, so run `session-maint sync-full` by hand to see
  why it refused.
- **A refusal** prints `❌`, a reason code and the fix, and copies no session or memory row into
  the full database (the first-run binding and the permanent controls are written before content,
  so those may already be there). Each reason is explained in
  [Troubleshooting](troubleshooting.md#session-maint-sync-full-refuses).

`prune` removes from the everyday database only the sessions the full database verifiably holds,
together with everything else `sync-full` copies from this database, and keeps any session that owns
learner records; run `sync-full` first. `session-maint archive` is deprecated (it copies sessions
and messages only, into a file nothing in StudyLoop reads) and will be removed in the release after
the one that ships the mirror; until then it behaves as before.
