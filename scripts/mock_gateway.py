"""最小 Mock 模型网关启动脚本。

等价于::

    uvicorn app.mock_gateway:app --host 127.0.0.1 --port 8001

要求计费服务已启动，默认地址 http://127.0.0.1:8000，可用 BILLING_BASE_URL 覆盖。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def main() -> int:
    parser = argparse.ArgumentParser(description="Run mock OpenAI-compatible gateway")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument(
        "--billing-base-url",
        default=os.getenv("BILLING_BASE_URL", "http://127.0.0.1:8000"),
    )
    args = parser.parse_args()
    os.environ["BILLING_BASE_URL"] = args.billing_base_url
    import uvicorn

    uvicorn.run("app.mock_gateway:app", host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
