"""인증 레코드 저장소: 데이터 디렉터리의 JSON 파일 하나에 레코드 목록을 둔다.

발급 API 키(`auth/api_keys.json`)와 임베드 토큰(`auth/embed_tokens.json`)이 쓴다.

- 쓰기: 파일 잠금(fcntl.flock) 안에서 읽고, 고치고, 임시 파일 + fsync + os.replace로
  원자적으로 바꾼다. 워커·프로세스가 여럿이어도 쓰기가 섞이지 않고, 반쯤 쓴 파일을 읽지 않는다.
- 읽기: 파일의 (inode, mtime, 크기)가 바뀌었을 때만 다시 읽는다. 요청마다 stat 한 번이라
  싸고, 다른 워커가 키를 폐기하면 다음 요청부터 바로 막힌다.
- Redis에 두지 않는 이유: Redis는 캐시·세션용이라 재시작하면 마지막 저장 이후의 기록(폐기 포함)이
  사라질 수 있다. 폐기된 키가 되살아나면 안 된다.
"""

import fcntl
import json
import logging
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Generic, TypeVar

from pydantic import BaseModel

from webchart.config import settings

logger = logging.getLogger("webchart.auth_store")

AUTH_DIR = "auth"
FORMAT_VERSION = 1

Record = TypeVar("Record", bound=BaseModel)

# 파일 상태 도장: (inode, mtime 나노초, 크기). os.replace는 inode를 바꾸므로 같은 시각에
# 두 번 써도 구별된다.
_Stamp = tuple[int, int, int]


class _Snapshot(Generic[Record]):
    """한 시점의 파일 내용과, 필드별 색인(처음 찾을 때 만든다)."""

    def __init__(self, path: Path, stamp: _Stamp | None, records: tuple[Record, ...]):
        self.path = path
        self.stamp = stamp
        self.records = records
        self._indexes: dict[str, dict[Any, Record]] = {}

    def find(self, field: str, value: Any) -> Record | None:
        index = self._indexes.get(field)
        if index is None:
            index = {getattr(record, field): record for record in self.records}
            self._indexes[field] = index
        return index.get(value)


class JsonRecordStore(Generic[Record]):
    """Pydantic 레코드 목록을 JSON 파일 하나에 두는 저장소."""

    def __init__(self, filename: str, model: type[Record]):
        self._filename = filename
        self._model = model
        self._lock = threading.Lock()
        self._snapshot: _Snapshot[Record] | None = None

    @property
    def path(self) -> Path:
        # data_dir은 테스트마다 바뀌므로 매번 계산한다
        return settings.data_dir / AUTH_DIR / self._filename

    def exists(self) -> bool:
        return self.path.exists()

    def records(self) -> tuple[Record, ...]:
        return self._current().records

    def find(self, field: str, value: Any) -> Record | None:
        """field 값이 value인 레코드 (색인으로 찾는다)."""
        return self._current().find(field, value)

    @contextmanager
    def update(self) -> Iterator[list[Record]]:
        """잠금 안에서 레코드 목록을 고친다. with 블록이 예외 없이 끝나면 저장한다.

        블록 안에서 예외가 나면 아무것도 쓰지 않는다.
        """
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(path.parent / ".lock", "a") as lock_file:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            try:
                records = list(self._read(path)) if path.exists() else []
                yield records
                self._write(path, records)
            finally:
                fcntl.flock(lock_file, fcntl.LOCK_UN)

    def _current(self) -> _Snapshot[Record]:
        path = self.path
        try:
            stat = path.stat()
            stamp: _Stamp | None = (stat.st_ino, stat.st_mtime_ns, stat.st_size)
        except FileNotFoundError:
            stamp = None
        with self._lock:
            snapshot = self._snapshot
        if snapshot is not None and snapshot.path == path and snapshot.stamp == stamp:
            return snapshot
        records = self._read(path) if stamp is not None else ()
        snapshot = _Snapshot(path, stamp, records)
        with self._lock:
            self._snapshot = snapshot
        return snapshot

    def _read(self, path: Path) -> tuple[Record, ...]:
        try:
            document = json.loads(path.read_text())
            return tuple(self._model.model_validate(item) for item in document["records"])
        except FileNotFoundError:
            return ()
        except Exception as error:
            # 읽을 수 없는 파일은 레코드가 없는 것으로 본다 (발급 키가 모두 막힌다 = 닫힌 쪽으로
            # 실패한다). 인증을 켤지는 파일이 있는지로 정하므로 인증이 꺼지지는 않는다.
            logger.error(f"인증 저장소를 읽지 못했다 ({path}): {error}")
            return ()

    def _write(self, path: Path, records: list[Record]) -> None:
        document = {
            "version": FORMAT_VERSION,
            "records": [record.model_dump(mode="json") for record in records],
        }
        staging = path.with_name(f".{path.name}.tmp")
        fd = os.open(staging, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as file:
            json.dump(document, file, ensure_ascii=False, indent=1)
            file.flush()
            os.fsync(file.fileno())
        os.replace(staging, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
