"""ClickHouse 커넥터를 실제 서버에 붙여 질의 결과가 그대로 데이터셋이 되는지 본다."""

import time

import pandas as pd
import pytest

from webchart.core.errors import ConnectorError
from webchart.models.dataset import ColumnKind

from .harness import (
    CLICKHOUSE_TABLE,
    CONNECTOR_TIMEOUT_S,
    PASSWORD,
    USERNAME,
    clickhouse_spec,
    ingest,
    read_dataset,
)


async def test_table_becomes_dataset(seeded_clickhouse: pd.DataFrame):
    meta = await ingest(clickhouse_spec(options={"table": CLICKHOUSE_TABLE}))

    assert meta.row_count == len(seeded_clickhouse)
    assert meta.source_format == "clickhouse"
    columns = {column.name: column for column in meta.columns}
    assert list(columns) == ["x", "y", "label", "ts"]
    assert columns["ts"].kind == ColumnKind.TIME
    assert columns["x"].kind == ColumnKind.NUMERIC

    stored = read_dataset()
    assert stored["x"].tolist() == seeded_clickhouse["x"].tolist()
    assert stored["y"].tolist() == seeded_clickhouse["y"].tolist()
    assert stored["label"].astype(str).tolist() == seeded_clickhouse["label"].tolist()
    stored_ts = pd.to_datetime(stored["ts"], utc=True)
    assert stored_ts.tolist() == seeded_clickhouse["ts"].tolist()


async def test_query_result_becomes_dataset(seeded_clickhouse: pd.DataFrame):
    sql = (
        f"SELECT x, y * 2 AS y2, upper(label) AS label FROM {CLICKHOUSE_TABLE} "
        "WHERE x < 100 ORDER BY x"
    )
    meta = await ingest(clickhouse_spec(options={"query": sql}))

    expected = seeded_clickhouse[seeded_clickhouse["x"] < 100]
    assert meta.row_count == 100
    assert [column.name for column in meta.columns] == ["x", "y2", "label"]
    stored = read_dataset()
    assert stored["y2"].tolist() == (expected["y"] * 2).tolist()
    assert stored["label"].astype(str).tolist() == expected["label"].str.upper().tolist()


async def test_row_limit_fails_instead_of_truncating(seeded_clickhouse, tmp_data_dir):
    """결과가 limit을 넘으면 일부만 담긴 데이터셋을 만들지 않고 실패한다."""
    spec = clickhouse_spec(options={"table": CLICKHOUSE_TABLE, "limit": "10"})

    with pytest.raises(ConnectorError, match="Limit for result exceeded"):
        await ingest(spec)
    assert not (tmp_data_dir / "datasets" / "ds").exists()


async def test_wrong_password_fails_cleanly(seeded_clickhouse):
    spec = clickhouse_spec(
        credentials={"username": USERNAME, "password": "wrong-" + PASSWORD},
        options={"table": CLICKHOUSE_TABLE},
    )
    started = time.monotonic()

    with pytest.raises(ConnectorError, match="AUTHENTICATION_FAILED"):
        await ingest(spec)
    assert time.monotonic() - started < CONNECTOR_TIMEOUT_S


async def test_unknown_table_fails_cleanly(seeded_clickhouse):
    with pytest.raises(ConnectorError, match="ClickHouse query failed"):
        await ingest(clickhouse_spec(options={"table": "no_such_table"}))
