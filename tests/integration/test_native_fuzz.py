"""A few random histories of ``native_fuzz`` that must not differ.

``XIAN_FUZZ_SEEDS=100:140`` and ``XIAN_FUZZ_BLOCKS`` select other or longer ones.
"""

import asyncio
import os

import pytest
from native_fuzz import run
from test_native_replay import BINARY

pytestmark = pytest.mark.skipif(not BINARY, reason="Use scripts/validate-replay.sh")
FIRST, LAST = map(int, os.environ.get("XIAN_FUZZ_SEEDS", "0:6").split(":"))
BLOCKS = int(os.environ.get("XIAN_FUZZ_BLOCKS", "15"))


@pytest.mark.parametrize("seed", range(FIRST, LAST))
def test_random_history_is_identical_in_both_applications(seed):
    done = asyncio.run(run(seed, BLOCKS))
    assert done.refused or done.height >= BLOCKS
    assert done.refused or any(reason == "ok" for _, reason in done.outcomes)
