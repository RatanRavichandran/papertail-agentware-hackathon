"""Fixtures shared by the tests. A module's own fixture of the same name wins."""

import pytest
from helpers import CLAIM

from evidencepulse.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "run.db")
    s.add_claim(CLAIM)
    return s


@pytest.fixture
def drop(tmp_path):
    folder = tmp_path / "drop"
    folder.mkdir()
    return folder
