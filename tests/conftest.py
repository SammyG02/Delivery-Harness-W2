import os

import pytest

os.environ["HARNESS_FORGE"] = "local"   # tests never touch the real GitHub organisation
# the tests never read the developer's .env (its paid models, caps and keys made 4 tests fail when it was loaded)
os.environ["HARNESS_NO_DOTENV"] = "1"

from harness.core import config


@pytest.fixture(autouse=True)
def _private_records_and_data(tmp_path, monkeypatch):
    """Every test writes its records and data under its own tmp folder, never into the repo's ledger/,
    conversations/ or deliveries/ (where real runs' records go). A test may still set its own paths."""
    (tmp_path / "records").mkdir()
    (tmp_path / "data").mkdir()
    monkeypatch.setattr(config, "RECORDS", tmp_path / "records")
    monkeypatch.setattr(config, "DATA", tmp_path / "data")
