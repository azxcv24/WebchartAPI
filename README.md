# WebchartAPI

**수억 행 데이터를 원본과 픽셀 단위로 같은 그림으로 그려 주는 서버사이드 차트 API**

Server-side chart rendering for hundreds of millions of rows — pixel-identical to plotting every point, streamed to a 3-node browser viewer.

[![CI](https://github.com/azxcv24/WebchartAPI/actions/workflows/ci.yml/badge.svg)](https://github.com/azxcv24/WebchartAPI/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)
![FastAPI](https://img.shields.io/badge/FastAPI-async-009688)
[![Release](https://img.shields.io/github/v/release/azxcv24/WebchartAPI)](https://github.com/azxcv24/WebchartAPI/releases)

![1억 행 데이터에서 줌·호버·구간 통계](docs/assets/demo.webp)

<sub>1억 행(10ms 간격, 11.6일) 센서 데이터를 레퍼런스 뷰어로 연 화면이다. 한 샘플짜리 스파이크를 향해 2배씩 16번 줌인해도 스파이크가 사라지지 않는다. 마지막에는 원본 점이 보이고, 호버하면 원본 값을, Shift+드래그하면 그 구간의 정확한 통계를 서버가 보내 준다. 브라우저 DOM은 차트당 3개다.</sub>

---

## 왜 만들었나

데이터가 수천만 행을 넘으면 브라우저 차트 라이브러리는 그대로 그리지 못한다. 보통은 점을 줄여서(다운샘플링) 보내는데, 이때 **그림이 바뀐다**.

![원본 전체, 평균 다운샘플링, WebchartAPI 비교](docs/assets/distortion.png)

같은 500만 행을 세 가지로 그렸다. ②처럼 구간 평균으로 줄이면 한 샘플짜리 이상치가 평균에 묻혀 깎이거나 사라지고, 잡음 폭도 좁아진다. 장애 신호를 찾으려고 보는 차트라면 가장 중요한 정보가 사라진 것이다. ③은 서버가 픽셀마다 필요한 점만 골라 그린 결과다. 모든 점을 그린 ①과 비교하면 **어긋난 픽셀 열이 0개**다(오라클 테스트와 같은 기준: 안티에일리어싱 차이 세로 1px 허용).

WebchartAPI는 이 "원본과 같은 그림"을 약속으로 삼는다.

- **무거운 일은 서버가 한다.** 집계와 렌더링을 RAM 큰 서버가 맡고, 결과는 PNG 이미지나 타일로 보낸다.
- **보통 컴퓨터로는 못 그리는 크기를 다루는 엔진이다.** 인제스트·피라미드 빌드·타일 렌더 어디서도 메모리가 원본 크기에 비례하지 않는다. 10억 행(20GB)을 넣을 때 인제스트 메모리는 0.3GB 안팎이다.
- **기다리게 하지 않고 흘려보낸다.** 원본 전체를 훑어야 하는 일(큰 데이터셋의 피라미드 빌드)은 몇 분이 걸린다. 그동안에도 이미 계산된 구간부터 정확한 그림을 보내고, 진행에 따라 이어 보낸다.
- **브라우저는 가볍다.** 레퍼런스 뷰어는 프레임워크 없는 JS 파일 하나(약 14KB)이고 DOM은 차트당 3개다.
- **인터랙션은 스트리밍이다.** 줌·이동·호버·구간 통계를 WebSocket으로 주고받는다. 빠르게 휠을 굴리면 지난 요청은 서버에서 취소된다.
- **"왜곡 없음"은 테스트로 지킨다.** 서버가 그린 그림을 원본 전체를 그린 그림과 픽셀 단위로 비교하는 오라클 테스트가 있다. 정확하지 않은 경로를 타면 응답에 `exact=false`를 붙인다.

---

## 그릴 수 있는 차트

![레이어 종류](docs/assets/gallery.png)

| 레이어 | 픽셀(또는 구간)마다 남기는 값 | 보장 |
|---|---|---|
| `line`, `area` | 첫 점·최솟값·최댓값·끝 점 (M4) | 원본을 모두 그린 그림과 같다 |
| `step` (`pre` / `post` / `mid`) | M4 점 + 결측 앞뒤로 이어지는 계단 끝 | 원본 계단을 모두 그린 그림과 같다 |
| `stem` | 기준선에서 가장 먼 위·아래 점 (열마다 최솟값·최댓값) | 원본 줄기를 모두 그린 그림과 같다 |
| `band` | 최솟값 ~ 최댓값 | 열마다 원본과 같은 값 |
| `range` | 두 컬럼(아래, 위)을 합친 최솟값 ~ 최댓값 | 열마다 원본과 같은 값 |
| `bar` | 구간의 sum / mean / count / min / max | 구간 원본 행의 정확한 집계 |
| `stacked_bar`, `stacked_area` | 컬럼마다 구간 집계를 쌓는다 | 구간 원본 행의 정확한 집계 |
| `candlestick`, `ohlc` | 구간 OHLC (가격 컬럼 하나 또는 OHLC 컬럼 네 개) | 정확 |
| `scatter`, `heatmap` | 픽셀마다 점 개수 (2D 밀도, linear / log / eq_hist) | 개수가 원본과 같다 |

레이어는 여러 개를 겹치고, 오른쪽 축(`y2`)을 따로 쓸 수 있다. 시간축 눈금은 지정한 시간대의 벽시계에 맞춘다.
`area`, `bar`, `stem`은 `baseline`(기본 0)에서부터 그리고, `style.negative_color`를 주면 기준선 아래를 그 색으로 칠한다.
`stacked_bar`는 양수는 위로, 음수는 아래로 쌓고, `stacked_area`는 결측을 0으로 보고 차례로 쌓는다.

<sub>첫 그림(1억 행 전체)은 원본 읽기 예산(기본 2,000만 행)을 넘어서 미리 집계한 피라미드로 그렸다. x범위를 정하지 않으면 자동 범위를 피라미드 칸 경계에 1픽셀 미만으로 맞추므로, 원본을 다시 읽지 않고도 정확하다. x범위를 직접 정했는데 예산을 넘으면 가장 세밀한 칸 하나 폭 이내의 근사가 될 수 있고, 그때는 응답 헤더에 `X-Webchart-Exact: false`로 표시된다. 인터랙티브 타일은 항상 정확하다.</sub>

---

## 빠르게 시작하기

Python 3.11 이상과 Redis가 필요하다.

```bash
# Docker (API + Redis, 원격 커넥터 포함)
docker compose up -d

# 또는 공개 이미지 (linux/amd64, arm64). Redis 주소는 WEBCHART_REDIS_URL로 준다
docker run -d -p 8000:8000 -e WEBCHART_REDIS_URL=redis://<redis-host>:6379/0 \
    ghcr.io/azxcv24/webchartapi:0.3.0

# 또는 직접
pip install -e .                    # S3·FTP·SFTP·SMB·ClickHouse 커넥터까지: pip install -e ".[connectors]"
docker run -d -p 6379:6379 redis:7-alpine
WEBCHART_DATA_DIR=./data uvicorn webchart.main:app --port 8000 --ws-per-message-deflate false
```

`--ws-per-message-deflate false`는 WebSocket 압축을 끈다. 타일은 이미 압축된 PNG라 다시 압축해도 작아지지 않고 서버 CPU만 쓴다 (Docker 이미지는 기본으로 끈다).

**1. 데이터 올리기** (CSV, TSV, TXT, Parquet, JSON, Excel). 서버가 x축으로 정렬된 Parquet으로 바꿔 둔다. 정렬되지 않은 원본은 메모리를 일정하게 쓰는 바깥 정렬로 정렬한다. 인코딩·구분자·헤더·숫자 표기·시간 형식은 서버가 알아서 맞추고, 추측한 것은 데이터셋 정보의 `ingest_notes`에 남긴다 (아래 표).

```bash
curl -F file=@sensor.csv http://localhost:8000/api/v1/datasets/upload
# {"dataset_id": "3f2c…", "status": "ingesting"}

# 추측이 틀렸으면 옵션으로 지정한다 (폼 필드 또는 JSON 문자열 options 필드)
curl -F file=@export.txt -F delimiter=semicolon -F decimal=, -F time_column=일시 \
     http://localhost:8000/api/v1/datasets/upload
curl -F file=@raw.csv -F 'options={"header": false, "na_values": ["-999"]}' \
     http://localhost:8000/api/v1/datasets/upload
```

<details>
<summary><b>대충 넣어도 맞춰 주는 것 (자동 감지)과 옵션</b></summary>

감지는 파일 앞부분 표본(1MB + 파일 곳곳의 작은 창, 첫 1000행)으로 한 번 하고, 변환은 배치마다 해서 메모리가 파일 크기와 무관하다. 확신할 때만 바꾸고, 애매하면 원래 값(글자)을 그대로 둔다. 표본 밖에서 바꾸지 못한 값은 결측이 되고 그 개수가 `ingest_notes`에 남는다.

| 무엇 | 자동 감지 | 옵션 (이긴다) |
|---|---|---|
| 형식 | 확장자보다 내용: Parquet·xlsx 시그니처, `.txt`는 첫 글자가 `[`·`{`면 JSON | |
| 인코딩 | UTF-8(BOM 포함), UTF-16(BOM, 또는 BOM 없는 UTF-16LE/BE), CP949(EUC-KR, 한국어 엑셀). 앞부분과 파일 곳곳이 모두 풀리는 것. 둘 다 아니면 Latin-1로 읽고 알린다 | `encoding` (예: `cp949`) |
| 구분자 | `,` `;` 탭 `\|` 중 줄마다 칸 수가 가장 일정한 것 (`.tsv`인데 쉼표여도 맞춘다) | `delimiter` (한 글자, `tab`·`comma`·`semicolon`·`pipe`) |
| 제목 줄 | 맨 앞의 빈 줄, 칸 하나짜리 글자 줄(“판매 보고서”), 칸이 표의 절반도 안 되는 글자 줄을 건너뛴다 (엑셀도) | `skip_rows` (헤더 앞에서 건너뛸 줄 수) |
| 헤더 | 첫 줄의 글자 칸 아래가 숫자·시간이면 헤더. 첫 줄에 숫자·시간이 있으면 헤더가 아니라고 보고 `col_1`, `col_2`…를 붙인다 | `header` (`true`/`false`) |
| 결측 표기 | 빈 칸, `NA`, `N/A`, `null`, `NaN`, `None`, `-`, `--`, `?`, `#N/A`, `#DIV/0!` 등 엑셀 오류 값. 숫자·시간 컬럼에서만 결측이 되고 글자 컬럼은 그대로다 | `na_values` (기본 목록에 더한다. 쉼표로 나눈 문자열이나 JSON 배열) |
| 글자로 적힌 숫자 | `"1,234.5"`, `1.234,5`, `1,5`(`;` 구분), ` 12.5% `(→ 12.5), `₩1,000`, `1,000원`. 표본이 모두 한 표기로 읽힐 때만. `007`처럼 0으로 시작하는 코드는 글자로 둔다 | `decimal` (`.` 또는 `,`, 천 단위 구분은 다른 하나) |
| 시간 | ISO 8601, `2024/01/02 13:00`, `2024.1.2 13:00:05`, `2024. 1. 2. 오후 3:04:05`, `3:04 PM`, `2024년 1월 2일 13시 4분`, `20240102`·`20240102 130000`·`20240102130000`, 소수 초. `01/02/2024`는 12보다 큰 자리로 일·월 순서를 정하고, 끝까지 모호하면 `/`는 월/일, `.`·`-`는 일/월로 읽고 알린다 | `time_column`, `time_format` (strptime 형식 예: `%d/%m/%Y %H:%M`, 또는 `epoch_s`·`epoch_ms`·`epoch_us`·`epoch_ns`) |
| 숫자 시간 | 이름이 시간 같은(`time`, `ts`, `date`, `created_at`, `시간`, `일시`, `날짜` …) 숫자 컬럼이 1980~2100년의 epoch 초·밀리초·마이크로초·나노초 범위에 모두 들면 UTC 시간으로. `20240102` 같은 8·12·14자리 정수 날짜도 | 위와 같음 |
| 날짜 + 시각 | 날짜만 있는 컬럼 하나와 시각만 있는 컬럼 하나가 있으면 합친 `날짜 시간` 컬럼을 맨 앞에 더하고 x축 정렬 기준으로 쓴다 (원래 컬럼은 남긴다) | |
| JSON | JSON Lines, 최상위 객체 배열 `[{…}, …]`(통째로 올리지 않고 스트리밍), 여러 줄로 예쁘게 출력한 객체, 작은 열 객체 `{"col": [...]}`, 배열 하나를 감싼 객체 `{"data": [...]}` | |
| 엑셀 | 첫 시트가 비어 있으면 처음으로 비어 있지 않은 시트. 제목 줄 건너뛰기와 헤더 찾기는 텍스트와 같다 | `skip_rows`, `header` |
| 늦게 나온 이상값 | 텍스트는 첫 블록으로 컬럼 타입을 정한다. 뒤에 숫자가 아닌 값이 나오면 실패하는 대신 그 컬럼을 글자로 다시 읽어 값마다 바꾼다 | |

- `time_column`을 주면 그 컬럼을 가장 많이 읽히는 형식으로 바꾸고 x축 정렬 기준으로 먼저 고른다. 하나도 못 읽으면 인제스트가 실패한다.
- 원격 연결(`/connect`)은 같은 옵션을 `options`에 문자열로 준다 (커넥터 옵션과 같은 자리): `"options": {"encoding": "cp949", "header": "false"}`.
- Parquet·ClickHouse처럼 타입이 있는 원본은 만든 쪽이 정한 타입을 믿는다: 글자 숫자·epoch·비표준 시간 형식은 추측하지 않고, 이전처럼 ISO 8601 문자열과 날짜만 시간으로 바꾼다 (명시한 옵션은 따른다).
- JSON은 UTF-8이어야 한다.

```jsonc
// GET /api/v1/datasets/{id}
"ingest_notes": [
  "인코딩 CP949(EUC-KR)로 읽었다",
  "구분자를 ';'로 읽었다",
  "앞의 2줄(제목 등)을 건너뛰었다",
  "`일자` 컬럼을 시간으로 바꿨다 (형식 YYYY년 M월 D일, 예: '2024년 1월 2일')",
  "`매출` 컬럼의 값 3개는 숫자로 읽지 못해 결측으로 두었다 (예: '집계중')"
]
```

</details>

**2. 피라미드** (500만 행 이상이면 자동). 줌아웃 화면을 미리 집계해 두어 10억 행 전체 화면도 0.04초에 그린다. 인제스트가 끝나면 정렬한 x 컬럼의 피라미드를 별도 프로세스에서 만든다. 원본이 x 순서로 저장되어 있어 피라미드는 왼쪽부터 완성되고, **만드는 동안에도 완성된 구간부터 정확한 타일을 스트리밍한다** (1억 행: 3.6초에 첫 화면 8%, 1초마다 이어서, 31초에 완성). 빌드 프로세스가 막 뜨는 첫 몇 초에는 `503 PYRAMID_BUILDING`(Retry-After)이 올 수 있고, 뷰어는 알아서 다시 요청한다. 선·영역·막대·밀도(scatter, heatmap) 모두 같다. 정적 이미지는 완성될 때까지 503이다. 다른 x 컬럼으로 그릴 때는 직접 만든다.

```bash
curl -X POST http://localhost:8000/api/v1/datasets/3f2c…/pyramid \
     -H 'Content-Type: application/json' -d '{"x_column": "ts"}'
```

**3. 이미지 한 장 받기**

```bash
curl -X POST http://localhost:8000/api/v1/charts/render -H 'Content-Type: application/json' \
     -d '{"dataset_id": "3f2c…", "x_axis": {"column": "ts"},
          "layers": [{"kind": "line", "column": "temp"}]}' -o chart.png
```

**4. 인터랙티브 뷰어**: 브라우저에서 `http://localhost:8000/viewer/`를 연다. 드래그로 이동, 휠로 줌, Shift+드래그로 구간 통계를 본다. 뷰어는 [`src/webchart/web/webchart.js`](src/webchart/web/webchart.js) 하나라 다른 페이지에 그대로 넣을 수 있다.

**5. 다른 페이지에 넣기**: 차트를 등록하고 임베드 토큰을 받으면, 응답의 태그를 페이지에 그대로 붙여 넣는다. API 키는 페이지에 나가지 않는다.

```bash
curl -X POST http://localhost:8000/api/v1/charts -H 'Content-Type: application/json' -d '{…차트 명세…}'
# {"chart_id": "9b1e…", …}
curl -X POST http://localhost:8000/api/v1/charts/9b1e…/embed-tokens -H 'Content-Type: application/json' \
     -d '{"label": "회사 홈페이지", "expires_in_days": 90, "allowed_origins": ["https://example.com"]}'
# {"iframe_html": "<iframe src=\"…/embed/9b1e…?token=wce_…\" …></iframe>",
#  "img_html": "<img src=\"…/image.png?token=wce_…\">", "token_id": "emb_…", …}
```

`<iframe>`은 줌·이동·호버가 되는 차트이고, `<img>`는 이미지 한 장이다. XYZ 타일 URL(`tile_url_template`)도 같이 나온다. 같은 차트는 항상 같은 URL이라 CDN·브라우저 캐시가 그대로 먹힌다.

### 차트 명세 예시

```jsonc
{
  "dataset_id": "…",
  "x_axis": { "column": "ts", "timezone": "Asia/Seoul" },
  "layers": [
    { "kind": "candlestick", "column": "price", "group_px": 16 },
    { "kind": "line", "column": "ma20", "style": { "color": "#e45" } },
    { "kind": "bar", "column": "volume", "agg": "sum", "axis": "y2" }
  ],
  "axes": { "y": { "label": "price" }, "y2": { "label": "volume", "range_policy": "viewport" } },
  "width": 1200, "height": 600
}
```

레이어 종류별 예시:

```jsonc
{ "kind": "step", "column": "state", "step": "post" }          // pre | post(기본) | mid
{ "kind": "stem", "column": "event", "baseline": 0, "style": { "negative_color": "#d62728" } }
{ "kind": "range", "columns": ["low", "high"] }                  // [아래, 위] 두 컬럼
{ "kind": "stacked_bar", "columns": ["cpu", "io", "net"], "agg": "sum", "group_px": 8,
  "style": { "colors": ["#4c72b0", "#dd8452", "#55a868"] } }
{ "kind": "stacked_area", "columns": ["cpu", "io"], "agg": "mean" }   // group_px 기본 1
{ "kind": "ohlc", "column": "price", "group_px": 16 }          // 또는 "ohlc": {"open": …, "high": …, "low": …, "close": …}
{ "kind": "bar", "column": "pnl", "agg": "sum", "baseline": 0, "style": { "negative_color": "#d62728" } }
{ "kind": "area", "column": "temp", "baseline": 20, "style": { "negative_color": "#4c72b0" } }
```

- y범위 정책: `global`(전체 데이터 기준, 캐시 효율 최고), `viewport`(보이는 구간), `fixed`(`range` 지정)
- 시간대: ① `x_axis.timezone` ② 컬럼에 저장된 시간대 ③ 시간대 없는 컬럼은 저장된 값 그대로
- 이전 형식(`chart_type`, `y_columns`)도 받는다. 자동으로 레이어로 바뀐다. `chart_type`에도 새 종류 이름을 쓸 수 있고, `range`·`stacked_*`는 `y_columns`를 한 레이어의 `columns`로 쓴다.

### 명세를 대충 적어도 된다

필드를 다 채우지 않아도 서버가 데이터셋을 보고 맞춘다. 무엇을 고쳤는지는 응답의 `notes`(이미지는 `X-Webchart-Notes` 헤더, 퍼센트 인코딩한 JSON 배열)로 알려 준다. `POST /api/v1/charts/resolve`는 그리지 않고 맞춘 명세만 돌려준다.

```jsonc
{ "dataset_id": "…" }                                       // x: 정렬·시간 컬럼, y: 수치 컬럼 (최대 4개)
{ "dataset_id": "…", "y": "temp, load", "kind": "막대" }   // 종류는 한·영 별칭 ("캔들", "누적 막대", "Line Chart" …)
{ "dataset_id": "…", "x": "Time", "y": "Temprature" }      // 대소문자·기호·오타 → `timestamp`, `temperature (C)`
{ "dataset_id": "…", "y": "price", "y2": "volume", "x_range": ["2026-01-01", "2026-02-01"], "size": "800x400" }
{ "dataset_id": "…", "kind": "candle" }                      // 시가·고가·저가·종가 컬럼을 찾아 캔들 + 거래량 막대
```

| 무엇 | 맞추는 방법 |
|---|---|
| 컬럼 이름 | 정확히 같은 이름 → 대소문자만 다른 이름 → 공백·밑줄·기호를 뺀 이름 → 앞부분이 같은 컬럼이 하나뿐 → 오타(가장 가까운 이름 하나가 두드러질 때). 못 맞추면 비슷한 컬럼을 알려 주는 422 `INVALID_CHART_SPEC` |
| x축 | 빼면 정렬 컬럼 → 첫 시간 컬럼 → 첫 수치 컬럼 |
| y | 빼면 수치 컬럼(ID·번호 같은 이름은 뺀다). OHLC 이름(open/high/low/close, 시가/고가/저가/종가)이 모두 있으면 캔들, 거래량 컬럼은 오른쪽 축 막대. `range`는 low/high·min/max·하한/상한 이름을 고른다 |
| 종류 | `kind`·`type`·`chart`·`chart_type`에 별칭. 레이어를 문자열 하나(`"price"`)로, 레이어 안에 `y`·`type`·`color`를 바로 적어도 된다 |
| x범위 | `x_range`에 날짜 문자열이나 `"2026-01-01 ~ 2026-02-01"`. 시간 축에 epoch 초·밀리초를 주면 데이터 범위를 보고 단위를 맞춘다. 임베드 이미지의 `x0`/`x1`도 같다 |
| 그 밖 | `size: "800x400"`, `width: "800px"`, 64~8192px 밖은 잘라 맞춘다. 필드 이름 오타(`titel`)는 고치고 모르는 필드는 무시한다 |

등록한 차트(`POST /api/v1/charts`)는 맞춘 명세를 저장하므로, 나중에 `GET /api/v1/charts/{id}`로 정확한 명세를 볼 수 있다.

---

## 어떻게 왜곡 없이 그리나

### 1. 픽셀 경계 = 집계 경계

선 차트에서 한 픽셀 열에 보이는 것은 그 열에 들어온 점들의 **첫 점, 최솟값, 최댓값, 끝 점**뿐이다. 이 네 점만 남겨 그리면 모든 점을 그린 그림과 같다. 단, 집계 구간의 경계가 픽셀 경계와 정확히 맞아야 한다 (M4, Jugel et al., PVLDB 2014).

WebchartAPI는 x 전체를 2<sup>L</sup>칸으로 나눈 격자 하나를 모든 곳(피라미드, 타일, 정적 이미지)에서 같이 쓴다. 줌 z의 타일은 레벨 z + log2(타일 px)의 칸을 그대로 픽셀 열로 쓰므로 경계가 항상 맞는다.

### 2. 합쳐도 정확한 집계 (BucketStats)

칸마다 `개수, 합, 첫 점, 끝 점, 최솟값(+x), 최댓값(+x), 결측 위치`를 저장한다. 두 칸을 합친 결과가 두 칸의 원본을 한 번에 집계한 결과와 같아서 다음이 모두 가능하다.

- 세밀한 레벨을 2칸씩 합쳐 위 레벨을 만든다 (피라미드)
- 실시간으로 들어온 행을 다시 집계하지 않고 기존 칸에 더한다
- 저장 구조 하나로 모든 차트 종류를 만든다

### 3. 요청마다 가장 싼 정확한 경로

```mermaid
flowchart LR
    Q["요청<br/>(타일 · 정적 이미지)"] --> S{경로 선택}
    S -- "격자가 피라미드 레벨과 맞음<br/>(타일은 항상)" --> P["피라미드<br/>.npy mmap"]
    S -- "원본이 예산 안" --> R["원본 Parquet<br/>zone map 범위 읽기"]
    S -- "그 외" --> G["피라미드 재묶기<br/>+ 경계 칸만 원본"]
    P --> J["투영<br/>M4 · 밴드 · 막대 · 캔들 · 밀도"]
    R --> J
    G --> J
    J --> D["matplotlib 그리기<br/>(프로세스 풀)"]
    D --> C[("캐시<br/>메모리 → Redis")]
    C --> O["PNG · WebSocket 타일"]
```

| 저장 계층 | 내용 |
|---|---|
| 원본 | x축으로 정렬한 Parquet (131,072행 단위). 단위마다 x 범위를 기억해 필요한 부분만 읽는다 |
| 피라미드 | 레벨별 `.npy` 배열을 mmap으로 연다. OS 페이지 캐시가 그대로 메모리 계층이 된다 |
| L1 / L2 캐시 | 프로세스 메모리 LRU → Redis. 실시간 추가가 닿지 않은 타일은 캐시를 계속 쓴다 |

코드 구조와 설계 근거, 측정 기록은 [docs/improvement-plan.md](docs/improvement-plan.md)에 있다.

---

## 성능

시리즈 2개, 캐시 없이 처음 그릴 때. 2,000만·1억 행은 개발 장비(16코어, 다른 서비스와 함께 써서 시간 편차가 크다), 10억 행은 클라우드 VM(GCP n2-highmem-32: vCPU 32 = 16코어, RAM 256GB, 로컬 NVMe)에서 쟀다.

| 단계 | 2,000만 행 | 1억 행 | 10억 행 |
|---|---:|---:|---:|
| 인제스트, x로 정렬된 원본 | 0.65s | 3.0s | 88s (쓰기 스레드 1개) |
| 인제스트, 뒤섞인 원본 (바깥 정렬) | — | — | 7분 17초 |
| 인제스트 최대 메모리, 정렬된 원본 | 0.7GB 이하 | 0.7GB 이하 | 0.27GB (쓰기 스레드 1개) |
| 피라미드 빌드 | 4.6s (550MB) | 19s (1.8GB) | 188s (3.5GB) |
| 피라미드를 만드는 동안 첫 화면 | — | 3.6s (8%, 1초마다 이어서) | — |
| 타일 1장, 전체 화면 (피라미드) | 0.05s | 0.03s | 0.05s |
| 타일 1장, 깊은 줌 (원본 범위 읽기) | 0.04s | 0.05s | 0.32s |
| 정적 이미지, 전체 범위 | 1.1s (원본) | 0.23s (피라미드) / 5.5s (원본) | 0.34s (피라미드) / 112s (원본) |
| 타일 64장 한 화면 (그리기 프로세스 8) | 0.20s | 0.19s | 0.26s |

- 데이터가 10배 커져도 피라미드 타일은 거의 그대로다. 전체 화면은 피라미드에서, 깊은 줌은 보이는 구간의 원본만 읽어서 그리기 때문이다. 정적 이미지는 두 경로 모두 exact다.
- 인제스트는 원본을 배치로 하나씩 읽어 128MB 파일 단위로 여러 스레드가 나눠 쓰므로 메모리가 원본 크기와 무관하다 (쓰기 스레드 4개: 3천만 행 0.64GB, 1억 행 0.69GB). 10억 행에서 이전 방식(Dask)은 같은 VM에서 75.7초·17.2GB였다. 10억 행 값은 쓰기 스레드가 하나일 때 쟀다. 개발 장비 1억 행에서는 스레드 4개가 1.8배 빨랐다 (4.3s → 2.35s). 뒤섞인 원본은 정렬 단계가 `INGEST_SORT_MEMORY_BYTES`(1GB)의 약 2~3배를 쓴다.
- 깊은 줌 타일 시간에는 그리기 프로세스가 처음 원본을 열 때 zone map을 만드는 시간이 들어 있다 (10억 행 약 0.2초, 프로세스마다 한 번).
- 10억 행은 변환본과 피라미드로 디스크 22GB를 썼고, 뒤섞인 원본을 정렬하는 동안에는 원본과 임시 파일까지 최대 61GB를 썼다.

**동시 사용자** (10억 행, 같은 VM에서 서버·Redis·클라이언트를 함께 돌렸다). 설정마다 서버를 새로 띄우고 곧바로 부하를 걸었다. 클라이언트마다 줌인·줌아웃·이동 중 하나를 하고 0.2~1초 쉰다. 프레임 절반 뒤에는 호버도 보낸다. "보이는 타일"은 viewport를 보낸 때부터 화면에 보이는 타일을 모두 받을 때까지(사용자가 기다리는 시간), "프레임"은 양옆 프리페치 타일까지 받을 때까지다.

| 동시 사용자 | uvicorn 워커 | 초당 프레임 | 보이는 타일 p50 / p95 / p99 | 프레임 p95 | 첫 프레임 최대 | 호버 p50 / p95 |
|---:|---:|---:|---:|---:|---:|---:|
| 16 | 1 | 25 | 3 / 47 / 83ms | 88ms | 90ms | 16 / 21ms |
| 64 | 1 | 96 | 3 / 61 / 130ms | 251ms | 185ms | 19 / 36ms |
| 128 | 1 | 122 | 6 / 86 / 202ms | 1.4s | 409ms | 26 / 55ms |
| 64 | 4 (그리기 프로세스 4개씩) | 99 | 3 / 64 / 138ms | 138ms | 69ms | 16 / 24ms |
| 128 | 4 (그리기 프로세스 4개씩) | 176 | 3 / 103 / 197ms | 833ms | 136ms | 18 / 33ms |

- 모든 프레임이 exact였다. 타일 캐시 적중률은 약 91%였다.
- v0.2.0의 같은 측정: 64명·워커 1개에서 초당 50프레임, 프레임 p50 342ms·p95 1.4s. 새로 띄운 서버의 첫 프레임은 최대 9.3초(워커 4개는 16.6초)였다.
- 그리기가 포화되면 보이는 타일을 프리페치보다 먼저 그린다. 그래서 128명·워커 1개에서 프레임 p95는 1.4초여도 보이는 타일은 p95 86ms다.
- 128명·워커 1개에서는 세션 생성 요청 29개가 서버 오류로 실패했다. redis-py 8부터 연결 풀 기본 상한이 100이고 넘으면 바로 실패하기 때문이었다. 이제 상한을 넘으면 빈 연결을 기다린다 (같은 redis-py 8로 128명·300명 모두 오류 0).
- 32명이 10분 동안 3만 프레임을 받는 사이 서버 익명 메모리(힙)는 1.9GB에서 더 늘지 않았다. RSS에는 mmap한 Parquet·피라미드 페이지가 들어가 읽을수록 커진다(최대 19GB).
- 사용자가 많으면 워커를 늘린다. 워커끼리는 Redis로 타일 캐시와 실시간 추가 알림을 나눈다.

1억 행에서 휠 줌·드래그를 2.8초 동안 40번(viewport 요청 72개) 몰아 보내도, 중간 프레임은 모두 취소되고 마지막 입력 0.26초 뒤에 최종 화면이 왔다. 측정 스크립트는 [`scripts/bench/`](scripts/bench/)에 있다 (`bench_pipeline.py`: 단계별 시간·메모리, `bench_load.py`: 동시 사용자).

---

## 여러 사용자에게 서비스하기

키를 발급해 여러 고객(테넌트)이 한 서버를 나눠 쓰게 할 수 있다.

```bash
# 운영자 키(WEBCHART_API_KEYS)로 고객 키를 발급한다. key는 이 응답에서만 보인다
curl -X POST http://localhost:8000/api/v1/admin/keys -H 'X-API-Key: <운영자 키>' \
     -H 'Content-Type: application/json' \
     -d '{"name": "acme 대시보드", "tenant": "acme", "role": "write", "expires_in_days": 365}'
# {"key": "wck_…", "key_id": "key_…", "tenant": "acme", "role": "write", …}

# 서버 없이 터미널에서도 된다 (Docker: docker compose exec api python -m webchart.cli …)
python -m webchart.cli keys create --name "acme 대시보드" --tenant acme --role write --days 365
python -m webchart.cli keys list
python -m webchart.cli keys revoke key_…
```

- **역할**: `read`(조회·렌더·세션) < `write`(+ 업로드·연결·행 추가·삭제·임베드 토큰) < `admin`(+ 키 관리, 모든 테넌트).
- **테넌트 분리**: 데이터셋은 만든 키의 테넌트가 소유한다. 다른 테넌트에게는 데이터셋·차트·세션이 없는 것처럼 404다. 운영자 키와 admin 키는 모두 본다. 운영자는 `?tenant=acme`로 고객 대신 데이터셋을 만들 수 있다.
- **폐기·만료**: 폐기하면 모든 워커에서 다음 요청부터 막히고, 그 키로 연 WebSocket도 끊긴다. 키는 키마다 분당 요청 상한(`rate_limit_per_minute`)을 둘 수 있다.
- **저장**: 키 원본은 저장하지 않는다. `DATA_DIR/auth/`에 SHA-256 해시만 둔다. 키를 한 번이라도 발급하면 운영자 키가 없어도 인증이 켜진다.
- **임베드 토큰**: 차트 하나만 보는 토큰이다. 만료(기본 30일), 허용 출처, 이미지 전용(`"interactive": false`)을 정할 수 있고 `DELETE /api/v1/embed-tokens/{token_id}`로 하나씩 폐기한다. 허용 출처를 정하면 iframe 페이지가 `frame-ancestors`로 다른 사이트 안에서는 열리지 않는다.
- `GET /api/v1/auth/me`: 지금 키의 테넌트·역할·만료.

## API

<details>
<summary><b>데이터셋</b></summary>

| Method | Endpoint | 설명 |
|---|---|---|
| POST | `/api/v1/datasets/upload` | 파일 업로드. 정렬된 Parquet으로 변환 (백그라운드). 인제스트 옵션은 폼 필드나 `options` JSON |
| POST | `/api/v1/datasets/connect` | 원격 소스: S3, HTTP, FTP, SFTP, SMB, ClickHouse, 로컬 파일(운영자만). 인제스트 옵션은 `options`에 |
| GET | `/api/v1/datasets`, `/{id}`, `/{id}/schema`, `/{id}/preview` | 조회 |
| POST | `/api/v1/datasets/{id}/pyramid` | 피라미드 빌드 (500만 행 이상은 인제스트 뒤 정렬 컬럼에 자동) |
| POST | `/api/v1/datasets/{id}/rows` | 실시간 추가 `{"columns": {"ts": [...], "temp": [...]}}` |
| DELETE | `/api/v1/datasets/{id}` | 삭제 (캐시·세션도 정리) |

</details>

<details>
<summary><b>차트 · 임베드</b></summary>

| Method | Endpoint | 설명 |
|---|---|---|
| POST | `/api/v1/charts/render` | 이미지 한 장. 헤더 `X-Webchart-Exact`, `X-Webchart-Source`, `X-Data-Points`, `X-Webchart-Notes`(명세를 고쳤으면) |
| POST | `/api/v1/charts/resolve` | 그리지 않고 데이터셋에 맞춘 명세와 `notes`만 |
| POST | `/api/v1/charts` | 차트 등록 → `chart_id`(맞춘 명세의 내용 해시), `notes` |
| POST | `/api/v1/charts/{id}/embed-tokens` | 임베드 토큰 발급 → `<iframe>`·`<img>` 태그와 URL (write) |
| GET / DELETE | `/api/v1/embed-tokens`, `/{token_id}` | 임베드 토큰 목록 / 폐기 |
| GET | `/embed/{id}?token=` | iframe용 인터랙티브 차트 페이지 |
| GET | `/api/v1/charts/{id}/image.png?x0&x1&w&h&token=` | `<img src>`용. ETag/304 |
| GET | `/api/v1/charts/{id}/tiles/{z}/{i}@{dpr}x.png?token=` | XYZ 타일 (CDN 캐시 가능) |

이미지·타일·iframe은 API 키 헤더 또는 임베드 토큰(`?token=`)으로 연다. 토큰 URL 응답은 공유 캐시에 둘 수 있고(`public`), 키 헤더로 받은 응답은 `private`이다.

</details>

<details>
<summary><b>키 관리 (admin)</b></summary>

| Method | Endpoint | 설명 |
|---|---|---|
| POST | `/api/v1/admin/keys` | 키 발급 `{name, tenant?, role, expires_in_days?, rate_limit_per_minute?}` |
| GET | `/api/v1/admin/keys?tenant=`, `/{key_id}` | 목록·조회 (해시·원본은 나오지 않는다) |
| DELETE | `/api/v1/admin/keys/{key_id}` | 폐기 |
| GET | `/api/v1/auth/me` | 지금 키의 테넌트·역할 (모든 키) |

</details>

<details>
<summary><b>인터랙티브 세션 (WebSocket v2)</b></summary>

`POST /api/v1/sessions` → `WS /api/v1/ws/{session_id}`

| 클라이언트 → 서버 | 서버 → 클라이언트 |
|---|---|
| `viewport {req_id, x_range, zoom?, width_px, height_px, dpr}` | 이전 프레임 취소 → `frame_begin`(타일 목록, 축별 y범위, x·y 눈금) → 타일(보이는 것부터) → `frame_end` |
| `hover {req_id, pixel_x}` | `crosshair`: 시리즈마다 가장 가까운 원본 값 |
| `select {req_id, x_range}` | `range_stats`: 구간 count / min / max / mean / first / last (정확) |
| `ping` | `pong` |

- 피라미드를 만드는 중이면 `frame_end`에 `partial: true`와 `progress`(0~1)가 붙는다. 서버는 빌드가 진행되는 대로 아직 덜 그린 타일을 같은 `req_id`로 다시 보내고 `frame_end`를 또 보낸다. `partial: false`인 `frame_end`가 그 프레임의 마지막이다.
- 데이터가 추가되면 `data_appended`(바뀐 x 구간)가 온다. 워커가 여러 개여도 Redis pub/sub으로 모두 받는다.
- 타일 바이너리 헤더(13바이트, big-endian): `[magic 0x57][version 2][req_id u32][zoom u8][index u32][dpr u8][format u8]` + PNG

</details>

<details>
<summary><b>운영</b></summary>

| Endpoint | 설명 |
|---|---|
| `/health` | 상태 |
| `/metrics` | Prometheus 형식: 캐시 적중(L1/L2), 렌더 지연, 경로별 exact 비율 |
| `/docs` | OpenAPI 문서 (FastAPI) |

</details>

---

## 설정

모든 설정은 `WEBCHART_` 접두사 환경변수로 바꾼다. 전체 목록은 [src/webchart/config.py](src/webchart/config.py)에 있다.

<details>
<summary>자주 바꾸는 설정</summary>

| 변수 | 기본값 | 설명 |
|---|---|---|
| `REDIS_URL` | `redis://localhost:6379/0` | 캐시·세션 |
| `DATA_DIR` | `/data/webchart` | 데이터 저장 경로 |
| `API_KEYS` | 비움 | 운영자 키 목록 (JSON 배열, 모든 테넌트·키 관리). **이것도 비고 발급한 키도 없으면 인증이 꺼진다 (개발용)** |
| `EMBED_LEGACY_TOKENS` | `false` | v0.3까지의 임베드 토큰(차트 ID의 HMAC, 만료·폐기 없음)을 계속 받을지 |
| `EMBED_SECRET` | 비움 | 이전 방식 임베드 토큰의 HMAC 비밀값. 비우면 `API_KEYS`에서 만든다 |
| `CORS_ALLOW_ORIGINS` | `["http://localhost:3000"]` | 허용할 브라우저 출처 |
| `RATE_LIMIT_PER_MINUTE` | 120 | API 키(없으면 IP)별 분당 요청 수. 발급 키는 키마다 바꿀 수 있다 |
| `TILE_SIZE` | 512 | 타일 px (2의 거듭제곱) |
| `PAINT_PROCESSES` | `min(8, CPU/2)` | 타일을 읽고·집계하고·그리는 프로세스 수 (0이면 서버 프로세스의 스레드) |
| `RENDER_POOL_SIZE` | 8 | 동시에 그리는 타일 수 (`PAINT_PROCESSES`보다 작으면 그 값을 쓴다) |
| `INTERACTIVE_POOL_SIZE` | 4 | 프레임 계획·호버·구간 통계 스레드 수 (타일 렌더와 따로 둔다) |
| `SLOW_FRAME_LOG_MS` | 2000 | WS 프레임이 이보다 오래 걸리면 단계별 시간을 경고 로그로 남긴다 (0이면 끔) |
| `TILE_MEMORY_CACHE_BYTES` | 512MB | 메모리 타일 캐시 상한 |
| `PYRAMID_MAX_LEVEL` / `PYRAMID_MAX_BYTES` | 24 / 4GB | 피라미드 깊이·크기 상한 |
| `EXACT_RAW_ROW_BUDGET` | 20,000,000 | 정적 이미지에서 원본을 직접 읽을 행 수 상한 |
| `PYRAMID_AUTO_MIN_ROWS` | 5,000,000 | 이 행 수 이상이면 인제스트 뒤 피라미드를 자동으로 만든다 (0이면 끔) |
| `PYRAMID_BUILD_PROCESS` | `true` | 피라미드를 별도 프로세스에서 만든다 (빌드 중 서버 메모리가 늘지 않는다) |
| `INGEST_SORT_MEMORY_BYTES` | 1GB | 정렬 안 된 원본을 정렬할 때 메모리에 올리는 단위. 최대 메모리는 약 3배 |
| `INGEST_WRITE_THREADS` | `min(4, CPU)` | 인제스트에서 Parquet 파일을 동시에 쓰는 스레드 수. 메모리 ≈ (이 값 + 1) × 128MB |
| `REDIS_MAX_CONNECTIONS` / `REDIS_POOL_TIMEOUT_S` | 256 / 10 | 워커마다 Redis 연결 상한. 넘으면 빈 연결을 기다린다 |
| `MAX_UPLOAD_SIZE` | 10GB | 업로드·원격 다운로드 크기 상한 |
| `BLOCK_PRIVATE_EGRESS` | `true` | 원격 커넥터가 사설·루프백 주소에 접속하지 못하게 막는다 |
| `LOCAL_INGEST_ROOT` | 비움 | `file://` 인제스트가 읽을 수 있는 디렉터리. 비우면 거부 |
| `CONNECTOR_TIMEOUT` | 300 | 원격 다운로드·쿼리 제한 시간 (초) |
| `LIVE_EVENTS` | `redis` | 실시간 추가 알림을 워커끼리 나누는 방법 (`redis` 또는 `local`) |
| `TILE_CACHE_TTL` / `SESSION_TTL` | 3600 / 900 | Redis 타일·세션 유지 시간 (초) |

</details>

---

## 보안

공개된 곳에 띄우기 전에 확인할 것.

- **인증을 켠다.** 운영자 키(`WEBCHART_API_KEYS`)도 발급한 키도 없으면 누구나 업로드·조회·삭제할 수 있고, 세션 ID만 알면 남의 세션도 열 수 있다.
- **고객에게는 운영자 키 대신 발급 키를 준다.** 발급 키는 자기 테넌트의 데이터만 보고, 역할·만료·폐기가 있다 ([여러 사용자에게 서비스하기](#여러-사용자에게-서비스하기)).
- **페이지에 넣는 차트는 임베드 토큰으로 연다.** API 키를 브라우저 코드에 넣지 않는다. 토큰 URL을 아는 사람은 그 차트 하나를 볼 수 있으므로 만료를 두고, 필요 없어지면 폐기한다. 허용 출처는 iframe을 다른 사이트에 넣는 것을 브라우저가 막는 장치이고, URL을 직접 여는 것까지 막지는 못한다.
- **원격 커넥터는 서버가 대신 외부에 접속하는 기능이다.**
  - 사설·루프백·링크로컬 주소는 기본으로 막는다(`BLOCK_PRIVATE_EGRESS`). 내부 MinIO처럼 의도한 경우에만 끈다.
  - 모든 원격 커넥터(HTTP·FTP·SFTP·S3 사용자 엔드포인트·SMB·ClickHouse)는 검사를 통과한 IP로만 접속한다(DNS 리바인딩 방지). 원래 이름은 Host 헤더, TLS 인증서 검사, SSH 호스트 키, S3 서명, SMB 인증 대상(SPN)에 그대로 쓴다. 사설 CA를 쓰는 https S3 엔드포인트는 `AWS_CA_BUNDLE`로 CA를 지정한다.
  - 받은 양이 `MAX_UPLOAD_SIZE`를 넘는 순간 끊는다. 원격이 알려 주는 크기를 믿지 않는다.
  - 다른 호스트로 리다이렉트되면 인증 헤더를 보내지 않는다. FTP 데이터 연결은 PASV 응답의 주소가 아니라 접속한 서버로 연다. SMB는 가드가 켜져 있으면 다른 서버로 가는 DFS 참조에서 파일을 받지 않는다.
- **`file://` 인제스트**는 `LOCAL_INGEST_ROOT` 안만 읽고 (기본 꺼짐), 모든 테넌트가 같이 쓰는 서버 자원이라 운영자·admin 키만 쓸 수 있다.
- **브라우저 WebSocket**은 헤더를 붙일 수 없어 API 키를 `?api_key=` 쿼리로도 받는다. 프록시·접근 로그에 남을 수 있으니 공개 환경에서는 로그에서 쿼리를 지우거나 수명이 짧은 키를 쓴다.
- **v0.3까지의 임베드 URL**(차트 ID의 HMAC 토큰)은 만료·폐기가 없어 기본으로 받지 않는다. 이미 페이지에 넣은 URL을 살려야 하면 `EMBED_LEGACY_TOKENS=true`로 켜고 새 임베드 토큰으로 옮긴다.

보안 문제를 발견하면 공개 이슈 대신 저장소 관리자에게 먼저 알려 주면 좋겠다.

---

## 개발

```bash
pip install -e ".[dev]"
pytest tests/                       # 오라클 포함 (tests/oracle/)
ruff check src/ tests/ scripts/ && mypy --strict src/webchart/domain
```

- `tests/oracle/`는 합성 데이터(스파이크, 결측, 불규칙 간격, 여러 시리즈, 시간축, 실시간 추가)로 서버 결과를 원본 전체 렌더와 비교한다.
- 렌더 경로(집계·투영·그리기)를 바꾸면 오라클을 꼭 돌린다. 근사가 생기면 응답에 `exact=false`로 드러나야 한다.
- 주석·docstring은 한국어, 식별자는 영어다. 이름에 단위를 붙이고(`width_px`, `x_ns`), 범위는 반열린 구간 `[start, end)`로 쓴다. 자세한 규칙은 계획 문서 6장에 있다.
- `domain/`은 numpy만 쓰고 `mypy --strict`를 통과해야 한다.
- README 이미지는 [`scripts/readme/make_assets.py`](scripts/readme/make_assets.py)가 합성 데이터로 실제 서버를 돌려 만든다. 렌더가 바뀌면 다시 만든다.

### 커넥터 통합 테스트

원격 커넥터(HTTP·S3·FTP·SFTP·SMB·ClickHouse)를 Docker로 띄운 실제 서버에 붙여 본다. 평소 `pytest tests/`에서는 건너뛴다.

```bash
pip install -e ".[dev,connectors]"
docker compose -f docker-compose.integration.yml up -d --wait   # 127.0.0.1의 29xxx 포트를 쓴다
WEBCHART_INTEGRATION=1 pytest tests/integration -q
docker compose -f docker-compose.integration.yml down -v
```

- 서버가 루프백에 있어 테스트는 SSRF 가드를 끄고 돌린다. 가드를 켠 채 검사한 IP로만 접속하는지(Host 헤더, TLS SNI, SSH 호스트 키, S3 서명, SMB 인증 대상)는 `test_egress_pinning.py`가 따로 본다.
- 커넥터를 고치면 이 테스트를 돌린다. CI에서는 `integration` 작업이 돌린다.

---

## 라이선스

[MIT](LICENSE). 상업적 이용을 포함해 자유롭게 쓰고 고치고 배포할 수 있다. 복사본에는 저작권·라이선스 문구를 남겨야 한다.

포크하거나 일부를 가져다 쓸 때 이 저장소(https://github.com/azxcv24/WebchartAPI)를 출처로 밝혀 주면 고맙겠다. 라이선스 의무가 아니라 부탁이다.

### 함께 쓰는 오픈소스와 참고한 연구

| 프로젝트 | 쓰는 곳 | 라이선스 |
|---|---|---|
| [FastAPI](https://github.com/fastapi/fastapi), [Starlette](https://github.com/encode/starlette), [Pydantic](https://github.com/pydantic/pydantic), [Uvicorn](https://github.com/encode/uvicorn) | API 서버, WebSocket, 설정 | MIT / BSD-3-Clause |
| [Apache Arrow (pyarrow)](https://github.com/apache/arrow) | Parquet 범위 읽기, 스트리밍 인제스트 | Apache-2.0 |
| [NumPy](https://github.com/numpy/numpy), [pandas](https://github.com/pandas-dev/pandas) | 집계, 시간 문자열 파싱 | BSD-3-Clause |
| [Matplotlib](https://github.com/matplotlib/matplotlib), [Pillow](https://github.com/python-pillow/Pillow) | 그리기, PNG 인코딩 | Matplotlib License / MIT-CMU |
| [redis-py](https://github.com/redis/redis-py), [HTTPX](https://github.com/encode/httpx) | 캐시·세션, HTTP 커넥터 | MIT / BSD-3-Clause |

- **M4 집계**: U. Jugel, Z. Jerzak, G. Hackenbroich, V. Markl, "M4: A Visualization-Oriented Time Series Data Aggregation", *PVLDB* 7(10), 2014.
- **밀도 정규화(eq_hist)**는 [Datashader](https://github.com/holoviz/datashader)의 방식을 참고했다.
