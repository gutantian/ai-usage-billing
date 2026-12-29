"""端到端计费演示：真实 HTTP 链路（计费服务 + Mock 模型网关 + 临时 SQLite）。

执行::

    uv run python scripts/demo_flow.py

脚本会在本机随机空闲端口启动两个临时服务，使用临时 SQLite 数据库（不污染 data/billing.db），
完整演示：
    1. 创建租户 / API Key
    2. 充值（带 Idempotency-Key）
    3. 预授权冻结 -> Mock 网关推理 -> 捕获结算
    4. 批量上报直接用量（Token + GPU 秒），重复 event_id 幂等
    5. 余额 / 账单汇总 / 全量对账
运行结束自动关闭服务并清理临时数据库。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_ready(url: str, timeout: float = 15.0) -> None:
    import httpx

    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        try:
            resp = httpx.get(url, timeout=1.0)
            if resp.status_code == 200:
                return
        except Exception as exc:  # noqa: BLE001
            last_error = exc
        time.sleep(0.1)
    raise RuntimeError(f"service did not become ready: {url} ({last_error})")


class _ServerThread:
    def __init__(self, target: str, port: int, log_level: str = "warning") -> None:
        import uvicorn

        self.config = uvicorn.Config(target, host="127.0.0.1", port=port, log_level=log_level)
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(
            target=self.server.run, name=f"uvicorn-{target}", daemon=True
        )

    def start(self, ready_url: str) -> None:
        self.thread.start()
        _wait_ready(ready_url)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=10)


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover
        pass

    tmpdir = Path(tempfile.mkdtemp(prefix="billing-demo-"))
    billing_port = _free_port()
    gateway_port = _free_port()
    billing_url = f"http://127.0.0.1:{billing_port}"
    gateway_url = f"http://127.0.0.1:{gateway_port}"
    admin_token = "demo-admin-token"

    # 必须在导入 app.* 之前设置环境（app.database 在导入时创建 engine）
    os.environ["BILLING_DATABASE_URL"] = f"sqlite:///{(tmpdir / 'demo.db').as_posix()}"
    os.environ["BILLING_ADMIN_TOKEN"] = admin_token
    os.environ["BILLING_BASE_URL"] = billing_url
    os.environ["BILLING_LOW_BALANCE_DEFAULT_USD"] = "5.00"
    os.environ["BILLING_RESERVATION_TTL_SECONDS"] = "600"

    import httpx

    from app.cli import run_migrations

    billing_server = None
    gateway_server = None
    try:
        run_migrations()
        # 写入默认价目表（v1），不创建 seed 演示租户
        from app.database import SessionLocal
        from app.seed_data import ensure_default_price_book

        session = SessionLocal()
        try:
            ensure_default_price_book(session)
            session.commit()
        finally:
            session.close()

        billing_server = _ServerThread("app.main:app", billing_port)
        gateway_server = _ServerThread("app.mock_gateway:app", gateway_port)
        billing_server.start(f"{billing_url}/readyz")
        gateway_server.start(f"{gateway_url}/healthz")

        with httpx.Client(timeout=15.0) as http:
            admin = {"X-Admin-Token": admin_token}

            # 1) 创建租户 + 首个 API Key
            resp = http.post(
                f"{billing_url}/admin/v1/tenants",
                json={"name": "DemoFlow AI", "slug": "demo-flow", "key_name": "demo-flow-key"},
                headers=admin,
            )
            resp.raise_for_status()
            tenant_data = resp.json()
            tenant_id = tenant_data["tenant"]["id"]
            raw_key = tenant_data["raw_api_key"]
            tenant_headers = {"Authorization": f"Bearer {raw_key}"}
            print(f"[1] 创建租户 {tenant_id}，API Key 前缀 {raw_key[:16]}...")

            # 2) 充值 $10（幂等键）
            resp = http.post(
                f"{billing_url}/admin/v1/tenants/{tenant_id}/wallet/recharge",
                json={"amount_usd": "10.00", "description": "demo initial credit"},
                headers={**admin, "Idempotency-Key": "demo-topup-1"},
            )
            resp.raise_for_status()
            print(f"[2] 充值后余额: ${resp.json()['wallet']['balance_usd']}")

            # 3) 预授权冻结
            resp = http.post(
                f"{billing_url}/v1/billing/authorize",
                json={"model": "gpt-4o-mini", "input_tokens": 1000, "max_output_tokens": 200},
                headers={**tenant_headers, "Idempotency-Key": "demo-auth-1"},
            )
            resp.raise_for_status()
            auth = resp.json()
            reservation_id = auth["reservation"]["id"]
            print(
                f"[3] 预授权冻结 {auth['reservation']['amount_usd']} USD "
                f"(reservation={reservation_id}, frozen={auth['wallet']['frozen_usd']})"
            )
            # 主动释放该笔演示预授权，展示冻结额度归还
            resp = http.post(
                f"{billing_url}/v1/billing/reservations/{reservation_id}/release",
                headers=tenant_headers,
            )
            resp.raise_for_status()
            print(
                f"    主动释放 -> status={resp.json()['reservation']['status']}, "
                f"frozen=${resp.json()['wallet']['frozen_usd']}"
            )

            # 4) Mock 网关推理：内部 authorize -> 模拟推理 -> capture
            resp = http.post(
                f"{gateway_url}/v1/chat/completions",
                json={
                    "model": "gpt-4o-mini",
                    "messages": [{"role": "user", "content": "请用一句话解释 AI 用量计费。"}],
                    "max_tokens": 64,
                },
                headers={**tenant_headers, "Idempotency-Key": "demo-chat-1"},
            )
            resp.raise_for_status()
            chat = resp.json()
            print(
                "[4] Mock 网关调用成功: "
                f"prompt={chat['usage']['prompt_tokens']}, completion={chat['usage']['completion_tokens']}, "
                f"charged=${chat['billing']['charged_usd']}, balance=${chat['billing']['balance_usd']}"
            )

            # 5) 直接上报用量（Token + GPU 秒），并重复提交同一 event_id 验证幂等
            events = [
                {
                    "event_id": "demo-gpu-1",
                    "model": "llama-3.1-70b-gpu",
                    "input_tokens": 900,
                    "output_tokens": 260,
                    "gpu_seconds": 42,
                    "metadata": {"source": "demo"},
                }
            ]
            resp = http.post(
                f"{billing_url}/v1/usage/events",
                json={"events": events},
                headers=tenant_headers,
            )
            resp.raise_for_status()
            first = resp.json()
            print(
                f"[5] 直接用量事件入账: {first['results'][0]['event']['amount_usd']} USD, "
                f"summary={first['summary']}"
            )
            resp = http.post(
                f"{billing_url}/v1/usage/events",
                json={"events": events},
                headers=tenant_headers,
            )
            resp.raise_for_status()
            second = resp.json()
            assert second["results"][0]["duplicate"] is True, second
            assert second["summary"]["duplicate"] == 1, second
            print(f"    重复提交同一 event_id -> duplicate=True, 不重复扣费")

            # 6) 账单 + 对账
            bal = http.get(f"{billing_url}/v1/billing/balance", headers=tenant_headers).json()
            stmt = http.get(f"{billing_url}/v1/billing/statement", headers=tenant_headers).json()
            rec = http.get(f"{billing_url}/admin/v1/reconciliation", headers=admin).json()
            print(
                f"[6] 余额=${bal['balance_usd']} 冻结=${bal['frozen_usd']} "
                f"可用=${bal['available_usd']}"
            )
            print(
                f"    账单: 用量费用=${stmt['usage']['total_usd']} / {stmt['usage']['events']} 条事件, "
                f"按模型={[(m['model'], m['amount_usd']) for m in stmt['usage']['by_model']]}"
            )
            print(f"    对账: ok={rec['ok']}, checked={rec['tenants_checked']}, issues={rec['issues']}")

            assert rec["ok"] is True, rec
            assert bal["frozen_nano"] == 0, bal
            assert stmt["usage"]["events"] == 2, stmt
            assert first["results"][0]["event"]["status"] == "billed"

            print("\nDEMO FLOW OK: 授权 -> 捕获 -> 用量入账 -> 幂等 -> 对账 全链路通过")
        return 0
    finally:
        if gateway_server:
            gateway_server.stop()
        if billing_server:
            billing_server.stop()
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
