"""데이터셋 접근: 메타데이터 저장소와 원본 범위 읽기의 진입점.

범위 읽기는 infrastructure/raw_store.py(zone map + pyarrow)로 한다.
"""

import json
import logging
import re
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from webchart.config import settings
from webchart.core.errors import DatasetNotFoundError
from webchart.infrastructure.pyramid_store import forget_arrays
from webchart.infrastructure.raw_store import (
    RawStore,
    data_files,
    forget_dataset,
    raw_store_for,
)
from webchart.models.dataset import DatasetMeta

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows: 워커 하나로 돌린다 (스레드 락만 쓴다)
    fcntl = None  # type: ignore[assignment]

logger = logging.getLogger("webchart.data.access")


# 데이터셋 ID 형식. 서버가 만드는 ID는 UUID다. 경로 조각으로 쓰므로 `.`·`/`를 막는다
# (`..`이면 데이터 디렉터리 전체를 가리킨다).
_DATASET_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")

OWNER_FILE = "owner.json"


def dataset_dir(dataset_id: str) -> Path:
    """데이터셋 디렉터리. 형식에 맞지 않는 ID는 없는 데이터셋으로 본다."""
    if not _DATASET_ID.match(dataset_id):
        raise DatasetNotFoundError(dataset_id)
    return settings.data_dir / "datasets" / dataset_id


_dataset_dir = dataset_dir


def dataset_exists(dataset_id: str) -> bool:
    try:
        return (dataset_dir(dataset_id) / "meta.json").exists()
    except DatasetNotFoundError:
        return False


def set_dataset_owner(dataset_id: str, tenant: str | None, created_by: str) -> None:
    """데이터셋의 소유 테넌트를 기록한다. 데이터셋을 만들 때 meta.json보다 먼저 한 번 쓴다.

    meta.json과 따로 두는 이유: meta.json은 인제스트·행 추가·피라미드가 여러 곳에서 새로 쓰므로,
    거기 두면 어느 경로에서 소유자가 빠질 수 있다. 소유자 파일은 만든 뒤 다시 쓰지 않는다.
    소유자 파일이 없으면 운영자만 본다 (닫힌 쪽 기본값).
    """
    directory = dataset_dir(dataset_id)
    directory.mkdir(parents=True, exist_ok=True)
    record = {
        "tenant": tenant,
        "created_by": created_by,
        "created_at": datetime.now(UTC).isoformat(),
    }
    staging = directory / f".{OWNER_FILE}.tmp"
    staging.write_text(json.dumps(record))
    staging.replace(directory / OWNER_FILE)


def dataset_owner(dataset_id: str) -> str | None:
    """데이터셋의 소유 테넌트. 기록이 없거나(운영자가 만든 것, 이전 버전) 읽을 수 없으면 None."""
    try:
        path = dataset_dir(dataset_id) / OWNER_FILE
        tenant = json.loads(path.read_text()).get("tenant")
    except (DatasetNotFoundError, FileNotFoundError, ValueError, AttributeError):
        return None
    return tenant if isinstance(tenant, str) else None


_update_locks: dict[str, threading.Lock] = {}
_update_locks_guard = threading.Lock()


@contextmanager
def exclusive_update(dataset_id: str) -> Iterator[None]:
    """데이터셋의 원본·피라미드를 바꾸는 작업(행 추가, 피라미드 빌드)을 한 번에 하나로 묶는다.

    스레드 락으로 같은 프로세스 안을, 데이터셋 디렉터리의 파일 락(flock)으로 워커
    프로세스끼리를 막는다. 피라미드 빌드 도중 행이 추가되면 그 행이 피라미드에서 빠지고,
    두 워커가 같은 피라미드를 동시에 merge하면 버킷이 깨지기 때문이다.
    """
    with _update_locks_guard:
        thread_lock = _update_locks.setdefault(dataset_id, threading.Lock())
    with thread_lock:
        ds_dir = _dataset_dir(dataset_id)
        if not ds_dir.exists():
            raise DatasetNotFoundError(dataset_id)
        with open(ds_dir / ".update.lock", "a+b") as handle:
            if fcntl is not None:
                fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(handle, fcntl.LOCK_UN)


def get_dataset_meta(dataset_id: str) -> DatasetMeta:
    """meta.json을 읽는다. 없으면 DatasetNotFoundError."""
    meta_path = _dataset_dir(dataset_id) / "meta.json"
    if not meta_path.exists():
        raise DatasetNotFoundError(dataset_id)
    return DatasetMeta.model_validate_json(meta_path.read_text())


def save_dataset_meta(meta: DatasetMeta) -> None:
    """meta.json을 원자적으로 교체한다 (쓰는 도중 다른 스레드가 반쯤 쓴 파일을 읽지 않게)."""
    meta_path = _dataset_dir(meta.dataset_id) / "meta.json"
    staging = meta_path.with_suffix(".json.tmp")
    staging.write_text(meta.model_dump_json(indent=2))
    staging.replace(meta_path)


def raw_store(meta: DatasetMeta) -> RawStore:
    """데이터셋의 원본 저장소. (data_version, 세대)마다 캐시해 재사용한다."""
    # 실시간 추가는 파일을 늘리므로 세대(generation)가 바뀌면 zone map을 새로 만든다
    version = f"{meta.data_version}:{meta.generation}"
    return raw_store_for(_dataset_dir(meta.dataset_id) / "data", meta.dataset_id, version)


def read_sample(dataset_id: str, n: int = 100) -> pd.DataFrame:
    """미리보기용 앞쪽 n행. 앞쪽 로우그룹만 읽으므로 싸다."""
    files = data_files(_dataset_dir(dataset_id) / "data")
    schema = pq.ParquetFile(files[0]).schema_arrow if files else pa.schema([])
    batches: list[pa.RecordBatch] = []
    remaining = n
    for path in files:
        # pre_buffer=False: 켜져 있으면 앞 몇 행을 읽으려고 파일 전체를 미리 읽을 수 있다
        for batch in pq.ParquetFile(path, pre_buffer=False).iter_batches(batch_size=remaining):
            batches.append(batch.slice(0, remaining))
            remaining -= len(batches[-1])
            if remaining <= 0:
                return pa.Table.from_batches(batches, schema=schema).to_pandas()
    return pa.Table.from_batches(batches, schema=schema).to_pandas()


def list_datasets(
    limit: int = 100,
    offset: int = 0,
    visible: Callable[[str | None], bool] | None = None,
) -> list[DatasetMeta]:
    """데이터셋 목록을 created_at 내림차순으로 페이지 단위로 돌려준다.

    visible: 소유 테넌트 → 보여 줄지. 거른 뒤에 페이지를 나눈다. None이면 모두.
    meta.json을 읽지 못하는 디렉터리는 경고만 남기고 건너뛴다.
    """
    datasets_dir = settings.data_dir / "datasets"
    if not datasets_dir.exists():
        return []

    metas: list[DatasetMeta] = []
    for d in sorted(datasets_dir.iterdir()):
        if not d.is_dir():
            continue
        meta_path = d / "meta.json"
        if not meta_path.exists():
            continue
        if visible is not None and not visible(dataset_owner(d.name)):
            continue
        try:
            metas.append(DatasetMeta.model_validate_json(meta_path.read_text()))
        except Exception:
            logger.warning(f"Failed to read metadata for {d.name}")

    metas.sort(key=lambda m: m.created_at, reverse=True)
    return metas[offset : offset + limit]


def delete_dataset(dataset_id: str) -> None:
    """데이터셋 디렉터리를 지운다. 캐시된 원본 저장소와 피라미드 배열 매핑도 버린다.

    그리기 프로세스들의 매핑은 각 프로세스의 청소 스레드가 곧 푼다 (pyramid_store).
    """
    import shutil

    ds_dir = _dataset_dir(dataset_id)
    if not ds_dir.exists():
        raise DatasetNotFoundError(dataset_id)
    forget_dataset(dataset_id)
    forget_arrays(ds_dir)
    shutil.rmtree(ds_dir)
