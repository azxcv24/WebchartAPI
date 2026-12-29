"""데이터셋 API: 업로드, 원격 연결, 목록, 스키마, 미리보기, 피라미드, 행 추가, 삭제.

업로드·원격 연결·피라미드 빌드는 202를 바로 돌려주고 백그라운드에서 처리한다.
진행 상태는 데이터셋 메타데이터의 status로 확인한다.

권한: 조회는 read, 바꾸는 일(업로드·연결·행 추가·피라미드·삭제)은 write 역할이 필요하다.
데이터셋은 만든 키의 테넌트가 소유하고, 다른 테넌트에게는 없는 것처럼 404다.
"""

import logging
import uuid
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, File, Query, Request, UploadFile
from pydantic import BaseModel, Field

from webchart.api.auth import (
    Principal,
    can_read,
    can_write,
    ensure_dataset_visible,
    visible_dataset,
)
from webchart.config import settings
from webchart.core.concurrency import run_in_thread
from webchart.core.errors import ForbiddenError, WebchartError, webchart_error_to_http
from webchart.models.auth import TENANT_PATTERN
from webchart.models.dataset import (
    DatasetCreateResponse,
    DatasetDetailResponse,
    DatasetPreviewResponse,
    DatasetStatus,
    PyramidBuildRequest,
    PyramidBuildResponse,
    PyramidInfo,
    RemoteSourceSpec,
)
from webchart.services.data import access
from webchart.services.ingest.ingest_options import IngestOptions
from webchart.services.ingest.upload import (
    convert_to_parquet,
    save_upload,
    write_error_meta,
    write_initial_meta,
)

logger = logging.getLogger("webchart.api.datasets")

router = APIRouter(prefix="/datasets", tags=["datasets"])

# 운영자가 다른 테넌트 대신 데이터셋을 만들 때 쓰는 쿼리 파라미터
TenantQuery = Annotated[
    str | None,
    Query(pattern=TENANT_PATTERN, description="운영자·admin 전용: 이 테넌트 소유로 만든다"),
]


def _claim_new_dataset(dataset_id: str, principal: Principal, tenant: str | None) -> None:
    """새 데이터셋의 소유자를 기록한다. meta.json보다 먼저 써서 소유자 없이 보이는 순간이 없다.

    tenant 지정은 모든 테넌트를 보는 키(운영자, admin)만 할 수 있다.
    """
    if tenant is not None and not principal.sees_all:
        raise webchart_error_to_http(ForbiddenError("tenant 지정은 운영자·admin 키만 할 수 있다"))
    access.set_dataset_owner(dataset_id, tenant or principal.tenant, principal.actor)


@router.post("/upload", response_model=DatasetCreateResponse, status_code=202)
async def upload_dataset(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    tenant: TenantQuery = None,
    principal: Principal = Depends(can_write),
):
    """데이터 파일(CSV, Parquet, JSON, Excel)을 올린다. Parquet 변환은 백그라운드에서 한다.

    인제스트 옵션(encoding, delimiter, header, skip_rows, decimal, na_values, time_column,
    time_format)은 폼 필드나 JSON 문자열 `options` 필드로 준다. 주지 않은 것은 추측한다.
    """
    if tenant is not None and not principal.sees_all:
        raise webchart_error_to_http(ForbiddenError("tenant 지정은 운영자·admin 키만 할 수 있다"))
    try:
        options = IngestOptions.from_form(await request.form())
        temp_path = await save_upload(file)
    except WebchartError as e:
        raise webchart_error_to_http(e)

    dataset_id = str(uuid.uuid4())
    _claim_new_dataset(dataset_id, principal, tenant)
    write_initial_meta(
        dataset_id=dataset_id,
        name=Path(file.filename or dataset_id).stem,
        source_format=temp_path.suffix.lstrip("."),
        size_bytes=temp_path.stat().st_size,
    )

    background_tasks.add_task(_process_upload, temp_path, dataset_id, options)

    return DatasetCreateResponse(
        dataset_id=dataset_id,
        status=DatasetStatus.INGESTING,
    )


async def _process_upload(
    temp_path: Path, dataset_id: str, options: IngestOptions | None = None
) -> None:
    """백그라운드 작업: 업로드 파일을 Parquet로 변환한다. 실패하면 메타데이터에 에러를 기록한다."""
    try:
        await run_in_thread(convert_to_parquet, temp_path, dataset_id, options=options)
        logger.info(f"Dataset {dataset_id} processed successfully")
    except Exception as e:
        logger.error(f"Failed to process dataset {dataset_id}: {e}")
        write_error_meta(dataset_id, str(e))
        return
    _schedule_auto_pyramid(dataset_id)


def _schedule_auto_pyramid(dataset_id: str) -> None:
    """큰 데이터셋이면 정렬 컬럼의 피라미드를 백그라운드에서 만든다 (pyramid_jobs)."""
    from webchart.application.pyramid_jobs import schedule_auto_pyramid

    try:
        if schedule_auto_pyramid(dataset_id):
            logger.info(f"Automatic pyramid build scheduled for {dataset_id}")
    except Exception as e:
        logger.warning(f"Failed to schedule automatic pyramid for {dataset_id}: {e}")


@router.post("/connect", response_model=DatasetCreateResponse, status_code=202)
async def connect_remote(
    spec: RemoteSourceSpec,
    background_tasks: BackgroundTasks,
    tenant: TenantQuery = None,
    principal: Principal = Depends(can_write),
):
    """원격 데이터 소스(S3, HTTP, FTP, SFTP, SMB, ClickHouse 등)를 Parquet로 가져온다.

    접속 정보(credentials)는 이번 가져오기에만 쓰고 저장하지 않는다.
    서버의 로컬 파일(file://)은 모든 테넌트가 같이 쓰는 서버 자원이라 운영자·admin 키만 읽는다.
    """
    from webchart.services.ingest.registry import get_backend

    if spec.uri.lower().startswith("file:") and not principal.sees_all:
        raise webchart_error_to_http(
            ForbiddenError("서버 로컬 파일(file://)은 운영자·admin 키만 가져올 수 있다")
        )

    try:
        backend = get_backend(spec.uri)
        IngestOptions.from_mapping(spec.options)  # 잘못된 인제스트 옵션은 바로 422
    except WebchartError as e:
        raise webchart_error_to_http(e)

    dataset_id = str(uuid.uuid4())
    _claim_new_dataset(dataset_id, principal, tenant)
    write_initial_meta(
        dataset_id=dataset_id,
        name=Path(spec.uri).name or dataset_id,
        source_format=spec.protocol,
    )

    async def _ingest() -> None:
        try:
            await backend.ingest_to_parquet(spec, settings.data_dir / "datasets" / dataset_id)
            logger.info(f"Remote dataset {dataset_id} ingested successfully")
        except Exception as e:
            logger.error(f"Failed to ingest remote dataset {dataset_id}: {e}")
            write_error_meta(dataset_id, str(e))
            return
        _schedule_auto_pyramid(dataset_id)

    background_tasks.add_task(_ingest)

    return DatasetCreateResponse(
        dataset_id=dataset_id,
        status=DatasetStatus.INGESTING,
    )


@router.get("", response_model=list[DatasetDetailResponse])
async def list_datasets(
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    principal: Principal = Depends(can_read),
):
    """데이터셋 목록 (최신순, 페이지 단위). 이 키가 볼 수 있는 것만."""
    datasets = access.list_datasets(
        limit=limit, offset=offset, visible=None if principal.sees_all else principal.can_see
    )
    return [DatasetDetailResponse(**d.model_dump()) for d in datasets]


@router.get("/{dataset_id}", response_model=DatasetDetailResponse)
async def get_dataset(dataset_id: str, principal: Principal = Depends(can_read)):
    """데이터셋 메타데이터를 조회한다."""
    try:
        meta = visible_dataset(dataset_id, principal)
    except WebchartError as e:
        raise webchart_error_to_http(e)

    return DatasetDetailResponse(**meta.model_dump())


@router.get("/{dataset_id}/schema")
async def get_dataset_schema(dataset_id: str, principal: Principal = Depends(can_read)):
    """컬럼 스키마와 컬럼별 통계를 조회한다."""
    try:
        meta = visible_dataset(dataset_id, principal)
    except WebchartError as e:
        raise webchart_error_to_http(e)

    return {"columns": [c.model_dump() for c in meta.columns]}


@router.get("/{dataset_id}/preview", response_model=DatasetPreviewResponse)
async def preview_dataset(
    dataset_id: str,
    rows: Annotated[int, Query(ge=1, le=1000)] = 100,
    principal: Principal = Depends(can_read),
):
    """데이터셋 앞쪽 N행을 미리 본다."""
    try:
        meta = visible_dataset(dataset_id, principal)
        sample = await run_in_thread(access.read_sample, dataset_id, rows)
    except WebchartError as e:
        raise webchart_error_to_http(e)

    return DatasetPreviewResponse(
        columns=list(sample.columns),
        data=sample.values.tolist(),
        total_rows=meta.row_count,
        preview_rows=len(sample),
    )


@router.post(
    "/{dataset_id}/pyramid",
    response_model=PyramidBuildResponse,
    status_code=202,
)
async def build_pyramid_endpoint(
    dataset_id: str, req: PyramidBuildRequest, principal: Principal = Depends(can_write)
):
    """x 컬럼 하나에 대한 다중 해상도 집계 피라미드를 백그라운드에서 만든다.

    완료 여부는 GET /{dataset_id}/pyramids로 확인한다. 피라미드가 있으면 줌아웃 화면을
    원본 전체를 읽지 않고 미리 집계한 레벨에서 정확하게 그린다. 행이
    `pyramid_auto_min_rows` 이상인 데이터셋은 인제스트 뒤 정렬 컬럼의 피라미드를 자동으로
    만들므로, 다른 x 컬럼이나 일부 컬럼만 담은 피라미드가 필요할 때 부른다.
    같은 x 컬럼의 빌드가 이미 도는 중이면 새로 걸지 않는다.
    """
    from webchart.application.pyramid_jobs import schedule_pyramid_build

    try:
        ensure_dataset_visible(dataset_id, principal)  # 없거나 남의 것이면 404
    except WebchartError as e:
        raise webchart_error_to_http(e)

    schedule_pyramid_build(dataset_id, req.x_column, req.columns)

    return PyramidBuildResponse(
        dataset_id=dataset_id,
        x_column=req.x_column,
        status="building",
    )


class AppendRowsRequest(BaseModel):
    """열 형식 행 묶음: `{"columns": {"ts": [...], "price": [...]}}`.

    시간 컬럼 값은 ISO 8601 문자열이다. 빠진 컬럼은 결측으로 채운다.
    """

    columns: dict[str, list[Any]] = Field(min_length=1)


class AppendRowsResponse(BaseModel):
    dataset_id: str
    generation: int
    rows: int
    ranges: dict[str, tuple[float, float]]
    grown_columns: list[str]


@router.post("/{dataset_id}/rows", response_model=AppendRowsResponse)
async def append_rows(
    dataset_id: str, request: AppendRowsRequest, principal: Principal = Depends(can_write)
) -> AppendRowsResponse:
    """행을 실시간으로 추가한다 (계획 문서 4.3).

    피라미드는 다시 빌드하지 않고 추가된 행만 merge한다. 그림이 바뀐 x 구간의 타일만
    캐시 키가 바뀌고, 그 데이터셋을 보는 WebSocket 세션에 `data_appended`가 간다.
    """
    from webchart.application.append import append_columns

    try:
        ensure_dataset_visible(dataset_id, principal)
        result = await run_in_thread(append_columns, dataset_id, request.columns)
    except WebchartError as e:
        raise webchart_error_to_http(e)
    return AppendRowsResponse(
        dataset_id=result.dataset_id,
        generation=result.generation,
        rows=result.rows,
        ranges=result.ranges,
        grown_columns=result.grown_columns,
    )


@router.get("/{dataset_id}/pyramids", response_model=dict[str, PyramidInfo])
async def list_pyramids(dataset_id: str, principal: Principal = Depends(can_read)):
    """이미 만든 피라미드 목록. 키는 x 컬럼 이름이다."""
    try:
        meta = visible_dataset(dataset_id, principal)
    except WebchartError as e:
        raise webchart_error_to_http(e)
    return meta.pyramids


@router.delete("/{dataset_id}", status_code=204)
async def delete_dataset(
    dataset_id: str, background_tasks: BackgroundTasks, principal: Principal = Depends(can_write)
):
    """데이터셋과 그것을 참조하는 세션·타일 캐시를 지운다.

    Redis(L2) 타일은 수가 많을 수 있어 응답 뒤 백그라운드에서 지운다. 지우기 전에도 같은
    ID의 데이터셋이 다시 생기지 않으므로(ID는 UUID) 남은 타일이 쓰일 일은 없다.
    세션·타일 정리가 실패하면 경고만 남긴다 (남은 키는 TTL이 지나면 사라진다).
    """
    from webchart.application.tiles import tile_memory_cache
    from webchart.cache.redis_cache import delete_sessions_for_dataset

    try:
        ensure_dataset_visible(dataset_id, principal)
        access.delete_dataset(dataset_id)
    except WebchartError as e:
        raise webchart_error_to_http(e)

    tile_memory_cache.discard_prefix(f"tile:{dataset_id}:")
    background_tasks.add_task(_purge_redis_tiles, dataset_id)

    try:
        removed = await delete_sessions_for_dataset(dataset_id)
        if removed:
            logger.info(f"Removed {removed} session(s) referencing {dataset_id}")
    except Exception as e:
        logger.warning(f"Failed to purge sessions for {dataset_id}: {e}")


async def _purge_redis_tiles(dataset_id: str) -> None:
    """백그라운드 작업: 지운 데이터셋의 Redis 타일을 지운다."""
    from webchart.cache.redis_cache import purge_tiles

    try:
        removed = await purge_tiles(dataset_id)
        logger.info(f"Purged {removed} cached tile(s) of {dataset_id}")
    except Exception as e:
        logger.warning(f"Failed to purge cached tiles for {dataset_id}: {e}")
