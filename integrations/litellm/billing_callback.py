"""LiteLLM 用量回调 -> 计费服务。

用法（在 LiteLLM proxy / SDK 启动处）::

    import os
    from integrations.litellm.billing_callback import BillingCallback

    os.environ["BILLING_BASE_URL"] = "http://127.0.0.1:8000"
    os.environ["BILLING_API_KEY"] = "sk_bill_xxx"  # 租户 API Key

    litellm.callbacks = [BillingCallback()]

设计要点：
- 每次成功调用通过 ``async_log_success_event`` 上报一条用量事件；
- ``event_id = litellm_call_id``，重复上报服务端幂等去重，不会重复扣费；
- 计费服务短暂不可用（网络错误 / 5xx / 429）时，事件写入本地 JSONL spool 文件，
  之后用 ``python -m integrations.litellm.replay_spool`` 重放（仍使用同一 event_id）；
- 回调内部吞掉异常并记录日志，不阻断模型推理主链路；
- GPU 秒：在 LiteLLM 请求 metadata 中传入 ``gpu_seconds`` 即可参与计量，例如
  ``metadata={"gpu_seconds": 37}``。

注意：这是“调用后计量”模式（异步、最终一致）。如果需要在调用前就拦截余额不足，
应在网关层先调用计费服务的 ``/v1/billing/authorize``（参考 app/mock_gateway.py）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("billing.litellm")


def _field(obj: Any, key: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _occurred_at(kwargs: dict) -> str | None:
    end = kwargs.get("endTime") or kwargs.get("end_time")
    if isinstance(end, datetime):
        if end.tzinfo is None:
            end = end.replace(tzinfo=timezone.utc)
        return end.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    return None


def build_usage_event(kwargs: dict, response_obj: Any) -> dict | None:
    """把 LiteLLM success 回调参数转换为计费服务的 usage event。

    兼容 dict 与对象形式的 response_obj.usage；无用量或缺少模型时返回 None。
    """
    usage = _field(response_obj, "usage")
    if usage is None:
        return None
    prompt_tokens = _field(usage, "prompt_tokens", _field(usage, "input_tokens", 0)) or 0
    completion_tokens = _field(usage, "completion_tokens", _field(usage, "output_tokens", 0)) or 0
    params = kwargs.get("litellm_params") or {}
    metadata_in = params.get("metadata") or kwargs.get("metadata") or {}
    gpu_seconds = int(metadata_in.get("gpu_seconds") or kwargs.get("gpu_seconds") or 0)
    prompt_tokens = int(prompt_tokens)
    completion_tokens = int(completion_tokens)
    if prompt_tokens < 0 or completion_tokens < 0 or gpu_seconds < 0:
        return None
    if prompt_tokens + completion_tokens + gpu_seconds <= 0:
        return None

    model = kwargs.get("model") or _field(response_obj, "model") or params.get("model")
    if not model:
        return None

    call_id = kwargs.get("litellm_call_id") or params.get("litellm_call_id") or kwargs.get("id")
    if not call_id:
        call_id = f"litellm-{uuid.uuid4()}"

    metadata: dict[str, Any] = {"integration": "litellm"}
    provider = kwargs.get("custom_llm_provider") or params.get("custom_llm_provider")
    if provider:
        metadata["provider"] = str(provider)

    event: dict[str, Any] = {
        "event_id": str(call_id)[:128],
        "model": str(model),
        "input_tokens": prompt_tokens,
        "output_tokens": completion_tokens,
        "gpu_seconds": gpu_seconds,
        "metadata": metadata,
    }
    occurred_at = _occurred_at(kwargs)
    if occurred_at:
        event["occurred_at"] = occurred_at
    return event


class BillingCallback:
    """LiteLLM CustomLogger 兼容的回调用量上报器（鸭子类型，无需安装 litellm 即可导入）。"""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        *,
        timeout: float = 5.0,
        spool_path: str | Path | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = (
            base_url or os.getenv("BILLING_BASE_URL") or "http://127.0.0.1:8000"
        ).rstrip("/")
        self.api_key = api_key or os.getenv("BILLING_API_KEY")
        self.timeout = timeout
        self.spool_path = Path(
            spool_path or os.getenv("BILLING_SPOOL_PATH") or "./data/litellm_spool.jsonl"
        )
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self.base_url, timeout=timeout, transport=transport
        )
        self._spool_lock = threading.Lock()

    # -- spool ------------------------------------------------------------

    def _spool(self, event: dict) -> None:
        self.spool_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(event, ensure_ascii=False)
        with self._spool_lock:
            with self.spool_path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")

    # -- LiteLLM hooks ----------------------------------------------------

    async def async_log_success_event(
        self,
        kwargs: dict,
        response_obj: Any,
        start_time: Any = None,
        end_time: Any = None,
    ) -> dict | None:
        event = build_usage_event(kwargs or {}, response_obj)
        if event is None:
            return None
        if not self.api_key:
            logger.error(
                "BILLING_API_KEY is not configured; usage event %s spooled to %s",
                event["event_id"],
                self.spool_path,
            )
            await asyncio.to_thread(self._spool, event)
            return None
        try:
            resp = await self._client.post(
                "/v1/usage/events",
                json={"events": [event]},
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
            if resp.status_code == 200:
                data = resp.json()
                for result in data.get("results", []):
                    ev = result.get("event", {})
                    if ev.get("status") != "billed" and not result.get("duplicate"):
                        logger.warning(
                            "billing event %s not billed: status=%s error=%s",
                            ev.get("event_id"),
                            ev.get("status"),
                            ev.get("error"),
                        )
                return data
            if resp.status_code >= 500 or resp.status_code == 429:
                raise httpx.HTTPStatusError(
                    f"billing transient error HTTP {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            logger.error(
                "billing rejected usage event %s: HTTP %s %s",
                event["event_id"],
                resp.status_code,
                resp.text[:500],
            )
            return None
        except Exception as exc:  # noqa: BLE001 - 不阻断推理主链路
            logger.error(
                "failed to report billing usage event %s (%s); spooling for replay",
                event["event_id"],
                exc,
            )
            await asyncio.to_thread(self._spool, event)
            return None

    async def async_log_failure_event(
        self,
        kwargs: dict,
        response_obj: Any,
        start_time: Any = None,
        end_time: Any = None,
    ) -> None:
        """失败的模型调用不产生 Token 用量；如需计量已消耗的 GPU 时间可在此扩展。"""
        return None

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def replay_spool_file(
    spool_path: str | Path,
    base_url: str | None = None,
    api_key: str | None = None,
    *,
    batch_size: int = 100,
    timeout: float = 10.0,
    transport: httpx.BaseTransport | None = None,
) -> dict:
    """重放本地 spool 文件。服务端返回 200 的批次从文件移除，失败批次保留待下次重试。

    由于服务端按 (tenant, event_id) 幂等，即使同一事件被重放多次也只会扣费一次。
    """
    path = Path(spool_path)
    base = (base_url or os.getenv("BILLING_BASE_URL") or "http://127.0.0.1:8000").rstrip("/")
    token = api_key or os.getenv("BILLING_API_KEY")
    stats = {
        "spool": str(path),
        "lines": 0,
        "delivered": 0,
        "billed": 0,
        "duplicate": 0,
        "rejected": 0,
        "failed": 0,
        "invalid_lines": 0,
        "remaining": 0,
    }
    if not path.exists():
        return stats
    if not token:
        raise ValueError("api_key is required (or set BILLING_API_KEY)")

    raw_lines = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    stats["lines"] = len(raw_lines)
    remaining_lines: list[str] = []
    parsed: list[tuple[str, dict]] = []
    for raw in raw_lines:
        try:
            obj = json.loads(raw)
            if not isinstance(obj, dict) or "event_id" not in obj:
                raise ValueError("missing event_id")
            parsed.append((raw, obj))
        except Exception:
            stats["invalid_lines"] += 1

    with httpx.Client(base_url=base, timeout=timeout, transport=transport) as client:
        for start in range(0, len(parsed), max(1, batch_size)):
            chunk = parsed[start : start + max(1, batch_size)]
            events = [event for _raw, event in chunk]
            try:
                resp = client.post(
                    "/v1/usage/events",
                    json={"events": events},
                    headers={"Authorization": f"Bearer {token}"},
                )
            except Exception:  # noqa: BLE001 - 网络失败，保留整批
                remaining_lines.extend(raw for raw, _event in chunk)
                continue
            if resp.status_code == 200:
                data = resp.json()
                stats["delivered"] += len(events)
                for result in data.get("results", []):
                    ev = result.get("event", {})
                    if result.get("duplicate"):
                        stats["duplicate"] += 1
                    elif ev.get("status") == "billed":
                        stats["billed"] += 1
                    elif ev.get("status") == "rejected":
                        stats["rejected"] += 1
                    else:
                        stats["failed"] += 1
            else:
                logger.error(
                    "spool replay batch failed: HTTP %s %s", resp.status_code, resp.text[:300]
                )
                remaining_lines.extend(raw for raw, _event in chunk)

    stats["remaining"] = len(remaining_lines)
    tmp = path.with_suffix(path.suffix + ".tmp")
    content = "\n".join(remaining_lines)
    tmp.write_text(content + ("\n" if content else ""), encoding="utf-8")
    tmp.replace(path)
    return stats
