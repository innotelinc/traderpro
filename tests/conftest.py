from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from crypto_desk.db import Database  # noqa: E402


@pytest.fixture()
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "test.duckdb")
