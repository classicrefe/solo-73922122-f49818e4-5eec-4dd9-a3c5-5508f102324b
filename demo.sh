#!/usr/bin/env bash
# 演示骑马钉返印 API 的完整流程：
#   建单(5 页新版 + 3 张旧印张) → 位置 0 派工确认完工 → 报废 S2 重排
#   → 旧派工确认被退回 → 新派工确认 → 纯空白面免印示例
# 用法: ./demo.sh [base_url]   （默认 http://localhost:8000，需本机有 python3 用于解析 JSON）
set -euo pipefail
BASE="${1:-http://localhost:8000}"

pick() { python3 -c "import sys,json; d=json.load(sys.stdin); print($1)"; }
show() { python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat; }

# req_code METHOD URL JSON_BODY: 打印响应体（美化）并在末尾标注 HTTP 状态码
req_code() {
  local method="$1" url="$2" body="$3" resp code
  resp=$(curl -sS -X "$method" "$url" -H 'Content-Type: application/json' \
    -d "$body" -w $'\n__HTTP__%{http_code}')
  code="${resp##*__HTTP__}"
  echo "${resp%$'\n__HTTP__'*}" | show
  echo "----> HTTP $code"
}

echo "== 0. 健康检查 =="
curl -sS "$BASE/health" | show

echo
echo "== 1. 创建工单：新版 5 页（补白到 8 页，2 张印张）+ 3 张旧印张 =="
RESP=$(curl -sS -X POST "$BASE/work-orders" -H 'Content-Type: application/json' -d '{
  "pages": ["COVER", "P2", "P3", "P4", "P5"],
  "old_sheets": [
    {"id": "S1", "front": {"left": null, "right": "COVER"}, "back": null},
    {"id": "S2", "front": null, "back": {"left": "P4", "right": "P5"}},
    {"id": "S3", "front": {"left": "OLD", "right": "STUFF"}, "back": null}
  ]}')
echo "$RESP" | show
OID=$(echo "$RESP" | pick "d['work_order_id']")
D0=$(echo "$RESP" | pick "d['positions'][0]['dispatch_id']")
D1_OLD=$(echo "$RESP" | pick "d['positions'][1]['dispatch_id']")
echo "--> 位置 0 用旧纸 S1（只需补印背面），位置 1 用旧纸 S2（只需补印正面），S3 配不上未用，新纸 0 张"

echo
echo "== 2. 位置 0 凭派工确认完工 =="
curl -sS -X POST "$BASE/work-orders/$OID/positions/0/confirm" \
  -H 'Content-Type: application/json' -d "{\"dispatch_id\": \"$D0\"}" | show

echo
echo "== 3. 报废未完工的旧纸 S2，自动重排（完工的 S1 留在原位） =="
RESP=$(curl -sS -X POST "$BASE/work-orders/$OID/scrap" \
  -H 'Content-Type: application/json' -d '{"sheet_ids": ["S2"]}')
echo "$RESP" | show
D1_NEW=$(echo "$RESP" | pick "d['positions'][1]['dispatch_id']")
echo "--> 位置 1 改领新纸（正背面都要印），旧派工 $D1_OLD 已退回，新派工 $D1_NEW"

echo
echo "== 4. 用已退回的旧派工确认位置 1（应 409 被拒绝） =="
curl -sS -o /dev/null -w "HTTP %{http_code}\n" -X POST \
  "$BASE/work-orders/$OID/positions/1/confirm" \
  -H 'Content-Type: application/json' -d "{\"dispatch_id\": \"$D1_OLD\"}"

echo
echo "== 5. 用新派工确认位置 1 =="
curl -sS -X POST "$BASE/work-orders/$OID/positions/1/confirm" \
  -H 'Content-Type: application/json' -d "{\"dispatch_id\": \"$D1_NEW\"}" | show

echo
echo "== 6. 纯空白面免印：1 页新版，背面全空白 =="
curl -sS -X POST "$BASE/work-orders" -H 'Content-Type: application/json' -d '{
  "pages": ["ONLY"],
  "old_sheets": []
}' | show

echo
echo "################################################################"
echo "# 修复场景：旧印张编号恰好叫 NEW（不能与「领新纸」哨兵混淆）      #"
echo "################################################################"

echo
echo "== 7. 建单：唯一一张旧纸 id=\"NEW\"，正面已印、背面未印 =="
echo "   4 页 A B C D 拼为 1 个位置：正面 {左 D, 右 A}，背面 {左 B, 右 C}"
RESP=$(curl -sS -X POST "$BASE/work-orders" -H 'Content-Type: application/json' -d '{
  "pages": ["A", "B", "C", "D"],
  "old_sheets": [
    {"id": "NEW", "front": {"left": "D", "right": "A"}, "back": null}
  ]}')
echo "$RESP" | show
OID2=$(echo "$RESP" | pick "d['work_order_id']")
D2_OLD=$(echo "$RESP" | pick "d['positions'][0]['dispatch_id']")
echo "--> use 仍是 \"NEW\"，但 paper_source=\"old\"（复用旧纸），只补印背面；summary 计入 old_sheets_used"

echo
echo "== 8. 报废这张未完工的 \"NEW\" 旧纸并重排 =="
RESP=$(curl -sS -X POST "$BASE/work-orders/$OID2/scrap" \
  -H 'Content-Type: application/json' -d '{"sheet_ids": ["NEW"]}')
echo "$RESP" | show
D2_NEW=$(echo "$RESP" | pick "d['positions'][0]['dispatch_id']")
echo "--> paper_source 变为 \"new\"，待印面重列为 [front, back]，派工号已换发"

echo
echo "== 9. 用原派工号确认（应 409 被拒收） =="
req_code POST "$BASE/work-orders/$OID2/positions/0/confirm" \
  "{\"dispatch_id\": \"$D2_OLD\"}"

echo
echo "== 10. 用新派工号确认（应 200） =="
curl -sS -X POST "$BASE/work-orders/$OID2/positions/0/confirm" \
  -H 'Content-Type: application/json' -d "{\"dispatch_id\": \"$D2_NEW\"}" | show

echo
echo "== 11. 已完工的同名旧纸不能报废（应 409） =="
RESP=$(curl -sS -X POST "$BASE/work-orders" -H 'Content-Type: application/json' -d '{
  "pages": ["A", "B", "C", "D"],
  "old_sheets": [
    {"id": "NEW",
     "front": {"left": "D", "right": "A"},
     "back": {"left": "B", "right": "C"}}
  ]}')
OID3=$(echo "$RESP" | pick "d['work_order_id']")
D3=$(echo "$RESP" | pick "d['positions'][0]['dispatch_id']")
curl -sS -o /dev/null -w "先确认完工: HTTP %{http_code}\n" -X POST \
  "$BASE/work-orders/$OID3/positions/0/confirm" \
  -H 'Content-Type: application/json' -d "{\"dispatch_id\": \"$D3\"}"
echo "--> 再报废该已完工的 NEW 旧纸："
req_code POST "$BASE/work-orders/$OID3/scrap" '{"sheet_ids": ["NEW"]}'
