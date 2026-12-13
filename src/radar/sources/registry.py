"""Which adapter fetches which source kind."""

from __future__ import annotations

from radar.enums import SourceKind
from radar.sources.base import SourceAdapter
from radar.sources.feed import FeedAdapter
from radar.sources.page import PageAdapter

_ADAPTERS: list[SourceAdapter] = [FeedAdapter(), PageAdapter()]

# Kinds that have no adapter yet (jobs: build step 7; imap: P1).
UNSUPPORTED_KINDS = frozenset(set(SourceKind) - {k for a in _ADAPTERS for k in a.kinds})


def adapter_for(kind: SourceKind) -> SourceAdapter | None:
    for adapter in _ADAPTERS:
        if kind in adapter.kinds:
            return adapter
    return None
