"""우선순위 관문: 동시에 실행할 일의 수를 묶고, 기다리는 일은 우선순위 순서로 들여보낸다.

타일 렌더에 쓴다. 그리기 프로세스가 포화되면 렌더가 줄을 서는데, 스레드 풀은 먼저 온 순서라
다른 사용자의 프리페치 타일이 지금 화면에 보이는 타일 앞에 섰다. 관문이 실행 수를 렌더 풀 크기로
묶고 보이는 타일(값이 작은 우선순위)부터 들여보내면, 풀에는 줄이 생기지 않고 순서는 관문이 정한다.

asyncio 이벤트 루프 하나 안에서만 쓴다 (잠금이 필요 없다).
"""

import asyncio
import heapq
import itertools
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager


class PriorityGate:
    """slots개까지 동시에 들여보낸다. 기다리는 일은 (우선순위, 도착 순서) 순서로 들어간다."""

    def __init__(self, slots: int) -> None:
        if slots < 1:
            raise ValueError("slots는 1 이상이어야 한다")
        self._free = slots
        self._waiting: list[tuple[int, int, GateTicket]] = []
        self._arrival = itertools.count()

    def ticket(self, priority: int) -> "GateTicket":
        """우선순위 priority(작을수록 먼저)로 들어갈 표. slot()에 넘긴다."""
        return GateTicket(self, priority)

    @asynccontextmanager
    async def slot(self, ticket: "GateTicket") -> AsyncIterator[None]:
        """자리를 얻을 때까지 기다렸다가 블록을 실행하고 자리를 돌려준다."""
        await self._acquire(ticket)
        try:
            yield
        finally:
            self._release()

    @property
    def waiting_count(self) -> int:
        """기다리는 표 수 (취소·우선순위를 올리며 남은 낡은 항목은 빼고)."""
        return sum(1 for entry in self._waiting if not _is_stale(entry))

    async def _acquire(self, ticket: "GateTicket") -> None:
        self._drop_stale_head()
        if self._free > 0 and not self._waiting:
            self._free -= 1
            return
        ticket._admission = asyncio.get_running_loop().create_future()
        self._push(ticket)
        try:
            await ticket._admission
        except asyncio.CancelledError:
            admission = ticket._admission
            if admission.done() and not admission.cancelled():
                self._release()  # 자리를 받은 직후 취소됐다: 다음 차례에 넘긴다
            raise
        finally:
            ticket._admission = None

    def _release(self) -> None:
        while self._waiting:
            entry = heapq.heappop(self._waiting)
            if _is_stale(entry):
                continue
            admission = entry[2]._admission
            assert admission is not None
            admission.set_result(None)
            return
        self._free += 1

    def _push(self, ticket: "GateTicket") -> None:
        heapq.heappush(self._waiting, (ticket.priority, next(self._arrival), ticket))

    def _drop_stale_head(self) -> None:
        while self._waiting and _is_stale(self._waiting[0]):
            heapq.heappop(self._waiting)


class GateTicket:
    """관문에 들어갈 표. 기다리는 동안 우선순위를 올릴 수 있다 (promote)."""

    def __init__(self, gate: PriorityGate, priority: int) -> None:
        self._gate = gate
        self.priority = priority
        self._admission: asyncio.Future[None] | None = None

    def promote(self, priority: int) -> None:
        """우선순위를 priority로 올린다 (이미 같거나 높으면 그대로).

        기다리는 중이면 새 우선순위로 다시 줄을 선다. 예전 항목은 우선순위가 달라 건너뛴다.
        """
        if priority >= self.priority:
            return
        self.priority = priority
        if self._admission is not None and not self._admission.done():
            self._gate._push(self)


def _is_stale(entry: tuple[int, int, GateTicket]) -> bool:
    """취소됐거나, 이미 들어갔거나, 우선순위를 올려 다시 줄 선 표의 예전 항목."""
    priority, _, ticket = entry
    admission = ticket._admission
    return admission is None or admission.done() or priority != ticket.priority
