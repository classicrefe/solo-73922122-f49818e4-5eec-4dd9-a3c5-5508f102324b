#!/usr/bin/env bash
# 演示「升级前历史工单」的兼容处理：
#   1) 写入两条升级前数据（paper_source 为空）：
#      - demo-legacy-ambiguous：录入过编号 NEW 的旧纸且位置仍标 NEW -> 待核对，
#        查询保留原记录，确认/报废均 409；
#      - demo-legacy-clean：没有同名旧纸 -> 确定是领新纸，原派工可正常确认。
#   2) 用 API 请求验证上述行为。
#
# 用法：
#   ./demo_legacy.sh [base_url]                 # 默认通过 docker compose exec 播种
#   ./demo_legacy.sh --local DB_PATH [base_url] # 本机直接播种到 DB_PATH
set -euo pipefail

BASE="http://localhost:8000"
if [[ "${1:-}" == "--local" ]]; then
  DB_PATH="${2:?usage: --local DB_PATH [base_url]}"
  BASE="${3:-$BASE}"
  python3 -m app.seed_legacy_demo "$DB_PATH"
else
  BASE="${1:-$BASE}"
  echo "== 通过 docker compose 在 api 容器内播种历史工单 =="
  docker compose exec -T api python -m app.seed_legacy_demo
fi

show() { python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat; }

req_code() {
  local method="$1" url="$2" body="$3" resp code
  resp=$(curl -sS -X "$method" "$url" -H 'Content-Type: application/json' \
    -d "$body" -w $'\n__HTTP__%{http_code}')
  code="${resp##*__HTTP__}"
  echo "${resp%$'\n__HTTP__'*}" | show
  echo "----> HTTP $code"
}

echo
echo "== A. 查询存疑工单：200 + needs_review/待核对，原记录保留 =="
curl -sS "$BASE/work-orders/demo-legacy-ambiguous" | show

echo
echo "== B. 用原派工确认存疑工单（应 409，提示待核对） =="
req_code POST "$BASE/work-orders/demo-legacy-ambiguous/positions/0/confirm" \
  '{"dispatch_id": "legacy-bad-dispatch"}'

echo
echo "== C. 报废存疑工单的 NEW 旧纸（应 409，提示待核对） =="
req_code POST "$BASE/work-orders/demo-legacy-ambiguous/scrap" \
  '{"sheet_ids": ["NEW"]}'

echo
echo "== D. 其余旧工单（无同名旧纸）按原派工确认（应 200） =="
req_code POST "$BASE/work-orders/demo-legacy-clean/positions/0/confirm" \
  '{"dispatch_id": "legacy-ok-dispatch"}'
