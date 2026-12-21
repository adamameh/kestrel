"""Fixtures for ingest tests. Helpers live in tests/ingest/fakes.py."""

from __future__ import annotations

from datetime import date

import pytest
from tests.ingest.fakes import FakeAlpaca, weekday_sessions


@pytest.fixture
def fake() -> FakeAlpaca:
    # Sessions for Dec 2016 - Jan 2017; 2017-01-02 is the New Year holiday (observed).
    return FakeAlpaca(
        sessions=weekday_sessions(date(2016, 12, 1), date(2017, 1, 31), {date(2017, 1, 2)})
    )
