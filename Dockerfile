# --- Build stage ------------------------------------------------------------
FROM python:3.11-slim AS builder

WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# 원격 커넥터 드라이버(S3, FTP, SFTP, SMB, ClickHouse)까지 넣는다. 빼려면 --build-arg EXTRAS=
ARG EXTRAS=connectors

COPY pyproject.toml README.md LICENSE ./
COPY src/ src/
RUN pip install --no-cache-dir --prefix=/install ".${EXTRAS:+[$EXTRAS]}"

# --- Runtime stage ----------------------------------------------------------
FROM python:3.11-slim

WORKDIR /app

# fonts-nanum: 차트 제목·축·범례의 한글 (기본 글꼴 DejaVu Sans에 없다)
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    fonts-nanum \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system webchart \
    && useradd --system --gid webchart --home /app --shell /usr/sbin/nologin webchart \
    && mkdir -p /data/webchart/uploads /data/webchart/datasets \
    && chown -R webchart:webchart /app /data/webchart

COPY --from=builder /install /usr/local

USER webchart

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/health || exit 1

# --ws-per-message-deflate false: 타일은 이미 압축된 PNG라 WebSocket 압축은 CPU만 쓴다
# (64명 부하에서 이벤트 루프 시간의 39%가 이 압축이었다).
CMD ["uvicorn", "webchart.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--ws-per-message-deflate", "false"]
