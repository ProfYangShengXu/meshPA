# Superagent 本地只读看板

在 D:/code/xys-superagent-prototype 下使用 PowerShell。默认 8788 在验收时已有监听者，未停止它。建议使用 18788。

```powershell
$py = 'C:/Users/45140/AppData/Local/Programs/Python/Python312/python.exe'
& $py -B web/serve.py --port 18788
```

打开 http://127.0.0.1:18788/ 。Ctrl+C 结束。服务和检查脚本仅依赖标准库，无需构建。只绑定本机回环地址，无鉴权，勿转发端口。截图含真实工单内容。

## API 和统计范围

只读 GET。SQLite 通过 mode=ro 和 query_only 打开，不用 immutable，能读取 WAL。点击刷新或进入页面时重新查询，无后台轮询，各库不保证同一时刻快照。无文件预览或派单写入接口。

- /api/graph — prod/ledger.db 的 tickets 与 triggers 按 source_id、external_id 关联，限定 inbox、yang。KPI、图例为全部符合条件的工单，浏览器按执行者、阶段、时间筛选后取最近 N 张（默认 40）。每条泳道显示 thread 尾号，悬停看全名，箭头表示建票先后。绑定取最近 5000 条 workflow_attempt 中每票最新一条；无 observed_binding_id 不认定绑定。
- /api/ticket?id=票号 — 同库 tickets、records，按 ticket_id 排除 batch 和 pass，倒序 100 条，加 &before=最早seq 翻页。另取该票最近 100 次 workflow_attempt。C:/Users/45140/AppData/Local/contactor/tasks.db 的 tasks.contextId 对应票号。任务和 artifacts 原样展示，stdout 无结构化路径时不从文字推断。
- /api/messages?id=票号 — tasks 和 messages 按 taskId 关联，最后 50 条，按 ts、messageId 升序。滚到顶部或点加载更早消息，传 &ts=最早ts&cursor=最早messageId。原始 agent 角色保留，非 text 内容折叠。
- /api/profiles — C:/Users/45140/OneDrive/Desktop/code/All_in_one_mcp/data/capability_objects.toml 的 profile 模板，展开看能力、版本和策略，模板不代表实际绑定。

下列库位于 C:/Users/45140/OneDrive/Desktop/项目/中台：

- /api/ops?days=7 或 30 — ops.db。按本机日历含今天统计 session.started_at、message.ts、tool_call.ts，显示各表最新时间。空白日期为无记录，源可能尚未同步。全表行数含 tool_alias。dispatch、delivery 按 state 全库统计，成功率为 sent / 全部 delivery。artifact 和 cu_run 取最新 20 条，时长为秒。
- /api/evaluation — evidence/asset_index.db，asset、run、grade 最新各 100 条，run_asset 最多 500 条，含 link、external_ref 等全表计数与主库字节数。执行通过率为成功 / (成功 + 失败)，不含 blocked；阻塞占比以展示的运行为分母。grade_status=valid 才计有效。展开运行看原始记录与资产映射。metrics/evidence/sample_metrics.db 的 metric_snapshot 仅显示来源信息，不计入真实指标。缺完整费用、题库或配额来源时明确显示未接入。

## 验收 · 2026-12-25

在服务运行时另开终端，沿用上面的 $py。check.py 不传端口也可以独立执行，会自动启停随机端口服务。两种方式均实测退出码 0。

```powershell
& $py -B web/check.py
& $py -B web/check.py --port 18788
```

实测临时服务由 Python subprocess 启动，用 curl.exe -fsS -w "%{http_code}" URL 对下列七个路径逐一请求，末三位均为 200，响应体均通过 json.loads 和非空断言。check.py 进一步检查结构、消息顺序、事件排除和统计数据，输出如下。

```text
graph 200 56 ms
messages?id=c2fd474182 200 6 ms
ticket?id=c2fd474182 200 72 ms
profiles 200 20 ms
ops?days=7 200 79 ms
ops?days=30 200 121 ms
evaluation 200 22 ms
PASS 58 tickets
```

Playwright 仅用于验收。用 & $py -B - 从标准输入执行下列 Python。实际计时从 Chromium 导航到节点可见，不含启动浏览器。截图见 dispatch.png。

```python
import subprocess as sp,sys,json,time
from playwright.sync_api import sync_playwright
with sp.Popen([sys.executable,'-B','web/serve.py','--port','18788'],stdout=sp.PIPE,stderr=sp.DEVNULL,text=True) as proc:
 try:
  url=proc.stdout.readline().strip()
  assert url.endswith('18788')
  sp.run([sys.executable,'-B','web/check.py','--port','18788'],check=True)
  def curl(path):
   buf=sp.check_output(['curl.exe','-fsS','-w','%{http_code}',url+'/api/'+path])
   assert buf[-3:]==b'200'
   d=json.loads(buf[:-3]);print(path,200,len(buf)-3)
   return d
  g=curl('graph')
  print(g['stages'],g['agents'])
  for path in ['ticket?id='+g['tickets'][0]['id'],'messages?id='+g['tickets'][0]['id'],'ops?days=7','ops?days=30','profiles','evaluation']:assert curl(path)
  with sync_playwright() as pw:
   b=pw.chromium.launch()
   p=b.new_page(viewport={'width':1440,'height':900})
   errors=[]
   p.on('pageerror',lambda e:errors.append(str(e)))
   p.on('console',lambda m:errors.append(m.text) if m.type=='error' else None)
   p.on('requestfailed',lambda r:errors.append(r.url))
   start=time.perf_counter()
   p.goto(url)
   p.wait_for_selector('.node',timeout=3500)
   print('render',round(time.perf_counter()-start,3),p.locator('.node').count())
   p.screenshot(path='web/dispatch.png')
   p.locator('.node').first.click()
   p.wait_for_selector('.msg',timeout=3000)
   print('messages',p.locator('.msg').count(),'events',p.locator('.event').count())
   for route,sel in [('ops','#month'),('evaluation','table'),('profiles','details'),('graph','.node')]:
    p.click(f'nav a[href="#{route}"]')
    p.wait_for_selector(sel,timeout=3000)
    if route=='ops':
     p.click('#month');p.locator('rect').nth(89).wait_for(timeout=3000)
   p.select_option('#limit','')
   p.locator('a[href="#ticket/e46fce034f"]').click()
   p.locator('.msg').nth(18).wait_for(timeout=3000)
   print('long replay',p.locator('.msg').count(),'roles',p.locator('.msg b').all_text_contents()[:3])
   print('errors',errors)
   assert not errors
   b.close()
 finally:proc.terminate()
```

```text
render 0.211 40
messages 1 events 3
long replay 19 roles ['user', 'agent', 'agent']
errors []
```

复测上面的完整脚本前请先释放 18788，脚本会自行启动和终止服务。票数、最新工单和消息条数随 loop 变化。实测 58 条不同 thread，关联消息最多 19 条，未用真实数据覆盖超过 50 条的翻页。评测库 2 次 failed，2 条 unavailable，无有效评分和完整费用。未运行全量 pytest。
