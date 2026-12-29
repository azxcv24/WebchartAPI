"""느슨하게 적은 차트 명세를 ChartSpec 형식으로 고친다 (형식만, 데이터셋은 보지 않는다).

받는 줄임 표기
- 종류: `kind`/`type`/`chart`/`chart_type`에 별칭("막대", "candle", "Line Chart", "누적 막대" ...)
- x: `x: "ts"`, `x_axis: "ts"`. 빼면 자동 (application/spec_resolution.py가 고른다)
- y: `y: "price"`, `y: ["a", "b"]`, `y: "a, b"`, `y2: "volume"`.
  캔들에 컬럼 4개면 시가·고가·저가·종가
- x범위: `x_range: ["2026-01-01", "2026-02-01"]` (날짜 문자열은 x_range_text로 넘겨 나중에 바꾼다)
- 크기: `size: "800x400"`, `width: "800px"`. 범위(64~8192) 밖은 잘라 맞춘다
- 레이어: 문자열 하나(`"price"`)나 `{"y": "price", "type": "막대", "color": "red"}`
- 필드 이름 오타(`titel`)는 가장 가까운 필드로 맞추고, 모르는 필드는 무시한다

고친 내용은 사람이 읽는 메모로 `input_notes`에 남긴다. 순환 참조를 피하려고 ChartSpec을 가져오지
않는다: 유효한 종류·필드 이름은 호출하는 쪽(models/chart.py)이 넘긴다.
"""

import difflib
import re
import unicodedata
from collections.abc import Collection, Iterable
from typing import Any

MIN_SIZE_PX = 64
MAX_SIZE_PX = 8192

# 별칭(정규화한 이름) → 후보 종류. 앞에서부터 실제로 있는 종류를 고른다
_KIND_ALIASES: dict[str, tuple[str, ...]] = {}


def _alias(names: Iterable[str], *kinds: str) -> None:
    for name in names:
        _KIND_ALIASES[normalized_token(name)] = kinds


def normalized_token(value: str) -> str:
    """비교용 이름: NFKC, 소문자, 공백·밑줄·하이픈·점·괄호 제거. "Line Chart" → "linechart"."""
    folded = unicodedata.normalize("NFKC", value).casefold()
    return re.sub(r"[\s_\-./()\[\]{}:]+", "", folded)


_alias(
    [
        "line",
        "lines",
        "line chart",
        "timeseries",
        "time series",
        "plot",
        "선",
        "라인",
        "꺾은선",
        "꺽은선",
        "선그래프",
        "선 차트",
        "라인차트",
        "꺾은선그래프",
        "시계열",
    ],
    "line",
)
_alias(["area", "area chart", "filled", "fill", "영역", "면적", "영역차트", "면적그래프"], "area")
_alias(["band", "min max", "envelope", "띠", "밴드", "최소최대"], "band")
_alias(
    [
        "bar",
        "bars",
        "bar chart",
        "column",
        "columns",
        "column chart",
        "막대",
        "바",
        "막대그래프",
        "막대차트",
        "바차트",
        "세로막대",
        "컬럼",
    ],
    "bar",
)
_alias(
    [
        "candlestick",
        "candlesticks",
        "candle",
        "candles",
        "kline",
        "캔들",
        "캔들스틱",
        "봉",
        "봉차트",
        "주가",
    ],
    "candlestick",
)
_alias(
    ["ohlc", "ohlc bar", "ohlc bars", "hloc", "미국식 봉", "오에이치엘씨"], "ohlc", "candlestick"
)
_alias(
    [
        "scatter",
        "scatter plot",
        "point",
        "points",
        "dot",
        "dots",
        "marker",
        "markers",
        "산점도",
        "점",
        "점그래프",
        "분산형",
    ],
    "scatter",
)
_alias(["heatmap", "heat map", "heat", "density", "히트맵", "밀도", "열지도"], "heatmap")
_alias(["step", "steps", "stairs", "staircase", "step line", "계단", "계단형", "스텝"], "step")
_alias(["stem", "stems", "lollipop", "impulse", "줄기", "롤리팝", "막대사탕"], "stem")
_alias(["range", "range area", "range band", "high low", "범위", "범위영역", "고저"], "range")
_alias(
    [
        "stacked bar",
        "stack bar",
        "stacked bars",
        "stacked column",
        "누적막대",
        "누적 막대",
        "쌓은막대",
        "누적바",
    ],
    "stacked_bar",
    "bar",
)
_alias(
    ["stacked area", "stack area", "stacked", "누적영역", "누적 영역", "누적면적", "쌓은영역"],
    "stacked_area",
    "area",
)

# 막대 집계 별칭
_AGG_ALIASES = {
    "sum": "sum",
    "total": "sum",
    "합": "sum",
    "합계": "sum",
    "총합": "sum",
    "mean": "mean",
    "avg": "mean",
    "average": "mean",
    "평균": "mean",
    "count": "count",
    "n": "count",
    "개수": "count",
    "건수": "count",
    "min": "min",
    "minimum": "min",
    "최소": "min",
    "최솟값": "min",
    "max": "max",
    "maximum": "max",
    "최대": "max",
    "최댓값": "max",
}
# y축 별칭
_AXIS_ALIASES = {
    "y": "y",
    "y1": "y",
    "left": "y",
    "primary": "y",
    "1": "y",
    "왼쪽": "y",
    "주축": "y",
    "y2": "y2",
    "right": "y2",
    "secondary": "y2",
    "2": "y2",
    "오른쪽": "y2",
    "보조축": "y2",
}
# 레이어 dict에서 값 컬럼을 뜻하는 다른 이름
_LAYER_COLUMN_KEYS = ("y", "value", "values", "y_column", "col", "field", "series", "columns")
# 레이어 dict에 바로 적은 스타일 필드 (style 안으로 옮긴다)
_STYLE_KEYS = ("color", "label", "line_width", "opacity", "marker_size", "colormap", "name")
# 차트 dict에서 y 컬럼을 뜻하는 다른 이름 (layers·y_columns가 없을 때만)
_CHART_Y_KEYS = ("y", "y_column", "columns", "values", "value", "series_columns")
_CHART_KIND_KEYS = ("kind", "type", "chart", "chart_kind", "chart_type")
_OHLC_ORDER = ("open", "high", "low", "close")
_OHLC_KINDS = frozenset({"candlestick", "ohlc"})
# 컬럼 여러 개를 한 레이어의 `columns`로 받는 종류 (models/chart.py MULTI_COLUMN_LAYER_KINDS)
_MULTI_COLUMN_KINDS = frozenset({"range", "stacked_bar", "stacked_area"})


def resolve_kind(value: Any, valid: Collection[str]) -> Any:
    """종류 별칭 → 실제 종류 값. 모르는 이름은 비슷한 이름을 알려 주는 ValueError."""
    if not isinstance(value, str):
        return value
    if value in valid:
        return value
    token = normalized_token(value)
    for kind in valid:
        if normalized_token(kind) == token:
            return kind
    for kind in _KIND_ALIASES.get(token, ()):
        if kind in valid:
            return kind
    known = sorted({*valid, *(a for a, ks in _KIND_ALIASES.items() if any(k in valid for k in ks))})
    close = difflib.get_close_matches(token, known, n=3, cutoff=0.7)
    for name in close:
        resolved = resolve_kind(name, valid) if name not in valid else name
        if isinstance(resolved, str) and resolved in valid:
            return resolved
    raise ValueError(f"알 수 없는 차트 종류 `{value}`. 쓸 수 있는 종류: {', '.join(sorted(valid))}")


def resolve_agg(value: Any) -> Any:
    if isinstance(value, str):
        return _AGG_ALIASES.get(normalized_token(value), value)
    return value


def resolve_axis(value: Any) -> Any:
    if isinstance(value, str | int):
        return _AXIS_ALIASES.get(normalized_token(str(value)), value)
    return value


def split_columns(value: Any) -> list[str]:
    """ "a, b" / ["a", "b"] / "a" → 컬럼 이름 목록."""
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, list | tuple):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value)]


def lenient_layer(data: Any, default_kind: str = "line") -> Any:
    """레이어 하나의 줄임 표기를 고친다 (문자열, y/type 별칭, style 필드를 바로 적은 것)."""
    if isinstance(data, str):
        return {"kind": default_kind, "column": data}
    if not isinstance(data, dict):
        return data
    layer = dict(data)
    if "kind" not in layer:
        for key in ("type", "chart", "chart_type"):
            if key in layer:
                layer["kind"] = layer.pop(key)
                break
        else:
            layer["kind"] = default_kind
    if "column" not in layer and "ohlc" not in layer:
        for key in _LAYER_COLUMN_KEYS:
            if key in layer:
                columns = split_columns(layer.pop(key))
                _put_columns(layer, columns)
                break
    elif isinstance(layer.get("column"), list):
        _put_columns(layer, split_columns(layer.pop("column")))
    if "y_axis" in layer and "axis" not in layer:
        layer["axis"] = layer.pop("y_axis")
    moved = {key: layer.pop(key) for key in _STYLE_KEYS if key in layer}
    if moved:
        style = dict(layer.get("style") or {})
        if "name" in moved:
            moved.setdefault("label", moved.pop("name"))
        for key, value in moved.items():
            style.setdefault(key, value)
        layer["style"] = style
    return layer


def _put_columns(layer: dict[str, Any], columns: list[str]) -> None:
    """레이어 하나에 컬럼 목록을 넣는다.

    캔들·OHLC에 4개면 시가·고가·저가·종가, 여러 컬럼 종류(range, 누적)면 `columns`,
    그 밖은 `column`.
    """
    kind = layer.get("kind")
    if len(columns) == 4 and _in_family(kind, _OHLC_KINDS):
        layer["ohlc"] = dict(zip(_OHLC_ORDER, columns, strict=True))
    elif _in_family(kind, _MULTI_COLUMN_KINDS) or len(columns) > 1:
        layer["columns"] = columns  # 여러 컬럼을 받지 않는 종류면 검증 오류로 알린다
    else:
        layer["column"] = columns[0]


def _in_family(kind: Any, family: frozenset[str]) -> bool:
    """종류(별칭 포함)가 family 중 하나인지. 별칭의 첫 후보로 판단한다."""
    if hasattr(kind, "value"):
        kind = kind.value
    if not isinstance(kind, str):
        return False
    token = normalized_token(kind)
    if token in {normalized_token(k) for k in family}:
        return True
    candidates = _KIND_ALIASES.get(token, ())
    return bool(candidates) and candidates[0] in family


def lenient_chart(
    data: Any, *, kinds: Collection[str], v1_kinds: Collection[str], fields: Collection[str]
) -> Any:
    """차트 명세 dict의 줄임 표기를 고친다. 메모는 `input_notes`에 담는다."""
    if not isinstance(data, dict):
        return data
    spec = dict(data)
    notes: list[str] = list(spec.pop("input_notes", None) or [])
    _fix_field_typos(spec, fields, notes)

    kind = _pop_kind(spec, kinds, v1_kinds)
    if kind is not None and kind not in v1_kinds:
        spec["auto_kind"] = kind  # chart_type(v1)에 없는 종류만 따로 넘긴다
    default_kind = kind or "line"

    _fix_x(spec, notes)
    _fix_size(spec, notes)
    if isinstance(spec.get("format"), str):
        spec["format"] = spec["format"].strip().lstrip(".").lower()

    layers = spec.get("layers")
    if isinstance(layers, str | dict):
        layers = [layers]
    if isinstance(layers, list) and layers:
        spec["layers"] = [lenient_layer(layer, default_kind) for layer in layers]
    elif not _has_v1_y(spec):
        built = _layers_from_shorthand(spec, default_kind)
        if built:
            spec["layers"] = built
    for key in ("y2", "y2_column"):
        spec.pop(key, None)
    if notes:
        spec["input_notes"] = notes
    return spec


def _fix_field_typos(spec: dict[str, Any], fields: Collection[str], notes: list[str]) -> None:
    """모르는 최상위 필드: 줄임 표기가 아니면 가장 가까운 필드로 맞추거나 무시한다."""
    shorthand = {
        *_CHART_KIND_KEYS,
        *_CHART_Y_KEYS,
        "x",
        "x_column",
        "x_range",
        "range",
        "y2",
        "y2_column",
        "size",
        "dataset",
    }
    if "dataset" in spec and "dataset_id" not in spec:
        spec["dataset_id"] = spec.pop("dataset")
    for key in [k for k in spec if k not in fields and k not in shorthand]:
        close = difflib.get_close_matches(
            key, [f for f in fields if f not in spec], n=1, cutoff=0.8
        )
        if close:
            spec[close[0]] = spec.pop(key)
            notes.append(f"필드 `{key}`를 `{close[0]}`로 읽었다")
        else:
            spec.pop(key)
            notes.append(f"모르는 필드 `{key}`는 무시했다")


def _pop_kind(
    spec: dict[str, Any], kinds: Collection[str], v1_kinds: Collection[str]
) -> str | None:
    """종류 줄임 표기(kind, type, chart)나 chart_type → 실제 종류. 둘 다 없으면 None.

    v1 종류면 chart_type에 넣는다. 그래야 저장했다 다시 읽은 명세(chart_type이 늘 들어 있다)와
    처음 명세가 같다.
    """
    raw = None
    for key in _CHART_KIND_KEYS:
        if key in spec and key != "chart_type":
            value = spec.pop(key)
            raw = raw if raw is not None else value
    if raw is None:
        raw = spec.get("chart_type")
    if raw is None:
        return None
    if hasattr(raw, "value"):  # 이미 Enum
        raw = raw.value
    kind = resolve_kind(raw, kinds)
    if kind in v1_kinds:
        spec["chart_type"] = kind
    else:
        spec.pop("chart_type", None)
    return str(kind)


def _fix_x(spec: dict[str, Any], notes: list[str]) -> None:
    x_axis = spec.get("x_axis")
    for key in ("x", "x_column"):
        if key in spec:
            value = spec.pop(key)
            if x_axis is None:
                x_axis = value
    if isinstance(x_axis, str):
        x_axis = {"column": x_axis}
    elif x_axis is None:
        x_axis = {"column": ""}
    elif isinstance(x_axis, dict):
        x_axis = dict(x_axis)
        x_axis.setdefault("column", "")
    for key in ("x_range", "range"):
        if key in spec:
            value = spec.pop(key)
            if isinstance(x_axis, dict) and x_axis.get("range") is None:
                x_axis["range"] = value
    if isinstance(x_axis, dict) and x_axis.get("range") is not None:
        numbers = _numbers(x_axis["range"])
        if numbers is None:
            spec["x_range_text"] = x_axis.pop("range")
        else:
            x_axis["range"] = numbers
    spec["x_axis"] = x_axis


def _numbers(value: Any) -> list[float] | None:
    """[a, b]가 모두 숫자(숫자 문자열 포함)면 float 둘, 아니면 None (날짜 문자열 등)."""
    if isinstance(value, str):
        value = [part.strip() for part in re.split(r"\s*(?:~|,|\.\.)\s*", value) if part.strip()]
    if not isinstance(value, list | tuple) or len(value) != 2:
        return None
    numbers = []
    for item in value:
        if isinstance(item, bool):
            return None
        if isinstance(item, int | float):
            numbers.append(float(item))
            continue
        try:
            numbers.append(float(str(item).replace("_", "")))
        except ValueError:
            return None
    return numbers


def _fix_size(spec: dict[str, Any], notes: list[str]) -> None:
    size = spec.pop("size", None)
    if isinstance(size, str):
        match = re.fullmatch(r"\s*(\d+)\s*[x×*,]\s*(\d+)\s*(?:px)?\s*", size.lower())
        if match:
            spec.setdefault("width", int(match.group(1)))
            spec.setdefault("height", int(match.group(2)))
    elif isinstance(size, list | tuple) and len(size) == 2:
        spec.setdefault("width", size[0])
        spec.setdefault("height", size[1])
    for key in ("width", "height"):
        value = spec.get(key)
        if isinstance(value, str):
            match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*(?:px)?\s*", value.lower())
            if not match:
                continue
            value = float(match.group(1))
        if isinstance(value, int | float) and not isinstance(value, bool):
            clamped = int(min(max(round(value), MIN_SIZE_PX), MAX_SIZE_PX))
            if clamped != value:
                notes.append(f"{key} {data_repr(value)}을 {clamped}px로 맞췄다 (64~8192)")
            spec[key] = clamped


def data_repr(value: Any) -> str:
    return f"{value:g}" if isinstance(value, float) else str(value)


def _has_v1_y(spec: dict[str, Any]) -> bool:
    return bool(spec.get("y_columns") or spec.get("series") or spec.get("y_axis"))


def _layers_from_shorthand(spec: dict[str, Any], kind: str) -> list[dict[str, Any]]:
    """`y`, `y2` 줄임 표기 → 레이어. 캔들에 컬럼 4개면 OHLC, range·누적이면 레이어 하나."""
    layers: list[dict[str, Any]] = []
    for axis, keys in (("y", _CHART_Y_KEYS), ("y2", ("y2", "y2_column"))):
        columns: list[str] = []
        for key in keys:
            if key in spec:
                columns = split_columns(spec.pop(key))
                break
        if not columns:
            continue
        if len(columns) == 4 and _in_family(kind, _OHLC_KINDS):
            layers.append(
                {"kind": kind, "ohlc": dict(zip(_OHLC_ORDER, columns, strict=True)), "axis": axis}
            )
        elif _in_family(kind, _MULTI_COLUMN_KINDS):
            layers.append({"kind": kind, "columns": columns, "axis": axis})
        else:
            layers.extend({"kind": kind, "column": column, "axis": axis} for column in columns)
    return layers
