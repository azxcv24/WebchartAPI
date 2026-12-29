"""느슨하게 적은 차트 명세를 데이터셋에 맞춰 고친다 ("대충 넣어도 얼추 맞춘다").

형식(종류 별칭, `x`/`y` 줄임 표기, 크기 범위)은 ChartSpec 검증기(models/chart_input.py)가 먼저
고친다. 여기서는 데이터셋 스키마를 보고 고친다.

- 컬럼 이름: 정확히 같은 이름 → 대소문자만 다른 이름 → 공백·밑줄·기호를 뺀 이름 → 앞부분이 같은
  컬럼이 하나뿐("temp") → 오타(가장 가까운 이름 하나가 두드러질 때). 어느 쪽도 아니면 비슷한 컬럼을
  알려 주는 422다.
- x축: 비어 있으면 정렬 컬럼 → 첫 시간 컬럼 → 첫 수치 컬럼.
- y: 레이어가 없으면 수치 컬럼을 그린다. 시가·고가·저가·종가 컬럼이 모두 있으면 캔들(+ 거래량 막대).
- x범위: 날짜 문자열("2026-01-15")을 받는다. 시간 축에 epoch 초·밀리초를 주면 데이터 범위를 보고
  단위를 맞춘다 (정규 좌표는 epoch 나노초다).

고친 것은 사람이 읽는 메모(notes)로 돌려준다. 응답에 실어 사용자가 무엇이 바뀌었는지 안다.
"""

import difflib
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import pandas as pd

from webchart.core.errors import InvalidChartSpecError
from webchart.models.chart import (
    DENSITY_LAYER_KINDS,
    MULTI_COLUMN_LAYER_KINDS,
    OHLC_LAYER_KINDS,
    BarAggregate,
    ChartSpec,
    LayerKind,
    LayerSpec,
    LayerStyle,
    OhlcColumns,
)
from webchart.models.chart_input import normalized_token
from webchart.models.dataset import ColumnInfo, ColumnKind, DatasetMeta

# 레이어를 주지 않았을 때 자동으로 그리는 수치 컬럼 수 상한 (넘으면 알아보기 어렵다)
MAX_AUTO_SERIES = 4
# 오타로 보고 맞출 최소 유사도 (difflib 비율). 낮추면 엉뚱한 컬럼으로 맞출 수 있다
TYPO_CUTOFF = 0.75
# 자동으로 그리지 않는 컬럼 (행 번호·ID처럼 값의 크기에 뜻이 없는 것)
_ID_LIKE = {"id", "index", "idx", "no", "seq", "rowid", "번호", "순번", "unnamed0"}
# 시가·고가·저가·종가·거래량으로 볼 이름 (normalized_token 기준)
_OHLC_NAMES = {
    "open": {"open", "o", "시가", "opening", "openprice"},
    "high": {"high", "h", "고가", "highprice"},
    "low": {"low", "l", "저가", "lowprice"},
    "close": {"close", "c", "종가", "closing", "closeprice", "adjclose"},
}
_VOLUME_NAMES = {"volume", "vol", "v", "거래량", "qty", "quantity"}
_LOW_NAMES = {"low", "min", "lower", "lo", "minimum", "최소", "최저", "하한", "저가"}
_HIGH_NAMES = {"high", "max", "upper", "hi", "maximum", "최대", "최고", "상한", "고가"}
# 시간 축 x범위 숫자의 단위 후보 (나노초로 바꾸는 배수)
_EPOCH_UNITS = (("초", 1e9), ("밀리초", 1e6), ("마이크로초", 1e3))


@dataclass(frozen=True, slots=True)
class ResolvedSpec:
    spec: ChartSpec
    notes: list[str]


class ColumnMatcher:
    """사용자가 적은 컬럼 이름을 실제 컬럼으로 맞춘다."""

    def __init__(self, columns: Iterable[ColumnInfo]):
        self.columns = {column.name: column for column in columns}
        self._casefold: dict[str, list[str]] = {}
        self._normalized: dict[str, list[str]] = {}
        for name in self.columns:
            self._casefold.setdefault(name.casefold(), []).append(name)
            self._normalized.setdefault(normalized_token(name), []).append(name)

    def match(self, wanted: str, notes: list[str], role: str = "컬럼") -> str:
        if wanted in self.columns:
            return wanted
        for index, key in (
            (self._casefold, wanted.casefold()),
            (self._normalized, normalized_token(wanted)),
        ):
            candidates = index.get(key, [])
            if len(candidates) == 1:
                notes.append(f"{role} `{wanted}` → `{candidates[0]}`")
                return candidates[0]
        key = normalized_token(wanted)
        prefixed = [n for n in self._normalized if len(key) >= 3 and n.startswith(key)]
        if len(prefixed) == 1 and len(self._normalized[prefixed[0]]) == 1:
            name = self._normalized[prefixed[0]][0]
            notes.append(f"{role} `{wanted}` → `{name}` (이름 앞부분이 같은 컬럼)")
            return name
        close = difflib.get_close_matches(key, list(self._normalized), n=2, cutoff=TYPO_CUTOFF)
        if close and len(self._normalized[close[0]]) == 1 and _clearly_best(key, close):
            name = self._normalized[close[0]][0]
            notes.append(f"{role} `{wanted}` → `{name}` (없는 이름이라 가장 비슷한 컬럼으로)")
            return name
        raise InvalidChartSpecError(self._unknown_message(wanted, role))

    def _unknown_message(self, wanted: str, role: str) -> str:
        suggestions = difflib.get_close_matches(
            normalized_token(wanted), list(self._normalized), n=3, cutoff=0.4
        )
        names = [self._normalized[s][0] for s in suggestions]
        hint = f" 비슷한 컬럼: {', '.join(names)}." if names else ""
        available = ", ".join(list(self.columns)[:30])
        return f"{role} `{wanted}`가 데이터셋에 없다.{hint} 있는 컬럼: {available}"


def _clearly_best(key: str, close: list[str]) -> bool:
    """오타 후보가 하나만 두드러지게 가까운지 (비슷한 후보가 둘이면 고르지 않는다)."""
    if len(close) == 1:
        return True
    first, second = (difflib.SequenceMatcher(None, key, c).ratio() for c in close[:2])
    return first - second >= 0.1


def resolve_spec(spec: ChartSpec, meta: DatasetMeta) -> ResolvedSpec:
    """명세를 데이터셋에 맞춰 고친다. 고친 명세(느슨한 입력 필드는 비움)와 메모를 돌려준다."""
    notes = list(spec.input_notes)
    matcher = ColumnMatcher(meta.columns)
    x_column = _resolve_x(spec, meta, matcher, notes)
    x_info = matcher.columns[x_column]
    layers = _resolve_layers(spec, x_column, matcher, notes)
    x_range = _resolve_x_range(spec, x_info, meta, notes)
    x_axis = spec.x_axis.model_copy(update={"column": x_column, "range": x_range})
    resolved = spec.model_copy(
        update={
            "x_axis": x_axis,
            "layers": layers,
            "auto_kind": None,
            "x_range_text": None,
            "input_notes": [],
        }
    )
    return ResolvedSpec(resolved, notes)


def _resolve_x(spec: ChartSpec, meta: DatasetMeta, matcher: ColumnMatcher, notes: list[str]) -> str:
    wanted = spec.x_axis.column
    if wanted:
        name = matcher.match(wanted, notes, role="x 컬럼")
        if matcher.columns[name].kind is ColumnKind.OTHER:
            usable = [c.name for c in meta.columns if c.kind is not ColumnKind.OTHER]
            raise InvalidChartSpecError(
                f"x 컬럼 `{name}`은 수치나 시간이 아니라 x축으로 쓸 수 없다. "
                f"쓸 수 있는 컬럼: {', '.join(usable) or '없음'}"
            )
        return name
    candidates = [meta.sort_column] if meta.sort_column else []
    candidates += [c.name for c in meta.columns if c.kind is ColumnKind.TIME]
    candidates += [c.name for c in meta.columns if c.kind is ColumnKind.NUMERIC]
    for name in candidates:
        if name in matcher.columns and matcher.columns[name].kind is not ColumnKind.OTHER:
            notes.append(f"x축을 정하지 않아 `{name}`을 x축으로 썼다")
            return name
    raise InvalidChartSpecError("x축으로 쓸 수 있는 수치·시간 컬럼이 없다")


def _resolve_layers(
    spec: ChartSpec, x_column: str, matcher: ColumnMatcher, notes: list[str]
) -> list[LayerSpec]:
    if not spec.layers:
        return _auto_layers(spec, x_column, matcher, notes)
    resolved = []
    for layer in spec.layers:
        layer = _match_layer_columns(layer, matcher, notes)
        unusable = [c for c in layer.data_columns if matcher.columns[c].kind is ColumnKind.OTHER]
        if unusable:
            numeric = ", ".join(_numeric(matcher, x_column)) or "없음"
            raise InvalidChartSpecError(
                f"{layer.kind.value} 레이어의 값 컬럼은 수치여야 한다: {', '.join(unusable)}. "
                f"수치 컬럼: {numeric}"
            )
        resolved.append(layer)
    return resolved


def _match_layer_columns(layer: LayerSpec, matcher: ColumnMatcher, notes: list[str]) -> LayerSpec:
    """레이어가 가리키는 모든 컬럼 이름을 맞춘다."""
    update: dict[str, Any] = {}
    if layer.column is not None:
        update["column"] = matcher.match(layer.column, notes)
    if layer.columns is not None:
        update["columns"] = [matcher.match(column, notes) for column in layer.columns]
    if layer.ohlc is not None:
        update["ohlc"] = OhlcColumns(
            open=matcher.match(layer.ohlc.open, notes),
            high=matcher.match(layer.ohlc.high, notes),
            low=matcher.match(layer.ohlc.low, notes),
            close=matcher.match(layer.ohlc.close, notes),
        )
    return layer.model_copy(update=update) if update else layer


def _auto_layers(
    spec: ChartSpec, x_column: str, matcher: ColumnMatcher, notes: list[str]
) -> list[LayerSpec]:
    numeric = [c for c in _numeric(matcher, x_column) if normalized_token(c) not in _ID_LIKE]
    if not numeric:
        raise InvalidChartSpecError("그릴 수치 컬럼이 없다 (y로 쓸 수 있는 컬럼이 없다)")
    kind = spec.auto_kind
    if kind is None and "chart_type" in spec.model_fields_set:
        kind = LayerKind(spec.chart_type.value)
    ohlc = _find_ohlc(numeric)
    if ohlc is not None and kind in (None, *OHLC_LAYER_KINDS):
        return _price_layers(kind or LayerKind.CANDLESTICK, ohlc, numeric, notes)
    kind = kind or LayerKind.LINE
    if kind is LayerKind.RANGE:
        return [_range_layer(numeric, notes)]
    limit = 1 if kind in DENSITY_LAYER_KINDS else MAX_AUTO_SERIES
    chosen = numeric[:limit]
    rest = f" (나머지 {len(numeric) - len(chosen)}개는 뺐다)" if len(numeric) > len(chosen) else ""
    notes.append(f"y를 정하지 않아 {', '.join(chosen)}을 {kind.value}로 그렸다{rest}")
    if kind in MULTI_COLUMN_LAYER_KINDS:
        return [LayerSpec(kind=kind, columns=chosen)]
    return [LayerSpec(kind=kind, column=column) for column in chosen]


def _range_layer(numeric: list[str], notes: list[str]) -> LayerSpec:
    """range: 아래·위로 보이는 이름(low/high, min/max, 하한/상한)을 고르고, 없으면 앞의 두 컬럼."""
    low = next((c for c in numeric if normalized_token(c) in _LOW_NAMES), None)
    high = next((c for c in numeric if normalized_token(c) in _HIGH_NAMES), None)
    if low is None or high is None:
        if len(numeric) < 2:
            raise InvalidChartSpecError("range는 수치 컬럼이 두 개 필요하다 (아래, 위)")
        low, high = numeric[:2]
    notes.append(f"y를 정하지 않아 {low} ~ {high} 사이를 range로 칠했다")
    return LayerSpec(kind=LayerKind.RANGE, columns=[low, high])


def _price_layers(
    kind: LayerKind, ohlc: OhlcColumns, numeric: list[str], notes: list[str]
) -> list[LayerSpec]:
    """시가·고가·저가·종가 → 가격 레이어. 거래량 컬럼이 있으면 오른쪽 축 막대(합계)를 더한다."""
    layers = [LayerSpec(kind=kind, ohlc=ohlc)]
    message = (
        f"y를 정하지 않아 {ohlc.open}·{ohlc.high}·{ohlc.low}·{ohlc.close}로 {kind.value}을 그렸다"
    )
    volume = next((c for c in numeric if normalized_token(c) in _VOLUME_NAMES), None)
    if volume is not None:
        layers.append(
            LayerSpec(
                kind=LayerKind.BAR,
                column=volume,
                axis="y2",
                agg=BarAggregate.SUM,
                style=LayerStyle(label=volume, opacity=0.5),
            )
        )
        message += f" ({volume}는 오른쪽 축 막대, 합계)"
    notes.append(message)
    return layers


def _numeric(matcher: ColumnMatcher, x_column: str) -> list[str]:
    return [
        name
        for name, column in matcher.columns.items()
        if column.kind is ColumnKind.NUMERIC and name != x_column
    ]


def _find_ohlc(columns: list[str]) -> OhlcColumns | None:
    found: dict[str, str] = {}
    for role, names in _OHLC_NAMES.items():
        match = next((c for c in columns if normalized_token(c) in names), None)
        if match is None:
            return None
        found[role] = match
    return OhlcColumns(**found)


# --- x범위 --------------------------------------------------------------------------


def _resolve_x_range(
    spec: ChartSpec, column: ColumnInfo, meta: DatasetMeta, notes: list[str]
) -> tuple[float, float] | None:
    raw = spec.x_range_text if spec.x_range_text is not None else spec.x_axis.range
    if raw is None:
        return None
    return fit_x_range(raw, column, meta, spec.x_axis.timezone, notes)


def fit_x_range(
    raw: Any, column: ColumnInfo, meta: DatasetMeta, timezone: str | None, notes: list[str]
) -> tuple[float, float]:
    """사용자가 준 x범위 → 정규 좌표. 숫자, 숫자 문자열, 날짜 문자열을 받는다.

    시간 축에 준 숫자는 데이터 범위를 보고 epoch 단위(나노·마이크로·밀리·초)를 고른다.
    """
    values = _split_range(raw)
    numbers = [_as_float(value) for value in values]
    if numbers[0] is not None and numbers[1] is not None:
        x_range = (numbers[0], numbers[1])
        if x_range[1] <= x_range[0]:
            raise InvalidChartSpecError(f"x범위의 끝이 시작보다 앞이다: {values[0]} ~ {values[1]}")
        if column.kind is not ColumnKind.TIME:
            return x_range
        return _fit_epoch_unit(x_range, _domain(column, meta), notes)
    if column.kind is not ColumnKind.TIME:
        raise InvalidChartSpecError(
            f"x 컬럼 `{column.name}`은 시간이 아니라 날짜 범위를 쓸 수 없다: {values}"
        )
    return parse_time_range(values, column, timezone, notes)


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    try:
        return float(str(value).replace("_", ""))
    except ValueError:
        return None


def _domain(column: ColumnInfo, meta: DatasetMeta) -> tuple[float, float] | None:
    if column.name in meta.x_domains:
        return meta.x_domains[column.name]
    if column.min_numeric is None or column.max_numeric is None:
        return None
    return column.min_numeric, column.max_numeric


def _fit_epoch_unit(
    x_range: tuple[float, float], domain: tuple[float, float] | None, notes: list[str]
) -> tuple[float, float]:
    """나노초로는 데이터와 겹치지 않고 초·밀리초·마이크로초로는 겹치면 그 단위로 본다."""
    if domain is None or _overlaps(x_range, domain):
        return x_range
    for unit, scale in _EPOCH_UNITS:
        scaled = (x_range[0] * scale, x_range[1] * scale)
        if _overlaps(scaled, domain):
            notes.append(f"x범위 {x_range[0]:g}~{x_range[1]:g}를 epoch {unit}로 읽었다")
            return scaled
    return x_range


def _overlaps(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


def parse_time_range(
    raw: Any, column: ColumnInfo, timezone: str | None, notes: list[str]
) -> tuple[float, float]:
    """날짜 문자열 범위 → 정규 좌표(epoch 나노초).

    오프셋 없는 문자열은 x축 표시 시간대(timezone) → 컬럼 시간대로 읽는다. naive 컬럼은 벽시계
    값 그대로다 (정규 좌표 규칙, services/data/x_domain.py).
    """
    values = _split_range(raw)
    start, end = (_to_epoch_ns(value, column, timezone) for value in values)
    if end <= start:
        raise InvalidChartSpecError(f"x범위의 끝이 시작보다 앞이다: {values[0]} ~ {values[1]}")
    zone = _input_zone(column, timezone)
    where = f" ({zone} 기준)" if zone else ""
    notes.append(f"x범위 {values[0]} ~ {values[1]}{where}")
    return start, end


def _split_range(raw: Any) -> list[Any]:
    if isinstance(raw, str):
        for separator in ("~", ".."):
            if separator in raw:
                raw = [part.strip() for part in raw.split(separator)]
                break
    if not isinstance(raw, list | tuple) or len(raw) != 2:
        raise InvalidChartSpecError(f"x범위는 [시작, 끝] 두 값이어야 한다: {raw}")
    return list(raw)


def _input_zone(column: ColumnInfo, timezone: str | None) -> str | None:
    """오프셋 없는 문자열을 읽을 시간대. naive 컬럼이면 None (벽시계 그대로)."""
    if column.timezone is None:
        return None
    return timezone or column.timezone


def _to_epoch_ns(value: Any, column: ColumnInfo, timezone: str | None) -> float:
    try:
        stamp = pd.Timestamp(value)
    except (ValueError, TypeError) as error:
        raise InvalidChartSpecError(f"x범위 값 `{value}`를 시각으로 읽을 수 없다") from error
    if pd.isna(stamp):
        raise InvalidChartSpecError(f"x범위 값 `{value}`를 시각으로 읽을 수 없다")
    zone = _input_zone(column, timezone)
    if stamp.tzinfo is None and zone is not None:
        stamp = stamp.tz_localize(zone)
    elif stamp.tzinfo is not None and column.timezone is None:
        stamp = stamp.tz_convert(timezone or "UTC").tz_localize(None)
    return float(stamp.as_unit("ns").value)
