import pytest
from klipper_mcp import client, gate


@pytest.fixture(autouse=True)
def _forget_learned_urls():
    """The client remembers which Moonraker URL last answered, process-wide. Tests must not
    inherit that memory from each other."""
    client._LEARNED.clear()
    gate._PENDING.clear()
    yield
    client._LEARNED.clear()
    gate._PENDING.clear()


async def confirmed(tool, *args, **kwargs):
    """Call a control tool the way a client does: once for the preview, then again with its
    confirm_id. A refusal on the first call is returned as it is."""
    out = await tool(*args, **kwargs)
    if "confirm_id" not in out:
        return out
    return await tool(*args, **kwargs, confirm_id=out["confirm_id"])
