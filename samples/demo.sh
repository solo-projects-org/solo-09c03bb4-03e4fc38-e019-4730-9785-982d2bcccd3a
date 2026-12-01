#!/usr/bin/env bash
# 跨站月更正端到端演示（假设网页已在 http://localhost:8000 运行）。
# 用法：bash samples/demo.sh
set -euo pipefail
BASE="${BASE:-http://localhost:8000}"
q() { curl -sG "$BASE/api/station-month" --data-urlencode "station=$1" --data-urlencode "month=$2"; }
show() { q "$1" "$2" | python3 -c "
import json,sys
d=json.load(sys.stdin)
print(f\"  $1/$2  核定={d['total_net_kg']}  已归属={d['allocated_kg']}  差额={d['unallocated_kg']}  各区={ {x['source_district']:x['net_kg'] for x in d['districts']} }\")
"; }

echo '== 1. 导入四个站月核定总量 =='
curl -s -X POST "$BASE/api/totals/import" -F "file=@$(dirname "$0")/01_totals.csv"; echo

echo '== 2. 首批 4 车磅单，登记并核准 =='
B1=$(curl -s -X POST "$BASE/api/batches/upload" \
  -F "file=@$(dirname "$0")/02_waybills_initial.csv" | python3 -c "import json,sys;print(json.load(sys.stdin)['batch_id'])")
curl -s -X POST "$BASE/api/batches/$B1/approve"; echo
show 东站 2026-11

echo '== 3. 跨站月更正批次（T001 东站→西站；T003 11月→10月）=='
B2=$(curl -s -X POST "$BASE/api/batches/upload" \
  -F "file=@$(dirname "$0")/03_waybills_cross_station_month_correction.csv" \
  | python3 -m json.tool --no-ensure-ascii)
echo "$B2"
B2_ID=$(echo "$B2" | python3 -c "import json,sys;print(json.load(sys.stdin)['batch_id'])")
curl -s -X POST "$BASE/api/batches/$B2_ID/approve"; echo

echo '== 4. 更正后各站月归属 =='
show 东站 2026-11
show 东站 2026-10
show 西站 2026-11

echo '== 5. 退回演示：缺核定总量（南站）+ 东站11月超限，整批退回 =='
B3=$(curl -s -X POST "$BASE/api/batches/upload" \
  -F "file=@$(dirname "$0")/04_waybills_reject_demo.csv" \
  | python3 -c "import json,sys;print(json.load(sys.stdin)['batch_id'])")
curl -s -X POST "$BASE/api/batches/$B3/approve"; echo
echo '== 6. 批内票号重复，上传即拒收（不产生批次）=='
curl -s -X POST "$BASE/api/batches/upload" \
  -F "file=@$(dirname "$0")/05_waybills_duplicate_ticket.csv"; echo
