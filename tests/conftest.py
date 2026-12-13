import os

import pytest

os.environ.setdefault("CLINICAL_TRIALS_PUBLIC", "1")   # gates and tests read the launched catalog; the app hides it when unset (oxjob #3262)

from app import create_app  # noqa: E402


@pytest.fixture
def client():
    app = create_app("tests.settings")

    yield app.test_client()
