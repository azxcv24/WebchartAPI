"""글자로 적힌 숫자(`"1,234.5"`, `1,5`, ` 12.5% `, `₩1,000`)를 감지해 float64로 바꾼다.

pyarrow는 천 단위 구분 기호·퍼센트·통화 기호가 붙은 숫자를 문자열로 읽는다. 문자열로 두면 차트의
y값으로 쓸 수 없으므로, 표본의 값이 **모두** 한 가지 숫자 표기로 읽히는 문자열 컬럼만 숫자로
바꾼다. 하나라도 안 읽히면 범주형 글자일 수 있어 건드리지 않는다.

표기 (NumberFormat)
- 소수점 "."이면 천 단위 구분은 ",", 소수점 ","이면 천 단위 구분은 "."이다.
  천 단위 구분은 세 자리 묶음이 맞을 때만 받는다 (`1,234`는 되고 `1,23`은 안 된다).
- `1,234`처럼 두 표기로 다 읽히면 문맥으로 정한다: `;` 구분 파일이나 decimal="," 옵션이면
  소수점 ","(1.234), 그 밖에는 천 단위 구분(1234). 이 경우 기록에 해석을 남긴다.
- 앞의 부호·통화 기호($ € £ ¥ ₩), 뒤의 `%`·`원`, 앞뒤 공백은 떼어 낸다. `12.5%`는 12.5다
  (화면에 보이던 숫자 그대로).
- `007`처럼 0으로 시작하는 정수가 있으면 코드(우편번호·ID)일 수 있어 바꾸지 않는다.

변환은 배치마다 pyarrow compute로 한다 (정규식 추출 → 기호 제거 → 캐스팅). 표본 밖에서
읽지 못한 값은 결측이 되고, 그 개수를 IngestReport에 남긴다.
"""

from dataclasses import dataclass

import pyarrow as pa
import pyarrow.compute as pc

_CURRENCY = "[$€£¥₩]"
_UNIT = "(?:%|원)"
# 소수점별 숫자 본문. 천 단위 구분은 선택이며 세 자리 묶음이어야 한다.
_BODY = {
    ".": r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d*)?(?:[eE][+-]?\d+)?|\.\d+(?:[eE][+-]?\d+)?",
    ",": r"(?:\d{1,3}(?:\.\d{3})+|\d+)(?:,\d*)?|,\d+",
}
_THOUSANDS = {".": ",", ",": "."}
# 0으로 시작하는 정수 (코드일 수 있다): 007, 0123
_LEADING_ZERO = r"^[+-]?0\d+$"


@dataclass(frozen=True, slots=True)
class NumberFormat:
    """문자열 숫자 표기. decimal은 소수점, 천 단위 구분은 그 반대 기호다."""

    decimal: str

    @property
    def thousands(self) -> str:
        return _THOUSANDS[self.decimal]

    @property
    def pattern(self) -> str:
        """부호(s1, s2)·통화·본문(num)·단위(unit)를 뽑는 정규식 (RE2·re 공통 문법)."""
        return (
            rf"^(?P<s1>[+-]?)\s*{_CURRENCY}?\s*(?P<s2>[+-]?)(?P<num>{_BODY[self.decimal]})"
            rf"\s*(?P<unit>{_UNIT}?)$"
        )

    def describe(self) -> str:
        """기록용 설명."""
        return f"천 단위 '{self.thousands}', 소수점 '{self.decimal}'"


def detect_number_format(
    values: pa.Array, decimal_order: tuple[str, ...], na_values: list[str]
) -> tuple[NumberFormat, bool] | None:
    """표본 문자열이 모두 한 숫자 표기로 읽히면 (표기, 다른 표기로도 읽히는가)를, 아니면 None.

    decimal_order는 먼저 시도할 소수점 순서다 (예: `;` 구분 파일이면 (",", ".")).
    """
    candidates = _meaningful(values, na_values)
    if len(candidates) == 0:
        return None
    if pc.any(pc.match_substring_regex(candidates, _LEADING_ZERO)).as_py():
        return None
    matching = [
        NumberFormat(decimal)
        for decimal in decimal_order
        if pc.all(pc.match_substring_regex(candidates, NumberFormat(decimal).pattern)).as_py()
    ]
    if not matching:
        return None
    # 두 표기로 다 읽혀도 '.'·','가 없으면(정수뿐) 값이 같아 모호하지 않다
    is_ambiguous = (
        len(matching) > 1 and pc.any(pc.match_substring_regex(candidates, r"[.,]")).as_py()
    )
    return matching[0], bool(is_ambiguous)


def parse_numbers(
    values: pa.Array, number_format: NumberFormat, na_values: list[str]
) -> tuple[pa.Array, int, str | None]:
    """문자열 배열 → float64. (결과, 읽지 못해 결측이 된 값 수, 그 예)."""
    if pa.types.is_null(values.type):
        return pa.nulls(len(values), pa.float64()), 0, None
    trimmed = pc.utf8_trim_whitespace(values.cast(pa.string()))
    parts = pc.extract_regex(trimmed, number_format.pattern)
    digits = pc.replace_substring(parts.field("num"), number_format.thousands, "")
    if number_format.decimal == ",":
        digits = pc.replace_substring(digits, ",", ".")
    # 추출 실패한 행은 struct가 null이지만 자식 배열에는 빈 문자열이 들어 있다
    digits = pc.if_else(parts.is_valid(), digits, pa.scalar(None, pa.string()))
    numbers = pc.cast(digits, pa.float64())
    is_negative = pc.or_(pc.equal(parts.field("s1"), "-"), pc.equal(parts.field("s2"), "-"))
    numbers = pc.if_else(pc.fill_null(is_negative, False), pc.negate(numbers), numbers)

    if numbers.null_count == values.null_count:
        return numbers, 0, None  # 결측이 늘지 않았다 (깨끗한 배치는 여기서 끝난다)
    is_missing = pc.or_(
        pc.is_null(trimmed), pc.is_in(trimmed, value_set=pa.array(na_values, pa.string()))
    )
    failed = pc.and_(pc.invert(parts.is_valid()), pc.invert(is_missing))
    failed_count = pc.sum(failed).as_py() or 0
    example = None
    if failed_count:
        example = pc.filter(trimmed, failed)[0].as_py()
    return numbers, int(failed_count), example


def _meaningful(values: pa.Array, na_values: list[str]) -> pa.Array:
    """결측·결측 표기를 뺀, 앞뒤 공백을 떼어 낸 값."""
    trimmed = pc.utf8_trim_whitespace(values.cast(pa.string()))
    is_missing = pc.or_(
        pc.is_null(trimmed), pc.is_in(trimmed, value_set=pa.array(na_values, pa.string()))
    )
    return pc.filter(trimmed, pc.invert(pc.fill_null(is_missing, True)))
