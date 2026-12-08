# 변경 기록

이 프로젝트는 [유의적 버전](https://semver.org/lang/ko/)을 따른다. 1.0 전에는 마이너 버전에서도 API가 바뀔 수 있다.

## [Unreleased]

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
