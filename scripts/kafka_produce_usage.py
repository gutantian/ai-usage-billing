"""Kafka 用量事件冒烟生产脚本。

向 ``billing-usage-events`` topic 灌入合成的用量事件 JSON，配合
``app.usage_consumer``（或直接 POST /v1/usage/events）做端到端冒烟验证。
默认模型 ``llama-3.1-70b-gpu`` 已在默认价目表中定价（token + GPU 秒）。

用法::

    uv run python scripts/kafka_produce_usage.py --count 100 \
        --bootstrap my-cluster-kafka-bootstrap.kafka.svc.cluster.local:9092

``confluent_kafka`` 在 ``produce_events`` 内懒加载：未安装该库时参数解析
（含 --help）照常可用。
"""

from __future__ import annotations

import argparse
import json
import os
import random
import sys
from datetime import datetime, timezone
from typing import Any

DEFAULT_BOOTSTRAP = "my-cluster-kafka-bootstrap.kafka.svc.cluster.local:9092"
DEFAULT_TOPIC = "billing-usage-events"
FLUSH_TIMEOUT_SECONDS = 30


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Produce synthetic usage events to the billing Kafka topic",
    )
    parser.add_argument("--count", type=int, default=100, help="number of events (default: 100)")
    parser.add_argument(
        "--bootstrap",
        default=os.getenv("KAFKA_BOOTSTRAP", DEFAULT_BOOTSTRAP),
        help="Kafka bootstrap servers (env: KAFKA_BOOTSTRAP)",
    )
    parser.add_argument(
        "--topic",
        default=os.getenv("KAFKA_TOPIC", DEFAULT_TOPIC),
        help="target topic (env: KAFKA_TOPIC)",
    )
    parser.add_argument(
        "--prefix",
        default="kafka-smoke",
        help="event_id prefix; ids are <prefix>-<seq> (default: kafka-smoke)",
    )
    parser.add_argument(
        "--model",
        default="llama-3.1-70b-gpu",
        help="model name; comma-separated list picks one at random per event",
    )
    parser.add_argument(
        "--gpu-seconds",
        type=int,
        default=42,
        help="gpu_seconds metered per event (default: 42)",
    )
    args = parser.parse_args(argv)
    if args.count <= 0:
        parser.error("--count must be a positive integer")
    if args.gpu_seconds < 0:
        parser.error("--gpu-seconds must be >= 0")
    return args


def build_events(
    count: int,
    *,
    prefix: str,
    models: list[str],
    gpu_seconds: int,
) -> list[dict[str, Any]]:
    """生成合成事件：``event_id = <prefix>-<序号>``，token 数值为随机小量。"""
    events: list[dict[str, Any]] = []
    for seq in range(1, count + 1):
        events.append(
            {
                "event_id": f"{prefix}-{seq}",
                "model": random.choice(models),
                "input_tokens": random.randint(50, 4000),
                "output_tokens": random.randint(20, 1500),
                "gpu_seconds": gpu_seconds,
                "occurred_at": datetime.now(timezone.utc).isoformat(),
            }
        )
    return events


def produce_events(
    events: list[dict[str, Any]],
    *,
    bootstrap: str,
    topic: str,
) -> dict[str, int]:
    """逐条 produce 并同步 flush，返回投递统计（ok/failed/pending）。"""
    try:
        from confluent_kafka import Producer  # 懒加载
    except ImportError as exc:
        raise SystemExit(
            "confluent-kafka is required: uv pip install 'confluent-kafka>=2.3' "
            "(pyproject optional extra: kafka)"
        ) from exc

    producer = Producer({"bootstrap.servers": bootstrap})
    stats = {"ok": 0, "failed": 0, "pending": 0}

    def _on_delivery(err: Any, _msg: Any) -> None:
        if err is not None:
            stats["failed"] += 1
            print(f"delivery failed: {err}", file=sys.stderr)
        else:
            stats["ok"] += 1

    for event in events:
        producer.produce(
            topic,
            key=event["event_id"],
            value=json.dumps(event, ensure_ascii=False).encode("utf-8"),
            callback=_on_delivery,
        )
    stats["pending"] = producer.flush(FLUSH_TIMEOUT_SECONDS)
    return stats


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    models = [name.strip() for name in args.model.split(",") if name.strip()]
    if not models:
        print("--model must name at least one model", file=sys.stderr)
        return 2
    events = build_events(
        args.count,
        prefix=args.prefix,
        models=models,
        gpu_seconds=args.gpu_seconds,
    )
    stats = produce_events(events, bootstrap=args.bootstrap, topic=args.topic)

    print(f"produced {len(events)} events to topic={args.topic!r} bootstrap={args.bootstrap!r}")
    print(f"acknowledged: ok={stats['ok']} failed={stats['failed']} pending={stats['pending']}")
    if events:
        print(f"event_id range: {events[0]['event_id']} .. {events[-1]['event_id']}")
        print(f"sample: {json.dumps(events[0], ensure_ascii=False)}")
    if stats["ok"] == len(events) and stats["failed"] == 0 and stats["pending"] == 0:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
