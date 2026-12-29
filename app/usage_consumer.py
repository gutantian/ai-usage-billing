"""Kafka 用量事件消费者 -> 计费服务入账。

消费 topic ``billing-usage-events`` 中的原始用量事件 JSON，攒批转发到计费服务的
``POST /v1/usage/events``；服务端按 ``(tenant_id, event_id)`` 幂等去重，本消费者
**成功投递后才提交 Kafka 偏移**（at-least-once：不丢事件、不重复扣费）。

用法（需安装 ``confluent-kafka>=2.3``，即 pyproject 的 optional extra ``kafka``）::

    BILLING_API_KEY=sk_bill_xxx python -m app.usage_consumer

配置（环境变量，均有默认值；``BILLING_API_KEY`` 运行时必填）：

- ``BILLING_BASE_URL``  计费服务地址，默认 ``http://127.0.0.1:8000``；
- ``BILLING_API_KEY``   租户 API Key（Bearer），决定事件入账到哪个租户；
- ``KAFKA_BOOTSTRAP``   Kafka bootstrap，默认集群内地址
  ``my-cluster-kafka-bootstrap.kafka.svc.cluster.local:9092``；
- ``KAFKA_TOPIC``       用量事件 topic，默认 ``billing-usage-events``；
- ``KAFKA_GROUP_ID``    消费组，默认 ``billing-usage``；
- ``KAFKA_BATCH_MAX``  攒批条数上限，默认 50（封顶 500，与服务端批次上限一致），
  或 1s flush 窗口到点即投。

投递语义（见 ``classify_response``）：

- 2xx         -> ``ok``    成功投递，同步提交到已投递的最大偏移；
- 408/429/5xx -> ``retry`` 指数退避后重投同一批（服务端幂等，重复投递安全），
  最多 5 次仍失败则进程退出（偏移不提交，K8s 重启后重放，不丢事件）；
- 其余 4xx    -> ``skip``  服务端永久拒绝，记日志跳过并推进偏移。

SIGTERM/SIGINT 优雅退出：信号只置停止事件，主循环冲刷未投递批次、提交偏移、
关闭消费者后以退出码 0 结束（K8s Pod 停止依赖 terminationGracePeriodSeconds
留出冲刷时间）。

注意：``confluent_kafka`` 仅在运行时函数（``run`` / ``_make_consumer`` /
``_commit_offsets``）内部懒加载；未安装该库时，纯逻辑函数（``build_batch`` /
``classify_response`` / ``backoff_seconds`` / ``deliver_batch`` / ``process_batch``）
仍可导入并被单元测试覆盖。
"""

from __future__ import annotations

import json
import logging
import os
import signal
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from typing import Any

from pydantic import ValidationError

from .schemas import UsageEventIn

logger = logging.getLogger("billing.usage_consumer")

# ---- 配置默认值（环境变量可覆盖；BILLING_API_KEY 运行时必填） ----
DEFAULT_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_KAFKA_BOOTSTRAP = "my-cluster-kafka-bootstrap.kafka.svc.cluster.local:9092"
DEFAULT_KAFKA_TOPIC = "billing-usage-events"
DEFAULT_KAFKA_GROUP_ID = "billing-usage"
DEFAULT_BATCH_MAX = 50
USAGE_EVENTS_PATH = "/v1/usage/events"

FLUSH_WINDOW_SECONDS = 1.0
HTTP_TIMEOUT_SECONDS = 10.0
MAX_DELIVERY_ATTEMPTS = 5
BACKOFF_CAP_SECONDS = 30
# 服务端 UsageBatchIn.events 的 max_length=500，攒批上限必须不超过它，
# 否则整批恒被 422 拒绝。
MAX_SERVER_BATCH = 500


class BatchDeliveryExhausted(RuntimeError):
    """一批事件投递 ``MAX_DELIVERY_ATTEMPTS`` 次仍失败（服务端持续不可用）。

    进程应退出且不提交偏移，由 K8s 重启后重放该批，保证不丢事件。
    """

    def __init__(self, attempts: int) -> None:
        super().__init__(f"batch delivery failed after {attempts} attempts")
        self.attempts = attempts


# ---------------------------------------------------------------------------
# 纯逻辑（可单测，不依赖 confluent-kafka / 网络 / 数据库）
# ---------------------------------------------------------------------------


def _validation_reason(exc: ValidationError) -> str:
    """把 pydantic 校验错误压成一行人类可读原因。"""
    parts: list[str] = []
    for error in exc.errors():
        loc = ".".join(str(piece) for piece in error["loc"]) or "<root>"
        parts.append(f"{loc}: {error['msg']}")
    return "; ".join(parts)[:300]


def _reject(sink: list[dict[str, Any]], index: int, raw: Any, reason: str) -> None:
    identifier = raw.get("event_id") if isinstance(raw, dict) else None
    logger.warning("dropping invalid usage message #%d (event_id=%r): %s", index, identifier, reason)
    sink.append({"index": index, "event_id": identifier, "reason": reason})


def build_batch(raw_messages: Sequence[Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """把已解码 JSON 的消息列表组装成 ``{"events": [...]}`` 批次请求体。

    逐条复用与服务端相同的 ``UsageEventIn`` 校验（event_id/model 非空字符串、
    input_tokens/output_tokens/gpu_seconds 非负整数、reservation_id 可选字符串；
    与服务端 ``extra="forbid"`` 一致，未知字段同样视为非法）。合法事件进入
    批次；非法消息丢弃并放入返回的第二个列表（``index`` / ``event_id`` /
    ``reason``），同时逐条记录 warning 日志。预过滤可避免单条坏消息把整批
    拖成 422（服务端校验是 all-or-nothing）。
    """
    events: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_messages):
        if not isinstance(raw, dict):
            _reject(rejected, index, raw, "message is not a JSON object")
            continue
        try:
            event = UsageEventIn.model_validate(raw)
        except ValidationError as exc:
            _reject(rejected, index, raw, _validation_reason(exc))
            continue
        events.append(event.model_dump(mode="json"))
    return {"events": events}, rejected


def classify_response(status: int) -> str:
    """HTTP 状态码 -> 处置动作。

    - 2xx          -> ``"ok"``：已入账，可提交偏移；
    - 408/429/5xx  -> ``"retry"``：瞬时故障，退避后重投同批（服务端幂等，安全）；
    - 其余（含 3xx 与其他 4xx）-> ``"skip"``：永久拒绝，记日志跳过并推进偏移。
    """
    if 200 <= status < 300:
        return "ok"
    if status in (408, 429) or status >= 500:
        return "retry"
    return "skip"


def backoff_seconds(attempt: int) -> float:
    """第 ``attempt`` 次重试前的指数退避时长（秒），封顶 30s。"""
    return float(min(2**attempt, BACKOFF_CAP_SECONDS))


# ---------------------------------------------------------------------------
# 投递（stdlib urllib，无新依赖；opener 为可注入的测试 seam）
# ---------------------------------------------------------------------------


def _error_body(exc: urllib.error.HTTPError) -> str:
    """尽力读出错误响应体片段用于排障（HTTPError.fp 可能为 None）。"""
    try:
        return (exc.read() or b"").decode("utf-8", "replace")[:300]
    except Exception:  # noqa: BLE001 - fp 缺失时 read() 会抛错
        return ""


def _log_ingest_summary(body: bytes, delivered: int) -> None:
    """解析并记录服务端返回的 results/summary/duplicate 入账摘要。"""
    summary: dict[str, Any] = {}
    try:
        data = json.loads(body or b"")
        if isinstance(data, dict):
            summary = data.get("summary") or {}
    except ValueError:
        pass
    if summary:
        logger.info(
            "delivered %d events: billed=%s duplicate=%s rejected=%s failed=%s",
            delivered,
            summary.get("billed"),
            summary.get("duplicate"),
            summary.get("rejected"),
            summary.get("failed"),
        )
    else:
        logger.info("delivered %d events (no summary in billing response)", delivered)


def deliver_batch(
    events: Sequence[dict[str, Any]],
    opener: Callable[..., Any] | None = None,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
    timeout: float = HTTP_TIMEOUT_SECONDS,
) -> str:
    """把一批事件 POST 到计费服务 ``/v1/usage/events``，返回处置动作。

    - 使用 stdlib ``urllib.request``（不引入 requests/httpx 依赖），
      携带 ``Authorization: Bearer <key>``，默认超时 10s；
    - ``opener`` 可注入（默认 ``urllib.request.urlopen``）作为测试 seam；
    - 网络层错误（连接失败 / 超时）按瞬时故障处理，返回 ``"retry"``；
    - 缺少 ``BILLING_API_KEY`` 时抛 ``RuntimeError``（配置错误，不应重试）。
    """
    base = (base_url or os.getenv("BILLING_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
    token = api_key or os.getenv("BILLING_API_KEY")
    if not token:
        raise RuntimeError("BILLING_API_KEY is not configured")
    open_url = opener or urllib.request.urlopen
    request = urllib.request.Request(
        f"{base}{USAGE_EVENTS_PATH}",
        data=json.dumps({"events": list(events)}).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with open_url(request, timeout=timeout) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            body = resp.read()
    except urllib.error.HTTPError as exc:  # 4xx/5xx：urlopen 会抛 HTTPError
        verdict = classify_response(exc.code)
        logger.log(
            logging.WARNING if verdict == "retry" else logging.ERROR,
            "billing API HTTP %s (%s) -> %s %s",
            exc.code,
            exc.reason,
            verdict,
            _error_body(exc),
        )
        return verdict
    except OSError as exc:  # URLError / socket 超时等网络错误
        logger.warning("billing API unreachable (%s); classified as retry", exc)
        return "retry"
    verdict = classify_response(status)
    if verdict == "ok":
        _log_ingest_summary(body, len(events))
    else:  # pragma: no cover - urlopen 自动跟随 3xx，一般到不了这里
        logger.warning("billing API HTTP %s -> %s", status, verdict)
    return verdict


def process_batch(
    events: Sequence[dict[str, Any]],
    opener: Callable[..., Any] | None = None,
    *,
    on_ok: Callable[[], None] | None = None,
    on_skip: Callable[[], None] | None = None,
    sleeper: Callable[[float], None] | None = None,
    max_attempts: int = MAX_DELIVERY_ATTEMPTS,
) -> str:
    """投递一批事件直到成功或被服务端永久拒绝，返回最终处置动作。

    - ``"ok"``   -> 调用 ``on_ok``（``run`` 循环中用于提交偏移）；
    - ``"skip"`` -> 调用 ``on_skip``（记日志并推进偏移）；
    - ``"retry"`` -> 按 ``backoff_seconds`` 退避后重投同一批（服务端按
      ``(tenant_id, event_id)`` 幂等，重复投递安全）；超过 ``max_attempts``
      抛 ``BatchDeliveryExhausted``，由上层退出进程、不提交偏移。

    ``sleeper`` 可注入（默认 ``time.sleep``），测试中用于记录退避时长且不真睡。
    """
    pause = sleeper or time.sleep
    attempts = 0
    while True:
        attempts += 1
        verdict = deliver_batch(events, opener=opener)
        if verdict == "ok":
            if on_ok is not None:
                on_ok()
            return "ok"
        if verdict == "skip":
            if on_skip is not None:
                on_skip()
            return "skip"
        if attempts >= max_attempts:
            raise BatchDeliveryExhausted(attempts)
        delay = backoff_seconds(attempts)
        logger.warning(
            "batch of %d events undelivered (attempt %d/%d); retrying in %.1fs",
            len(events),
            attempts,
            max_attempts,
            delay,
        )
        pause(delay)


# ---------------------------------------------------------------------------
# Kafka 运行时（confluent_kafka 全部懒加载）
# ---------------------------------------------------------------------------


def _decode_message(msg: Any) -> dict[str, Any] | None:
    """解码消息体 JSON；失败记 warning 返回 None（消息永久无效，随窗口推进偏移）。"""
    try:
        decoded = json.loads(msg.value())
    except (TypeError, ValueError):
        logger.warning(
            "message at %s[%d] offset %d is not valid JSON; dropping",
            msg.topic(),
            msg.partition(),
            msg.offset(),
        )
        return None
    if not isinstance(decoded, dict):
        logger.warning(
            "message at %s[%d] offset %d is not a JSON object; dropping",
            msg.topic(),
            msg.partition(),
            msg.offset(),
        )
        return None
    return decoded


def _commit_offsets(consumer: Any, latest: dict[tuple[str, int], int]) -> None:
    """同步提交各分区已投递的最大偏移（+1 即下一条待消费位置）。"""
    from confluent_kafka import KafkaException, TopicPartition  # 懒加载

    offsets = [
        TopicPartition(topic, partition, offset + 1)
        for (topic, partition), offset in latest.items()
    ]
    if not offsets:
        return
    try:
        consumer.commit(offsets=offsets, asynchronous=False)
    except KafkaException as exc:
        # 提交失败不致命：重启后该批重放，服务端幂等不会重复扣费。
        logger.warning("offset commit failed (%s); batch may be replayed after restart", exc)


def _flush(consumer: Any, pending: list[tuple[Any, dict[str, Any] | None]]) -> None:
    """投递一个攒批窗口：build_batch -> process_batch -> 推进偏移。"""
    latest: dict[tuple[str, int], int] = {}
    for msg, _decoded in pending:
        key = (msg.topic(), msg.partition())
        latest[key] = max(latest.get(key, -1), msg.offset())

    payload, rejected = build_batch([decoded for _msg, decoded in pending if decoded is not None])

    def _commit() -> None:
        _commit_offsets(consumer, latest)

    if not payload["events"]:
        logger.info(
            "flush window of %d messages had no valid events (%d rejected); advancing offsets",
            len(pending),
            len(rejected),
        )
        _commit()
        return

    def _on_ok() -> None:
        logger.info("batch of %d events delivered; committing offsets", len(payload["events"]))
        _commit()

    def _on_skip() -> None:
        logger.warning(
            "batch of %d events skipped by billing API; advancing offsets",
            len(payload["events"]),
        )
        _commit()

    process_batch(payload["events"], on_ok=_on_ok, on_skip=_on_skip)


def _consume_loop(
    consumer: Any,
    *,
    batch_max: int,
    stop: threading.Event,
    flush_window: float = FLUSH_WINDOW_SECONDS,
) -> None:
    """poll 攒批主循环：攒够 ``batch_max`` 条或 flush 窗口到点即投递并提交。"""
    pending: list[tuple[Any, dict[str, Any] | None]] = []
    flush_at: float | None = None
    while not stop.is_set():
        if pending and (
            len(pending) >= batch_max or (flush_at is not None and time.monotonic() >= flush_at)
        ):
            _flush(consumer, pending)
            pending.clear()
            flush_at = None
            continue
        msg = consumer.poll(0.2 if pending else 1.0)
        if msg is None:
            continue
        error = msg.error()
        if error is not None:
            logger.error("kafka poll error: %s", error)
            continue
        if not pending:
            flush_at = time.monotonic() + flush_window
        pending.append((msg, _decode_message(msg)))
    if pending:  # SIGTERM/SIGINT：冲刷未投递批次，偏移由 _flush 内部提交
        try:
            _flush(consumer, pending)
        except BatchDeliveryExhausted as exc:
            logger.critical("shutdown flush failed: %s; offsets stay uncommitted for replay", exc)


def _install_signal_handlers(stop: threading.Event) -> None:
    """SIGTERM/SIGINT -> 置停止事件（主循环随后冲刷并优雅退出）。"""

    def _handle(signum: int, _frame: Any) -> None:
        logger.info("received signal %d; draining pending batch before exit", signum)
        stop.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _handle)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw)
    except ValueError:
        logger.warning("invalid %s=%r; falling back to default %d", name, raw, default)
        return default


def _make_consumer(bootstrap: str, group_id: str) -> Any:
    from confluent_kafka import Consumer  # 懒加载

    return Consumer(
        {
            "bootstrap.servers": bootstrap,
            "group.id": group_id,
            "enable.auto.commit": False,  # 成功投递后才手动提交
            "auto.offset.reset": "earliest",  # 无提交记录时从头消费
        }
    )


def run() -> int:
    """消费者主循环（阻塞，须在主线程运行以便注册信号）。返回进程退出码。"""
    if not os.getenv("BILLING_API_KEY"):
        logger.error("BILLING_API_KEY is required (tenant API key for /v1/usage/events)")
        return 2
    try:
        import confluent_kafka  # noqa: F401 - 懒加载并探测依赖
    except ImportError as exc:
        raise SystemExit(
            "confluent-kafka is required: uv pip install 'confluent-kafka>=2.3' "
            "(pyproject optional extra: kafka)"
        ) from exc

    bootstrap = os.getenv("KAFKA_BOOTSTRAP", DEFAULT_KAFKA_BOOTSTRAP)
    topic = os.getenv("KAFKA_TOPIC", DEFAULT_KAFKA_TOPIC)
    group_id = os.getenv("KAFKA_GROUP_ID", DEFAULT_KAFKA_GROUP_ID)
    batch_max = min(max(1, _env_int("KAFKA_BATCH_MAX", DEFAULT_BATCH_MAX)), MAX_SERVER_BATCH)

    consumer = _make_consumer(bootstrap, group_id)
    stop = threading.Event()
    _install_signal_handlers(stop)
    consumer.subscribe([topic])
    logger.info(
        "usage consumer started: topic=%s group=%s bootstrap=%s batch_max=%d base_url=%s",
        topic,
        group_id,
        bootstrap,
        batch_max,
        os.getenv("BILLING_BASE_URL") or DEFAULT_BASE_URL,
    )
    exit_code = 0
    try:
        _consume_loop(consumer, batch_max=batch_max, stop=stop)
    except BatchDeliveryExhausted as exc:
        logger.critical("%s; exiting for restart, offsets not committed", exc)
        exit_code = 0 if stop.is_set() else 1
    finally:
        try:
            consumer.close()
        except Exception:  # noqa: BLE001 - 退出路径尽力关闭
            logger.exception("consumer close failed")
    return exit_code


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(
        level=os.getenv("BILLING_LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    raise SystemExit(run())
