"""Persistence layer.

Thin, typed wrappers over asyncpg. No ORM in the hot path — this keeps
insert latencies predictable and surfaces schema drift as immediate SQL
errors rather than lazy load exceptions.
"""

from db.repository import (
    Repository,
    RepositoryError,
    build_pool,
    close_pool,
)

__all__ = [
    "Repository",
    "RepositoryError",
    "build_pool",
    "close_pool",
]
