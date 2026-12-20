import asyncio
import sys

import pytest

from opswatch.process import run


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
async def test_oversized_review_output_cannot_stall_worker(stream):
    script = f"import sys; sys.{stream}.buffer.write(b'x' * (6 * 1024 * 1024))"
    async with asyncio.timeout(5):
        with pytest.raises(RuntimeError, match="exceeded the output limit"):
            await run([sys.executable, "-c", script], timeout=3)


async def test_large_prompt_can_be_sent_while_reviewer_writes_output():
    script = "import sys; print('x' * 300000); print(len(sys.stdin.read()))"
    result = await run([sys.executable, "-c", script], stdin="y" * 300000, timeout=3)
    assert result.endswith("\n300000\n")
