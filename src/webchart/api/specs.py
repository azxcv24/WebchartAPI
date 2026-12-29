"""API 경계에서 차트 명세를 데이터셋에 맞춘다 (차트·세션 라우터가 같이 쓴다)."""

import json
from urllib.parse import quote

from webchart.api.auth import Principal, ensure_dataset_visible
from webchart.application.spec_resolution import ResolvedSpec, resolve_spec
from webchart.core.errors import WebchartError, webchart_error_to_http
from webchart.models.chart import ChartSpec
from webchart.models.dataset import DatasetStatus
from webchart.services.data.access import get_dataset_meta

# 메모 헤더 길이 상한 (프록시 헤더 한도보다 충분히 작게)
NOTES_HEADER_MAX = 2048


def resolve_visible_spec(spec: ChartSpec, principal: Principal) -> ResolvedSpec:
    """볼 수 있는 데이터셋인지 확인하고, 느슨하게 적은 명세를 그 데이터셋에 맞춘다.

    아직 준비되지 않았거나 스키마를 모르는 데이터셋은 맞추지 않고 그대로 넘긴다
    (렌더가 원래 오류를 낸다).
    """
    try:
        ensure_dataset_visible(spec.dataset_id, principal)
        meta = get_dataset_meta(spec.dataset_id)
        if meta.status is not DatasetStatus.READY or not meta.columns:
            return ResolvedSpec(spec, list(spec.input_notes))
        return resolve_spec(spec, meta)
    except WebchartError as error:
        raise webchart_error_to_http(error) from error


def notes_header(notes: list[str]) -> dict[str, str]:
    """입력을 고친 메모를 헤더로 알린다. JSON 배열을 퍼센트 인코딩한다 (헤더는 ASCII만)."""
    if not notes:
        return {}
    encoded = quote(json.dumps(notes, ensure_ascii=False), safe="")
    while len(encoded) > NOTES_HEADER_MAX and len(notes) > 1:
        notes = notes[:-1]
        encoded = quote(json.dumps([*notes, "..."], ensure_ascii=False), safe="")
    return {"X-Webchart-Notes": encoded[:NOTES_HEADER_MAX]}
