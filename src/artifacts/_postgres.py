"""The explicit dependency boundary for PostgreSQL artifact storage."""

from .errors import ArtifactStoreUnavailable

try:
    import psycopg
except ImportError as exc:
    raise ArtifactStoreUnavailable(
        "PostgreSQL artifact storage requires persistent-atp[persistence]; "
        "from a checkout run: uv sync --locked --extra persistence"
    ) from exc

__all__ = ["psycopg"]
