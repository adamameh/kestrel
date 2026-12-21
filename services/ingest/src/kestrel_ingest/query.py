"""Unsealed lake queries for ingest (quality checks span the whole lake, holdout
included). Research code reads through the sealed ``kestrel_lake.query``."""

from kestrel_lake.ingest_access import connect_ingest as connect
from kestrel_lake.ingest_access import query_ingest as query

__all__ = ["connect", "query"]
