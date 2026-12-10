import os
import subprocess
import sys
from pathlib import Path


def test_offline_migration_accepts_url_encoded_credentials():
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head:head", "--sql"],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, "MIGRATION_DATABASE_URL": "postgresql+asyncpg://role:a%40b%25@localhost/example"},
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
