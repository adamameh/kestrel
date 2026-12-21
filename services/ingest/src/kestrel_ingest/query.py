"""Moved to ``kestrel_lake.query`` (Phase 4A); re-exported so ingest code is unchanged."""

from kestrel_lake.query import connect, query

__all__ = ["connect", "query"]
