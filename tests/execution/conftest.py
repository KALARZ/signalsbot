"""Fixtures for execution tests: a full engine on the simulated exchange, on each database."""

from __future__ import annotations

import pytest
from sqlalchemy import Engine

from tests.support.world import World


@pytest.fixture
def world(engine: Engine) -> World:
    return World.build(engine)
