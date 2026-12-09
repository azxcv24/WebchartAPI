"""렌더 동시성: 스레드 풀 둘과 그리기(paint)용 프로세스 풀.

- 렌더 풀(run_in_thread): 타일 렌더처럼 오래 걸리는 일. 스레드가 그리기 프로세스를 기다린다.
- 대화형 풀(run_interactive): 프레임 계획, 호버, 구간 통계, 메타데이터 읽기처럼 짧고 사용자가
  바로 기다리는 일. 렌더 풀과 나눈 이유: 64명 부하에서 캐시된 타일만으로 끝나는 프레임도
  계획 단계가 렌더 대기열 뒤에 서서 1.5초를 기다렸다.

측정(scripts/bench/bench_render_parallelism.py, 계획 문서 10장 Phase 4):
- fetch+project(pyarrow, numpy)는 GIL을 대부분 놓아 스레드로 충분하다.
- matplotlib 그리기는 GIL에 묶여 스레드 8개가 1개보다 빠르지 않다. 프로세스 8개는 약 6배.
그래서 그리기 단계만 프로세스 풀로 보낸다. 넘기는 것은 투영된 도형(작은 numpy 배열)뿐이다.
"""

import asyncio
import logging
import multiprocessing
import threading
import time
from collections.abc import Callable
from concurrent.futures import Executor, Future, ProcessPoolExecutor, ThreadPoolExecutor
from typing import Any, TypeVar

from webchart.config import settings
from webchart.core.metrics import metrics

logger = logging.getLogger("webchart.concurrency")

T = TypeVar("T")

_render_pool: ThreadPoolExecutor | None = None
_interactive_pool: ThreadPoolExecutor | None = None
_paint_pool: ProcessPoolExecutor | None = None
_paint_warm_up: list[Future[None]] = []
_pool_lock = threading.Lock()


def init_render_pool() -> ThreadPoolExecutor:
    """스레드 풀들과 (설정되어 있으면) 그리기 프로세스 풀을 만든다 (lifespan 시작 시)."""
    global _render_pool, _interactive_pool, _paint_pool
    with _pool_lock:
        if _render_pool is None:
            _render_pool = ThreadPoolExecutor(
                max_workers=render_concurrency(),
                thread_name_prefix="chart-render",
            )
        if _interactive_pool is None:
            _interactive_pool = ThreadPoolExecutor(
                max_workers=settings.interactive_pool_size,
                thread_name_prefix="chart-interactive",
            )
        if _paint_pool is None and settings.paint_processes > 0:
            # spawn: 스레드가 있는 프로세스를 fork하면 잠금 상태가 복사되어 멈출 수 있다
            _paint_pool = ProcessPoolExecutor(
                max_workers=settings.paint_processes,
                mp_context=multiprocessing.get_context("spawn"),
                initializer=_init_paint_worker,
                initargs=(settings.model_dump(),),
            )
            # 워커는 첫 작업 때 하나씩 뜨고 matplotlib import에 약 1초가 걸린다.
            # 첫 화면이 그 비용을 치르지 않게 기동 시점에 미리 띄운다 (wait_for_paint_workers).
            _paint_warm_up[:] = [
                _paint_pool.submit(_warm_up) for _ in range(settings.paint_processes)
            ]
            logger.info(f"그리기 프로세스 풀: {settings.paint_processes}개")
    return _render_pool


async def wait_for_paint_workers(timeout_s: float = 60.0) -> None:
    """그리기 워커가 모두 뜰 때까지 기다린다 (lifespan에서, 요청을 받기 전에).

    기다리지 않으면 서버가 뜨자마자 온 첫 프레임들이 워커 기동(프로세스마다 matplotlib import)을
    기다렸다. 실패하거나 늦어도 서버는 뜬다 (첫 그림이 그 비용을 치를 뿐이다).
    """
    pending = [asyncio.wrap_future(future) for future in _paint_warm_up]
    if not pending:
        return
    started = time.perf_counter()
    try:
        await asyncio.wait_for(asyncio.gather(*pending), timeout_s)
        logger.info(f"그리기 워커 준비: {(time.perf_counter() - started) * 1000:.0f}ms")
    except Exception as error:
        logger.warning(f"그리기 워커 준비를 기다리지 못했다: {error!r}")


def render_concurrency() -> int:
    """동시에 그리는 타일 수: 렌더 스레드 수. 그리기 프로세스보다 적으면 프로세스가 논다."""
    return max(settings.render_pool_size, settings.paint_processes)


def get_render_pool() -> ThreadPoolExecutor:
    if _render_pool is not None:
        return _render_pool
    return init_render_pool()


def _get_interactive_pool() -> ThreadPoolExecutor:
    if _interactive_pool is None:
        init_render_pool()
    assert _interactive_pool is not None
    return _interactive_pool


async def run_in_thread(func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """오래 걸릴 수 있는 막히는 함수를 렌더 스레드 풀에서 실행한다 (타일 렌더, 인제스트 등)."""
    return await _run_in(get_render_pool(), "render", func, *args, **kwargs)


async def run_interactive(func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """짧고 사용자가 바로 기다리는 막히는 함수를 대화형 스레드 풀에서 실행한다.

    프레임 계획, 호버, 구간 통계, 메타데이터 읽기용이다. 렌더 대기열 뒤에 서지 않는다.
    """
    return await _run_in(_get_interactive_pool(), "interactive", func, *args, **kwargs)


async def _run_in(
    pool: ThreadPoolExecutor, name: str, func: Callable[..., T], *args: Any, **kwargs: Any
) -> T:
    """풀에서 실행하고, 차례를 기다린 시간과 실행 시간을 지표로 남긴다 (부하 진단용).

    기다린 시간(webchart_thread_queue_seconds)이 크면 그 풀의 스레드가 모자란 것이다.
    """
    loop = asyncio.get_running_loop()
    submitted = time.perf_counter()

    def timed() -> T:
        started = time.perf_counter()
        metrics.observe(_QUEUE_WAIT, _QUEUE_WAIT_HELP, started - submitted, pool=name)
        try:
            return func(*args, **kwargs)
        finally:
            metrics.observe(_RUN, _RUN_HELP, time.perf_counter() - started, pool=name)

    return await loop.run_in_executor(pool, timed)


_QUEUE_WAIT = "webchart_thread_queue_seconds"
_QUEUE_WAIT_HELP = "스레드 풀(render, interactive)에서 차례를 기다린 시간"
_RUN = "webchart_thread_run_seconds"
_RUN_HELP = "스레드 풀(render, interactive)에서 일을 실행한 시간"


def paint(func: Callable[..., T], *args: Any) -> T:
    """그리기 함수를 실행한다 (동기). 프로세스 풀이 있으면 거기서, 없으면 이 스레드에서.

    렌더 스레드 안에서 부른다. 프로세스 풀이 결과를 줄 때까지 이 스레드만 기다리므로
    이벤트 루프는 막히지 않는다. func와 인자는 pickle할 수 있어야 한다.
    """
    pool: Executor | None = _paint_pool
    if pool is None:
        return func(*args)
    return pool.submit(func, *args).result()


_is_paint_worker = False


def _init_paint_worker(server_settings: dict[str, Any]) -> None:
    """그리기 프로세스 시작: 서버 프로세스의 설정을 그대로 쓰고, 워커임을 표시한다."""
    global _is_paint_worker
    _is_paint_worker = True
    apply_server_settings(server_settings)


def apply_server_settings(server_settings: dict[str, Any]) -> None:
    """자식 프로세스(그리기·피라미드 빌드)가 서버 프로세스와 같은 설정과 로깅을 쓰게 한다.

    자식은 data_dir 등 설정으로 파일을 읽고 쓴다. spawn이라 환경 변수에서 설정을 새로
    읽는데, 서버가 실행 중에 바꾼 값(테스트의 임시 data_dir 등)과 달라지지 않게 덮어쓴다.
    로깅도 서버와 같은 형식으로 stdout에 낸다 (설정하지 않으면 INFO 로그가 사라진다).
    """
    from webchart.core.logging import setup_logging

    for name, value in server_settings.items():
        setattr(settings, name, value)
    setup_logging(settings.debug)


def in_paint_worker() -> bool:
    """그리기 프로세스 안인지. 서버 프로세스에만 있는 상태(빌드 예약 등)를 건드리지 않게 본다."""
    return _is_paint_worker


def _warm_up() -> None:
    """그리기 워커에서 matplotlib을 import하고 작은 그림을 한 번 그린다.

    첫 그림은 글꼴 캐시 등을 읽느라 수백 ms가 걸리므로 첫 요청 전에 치른다.
    """
    import time

    import webchart.application.tiles  # noqa: F401  타일 렌더 전체(pyarrow 등)를 미리 import
    from webchart.domain.geometry import XRange
    from webchart.services.render.matplotlib_renderer import MatplotlibRenderer

    MatplotlibRenderer().render_raster([], XRange(0.0, 1.0), None, 16, 16)
    time.sleep(0.2)  # 같은 워커가 여러 warm-up을 연달아 받지 않게 잠시 붙잡는다


def shutdown_render_pool() -> None:
    global _render_pool, _interactive_pool, _paint_pool
    with _pool_lock:
        if _render_pool is not None:
            _render_pool.shutdown(wait=False)
            _render_pool = None
        if _interactive_pool is not None:
            _interactive_pool.shutdown(wait=False)
            _interactive_pool = None
        _paint_warm_up.clear()
        if _paint_pool is not None:
            _paint_pool.shutdown(wait=False, cancel_futures=True)
            _paint_pool = None
