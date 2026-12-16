"""Optional PostgreSQL 17 + pgvector hub-and-spoke synchronization backend."""

from .schema import HUB_SCHEMA_VERSION, init_hub_schema
from .scope import HubScope, HubScopeConfigError
from .sync import (
    HubPruneStats,
    HubPullStats,
    HubPushStats,
    HubSearchHits,
    HubStatus,
    hub_init,
    hub_prune,
    hub_pull,
    hub_push,
    hub_search,
    hub_status,
)
from .transport import HubTransportRefused, check_hub_transport

__all__ = [
    "HUB_SCHEMA_VERSION",
    "HubPruneStats",
    "HubPullStats",
    "HubPushStats",
    "HubScope",
    "HubScopeConfigError",
    "HubSearchHits",
    "HubStatus",
    "HubTransportRefused",
    "check_hub_transport",
    "hub_init",
    "hub_prune",
    "hub_pull",
    "hub_push",
    "hub_search",
    "hub_status",
    "init_hub_schema",
]
