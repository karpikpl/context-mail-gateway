import os

import pytest

os.environ.setdefault("MODEL", "mock")

import checker.check as _check  # noqa: E402
from checker.check import Checker  # noqa: E402
from checker.model import MockDecisionClient  # noqa: E402


# Most tests here are about the email-type design: plain text to the model, one email-type question,
# two cut-offs. For them the name "pharma" means the frozen 0.4 pack of that design. The pharma pack
# itself (structured state) is loaded by folder, as tests/test_pharma_pack.py does.
CLASSIC_PHARMA = _check.PACKS.parent / "eval" / "baselines" / "pharma-0.4.yaml"
PHARMA_PACK = _check.PACKS / "pharma"
_load_pack = _check.load_pack


def _load_pack_for_tests(name=None):
    name = name or os.environ.get("PACK", "pharma")
    return _load_pack(CLASSIC_PHARMA if str(name) == "pharma" else name)


_check.load_pack = _load_pack_for_tests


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
