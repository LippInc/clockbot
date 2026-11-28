"""Review finds for intake, fixed test-first: each test here failed on the code before its fix."""
from __future__ import annotations

import asyncio

from .test_service import world
from .test_trappack import fake_get, rows, run_with_agent


# ---- F2: the runner could not find an oversize file's report ---------------------------------

async def test_an_oversize_file_row_carries_its_refusal_report(tmp_path):
    """An oversize file is refused from its size alone and indexed by that key, not by its bytes' hash;
    the runner must still find the item's report."""
    clock, ops, m, s = world(tmp_path, poll_s=0.01)
    s.manager.sleep = asyncio.sleep
    src = tmp_path / "big"
    src.mkdir()
    (src / "huge.bin").write_bytes(b"x" * 1_000_001)
    result = await run_with_agent(tmp_path, s, src, fake_get(), timeout_s=2)
    [r] = rows(result.path.read_text(encoding="utf-8"))
    assert "larger than 1 MB" in r[2] and result.ok and result.missing == 0
