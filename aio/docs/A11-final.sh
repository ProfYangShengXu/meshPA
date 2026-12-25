#!/usr/bin/env bash
# A11 最终验收输出：三条断言 + 清单 + 摘要对比。只读/写本仓库 data/skills。
set +e
cd /mnt/c/Users/45140/OneDrive/Desktop/code/All_in_one_mcp || exit 1
PY=/mnt/.a11venv/bin/python
PYMCP=/mnt/.a11venv-mcp/bin/python
D1=sha256:37b6aa2789ca41ebf7486b63802336cd7b26ec871c81952789366def18ffe362
C1=sha256:89cce1fbf3692c56711d99460c97094cba33cff2c4b26e8d1a1ec87ae356b9dd
D2=sha256:e1b0d715ba0617575485def2ddb1deef245ea380285b29ae14f551dd907d480f
C2=sha256:68846abc18c6ac43e07b639e51a3fde0ae950670145de26e0b13976818bc2733

echo "## 0. 环境与试点技能事实"
$PY -V
$PY - <<'PY'
import json
p='/mnt/c/Users/45140/AppData/Local/hermes/skills/.usage.json'
d=json.load(open(p,encoding='utf-8'))['framer-project-automation']
print('hermes .usage.json / framer-project-automation:', {k:d[k] for k in ('use_count','view_count','last_used_at','last_viewed_at','state')})
PY
echo "hermes source digest:"
$PY - <<'PY'
from ingest import publish
print(publish.skill_digest('/mnt/c/Users/45140/AppData/Local/hermes/skills/framer-project-automation'))
PY

echo
echo "## 1. T-A11-1 旧任务仍拿 v1（v2 已发布）"
$PY -m app.main --encoder hashing --call framer-project-automation \
  --skill-digest "$D1" --catalog-digest "$C1" --caller old-task --session old-task-001 \
  > docs/A11-old-task-v1-body.txt 2>docs/A11-old-task-v1.err
echo "call exit=$?"
sha256sum docs/A11-v1-body.txt docs/A11-old-task-v1-body.txt
echo "旧任务正文里 v2 注记出现次数: $(grep -c 'A11 发布试点 v2' docs/A11-old-task-v1-body.txt)"
echo "新任务（重新 search 后）拿 v2:"
$PY -m app.main --encoder hashing --call framer-project-automation \
  --skill-digest "$D2" --catalog-digest "$C2" --caller new-task --session new-task-001 \
  > docs/A11-new-task-v2-body.txt 2>docs/A11-new-task-v2.err
echo "call exit=$?"
sha256sum docs/A11-new-task-v2-body.txt
echo "v2 注记出现次数: $(grep -c 'A11 发布试点 v2' docs/A11-new-task-v2-body.txt)"

echo
echo "## 2. T-A11-2 不存在的 digest / 未带 digest / 不存在的 catalog"
$PY -m app.main --encoder hashing --call framer-project-automation \
  --skill-digest "sha256:0000000000000000000000000000000000000000000000000000000000000000" \
  --catalog-digest "$C2" --caller task
echo "unknown digest exit=$?"
$PY -m app.main --encoder hashing --call framer-project-automation --caller task
echo "missing digest exit=$?"
$PY -m app.main --encoder hashing --call framer-project-automation \
  --skill-digest "$D2" --catalog-digest "sha256:1111111111111111111111111111111111111111111111111111111111111111" --caller task
echo "unknown catalog exit=$?"

echo
echo "## 3. T-A11-3 dsh 经 MCP stdio 加载（Hermes 本地 use_count=0）"
$PYMCP /mnt/.a11_mcp_probe.py
echo "mcp probe exit=$?"
EV=$($PY - <<'PY'
from ingest import publish
ev=[e for e in publish.read_events('data/skills', skill_id='framer-project-automation', kind='loading') if e['caller']=='dsh' and e['result']=='ok']
print(ev[-1]['event_id'])
PY
)
echo "追加宿主验收 outcome -> $EV"
$PY -m ingest.publish outcome --event-id "$EV" --outcome accepted --detail "dsh 侧验收通过"
echo
echo "加载事件（loading + outcome）:"
$PY -m ingest.publish events --skill-id framer-project-automation
echo
echo "使用统计与归档判据（hermes_usage=0）:"
$PY -m ingest.publish usage --skill-id framer-project-automation --hermes-usage 0

echo
echo "## 4. 发布索引与摘要"
$PY -m ingest.publish index
echo
echo "快照只读位（v1）:"
ls -l "data/skills/published/framer-project-automation/$D1" "data/skills/published/framer-project-automation/$D1/references"
echo "快照只读位（v2）:"
ls -l "data/skills/published/framer-project-automation/$D2" "data/skills/published/framer-project-automation/$D2/references"
