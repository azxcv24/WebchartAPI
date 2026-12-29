# CLAUDE.md - WebchartAPI

## Project Overview

WebchartAPI는 대용량 데이터(수백 GB)를 서버사이드에서 차트로 렌더링하여 제공하는 Python FastAPI 기반 API 서비스.

## Tech Stack

- **Language**: Python 3.11+
- **Framework**: FastAPI (async)
- **Data Processing**: pyarrow (범위 읽기, 배치 스트리밍 인제스트), numpy (집계 커널)
- **Chart Rendering**: Matplotlib Agg (타일은 읽기·집계·그리기를 프로세스 풀에서), numpy 밀도 래스터
- **Real-time**: WebSocket (starlette)
- **Cache**: Redis
- **Data Format**: Apache Parquet (canonical storage)
- **Container**: Docker + docker-compose

## Project Structure

```
src/webchart/
├── main.py, config.py      # 앱 팩토리(lifespan: 렌더 풀·그리기 프로세스 풀·Redis), 설정
├── cli.py                  # python -m webchart.cli keys create|list|revoke
├── api/                    # HTTP·WS 엔드포인트, auth(키·역할·테넌트·임베드 세션 접근),
│                           #   specs(명세를 데이터셋에 맞춤), /viewer·/embed
├── models/                 # Pydantic API 모델 (ChartSpec v2 레이어+축, WS v2 메시지, DatasetMeta,
│                           #   auth), chart_input(느슨한 명세 줄임 표기·별칭)
├── domain/                 # 순수 로직, numpy만, mypy --strict
│   ├── geometry.py         #   XRange, BucketGrid, PixelLattice, TileAddress, ScreenTransform
│   ├── bucket_stats.py     #   BucketStats 모노이드 + 벡터 커널
│   ├── projection.py       #   M4, band, bar, candle, 밀도
│   ├── y_range.py          #   YRange, 정책, matplotlib과 같은 자동 스케일
│   └── ticks.py            #   수치·시간 눈금
├── infrastructure/         # raw_store(정렬 Parquet + zone map), pyramid_store(.npy mmap),
│                           #   auth_store(키·임베드 토큰 JSON, 파일 락)
├── application/            # 유스케이스: windows(경로 선택), view_regroup(정적 재묶기), tiles,
│                           #   static_chart, layers(레지스트리),
│                           #   y_ranges, density, interaction, pyramids, pyramid_jobs(자동 빌드),
│                           #   append, live, axes, chart_registry, spec_resolution(명세 맞추기),
│                           #   api_keys, embed_tokens
├── services/
│   ├── ingest/             # 커넥터, batch_source(배치 읽기), sorted_layout(x 정렬 저장·바깥 정렬),
│   │                       #   time_columns(시간 형식 추측), s3_pinning(S3 IP 고정),
│   │                       #   text_layout·text_numbers·json_layout·column_plan(표본으로 추측),
│   │                       #   ingest_options(옵션·ingest_notes)
│   ├── data/               # access(메타·read_window), x_domain(정규 좌표), downsample(이전 호환 근사)
│   ├── render/             # matplotlib_renderer, painters(레지스트리)
│   └── session/            # manager, stream(WS v2)
├── cache/                  # redis_cache(L2), memory_cache(L1)
├── core/                   # errors, concurrency(렌더·대화형 스레드 풀, 그리기 프로세스 풀), metrics,
│                           #   priority_gate(보이는 타일 우선)
├── testing/                # 합성 데이터, 래스터 비교 (오라클용)
└── web/                    # 레퍼런스 뷰어 (webchart.js, viewer.html)
tests/oracle/               # 무왜곡 오라클 (원본 전체 렌더와 비교)
tests/integration/          # 커넥터 실서버 테스트 (docker-compose.integration.yml, WEBCHART_INTEGRATION=1)
scripts/bench/              # bench_pipeline(단계별 시간·메모리), bench_load(WS 동시 사용자)
```

## Key Architecture Concepts

### 픽셀 정렬 집계 (무왜곡의 핵심)
x 전체를 2^L 등분한 격자(PixelLattice)를 피라미드·타일·정적 렌더가 공유한다. 타일 (z, dpr)의
픽셀 열 = 레벨 z + log2(tile_size·dpr)의 버킷 1개. 버킷 경계 = 픽셀 경계이므로 M4가 정확하다.
LTTB 등은 `downsample_algorithm`으로 고를 때만 쓰는 근사다(exact=false).

### 렌더 파이프라인
plan(application/windows.py: 피라미드 | 원본 | 피라미드 재묶기) → fetch → project(application/layers.py
레지스트리) → paint(services/render/painters.py 레지스트리, 그리기 프로세스 풀) → L1/L2 캐시.
타일과 정적 렌더가 같은 경로다. 응답에 exact/source를 붙인다.
타일은 fetch·project·paint를 모두 그리기 프로세스에서 한다(tiles.render_tile, GIL 회피). 같은 타일은
한 번만 그리고(single-flight), 보이는 타일을 프리페치보다 먼저 그린다(core/priority_gate.py).
그리기 프로세스는 피라미드 빌드를 걸지 않는다: PyramidBuildingError를 서버가 받아 판단한다.
x범위를 지정하지 않은 정적 렌더는 자동 범위를 피라미드 최상세 경계에 1px 미만으로 맞춰(snap_auto_view)
원본 없이 정확하다.

### 피라미드 자동 빌드와 빌드 중 스트리밍
행이 `pyramid_auto_min_rows`(500만) 이상이면 인제스트 뒤 정렬 컬럼 피라미드를 별도 프로세스에서 만든다
(application/pyramid_jobs.py, `pyramid_build_process`). 빌드는 점진적이다: 원본이 x로 정렬되어 있어 왼쪽부터
완성되고, 완성된 버킷 수를 레벨마다 `progress.npy`에 적는다(데이터 먼저). 빌드 중인 피라미드는
`meta.pyramid_builds`에 있다가 끝나면 `pyramids`로 옮긴다.
타일은 빌드 중에도 그린다: 완성 구간 안은 정확(캐시), 걸치면 원본(예산 안) 또는 부분 타일(`is_partial`, 캐시 안 함).
WS는 `frame_end(partial, progress)` 뒤 빌드가 진행되는 대로 부분 타일을 다시 보낸다.
밀도 레벨도 열 우선이라 같은 방식(`density_progress.npy`)이다. 빌드가 아직 시작 전이거나 정적 이미지처럼
부분을 못 쓰는 요청은 `PyramidBuildingError`
(503 + Retry-After, WS error `PYRAMID_BUILDING`)로 돌려보낸다. 빌드가 실패한 데이터 버전은 막지 않는다.
엔진 원칙: 메모리는 데이터 크기에 비례하지 않게, 느린 일은 기다리게 하지 말고 완성된 만큼 흘려보낸다.

### y범위
한 프레임의 모든 타일은 축(y, y2)별 y범위 하나를 공유한다(캐시 키 포함). 정책: global / viewport / fixed.

### WebSocket Protocol v2
`/api/v1/ws/{session_id}`. viewport(latest-wins 취소) / hover(원본 값) / select(정확한 구간 통계) /
ping. 서버 → frame_begin(타일·y범위·눈금) · 바이너리 타일(13바이트 헤더) · frame_end ·
crosshair · range_stats · data_appended.

### 실시간 추가
`POST /datasets/{id}/rows` → 새 Parquet 파일 + 피라미드 버킷 in-place merge + 격자 2배 확장 +
영향받은 타일만 캐시 키 변경(tile epoch) + WS 알림(Redis pub/sub, 워커 여러 개).
행 추가와 피라미드 빌드는 데이터셋별 잠금(`exclusive_update`, 파일 락)을 같이 쓴다.

### 인증·테넌트·임베드
운영자 키(`WEBCHART_API_KEYS`)는 모든 데이터셋을 본다. 발급 키(`/admin/keys`, CLI)는 SHA-256만
`data_dir/auth/api_keys.json`에 두고, 역할(read < write < admin)과 테넌트를 가진다. 데이터셋은 만든 키의
테넌트가 소유한다(`datasets/{id}/owner.json`, meta보다 먼저 쓰고 바꾸지 않는다). 남의 테넌트 데이터셋은
404다. 키 파일이 생기면 키를 모두 폐기해도 인증은 켜진 채다(fail closed). 서버 로컬 파일(`file://`)
인제스트는 운영자만 한다. 임베드는 차트 하나에 묶인 토큰(`wce_`, 만료·허용 origin·보기 전용·폐기)으로
이미지·타일·iframe(`/embed/{chart_id}`, CSP frame-ancestors)을 연다. WS는 메시지마다 키·토큰이 아직
유효한지 다시 보고, 폐기되면 4401로 닫는다.

### 느슨한 입력 ("대충 넣어도 얼추 맞춘다")
ChartSpec 검증기(models/chart_input.py)가 줄임 표기(`x`, `y`, `y2`, `kind` 별칭(한·영), `size`,
문자열 레이어, 필드 이름 오타)를 고치고 크기를 잘라 맞춘다. API 경계(api/specs.py)에서
application/spec_resolution.py가 데이터셋에 맞춘다: 컬럼 이름(대소문자·기호·앞부분·오타), 자동 x
(정렬 → 시간 → 수치), 자동 y(수치 컬럼, OHLC면 캔들 + 거래량), 날짜 문자열·epoch 초 x범위.
고친 내용은 `notes`(이미지는 `X-Webchart-Notes`)로 돌려주고, 등록 차트는 맞춘 명세를 저장한다.
렌더 경로(타일·정적)는 맞춘 명세만 본다. 새 레이어 필드에 컬럼 이름이 들어가면
`_match_layer_columns`에도 넣는다.
인제스트도 같다: 텍스트·JSON·엑셀은 파일 앞부분과 곳곳의 표본으로 인코딩·구분자·제목 줄·헤더·결측 표기·
글자 숫자·시간 형식을 추측하고(표본이 모두 읽힐 때만 바꾼다), 추측한 것을 `meta.ingest_notes`에 남긴다.
업로드 폼·connect `options`의 옵션이 추측보다 우선한다. Parquet·ClickHouse처럼 타입이 있는 원본은 추측하지 않는다.

## Common Commands

```bash
# 설치 (개발용)
pip install -e ".[dev]"

# 개발 서버 (Redis 필요)
uvicorn webchart.main:app --reload --host 0.0.0.0 --port 8000 --ws-per-message-deflate false

# 테스트 (오라클 포함)
pytest tests/ -v

# Docker
docker-compose up -d

# 타입 검사 (domain은 strict)
mypy --strict src/webchart/domain

# Lint
ruff check src/ tests/ scripts/
ruff format src/ tests/ scripts/
```

## v2 (무왜곡 엔진) — 반드시 먼저 읽을 것

`docs/improvement-plan.md`가 설계 기준 문서다 (Phase 0~4 완료, 진행 기록은 10장).
- 핵심 목표: 대용량 데이터를 **왜곡 없이** 서버에서 그리고, 브라우저는 DOM 최소(차트당 ≤ 3개), 인터랙션은 WS 스트리밍
- 무왜곡 = 오라클 테스트(`tests/oracle/`, 원본 전체 렌더와 비교)로 검증되는 계약. 근사 경로는 응답에 `exact=false` 표기
- 렌더 경로를 바꾸면 오라클을 반드시 돌린다. 알려진 왜곡은 `tests/oracle/harness.py`의 KNOWN_BUGS(strict xfail)에 등록
- 코드 컨벤션(이름에 단위, `[start, end)` 범위, 한국어 docstring, 패턴 적용 기준)은 계획 문서 6장을 따른다

## Conventions

- 모든 API 엔드포인트는 `/api/v1/` 접두사 사용
- Pydantic v2 모델 사용 (request/response schemas)
- 비동기 I/O 우선. 막히는 작업은 `run_in_thread`(렌더 스레드 풀), 짧은 대화형 작업(프레임 계획·호버·구간
  통계)은 `run_interactive`(대화형 풀), 그리기는 `paint`(프로세스 풀, 인자는 pickle 가능해야 한다)
- 데이터 수집 커넥터는 `IngestBackend` 프로토콜 구현
- 새 차트 종류는 `application/layers.py`의 PROJECTIONS와 `services/render/painters.py`의 PAINTERS에 등록하고,
  별칭은 `models/chart_input.py`, 여러 컬럼·OHLC 종류면 models/chart.py의 종류 묶음(MULTI_COLUMN_LAYER_KINDS 등)에 넣는다.
  지금 종류: line, area, step, band, range, bar, stem, stacked_bar, stacked_area, candlestick, ohlc, scatter, heatmap
- 캐시 키 형식: `{type}:{dataset_id}:{...}` (타일: `tile:{dataset}:{data_version}:{그림 해시}:{z}-{i}@{dpr}x:e{세대}`)
- 에러 응답은 `core/errors.py`의 커스텀 예외 계층 사용
- 환경 변수 기반 설정 (Pydantic Settings)

## Environment Variables

모든 설정은 `WEBCHART_` 접두사 환경변수로 바꾼다. 전체 목록과 설명은 `src/webchart/config.py`와 README에 있다.

```
WEBCHART_REDIS_URL=redis://localhost:6379/0
WEBCHART_DATA_DIR=/data/webchart          # 원본 Parquet·피라미드 저장 경로
WEBCHART_TILE_SIZE=512                    # 타일 픽셀 크기 (2의 거듭제곱)
WEBCHART_PAINT_PROCESSES=8                # matplotlib 그리기 프로세스 수 (0이면 스레드)
WEBCHART_API_KEYS='["key1"]'              # 운영자 키. 비우고 발급 키도 없으면 인증 꺼짐 (개발용)
WEBCHART_LOCAL_INGEST_ROOT=/srv/shared    # file:// 인제스트 허용 디렉터리 (비우면 거부)
```
