"""app.usage_consumer 纯逻辑单测（不依赖 confluent-kafka / 网络 / 数据库）。

投递流程通过可注入的 opener seam（deliver_batch / process_batch）用假 urlopen
验证：成功 -> on_ok（提交偏移）、5xx -> 指数退避重试、422 -> on_skip（跳过推进）。
"""

from __future__ import annotations

import email.message
import json
import urllib.error
import urllib.request

import pytest

from app import usage_consumer
from app.usage_consumer import (
    BatchDeliveryExhausted,
    backoff_seconds,
    build_batch,
    classify_response,
    deliver_batch,
    process_batch,
)


def _event(**overrides):
    data = {
        "event_id": "evt-1",
        "model": "llama-3.1-70b-gpu",
        "input_tokens": 1200,
        "output_tokens": 340,
        "gpu_seconds": 42,
    }
    data.update(overrides)
    return data


class _FakeResponse:
    """urlopen 返回值替身：只需支持 with / read / status。"""

    def __init__(self, status=200, body=b"{}"):
        self.status = status
        self._body = body

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _http_error(status):
    return urllib.error.HTTPError(
        "http://127.0.0.1:8000/v1/usage/events",
        status,
        "error",
        email.message.Message(),
        None,
    )


class _ScriptedOpener:
    """按脚本依次返回 _FakeResponse 或抛出异常的 urlopen 替身。"""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, request, timeout=None):
        self.calls.append((request, timeout))
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


# ---------------------------------------------------------------------------
# build_batch：合法 / 非法 / 丢弃
# ---------------------------------------------------------------------------


def test_build_batch_accepts_valid_events():
    events = [
        _event(),
        _event(event_id="evt-2", reservation_id="res_123", metadata={"via": "kafka"}),
        _event(event_id="evt-3", input_tokens=0, output_tokens=0, gpu_seconds=7),  # 仅 GPU 秒
    ]
    payload, rejected = build_batch(events)
    assert rejected == []
    assert len(payload["events"]) == 3
    assert set(payload["events"][0]) == {
        "event_id",
        "model",
        "input_tokens",
        "output_tokens",
        "gpu_seconds",
        "reservation_id",
        "occurred_at",
        "metadata",
    }
    assert payload["events"][0]["event_id"] == "evt-1"
    assert payload["events"][1]["reservation_id"] == "res_123"
    assert payload["events"][1]["metadata"] == {"via": "kafka"}
    assert payload["events"][2]["gpu_seconds"] == 7
    # 组装出的批次可直接 JSON 序列化（model_dump(mode="json") 已处理 datetime）
    assert json.loads(json.dumps(payload))["events"][0]["model"] == "llama-3.1-70b-gpu"


def test_build_batch_keeps_valid_event_beside_invalid_ones():
    payload, rejected = build_batch(
        [
            _event(event_id="keep-me"),
            {"model": "llama-3.1-70b-gpu", "input_tokens": 10},  # 缺 event_id
            _event(event_id="", input_tokens=10),  # 空 event_id
            _event(event_id="bad-model", model=""),  # 空 model
            _event(event_id="neg", input_tokens=-5),  # 负数 token
            _event(event_id="frac", input_tokens=1.5),  # 非整数 token
            _event(event_id="zero", input_tokens=0, output_tokens=0, gpu_seconds=0),  # 零用量
            _event(event_id="extra", tenant_id="t-1"),  # 未知字段（服务端 extra=forbid）
            _event(event_id="bad-res", reservation_id=123),  # reservation_id 非 str
        ]
    )
    assert [e["event_id"] for e in payload["events"]] == ["keep-me"]
    assert [r["index"] for r in rejected] == list(range(1, 9))
    assert all(isinstance(r["reason"], str) and r["reason"] for r in rejected)
    reasons = {r["index"]: r["reason"] for r in rejected}
    assert "event_id" in reasons[1]
    assert "event_id" in reasons[2]
    assert "model" in reasons[3]
    assert "input_tokens" in reasons[4]
    assert "input_tokens" in reasons[5]
    assert "usage quantity" in reasons[6]
    assert "tenant_id" in reasons[7]
    assert "reservation_id" in reasons[8]
    assert rejected[0]["event_id"] is None  # 缺 event_id 的消息无法回填标识
    assert rejected[1]["event_id"] == ""  # 空 event_id 的消息仍可回填原始标识


def test_build_batch_rejects_non_object_messages():
    payload, rejected = build_batch(["hello", None, 123, [1, 2]])
    assert payload["events"] == []
    assert [r["index"] for r in rejected] == [0, 1, 2, 3]
    assert all("JSON object" in r["reason"] for r in rejected)


def test_build_batch_empty_input_yields_empty_batch():
    payload, rejected = build_batch([])
    assert payload == {"events": []}
    assert rejected == []


# ---------------------------------------------------------------------------
# classify_response / backoff_seconds
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [200, 201, 204, 299])
def test_classify_response_ok(status):
    assert classify_response(status) == "ok"


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504, 599])
def test_classify_response_retry(status):
    assert classify_response(status) == "retry"


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422, 499, 302, 304, 100])
def test_classify_response_skip(status):
    assert classify_response(status) == "skip"


def test_backoff_seconds_grows_exponentially_then_caps():
    assert backoff_seconds(1) == 2.0
    assert backoff_seconds(2) == 4.0
    assert backoff_seconds(3) == 8.0
    assert backoff_seconds(4) == 16.0
    # 封顶 30s：2**5 == 32 -> 30
    assert backoff_seconds(5) == 30.0
    assert backoff_seconds(6) == 30.0
    assert backoff_seconds(50) == 30.0
    values = [backoff_seconds(n) for n in range(1, 6)]
    assert values == sorted(values)
    assert isinstance(backoff_seconds(1), float)


# ---------------------------------------------------------------------------
# deliver_batch / process_batch：假 urlopen 的投递流程
# ---------------------------------------------------------------------------


def test_process_batch_success_delivers_and_commits(monkeypatch):
    monkeypatch.delenv("BILLING_BASE_URL", raising=False)
    monkeypatch.setenv("BILLING_API_KEY", "sk-test-consumer")
    body = json.dumps(
        {
            "results": [],
            "summary": {"total": 1, "billed": 1, "duplicate": 0, "rejected": 0, "failed": 0},
        }
    ).encode()
    opener = _ScriptedOpener([_FakeResponse(200, body)])
    # 直接替换 stdlib urlopen，覆盖 deliver_batch 默认 seam 的真实查找路径
    monkeypatch.setattr(urllib.request, "urlopen", opener)
    actions = []
    assert (
        process_batch(
            [_event()],
            on_ok=lambda: actions.append("commit"),
            on_skip=lambda: actions.append("skip"),
            sleeper=lambda _delay: actions.append("sleep"),
        )
        == "ok"
    )
    assert actions == ["commit"]  # 成功即提交，不睡、不跳过

    request, timeout = opener.calls[0]
    assert request.full_url == "http://127.0.0.1:8000/v1/usage/events"
    assert request.get_header("Authorization") == "Bearer sk-test-consumer"
    assert request.get_header("Content-type") == "application/json"
    assert timeout == usage_consumer.HTTP_TIMEOUT_SECONDS == 10.0
    sent = json.loads(request.data)
    assert [e["event_id"] for e in sent["events"]] == ["evt-1"]


def test_process_batch_retries_5xx_then_succeeds(monkeypatch):
    monkeypatch.setenv("BILLING_API_KEY", "sk-test-consumer")
    opener = _ScriptedOpener(
        [
            _http_error(503),
            _http_error(500),
            _FakeResponse(200, b"{}"),
        ]
    )
    delays = []
    actions = []
    assert (
        process_batch(
            [_event()],
            opener=opener,
            on_ok=lambda: actions.append("commit"),
            on_skip=lambda: actions.append("skip"),
            sleeper=delays.append,
        )
        == "ok"
    )
    assert actions == ["commit"]
    assert len(opener.calls) == 3
    assert delays == [2.0, 4.0]  # 指数退避：2s、4s


def test_process_batch_skips_4xx_without_retry(monkeypatch):
    monkeypatch.setenv("BILLING_API_KEY", "sk-test-consumer")
    opener = _ScriptedOpener([_http_error(422)])
    delays = []
    actions = []
    assert (
        process_batch(
            [_event()],
            opener=opener,
            on_ok=lambda: actions.append("commit"),
            on_skip=lambda: actions.append("skip"),
            sleeper=delays.append,
        )
        == "skip"
    )
    assert actions == ["skip"]
    assert len(opener.calls) == 1  # 422 永久拒绝，不重试
    assert delays == []


def test_process_batch_gives_up_after_max_attempts(monkeypatch):
    monkeypatch.setenv("BILLING_API_KEY", "sk-test-consumer")
    opener = _ScriptedOpener([_http_error(503)] * usage_consumer.MAX_DELIVERY_ATTEMPTS)
    assert usage_consumer.MAX_DELIVERY_ATTEMPTS == 5
    delays = []
    actions = []
    with pytest.raises(BatchDeliveryExhausted) as excinfo:
        process_batch(
            [_event()],
            opener=opener,
            on_ok=lambda: actions.append("commit"),
            on_skip=lambda: actions.append("skip"),
            sleeper=delays.append,
        )
    assert excinfo.value.attempts == 5
    assert actions == []  # 未提交也未跳过：偏移不推进，重启后重放
    assert len(opener.calls) == 5
    assert delays == [2.0, 4.0, 8.0, 16.0]


def test_deliver_batch_network_error_counts_as_retry(monkeypatch):
    monkeypatch.setenv("BILLING_API_KEY", "sk-test-consumer")
    opener = _ScriptedOpener([urllib.error.URLError("connection refused")])
    assert deliver_batch([_event()], opener=opener) == "retry"


def test_deliver_batch_requires_api_key(monkeypatch):
    monkeypatch.delenv("BILLING_API_KEY", raising=False)
    with pytest.raises(RuntimeError, match="BILLING_API_KEY"):
        deliver_batch([_event()])


def test_deliver_batch_uses_env_base_url(monkeypatch):
    monkeypatch.setenv("BILLING_API_KEY", "sk-test-consumer")
    monkeypatch.setenv("BILLING_BASE_URL", "http://billing.internal:9000/")
    opener = _ScriptedOpener([_FakeResponse(200, b"{}")])
    assert deliver_batch([_event()], opener=opener) == "ok"
    assert opener.calls[0][0].full_url == "http://billing.internal:9000/v1/usage/events"
