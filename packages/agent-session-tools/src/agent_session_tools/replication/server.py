"""SSH forced-command entrypoint. No peer, path or config is accepted from packets."""

import argparse
import sys

from ..config_loader import load_config
from .endpoint import Endpoint
from .policy import ReplicaError
from .run_lock import SyncRunLocked, peer_busy_message, resolve_db_path, sync_run_lock
from .ssh import require_forced_command
from .wire import serve


class _PeerBusy:
    """Answers every request with one ReplicaError; feeds wire.serve's existing refusal path.

    Speaks just enough of Endpoint's protocol (``call``, ``check``,
    ``before_result``) to let ``serve`` send ONE well-formed ``ok: false``
    envelope -- the same mechanism an ordinary ``ReplicaError`` refusal
    already uses (commit 7131f761) -- without ever constructing a real
    ``Endpoint`` or opening the database.
    """

    def __init__(self, message: str) -> None:
        self._message = message

    def call(self, operation, arguments):
        raise ReplicaError(self._message)

    def check(self):
        pass

    def before_result(self, operation, result):
        pass


def run(peer):
    require_forced_command()
    db_path = resolve_db_path(load_config())
    try:
        with sync_run_lock(db_path, timeout=0, phase="serve"):
            endpoint = Endpoint(peer)
            try:
                serve(endpoint, sys.stdin.fileno(), sys.stdout.fileno())
            finally:
                endpoint.close()
    except SyncRunLocked as exc:
        # Nothing has been opened yet -- the lock is taken before any
        # database access -- so refusing here writes nothing. The one
        # well-formed refusal below still lets an old initiator read an
        # ordinary readable error, and a new initiator talking to an old
        # serve (which takes no lock at all) is unaffected.
        serve(
            _PeerBusy(peer_busy_message(exc.holder)),
            sys.stdin.fileno(),
            sys.stdout.fileno(),
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--peer", required=True)
    args = parser.parse_args()
    try:
        run(args.peer)
    except (ReplicaError, OSError, ValueError):
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
