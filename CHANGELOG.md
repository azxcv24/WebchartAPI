# 변경 기록

이 프로젝트는 [유의적 버전](https://semver.org/lang/ko/)을 따른다. 1.0 전에는 마이너 버전에서도 API가 바뀔 수 있다.

## [Unreleased]

### 성능
- 인제스트가 원본을 Arrow 배치로 하나씩 읽어 바로 쓴다. 메모리가 원본 크기와 무관하다 (정렬 전 Dask 스테이징을 걷어 냈다).
  실수·시간 컬럼은 사전 인코딩 없이 써서 쓰기가 약 6배 빠르고 파일은 약 25% 작다.
  10억 행 인제스트의 최대 메모리가 17.2GB에서 0.27GB가 됐다. pyarrow 26부터 `ParquetFile`의 `pre_buffer` 기본값이
  켜지며 파일 전체를 메모리에 쌓던 것도 끈다.
- 줌아웃한 화면의 호버가 ±8px 창 전체 대신 커서 근처 원본만 읽는다. 결과는 같다.
- 워커 하나의 처리량을 올렸다.
  - 타일의 데이터 읽기·집계도 그리기 프로세스에서 한다 (GIL을 나눠 쓰지 않는다).
  - 같은 타일을 여러 연결이 동시에 요청하면 한 번만 그린다.
  - 그리기가 밀리면 보이는 타일을 프리페치보다 먼저 그린다.
  - 프레임 계획·호버·구간 통계는 타일 렌더와 다른 스레드 풀에서 한다. 캐시된 타일만으로 끝나는 프레임은 렌더 대기열 뒤에 서지 않는다.
- 서버는 그리기 프로세스가 모두 뜬 뒤에 요청을 받는다. 새로 띄운 서버의 첫 프레임이 느리던 문제를 고쳤다.

### 바뀐 점
- Dask 의존성을 뺐다. pyarrow 최소 버전은 19다 (스트리밍 JSON 읽기).
- Docker 이미지가 WebSocket 압축(permessage-deflate)을 끈다. 타일은 이미 압축된 PNG라 CPU만 쓰고 있었다.
  직접 띄울 때도 `uvicorn ... --ws-per-message-deflate false`를 권한다.
- JSON 업로드는 전처럼 줄마다 객체 하나(JSON Lines)다. 첫 블록에 없던 필드는 버린다. pandas가 열 이름을 보고
  하던 날짜 자동 변환(`timestamp` 열의 정수 등)은 하지 않는다. ISO 8601 문자열은 전처럼 시간으로 바뀐다.
- 새 설정 `INTERACTIVE_POOL_SIZE`, `SLOW_FRAME_LOG_MS`. 새 지표 `webchart_frame_seconds`,
  `webchart_thread_queue_seconds`, `webchart_thread_run_seconds`.
- `bench_load.py`가 보이는 타일이 다 올 때까지의 지연(사용자가 기다리는 시간), 첫 프레임, 가장 느린 응답을 낸다.

### 보안
- S3 사용자 엔드포인트(MinIO 등)와 SMB 커넥터도 SSRF 가드가 검사한 IP로만 접속한다(DNS 리바인딩 방지). S3 서명·Host 헤더·TLS 이름과 SMB 인증 대상(SPN)·UNC 경로는 원래 이름을 그대로 쓴다. 이제 모든 원격 커넥터가 주소를 고정한다.
- 그래서 `[connectors]`의 smbprotocol 최소 버전을 1.17로 올렸다 (IP로 접속하면서 인증 대상 이름을 지정하는 `hostname_override`가 이 버전부터 있다).

## [0.2.0] - 2026-12-05

첫 공개 릴리스. 대용량 데이터를 원본과 같은 그림으로 그리는 v2 엔진이다.

### 그리기
- 픽셀 정렬 M4 집계. 타일·정적 이미지·피라미드가 x를 2^L칸으로 나눈 격자 하나를 같이 쓴다. 서버가 그린 그림은 원본 전체를 그린 그림과 픽셀 단위로 같다 (오라클 테스트로 검증).
- 레이어: `line`, `area`, `band`, `bar`, `candlestick`, `scatter`, `heatmap`. 오른쪽 축(`y2`)과 시간대별 시간축 눈금을 지원한다.
- 다중 해상도 피라미드(`.npy` mmap). 10억 행에서도 전체 화면 타일이 0.04초다.
- 행이 500만 개 이상인 데이터셋은 인제스트 뒤 피라미드를 자동으로 만든다. 만드는 동안 원본을 너무 많이 읽어야 하는 요청은 `503 PYRAMID_BUILDING`으로 돌려보낸다.
- 정적 이미지도 정확하다. x범위를 정하지 않으면 자동 범위를 피라미드 칸 경계에 1픽셀 미만으로 맞춰 원본을 읽지 않고 그린다. 범위를 정했을 때는 경계에 걸친 칸만 원본으로 나누고, 그래도 예산을 넘으면 `exact=false`로 표시한다.
- matplotlib 그리기는 프로세스 풀에서 한다. 타일 캐시는 메모리(L1)와 Redis(L2) 두 단계다.

### 인터랙션
- WebSocket 프로토콜 v2: 새 화면 요청이 오면 이전 프레임을 취소하고, 호버에는 원본 값을, 구간 선택에는 정확한 통계를 준다.
- 실시간 행 추가: 피라미드에 바로 합치고 바뀐 구간의 타일만 다시 그린다. 워커가 여러 개면 Redis pub/sub으로 알린다.
- 레퍼런스 뷰어(JS 파일 하나, 차트당 DOM 3개), 임베드 이미지, XYZ 타일.

### 데이터 가져오기
- 업로드: CSV, Parquet, JSON, Excel, TSV. 원격: S3/MinIO, HTTP(S), FTP, SFTP, SMB, ClickHouse, 로컬 파일.
- 원본은 x로 정렬한 Parquet으로 저장하고 zone map으로 필요한 부분만 읽는다. 정렬되지 않은 원본은 메모리를 일정하게 쓰는 바깥 정렬로 정렬한다 (`INGEST_SORT_MEMORY_BYTES`).

### 보안
- API 키 인증, 세션 소유자 확인, 요청 속도 제한, 임베드 URL용 HMAC 토큰.
- 원격 커넥터의 SSRF 방어: 사설 주소 차단, 검사한 IP로만 접속(DNS 리바인딩 방지), 받는 동안 크기 상한, 다른 호스트로 리다이렉트되면 인증 정보를 보내지 않는다.
- SMB 커넥터가 앞 요청이 인증한 세션을 다시 써서 틀린 비밀번호로도 읽히던 문제를 고쳤다. 요청마다 연결을 따로 연다.
- 모든 원격 커넥터를 Docker로 띄운 실제 서버에 붙여 보는 통합 테스트 (`tests/integration/`, CI `integration` 작업).

### 측정
- `scripts/bench/bench_pipeline.py`: 단계별 시간·메모리 (`--order shuffled`로 정렬 안 된 원본).
- `scripts/bench/bench_load.py`: WebSocket 동시 사용자 부하. 10억 행에서 16명 p95 238ms, 64명(워커 4개) p50 39ms.

### 배포
- Docker 이미지 `ghcr.io/azxcv24/webchartapi` (linux/amd64, linux/arm64). 원격 커넥터 드라이버를 포함한다.
- `docker compose`가 Redis 포트를 호스트에 열지 않는다.
