"""Optional locally, required when a job advertises database coverage."""
import os

import pytest

try:
    import psycopg
except ImportError:
    if os.environ.get("ARTIFACT_TEST_DB_URL") or os.environ.get("OMEGA_PERSISTENCE_REQUIRED") == "1":
        raise pytest.UsageError(
            "Required PostgreSQL tests need the persistence extra: "
            "uv sync --locked --extra dev --extra persistence"
        ) from None
    pytest.skip("optional PostgreSQL tests require the persistence extra", allow_module_level=True)
