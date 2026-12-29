"""JSON 원본의 모양 판단과, 최상위 배열을 메모리 일정하게 JSON Lines로 바꾸는 스트림.

받는 모양
- JSON Lines: 줄마다 객체 하나 (pyarrow가 바로 읽는다). 객체가 여러 줄에 걸친(예쁘게 출력한)
  연속 객체도 받는다.
- 최상위 배열 `[{...}, {...}]`: JsonArrayLines가 바깥 대괄호와 요소 사이 쉼표를 줄바꿈으로 바꿔
  JSON Lines로 흘려보낸다. 파일 전체를 올리지 않는다 (청크 하나 크기의 메모리만 쓴다).
- 작은 객체(SMALL_OBJECT_BYTES 이하): 열 객체 `{"col": [..], ...}`나 배열 하나를 감싼
  `{"data": [{...}, ...]}`. 통째로 읽어 표로 만든다.
"""

import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from webchart.core.errors import DatasetProcessingError

# 통째로 읽어도 되는 JSON 객체 크기 상한 (바이트). 파이썬 객체로 풀면 이보다 수 배 크다.
SMALL_OBJECT_BYTES = 16 << 20
# 배열 → 줄 변환 청크 크기 (바이트). 임시 배열이 이것의 수십 배라 작게 둔다.
ARRAY_CHUNK_BYTES = 1 << 20
_WHITESPACE = b" \t\r\n"


@dataclass(frozen=True, slots=True)
class JsonShape:
    """kind: lines | multiline | array | object. object면 records(표로 만들 값)가 있다."""

    kind: str
    records: Any = None


def sniff_json_shape(path: Path) -> JsonShape:
    """앞부분으로 JSON 모양을 정한다. 작은 객체만 통째로 읽는다."""
    with open(path, "rb") as file:
        head = file.read(1 << 16)
    text = head.removeprefix(b"\xef\xbb\xbf").lstrip(_WHITESPACE)
    if text.startswith(b"["):
        first_char = text[1:].lstrip(_WHITESPACE)[:1]
        if first_char not in (b"{", b"]", b""):
            raise DatasetProcessingError("JSON 배열의 요소는 객체(`{...}`)여야 한다")
        return JsonShape("array")
    if not text.startswith(b"{"):
        raise DatasetProcessingError("JSON 원본은 객체 또는 객체 배열이어야 한다")
    first_line, _, rest = text.partition(b"\n")
    is_single_line = not rest.strip() and path.stat().st_size <= len(head)
    try:
        first = json.loads(first_line)
    except ValueError:
        first = None
    if first is not None:
        # 한 줄짜리 객체는 열 객체·감싼 배열일 수 있다. 아니면 한 행짜리 JSON Lines다.
        records = _records_of(first) if is_single_line else None
        return JsonShape("object", records=records) if records else JsonShape("lines")
    if path.stat().st_size <= SMALL_OBJECT_BYTES:
        try:
            document = json.loads(path.read_bytes().removeprefix(b"\xef\xbb\xbf"))
        except ValueError:
            return JsonShape("multiline")  # 여러 줄에 걸친 객체가 이어진다
        records = _records_of(document)
        if records is None:
            raise DatasetProcessingError(
                "JSON 객체에서 표를 찾지 못했다 "
                "(열 객체 `{컬럼: [값...]}`나 객체 배열 하나를 담은 객체만 받는다)"
            )
        return JsonShape("object", records=records)
    return JsonShape("multiline")


def _records_of(document: Any) -> dict[str, Any] | None:
    """작은 JSON 객체 → {"columns": {...}} 또는 {"rows": [...], "key": 이름}. 표가 없으면 None."""
    if not isinstance(document, dict) or not document:
        return None
    values = list(document.values())
    if all(isinstance(value, list) for value in values):
        lengths = {len(value) for value in values}
        if len(lengths) == 1 and not any(
            isinstance(item, dict | list) for value in values for item in value[:1]
        ):
            return {"columns": document}
    nested = [
        (key, value)
        for key, value in document.items()
        if isinstance(value, list) and value and all(isinstance(item, dict) for item in value)
    ]
    if len(nested) == 1:
        key, rows = nested[0]
        return {"rows": rows, "key": key}
    return None


class JsonArrayLines(io.RawIOBase):
    """최상위 JSON 배열 파일을 JSON Lines 바이트로 바꿔 읽는 스트림.

    문자열 밖의 구조 문자만 본다: 따옴표 짝(이스케이프된 `\\"` 제외)으로 문자열 안팎을 가리고,
    괄호 깊이를 누적합으로 센다. 깊이 1의 쉼표(요소 구분)와 바깥 `]`는 줄바꿈으로, 바깥 `[`와
    문자열 밖의 줄바꿈(예쁘게 출력한 들여쓰기)은 공백으로 바꾼다. 문자열 안에는 JSON 규칙상
    줄바꿈 문자가 나올 수 없으므로 요소 하나가 정확히 한 줄이 된다. 모두 numpy 벡터 연산이다.

    청크 경계를 넘는 상태: 문자열 안인지, 괄호 깊이, 끝에 이어진 역슬래시 개수의 홀짝.
    """

    def __init__(self, path: Path, chunk_bytes: int = ARRAY_CHUNK_BYTES) -> None:
        super().__init__()
        self._file = open(path, "rb")
        self._chunk_bytes = chunk_bytes
        self._pending = b""
        self._is_in_string = False
        self._depth = 0
        self._has_odd_backslashes = False
        self._is_started = False
        self._is_finished = False
        self._is_first_chunk = True

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        while not self._pending:
            chunk = self._file.read(self._chunk_bytes)
            if not chunk:
                if not self._is_finished:
                    raise DatasetProcessingError("JSON 배열이 닫히지 않았다 (파일이 잘렸다)")
                return 0
            if self._is_first_chunk:
                chunk = chunk.removeprefix(b"\xef\xbb\xbf")
                self._is_first_chunk = False
            self._pending = self._transform(chunk)
        size = min(len(buffer), len(self._pending))
        buffer[:size] = self._pending[:size]
        self._pending = self._pending[size:]
        return size

    def close(self) -> None:
        self._file.close()
        super().close()

    def _transform(self, chunk: bytes) -> bytes:
        data = np.frombuffer(chunk, dtype=np.uint8).copy()
        positions = np.arange(len(data), dtype=np.int64)
        is_backslash = data == ord("\\")
        # 각 위치 바로 앞에 이어진 역슬래시 개수 (홀수면 그 따옴표는 이스케이프됐다)
        last_other = np.maximum.accumulate(np.where(is_backslash, -1, positions))
        run_before = np.zeros(len(data), dtype=np.int64)
        run_before[1:] = positions[:-1] - last_other[:-1]
        carried = 1 if self._has_odd_backslashes else 0
        run_before += np.where(np.concatenate(([True], last_other[:-1] < 0)), carried, 0)
        is_quote = (data == ord('"')) & (run_before % 2 == 0)

        toggles = np.cumsum(is_quote, dtype=np.int64) + (1 if self._is_in_string else 0)
        is_outside = ((toggles - is_quote) % 2 == 0) & ~is_quote
        opens = is_outside & ((data == ord("{")) | (data == ord("[")))
        closes = is_outside & ((data == ord("}")) | (data == ord("]")))
        delta = opens.astype(np.int64) - closes
        depth_after = self._depth + np.cumsum(delta)
        depth_before = depth_after - delta

        outer_open = opens & (depth_before == 0)
        outer_close = closes & (depth_after == 0)
        if outer_open.sum() > (0 if self._is_started else 1) or (
            outer_open.any() and self._is_finished
        ):
            raise DatasetProcessingError("JSON 배열이 여러 개다 (최상위 배열 하나만 받는다)")
        top_level = is_outside & (depth_before == 0) & ~outer_open & ~outer_close
        stray = top_level & ~np.isin(data, np.frombuffer(_WHITESPACE, dtype=np.uint8))
        if stray.any():
            raise DatasetProcessingError("JSON 배열 밖에 다른 값이 있다")

        is_newline = is_outside & ((data == ord("\n")) | (data == ord("\r")))
        data[is_newline | outer_open] = ord(" ")
        separators = is_outside & (data == ord(",")) & (depth_before == 1)
        data[separators | outer_close] = ord("\n")

        self._is_started = self._is_started or bool(outer_open.any())
        self._is_finished = self._is_finished or bool(outer_close.any())
        self._is_in_string = bool(toggles[-1] % 2) if len(data) else self._is_in_string
        self._depth = int(depth_after[-1]) if len(data) else self._depth
        trailing = len(data) - 1 - int(last_other[-1]) if len(data) else 0
        if len(data) and last_other[-1] < 0:
            trailing += carried
        self._has_odd_backslashes = trailing % 2 == 1
        return data.tobytes()
