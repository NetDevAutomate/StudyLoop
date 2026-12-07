"""Centralized configuration loader for studyloop.

Loads from ~/.config/studyloop/config.yaml with sensible defaults.
All configuration types, topic mapping, and path resolution live here.
"""

from __future__ import annotations

import fcntl
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import click
import yaml

if TYPE_CHECKING:
    from collections.abc import Callable

CONFIG_DIR = Path.home() / ".config" / "studyloop"
LEGACY_CONFIG_DIR = Path.home() / ".config" / "studyctl"
DEFAULT_DB = CONFIG_DIR / "sessions.db"
DEFAULT_STATE_DIR = Path.home() / ".local" / "share" / "studyloop"
MAX_ACTIVE_TOPICS = 3

_CONFIG_PATH = Path(os.environ.get("STUDYLOOP_CONFIG", CONFIG_DIR / "config.yaml"))
_MIGRATION_CHECKED = False


def _default_session_db() -> Path:
    """Resolve the session DB default, honouring ``STUDYLOOP_DB``.

    Same fallback semantics as :func:`get_db_path` — an explicit config key
    still wins, because it is applied after the dataclass is constructed.

    This exists because the session DB path is resolved in three independent
    places: :func:`get_db_path`, this field (read by
    ``history/_connection.py``), and
    ``agent_session_tools.config_loader.get_db_path``. All three must honour
    the override or a test run reaches the learner's real database through
    whichever one was missed. See
    ``private-docs/0005-vendor-picker-lists-repo-directories.md``.
    """
    if env_db := os.environ.get("STUDYLOOP_DB"):
        return Path(env_db).expanduser()
    return DEFAULT_DB


def _default_state_dir() -> Path:
    """Resolve the state directory, honouring ``STUDYLOOP_STATE_DIR``.

    Read at call time rather than import time so a test (or a subprocess it
    spawns) can redirect writable state away from the learner's real
    ``~/.local/share/studyloop``. Caches persisted there are trusted on read,
    so a leaked test artefact becomes a production defect — see
    ``private-docs/0005-vendor-picker-lists-repo-directories.md``.
    """
    if env_dir := os.environ.get("STUDYLOOP_STATE_DIR"):
        return Path(env_dir).expanduser()
    return DEFAULT_STATE_DIR


def _maybe_migrate_legacy_config() -> None:
    """One-shot copy ~/.config/studyctl/ -> ~/.config/studyloop/ on first run.

    Runs at most once per process. Only activates when the legacy dir exists
    and the new dir does not — no data is overwritten. The legacy dir is
    left in place for rollback; callers can delete it manually later.
    """
    global _MIGRATION_CHECKED
    if _MIGRATION_CHECKED:
        return
    _MIGRATION_CHECKED = True

    if os.environ.get("STUDYLOOP_SKIP_LEGACY_MIGRATION"):
        return
    if CONFIG_DIR.exists():
        return
    if not LEGACY_CONFIG_DIR.exists():
        return

    try:
        import shutil as _shutil

        _shutil.copytree(LEGACY_CONFIG_DIR, CONFIG_DIR, dirs_exist_ok=False)
    except OSError:
        # Migration is best-effort. If copy fails, leave both dirs alone and
        # let the user resolve manually. Silent failure is safer than raising
        # on every CLI invocation.
        return


class ConfigError(click.ClickException):
    """User-facing error for invalid studyloop configuration."""


# File extensions we sync as sources
SYNCABLE_EXTENSIONS = {".md", ".pdf", ".txt"}

# Skip patterns -- files/dirs that are never worth syncing
SKIP_PATTERNS = {
    ".space",
    ".checkpoint.json",
    "def.json",
    ".obsidian",
    "node_modules",
    "__pycache__",
}

# Files that are low-value noise (Obsidian metadata, empty templates, etc.)
SKIP_FILENAMES = {
    "Courses.md",  # Index file, not content
}

# Minimum file size to sync (skip empty/stub files)
MIN_FILE_SIZE = 100  # bytes


def _get_username() -> str:
    """Get current username safely (works in cron, CI, and non-interactive environments)."""
    try:
        return os.getlogin()
    except OSError:
        import getpass

        return getpass.getuser()


@dataclass
class TopicConfig:
    """Configuration for a single study topic."""

    name: str
    slug: str
    obsidian_path: Path
    notebook_id: str = ""
    tags: list[str] = field(default_factory=list)


@dataclass
class KnowledgeDomain:
    """Configuration for a knowledge domain used in concept bridging."""

    domain: str
    anchors: list[str] = field(default_factory=list)


@dataclass
class KnowledgeDomainsConfig:
    """Configuration for the knowledge bridging system."""

    primary: str = "networking"
    anchors: list[dict[str, str | int]] = field(default_factory=list)
    secondary: list[KnowledgeDomain] = field(default_factory=list)


@dataclass
class NotebookLMConfig:
    """Configuration for Google NotebookLM integration."""

    enabled: bool = False


@dataclass
class ContentConfig:
    """Configuration for the content pipeline (pdf-by-chapters absorption)."""

    base_path: Path = field(default_factory=lambda: Path.home() / "study-materials")
    study_paths: list[Path] = field(
        default_factory=lambda: [Path.home() / "Obsidian" / "Personal" / "Study"]
    )
    notebooklm_timeout: int = 900
    inter_episode_gap: int = 30
    default_types: list[str] = field(default_factory=lambda: ["audio"])
    pandoc_path: str = "pandoc"


@dataclass
class PomodoroConfig:
    """Configuration for the Pomodoro timer (web UI + TUI sidebar)."""

    focus: int = 25  # minutes
    short_break: int = 5
    long_break: int = 15
    cycles: int = 4  # long break after this many focus blocks


@dataclass
class OllamaBackendConfig:
    """Ollama-specific settings for the card generator."""

    base_url: str = "http://localhost:11434"
    model: str = "qwen2.5:7b"


@dataclass
class BedrockBackendConfig:
    """AWS Bedrock-specific settings for the card generator.

    ``profile`` is tried first; if the profile is missing or the call
    fails with a credential error, ``profile_fallback`` is tried. This
    makes the same config portable across machines where one has the
    prod profile and another only has a local / dev profile. Set the
    fallback to an empty string to disable fallback.

    ``fallback_region`` + ``fallback_model`` enable cross-region
    failover on ``ThrottlingException``. If capacity in the primary
    region (e.g. ``us-east-1``) is exhausted, the generator retries the
    same request once in the secondary region (e.g. ``eu-west-1``)
    using the region-matched inference profile. Leave both empty to
    disable the cross-region fallback.
    """

    # Inference profile ID on Bedrock (cross-region endpoint). Sonnet 4.6
    # is only invokable via an inference profile, not by the raw model ID.
    model: str = "us.anthropic.claude-sonnet-4-6"
    region: str = "us-east-1"
    profile: str = "bedrock-prod"
    profile_fallback: str = "bedrock-local"
    # Bedrock Converse API's maxTokens. Flashcard / quiz outputs rarely
    # exceed 4k tokens; 8k gives headroom for quiz decks.
    max_tokens: int = 8000
    # Optional region fallback on ThrottlingException. If both are set,
    # a throttled call in ``region``/``model`` retries once in
    # ``fallback_region`` using ``fallback_model``.
    fallback_region: str = "eu-west-1"
    fallback_model: str = "eu.anthropic.claude-sonnet-4-6"


@dataclass
class CardGeneratorConfig:
    """Configuration for the local card generator (flashcards + quizzes).

    Wired by ``content.generators.get_generator()``. The ``backend`` field
    selects which provider-specific sub-config is used. Providers that
    aren't the active backend are still loaded with defaults so switching
    backends is a one-line config change.
    """

    # Default to Ollama -- fully offline, zero-cost, no credential setup.
    # Set ``backend: bedrock`` in config.yaml for higher-quality cards
    # via Claude on AWS Bedrock (requires AWS credentials). Or use
    # ``openai_compat`` / ``anthropic_compat`` with a ``provider`` slug
    # from content/generators/provider_profiles.py for OpenAI,
    # OpenRouter, Gemini, or Anthropic.
    backend: str = "ollama"
    # Registry slug for ``*_compat`` backends. Empty for legacy backends
    # (ollama, bedrock) -- they ignore this field.
    provider: str = ""
    # Curated model id within the chosen provider's profile. Empty
    # defaults to the profile's first cheap-tier entry.
    model: str = ""
    # Low temperature -- flashcards want deterministic factual output,
    # not creative variance. Applies to every backend.
    temperature: float = 0.1
    # Retries on JSON parse / schema validation failure. Transport errors
    # do not retry (backend dead = backend dead).
    max_retries: int = 2
    # HTTP / SDK request timeout in seconds. 14B-class models can be slow
    # on cold start; 180 s gives head-room without hanging the CLI.
    request_timeout: float = 180.0
    # Concurrency for multi-source generation. One worker per source file.
    # Bedrock throttles around 4 concurrent Converse calls per account;
    # Ollama serialises at the model level anyway.
    max_workers: int = 4
    # Per-backend sub-configs. Only the one matching ``backend`` is used
    # at runtime, but all are loaded so switching backends is config-only.
    ollama: OllamaBackendConfig = field(default_factory=OllamaBackendConfig)
    bedrock: BedrockBackendConfig = field(default_factory=BedrockBackendConfig)


@dataclass
class ObsidianConfig:
    """Configuration for the Obsidian vault session-memory export."""

    export_enabled: bool = False
    vault_path: Path = field(default_factory=lambda: Path.home() / "Obsidian" / "Personal")
    memory_dir: str = "AgentMemory"
    moc_dir: str = "AgentMemory/MOC"
    backlinks: bool = True
    granularity: str = "both"


#: Test-isolation override for the default second-brain vault root.
#:
#: Deliberately NOT a provider switch (ADR-0010 forbids selecting a provider
#: from the environment, because that would authorise writes into the learner's
#: own files without a deliberate config change). This only moves the DEFAULT
#: location, and only matters once a provider is configured.
#:
#: It has to be read here, at call time, rather than monkeypatched in a fixture:
#: ``dataclasses`` binds a ``default_factory`` into the generated ``__init__``
#: when the class is created, so reassigning the ``Field``'s attribute later is
#: ignored — and a monkeypatched attribute does not cross a subprocess boundary,
#: which a CLI test needs. Same pattern as ``STUDYLOOP_STATE_DIR`` and
#: ``STUDYLOOP_DB`` above.
SECOND_BRAIN_VAULT_ENV = "STUDYLOOP_SECOND_BRAIN_VAULT"

#: Providers a learner may select for ``second_brain.provider``.
SECOND_BRAIN_PROVIDERS = ("none", "obsidian", "xtiles")

#: Keys the optional Obsidian CLI adapter used, withdrawn before 0.2.0 shipped.
#:
#: Reported as an error rather than ignored. A learner who wrote ``daily_note: true``
#: asked for a write into their own daily note; silently dropping the key would let
#: them believe it was still happening. There is no migration to perform -- the file
#: writer was always what produced the final bytes -- so naming the keys and saying
#: they are gone is the whole of it.
_RETIRED_SECOND_BRAIN_KEYS = frozenset({"use_cli", "vault_name", "template", "daily_note"})


def _default_second_brain_vault() -> Path:
    """The vault root used when nothing in the config names one."""
    if env_vault := os.environ.get(SECOND_BRAIN_VAULT_ENV):
        return Path(env_vault).expanduser()
    return Path.home() / "Obsidian" / "Personal"


@dataclass
class SecondBrainConfig:
    """Configuration for the optional second-brain layer (R-84, ADR-0010).

    Default ``provider: none``: with no section at all StudyLoop imports no
    backend, writes no file and offers nothing. An existing Obsidian vault in
    the config is a LOCATION, never consent — a learner who set one up for the
    session-memory export has not asked for study notes to appear in it.

    ``vault_path`` is resolved once, at settings load, from the raw config keys
    (see ``load_settings``); a directly constructed instance keeps the default
    below.
    """

    provider: str = "none"
    vault_path: Path = field(default_factory=_default_second_brain_vault)
    #: StudyLoop-owned folder inside the vault. Relative, no ``..``: every
    #: write target must resolve under the vault root.
    folder: str = "Study"
    #: Add ``[[wikilinks]]`` to the learner's own notes when the export sink's
    #: topic matcher is importable.
    backlinks: bool = True
    #: Reviewed xTiles destination retained independently of provider consent.
    xtiles_destination_url: str | None = None


def _default_agent_priority() -> list[str]:
    """The launch-priority default: every release harness, in contract order.

    Derived rather than listed. A hand-maintained literal here silently went
    stale each time the harness contract changed (it still said five harnesses
    after Grok Build was re-admitted), and the drift is invisible because
    ``detect_agents`` appends un-listed registry entries at the end anyway --
    the harness still launches, just never at the priority the contract implies.
    Imported lazily to keep ``settings`` importable from ``harnesses`` consumers.
    """
    from studyloop.harnesses import RELEASE_HARNESSES

    return list(RELEASE_HARNESSES)


@dataclass
class AgentsConfig:
    """Configuration for AI agent detection and priority."""

    priority: list[str] = field(default_factory=_default_agent_priority)
    custom: dict[str, dict] = field(default_factory=dict)


@dataclass
class Settings:
    """Application settings loaded from config file."""

    obsidian_base: Path = field(default_factory=lambda: Path.home() / "Obsidian")
    #: Where the user's study notes live. The modern, Obsidian-neutral key.
    #: Empty means "no notes folder configured", which is a supported state: a
    #: learner with no notes uses their study sessions as the source instead.
    #: `notes_base()` resolves this against the legacy `obsidian_base`, so the
    #: internal field above deliberately keeps its name -- renaming it would
    #: touch every topic-path consumer for no user-visible gain.
    notes_path: Path | None = None
    session_db: Path = field(default_factory=_default_session_db)
    state_dir: Path = field(default_factory=_default_state_dir)
    topics: list[TopicConfig] = field(default_factory=list)
    sync_remote: str = ""
    sync_user: str = field(default_factory=lambda: _get_username())
    knowledge_domains: KnowledgeDomainsConfig = field(default_factory=KnowledgeDomainsConfig)
    notebooklm: NotebookLMConfig = field(default_factory=NotebookLMConfig)
    content: ContentConfig = field(default_factory=ContentConfig)
    agents: AgentsConfig = field(default_factory=AgentsConfig)
    card_generator: CardGeneratorConfig = field(default_factory=CardGeneratorConfig)
    web_port: int = 8567
    browser: str = ""  # empty = system default; or "chrome", "safari", "firefox", "brave"
    pomodoro: PomodoroConfig = field(default_factory=PomodoroConfig)
    lan_username: str = "study"  # username for HTTP Basic Auth when using --lan
    lan_password: str = ""  # password for HTTP Basic Auth when using --lan (empty = auto-generate)
    obsidian: ObsidianConfig = field(default_factory=ObsidianConfig)
    second_brain: SecondBrainConfig = field(default_factory=SecondBrainConfig)


def _path(value: object) -> Path:
    """Coerce a config value to an expanded Path."""
    return Path(str(value)).expanduser()


def get_config_path() -> Path:
    """Return the active studyloop config path.

    ``STUDYLOOP_CONFIG`` is resolved lazily so tests and subprocesses can set it
    after module import. ``_CONFIG_PATH`` remains as the fallback compatibility
    hook for existing tests while callers migrate to this public helper.
    """
    if env_path := os.environ.get("STUDYLOOP_CONFIG"):
        return Path(env_path).expanduser()
    return _CONFIG_PATH.expanduser()


def get_config_dir() -> Path:
    """Return the active studyloop config directory."""
    return get_config_path().parent


def _expand_dotted_keys(raw: dict[str, Any]) -> dict[str, Any]:
    """Expand top-level dotted keys into nested mappings.

    In YAML, ``tts.backend: openvox`` is a single flat key named
    ``"tts.backend"`` — NOT ``tts: {backend: openvox}``. Real user configs
    contain the flat form (the doctor's repair hints used to suggest it
    verbatim), and every consumer reads the nested shape, so the flat key was
    silently ignored. Normalising here fixes all consumers at once.

    Rules: dotted keys merge into the nested tree; on conflict an explicit
    nested value wins over a dotted one (the nested form is authoritative);
    non-dict intermediate values are left alone rather than clobbered.
    """
    result: dict[str, Any] = {k: v for k, v in raw.items() if "." not in str(k)}
    for key, value in raw.items():
        if "." not in str(key):
            continue
        parts = str(key).split(".")
        node = result
        for part in parts[:-1]:
            child = node.get(part)
            if not isinstance(child, dict):
                if part in node:
                    # An existing non-dict value occupies this path — the
                    # explicit key wins; drop the dotted variant.
                    break
                child = {}
                node[part] = child
            node = child
        else:
            node.setdefault(parts[-1], value)
    return result


def load_raw_config() -> dict[str, Any]:
    """Load the raw YAML config from the active config path.

    Top-level dotted keys (``tts.backend: x``) are expanded to nested
    mappings (``tts: {backend: x}``); explicit nested values win on conflict.
    """
    _maybe_migrate_legacy_config()
    config_path = get_config_path()
    if not config_path.exists():
        return {}
    try:
        loaded = yaml.safe_load(config_path.read_text())
    except yaml.YAMLError as exc:
        raise ConfigError(
            f"Invalid YAML in {config_path}. Fix the file or rerun 'studyloop config init'."
        ) from exc

    if loaded is None:
        return {}
    if not isinstance(loaded, dict):
        raise ConfigError(
            f"Invalid config in {config_path}: expected a YAML mapping at the top level."
        )
    return _expand_dotted_keys(loaded)


def resolve_study_dirs() -> list[str]:
    """Resolve the directories the review panels scan for decks.

    The web/MCP layers read decks from ``review.directories``; the content
    generator WRITES them under ``content.base_path``. These are two separate
    config keys that MUST agree, but a typical config sets only ``content``
    (the generator's root) and omits ``review`` entirely — so the panels were
    handed ``[]`` and showed nothing, even though decks were on disk.

    Resolution order:
      1. ``review.directories`` when explicitly set (verbatim — power users
         may point the panels at extra roots).
      2. Fallback to ``content.base_path`` (the generator's write root), so a
         freshly generated deck is discoverable with zero extra config.

    Always returns at least one entry (the default ``content.base_path`` when
    nothing is configured) so the panels have a root to scan on a fresh install.
    """
    raw = load_raw_config()
    # A bare ``review:`` key parses to None, not {} — guard with ``or {}``.
    review_dirs = (raw.get("review") or {}).get("directories") or []
    if isinstance(review_dirs, str):
        review_dirs = [review_dirs]  # scalar → single dir, not per-char explosion
    if review_dirs:
        return [str(d) for d in review_dirs]
    base_path = load_settings().content.base_path
    return [str(Path(base_path).expanduser())]


def _atomic_replace_raw_config(config_path: Path, data: dict[str, Any]) -> Path:
    content = yaml.dump(data, default_flow_style=False, sort_keys=False)
    try:
        current_mode = stat.S_IMODE(config_path.stat().st_mode)
    except FileNotFoundError:
        current_mode = 0o600
    destination_mode = current_mode if current_mode & 0o077 == 0 else 0o600
    temp_fd, temp_name = tempfile.mkstemp(
        dir=config_path.parent,
        prefix=f".{config_path.name}.",
        suffix=".tmp",
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(temp_fd, "w") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        temp_path.chmod(destination_mode)
        os.replace(temp_path, config_path)
    finally:
        temp_path.unlink(missing_ok=True)
    return config_path


def mutate_raw_config(
    mutator: Callable[[dict[str, Any]], dict[str, Any]],
) -> Path:
    """Apply one serialized raw configuration mutation."""
    config_path = get_config_path()
    parent = config_path.parent
    dir_already_existed = parent.exists()
    parent.mkdir(parents=True, exist_ok=True)
    if not dir_already_existed:
        parent.chmod(0o700)

    lock_path = config_path.with_name(f".{config_path.name}.lock")
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(lock_fd, "r+") as lock_handle:
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
        raw = load_raw_config()
        result = mutator(raw)
        if not isinstance(result, dict):
            raise ConfigError("Configuration mutation must return a mapping.")
        _load_settings_from_raw(result)
        return _atomic_replace_raw_config(config_path, result)


def write_raw_config(data: dict[str, Any]) -> Path:
    """Atomically replace the active config through the shared mutation owner."""

    def replace_config(_current: dict[str, Any]) -> dict[str, Any]:
        return data

    return mutate_raw_config(replace_config)


# Top-level scalar fields: (settings_attr, coerce_fn).
# When the YAML key matches settings_attr, the value is coerced and set directly.
_SCALAR_FIELDS: list[tuple[str, object]] = [
    ("obsidian_base", _path),
    ("notes_path", _path),
    ("session_db", _path),
    ("state_dir", _path),
    ("sync_remote", str),
    ("sync_user", str),
    ("web_port", int),
    ("browser", str),
    ("lan_username", str),
    ("lan_password", str),
]

# Top-level config.yaml sections read directly from load_raw_config() by a
# consumer OTHER than load_settings() (never via _SCALAR_FIELDS or a Settings
# dataclass field) — R-34's unknown-key check needs these named or every one
# of them false-positives as "unknown". Add a name here in the same commit
# that adds a new top-level raw.get(...) call site.
_RAW_ONLY_SECTIONS: frozenset[str] = frozenset(
    {
        "review",  # resolve_study_dirs() — review.directories
        "tts",  # learning/voice.py, doctor/voice.py
        "focus",  # focus.py — the body-double focus-contract section
        "memory",  # agent-session-tools owns explicit context scope policy
        "medication",  # cli/_review.py's resume() — check_medication_window
        "hosts",  # shared.py's _resolve_hosts — native studyloop code, not
        # just agent-session-tools
        # The rest are read directly by agent_session_tools.config_loader
        # from the SAME shared config.yaml (see that module's DEFAULT_CONFIG
        # and its own docstring for why studyloop.settings doesn't cover
        # them) -- exactly the sections docs/setup-guide.md tells users to
        # add, so leaving them out here made the doctor's unknown-key check
        # false-positive on its own documented examples.
        "database",
        "thresholds",
        "logging",
        "tui",
        "semantic_search",
        "excluded_dirs",
        "endpoints",  # legacy sync format, agent_session_tools.get_endpoints()
        # agent_session_tools.query_utils.build_project_filter: the explicit
        # alias groups that let session search find one project's history
        # under old paths, usernames and worktrees (PROJECT_ALIASES.md). Read
        # with load_config().get(), not through DEFAULT_CONFIG, so the
        # unknown-key check called it inert and told learners to delete it.
        "project_aliases",
    }
)


def known_top_level_keys() -> frozenset[str]:
    """Every top-level config.yaml key some consumer recognises.

    Single source of truth for "is this key known" — used by the doctor's
    unknown-key report (R-34) so a retired or misspelled key is surfaced
    instead of silently doing nothing. Union of the three ways a key becomes
    known: a scalar field (_SCALAR_FIELDS), a nested dataclass-backed section
    (every ``Settings`` field name), or a raw-only section a consumer reads
    directly (_RAW_ONLY_SECTIONS).
    """
    from dataclasses import fields as _dataclass_fields

    scalar_names = {name for name, _ in _SCALAR_FIELDS}
    dataclass_names = {f.name for f in _dataclass_fields(Settings)}
    return frozenset(scalar_names | dataclass_names | _RAW_ONLY_SECTIONS)


def unknown_top_level_keys(raw: dict[str, Any] | None = None) -> list[str]:
    """Top-level config.yaml keys no consumer recognises.

    ``load_settings()`` and every other reader of ``load_raw_config()``
    silently ignores a key it doesn't look for — a retired field (e.g. the
    ttyd retirement's ``ttyd_port``) or a typo becomes inert with no signal.
    Returns the sorted list of such keys so a caller (the doctor check,
    ``config show``) can name them. Reads the real config file when ``raw``
    is not supplied.
    """
    if raw is None:
        raw = load_raw_config()
    return sorted(set(raw) - known_top_level_keys())


def _slugify_topic_name(name: str) -> str:
    """Create a stable slug for legacy topic names."""
    slug = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-")
    return slug or "topic"


def _topic_tags(raw: object) -> list[str]:
    """Normalize a topic's tag field to a list of strings."""
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(tag) for tag in raw]
    return [str(raw)]


def _default_topic_path(settings: Settings, name: str) -> Path:
    """Default path for legacy/minimal topics."""
    personal_vault_study = settings.obsidian_base / "Study" / name
    nested_personal_study = settings.obsidian_base / "Personal" / "Study" / name
    if personal_vault_study.exists():
        return personal_vault_study
    if nested_personal_study.exists():
        return nested_personal_study
    if settings.obsidian_base.name.lower() == "personal":
        return personal_vault_study
    return nested_personal_study


def notes_base(settings: Settings) -> Path:
    """Return the root that relative topic paths resolve against.

    Read order is modern-first: ``notes_path`` wins, then legacy
    ``obsidian_base``. Keeping both readable means an existing config keeps
    working untouched -- the setup wizard writes ``notes_path`` beside
    ``obsidian_base`` rather than replacing it, and never deletes the legacy key.
    """
    return settings.notes_path or settings.obsidian_base


def _topic_from_raw(raw: object, settings: Settings, position: int) -> TopicConfig | None:
    """Parse one raw topic entry.

    The modern schema is a mapping. Older configs used bare strings such as
    ``topics: [Python, SQL]``; support them so config loading does not crash.
    """
    if isinstance(raw, str):
        name = raw.strip()
        if not name:
            return None
        slug = _slugify_topic_name(name)
        return TopicConfig(
            name=name,
            slug=slug,
            obsidian_path=_default_topic_path(settings, name),
            tags=[slug],
        )

    if not isinstance(raw, dict):
        raise ConfigError(
            f"Invalid topic at position {position}: expected a mapping or topic name."
        )

    raw_name = raw.get("name", "")
    name = str(raw_name).strip()
    if not name:
        raise ConfigError(f"Invalid topic at position {position}: missing 'name'.")

    slug = str(raw.get("slug") or _slugify_topic_name(name))
    # Modern `notes_path` first, then legacy `obsidian_path`. The TopicConfig
    # field is still called obsidian_path on purpose: renaming it would ripple
    # through every consumer of topic paths without changing behaviour.
    raw_topic_path = raw.get("notes_path") or raw.get("obsidian_path") or f"Personal/Study/{name}"
    obsidian_path = Path(str(raw_topic_path)).expanduser()
    if not obsidian_path.is_absolute():
        obsidian_path = notes_base(settings) / str(raw_topic_path)

    return TopicConfig(
        name=name,
        slug=slug,
        obsidian_path=obsidian_path,
        notebook_id=str(raw.get("notebook_id", "")),
        tags=_topic_tags(raw.get("tags", [])),
    )


def _second_brain_bool(raw: object, key: str) -> bool:
    """Coerce a second-brain flag, refusing anything that is not a real bool.

    ``bool("maybe")`` is ``True``, so truthiness would turn a typo into a silently
    enabled feature: a learner who wrote ``backlinks: mabye`` would get backlinks and
    a full vault scan on every publish, having asked for the opposite.
    """
    if isinstance(raw, bool):
        return raw
    raise ConfigError(
        f"Invalid value for 'second_brain.{key}' in {get_config_path()}: {raw!r}. "
        "Use true or false."
    )


def _second_brain_folder(raw: object) -> str:
    """Validate the StudyLoop-owned folder name.

    Rejected here rather than at write time so a mistake is reported once, when
    the learner edits the config, instead of on every publish. An absolute path
    or a ``..`` component would put the folder outside the vault the learner
    named, which is the boundary the whole feature rests on.
    """
    folder = str(raw).strip()
    if not folder:
        raise ConfigError(
            f"Invalid value for 'second_brain.folder' in {get_config_path()}: "
            "it must name a folder inside the vault."
        )
    candidate = PurePosixPath(folder.replace("\\", "/"))
    if candidate.is_absolute() or Path(folder).is_absolute() or ".." in candidate.parts:
        raise ConfigError(
            f"Invalid value for 'second_brain.folder' in {get_config_path()}: {folder!r}. "
            "Use a relative folder inside the vault, without '..'."
        )
    return folder


def _xtiles_destination(raw: object) -> str | None:
    """Validate a retained xTiles destination without disclosing it in errors."""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise ConfigError(
            "Invalid value for 'second_brain.xtiles_destination_url': "
            "the destination must be a URL string."
        )
    if len(raw) > 2048:
        raise ConfigError(
            "Invalid value for 'second_brain.xtiles_destination_url': "
            "the destination exceeds 2048 characters."
        )

    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(
            "Invalid value for 'second_brain.xtiles_destination_url': "
            "the destination is not a valid URL."
        ) from exc

    if parsed.scheme.lower() != "https":
        reason = "the destination must use HTTPS"
    elif parsed.username is not None or parsed.password is not None:
        reason = "the destination must not contain user information"
    elif parsed.hostname is None:
        reason = "the destination must name an allowed xTiles host"
    elif not parsed.hostname.isascii():
        reason = "the destination hostname must contain ASCII characters only"
    elif parsed.hostname.lower() not in {"xtiles.app", "app.xtiles.app"}:
        reason = "the destination host is not allowed"
    elif port not in {None, 443}:
        reason = "the destination must not use a non-default port"
    elif parsed.query:
        reason = "the destination must not contain a query"
    elif parsed.fragment:
        reason = "the destination must not contain a fragment"
    elif parsed.path in {"", "/"}:
        reason = "the destination must identify an xTiles resource"
    else:
        return raw

    raise ConfigError(f"Invalid value for 'second_brain.xtiles_destination_url': {reason}.")


def normalize_provider(raw: object) -> str:
    """The one recognition rule for a raw ``second_brain.provider`` value.

    Shared with the launch-target route's invalid-config fallback so the two
    surfaces cannot drift: what this function recognizes, the fallback labels.
    """
    return str(raw).strip().lower()


def resolve_second_brain(raw: dict[str, Any]) -> SecondBrainConfig:
    """Build :class:`SecondBrainConfig` from the raw config mapping.

    ``vault_path`` resolution order — explicit ``second_brain.vault_path``, then
    the export sink's ``obsidian.vault_path``, then legacy ``obsidian_base``,
    then the dataclass default. Presence is decided from the RAW keys, never
    from ``settings.obsidian``: ``ObsidianConfig.vault_path`` always has a
    value, so asking the dataclass whether a vault was configured always
    answers yes and the legacy fallback becomes unreachable.
    """
    section = raw.get("second_brain")
    if section is None:
        section = {}
    if not isinstance(section, dict):
        raise ConfigError(
            f"Invalid config in {get_config_path()}: 'second_brain' must be a mapping "
            "such as 'second_brain: {provider: obsidian}'."
        )

    retired = sorted(set(section) & _RETIRED_SECOND_BRAIN_KEYS)
    if retired:
        raise ConfigError(
            f"Retired key(s) in 'second_brain' in {get_config_path()}: "
            f"{', '.join(retired)}. The optional Obsidian CLI adapter was withdrawn; "
            "remove these keys. StudyLoop writes notes directly."
        )

    provider = normalize_provider(section.get("provider", "none"))
    if provider not in SECOND_BRAIN_PROVIDERS:
        raise ConfigError(
            f"Invalid value for 'second_brain.provider' in {get_config_path()}: "
            f"{section.get('provider')!r}. Use one of: {', '.join(SECOND_BRAIN_PROVIDERS)}."
        )

    defaults = SecondBrainConfig()

    if section.get("vault_path") is not None:
        vault_path = _path(section["vault_path"])
    elif env_vault := os.environ.get(SECOND_BRAIN_VAULT_ENV):
        # Test isolation outranks the LEGACY fallbacks below but never an
        # explicit second_brain.vault_path. It has to sit here, not merely in
        # the dataclass default: `obsidian_base` defaults to the real
        # ~/Obsidian, and `load_raw_config()` reads the learner's real
        # config.yaml whenever STUDYLOOP_CONFIG is unset — so without this the
        # resolution chain hands the unit suite the learner's real vault, which
        # is precisely what the isolation exists to prevent.
        vault_path = Path(env_vault).expanduser()
    elif (raw.get("obsidian") or {}).get("vault_path") is not None:
        vault_path = _path(raw["obsidian"]["vault_path"])
    elif raw.get("obsidian_base") is not None:
        vault_path = _path(raw["obsidian_base"])
    else:
        vault_path = defaults.vault_path

    return SecondBrainConfig(
        provider=provider,
        vault_path=vault_path,
        folder=_second_brain_folder(section.get("folder", defaults.folder)),
        backlinks=_second_brain_bool(section.get("backlinks", defaults.backlinks), "backlinks"),
        xtiles_destination_url=_xtiles_destination(section.get("xtiles_destination_url")),
    )


def _load_settings_from_raw(raw_config: dict[str, Any] | None = None) -> Settings:
    """Resolve settings from config data or the active file."""
    settings = Settings()
    raw = load_raw_config() if raw_config is None else raw_config
    if not raw:
        return settings

    # scalar top-level fields -- driven by module-level _SCALAR_FIELDS mapping
    for key, coerce in _SCALAR_FIELDS:
        if key in raw:
            try:
                setattr(settings, key, coerce(raw[key]))  # type: ignore[operator]
            except (TypeError, ValueError) as exc:
                raise ConfigError(
                    f"Invalid value for '{key}' in {get_config_path()}: {raw[key]!r} "
                    f"({exc}). Fix the value or remove the key to use the default."
                ) from exc

    # --- topics (bespoke: legacy support + path resolution) -----------------
    raw_topics = raw.get("topics", [])
    if raw_topics is None:
        raw_topics = []
    if not isinstance(raw_topics, list):
        raise ConfigError("Invalid config: 'topics' must be a list.")
    for index, raw_topic in enumerate(raw_topics[:MAX_ACTIVE_TOPICS], start=1):
        topic = _topic_from_raw(raw_topic, settings, index)
        if topic is not None:
            settings.topics.append(topic)

    # --- knowledge_domains (bespoke: nested KnowledgeDomain list) ------------
    kd = raw.get("knowledge_domains", {})
    if kd:
        settings.knowledge_domains = KnowledgeDomainsConfig(
            primary=kd.get("primary", "networking"),
            anchors=kd.get("anchors", []),
            secondary=[
                KnowledgeDomain(domain=s.get("domain", ""), anchors=s.get("anchors", []))
                for s in kd.get("secondary", [])
            ],
        )

    # --- flat sub-config sections: (raw_key, dataclass_type, field_coercions) -
    nlm = raw.get("notebooklm", {})
    if nlm:
        settings.notebooklm = NotebookLMConfig(enabled=bool(nlm.get("enabled", False)))

    pomo = raw.get("pomodoro", {})
    if pomo:
        settings.pomodoro = PomodoroConfig(
            focus=int(pomo.get("focus", 25)),
            short_break=int(pomo.get("short_break", 5)),
            long_break=int(pomo.get("long_break", 15)),
            cycles=int(pomo.get("cycles", 4)),
        )

    obs = raw.get("obsidian", {})
    if obs:
        # vault_path defaults to settings.obsidian_base when absent from the section
        raw_vault = obs.get("vault_path", None)
        vault_path = _path(raw_vault) if raw_vault is not None else settings.obsidian_base
        settings.obsidian = ObsidianConfig(
            export_enabled=bool(obs.get("export_enabled", False)),
            vault_path=vault_path,
            memory_dir=str(obs.get("memory_dir", "AgentMemory")),
            moc_dir=str(obs.get("moc_dir", "AgentMemory/MOC")),
            backlinks=bool(obs.get("backlinks", True)),
            granularity=str(obs.get("granularity", "both")),
        )
    else:
        # No obsidian: section at all — still align vault_path with obsidian_base
        settings.obsidian = ObsidianConfig(vault_path=settings.obsidian_base)

    # --- second_brain (R-84): validated even when absent, so a typo in a
    # section the learner just added is reported on the next command rather
    # than the next publish.
    settings.second_brain = resolve_second_brain(raw)

    ct = raw.get("content") or {}
    if ct:
        content_defaults = ContentConfig()
        raw_study_paths = ct.get("study_paths", content_defaults.study_paths)
        # A scalar study_paths (single path string) must not be iterated
        # per-character — coerce to a one-element list first.
        if isinstance(raw_study_paths, str):
            raw_study_paths = [raw_study_paths]
        settings.content = ContentConfig(
            base_path=_path(ct.get("base_path", "~/study-materials")),
            study_paths=[
                p if p.is_absolute() else settings.obsidian_base / p
                for p in (_path(path) for path in raw_study_paths)
            ],
            notebooklm_timeout=int(ct.get("notebooklm_timeout", 900)),
            inter_episode_gap=int(ct.get("inter_episode_gap", 30)),
            default_types=ct.get("default_types", ["audio"]),
            pandoc_path=str(ct.get("pandoc_path", "pandoc")),
        )

    ag = raw.get("agents", {})
    if ag:
        from studyloop.harnesses import RELEASE_HARNESSES

        default_priority = _default_agent_priority()
        custom = ag.get("custom", {})
        admitted = set(RELEASE_HARNESSES) | set(custom)
        configured_priority = ag.get("priority", default_priority)
        settings.agents = AgentsConfig(
            priority=[name for name in configured_priority if name in admitted],
            custom=custom,
        )

    cg = raw.get("card_generator", {})
    if cg:
        defaults = CardGeneratorConfig()
        ollama_raw = cg.get("ollama", {})
        bedrock_raw = cg.get("bedrock", {})
        settings.card_generator = CardGeneratorConfig(
            backend=str(cg.get("backend", defaults.backend)),
            provider=str(cg.get("provider", defaults.provider)),
            model=str(cg.get("model", defaults.model)),
            temperature=float(cg.get("temperature", defaults.temperature)),
            max_retries=int(cg.get("max_retries", defaults.max_retries)),
            request_timeout=float(cg.get("request_timeout", defaults.request_timeout)),
            max_workers=int(cg.get("max_workers", defaults.max_workers)),
            ollama=OllamaBackendConfig(
                base_url=str(ollama_raw.get("base_url", defaults.ollama.base_url)),
                model=str(ollama_raw.get("model", defaults.ollama.model)),
            ),
            bedrock=BedrockBackendConfig(
                model=str(bedrock_raw.get("model", defaults.bedrock.model)),
                region=str(bedrock_raw.get("region", defaults.bedrock.region)),
                profile=str(bedrock_raw.get("profile", defaults.bedrock.profile)),
                profile_fallback=str(
                    bedrock_raw.get("profile_fallback", defaults.bedrock.profile_fallback)
                ),
                max_tokens=int(bedrock_raw.get("max_tokens", defaults.bedrock.max_tokens)),
                fallback_region=str(
                    bedrock_raw.get("fallback_region", defaults.bedrock.fallback_region)
                ),
                fallback_model=str(
                    bedrock_raw.get("fallback_model", defaults.bedrock.fallback_model)
                ),
            ),
        )

    return settings


def load_settings() -> Settings:
    """Load settings from the active config file, falling back to defaults."""
    return _load_settings_from_raw()


# ---------------------------------------------------------------------------
# Path helpers (previously in config.py / config_path.py)
# ---------------------------------------------------------------------------


def get_db_path() -> Path:
    """Get sessions.db path from config, the environment, or the default.

    Precedence: an explicit ``session_db`` / ``database.path`` config key wins,
    then ``STUDYLOOP_DB``, then ``DEFAULT_DB``.

    ``STUDYLOOP_DB`` replaces only the *hardcoded default*, deliberately. It
    exists so a test run — or any subprocess a test spawns — cannot fall
    through to the learner's real ``sessions.db`` and run migrations against
    it. Letting it outrank an explicit config key would break the legitimate
    pattern of a test writing its own config, so it does not.
    """
    try:
        data = load_raw_config()
        # Support both old 'database.path' key and new 'session_db' key
        db_str = data.get("session_db", "")
        if not db_str:
            db_str = data.get("database", {}).get("path", "")
        if db_str:
            return Path(db_str).expanduser()
    except (OSError, TypeError, AttributeError):
        pass
    if env_db := os.environ.get("STUDYLOOP_DB"):
        return Path(env_db).expanduser()
    return DEFAULT_DB


def get_state_dir() -> Path:
    """Get state directory from settings."""
    return load_settings().state_dir


def get_state_file() -> Path:
    """Get state file path from settings."""
    return get_state_dir() / "state.json"


def generate_default_config() -> str:
    """Generate a default config YAML with comments."""
    return """\
# studyloop configuration
# Location: ~/.config/studyloop/config.yaml

# Base path to your Obsidian vault
obsidian_base: ~/Obsidian

# Path to the AI session database
session_db: ~/.config/studyloop/sessions.db

# State directory for sync tracking
state_dir: ~/.local/share/studyloop

# Memory scope: classify this install's conversation history as personal or
# work by default. Study material naturally mixes with both, and this
# boundary is never inferred from a harness or project path alone.
# "unclassified" keeps existing history visible until you choose; change the
# value below to "personal" or "work", or add per-project overrides under
# memory.projects (see docs/context-memory.md), then run:
#   session-context policy apply
memory:
  default_scope: unclassified

# Remote sync configuration (optional)
# sync_remote: your-remote-host
# sync_user: your-username

# Study topics
# Keep active topics to three or fewer. Put extra ideas in the study backlog
# with: studyloop backlog add "topic to revisit"
# Each active topic maps to an Obsidian directory and optionally a NotebookLM notebook.
topics:
  - name: Python
    slug: python
    obsidian_path: 2-Areas/Study/Python
    # notebook_id: your-notebooklm-notebook-id
    tags: [python, programming]

  - name: SQL
    slug: sql
    obsidian_path: 2-Areas/Study/SQL
    tags: [sql, databases]

  - name: Data Engineering
    slug: data-engineering
    obsidian_path: 2-Areas/Study/Data-Engineering
    tags: [data-engineering, spark, glue]

# AI agent configuration
# Priority order for auto-detection (first installed agent wins)
# Override per-session with: studyloop study "topic" --agent kiro
# Override via env var: STUDYLOOP_AGENT=kiro
# agents:
#   priority: [kiro, codex, claude, opencode, pi, grok, antigravity]
# Medication timing (optional — for ADHD stimulant medication awareness)
# Uncomment to enable medication-aware session recommendations
# medication:
#   dose_time: "08:00"        # When you take your medication (24h format)
#   onset_minutes: 30         # Minutes until meds kick in
#   peak_hours: 4             # Hours of peak effectiveness
#   duration_hours: 8         # Total duration before wearing off

# Google NotebookLM integration (optional)
# Run 'studyloop config init' for interactive setup
# notebooklm:
#   enabled: true

# Knowledge domains for concept bridging (optional)
# Run 'studyloop config init' for interactive setup
# knowledge_domains:
#   primary: networking
#   anchors:
#     - concept: "ECMP load balancing"
#       comfort: 10
#     - concept: "BGP route propagation"
#       comfort: 9
#   secondary:
#     - domain: cooking
#       anchors: ["mise en place", "flavour balancing"]

# Pomodoro timer (web UI + TUI sidebar)
# Adjust focus/break durations and cycle length.
# These are defaults — can also be changed in the web UI per-session.
# pomodoro:
#   focus: 25            # Focus duration in minutes
#   short_break: 5       # Short break in minutes
#   long_break: 15       # Long break in minutes (after 'cycles' focus blocks)
#   cycles: 4            # Number of focus blocks before a long break

# LAN access credentials (for --lan mode)
# Set these to avoid auto-generated passwords each session.
# If lan_password is empty and --lan is used, a random password is generated.
# lan_username: study
# lan_password: your-password-here

# Content pipeline (studyloop content commands)
# content:
#   base_path: ~/study-materials       # Where course directories are stored
#   study_paths:
#     - ~/Obsidian/Personal/Study      # Default study material source directory
#   notebooklm_timeout: 900            # Timeout for generation (seconds)
#   inter_episode_gap: 30              # Seconds between episode generations
#   default_types: [audio]             # Default artifact types to generate
#   pandoc_path: pandoc                # Path to pandoc binary

# Persona evaluation judge (for studyloop eval)
# eval:
#   judge:
#     provider: ollama                    # "ollama" or "openai-compat"
#     base_url: http://localhost:11434    # Ollama default; or LAN IP for remote
#     model: gemma4:26b                  # Recommended: MoE model, 4B active params
#     # api_key_env: EVAL_API_KEY        # For OpenAI-compat providers
"""
