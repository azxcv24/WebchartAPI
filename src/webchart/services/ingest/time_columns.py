"""문자열·숫자·날짜로 들어온 시간 컬럼을 감지해 timestamp로 바꾼다.

CSV·TSV·JSON은 시간 값을 문자열로 담는다. 문자열로 저장하면 x축 범위를 계산할 수
없으므로(D3) 인제스트 단계에서 timestamp로 바꾼다. 날짜 전용 값(date32, datetime.date)도
자정 시각의 timestamp로 바꿔, 이후 단계가 시간 타입 하나만 다루게 한다.

감지 규칙: 표본의 비결측 값이 **모두** 한 형식으로 파싱되는 컬럼만 시간 컬럼으로 본다.
일부만 파싱되는 컬럼은 범주형 문자열일 가능성이 높아 건드리지 않는다.

형식 (위에서부터 시도한다)
- ISO 8601 계열 (pandas `format="ISO8601"`가 받는 것: `2024-01-02 13:00`, `2024/01/02`, 오프셋 포함)
- 느슨한 원본(텍스트·엑셀, `is_loose`)에서만 추가로:
  - 숫자만 이어 쓴 문자열 `20240102`, `20240102 130000`, `20240102130000`
  - `2024.1.2 13:00:05`, `2024. 1. 2. 오후 3:04:05`, `2024-01-02 3:04 PM` (오전/오후·AM/PM, 소수 초)
  - `2024년 1월 2일`, `2024년 1월 2일 13시 4분 5초`
  - `01/02/2024`·`02/01/2024`: 표본에 12보다 큰 앞자리가 있으면 일/월, 뒷자리가 있으면 월/일.
    둘 다 없으면 모호하다: `/`는 월/일/연(미국식 엑셀), `.`·`-`는 일/월/연으로 읽고 기록한다.
  - 숫자 컬럼: `20240102` 같은 8·12·14자리 정수(이름이 시간 같거나 표본이 10개 이상),
    이름이 시간 같은(time, ts, date, 시간, 일시 …) epoch 초·밀리초·마이크로초·나노초
    (1980~2100년 범위에 모두 들어갈 때. 단위마다 범위가 겹치지 않는다)
- 사용자가 time_format을 주면 그 형식(strptime 또는 epoch_s/ms/us/ns)을 먼저 쓴다.

시간대 처리
- 오프셋이 없는 값(naive)은 그대로 naive timestamp로 저장한다 (벽시계 값 유지).
- 오프셋이 있는 값은 UTC timestamp로 저장한다. 오프셋이 섞여 있어도 UTC로 통일된다.
- 표본에는 오프셋이 없었는데 뒤쪽에 오프셋 있는 값이 섞이면, 그 값만 UTC 벽시계로 바꾼다.
- epoch 값은 정의상 UTC라 UTC timestamp로 저장한다.

인제스트는 배치 단위로 바꾼다 (to_timestamp, column_plan.ColumnPlan.apply). 감지는 첫 배치의
표본으로 한 번 한다. 표본 밖에서 파싱되지 않는 값은 결측이 되고(대용량 인제스트 전체를 값 하나
때문에 실패시키지 않는다), 그 개수를 IngestReport에 남긴다.
"""

import re
import warnings
from dataclasses import dataclass, field

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc

from webchart.services.ingest.ingest_options import DEFAULT_NA_VALUES

# 감지에 쓰는 표본 행 수 (첫 배치 앞부분)
SAMPLE_ROWS = 1000
# 이름 힌트 없이 숫자 컬럼을 YYYYMMDD 날짜로 보려면 필요한 표본 값 수
COMPACT_NUMBER_MIN_VALUES = 10
# epoch 값으로 볼 범위 [1980-01-01, 2100-01-01) (초). 단위마다 범위가 겹치지 않는다
EPOCH_RANGE_S = (315_532_800, 4_102_444_800)
EPOCH_UNITS_NS = {"s": 1_000_000_000, "ms": 1_000_000, "us": 1_000, "ns": 1}
_EPOCH_UNIT_NAMES = {"s": "초", "ms": "밀리초", "us": "마이크로초", "ns": "나노초"}
# timestamp[ns]가 나타낼 수 있는 연도
_MIN_YEAR, _MAX_YEAR = 1678, 2261

# 시간 컬럼처럼 보이는 이름 (영문은 단어 경계, 한글은 부분 문자열)
_TIME_NAME = re.compile(
    r"(?:^|[^a-z])(?:time|timestamp|ts|date|datetime|dt|epoch|unix)(?:[^a-z]|$)"
    r"|_at$|(?:^|[^a-z])(?:created|updated)(?:[^a-z]|$)"
    r"|시간|일시|시각|날짜|일자|년월일|타임스탬프"
)

_AMPM = r"오전|오후|AM|PM|am|pm|A\.M\.|P\.M\.|a\.m\.|p\.m\."
_PM_WORDS = ["오후", "PM", "pm", "P.M.", "p.m."]
_CLOCK = (
    rf"(?:(?P<ap1>{_AMPM})\s*)?(?P<H>\d{{1,2}}):(?P<M>\d{{2}})"
    rf"(?::(?P<S>\d{{2}})(?:[.,](?P<f>\d{{1,9}}))?)?(?:\s*(?P<ap2>{_AMPM}))?"
)
_KOREAN_CLOCK = (
    r"(?:(?P<ap1>오전|오후)\s*)?(?P<H>\d{1,2})\s*시(?:\s*(?P<M>\d{1,2})\s*분)?"
    r"(?:\s*(?P<S>\d{1,2})(?:[.,](?P<f>\d{1,9}))?\s*초)?"
)
_YMD = r"(?P<y>\d{4})\s*(?P<sep>[-/.])\s*(?P<m>\d{1,2})\s*[-/.]\s*(?P<d>\d{1,2})\.?"
_KOREAN_DATE = r"(?P<y>\d{4})\s*년\s*(?P<m>\d{1,2})\s*월\s*(?P<d>\d{1,2})\s*일"
_ABY = r"(?P<a>\d{1,2})\s*(?P<sep>[-/.])\s*(?P<b>\d{1,2})\s*[-/.]\s*(?P<y>\d{4})"

# 비 ISO 문자열 형식: 키 → 정규식 (RE2·re 공통 문법, 앞뒤 공백을 뗀 값에 쓴다).
# dmy·mdy는 같은 정규식을 쓰고 a·b를 일·월 중 무엇으로 읽는지만 다르다.
TIME_PATTERNS = {
    "compact": (
        r"^(?P<y>\d{4})(?P<m>\d{2})(?P<d>\d{2})"
        r"(?:[T ]?(?P<H>\d{2})(?P<M>\d{2})(?P<S>\d{2})?(?:[.,](?P<f>\d{1,9}))?)?$"
    ),
    "ymd": rf"^{_YMD}(?:(?:\s+|T){_CLOCK})?$",
    "ymd_korean_clock": rf"^{_YMD}\s*{_KOREAN_CLOCK}$",
    "korean": rf"^{_KOREAN_DATE}(?:\s*{_CLOCK})?$",
    "korean_korean_clock": rf"^{_KOREAN_DATE}\s*{_KOREAN_CLOCK}$",
    "dmy": rf"^{_ABY}(?:(?:\s+|T){_CLOCK})?$",
    "mdy": rf"^{_ABY}(?:(?:\s+|T){_CLOCK})?$",
}
# 시각만 있는 값 (날짜 컬럼과 합칠 때만 쓴다)
TIME_OF_DAY_PATTERNS = {"clock": rf"^{_CLOCK}$", "korean_clock": rf"^{_KOREAN_CLOCK}$"}


@dataclass(frozen=True, slots=True)
class TimeColumn:
    """시간으로 바꿀 컬럼과 바꾸는 방법.

    방법은 하나만 정해진다: epoch_unit(수치 epoch) → is_compact_number(YYYYMMDD 정수) →
    strptime_format → pattern(TIME_PATTERNS 키) → 그 밖(ISO 8601 문자열 또는 날짜 값).
    label·example·is_date_only는 기록용이라 비교에 쓰지 않는다.
    """

    name: str
    is_tz_aware: bool
    is_text: bool = True  # False면 날짜 값(date)이라 ISO 8601 파싱 형식을 쓰지 않는다
    pattern: str | None = None
    strptime_format: str | None = None
    epoch_unit: str | None = None
    is_compact_number: bool = False
    label: str = field(default="ISO 8601", compare=False)
    example: str | None = field(default=None, compare=False)
    is_date_only: bool = field(default=False, compare=False)
    is_ambiguous_order: bool = field(default=False, compare=False)

    @property
    def arrow_type(self) -> pa.DataType:
        """변환 뒤 타입: timestamp[ns], 오프셋이 있던 컬럼은 UTC."""
        return pa.timestamp("ns", tz="UTC" if self.is_tz_aware else None)

    def describe(self) -> str:
        """기록용 문장."""
        example = f", 예: {self.example!r}" if self.example is not None else ""
        if self.epoch_unit is not None:
            unit = _EPOCH_UNIT_NAMES[self.epoch_unit]
            suffix = f" (예: {self.example!r})" if self.example is not None else ""
            return f"`{self.name}` 컬럼을 epoch {unit}로 보고 시간(UTC)으로 바꿨다{suffix}"
        text = f"`{self.name}` 컬럼을 시간으로 바꿨다 (형식 {self.label}{example})"
        if self.is_ambiguous_order:
            order = "월/일/연" if self.pattern == "mdy" else "일/월/연"
            text += f". 일·월 순서가 모호해 {order}으로 읽었다 (다르면 time_format 옵션을 준다)"
        return text


def detect_time_columns(sample: pd.DataFrame) -> list[TimeColumn]:
    """표본에서 ISO 8601 시간 문자열 컬럼과 날짜 전용 컬럼을 찾는다 (엄격한 감지)."""
    detected: list[TimeColumn] = []
    for name in sample.columns:
        try:
            values = pa.array(sample[name], from_pandas=True)
        except (pa.ArrowInvalid, pa.ArrowTypeError):
            continue
        column = detect_time_column(str(name), values)
        if column is not None:
            detected.append(column)
    return detected


def detect_time_column(
    name: str,
    values: pa.Array,
    *,
    is_loose: bool = False,
    time_format: str | None = None,
    na_values: list[str] | None = None,
) -> TimeColumn | None:
    """컬럼 하나가 시간 컬럼인지 표본으로 판단한다. 표본의 모든 값이 한 형식이어야 한다."""
    na_values = na_values if na_values is not None else list(DEFAULT_NA_VALUES)
    if pa.types.is_date(values.type):
        return _date_column(name)
    if pa.types.is_timestamp(values.type):
        return None  # 이미 시간이다
    if time_format is not None:
        column = _with_format(name, values, time_format, na_values, is_forced=False)
        if column is not None:
            return column
    if _is_numeric(values.type):
        return _numeric_time(name, values, is_loose=is_loose, is_forced=False) if is_loose else None
    if not _is_string(values.type):
        return None
    meaningful = _meaningful(values, na_values)
    if len(meaningful) == 0:
        return None
    if is_loose:
        column = _pattern_time(name, meaningful, ("compact",), is_forced=False)
        if column is not None:
            return column
    column = _iso_time(name, meaningful)
    if column is not None or not is_loose:
        return column
    return _pattern_time(name, meaningful, tuple(TIME_PATTERNS), is_forced=False)


def force_time_column(
    name: str, values: pa.Array, time_format: str | None, na_values: list[str]
) -> tuple[TimeColumn | None, int]:
    """사용자가 지정한 시간 컬럼(time_column): 가장 많이 읽히는 형식을 고른다.

    (형식, 표본에서 읽지 못한 값 수). 하나도 못 읽으면 형식이 None이다.
    """
    if pa.types.is_date(values.type):
        return _date_column(name), 0
    if pa.types.is_timestamp(values.type):
        return TimeColumn(name, is_tz_aware=values.type.tz is not None, is_text=False), 0
    if time_format is not None:
        column = _with_format(name, values, time_format, na_values, is_forced=True)
        return column, _sample_failures(values, column, na_values)
    if _is_numeric(values.type):
        column = _numeric_time(name, values, is_loose=True, is_forced=True)
        return column, _sample_failures(values, column, na_values)
    if not _is_string(values.type):
        return None, 0
    meaningful = _meaningful(values, na_values)
    if len(meaningful) == 0:
        return None, 0
    candidates: list[TimeColumn] = []
    full = _pattern_time(name, meaningful, ("compact",), is_forced=False) or _iso_time(
        name, meaningful
    )
    if full is not None:
        return full, 0
    for key in TIME_PATTERNS:
        column = _pattern_time(name, meaningful, (key,), is_forced=True)
        if column is not None:
            candidates.append(column)
    iso_partial = _iso_time(name, meaningful, is_forced=True)
    if iso_partial is not None:
        candidates.append(iso_partial)
    if not candidates:
        return None, len(meaningful)
    scored = [(len(meaningful) - _sample_failures(values, c, na_values), c) for c in candidates]
    parsed, best = max(scored, key=lambda item: item[0])
    if parsed == 0:
        return None, len(meaningful)
    return best, len(meaningful) - parsed


def to_timestamp(
    values: pa.Array, column: TimeColumn, na_values: list[str]
) -> tuple[pa.Array, int, str | None]:
    """값 배열 → timestamp[ns]. (결과, 파싱하지 못해 결측이 된 값 수, 그 예)."""
    if column.epoch_unit is not None:
        converted = _epoch_to_timestamp(values, column.epoch_unit, column.arrow_type)
    elif column.is_compact_number:
        converted = _compact_number_to_timestamp(values, column.arrow_type)
    elif column.strptime_format is not None:
        converted = _strptime(values, column.strptime_format, column.arrow_type)
    elif column.pattern is not None:
        converted = _pattern_to_timestamp(values, column.pattern, column.arrow_type)
    else:
        converted = _iso_to_timestamp(values, column, na_values)
    failed, example = _failures(values, converted, na_values)
    return converted, failed, example


def is_time_like_name(name: str) -> bool:
    """컬럼 이름이 시간을 뜻하는 것 같은가 (epoch·정수 날짜 판단의 힌트)."""
    return bool(_TIME_NAME.search(name.lower()))


def detect_time_of_day(values: pa.Array, na_values: list[str]) -> str | None:
    """표본의 모든 값이 시각만 있는 값(`13:04:05`, `오후 3:04`, `13시 4분`)이면 그 형식 키."""
    if not _is_string(values.type):
        return None
    meaningful = _meaningful(values, na_values)
    if len(meaningful) == 0:
        return None
    for key, pattern in TIME_OF_DAY_PATTERNS.items():
        parts = pc.extract_regex(meaningful, pattern)
        if parts.null_count:
            continue
        _, is_valid = _clock_nanos(parts, len(meaningful))
        if bool(is_valid.all()):
            return key
    return None


def time_of_day_nanos(values: pa.Array, key: str) -> tuple[np.ndarray, np.ndarray]:
    """시각 문자열 → (자정부터의 나노초, 읽었는가)."""
    trimmed = pc.utf8_trim_whitespace(values.cast(pa.string()))
    parts = pc.extract_regex(trimmed, TIME_OF_DAY_PATTERNS[key])
    nanos, is_valid = _clock_nanos(parts, len(trimmed))
    return nanos, is_valid & _valid_mask(parts)


# ── 감지 ─────────────────────────────────────────────────────────────────────


def _date_column(name: str) -> TimeColumn:
    return TimeColumn(name, is_tz_aware=False, is_text=False, label="날짜", is_date_only=True)


def _iso_time(name: str, values: pa.Array, is_forced: bool = False) -> TimeColumn | None:
    """모든 값이 ISO 8601(pandas가 받는 범위)이면 TimeColumn. 강제면 하나라도 읽히면."""
    series = values.to_pandas()
    for to_utc in (False, True):
        try:
            with warnings.catch_warnings():
                # 오프셋이 섞인 값을 utc=False로 파싱하면 pandas가 FutureWarning과 함께
                # object 결과를 돌려준다. 이 경우는 아래 dtype 검사로 걸러 UTC로 재시도한다.
                warnings.simplefilter("ignore", FutureWarning)
                parsed = pd.to_datetime(
                    series,
                    format="ISO8601",
                    utc=to_utc,
                    errors="coerce" if is_forced else "raise",
                )
        except (ValueError, TypeError, OverflowError):
            continue
        if not pd.api.types.is_datetime64_any_dtype(parsed):
            continue
        if is_forced and parsed.notna().sum() == 0:
            return None
        stamps = parsed.dropna()
        has_clock_text = bool(series.astype(str).str.contains(":").any())
        is_date_only = not has_clock_text and bool((stamps == stamps.dt.normalize()).all())
        return TimeColumn(
            name,
            is_tz_aware=parsed.dt.tz is not None,
            label="ISO 8601",
            example=str(series.iloc[0]),
            is_date_only=is_date_only,
        )
    return None


def _pattern_time(
    name: str, values: pa.Array, keys: tuple[str, ...], is_forced: bool
) -> TimeColumn | None:
    """keys 형식 중 표본의 모든 값(강제면 하나 이상)이 읽히는 첫 형식."""
    for key in keys:
        if key == "mdy":
            continue  # dmy에서 순서까지 정한다
        parts = pc.extract_regex(values, TIME_PATTERNS[key])
        matched = _valid_mask(parts)
        if not matched.any() or (not is_forced and not matched.all()):
            continue
        is_ambiguous = False
        if key == "dmy":
            order, is_ambiguous = _day_month_order(parts, matched)
            if order is None:
                continue
            key = order
        nanos, is_valid = _assemble(parts, key, len(values))
        is_valid &= matched
        if not is_valid.any() or (not is_forced and not is_valid.all()):
            continue
        example = str(values[int(np.argmax(is_valid))].as_py())
        has_clock = "H" in parts.type.names and bool(
            pc.any(pc.not_equal(pc.fill_null(parts.field("H"), ""), "")).as_py()
        )
        return TimeColumn(
            name,
            is_tz_aware=False,
            pattern=key,
            label=_describe_pattern(key, example),
            example=example,
            is_date_only=not has_clock,
            is_ambiguous_order=is_ambiguous,
        )
    return None


def _day_month_order(parts: pa.StructArray, matched: np.ndarray) -> tuple[str | None, bool]:
    """`a/b/yyyy`의 일·월 순서: (dmy | mdy | None, 모호한가)."""
    first = _int_field(parts, "a", 0)[matched]
    second = _int_field(parts, "b", 0)[matched]
    first_is_day = bool((first > 12).any())
    second_is_day = bool((second > 12).any())
    if first_is_day and second_is_day:
        return None, False
    if first_is_day:
        return "dmy", False
    if second_is_day:
        return "mdy", False
    separator = pc.filter(parts.field("sep"), pa.array(matched))[0].as_py()
    return ("mdy" if separator == "/" else "dmy"), True


def _numeric_time(
    name: str, values: pa.Array, *, is_loose: bool, is_forced: bool
) -> TimeColumn | None:
    """숫자 컬럼: YYYYMMDD[HHMM[SS]] 정수 또는 (시간 같은 이름의) epoch."""
    numbers = _finite_numbers(values)
    if len(numbers) == 0:
        return None
    is_hinted = is_forced or is_time_like_name(name)
    if is_hinted or len(numbers) >= COMPACT_NUMBER_MIN_VALUES:
        _, is_valid = _compact_number_nanos(numbers)
        if is_valid.all():
            digits = len(str(int(numbers[0])))
            label = {8: "YYYYMMDD", 12: "YYYYMMDDHHMM", 14: "YYYYMMDDHHMMSS"}[digits]
            return TimeColumn(
                name,
                is_tz_aware=False,
                is_compact_number=True,
                label=label + " 정수",
                example=str(int(numbers[0])),
                is_date_only=digits == 8,
            )
    if not is_hinted:
        return None
    for unit, ns_per_unit in EPOCH_UNITS_NS.items():
        scale = 1_000_000_000 // ns_per_unit
        low, high = EPOCH_RANGE_S[0] * scale, EPOCH_RANGE_S[1] * scale
        if bool(((numbers >= low) & (numbers < high)).all()):
            return TimeColumn(
                name,
                is_tz_aware=True,
                epoch_unit=unit,
                label=f"epoch {unit}",
                example=_number_text(numbers[0]),
            )
    return None


def _with_format(
    name: str, values: pa.Array, time_format: str, na_values: list[str], is_forced: bool
) -> TimeColumn | None:
    """사용자가 준 time_format으로 읽는다. 강제가 아니면 표본이 모두 읽혀야 한다.

    epoch 단위는 강제(time_column)가 아니면 표본이 모두 그 단위의 1980~2100년 범위에 들어야 한다
    (time_format만 주고 컬럼을 지정하지 않았을 때 다른 숫자 컬럼까지 바꾸지 않게).
    """
    if time_format.lower().startswith("epoch_"):
        unit = time_format.lower().removeprefix("epoch_")
        if unit not in EPOCH_UNITS_NS or not _is_numeric(values.type):
            return None
        numbers = _finite_numbers(values)
        if len(numbers) == 0:
            return None
        if not is_forced:
            scale = 1_000_000_000 // EPOCH_UNITS_NS[unit]
            low, high = EPOCH_RANGE_S[0] * scale, EPOCH_RANGE_S[1] * scale
            if not bool(((numbers >= low) & (numbers < high)).all()):
                return None
        return TimeColumn(
            name,
            is_tz_aware=True,
            epoch_unit=unit,
            label=f"epoch {unit}",
            example=_number_text(numbers[0]),
        )
    if not (_is_string(values.type) or _is_numeric(values.type)):
        return None
    column = TimeColumn(
        name,
        is_tz_aware="%z" in time_format,
        strptime_format=time_format,
        label=time_format,
    )
    meaningful = _meaningful(_as_text(values), na_values)
    if len(meaningful) == 0:
        return None
    parsed = _strptime(meaningful, time_format, column.arrow_type)
    parsed_count = len(parsed) - parsed.null_count
    if parsed_count == 0 or (not is_forced and parsed.null_count):
        return None
    first = meaningful[int(np.argmax(parsed.is_valid().to_numpy(zero_copy_only=False)))]
    return TimeColumn(
        name,
        is_tz_aware=column.is_tz_aware,
        strptime_format=time_format,
        label=time_format,
        example=str(first.as_py()),
    )


def _sample_failures(values: pa.Array, column: TimeColumn | None, na_values: list[str]) -> int:
    if column is None:
        return 0
    _, failed, _ = to_timestamp(values, column, na_values)
    return failed


# ── 변환 ─────────────────────────────────────────────────────────────────────


def _iso_to_timestamp(values: pa.Array, column: TimeColumn, na_values: list[str]) -> pa.Array:
    """ISO 8601 문자열·날짜 값 → timestamp[ns] (tz-aware면 UTC).

    Arrow의 ISO 8601 파서를 먼저 쓴다. 파싱에 성공한 값은 pandas `to_datetime(format="ISO8601")`과
    같고 수십 배 빠르다. Arrow가 받지 않는 형식(예: `2026/01/01`, 오프셋 없는 값을 UTC로 읽기)이나
    잘못된 값이 하나라도 있으면 그 배치는 pandas로 파싱한다. 빠른 길이 실패하면 앞뒤 공백과
    결측 표기(`-` 등)를 걷어 내고 한 번 더 빠른 길을 시도한다 (깨끗한 배치는 한 번에 끝난다).
    """
    try:
        return pc.cast(values, column.arrow_type)
    except (pa.ArrowInvalid, pa.ArrowNotImplementedError):
        pass
    if _is_string(values.type):
        values = _null_na_tokens(pc.utf8_trim_whitespace(values), na_values)
        try:
            return pc.cast(values, column.arrow_type)
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError):
            pass
    series = values.to_pandas()
    text_format = "ISO8601" if column.is_text else None
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)
        try:
            parsed = pd.to_datetime(
                series, format=text_format, utc=column.is_tz_aware, errors="coerce"
            )
        except ValueError:
            parsed = None
    if parsed is None or not pd.api.types.is_datetime64_any_dtype(parsed):
        # 오프셋 없는 컬럼에 오프셋 있는 값이 섞였다: 그 값은 UTC 벽시계로 바꾼다
        parsed = pd.to_datetime(
            series, format=text_format, utc=True, errors="coerce"
        ).dt.tz_localize(None)
    return pa.Array.from_pandas(parsed, type=column.arrow_type)


def _pattern_to_timestamp(values: pa.Array, key: str, arrow_type: pa.DataType) -> pa.Array:
    trimmed = pc.utf8_trim_whitespace(values.cast(pa.string()))
    parts = pc.extract_regex(trimmed, TIME_PATTERNS[key])
    nanos, is_valid = _assemble(parts, key, len(trimmed))
    is_valid &= _valid_mask(parts)
    return pa.array(nanos, type=arrow_type, mask=~is_valid)


def _strptime(values: pa.Array, time_format: str, arrow_type: pa.DataType) -> pa.Array:
    text = pc.utf8_trim_whitespace(_as_text(values))
    parsed = pc.strptime(text, format=time_format, unit="ns", error_is_null=True)
    return pc.cast(parsed, arrow_type)


def _epoch_to_timestamp(values: pa.Array, unit: str, arrow_type: pa.DataType) -> pa.Array:
    """epoch 수 → timestamp[ns, UTC]. 정수는 정확히, 실수는 ns로 반올림한다."""
    ns_per_unit = EPOCH_UNITS_NS[unit]
    is_present = values.is_valid().to_numpy(zero_copy_only=False)
    if pa.types.is_integer(values.type):
        raw = pc.fill_null(values.cast(pa.int64()), 0).to_numpy(zero_copy_only=False)
        limit = np.iinfo(np.int64).max // ns_per_unit
        is_valid = is_present & (np.abs(raw) <= limit)
        nanos = np.where(is_valid, raw, 0) * ns_per_unit
    else:
        raw_float = pc.fill_null(values.cast(pa.float64()), 0.0).to_numpy(zero_copy_only=False)
        scaled = raw_float * ns_per_unit
        is_valid = is_present & np.isfinite(scaled) & (np.abs(scaled) < 9.2e18)
        nanos = np.round(np.where(is_valid, scaled, 0.0)).astype(np.int64)
    return pa.array(nanos, type=pa.int64(), mask=~is_valid).cast(arrow_type)


def _compact_number_to_timestamp(values: pa.Array, arrow_type: pa.DataType) -> pa.Array:
    is_present = values.is_valid().to_numpy(zero_copy_only=False)
    floats = pc.cast(values, pa.float64(), safe=False)
    numbers = pc.fill_null(floats, 0.0).to_numpy(zero_copy_only=False)
    nanos, is_valid = _compact_number_nanos(numbers)
    is_valid &= is_present
    return pa.array(nanos, type=pa.int64(), mask=~is_valid).cast(arrow_type)


def _compact_number_nanos(numbers: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """8·12·14자리 정수(YYYYMMDD, +HHMM, +HHMMSS) → (나노초, 읽었는가)."""
    finite = np.isfinite(numbers) & (numbers == np.floor(numbers))
    whole = np.where(finite, numbers, 0).astype(np.int64)
    is_date = (whole >= 10_000_000) & (whole < 100_000_000)
    is_minute = (whole >= 100_000_000_000) & (whole < 1_000_000_000_000)
    is_second = (whole >= 10_000_000_000_000) & (whole < 100_000_000_000_000)
    seconds = np.where(is_second, whole % 100, 0)
    rest = np.where(is_second, whole // 100, whole)
    minutes = np.where(is_second | is_minute, rest % 100, 0)
    hours = np.where(is_second | is_minute, rest // 100 % 100, 0)
    ymd = np.where(is_second | is_minute, rest // 10_000, whole)
    nanos, is_valid = _civil_to_nanos(
        ymd // 10_000, ymd // 100 % 100, ymd % 100, hours, minutes, seconds, np.zeros_like(whole)
    )
    return nanos, is_valid & finite & (is_date | is_minute | is_second)


def _assemble(parts: pa.StructArray, key: str, length: int) -> tuple[np.ndarray, np.ndarray]:
    """정규식 추출 결과 → (나노초, 읽었는가). 일·월 범위, 시각 범위, 오전/오후를 검사한다."""
    year = _int_field(parts, "y", 0)
    if key in ("dmy", "mdy"):
        first, second = _int_field(parts, "a", 0), _int_field(parts, "b", 0)
        day, month = (first, second) if key == "dmy" else (second, first)
    else:
        month, day = _int_field(parts, "m", 0), _int_field(parts, "d", 0)
    clock_nanos, clock_valid = _clock_nanos(parts, length)
    date_nanos, date_valid = _civil_to_nanos(
        year, month, day, *(np.zeros(length, np.int64) for _ in range(4))
    )
    return date_nanos + clock_nanos, date_valid & clock_valid


def _clock_nanos(parts: pa.StructArray, length: int) -> tuple[np.ndarray, np.ndarray]:
    """시·분·초·소수 초·오전/오후 → (자정부터의 나노초, 범위가 맞는가). 없는 칸은 0이다."""
    hour = _int_field(parts, "H", 0, length)
    minute = _int_field(parts, "M", 0, length)
    second = _int_field(parts, "S", 0, length)
    fraction = _fraction_nanos(parts, length)
    has_meridiem, is_pm = _meridiem(parts, length)
    hour_valid = np.where(has_meridiem, (hour >= 0) & (hour <= 12), (hour >= 0) & (hour <= 23))
    hour24 = np.where(has_meridiem, hour % 12 + np.where(is_pm, 12, 0), hour)
    is_valid = hour_valid & (minute >= 0) & (minute <= 59) & (second >= 0) & (second <= 59)
    nanos = ((hour24 * 60 + minute) * 60 + second) * 1_000_000_000 + fraction
    return nanos, is_valid


def _civil_to_nanos(
    year: np.ndarray,
    month: np.ndarray,
    day: np.ndarray,
    hour: np.ndarray,
    minute: np.ndarray,
    second: np.ndarray,
    fraction_ns: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """그레고리력 날짜·시각 → (epoch 나노초, 범위가 맞는가). days_from_civil(H. Hinnant)."""
    is_leap = (year % 4 == 0) & ((year % 100 != 0) | (year % 400 == 0))
    month_days = np.array([31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31], np.int64)
    days_in_month = month_days[np.clip(month - 1, 0, 11)] + ((month == 2) & is_leap)
    is_valid = (
        (year >= _MIN_YEAR)
        & (year <= _MAX_YEAR)
        & (month >= 1)
        & (month <= 12)
        & (day >= 1)
        & (day <= days_in_month)
        & (hour >= 0)
        & (hour <= 23)
        & (minute >= 0)
        & (minute <= 59)
        & (second >= 0)
        & (second <= 59)
    )
    shifted_year: np.ndarray = np.where(is_valid, year, 1970) - (np.where(is_valid, month, 1) <= 2)
    safe_month = np.where(is_valid, month, 1)
    safe_day = np.where(is_valid, day, 1)
    era = np.floor_divide(shifted_year, 400)
    year_of_era = shifted_year - era * 400
    day_of_year = (153 * ((safe_month + 9) % 12) + 2) // 5 + safe_day - 1
    day_of_era = year_of_era * 365 + year_of_era // 4 - year_of_era // 100 + day_of_year
    days = era * 146_097 + day_of_era - 719_468
    seconds = ((days * 24 + hour) * 60 + minute) * 60 + second
    nanos = np.where(is_valid, seconds * 1_000_000_000 + fraction_ns, 0)
    return nanos.astype(np.int64), is_valid


def _int_field(
    parts: pa.StructArray, name: str, default: int, length: int | None = None
) -> np.ndarray:
    """정규식 그룹 → int64 배열. 그룹이 없거나 비었으면 default."""
    if name not in parts.type.names:
        return np.full(length if length is not None else len(parts), default, np.int64)
    text = parts.field(name)
    text = pc.if_else(pc.equal(pc.fill_null(text, ""), ""), pa.scalar(None, pa.string()), text)
    numbers = pc.fill_null(pc.cast(text, pa.int64()), default)
    return numbers.to_numpy(zero_copy_only=False).astype(np.int64)


def _fraction_nanos(parts: pa.StructArray, length: int) -> np.ndarray:
    """소수 초 그룹(최대 9자리) → 나노초."""
    if "f" not in parts.type.names:
        return np.zeros(length, np.int64)
    text = pc.fill_null(parts.field("f"), "")
    padded = pc.utf8_slice_codeunits(pc.utf8_rpad(text, width=9, padding="0"), 0, 9)
    return pc.cast(padded, pa.int64()).to_numpy(zero_copy_only=False).astype(np.int64)


def _meridiem(parts: pa.StructArray, length: int) -> tuple[np.ndarray, np.ndarray]:
    """오전/오후 표기(앞이나 뒤): (표기가 있는가, 오후인가)."""
    names = [name for name in ("ap1", "ap2") if name in parts.type.names]
    if not names:
        return np.zeros(length, bool), np.zeros(length, bool)
    merged = pc.fill_null(parts.field(names[0]), "")
    for name in names[1:]:
        merged = pc.if_else(pc.equal(merged, ""), pc.fill_null(parts.field(name), ""), merged)
    has_meridiem = pc.not_equal(merged, "").to_numpy(zero_copy_only=False)
    is_pm = pc.is_in(merged, value_set=pa.array(_PM_WORDS)).to_numpy(zero_copy_only=False)
    return has_meridiem, is_pm


def _valid_mask(parts: pa.StructArray) -> np.ndarray:
    return parts.is_valid().to_numpy(zero_copy_only=False)


def _failures(
    values: pa.Array, converted: pa.Array, na_values: list[str]
) -> tuple[int, str | None]:
    """원래 값이 있었는데(결측 표기 제외) 결측이 된 수와 그 예."""
    if converted.null_count == values.null_count:
        return 0, None  # 결측이 늘지 않았다 (깨끗한 배치는 여기서 끝난다)
    lost = pc.and_(values.is_valid(), converted.is_null())
    if _is_string(values.type):
        trimmed = pc.utf8_trim_whitespace(values.cast(pa.string()))
        is_na = pc.is_in(trimmed, value_set=pa.array(na_values, pa.string()))
        lost = pc.and_(lost, pc.invert(pc.fill_null(is_na, False)))
    elif _is_numeric(values.type) and pa.types.is_floating(values.type):
        lost = pc.and_(lost, pc.invert(pc.is_nan(values)))
    count = int(pc.sum(lost).as_py() or 0)
    if count == 0:
        return 0, None
    return count, str(pc.filter(values, lost)[0].as_py())


# ── 보조 ─────────────────────────────────────────────────────────────────────


def _meaningful(values: pa.Array, na_values: list[str]) -> pa.Array:
    """결측·결측 표기를 뺀, 앞뒤 공백을 떼어 낸 문자열."""
    trimmed = pc.utf8_trim_whitespace(values.cast(pa.string()))
    is_missing = pc.or_(
        pc.is_null(trimmed), pc.is_in(trimmed, value_set=pa.array(na_values, pa.string()))
    )
    return pc.filter(trimmed, pc.invert(pc.fill_null(is_missing, True)))


def _null_na_tokens(values: pa.Array, na_values: list[str]) -> pa.Array:
    """결측 표기를 결측으로."""
    is_na = pc.is_in(values, value_set=pa.array(na_values, pa.string()))
    return pc.if_else(pc.fill_null(is_na, False), pa.scalar(None, values.type), values)


def _finite_numbers(values: pa.Array) -> np.ndarray:
    # 감지용이라 큰 정수(epoch 나노초)의 float64 반올림은 상관없다
    numbers = pc.cast(values.drop_null(), pa.float64(), safe=False).to_numpy(zero_copy_only=False)
    return numbers[np.isfinite(numbers)]


def _as_text(values: pa.Array) -> pa.Array:
    """숫자(정수 값)는 정수 문자열로, 그 밖은 문자열로 (strptime 입력)."""
    if _is_numeric(values.type):
        if pa.types.is_floating(values.type):
            values = pc.if_else(
                pc.equal(values, pc.floor(values)), values, pa.scalar(None, values.type)
            )
            values = pc.cast(values, pa.int64(), safe=False)
        return values.cast(pa.string())
    return values.cast(pa.string())


def _number_text(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


def _is_numeric(arrow_type: pa.DataType) -> bool:
    return pa.types.is_integer(arrow_type) or pa.types.is_floating(arrow_type)


def _is_string(arrow_type: pa.DataType) -> bool:
    return pa.types.is_string(arrow_type) or pa.types.is_large_string(arrow_type)


def _describe_pattern(key: str, example: str) -> str:
    """기록용 형식 이름 (예: YYYY.MM.DD HH:MM:SS)."""
    match = re.match(TIME_PATTERNS[key], example.strip())
    groups = match.groupdict() if match else {}
    sep = groups.get("sep") or "-"
    date = {
        "compact": "YYYYMMDD",
        "ymd": f"YYYY{sep}MM{sep}DD",
        "ymd_korean_clock": f"YYYY{sep}MM{sep}DD",
        "korean": "YYYY년 M월 D일",
        "korean_korean_clock": "YYYY년 M월 D일",
        "dmy": f"DD{sep}MM{sep}YYYY",
        "mdy": f"MM{sep}DD{sep}YYYY",
    }[key]
    if not groups.get("H"):
        return date
    if key.endswith("korean_clock"):
        clock = "H시 M분 S초" if groups.get("S") else "H시 M분"
    elif key == "compact":
        clock = "HHMMSS" if groups.get("S") else "HHMM"
    else:
        clock = "HH:MM:SS" if groups.get("S") else "HH:MM"
    if groups.get("f"):
        clock += ".f"
    if groups.get("ap1") or groups.get("ap2"):
        clock = "오전/오후 " + clock
    return f"{date} {clock}"
