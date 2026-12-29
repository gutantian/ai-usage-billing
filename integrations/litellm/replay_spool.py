"""重放 LiteLLM 回调写入的本地 spool 文件。

用法::

    set BILLING_BASE_URL=http://127.0.0.1:8000
    set BILLING_API_KEY=sk_bill_xxx
    python -m integrations.litellm.replay_spool --spool data/litellm_spool.jsonl

退出码：0 表示 spool 已清空（remaining == 0），1 表示仍有待重试事件或参数错误。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from integrations.litellm.billing_callback import replay_spool_file  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # pragma: no cover
        pass
    parser = argparse.ArgumentParser(description="Replay LiteLLM billing spool file (idempotent)")
    parser.add_argument(
        "--spool",
        default=os.getenv("BILLING_SPOOL_PATH", "./data/litellm_spool.jsonl"),
        help="spool JSONL 文件路径",
    )
    parser.add_argument(
        "--base-url",
        default=os.getenv("BILLING_BASE_URL", "http://127.0.0.1:8000"),
    )
    parser.add_argument("--api-key", default=os.getenv("BILLING_API_KEY"))
    args = parser.parse_args(argv)
    if not args.api_key:
        print("error: --api-key or BILLING_API_KEY is required", file=sys.stderr)
        return 1
    stats = replay_spool_file(args.spool, args.base_url, args.api_key)
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    return 0 if stats["remaining"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
