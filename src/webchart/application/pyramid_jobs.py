"""피라미드 자동 빌드: 인제스트 직후, 또는 원본을 너무 많이 읽어야 하는 요청이 왔을 때.

큰 데이터셋은 피라미드가 없으면 줌아웃 화면 하나에 원본 전체를 읽는다 (10억 행이면 타일
하나에 약 80초). 그래서
- 인제스트가 끝나면 행 수가 settings.pyramid_auto_min_rows 이상일 때 정렬 컬럼(x)의
  피라미드를 백그라운드에서 만든다.
- 피라미드가 없는데 원본을 예산 넘게 읽어야 하는 요청은 기다리게 하지 않고
  PyramidBuildingError(503, 재시도)로 돌려보낸다. 빌드가 걸려 있지 않으면(서버 재시작 등)
  이때 건다.
- 빌드가 실패한 데이터 버전에는 다시 걸지 않고, 요청도 막지 않는다 (느려도 원본으로 그린다).

빌드는 프로세스마다 한 번에 하나씩 데몬 스레드에서 돈다. 워커가 여럿이어도 build_pyramid가
데이터셋 잠금(exclusive_update) 안에서 최신 피라미드가 이미 있는지 다시 보고 건너뛰므로,
같은 피라미드를 두 번 만들지 않는다.
"""

import logging
import multiprocessing
import threading
import time
from concurrent.futures import ProcessPoolExecutor

from webchart.config import settings
from webchart.core.concurrency import apply_server_settings, in_paint_worker
from webchart.core.errors import PyramidBuildingError
from webchart.models.dataset import ColumnKind, DatasetMeta, DatasetStatus
from webchart.services.data.access import get_dataset_meta

logger = logging.getLogger("webchart.application.pyramid_jobs")

_lock = threading.Lock()
_scheduled: set[tuple[str, str]] = set()
# (데이터셋, x 컬럼) → 빌드가 실패한 data_version
_failed: dict[tuple[str, str], str] = {}
# 프로세스당 동시 빌드 수 1 (CPU·디스크를 렌더와 나눠 쓴다)
_build_slot = threading.Semaphore(1)


def auto_pyramid_column(meta: DatasetMeta) -> str | None:
    """자동으로 피라미드를 만들 x 컬럼 (정렬 컬럼). 대상이 아니면 None."""
    if settings.pyramid_auto_min_rows <= 0 or meta.row_count < settings.pyramid_auto_min_rows:
        return None
    if meta.status is not DatasetStatus.READY or meta.sort_column is None:
        return None
    kinds = {column.name: column.kind for column in meta.columns}
    if kinds.get(meta.sort_column) not in (ColumnKind.NUMERIC, ColumnKind.TIME):
        return None
    has_series = any(
        kind is ColumnKind.NUMERIC and name != meta.sort_column for name, kind in kinds.items()
    )
    return meta.sort_column if has_series else None


def auto_pyramid_pending(meta: DatasetMeta, x_column: str) -> bool:
    """x_column이 자동 피라미드 대상인데 meta에 지금 원본과 맞는 피라미드가 아직 없는지.

    WS 연결은 메타데이터를 들고 있으므로, 이것이 참이면 프레임마다 메타데이터를 다시 읽어
    빌드가 끝난 피라미드를 쓰기 시작한다.
    """
    if auto_pyramid_column(meta) != x_column:
        return False
    info = meta.pyramids.get(x_column)
    return info is None or info.data_version != meta.data_version


def schedule_auto_pyramid(dataset_id: str) -> bool:
    """인제스트 직후에 부른다. 자동 빌드 대상이면 빌드를 걸고 True."""
    meta = get_dataset_meta(dataset_id)
    column = auto_pyramid_column(meta)
    if column is None:
        return False
    return schedule_pyramid_build(dataset_id, column, rebuild=False)


def schedule_pyramid_build(
    dataset_id: str, x_column: str, columns: list[str] | None = None, *, rebuild: bool = True
) -> bool:
    """백그라운드 빌드를 건다. 같은 (데이터셋, x)가 이미 걸려 있으면 아무것도 하지 않고 False.

    rebuild=False면 최신 피라미드가 이미 있을 때 건너뛴다 (자동 빌드).
    """
    key = (dataset_id, x_column)
    with _lock:
        if key in _scheduled:
            return False
        _scheduled.add(key)
    worker = threading.Thread(
        target=_run, args=(key, columns, rebuild), name=f"pyramid-{dataset_id[:8]}", daemon=True
    )
    worker.start()
    return True


def is_building(dataset_id: str, x_column: str) -> bool:
    """이 프로세스에서 빌드가 걸려 있거나 도는 중인지."""
    with _lock:
        return (dataset_id, x_column) in _scheduled


def wait_idle(timeout_s: float) -> bool:
    """이 프로세스의 빌드가 모두 끝날 때까지 기다린다 (테스트·벤치마크용). 끝났으면 True."""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with _lock:
            if not _scheduled:
                return True
        time.sleep(0.02)
    return False


def require_pyramid(meta: DatasetMeta, x_column: str, raw_rows: int, budget: int) -> None:
    """원본을 raw_rows행 읽어야 하는 요청 앞에서 부른다 (피라미드가 없을 때).

    예산을 넘고 자동 피라미드 대상이면 빌드를 걸고 PyramidBuildingError를 낸다.
    대상이 아니거나 이 데이터 버전의 빌드가 실패했으면 그대로 돌아간다 (원본으로 그린다).
    """
    if raw_rows <= budget or auto_pyramid_column(meta) != x_column:
        return
    if in_paint_worker():
        # 빌드 예약과 실패 기록은 서버 프로세스에 있다. 서버가 resolve_building_error로 다시 본다.
        raise PyramidBuildingError(meta.dataset_id, x_column)
    resolve_building_error(meta, x_column)


def _build_in_subprocess(
    dataset_id: str, x_column: str, columns: list[str] | None, *, skip_if_fresh: bool
) -> None:
    """피라미드를 별도 프로세스에서 만들고 끝날 때까지 기다린다 (이 스레드만 기다린다).

    빌드의 numpy 계산이 서버 프로세스의 GIL을 오래 잡지 않게 한다. 빌드 중에도 WS 프레임이
    완성 구간을 스트리밍한다. 잠금(exclusive_update)은 파일 락이라 프로세스를 넘어 지켜진다.
    """
    context = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(
        max_workers=1,
        mp_context=context,
        initializer=apply_server_settings,
        initargs=(settings.model_dump(),),
    ) as pool:
        pool.submit(_build_entry, dataset_id, x_column, columns, skip_if_fresh).result()


def _build_entry(
    dataset_id: str, x_column: str, columns: list[str] | None, skip_if_fresh: bool
) -> None:
    from webchart.application.pyramids import build_pyramid

    build_pyramid(dataset_id, x_column, columns, skip_if_fresh=skip_if_fresh)


def resolve_building_error(meta: DatasetMeta, x_column: str) -> None:
    """피라미드 없이 원본을 예산 넘게 읽어야 할 때의 판단 (서버 프로세스에서).

    이 데이터 버전의 빌드가 실패했으면 그대로 돌아간다 (호출자는 원본으로 그린다).
    아니면 빌드를 걸고(이미 걸려 있으면 그대로) PyramidBuildingError를 낸다.
    """
    with _lock:
        if _failed.get((meta.dataset_id, x_column)) == meta.data_version:
            return
    schedule_pyramid_build(meta.dataset_id, x_column, rebuild=False)
    raise PyramidBuildingError(meta.dataset_id, x_column)


def _run(key: tuple[str, str], columns: list[str] | None, rebuild: bool) -> None:
    from webchart.application.pyramids import build_pyramid

    dataset_id, x_column = key
    try:
        with _build_slot:
            if settings.pyramid_build_process:
                _build_in_subprocess(dataset_id, x_column, columns, skip_if_fresh=not rebuild)
            else:
                build_pyramid(dataset_id, x_column, columns, skip_if_fresh=not rebuild)
        with _lock:
            _failed.pop(key, None)
    except Exception as error:
        logger.error(f"피라미드 빌드 실패: {dataset_id}/{x_column}: {error}")
        try:
            version = get_dataset_meta(dataset_id).data_version
        except Exception:
            version = ""
        with _lock:
            _failed[key] = version
    finally:
        with _lock:
            _scheduled.discard(key)
