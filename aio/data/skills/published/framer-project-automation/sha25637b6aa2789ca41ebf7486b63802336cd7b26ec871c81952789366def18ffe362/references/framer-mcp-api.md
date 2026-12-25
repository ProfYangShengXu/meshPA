# Framer MCP：接口事实与探针

来源：2026-11-23，给《倒影》展示站在 Framer 里起一个模板基底时实测。
服务端 `https://mcp.framer.com/mcp`（remote MCP，OAuth，scope `mcp:project`）。

## 1. 端点事实

```
GET  https://mcp.framer.com/mcp   → 401 {"error":"invalid_token"}（存在但要 OAuth）
POST 同上，头需 Authorization: Bearer <access_token>
           Accept: application/json, text/event-stream
响应是 SSE（`event: message` + `data: {...}`），不是纯 JSON
```

## 2. 本地 token 与配置

```
~/AppData/Local/hermes/mcp-tokens/framer.client.json   客户端注册（~300 B）
~/AppData/Local/hermes/mcp-tokens/framer.json          access / refresh token + expires_at
~/AppData/Local/hermes/mcp-tokens/framer.meta.json
~/AppData/Local/hermes/config.yaml                     mcp 段里有 framer 条目
```

OAuth 授权 URL 形如：

```
https://api.framer.com/auth/oauth/authorize?response_type=code&client_id=...
  &redirect_uri=http%3A%2F%2F127.0.0.1%3A27890%2Fcallback&state=...
  &code_challenge=...&code_challenge_method=S256
  &resource=https%3A%2F%2Fmcp.framer.com%2Fmcp&scope=mcp%3Aproject
```

**state 一次性**：进程死了旧 URL 就失效，要让用户重新点新 URL。

## 3. 直连脚本骨架（新会话前也能用）

```python
import json, urllib.request
from pathlib import Path

ACCESS = json.loads((Path.home() / "AppData/Local/hermes/mcp-tokens/framer.json")
                    .read_text(encoding="utf-8"))["access_token"]
URL = "https://mcp.framer.com/mcp"

def rpc(payload, sid=None):
    h = {"Content-Type": "application/json",
         "Accept": "application/json, text/event-stream",
         "Authorization": f"Bearer {ACCESS}"}
    if sid:
        h["Mcp-Session-Id"] = sid
    req = urllib.request.Request(URL, data=json.dumps(payload).encode(), headers=h, method="POST")
    with urllib.request.urlopen(req, timeout=300) as r:
        return r.headers.get("Mcp-Session-Id"), r.read().decode("utf-8", "ignore")
```

有两个不同的 session，别混：HTTP 层 `Mcp-Session-Id`（常为 None）与 Framer 的
**project session handle**（`open_project` 返回的 6 位串）。

```python
import re
session = re.search(r"Pass session (\w+)", open_result_text).group(1)   # 例 vHxfGi
```

## 4. exec 的运行时

`program` 是一段 JS，**支持 `await`**（`toSVG` / `screenshot` / `publishing.*` 都是 Promise）。
返回值包在 `{"output":{"result":...}}` 里。

业务报错也是正常返回：`{"output":{"error":"Agent script line 3 ... AgentScriptApiError: ..."}}`。

`api` 顶层键（实测）：

```
tree files images components controls store load analyze search icons modules
skills guides publishing comments serialize serializeNodes replaceText paginate
screenshot getFontDefinition fonts updateProject getCapabilities analytics automations
```

`api.tree` 常用键：

```
get insert patch remove move duplicate walk getNodesOfTypes getRect toSVG screenshot
serialize serializeNodes replaceText getInnerText autofit getParentNodeFor getAncestorsFor
listBranches createBranch switchBranch mergeBranch getBranchChanges history
```

## 5. 模板 remix

```json
{"name":"create_project",
 "arguments":{"title":"倒影 · 现场","workspaceId":"<uuid>",
              "remixLink":"https://framer.link/fs496Bx?duplicateType=siteTemplate"}}
→ {"projectId":"SUtGTRxsPARH18PWAB77","url":"https://framer.com/projects/..."}
```

`remixLink` = 模板页 “Remix for Free” 按钮的地址；付费模板要先买。

## 6. 一个模板项目的结构（Brog，free）

```
RootNode.children = 53
  7 × WebPageNode（Home / Contact / Home / 404 / Article / Page / Legal）
  colorStyles       ColorStyleTokenListNode → 17 个 token
  components        20+（Hero / Navigation / Button / Card/Works / FAQ Single …）
  contentManagement CMS 集合
页面深度可到 9 层（Frame → Frame → Frame → RichTextNode → TextBlock → TextRun）
```

改文案不要遍历 RichText，优先 `api.tree.replaceText(id, text)`。

## 7. 读色卡

```js
api.tree.get("colorStyles").children.forEach(c => {
  const id = typeof c === "string" ? c : c.id;
  const n  = api.tree.get(id);
  // n.name / n.light / n.dark ；n.value 是 null
});
```

Brog 的 17 个 token：`Content 50/60/70/40/100`、`Content100`、`Content Inverted 100`、
`Surface 0/1/90`、`Dark`、`Error 50/100`、`Success`、`50`、`100`、`Primary`。

## 8. 发布

```js
await api.publishing.status();
// {status:"ready", stagingEnabled:false, target:"production", urls:{production:""},
//  errors:[], warnings:[{title:"Form has no destinations",blocking:false}], changesCount:0}
await api.publishing.publish();
```

**没有任何“导出静态站 / 下载 HTML”的方法。** `stagingEnabled:false` 时 staging URL 不可用。

## 9. 会话上限

```
Your account has reached its active session limit.
Please wait a few minutes for unused sessions to expire, then try again. (ref 0c032e)
```

每次 `open_project` 占一个且不会自动关；实测等 ~4 分钟恢复。
**把读 / 改合并进一个 exec program** 是省会话的唯一办法。
