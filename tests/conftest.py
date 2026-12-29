import os

import pytest

os.environ.setdefault("MODEL", "mock")

from checker.check import Checker  # noqa: E402
from checker.model import MockDecisionClient  # noqa: E402


class SpyClient(MockDecisionClient):
    """Mock that remembers what the model would have been sent."""

    name = "spy"

    def __init__(self):
        self.calls: list[str] = []

    def ask(self, state, pack):
        self.calls.append(state)
        return super().ask(state, pack)


@pytest.fixture
def spy():
    return SpyClient()


@pytest.fixture
def checker(spy):
    return Checker(client=spy)
