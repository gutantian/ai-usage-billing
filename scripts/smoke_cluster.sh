#!/bin/bash
# 计费服务端到端冒烟测试（本地 dev / k3d port-forward / CI Kind 集群通用）
#
# 用法：
#   BASE_URL=http://127.0.0.1:8000 ADMIN_TOKEN=xxx bash scripts/smoke_cluster.sh
#
# 步骤：healthz → readyz → 建租户 → 充值(Idempotency-Key) → 预授权(Idempotency-Key)
#       → 捕获 → GPU 用量事件 → 对账 → 余额快照。全部通过才退出 0。
set -euo pipefail

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
ADMIN_TOKEN="${ADMIN_TOKEN:?用法: BASE_URL=http://... ADMIN_TOKEN=... bash scripts/smoke_cluster.sh}"
STAMP="$(date +%s)"
SLUG="smoke-${STAMP}"

req()  { curl -sS --noproxy '*' -m 30 -w '\n%{http_code}' "$@"; }
body() { head -n -1; }
code() { tail -n 1; }
jget() { python3 -c "import json,sys; d=json.load(sys.stdin); print(d$1)"; }

step() { echo; echo "=== [smoke] $1"; }
fail() { echo "SMOKE FAILED: $1" >&2; exit 1; }

check_status() { # $1=期望HTTP码 $2=步骤名 $3=resp
  if [ "$(printf '%s' "$3" | code)" != "$1" ]; then
    printf '%s\n' "$3" | body >&2
    fail "$2: HTTP $(printf '%s' "$3" | code)，期望 $1"
  fi
}

step "1/9 存活检查 /healthz"
resp="$(req "$BASE_URL/healthz")"
check_status 200 healthz "$resp"
printf '%s' "$resp" | body | jget "['status']" | grep -qx ok || fail "healthz status != ok"

step "2/9 就绪检查 /readyz（DB 连通）"
resp="$(req "$BASE_URL/readyz")"
check_status 200 readyz "$resp"
printf '%s' "$resp" | body | jget "['status']" | grep -qx ready || fail "readyz status != ready"

step "3/9 创建租户 slug=$SLUG（raw key 仅此一次返回）"
resp="$(req -X POST "$BASE_URL/admin/v1/tenants" \
  -H "X-Admin-Token: $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -d "{\"name\":\"Smoke Test\",\"slug\":\"$SLUG\"}")"
check_status 201 create-tenant "$resp"
TENANT_ID="$(printf '%s' "$resp" | body | jget "['tenant']['id']")" || fail "create-tenant: 解析 tenant id 失败"
TENANT_KEY="$(printf '%s' "$resp" | body | jget "['raw_api_key']")" || fail "create-tenant: 解析 raw_api_key 失败"
echo "tenant: $TENANT_ID"

step "4/9 充值 \$10（Idempotency-Key 幂等）"
resp="$(req -X POST "$BASE_URL/admin/v1/tenants/$TENANT_ID/wallet/recharge" \
  -H "X-Admin-Token: $ADMIN_TOKEN" -H "Content-Type: application/json" \
  -H "Idempotency-Key: smoke-$SLUG-topup" \
  -d '{"amount_usd":"10.00","description":"smoke top-up"}')"
check_status 200 recharge "$resp"
printf '%s\n' "$resp" | body

step "5/9 预授权冻结（gpt-4o-mini：500 in / 预留 100 out）"
resp="$(req -X POST "$BASE_URL/v1/billing/authorize" \
  -H "Authorization: Bearer $TENANT_KEY" -H "Content-Type: application/json" \
  -H "Idempotency-Key: smoke-$SLUG-auth" \
  -d '{"model":"gpt-4o-mini","input_tokens":500,"max_output_tokens":100}')"
check_status 200 authorize "$resp"
RES_ID="$(printf '%s' "$resp" | body | python3 -c "import json,sys; d=json.load(sys.stdin); print(d.get('reservation', d)['id'])")" || fail "authorize: 解析 reservation id 失败"
echo "reservation: $RES_ID"

step "6/9 捕获结算（实际 500 in / 25 out，按冻结时价目表）"
resp="$(req -X POST "$BASE_URL/v1/billing/reservations/$RES_ID/capture" \
  -H "Authorization: Bearer $TENANT_KEY" -H "Content-Type: application/json" \
  -d "{\"input_tokens\":500,\"output_tokens\":25,\"event_id\":\"smoke-$SLUG-cap\"}")"
check_status 200 capture "$resp"
printf '%s\n' "$resp" | body

step "7/9 GPU 用量事件（llama-3.1-70b-gpu，900 in / 260 out / 42 GPU 秒）"
resp="$(req -X POST "$BASE_URL/v1/usage/events" \
  -H "Authorization: Bearer $TENANT_KEY" -H "Content-Type: application/json" \
  -d "{\"events\":[{\"event_id\":\"smoke-$SLUG-gpu\",\"model\":\"llama-3.1-70b-gpu\",\"input_tokens\":900,\"output_tokens\":260,\"gpu_seconds\":42}]}")"
check_status 200 usage-events "$resp"
BILLED="$(printf '%s' "$resp" | body | jget "['summary']['billed']")" || fail "usage-events: 解析 summary 失败"
[ "$BILLED" = "1" ] || fail "usage-events: billed=$BILLED，期望 1"
printf '%s\n' "$resp" | body

step "8/9 对账（余额=账本、冻结=预授权、用量金额一致）"
resp="$(req "$BASE_URL/admin/v1/reconciliation?tenant_id=$TENANT_ID" -H "X-Admin-Token: $ADMIN_TOKEN")"
check_status 200 reconciliation "$resp"
printf '%s' "$resp" | body | jget "['ok']" | grep -qx True || fail "reconciliation: ok != true"
printf '%s\n' "$resp" | body

step "9/9 租户余额快照"
resp="$(req "$BASE_URL/v1/billing/balance" -H "Authorization: Bearer $TENANT_KEY")"
check_status 200 balance "$resp"
printf '%s\n' "$resp" | body

echo
echo "SMOKE OK: all 9 steps passed  (BASE_URL=$BASE_URL, tenant=$SLUG)"
