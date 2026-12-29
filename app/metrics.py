"""Prometheus 指标：FastAPI HTTP 指标 + 计费业务自定义 Counter。

设计原则：指标绝不能影响计费主路径。
- 依赖导入、Counter 注册、自增、instrumentation 挂载全部包裹 try/except，
  任何失败只记日志并降级为空实现；
- ``inc_usage_event`` / ``inc_reservation`` 供业务层安全调用。
"""

from __future__ import annotations

import logging

from fastapi import FastAPI

logger = logging.getLogger("billing")

try:
    from prometheus_client import Counter
    from prometheus_fastapi_instrumentator import Instrumentator
except ImportError:  # pragma: no cover - 依赖缺失时降级为空实现
    Counter = None  # type: ignore[assignment,misc]
    Instrumentator = None  # type: ignore[assignment,misc]


def _create_counter(name: str, documentation: str, labelnames: list[str]) -> Counter | None:
    """注册 Counter；失败（如重复注册）时返回 None 而不是抛异常。"""
    if Counter is None:  # pragma: no cover - prometheus_client 未安装
        return None
    try:
        return Counter(name, documentation, labelnames)
    except Exception:  # noqa: BLE001 - 指标注册失败绝不阻断应用启动
        logger.warning("failed to register prometheus counter %s", name, exc_info=True)
        return None


_usage_events_counter = _create_counter(
    "billing_usage_events_total",
    "Usage events processed by the billing pipeline, by outcome and source",
    ["status", "source"],
)
_reservations_counter = _create_counter(
    "billing_reservations_total",
    "Reservation lifecycle transitions, by action",
    ["action"],
)


def inc_usage_event(status: str, source: str) -> None:
    """用量事件出账结果计数（status: billed/duplicate/rejected/failed；source: direct/reservation）。

    安全自增：内部吞掉所有异常，绝不影响计费主路径。
    """
    if _usage_events_counter is None:  # pragma: no cover - Counter 未注册
        return
    try:
        _usage_events_counter.labels(status=status, source=source).inc()
    except Exception:  # noqa: BLE001 - 指标失败绝不影响业务
        logger.debug("failed to increment billing_usage_events_total", exc_info=True)


def inc_reservation(action: str) -> None:
    """预授权状态迁移计数（action: held/captured/released/expired）。

    安全自增：内部吞掉所有异常，绝不影响计费主路径。
    """
    if _reservations_counter is None:  # pragma: no cover - Counter 未注册
        return
    try:
        _reservations_counter.labels(action=action).inc()
    except Exception:  # noqa: BLE001 - 指标失败绝不影响业务
        logger.debug("failed to increment billing_reservations_total", exc_info=True)


def setup_metrics(app: FastAPI) -> None:
    """为 FastAPI 应用挂载 Prometheus 指标。

    - HTTP 层指标由 instrumentator 提供（默认 handler 指标集）；
    - 暴露 ``GET /metrics``（不出现在 OpenAPI schema 中）；
    - /healthz、/readyz 不计入 HTTP 指标；/metrics 端点自身同样不计入
      （instrumentator 8.x 起 excluded_handlers 移入构造函数，且不再默认
      排除 /metrics 自身，故在此显式排除以保持既有语义）。
    """
    if Instrumentator is None:  # pragma: no cover - 依赖缺失时跳过
        logger.warning("prometheus-fastapi-instrumentator unavailable; metrics disabled")
        return
    try:
        Instrumentator(
            excluded_handlers=["/healthz", "/readyz", "/metrics"]
        ).instrument(app).expose(app, endpoint="/metrics", include_in_schema=False)
    except Exception:  # noqa: BLE001 - 挂载失败绝不阻断应用启动
        logger.warning("failed to set up prometheus instrumentation", exc_info=True)
