---
name: framer-project-automation
description: Use when 要改 Framer 项目（换色卡/改文案/换版式）或用官方模板起站。
metadata:
  trigger: Framer, framer mcp, mcp.framer.com, 模板改站, remix 模板, 换 Framer 颜色, framer 导出 HTML
---

# 用 MCP 驱动 Framer 项目

**何时用**：要把一个站搬进 Framer、按模板起站、或在已有 Framer 项目里批量改设计
（换色卡、换文案、改版式）。

**一句话**：Framer 有官方远程 MCP，能读写项目树（canvas / 组件 / CMS），
但它**没有导出 HTML**，也没有“给节点拍图”的接口 —— 视觉验收只能靠发布后的地址。

---

## §1 接上（一次就够）

```bash
hermes mcp add framer --url https://mcp.framer.com/mcp --auth oauth
```

OAuth 流程的两个坑：

```
① CLI 不监听回调端口 —— 浏览器打开 127.0.0.1:27890/callback 会 ERR_CONNECTION_REFUSED
   这是正常的：授权在 Framer 侧已完成，token 会写到 mcp-tokens/framer.json
② 流程末尾会问 "Save config anyway? [y/N]" 和 "Enable all 9 tools? [Y/n/select]"
   用 PTY 跑并把 y 提交进去；stdin 关掉（/dev/null）会默认 No，配置不落盘，白走一遍
```

接上后 `hermes mcp list` 应显示 `framer ✓ enabled`。**新会话才拿得到这些工具**；
当前会话可以用脚本直连 MCP（见 `references/framer-mcp-api.md`）。

---

## §2 九个工具，真正有用的四个

```
list_workspaces     工作区 + role + plan + permissions（本例 free / create_project）
list_projects       项目列表（返回带 site-thumbnail 截图 URL）
create_project      {title, workspaceId, remixLink} —— remixLink 来自模板页的 “Remix for Free”
open_project        {projectId} → "Pass session AB12cd" ← 后面所有操作都要带它
exec                {session, program} —— 跑 JS，改项目树；唯一的“手”
read_docs           {session, path} —— 如 context.md（字体 / 可用 shader / skills）
```

★ `open_project` 每次占一个**活跃会话**；多开几次会撞
`Your account has reached its active session limit`，要等几分钟自然过期。
一次 open、一个 exec 里把能做的做完，别一步一 open。

---

## §3 模板起站：remix 比自己搭快，但要先说清代价

```
1  marketplace 挑 Free 模板，先看它的 Show Preview
2  create_project {title, workspaceId, remixLink:"https://framer.link/<id>?duplicateType=siteTemplate"}
3  open_project 拿 session
4  exec 里先读结构（§4），再改
```

★ 模板多是**代理站 / 工作室站**结构（多页面 + 大量组件实例 + CMS），改成一件艺术装置
往往要重画主视觉；只改文案会得到“换了字的模板”。动手前把这句话说给用户。

★ 用户说“我做的 UI 很丑，想基于模板改”时，**别继续调自己那版 CSS** ——
换基底是正确响应，但要同时说明代价（模板的版式逻辑不是为你的作品写的）。

---

## §4 读结构

```js
api.tree.get(id)              // 节点对象（children / light / dark / name / type）
api.tree.walk(rootId, fn)     // ★ 必须传 root id；walk(fn) 报 "expected a node id"
api.tree.root.id              // RootNode；它 children 是页面/组件/token 列表
api.tree.getInnerText(id)     // 文本节点内容
api.serialize(id)             // 序列化（也要 id）
```

```
✗ api.tree.getNodesOfTypes(["WebPageNode"]) → expected non-empty string types
  列页面 = 遍历 root.children 按 node.type 过滤
✗ api.serialize() / api.tree.walk(fn)        → 都需要 id
```

---

## §5 换色卡：改 color token，不逐节点改 fill

颜色是 `ColorStyleTokenNode` 列表（`api.tree.get("colorStyles")`），每个 token 同时有
`light` / `dark`：

```js
api.tree.patch("<token-id>", { light: "#111111", dark: "#111111" });
```

映射按**角色**做：`Surface*` → 底、`Content*` → 字、`Primary` → 强调。
改完**回读**（`n.light`）确认，别信 patch 的返回值。`n.value` 是 null，读不到颜色。

---

## §6 视觉验收：只有一条路

```
api.tree.screenshot(pageId)   → 返回空对象（没有像素）
api.tree.toSVG(pageId)        → "must be a vector, shape, or SVG node"（页级不行）
api.screenshot(url)           → 只接受 URL，不接受节点 id
```

要么**用户自己在编辑器看**（`https://framer.com/projects/<id>`），
要么 **publish 拿公开地址**（`api.publishing.status` → `publish`），再去抓那一页。

★ 发布是公开行为，**先问再发**；`status` 会告诉你 `target` 与是否已有 production URL。

---

## §7 交付口径

```
□ 说清改了哪几层：token / 文案 / 版式，各改了什么
□ 没发布就明说“没发布，只有编辑器链接”
□ 发布过就给 URL，并说明它是公开的、可下线
```

细节（工具签名、session 解析、探针脚本）→ `references/framer-mcp-api.md`

---

> **A11 发布试点 v2**：本快照相对 v1 仅在文末追加这条注记，用于验证「旧任务锁 v1、编辑后发布 v2」；Hermes 原目录未被修改。
