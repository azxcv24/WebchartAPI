"""동시 사용자 부하 테스트: WebSocket 클라이언트 N개가 줌·패닝·호버를 반복한다.

서버는 따로 띄워 둔다 (uvicorn 워커 수, 그리기 프로세스 수는 서버 설정을 따른다).
클라이언트는 사람처럼 움직인다. 프레임이 끝나면 잠시 쉬었다가(think time) 다음 동작을 한다.
- 줌인 / 줌아웃 / 패닝 중 하나를 고른다 (줌인은 데이터 한 점을 향해 2배씩)
- 절반은 프레임 뒤에 호버를 보내 원본 값 응답을 기다린다

측정
- 프레임 지연: viewport를 보낸 때부터 frame_end를 받을 때까지 (타일 전부 포함)
- 호버 지연: hover를 보낸 때부터 crosshair를 받을 때까지
- 초당 프레임, 서버 캐시 적중률, 오류 코드별 수
- 서버 메모리: --server-pid를 주면 그 프로세스와 자식 전체의 RSS를 1초마다 재서
  시작·최대·끝을 낸다 (오래 돌려 메모리가 계속 느는지 본다)

사용법:
    python scripts/bench/bench_load.py --server http://localhost:8000 --dataset <id> \\
        --clients 20 --duration 300 --server-pid <uvicorn pid>
"""

import argparse
import asyncio
import json
import os
import random
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import httpx
import numpy as np
import websockets

WIDTH_PX, HEIGHT_PX = 1200, 600
MAX_ZOOM_STEPS = 18  # 전체 화면에서 2^18배까지 줌인한다


@dataclass
class Stats:
    frame_ms: list[float] = field(default_factory=list)
    hover_ms: list[float] = field(default_factory=list)
    tiles: int = 0
    cached: int = 0
    inexact_frames: int = 0
    errors: Counter = field(default_factory=Counter)


async def run_client(
    index: int, args: argparse.Namespace, domain: tuple[float, float], stats: Stats, stop: float
) -> None:
    rng = random.Random(args.seed + index)
    headers = {"X-API-Key": args.api_key} if args.api_key else {}
    spec = {
        "dataset_id": args.dataset,
        "x_axis": {"column": args.x_column},
        "y_columns": args.y_columns,
    }
    async with httpx.AsyncClient(base_url=args.server, headers=headers, timeout=60) as http:
        created = await http.post(
            "/api/v1/sessions",
            json={
                "dataset_id": args.dataset,
                "chart_config": spec,
                "viewport": {"x_range": list(domain), "zoom": 0},
            },
        )
        created.raise_for_status()
        session_id = created.json()["session_id"]

    url = args.server.replace("http", "ws", 1) + f"/api/v1/ws/{session_id}"
    if args.api_key:
        url += f"?api_key={args.api_key}"
    async with websockets.connect(url, max_size=None) as socket:
        req_id = 0
        start, end = domain
        target = rng.uniform(*domain)  # 줌인할 지점
        while time.monotonic() < stop:
            req_id += 1
            sent_at = time.monotonic()
            await socket.send(
                json.dumps(
                    {
                        "type": "viewport",
                        "req_id": req_id,
                        "x_range": [start, end],
                        "width_px": WIDTH_PX,
                        "height_px": HEIGHT_PX,
                    }
                )  # fmt: skip
            )
            outcome = await _wait_for(socket, req_id, ("frame_end", "error"), stats)
            if outcome is None:
                break
            if outcome["type"] == "error":
                stats.errors[outcome["code"]] += 1
                await asyncio.sleep(1.0)
                continue
            stats.frame_ms.append((time.monotonic() - sent_at) * 1000)
            stats.inexact_frames += not outcome["exact"]

            if rng.random() < 0.5:
                req_id += 1
                sent_at = time.monotonic()
                pixel_x = rng.uniform(0, WIDTH_PX)
                hover = {"type": "hover", "req_id": req_id, "pixel_x": pixel_x,
                         "pixel_y": HEIGHT_PX / 2}  # fmt: skip
                await socket.send(json.dumps(hover))
                reply = await _wait_for(socket, req_id, ("crosshair", "error"), stats)
                if reply is not None and reply["type"] == "crosshair":
                    stats.hover_ms.append((time.monotonic() - sent_at) * 1000)
                elif reply is not None:
                    stats.errors[reply["code"]] += 1

            start, end, target = _next_view(rng, domain, start, end, target)
            await asyncio.sleep(rng.uniform(args.think_min, args.think_max))


async def _wait_for(socket, req_id: int, kinds: tuple[str, ...], stats: Stats) -> dict | None:
    """req_id의 kinds 메시지가 올 때까지 받는다. 바이너리 타일은 세기만 한다."""
    while True:
        try:
            message = await asyncio.wait_for(socket.recv(), timeout=120)
        except (TimeoutError, websockets.ConnectionClosed) as error:
            stats.errors[type(error).__name__] += 1
            return None
        if isinstance(message, bytes):
            continue
        payload = json.loads(message)
        if payload.get("type") == "frame_end":
            stats.tiles += payload["sent"]
            stats.cached += payload["cached"]
        if payload.get("type") in kinds and payload.get("req_id") == req_id:
            return payload


def _next_view(rng: random.Random, domain, start: float, end: float, target: float):
    """줌인(2배) / 줌아웃(2배) / 패닝(화면 폭의 30%) 중 하나."""
    width = end - start
    full = domain[1] - domain[0]
    action = rng.choices(["in", "out", "pan"], weights=[5, 2, 3])[0]
    if action == "in" and width > full / 2**MAX_ZOOM_STEPS:
        width /= 2
        center = target
    elif action == "out" and width < full:
        width *= 2
        center = (start + end) / 2
    else:
        center = (start + end) / 2 + rng.choice([-0.3, 0.3]) * width
    if width >= full:  # 전체 화면으로 돌아오면 새 지점을 고른다
        target = rng.uniform(*domain)
        width = full
    center = min(max(center, domain[0] + width / 2), domain[1] - width / 2)
    return center - width / 2, center + width / 2, target


def process_tree_rss_mb(pid: int) -> tuple[float, float]:
    """pid와 모든 자손 프로세스의 (RSS, 익명 RSS) 합 (MB, 리눅스 /proc).

    RSS에는 mmap으로 연 Parquet·피라미드 파일 페이지가 들어가 데이터를 읽을수록 커진다
    (커널이 언제든 회수할 수 있다). 메모리 누수는 익명 RSS(힙)로 본다.
    """
    children: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = (entry / "stat").read_text().rsplit(")", 1)[1].split()
        except OSError:
            continue
        children.setdefault(int(fields[1]), []).append(int(entry.name))
    total_kb = anon_kb = 0
    stack = [pid]
    while stack:
        current = stack.pop()
        try:
            for line in Path(f"/proc/{current}/status").read_text().splitlines():
                if line.startswith("VmRSS:"):
                    total_kb += int(line.split()[1])
                elif line.startswith("RssAnon:"):
                    anon_kb += int(line.split()[1])
        except OSError:
            continue
        stack.extend(children.get(current, []))
    return total_kb / 1024, anon_kb / 1024


async def sample_memory(pid: int, samples: list[tuple[float, float, float]], stop: float) -> None:
    started = time.monotonic()
    while time.monotonic() < stop:
        samples.append((time.monotonic() - started, *process_tree_rss_mb(pid)))
        await asyncio.sleep(1.0)


def percentile(values: list[float], q: float) -> float:
    return float(np.percentile(values, q)) if values else float("nan")


async def main_async(args: argparse.Namespace) -> None:
    headers = {"X-API-Key": args.api_key} if args.api_key else {}
    async with httpx.AsyncClient(base_url=args.server, headers=headers, timeout=60) as http:
        meta = (await http.get(f"/api/v1/datasets/{args.dataset}")).raise_for_status().json()
    column = next(c for c in meta["columns"] if c["name"] == args.x_column)
    domain = (column["min_numeric"], column["max_numeric"])
    if not args.y_columns:
        args.y_columns = [c["name"] for c in meta["columns"]
                          if c["kind"] == "numeric" and c["name"] != args.x_column]  # fmt: skip

    stats = Stats()
    memory: list[tuple[float, float, float]] = []
    started = time.monotonic()
    stop = started + args.duration
    tasks = [run_client(i, args, domain, stats, stop) for i in range(args.clients)]
    if args.server_pid:
        tasks.append(sample_memory(args.server_pid, memory, stop))
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, Exception):
            stats.errors[f"client:{type(result).__name__}"] += 1
    elapsed = time.monotonic() - started
    print_report(args, meta, stats, memory, elapsed)


def print_report(args, meta, stats: Stats, memory, elapsed: float) -> None:
    frames = len(stats.frame_ms)
    print(f"\n### 부하 테스트: 클라이언트 {args.clients}개, {elapsed:.0f}초, "
          f"{meta['row_count']:,}행\n")  # fmt: skip
    print("| 항목 | 값 |")
    print("|---|---:|")
    print(f"| 프레임 | {frames:,} ({frames / elapsed:.1f}/s) |")
    for q in (50, 95, 99):
        print(f"| 프레임 지연 p{q} | {percentile(stats.frame_ms, q):,.0f} ms |")
    print(f"| 프레임 지연 최대 | {max(stats.frame_ms, default=float('nan')):,.0f} ms |")
    print(f"| 호버 지연 p50 / p95 | {percentile(stats.hover_ms, 50):,.0f} / "
          f"{percentile(stats.hover_ms, 95):,.0f} ms |")  # fmt: skip
    hit = stats.cached / stats.tiles if stats.tiles else 0.0
    print(f"| 타일 | {stats.tiles:,} (캐시 {hit:.0%}) |")
    print(f"| exact가 아닌 프레임 | {stats.inexact_frames} |")
    print(f"| 오류 | {dict(stats.errors) or '없음'} |")
    if memory:
        for label, column in (("RSS", 1), ("익명 RSS(힙)", 2)):
            values = [sample[column] for sample in memory]
            print(f"| 서버 {label} 시작 / 최대 / 끝 | {values[0]:,.0f} / {max(values):,.0f} / "
                  f"{values[-1]:,.0f} MB |")  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--server", default="http://localhost:8000")
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--x-column", default="x")
    parser.add_argument("--y-columns", nargs="*", default=None, help="기본: x를 뺀 수치 컬럼 전부")
    parser.add_argument("--clients", type=int, default=10)
    parser.add_argument("--duration", type=float, default=60.0, help="초")
    parser.add_argument("--think-min", type=float, default=0.2, help="다음 동작까지 쉬는 시간 (초)")
    parser.add_argument("--think-max", type=float, default=1.0)
    parser.add_argument("--server-pid", type=int, default=None)
    parser.add_argument("--api-key", default=os.environ.get("WEBCHART_BENCH_API_KEY"))
    parser.add_argument("--seed", type=int, default=0)
    asyncio.run(main_async(parser.parse_args()))


if __name__ == "__main__":
    main()
