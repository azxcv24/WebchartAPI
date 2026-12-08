"""같은 타일을 동시에 요청하면 한 번만 그린다 (CachedTileRenderer single-flight)."""

import asyncio
from dataclasses import dataclass

import pytest

from webchart.application import tiles
from webchart.application.tiles import CachedTileRenderer, RenderedTile
from webchart.cache.memory_cache import ByteLRU
from webchart.core.priority_gate import PriorityGate
from webchart.domain.geometry import TileAddress


@dataclass(frozen=True)
class _Request:
    key: str
    tile: TileAddress = TileAddress(0, 0)
    dpr: int = 1

    def cache_key(self) -> str:
        return self.key


class _SlowRenderer:
    """release가 set될 때까지 그리는 척한다. 몇 번 불렸는지 센다."""

    def __init__(self) -> None:
        self.calls = 0
        self.cancelled = 0
        self.release = asyncio.Event()

    async def render(self, request) -> RenderedTile:
        self.calls += 1
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return RenderedTile(request.tile, request.dpr, request.key.encode(), True, "pyramid:L1")


@pytest.fixture(autouse=True)
def no_redis(monkeypatch):
    async def missing(key):
        return None

    async def ignore(key, data, ttl=None):
        return None

    monkeypatch.setattr(tiles.redis_cache, "get_tile", missing)
    monkeypatch.setattr(tiles.redis_cache, "set_tile", ignore)


async def test_concurrent_requests_share_one_render():
    inner = _SlowRenderer()
    renderer = CachedTileRenderer(inner, ByteLRU(1 << 20), PriorityGate(4))

    waiting = [asyncio.ensure_future(renderer.render(_Request("a"))) for _ in range(20)]
    await asyncio.sleep(0)
    inner.release.set()
    results = await asyncio.gather(*waiting)

    assert inner.calls == 1
    assert {result.image for result in results} == {b"a"}
    # 다 그린 뒤에는 L1에서 나온다
    again = await renderer.render(_Request("a"))
    assert again.source == "cache" and inner.calls == 1


async def test_render_continues_while_any_requester_waits():
    inner = _SlowRenderer()
    renderer = CachedTileRenderer(inner, ByteLRU(1 << 20), PriorityGate(4))
    first = asyncio.ensure_future(renderer.render(_Request("b")))
    second = asyncio.ensure_future(renderer.render(_Request("b")))
    await asyncio.sleep(0)

    first.cancel()  # 한 프레임이 새 viewport로 대체됐다
    await asyncio.sleep(0)
    inner.release.set()

    assert (await second).image == b"b"
    assert inner.calls == 1 and inner.cancelled == 0


async def test_render_is_cancelled_when_every_requester_cancels():
    inner = _SlowRenderer()
    renderer = CachedTileRenderer(inner, ByteLRU(1 << 20), PriorityGate(4))
    waiting = [asyncio.ensure_future(renderer.render(_Request("c"))) for _ in range(3)]
    await asyncio.sleep(0)

    for task in waiting:
        task.cancel()
    await asyncio.gather(*waiting, return_exceptions=True)
    await asyncio.sleep(0)

    assert inner.cancelled == 1
    # 다음 요청은 새로 그린다 (취소된 렌더를 기다리지 않는다)
    retry = asyncio.ensure_future(renderer.render(_Request("c")))
    await asyncio.sleep(0)
    inner.release.set()
    assert (await retry).image == b"c"
    assert inner.calls == 2


async def test_failure_reaches_every_waiter_and_is_not_cached():
    class Failing:
        calls = 0

        async def render(self, request):
            Failing.calls += 1
            await asyncio.sleep(0)
            raise RuntimeError("paint failed")

    renderer = CachedTileRenderer(Failing(), ByteLRU(1 << 20), PriorityGate(4))
    results = await asyncio.gather(
        *(renderer.render(_Request("d")) for _ in range(3)), return_exceptions=True
    )

    assert all(isinstance(result, RuntimeError) for result in results)
    assert Failing.calls == 1
    with pytest.raises(RuntimeError):
        await renderer.render(_Request("d"))
    assert Failing.calls == 2
