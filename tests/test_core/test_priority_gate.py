"""우선순위 관문 (core/priority_gate.py): 보이는 타일을 프리페치보다 먼저 그리게 하는 장치."""

import asyncio

import pytest

from webchart.core.priority_gate import PriorityGate


async def _enter(gate: PriorityGate, priority: int, name: str, order: list[str], hold) -> None:
    async with gate.slot(gate.ticket(priority)):
        order.append(name)
        await hold.wait()


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def _run_waiting(gate: PriorityGate, entries: list[tuple[str, int]]) -> list[str]:
    """자리 하나를 막아 두고 entries를 줄 세운 뒤, 하나씩 풀며 들어간 순서를 돌려준다."""
    order: list[str] = []
    blocker_hold = asyncio.Event()
    blocker = asyncio.ensure_future(_enter(gate, 0, "blocker", order, blocker_hold))
    await _settle()
    holds = {name: asyncio.Event() for name, _ in entries}
    tasks = [
        asyncio.ensure_future(_enter(gate, priority, name, order, holds[name]))
        for name, priority in entries
    ]
    await _settle()
    blocker_hold.set()
    for _ in entries:
        await _settle()
        holds[order[-1]].set()
    await asyncio.gather(blocker, *tasks)
    return order[1:]


async def test_lower_priority_value_enters_first_and_ties_keep_arrival_order():
    gate = PriorityGate(1)
    order = await _run_waiting(
        gate, [("prefetch-1", 1), ("prefetch-2", 1), ("visible-1", 0), ("visible-2", 0)]
    )
    assert order == ["visible-1", "visible-2", "prefetch-1", "prefetch-2"]


async def test_free_slots_admit_without_waiting():
    gate = PriorityGate(2)
    order: list[str] = []
    hold = asyncio.Event()
    tasks = [asyncio.ensure_future(_enter(gate, 1, name, order, hold)) for name in "ab"]
    await _settle()
    assert order == ["a", "b"]
    hold.set()
    await asyncio.gather(*tasks)


async def test_promoted_ticket_moves_ahead():
    gate = PriorityGate(1)
    order: list[str] = []
    blocker_hold = asyncio.Event()
    blocker = asyncio.ensure_future(_enter(gate, 0, "blocker", order, blocker_hold))
    await _settle()

    tickets = {name: gate.ticket(1) for name in ("first", "second")}
    holds = {name: asyncio.Event() for name in tickets}

    async def enter(name: str) -> None:
        async with gate.slot(tickets[name]):
            order.append(name)
            await holds[name].wait()

    tasks = [asyncio.ensure_future(enter(name)) for name in tickets]
    await _settle()
    tickets["second"].promote(0)  # 보이는 타일 요청이 합류했다
    blocker_hold.set()
    await _settle()
    assert order == ["blocker", "second"]
    holds["second"].set()
    await _settle()
    holds["first"].set()
    await asyncio.gather(blocker, *tasks)
    assert order == ["blocker", "second", "first"]
    assert gate.waiting_count == 0


async def test_cancelled_waiter_does_not_leak_a_slot():
    gate = PriorityGate(1)
    order: list[str] = []
    hold = asyncio.Event()
    blocker = asyncio.ensure_future(_enter(gate, 0, "blocker", order, hold))
    await _settle()
    doomed = asyncio.ensure_future(_enter(gate, 0, "doomed", order, hold))
    await _settle()

    doomed.cancel()
    with pytest.raises(asyncio.CancelledError):
        await doomed
    hold.set()
    await blocker

    # 취소된 표는 자리를 가져가지 않았다: 다음 요청이 바로 들어간다
    late_hold = asyncio.Event()
    late_hold.set()
    await asyncio.wait_for(_enter(gate, 1, "late", order, late_hold), 1)
    assert order == ["blocker", "late"]


async def test_cancel_right_after_admission_hands_slot_on():
    gate = PriorityGate(1)
    order: list[str] = []
    hold = asyncio.Event()
    blocker = asyncio.ensure_future(_enter(gate, 0, "blocker", order, hold))
    await _settle()
    admitted = asyncio.ensure_future(_enter(gate, 0, "admitted", order, asyncio.Event()))
    waiting_hold = asyncio.Event()
    waiting = asyncio.ensure_future(_enter(gate, 1, "next", order, waiting_hold))
    await _settle()

    hold.set()  # blocker가 나가며 admitted에 자리를 준다
    await asyncio.sleep(0)
    admitted.cancel()  # 자리를 받았지만 아직 실행되기 전에 취소됐다
    await asyncio.gather(blocker, admitted, return_exceptions=True)
    await _settle()

    assert "next" in order
    waiting_hold.set()
    await waiting
