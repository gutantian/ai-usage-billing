"""Mock OpenAI-compatible model gateway（演示模型网关 + 计费预授权/捕获链路）。

这不是真实模型推理服务，而是一个本地可运行的**网关侧计费参考实现**：
    客户端(Bearer 租户 API Key)
        -> POST /v1/chat/completions
        -> 计费服务 POST /v1/billing/authorize   （估算 prompt tokens + max_tokens，冻结额度）
        -> 模拟模型调用（生成 mock 文本）
        -> 计费服务 POST .../reservations/{id}/capture（按实际 token 结算）
        -> 返回 OpenAI 风格响应 + billing 字段

启动::

    uvicorn app.mock_gateway:app --host 127.0.0.1 --port 8001

环境变量：
    BILLING_BASE_URL  计费服务地址，默认 http://127.0.0.1:8000
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from typing import Any

import httpx
from fastapi import FastAPI, Header
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger("billing.mock_gateway")


def billing_base_url() -> str:
    return os.getenv("BILLING_BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def billing_request(
    method: str,
    path: str,
    token: str,
    *,
    json_body: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> httpx.Response:
    """调用计费服务（独立函数便于测试时替换传输层）。"""
    hdrs = {"Authorization": f"Bearer {token}"}
    if headers:
        hdrs.update(headers)
    with httpx.Client(base_url=billing_base_url(), timeout=timeout) as client:
        return client.request(method, path, json=json_body, headers=hdrs)


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")
    role: str = "user"
    content: Any = ""


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="ignore")
    model: str = Field(min_length=1)
    messages: list[ChatMessage] = Field(min_length=1)
    max_tokens: int | None = Field(default=None, ge=1, le=1_000_000)
    max_completion_tokens: int | None = Field(default=None, ge=1, le=1_000_000)


def content_to_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
            elif isinstance(item, str):
                parts.append(item)
        return " ".join(parts)
    return str(content or "")


def estimate_tokens(text: str) -> int:
    """粗略 token 估算（4 字符 ≈ 1 token），仅用于 mock 演示，不追求真实 tokenizer。"""
    return max(1, len(text) // 4)


def _error(
    status_code: int,
    code: str,
    message: str,
    error_type: str = "invalid_request_error",
    details: dict | None = None,
) -> JSONResponse:
    error: dict[str, Any] = {"message": message, "type": error_type, "code": code}
    if details is not None:
        error["details"] = details
    return JSONResponse(status_code=status_code, content={"error": error})


app = FastAPI(
    title="Mock OpenAI-compatible Gateway",
    version="0.1.0",
    description="OpenAI 风格 /v1/chat/completions -> 计费预授权冻结 -> 模拟推理 -> 捕获结算",
)


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok", "service": "mock-model-gateway", "billing_base_url": billing_base_url()}


@app.post("/v1/chat/completions")
def chat_completions(
    payload: ChatCompletionRequest,
    authorization: str | None = Header(default=None),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    x_mock_fail: str | None = Header(default=None, alias="X-Mock-Fail"),
) -> JSONResponse:
    if not authorization or not authorization.lower().startswith("bearer "):
        return _error(401, "invalid_api_key", "Missing bearer API key", "authentication_error")
    token = authorization[7:].strip()
    request_id = uuid.uuid4().hex

    messages_json = json.dumps(
        [{"role": m.role, "content": m.content} for m in payload.messages], ensure_ascii=False
    )
    prompt_tokens = estimate_tokens(messages_json)
    max_output_tokens = payload.max_completion_tokens or payload.max_tokens or 128

    # 1) 预授权：冻结估算费用；余额不足直接拦截
    try:
        auth_resp = billing_request(
            "POST",
            "/v1/billing/authorize",
            token,
            json_body={
                "model": payload.model,
                "input_tokens": prompt_tokens,
                "max_output_tokens": max_output_tokens,
            },
            headers={"Idempotency-Key": idempotency_key or f"gw-{request_id}"},
        )
    except httpx.RequestError as exc:
        return _error(
            503, "billing_unavailable", f"Billing service unavailable: {exc}", "server_error"
        )

    if auth_resp.status_code != 200:
        try:
            err = auth_resp.json().get("error", {})
        except Exception:  # noqa: BLE001
            err = {"code": "billing_error", "message": auth_resp.text[:300]}
        code = err.get("code", "billing_error")
        if auth_resp.status_code == 402 or code == "insufficient_funds":
            return _error(
                402,
                "insufficient_funds",
                err.get("message") or "Insufficient balance",
                "insufficient_quota",
                err.get("details"),
            )
        return _error(
            auth_resp.status_code,
            code,
            err.get("message", "Billing authorization failed"),
            "billing_error",
            err.get("details"),
        )

    auth_data = auth_resp.json()
    reservation = auth_data["reservation"]
    reservation_id = reservation["id"]

    # 模拟上游推理失败：释放冻结，不扣费
    if x_mock_fail == "1":
        try:
            billing_request("POST", f"/v1/billing/reservations/{reservation_id}/release", token)
        except Exception as exc:  # noqa: BLE001
            logger.error("failed to release reservation %s: %s", reservation_id, exc)
        return _error(
            503,
            "upstream_failure",
            "Simulated model backend failure; reservation released",
            "server_error",
        )

    # 2) 模拟模型推理
    last_message = next(
        (m for m in reversed(payload.messages) if m.role == "user"), payload.messages[-1]
    )
    user_text = content_to_text(last_message.content)
    reply_text = f"[mock:{payload.model}] 已收到 {len(payload.messages)} 条消息。回复摘要: {user_text[:80]}"
    output_tokens = estimate_tokens(reply_text)

    # 3) 捕获结算：event_id 由 reservation_id 派生，重复请求可幂等重放
    event_id = f"gateway:{reservation_id}"
    try:
        cap_resp = billing_request(
            "POST",
            f"/v1/billing/reservations/{reservation_id}/capture",
            token,
            json_body={
                "input_tokens": prompt_tokens,
                "output_tokens": output_tokens,
                "event_id": event_id,
                "metadata": {"gateway": "mock", "request_id": request_id},
            },
        )
    except httpx.RequestError as exc:
        return _error(
            503,
            "billing_unavailable",
            f"Billing capture unavailable (reservation {reservation_id} will expire): {exc}",
            "server_error",
        )

    if cap_resp.status_code != 200:
        try:
            err = cap_resp.json().get("error", {})
        except Exception:  # noqa: BLE001
            err = {"code": "billing_capture_error", "message": cap_resp.text[:300]}
        try:
            billing_request("POST", f"/v1/billing/reservations/{reservation_id}/release", token)
        except Exception:  # noqa: BLE001
            pass
        return _error(
            502,
            err.get("code", "billing_capture_error"),
            err.get("message", "Billing capture failed"),
            "billing_error",
            err.get("details"),
        )

    cap_data = cap_resp.json()
    usage_event = cap_data["usage"]
    wallet = cap_data["wallet"]
    body = {
        "id": f"chatcmpl-{request_id}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": payload.model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": reply_text},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": prompt_tokens + output_tokens,
        },
        "billing": {
            "reservation_id": reservation_id,
            "event_id": event_id,
            "hold_usd": reservation["amount_usd"],
            "charged_usd": usage_event["amount_usd"],
            "charged_nano": usage_event["amount_nano"],
            "balance_usd": wallet["balance_usd"],
            "frozen_usd": wallet["frozen_usd"],
            "idempotent_replay": cap_data["idempotent_replay"],
        },
    }
    return JSONResponse(
        content=body,
        headers={
            "X-Billing-Reservation-Id": reservation_id,
            "X-Billing-Charged-USD": usage_event["amount_usd"],
            "X-Request-ID": request_id,
        },
    )
