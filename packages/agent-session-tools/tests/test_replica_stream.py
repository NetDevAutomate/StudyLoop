"""``coordinator._stream_transfer``'s transfer-progress fraction needs a
numerator (cumulative ``bytes_sent``) and a denominator (``bytes_total``)
measured the SAME way (design item B). ``Outgoing.wire_size()`` is that
denominator: the exact total every ``next()`` call will put on the wire,
computed via a throwaway second pass over the identical chunking ``next()``
itself drives -- never ``StagedSnapshot.encoded_bytes``'s whole-object
canonical encoding, which is a different representation (no per-chunk
``sequence``/``table``/``last`` wrapper repeated per chunk, but header fields
no chunk ever carries) and so is not a safe fraction denominator against a
numerator built from real wire chunks.
"""

from __future__ import annotations

from agent_session_tools.context.store import _json
from agent_session_tools.replication.snapshot import TABLES
from agent_session_tools.replication.staging import Stage
from agent_session_tools.replication.stream import Outgoing


def _outgoing(stage, **rows_by_table):
    tables = {table: stage.add(table, rows_by_table.get(table, ())) for table in TABLES}
    return Outgoing({"tables": tables})


def test_wire_size_equals_the_exact_sum_of_every_chunk_a_real_transfer_sends():
    # One table large enough to span several chunks, plus a second, tiny
    # table -- the shape the finding reproduced drift with in both
    # directions (overshoot on the big table, undershoot on the small one)
    # when the denominator came from a different representation.
    big_rows = [{"id": f"m{i}", "body": "x" * 500} for i in range(3000)]
    small_rows = [{"id": "e1", "body": "y"}]
    with Stage() as stage:
        outgoing = _outgoing(stage, messages=big_rows, context_evidence=small_rows)

        expected = outgoing.wire_size()

        running = 0
        chunk_count = 0
        sequence = 0
        while True:
            chunk = outgoing.next(sequence)
            if chunk is None:
                break
            running += len(_json(chunk).encode())
            # Never shows 100% (or beyond) before every chunk is actually
            # sent: the running total never exceeds the full total until
            # the very last chunk.
            assert running <= expected
            sequence += 1
            chunk_count += 1

    assert chunk_count > 1, "scenario must actually exercise multiple chunks"
    # And it does reach exactly 100% once the transfer is actually done --
    # no permanent undershoot from counting only part of what is sent.
    assert running == expected


def test_wire_size_is_exact_for_a_single_tiny_table_too():
    with Stage() as stage:
        outgoing = _outgoing(stage, sessions=[{"id": "s1"}])
        expected = outgoing.wire_size()

        running = 0
        sequence = 0
        while True:
            chunk = outgoing.next(sequence)
            if chunk is None:
                break
            running += len(_json(chunk).encode())
            sequence += 1

    assert running == expected
