"""Redis 연결 풀: 연결이 상한에 닿으면 오류 대신 기다린다 (redis-py 8의 기본 풀은 바로 실패한다)."""

import asyncio

import fakeredis
import redis.asyncio as redis

from webchart.cache import redis_cache
from webchart.config import settings


async def test_client_waits_for_a_free_connection_instead_of_failing(monkeypatch):
    monkeypatch.setattr(settings, "redis_max_connections", 2)
    server = fakeredis.FakeServer()
    client = redis_cache.new_client(
        "redis://fake", connection_class=fakeredis.aioredis.FakeConnection, server=server
    )
    try:
        pool = client.connection_pool
        assert isinstance(pool, redis.BlockingConnectionPool)
        assert pool.max_connections == 2

        # 사용자 여럿이 동시에 세션을 만드는 경우: 연결 2개로 50개를 모두 처리한다
        await asyncio.gather(*(client.set(f"session:{i}", b"{}") for i in range(50)))
        assert len(await client.keys("session:*")) == 50
    finally:
        await client.aclose()
