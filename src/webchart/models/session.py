from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from webchart.models.chart import ChartSpec


def _utcnow() -> datetime:
    return datetime.now(UTC)


class ViewportWindow(BaseModel):
    """클라이언트 화면 상태. x_range는 정규 좌표(시간축은 epoch 나노초)다.

    y_range는 서버가 프레임마다 확정한 값을 저장한다. 호버의 픽셀 → 데이터 변환이 실제
    타일과 같은 y 스케일을 쓰게 하기 위해서다.
    """

    x_range: tuple[float, float]
    y_range: tuple[float, float] | None = None
    zoom: int = Field(default=0, ge=0, le=24)
    dpr: Literal[1, 2, 4] = 1
    pixel_width: int = Field(default=1200, ge=64, le=8192)
    pixel_height: int = Field(default=600, ge=64, le=8192)


class SessionCreate(BaseModel):
    dataset_id: str
    chart_config: ChartSpec
    viewport: ViewportWindow

    @model_validator(mode="before")
    @classmethod
    def _fill_dataset_id(cls, data: Any) -> Any:
        """dataset_id를 한쪽에만 적었으면 다른 쪽에 채운다 (명세에 또 적지 않아도 된다)."""
        if not isinstance(data, dict):
            return data
        data = dict(data)
        config = data.get("chart_config")
        if isinstance(config, dict):
            config = dict(config)
            if "dataset_id" not in config and "dataset" not in config and "dataset_id" in data:
                config["dataset_id"] = data["dataset_id"]
            data["chart_config"] = config
            data.setdefault("dataset_id", config.get("dataset_id") or config.get("dataset"))
        return data


class SessionState(BaseModel):
    session_id: str
    dataset_id: str
    chart_config: ChartSpec
    viewport: ViewportWindow
    owner_key_hash: str | None = None  # 세션을 만든 API 키의 sha256. 인증이 꺼져 있으면 None
    # 임베드 토큰으로 만든 세션이면 그 토큰 ID. 그 토큰으로만 열 수 있다 (보기 전용)
    owner_embed_token: str | None = None
    created_at: datetime = Field(default_factory=_utcnow)
    last_active: datetime = Field(default_factory=_utcnow)


class SessionResponse(BaseModel):
    session_id: str
    dataset_id: str
    websocket_url: str
    viewport: ViewportWindow
    created_at: datetime
    notes: list[str] = Field(default_factory=list)  # 명세를 데이터셋에 맞추며 고친 내용
