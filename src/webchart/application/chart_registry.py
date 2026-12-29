"""차트 등록: spec을 저장하고 내용 해시를 ID로 쓴다 (계획 문서 4.2).

같은 spec은 항상 같은 chart_id다. 그래서 임베드 URL·XYZ 타일 URL이 안정적이고,
CDN·브라우저 캐시를 그대로 쓸 수 있다.
"""

import hashlib
import json
from pathlib import Path

from webchart.config import settings
from webchart.core.errors import WebchartError
from webchart.models.chart import ChartSpec

CHART_ID_LENGTH = 20


class ChartNotFoundError(WebchartError):
    def __init__(self, chart_id: str):
        super().__init__(f"Chart not found: {chart_id}", "CHART_NOT_FOUND")


def chart_id_of(spec: ChartSpec) -> str:
    # 기본값인 필드는 빼고 해시한다: 명세에 필드가 늘어도 같은 차트는 같은 ID다
    canonical = json.dumps(spec.model_dump(mode="json", exclude_defaults=True), sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()[:CHART_ID_LENGTH]


def register_chart(spec: ChartSpec) -> str:
    chart_id = chart_id_of(spec)
    path = _chart_path(chart_id)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        staging = path.with_suffix(".tmp")
        staging.write_text(spec.model_dump_json(indent=2))
        staging.replace(path)
    return chart_id


def load_chart(chart_id: str) -> ChartSpec:
    if not chart_id.isalnum() or len(chart_id) != CHART_ID_LENGTH:
        raise ChartNotFoundError(chart_id)  # 경로 조작 방지: 16진 ID만 받는다
    path = _chart_path(chart_id)
    if not path.exists():
        raise ChartNotFoundError(chart_id)
    return ChartSpec.model_validate_json(path.read_text())


def _chart_path(chart_id: str) -> Path:
    return settings.data_dir / "charts" / f"{chart_id}.json"
