"""The embed job and the derived vector index: chunking, writing, reconciling, KNN.

This is the write half of the Stage 3 substrate. ``embedding_alignment`` says
what a correct ``message_embeddings`` table looks like and counts the ways it
can be wrong; this module is the only thing that makes rows, and it makes them
so those counts stay at zero.

Four decisions from the Stage 3 design shape everything here:

* **D-2 the vector index is a sidecar.** ``sqlite-vec``'s ``vec0`` virtual table
  and its shadow tables live in ``<db-stem>.vec.db`` beside the database
  (:func:`sidecar_path`), ``ATTACH``ed as ``vec``. ``sessions.db`` therefore
  never contains a virtual table, so ``VACUUM INTO``, ``integrity_check``,
  compaction, sync and every plain connection keep working with no extension
  loaded. The sidecar is disposable: :func:`reconcile` rebuilds it from
  ``message_embeddings`` and reports ``(inserted, deleted)``.
* **D-3 chunking, never truncation.** A message over the model's token cap
  becomes several chunks split on paragraph then sentence boundaries, and by
  hard token windows only when a single sentence still exceeds the cap.
  ``truncated = 1`` marks a chunk that came out of a hard window. No content is
  ever dropped: the chunks of a message concatenate back to its exact text.
* **D-4 the hash is written inside the write transaction.** Encoding happens
  outside any transaction (model inference must not hold a write lock against
  the exporters); then ``BEGIN IMMEDIATE``, re-read each candidate's content,
  and insert only when it still hashes to what was encoded. A message that
  changed underneath is skipped, stays ``missing``, and the next run picks it up.
* **D-5 the model is pinned per row.** ``embed`` refuses to run while vectors
  from another model or dimension exist unless ``replace_model=True`` sweeps
  them first — comparing two models' vectors byte-wise is silently wrong.

Nothing in :func:`chunk_text` or :func:`embed` requires ``sqlite-vec``; only
the index functions load the extension. :func:`availability` answers whether
the semantic layer can run at all and **never downloads a model**.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from .embedding_alignment import (
    DEFAULT_MIN_CONTENT_LENGTH,
    alignment_report,
    content_sha256,
    eligible_predicate,
    missing_messages,
    sweep,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from collections.abc import Callable, Iterable, Sequence

    from .query_encoders import PhaseListener

logger = logging.getLogger(__name__)

#: Third-party modules each query-encoder path imports directly. One list, read
#: by the doctor's runtime probe and pinned by ``test_semantic_extra_contract``
#: against the ``[semantic]`` extra, so the extra, the probe and the imports
#: cannot drift apart again (issue #46: ``[semantic]`` lacked ``onnxruntime``).
RUNTIME_MODULES: dict[str, tuple[str, ...]] = {
    "onnx": ("onnxruntime", "tokenizers", "huggingface_hub", "numpy", "sqlite_vec"),
    "torch": ("sentence_transformers", "huggingface_hub", "numpy", "sqlite_vec"),
}

_SEMANTIC_EXTRA = "agent-session-tools[semantic]"
#: The tool venvs ``./scripts/install.sh`` / ``studyloop install tools`` create
#: and reinstall -- the only ones that installer can be said to repair.
_INSTALLER_MANAGED_TOOLS = frozenset({"studyloop", "agent-session-tools"})


def _uv_tool_dir() -> Path:
    """Where ``uv tool install`` puts its venvs, by uv's own precedence."""
    if env_dir := os.environ.get("UV_TOOL_DIR"):
        return Path(env_dir).expanduser()
    if data_home := os.environ.get("XDG_DATA_HOME"):
        return Path(data_home).expanduser() / "uv" / "tools"
    return Path.home() / ".local" / "share" / "uv" / "tools"


def _is_studyloop_checkout(root: Path) -> bool:
    """A uv workspace whose members include this package: the StudyLoop checkout."""
    pyproject = root / "pyproject.toml"
    try:
        text = pyproject.read_text(encoding="utf-8")
    except OSError:
        return False
    return (
        "[tool.uv.workspace]" in text
        and (root / "packages" / "agent-session-tools" / "pyproject.toml").exists()
    )


def _checkout_root(package_file: Path) -> Path | None:
    """The StudyLoop checkout this package's source lives in, if it does.

    ``./scripts/install.sh`` installs both tool venvs ``--editable`` and the
    workspace venv is a source install by construction, so in every supported
    layout ``agent_session_tools/__init__.py`` sits under
    ``<checkout>/packages/agent-session-tools/src/``. A wheel install in
    site-packages has no checkout above it and returns None.
    """
    try:
        parents = package_file.resolve().parents
    except OSError:
        return None
    for parent in parents:
        if _is_studyloop_checkout(parent):
            return parent
    return None


def install_hint(
    prefix: str | Path | None = None, *, package_file: Path | None = None
) -> str:
    """The install line for the interpreter that lacks the semantic runtime.

    Names the venv (``sys.prefix`` unless given) and a command, anchored to the
    checkout, that fixes THAT venv. The old literal
    ``uv tool install 'agent-session-tools[semantic]'`` installs into
    agent-session-tools' own tool venv, which is almost never the interpreter
    that raised the error: ``studyloop web`` runs in the ``studyloop`` tool
    venv, a developer's ``session-maint`` in the workspace ``.venv`` --
    following it changed nothing the learner could see.

    Three venv kinds, each judged by evidence rather than by a directory name
    (council review 9, A2):

    - one of the two installer-managed tool venvs, a DIRECT child of uv's tool
      dir named ``studyloop`` or ``agent-session-tools`` -> the tool installer,
      which reinstalls exactly those two with every extra;
    - the checkout's own ``.venv`` (its parent is a uv workspace that contains
      ``packages/agent-session-tools``) -> ``uv sync`` with the extra;
    - anything else -> ``uv pip install --python <prefix>`` of the checkout's
      package path with the extra. The package is not published (R-29), so
      when no checkout is known the path is an explicit placeholder, never a
      PyPI name that cannot resolve.
    """
    venv = Path(sys.prefix if prefix is None else prefix)
    checkout = _checkout_root(Path(__file__) if package_file is None else package_file)

    try:
        resolved = venv.resolve()
        tool_dir = _uv_tool_dir().resolve()
    except OSError:
        resolved, tool_dir = venv, _uv_tool_dir()
    if resolved.parent == tool_dir and resolved.name in _INSTALLER_MANAGED_TOOLS:
        where = f"cd {checkout} && " if checkout else "from the StudyLoop checkout: "
        return (
            f"{where}./scripts/install.sh --tools-only  "
            f"(reinstalls the {resolved.name} tool venv at {venv} with every extra)"
        )

    if venv.name == ".venv" and _is_studyloop_checkout(venv.parent):
        return (
            f"cd {venv.parent} && uv sync --all-packages --group dev --extra semantic  "
            f"(just sync-semantic; the workspace venv at {venv})"
        )

    if checkout is not None:
        package = checkout / "packages" / "agent-session-tools"
        return (
            f"uv pip install --python {venv} '{package}[semantic]'  "
            f"(the interpreter at {venv} lacks the semantic extra)"
        )
    return (
        f"uv pip install --python {venv} "
        f"'<StudyLoop checkout>/packages/agent-session-tools[semantic]'  "
        f"(the interpreter at {venv} lacks the semantic extra; {_SEMANTIC_EXTRA} is "
        "not published, so the path must be a StudyLoop checkout)"
    )


#: The install line every degradation path prints (D-8), for THIS interpreter.
INSTALL_HINT = install_hint()

#: Schema name the sidecar is ATTACHed under, and the vec0 table inside it.
SIDECAR_SCHEMA = "vec"
VEC_TABLE = "message_vec"

#: ``message_id || '#' || chunk_ix`` -- the vec0 primary key.
CHUNK_KEY_SEPARATOR = "#"

_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\n[\s]*")
_SENTENCE_BREAK = re.compile(r"(?<=[.!?;:])[ \t]*\n?[ \t]*(?=\S)|\n")
_WHITESPACE_RUN = re.compile(r"\s+")


# ---------------------------------------------------------------------------
# the encoder seam
# ---------------------------------------------------------------------------


@runtime_checkable
class Encoder(Protocol):
    """What the embed job needs from a model, so tests can supply a fake one.

    ``encode`` returns one ``bytes`` per input text: ``dim`` float32 values,
    little-endian, which is exactly what ``vec0`` and ``numpy.frombuffer``
    read. Vectors are expected to be L2-normalised so ``vec0``'s L2 distance
    ranks the same way cosine similarity does.
    """

    name: str
    dim: int
    max_tokens: int

    def count_tokens(self, text: str) -> int: ...

    def encode(self, texts: Sequence[str]) -> list[bytes]: ...


class SentenceTransformerEncoder:
    """The real encoder: a ``sentence-transformers`` model behind :class:`Encoder`.

    ``name``, ``dim`` and ``max_tokens`` come from ``embeddings.SUPPORTED_MODELS``
    so the stored ``(model, dim)`` pair is the registry's, not a guess from the
    loaded weights; a disagreement between the two is raised at first
    :meth:`encode` rather than written into the table.

    ``device`` goes straight to :func:`embeddings.get_model`: ``None`` (the
    corpus side) lets sentence-transformers pick, ``"cpu"`` (the query side)
    keeps a one-string-per-search encoder off the MPS heap (see
    ``query_encoders.QUERY_DEVICE`` for the measurements).
    """

    def __init__(
        self,
        model: str | None = None,
        *,
        local_files_only: bool = False,
        device: str | None = None,
    ) -> None:
        from .embeddings import get_configured_model, get_model, get_model_config

        name = model or get_configured_model()
        config = get_model_config(name)
        self.name = name
        self.dim = int(config["dimensions"])
        self.max_tokens = int(config["max_tokens"])
        self._model = get_model(name, local_files_only=local_files_only, device=device)

    def count_tokens(self, text: str) -> int:
        """Length of the sequence the model would actually see, special tokens included.

        ``verbose=False``: the tokenizer otherwise logs a "longer than the
        specified maximum sequence length" warning for a text over the model's
        window, and chunking exists precisely to measure and then split those
        texts. No truncation here; the chunker decides where to cut.
        """
        tokenizer = self._model.tokenizer
        return len(tokenizer(text, add_special_tokens=True, verbose=False)["input_ids"])

    def encode(self, texts: Sequence[str]) -> list[bytes]:
        import numpy as np

        if not texts:
            return []
        matrix = self._model.encode(
            list(texts),
            convert_to_numpy=True,
            normalize_embeddings=True,
            show_progress_bar=False,
        )
        array = np.asarray(matrix, dtype="<f4")
        if array.ndim != 2 or array.shape[1] != self.dim:
            raise RuntimeError(
                f"model {self.name} produced {array.shape[-1]}-dimensional vectors, "
                f"but the registry records dim={self.dim}; fix SUPPORTED_MODELS before "
                "writing rows that claim the wrong dimension"
            )
        return [row.tobytes() for row in array]


# ---------------------------------------------------------------------------
# availability -- never downloads
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Availability:
    """Whether the semantic layer can run here, and if not, which half is missing."""

    ready: bool
    model_ok: bool
    extension_ok: bool
    reason: str

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def _extension_available() -> tuple[bool, str]:
    try:
        import sqlite_vec  # pyright: ignore[reportMissingImports] -- optional extra
    except ImportError:
        return False, f"sqlite-vec is not installed; install: {INSTALL_HINT}"
    probe = sqlite3.connect(":memory:")
    try:
        probe.enable_load_extension(True)
        sqlite_vec.load(probe)
        probe.enable_load_extension(False)
    except (AttributeError, sqlite3.Error, OSError) as exc:
        return False, f"sqlite-vec will not load into this Python's sqlite3: {exc}"
    finally:
        probe.close()
    return True, ""


def _model_available(model: str) -> tuple[bool, str]:
    try:
        from huggingface_hub import try_to_load_from_cache
    except ImportError:
        return False, f"sentence-transformers is not installed; install: {INSTALL_HINT}"
    try:
        from .embeddings import get_model_config, is_available
    except ImportError:  # pragma: no cover - the package always imports
        return False, f"the embeddings module is unavailable; install: {INSTALL_HINT}"
    if not is_available():
        return False, f"sentence-transformers is not installed; install: {INSTALL_HINT}"
    hf_name = str(get_model_config(model)["hf_name"])
    for filename in ("config.json", "modules.json"):
        if not try_to_load_from_cache(hf_name, filename):
            return False, (
                f"model {model} ({hf_name}) is not in the local Hugging Face cache; "
                "run 'session-maint embed' once interactively to fetch it"
            )
    return True, ""


def availability(model: str | None = None) -> Availability:
    """Can this machine embed right now, without fetching anything?

    Called on the export path (D-7), so it must be cheap and must never pull a
    90 MB model into a SessionEnd hook: the model check is a *cache* lookup, not
    a load.
    """
    if model is None:
        try:
            from .embeddings import get_configured_model

            model = get_configured_model()
        except Exception:  # pragma: no cover - config is best-effort here
            model = "all-mpnet-base-v2"
    extension_ok, extension_reason = _extension_available()
    model_ok, model_reason = _model_available(model)
    reason = "; ".join(r for r in (extension_reason, model_reason) if r)
    return Availability(
        ready=extension_ok and model_ok,
        model_ok=model_ok,
        extension_ok=extension_ok,
        reason=reason,
    )


# ---------------------------------------------------------------------------
# D-3 chunking
# ---------------------------------------------------------------------------


def _split_keeping_text(text: str, pattern: re.Pattern[str]) -> list[str]:
    """Split on ``pattern`` so the pieces concatenate back to ``text`` exactly.

    The separator stays attached to the piece before it, which is what makes
    "no content is ever dropped" checkable by string equality rather than by
    reading the code.
    """
    pieces: list[str] = []
    start = 0
    for match in pattern.finditer(text):
        if match.end() == start:  # a zero-width or leading match: nothing to cut
            continue
        pieces.append(text[start : match.end()])
        start = match.end()
    if start < len(text):
        pieces.append(text[start:])
    return [piece for piece in pieces if piece]


def _longest_prefix_within_cap(text: str, encoder: Encoder) -> int:
    """Character count of the longest prefix of ``text`` that fits the token cap."""
    low, high, best = 1, len(text), 0
    while low <= high:
        middle = (low + high) // 2
        if encoder.count_tokens(text[:middle]) <= encoder.max_tokens:
            best = middle
            low = middle + 1
        else:
            high = middle - 1
    return best


def _hard_windows(span: str, encoder: Encoder) -> list[tuple[str, bool]]:
    """Cut ``span`` into cap-sized windows, ignoring boundaries. Marks ``truncated``.

    Reached only when a single sentence is longer than the whole model window
    (a pasted log line, a minified blob). The pieces still concatenate back to
    ``span``; ``truncated`` records that the split fell wherever the token
    budget ran out rather than at a boundary the text offered.
    """
    windows: list[tuple[str, bool]] = []
    rest = span
    while rest:
        if encoder.count_tokens(rest) <= encoder.max_tokens:
            windows.append((rest, True))
            break
        cut = _longest_prefix_within_cap(rest, encoder)
        if cut <= 0:
            raise ValueError(
                f"encoder {encoder.name} reports max_tokens={encoder.max_tokens}, which "
                "cannot hold even one character; refusing to loop"
            )
        windows.append((rest[:cut], True))
        rest = rest[cut:]
    return windows


def _atoms(text: str, encoder: Encoder) -> list[tuple[str, bool]]:
    """Paragraphs, then sentences, then hard windows -- each piece within the cap."""
    atoms: list[tuple[str, bool]] = []
    for paragraph in _split_keeping_text(text, _PARAGRAPH_BREAK):
        if encoder.count_tokens(paragraph) <= encoder.max_tokens:
            atoms.append((paragraph, False))
            continue
        for sentence in _split_keeping_text(paragraph, _SENTENCE_BREAK):
            if encoder.count_tokens(sentence) <= encoder.max_tokens:
                atoms.append((sentence, False))
                continue
            atoms.extend(_hard_windows(sentence, encoder))
    return atoms


def chunk_text(text: str, encoder: Encoder) -> list[tuple[str, bool]]:
    """``[(chunk, truncated), ...]`` covering ``text`` exactly, each within the cap.

    ``"".join(chunk for chunk, _ in chunk_text(t, e)) == t`` for every ``t``:
    Stage 1 measured 15.7-21.8 % of embeddable messages over every candidate
    model's cap, so truncating would silently drop a fifth of the corpus's tail.
    """
    if not text:
        return []
    if encoder.max_tokens <= 0:
        raise ValueError(
            f"encoder {encoder.name} declares max_tokens={encoder.max_tokens}"
        )
    if encoder.count_tokens(text) <= encoder.max_tokens:
        return [(text, False)]

    chunks: list[tuple[str, bool]] = []
    current, current_truncated = "", False
    for piece, truncated in _atoms(text, encoder):
        if not current:
            current, current_truncated = piece, truncated
            continue
        merged = current + piece
        if encoder.count_tokens(merged) <= encoder.max_tokens:
            current, current_truncated = merged, current_truncated or truncated
        else:
            chunks.append((current, current_truncated))
            current, current_truncated = piece, truncated
    if current:
        chunks.append((current, current_truncated))
    return chunks


# ---------------------------------------------------------------------------
# D-4 the embed job
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class EmbedStats:
    """What one :func:`embed` call did, and what is left."""

    model: str
    dim: int
    embedded_messages: int
    chunks_written: int
    skipped_changed: int
    remaining: int
    seconds: float
    truncated_chunks: int = 0
    swept: int = 0
    #: Chunks also written to the sidecar vector index this run. Zero when no
    #: usable index exists yet (``session-maint embed`` builds it; see
    #: :func:`_index_batch`) or when a sidecar write failed and was logged.
    indexed_chunks: int = 0

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(slots=True)
class _Encoded:
    """One candidate's encoded chunks, waiting for the hash check to let them in."""

    message_id: str
    content_sha256: str
    chunks: list[tuple[int, str, bool, bytes]] = field(default_factory=list)


def _min_content_length() -> int:
    try:
        from .config_loader import get_semantic_config

        return int(
            get_semantic_config().get("min_content_length", DEFAULT_MIN_CONTENT_LENGTH)
        )
    except Exception:  # pragma: no cover - a missing/odd config must not stop the job
        return DEFAULT_MIN_CONTENT_LENGTH


def _resolve_pin(model: str | None, encoder: Encoder | None) -> tuple[str, int]:
    """``(model name, dim)`` without loading a model, so a refusal stays cheap.

    An injected encoder is authoritative about its own name and dimension; a
    real run reads them from ``SUPPORTED_MODELS``, which is registry data. That
    ordering is what lets :func:`embed` refuse a model mismatch (D-5), or find
    an empty backlog, before spending seconds and hundreds of megabytes on
    weights it will not use.
    """
    if encoder is not None:
        if model is not None and model != encoder.name:
            raise ValueError(
                f"model={model!r} does not match the injected encoder's name "
                f"{encoder.name!r}; the stored model pin must be the model that encoded"
            )
        return encoder.name, encoder.dim
    from .embeddings import get_configured_model, get_model_config

    name = model or get_configured_model()
    return name, int(get_model_config(name)["dimensions"])


def _load_encoder(model: str, *, on_phase: PhaseListener | None = None) -> Encoder:
    """Load the real model. Only the extension is gated here.

    A cold Hugging Face cache is a *fetch*, not an error: ``session-maint
    embed`` is the interactive path allowed to warm it. The export hook is the
    path that must not (D-7), so it checks :func:`availability` ``.ready``
    before ever calling :func:`embed`.

    This is the CORPUS side, and it blocks for the same few seconds the query
    side does -- so it reports through the same phase vocabulary (council D-8:
    one enum shared by both encoders, not two dialects a reader has to
    reconcile). ``on_phase`` is an extra listener for a caller that wants the
    events itself; the timer-driven stderr indicator is always attached, and
    prints nothing at all when the load is fast or stderr is not a TTY.
    """
    from agent_session_tools.load_indicator import PhaseIndicator
    from agent_session_tools.query_encoders import (
        BACKEND_TORCH,
        LoadPhase,
        PhaseEvent,
    )

    availability_now = availability(model)
    if not availability_now.extension_ok:
        raise RuntimeError(
            availability_now.reason or f"semantic layer unavailable; {INSTALL_HINT}"
        )
    # The corpus side is torch-only and not revision-pinned (council QA2.2), so
    # its record key is the same shape as the query side's with torch's
    # placeholder revision -- one namespace, no collision between the two.
    key = (model, BACKEND_TORCH, "unpinned")
    with PhaseIndicator(key) as indicator:

        def emit(phase: LoadPhase, detail: str = "") -> None:
            indicator.phase(phase, detail)
            if on_phase is not None:
                on_phase(
                    PhaseEvent(phase=phase, key=key, at=time.monotonic(), detail=detail)
                )

        try:
            emit(LoadPhase.RUNTIME_IMPORT)
            emit(LoadPhase.WEIGHTS)
            encoder = SentenceTransformerEncoder(model)
        except Exception as exc:
            emit(LoadPhase.FAILED, f"{type(exc).__name__}: {exc}")
            raise
        emit(LoadPhase.READY)
        return encoder


def embed(
    conn: sqlite3.Connection,
    *,
    model: str | None = None,
    encoder: Encoder | None = None,
    budget_seconds: float | None = None,
    batch_size: int = 64,
    replace_model: bool = False,
    _after_encode: Callable[[], None] | None = None,
) -> EmbedStats:
    """Embed the backlog for one model, bounded by ``budget_seconds``.

    Encoding happens outside any transaction; each batch is then written under
    ``BEGIN IMMEDIATE`` after re-reading the candidate's content, so a message
    the exporter rewrote mid-flight is skipped (``skipped_changed``) rather than
    stored against text it no longer has. The budget is checked between
    batches, so a bounded run always leaves the table consistent.

    ``_after_encode`` is a test seam: it runs after a batch is encoded and
    before its write transaction, which is the only window in which the race
    the hash check defends against can be staged.
    """
    started = time.monotonic()
    if conn.in_transaction:
        # D-4 is a promise about lock duration: encoding must run with no write
        # lock held, and every batch must own its BEGIN IMMEDIATE. An ambient
        # transaction would silently break both, so it is refused rather than
        # inherited (Stage 3 council, astra finding 4).
        raise ValueError(
            "embed() needs a connection with no open transaction: encoding runs "
            "outside any lock and each batch is written under its own BEGIN IMMEDIATE"
        )
    model_name, dim = _resolve_pin(model, encoder)
    min_length = _min_content_length()

    report = alignment_report(
        conn, model=model_name, dim=dim, min_content_length=min_length
    )
    if report.model_mismatch and not replace_model:
        raise ValueError(
            f"{report.model_mismatch} vector(s) belong to another model or dimension "
            f"than {model_name} (dim {dim}). Comparing them with this model's vectors "
            "would be silently wrong. Rerun with --replace-model to sweep them first."
        )
    swept = 0
    if not report.aligned:
        # Orphaned, stale and hidden rows are never a choice; another model's
        # rows go only with --replace-model. Sweeping here means a run that
        # ends with missing == 0 also ends aligned, whatever happened between
        # runs (Stage 3 council, astra finding 2).
        result = sweep(conn, model=model_name, dim=dim, model_mismatch=replace_model)
        conn.commit()
        swept = result.deleted
        logger.info("swept %d misaligned vector(s) before embedding", swept)
        report = alignment_report(
            conn, model=model_name, dim=dim, min_content_length=min_length
        )

    if report.missing == 0:
        return EmbedStats(
            model=model_name,
            dim=dim,
            embedded_messages=0,
            chunks_written=0,
            skipped_changed=0,
            remaining=0,
            seconds=round(time.monotonic() - started, 3),
            swept=swept,
        )

    resolved = encoder if encoder is not None else _load_encoder(model_name)
    if resolved.dim != dim:
        raise RuntimeError(
            f"model {model_name} loads as dim={resolved.dim} but the registry records "
            f"dim={dim}; fix SUPPORTED_MODELS before writing rows that claim the wrong dimension"
        )

    index_live = _usable_index(conn, dim=dim)
    embedded_messages = chunks_written = skipped_changed = truncated_chunks = 0
    indexed_chunks = 0
    while True:
        if budget_seconds is not None and time.monotonic() - started >= budget_seconds:
            break
        candidates = missing_messages(
            conn, model=model_name, min_content_length=min_length, limit=batch_size
        )
        if not candidates:
            break

        encoded = _encode_batch(candidates, resolved)
        if _after_encode is not None:
            _after_encode()

        written = _write_batch(
            conn, encoded, model=model_name, dim=dim, min_content_length=min_length
        )
        batch_messages = len(written.rows)
        embedded_messages += batch_messages
        chunks_written += written.chunks
        skipped_changed += written.skipped
        truncated_chunks += written.truncated
        if index_live and written.rows:
            indexed = _index_batch(conn, written.rows, model=model_name)
            if indexed is None:
                index_live = False  # logged; reconcile() settles the gap
            else:
                indexed_chunks += indexed
        if batch_messages == 0:
            # Every candidate changed under us (or vanished). They are still
            # `missing`, and re-reading the same list would spin forever.
            break

    remaining = alignment_report(
        conn, model=model_name, dim=dim, min_content_length=min_length
    ).missing
    return EmbedStats(
        model=model_name,
        dim=dim,
        embedded_messages=embedded_messages,
        chunks_written=chunks_written,
        skipped_changed=skipped_changed,
        remaining=remaining,
        seconds=round(time.monotonic() - started, 3),
        truncated_chunks=truncated_chunks,
        swept=swept,
        indexed_chunks=indexed_chunks,
    )


def _encode_batch(
    candidates: Iterable[tuple[str, str]], encoder: Encoder
) -> list[_Encoded]:
    """Chunk and encode a whole batch in one model call, holding no lock."""
    plans: list[tuple[str, str, list[tuple[str, bool]]]] = []
    texts: list[str] = []
    for message_id, content in candidates:
        chunks = chunk_text(content or "", encoder)
        if not chunks:
            continue
        plans.append((message_id, content_sha256(content or ""), chunks))
        texts.extend(chunk for chunk, _ in chunks)

    vectors = encoder.encode(texts)
    if len(vectors) != len(texts):
        raise RuntimeError(
            f"encoder {encoder.name} returned {len(vectors)} vectors for {len(texts)} chunks"
        )

    encoded: list[_Encoded] = []
    cursor = 0
    for message_id, sha, chunks in plans:
        row = _Encoded(message_id=message_id, content_sha256=sha)
        for chunk_ix, (chunk, truncated) in enumerate(chunks):
            vector = vectors[cursor]
            cursor += 1
            if len(vector) != encoder.dim * 4:
                raise RuntimeError(
                    f"encoder {encoder.name} returned {len(vector)} bytes for a "
                    f"dim={encoder.dim} vector (expected {encoder.dim * 4})"
                )
            row.chunks.append((chunk_ix, chunk, truncated, vector))
        encoded.append(row)
    return encoded


@dataclass(slots=True)
class _Written:
    """What :func:`_write_batch` committed: the rows that passed the re-check, and the counts."""

    rows: list[_Encoded]
    chunks: int = 0
    skipped: int = 0
    truncated: int = 0


def _write_batch(
    conn: sqlite3.Connection,
    encoded: list[_Encoded],
    *,
    model: str,
    dim: int,
    min_content_length: int,
) -> _Written:
    """Insert an encoded batch under ``BEGIN IMMEDIATE``, re-checking hash AND eligibility (D-4).

    The re-read joins ``sessions`` and applies the full eligibility predicate,
    not just the content hash: a source retired, a session reassigned or a role
    changed between candidate selection and this lock would otherwise write a
    vector the doctor has to find later (Stage 3 council, astra finding 2).
    """
    eligible_sql, eligible_params = eligible_predicate(
        min_content_length=min_content_length
    )
    conn.execute("BEGIN IMMEDIATE")
    written = _Written(rows=[])
    try:
        for row in encoded:
            current = conn.execute(
                "SELECT m.content FROM messages m JOIN sessions s ON s.id = m.session_id "
                f"WHERE m.id = ? AND {eligible_sql}",
                [row.message_id, *eligible_params],
            ).fetchone()
            if (
                current is None
                or content_sha256(current[0] or "") != row.content_sha256
            ):
                # Rewritten, deleted or no longer eligible between encode and
                # write: skipped. If it is still eligible it is still `missing`
                # and the next run embeds the text it now has.
                written.skipped += 1
                continue
            conn.executemany(
                "INSERT OR REPLACE INTO message_embeddings "
                "(message_id, chunk_ix, model, dim, content_sha256, truncated, embedding) "
                "VALUES (?,?,?,?,?,?,?)",
                [
                    (
                        row.message_id,
                        chunk_ix,
                        model,
                        dim,
                        row.content_sha256,
                        int(is_truncated),
                        vector,
                    )
                    for chunk_ix, _chunk, is_truncated, vector in row.chunks
                ],
            )
            written.rows.append(row)
            written.chunks += len(row.chunks)
            written.truncated += sum(1 for _ix, _c, flag, _v in row.chunks if flag)
    except Exception:
        conn.rollback()
        raise
    conn.commit()
    return written


def _usable_index(conn: sqlite3.Connection, *, dim: int) -> bool:
    """Is there a sidecar ``vec0`` index of the right shape for :func:`_index_batch` to extend?

    Never creates or rebuilds one: building the index is ``session-maint embed``
    (:func:`reconcile`), which a session-close hook must not do (D-7). A missing
    extension, an absent or wrong-shaped index, or an unreadable sidecar all
    answer False and leave the table-only behaviour, with the reason logged.
    """
    main_file = _main_database_file(conn)
    if main_file and not sidecar_path(main_file).exists():
        # Attaching would create the (empty) sidecar file; a hook leaves no
        # file behind that the user did not ask for.
        logger.info("sidecar vector index not maintained this run: %s", _NO_INDEX_HINT)
        return False
    try:
        _attach_sidecar(conn)
        existing = _vec_table_sql(conn)
    except (RuntimeError, sqlite3.Error) as exc:
        logger.info("sidecar vector index not maintained this run: %s", exc)
        return False
    if existing is None:
        logger.info("sidecar vector index not maintained this run: %s", _NO_INDEX_HINT)
        return False
    if f"float[{dim}]" not in existing or "+content_sha256" not in existing:
        logger.info(
            "sidecar vector index not maintained this run: it has another shape "
            "than dim %d needs; 'session-maint embed' rebuilds it",
            dim,
        )
        return False
    return True


def _index_batch(
    conn: sqlite3.Connection, rows: list[_Encoded], *, model: str
) -> int | None:
    """Mirror a committed batch into the sidecar index -> chunks written, or None on failure.

    Runs in its own transaction after the table commit, so the sidecar write
    never lengthens the ``BEGIN IMMEDIATE`` the exporters wait on (D-4). The
    sidecar is in rollback-journal mode and the table in WAL, so the two
    commits are not atomic together: a crash between them leaves keys the next
    :func:`reconcile` inserts, which is the index's repair path anyway. A
    failed sidecar write is logged and reported as None; the table is already
    committed and the vectors are not lost, only not yet searchable.
    """
    try:
        conn.execute("BEGIN")
        for row in rows:
            for chunk_ix, _chunk, _is_truncated, vector in row.chunks:
                key = chunk_key(row.message_id, chunk_ix)
                # A re-embed reuses the key: vec0 has no OR REPLACE.
                conn.execute(
                    f"DELETE FROM {SIDECAR_SCHEMA}.{VEC_TABLE} WHERE chunk_key = ?",
                    (key,),
                )
                conn.execute(
                    f"INSERT INTO {SIDECAR_SCHEMA}.{VEC_TABLE}"
                    "(chunk_key, embedding, content_sha256, model) VALUES (?,?,?,?)",
                    (key, vector, row.content_sha256, model),
                )
        conn.commit()
    except sqlite3.Error as exc:
        conn.rollback()
        logger.warning(
            "sidecar vector index write failed; vectors are in the table and "
            "'session-maint embed' will index them: %s",
            exc,
        )
        return None
    return sum(len(row.chunks) for row in rows)


# ---------------------------------------------------------------------------
# D-2 the sidecar vector index
# ---------------------------------------------------------------------------


def sidecar_path(db_path: Path | str) -> Path:
    """``<stem>.vec.db`` beside ``db_path`` -- the derived index, never the record."""
    path = Path(db_path).expanduser()
    return path.parent / f"{path.stem}.vec.db"


def _main_database_file(conn: sqlite3.Connection) -> str:
    for _seq, name, filename in conn.execute("PRAGMA database_list"):
        if name == "main":
            return filename or ""
    return ""


def _load_extension(conn: sqlite3.Connection) -> None:
    try:
        import sqlite_vec  # pyright: ignore[reportMissingImports] -- optional extra
    except ImportError as exc:
        raise RuntimeError(
            f"sqlite-vec is not installed; install: {INSTALL_HINT}"
        ) from exc
    conn.enable_load_extension(True)
    try:
        sqlite_vec.load(conn)
    finally:
        conn.enable_load_extension(False)


def _sidecar_attached(conn: sqlite3.Connection) -> bool:
    return any(
        name == SIDECAR_SCHEMA
        for _seq, name, _file in conn.execute("PRAGMA database_list")
    )


def _attach_sidecar(conn: sqlite3.Connection) -> None:
    """Load the extension and ``ATTACH`` the sidecar as ``vec`` (idempotent)."""
    if _sidecar_attached(conn):
        return
    _load_extension(conn)
    main_file = _main_database_file(conn)
    # An in-memory main database has no file to sit beside; ATTACH '' gives
    # SQLite a private temporary database, which is the right lifetime for a
    # derived index belonging to a database that will not outlive the process.
    target = str(sidecar_path(main_file)) if main_file else ""
    if target:
        _create_sidecar_owner_only(Path(target))
    conn.execute(f"ATTACH DATABASE ? AS {SIDECAR_SCHEMA}", (target,))


def _create_sidecar_owner_only(sidecar: Path) -> None:
    """Create an absent sidecar as an empty 0600 file before ``ATTACH`` opens it.

    The index holds vectors derived from every message of the 0600 record
    (F-AST-14). Left to ``ATTACH``, SQLite creates the file under the umask
    (0644 under 022) and writes the index into it. Creating it here, owner-only
    and empty, means SQLite writes every byte into an owner-only file; its
    journal and WAL files take the database file's mode. An existing sidecar
    is left exactly as it is (O_EXCL), so this never truncates an index.
    """
    try:
        fd = os.open(sidecar, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _vec_table_sql(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        f"SELECT sql FROM {SIDECAR_SCHEMA}.sqlite_master WHERE type='table' AND name=?",
        (VEC_TABLE,),
    ).fetchone()
    return row[0] if row else None


_NO_INDEX_HINT = (
    "no vector index in the sidecar; run 'session-maint embed' (or "
    "embedding_store.reconcile) to build it"
)
_EMPTY_INDEX_HINT = (
    "the sidecar vector index is empty; run 'session-maint embed' (or "
    "embedding_store.reconcile) to fill it"
)


def _index_available(conn: sqlite3.Connection) -> tuple[bool, str]:
    """Can the sidecar ATTACHed to ``conn`` answer a KNN right now -> ``(ok, reason)``.

    A ``vec0`` table with at least one row. The semantic arm asks this before
    it constructs the query encoder: the arm cannot run without an index, and
    loading a model to encode a query nothing can match is the whole cost of
    the arm for nothing (sessions.db with vectors but no ``sessions.vec.db``,
    the state of every machine that has not run ``session-maint embed``).
    """
    _attach_sidecar(conn)
    if _vec_table_sql(conn) is None:
        return False, _NO_INDEX_HINT
    row = conn.execute(f"SELECT 1 FROM {SIDECAR_SCHEMA}.{VEC_TABLE} LIMIT 1").fetchone()
    if row is None:
        return False, _EMPTY_INDEX_HINT
    return True, ""


def index_available(db_path: Path | str) -> tuple[bool, str]:
    """:func:`_index_available` for the sidecar beside ``db_path``, without a connection.

    Read-only: the sidecar is ATTACHed ``mode=ro`` to a private in-memory
    database and an absent sidecar is reported, never created (the boot-time
    encoder warm calls this, and a warm must leave no file behind). The
    reasons are the ones the semantic arm reports, so a status surface and a
    search note say the same thing.
    """
    sidecar = sidecar_path(db_path)
    if not sidecar.exists():
        return False, f"{_NO_INDEX_HINT} (expected at {sidecar})"
    extension_ok, extension_reason = _extension_available()
    if not extension_ok:
        return False, extension_reason
    conn = sqlite3.connect("file::memory:", uri=True)
    try:
        _load_extension(conn)
        conn.execute(
            f"ATTACH DATABASE ? AS {SIDECAR_SCHEMA}", (f"file:{sidecar}?mode=ro",)
        )
        return _index_available(conn)
    except sqlite3.Error as exc:
        return False, f"the sidecar vector index at {sidecar} is unreadable: {exc}"
    finally:
        conn.close()


def ensure_index(conn: sqlite3.Connection, *, model: str, dim: int) -> None:
    """Load ``sqlite-vec``, attach the sidecar, and create the ``vec0`` table if absent.

    The table carries two auxiliary columns beside the vector: ``content_sha256``
    and ``model``, copied from the canonical row. They are what lets
    :func:`reconcile` see that a key's vector was replaced (a re-embed after a
    rewrite reuses the key) and what lets :func:`candidates` refuse a sidecar
    answer that no longer matches the table -- without pulling vector bytes.
    A sidecar built for another dimension, or without the auxiliary columns
    (the first rehearsal's shape), is derived data: dropped and rebuilt by the
    next :func:`reconcile`.
    """
    _attach_sidecar(conn)
    existing = _vec_table_sql(conn)
    if existing is not None and (
        f"float[{dim}]" not in existing or "+content_sha256" not in existing
    ):
        logger.info(
            "sidecar vector index has another shape than %s (dim %d) needs; rebuilding",
            model,
            dim,
        )
        conn.execute(f"DROP TABLE {SIDECAR_SCHEMA}.{VEC_TABLE}")
        existing = None
    if existing is None:
        conn.execute(
            f"CREATE VIRTUAL TABLE IF NOT EXISTS {SIDECAR_SCHEMA}.{VEC_TABLE} "
            f"USING vec0(chunk_key TEXT PRIMARY KEY, embedding float[{dim}], "
            "+content_sha256 TEXT, +model TEXT)"
        )


def chunk_key(message_id: str, chunk_ix: int) -> str:
    """The vec0 primary key for one chunk."""
    return f"{message_id}{CHUNK_KEY_SEPARATOR}{chunk_ix}"


def split_chunk_key(key: str) -> tuple[str, int]:
    """Inverse of :func:`chunk_key`. Splits on the LAST separator: ids may contain it."""
    message_id, _, index = key.rpartition(CHUNK_KEY_SEPARATOR)
    return message_id, int(index)


#: Progress is logged every this many sidecar operations: a run that has
#: fallen far behind (150k keys, seen 2026-11-21) is minutes of silence
#: otherwise, and "stuck or working?" has to be answered from a stack sample.
_RECONCILE_PROGRESS_EVERY = 10_000


def _reconcile_progress(done: int, total: int, started: float) -> None:
    if done % _RECONCILE_PROGRESS_EVERY == 0 or done == total:
        logger.info(
            "reconcile: %d/%d chunk(s) %.0fs", done, total, time.monotonic() - started
        )


def reconcile(conn: sqlite3.Connection) -> tuple[int, int]:
    """Make the sidecar match ``message_embeddings`` exactly -> ``(inserted, deleted)``.

    Three cases, all decided from ``(content_sha256, model)`` per chunk key so no
    vector bytes cross into Python: a key only in the table is inserted; a key
    only in the sidecar is deleted; a key in both whose pair differs (a re-embed
    under a reused key, or another model under the same key) is deleted and
    re-inserted, and counts once in each number. The index is derived, so this
    is always safe to run and is the repair for a missing, stale or corrupt
    sidecar. It refuses only when the table itself is ambiguous (rows from two
    dimensions), which is a job for ``embedding_alignment.sweep`` first.
    """
    pins = conn.execute("SELECT DISTINCT model, dim FROM message_embeddings").fetchall()
    if len({int(dim) for _model, dim in pins}) > 1:
        raise ValueError(
            "message_embeddings holds vectors of more than one dimension; run "
            "'session-maint embed-check --fix' to sweep the mismatched rows before "
            "reconciling the index"
        )
    if not pins:
        _attach_sidecar(conn)
        if _vec_table_sql(conn) is None:
            return 0, 0
        deleted = conn.execute(f"DELETE FROM {SIDECAR_SCHEMA}.{VEC_TABLE}").rowcount
        conn.commit()
        return 0, max(deleted, 0)

    model, dim = str(pins[0][0]), int(pins[0][1])
    ensure_index(conn, model=model, dim=dim)

    wanted: dict[str, tuple[str, str]] = {
        chunk_key(message_id, chunk_ix): (str(sha), str(row_model))
        for message_id, chunk_ix, sha, row_model in conn.execute(
            "SELECT message_id, chunk_ix, content_sha256, model FROM message_embeddings"
        )
    }
    present: dict[str, tuple[str, str]] = {
        str(key): (str(sha), str(row_model))
        for key, sha, row_model in conn.execute(
            f"SELECT chunk_key, content_sha256, model FROM {SIDECAR_SCHEMA}.{VEC_TABLE}"
        )
    }
    changed = {
        key for key in wanted.keys() & present.keys() if wanted[key] != present[key]
    }
    to_delete = sorted((present.keys() - wanted.keys()) | changed)
    to_insert = sorted((wanted.keys() - present.keys()) | changed)
    total = len(to_delete) + len(to_insert)
    if total:
        logger.info(
            "reconcile: index holds %d of %d chunk(s); deleting %d, inserting %d",
            len(present),
            len(wanted),
            len(to_delete),
            len(to_insert),
        )
    started = time.monotonic()
    done = 0
    for key in to_delete:
        conn.execute(
            f"DELETE FROM {SIDECAR_SCHEMA}.{VEC_TABLE} WHERE chunk_key = ?", (key,)
        )
        done += 1
        _reconcile_progress(done, total, started)
    for key in to_insert:
        done += 1
        _reconcile_progress(done, total, started)
        message_id, chunk_ix = split_chunk_key(key)
        row = conn.execute(
            "SELECT embedding, content_sha256, model FROM message_embeddings "
            "WHERE message_id=? AND chunk_ix=?",
            (message_id, chunk_ix),
        ).fetchone()
        if row is None:  # deleted between the two reads; the next run settles it
            continue
        conn.execute(
            f"INSERT INTO {SIDECAR_SCHEMA}.{VEC_TABLE}"
            "(chunk_key, embedding, content_sha256, model) VALUES (?,?,?,?)",
            (key, row[0], row[1], row[2]),
        )
    conn.commit()
    return len(to_insert), len(to_delete)


def knn(
    conn: sqlite3.Connection, vector: bytes, n: int
) -> list[tuple[str, int, float]]:
    """``n`` nearest chunks to ``vector`` as ``(message_id, chunk_ix, distance)``.

    Raw candidates: no visibility predicate, no self-exclusion, no join to
    ``sessions``. D-6 puts that on the caller, which over-fetches here and then
    filters through the same predicate the lexical arm uses -- so a hidden
    session's vector can be *found* but never *returned*.
    """
    if n <= 0:
        return []
    return [(m, c, d) for m, c, d, _sha, _model in _knn_with_pairs(conn, vector, n)]


def _knn_with_pairs(
    conn: sqlite3.Connection, vector: bytes, n: int
) -> list[tuple[str, int, float, str, str]]:
    """:func:`knn` plus the sidecar's ``(content_sha256, model)`` for each neighbour.

    The auxiliary columns ride along with the KNN result for free; reading
    them back per key would be a point lookup each and ``IN (...)`` makes vec0
    scan the table."""
    _attach_sidecar(conn)
    if _vec_table_sql(conn) is None:
        raise RuntimeError(_NO_INDEX_HINT)
    rows = conn.execute(
        f"SELECT chunk_key, distance, content_sha256, model FROM {SIDECAR_SCHEMA}.{VEC_TABLE} "
        "WHERE embedding MATCH ? AND k = ?",
        (vector, n),
    ).fetchall()
    out: list[tuple[str, int, float, str, str]] = []
    for key, distance, sha, model in rows:
        message_id, chunk_ix = split_chunk_key(key)
        out.append((message_id, chunk_ix, float(distance), str(sha), str(model)))
    return out


def candidates(
    conn: sqlite3.Connection,
    vector: bytes,
    n: int,
    *,
    oversample: int = 1,
    max_oversample: int = 64,
    min_content_length: int = DEFAULT_MIN_CONTENT_LENGTH,
) -> list[tuple[str, str, int, float]]:
    """The semantic arm's candidate list: ``(message_id, session_id, chunk_ix, distance)``.

    :func:`knn` is raw and the sidecar is derived, so a key it returns may be
    stale (the message was scrubbed, deleted or re-keyed since the last
    reconcile) or hidden (its source retired). Each raw neighbour survives only
    if all three hold:

    * its canonical ``message_embeddings`` row exists AND carries the same
      ``(content_sha256, model)`` the sidecar row does -- key existence alone
      is not enough, because a re-embed after a rewrite reuses the key while
      the sidecar still carries the old text's vector (Stage 3 council, astra);
    * its message and session pass the eligibility predicate the lexical arm
      shares (hidden never returned, design D-6);

    The raw fetch starts at ``n * oversample`` neighbours and doubles, up to
    ``n * max_oversample``, while the filtered list is short and the index still
    has more to give -- a stale-heavy neighbourhood cannot starve the result
    below what the index actually holds within that bound. The schedule does
    not change the answer: the result is always the first ``n`` survivors in
    distance order, however far the fetch had to go to find them. It starts at
    ``n`` because vec0's KNN cost grows with ``k`` (measured on 106k rows:
    k=100 33 ms, k=400 59 ms) and a clean corpus rarely needs a refill.
    """
    if n <= 0:
        return []
    eligible_sql, eligible_params = eligible_predicate(
        min_content_length=min_content_length
    )
    requested = max(n, n * oversample)
    ceiling = max(requested, n * max_oversample)
    while True:
        raw = _knn_with_pairs(conn, vector, requested)
        out: list[tuple[str, str, int, float]] = []
        if raw:
            # One statement for the whole batch: the canonical rows that pass
            # the shared predicate (row-value IN uses the primary key). The
            # sidecar's (sha, model) came back with the KNN rows themselves.
            placeholders = ",".join("(?,?)" for _ in raw)
            canonical: dict[tuple[str, int], tuple[str, str, str]] = {
                (str(r[0]), int(r[1])): (str(r[2]), str(r[3]), str(r[4]))
                for r in conn.execute(
                    "SELECT e.message_id, e.chunk_ix, m.session_id, e.content_sha256, e.model "
                    "FROM message_embeddings e "
                    "JOIN messages m ON m.id = e.message_id "
                    "JOIN sessions s ON s.id = m.session_id "
                    f"WHERE (e.message_id, e.chunk_ix) IN (VALUES {placeholders}) "
                    f"AND {eligible_sql}",
                    [*(v for m, c, *_rest in raw for v in (m, c)), *eligible_params],
                )
            }
            for message_id, chunk_ix, distance, sha, model in raw:
                row = canonical.get((message_id, chunk_ix))
                if row is None:
                    continue
                if (sha, model) != (row[1], row[2]):
                    continue  # the sidecar answered for a vector the table no longer holds
                out.append((message_id, row[0], chunk_ix, distance))
                if len(out) == n:
                    return out
        if len(raw) < requested or requested >= ceiling:
            return out
        requested = min(requested * 2, ceiling)


__all__ = [
    "INSTALL_HINT",
    "Availability",
    "EmbedStats",
    "Encoder",
    "SentenceTransformerEncoder",
    "availability",
    "candidates",
    "chunk_key",
    "chunk_text",
    "embed",
    "ensure_index",
    "index_available",
    "knn",
    "reconcile",
    "sidecar_path",
    "split_chunk_key",
]
