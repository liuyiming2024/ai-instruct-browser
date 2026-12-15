#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
mcp_server.py —— 共览的 MCP 接入层（stdio / JSON-RPC 2.0，零额外依赖）

为什么有它：
  「方便所有 AI 使用一个浏览器」不能只停在「有一套 HTTP API」。
  AI 客户端认的是 MCP 工具，所以这里把共览的指令 API 包成标准 tools，
  任何支持 stdio MCP 的客户端加几行配置就能连，不用自己拼 curl。

  只做薄薄一层协议转换：不复制浏览器逻辑、不复制账号逻辑、不落存档。
  归属与范围全由服务端按 x-grant 判定，本进程只是把令牌带上。

运行（在 AI 所在的机器上）：
  IB_ENDPOINT=https://<Space>.hf.space  IB_GRANT=ibg_...  python3 mcp_server.py

环境变量：
  IB_ENDPOINT  共览服务地址，默认 http://127.0.0.1:8765
  IB_GRANT     AI 委托令牌（推荐，可限空间/只读/期限/撤销）
  IB_X_SESSION 主站账号会话令牌（人用，全权；给 AI 不建议）
  IB_SESSION   空间名，默认 default
  IB_TIMEOUT   单次请求超时秒数，默认 60

协议：一行一个 JSON-RPC 对象（stdio 传输的换行分隔形式）。
  实现 initialize / tools/list / tools/call / ping；
  notifications/* 不回包。
"""

import json
import os
import sys

import requests

ENDPOINT = os.environ.get("IB_ENDPOINT", "http://127.0.0.1:8765").rstrip("/")
GRANT = os.environ.get("IB_GRANT", "")
X_SESSION = os.environ.get("IB_X_SESSION", "")
SPACE = os.environ.get("IB_SESSION", "default")
TIMEOUT = float(os.environ.get("IB_TIMEOUT", "60"))


def headers():
    h = {"Content-Type": "application/json"}
    if GRANT:
        h["x-grant"] = GRANT
    elif X_SESSION:
        h["x-session"] = X_SESSION
    return h


def api(method, path, **kw):
    """调共览服务。返回 (ok, 数据或错误文本)。"""
    try:
        r = requests.request(method, ENDPOINT + path,
                             headers=headers(), timeout=TIMEOUT, **kw)
        try:
            d = r.json()
        except Exception:
            return False, "HTTP %d: %s" % (r.status_code, r.text[:200])
        if r.status_code >= 400:
            hint = ""
            if r.status_code == 401:
                if "paused" in str(d.get("error", "")):
                    hint = "（该接入已被暂停，请让账号持有者在工作台点「恢复」）"
                else:
                    hint = "（令牌无效/已撤销/已过期；请让账号持有者在工作台重新签发）"
            elif r.status_code == 403:
                hint = "（超出授权范围：只读授权不能操作，或访问了未授权的空间）"
            return False, "%s %s" % (d.get("error", "HTTP %d" % r.status_code), hint)
        return True, d
    except Exception as e:
        return False, "连不上共览服务 %s：%s" % (ENDPOINT, e)


def to_int(v, default=0):
    """把 AI 传来的数字参数收口：非法值回退默认，绝不抛异常。

    MCP 是长驻 stdio 进程，一条坏参数（如 since="abc"、rev=null）若让
    int() 抛异常且没人接，整个工具会退出，AI 客户端从此失去连接。
    """
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def compact(d, limit=12000):
    """存档可能很大，给模型看的文本要收口。"""
    t = json.dumps(d, ensure_ascii=False, indent=2)
    return t if len(t) <= limit else t[:limit] + "\n…（已截断，需要完整内容请用 ib_archive）"


def brief_state(d):
    """给 AI 的最小循环：版本 + 可交互元素 + 正文，不灌整份 DOM。

    ⚠ refs 里只有 tag/role/name/key；按钮的可见文字在 nodes 的 text 字段。
      不给 AI 文案的话，它看到 'e1 button' 根本不知道能点什么。
    """
    st = d.get("state") or {}
    refs = st.get("refs") or {}
    by_ref = {}
    for n in (st.get("nodes") or []):
        if isinstance(n, dict) and n.get("ref"):
            by_ref[n["ref"]] = n
    items = []
    if isinstance(refs, dict):
        pairs = list(refs.items())
    elif isinstance(refs, list):
        pairs = [(v.get("ref"), v) for v in refs if isinstance(v, dict)]
    else:
        pairs = []
    for ref, v in pairs[:120]:
        v = v if isinstance(v, dict) else {}
        n = by_ref.get(ref, {})
        label = (v.get("name") or n.get("name") or n.get("text")
                 or n.get("value") or v.get("key") or "")
        items.append("%s  %s  %s" % (ref, v.get("tag") or n.get("tag", ""),
                                     str(label).replace("\n", " ")[:70]))
    return {"rev": d.get("rev"), "url": st.get("url"), "title": st.get("title"),
            "text": (st.get("text") or "")[:4000],
            "interactive": items,
            "hint": "用 ib_click / ib_type 带上 ref，或用 ib_line 发任意一行指令"}


TOOLS = [
    {"name": "ib_open",
     "description": "在真实浏览器里打开一个网址。返回本次变动与新版本号。",
     "inputSchema": {"type": "object", "properties": {
         "url": {"type": "string", "description": "要转接的网址"}},
         "required": ["url"]}},
    {"name": "ib_snapshot",
     "description": "读取当前页面存档的精简视图：版本号、标题、正文、可交互元素及其 ref 编号。"
                    "AI 每次动手前先调它，再用 ref 发指令。",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "ib_line",
     "description": "下发一行纯指令到真实 Chrome 执行，如 'click e1'、'type e2 你好'、"
                    "'eval document.title'、'snapshot'、'back'、'wait 500'。"
                    "返回执行结果、新版本号与本次变动。",
     "inputSchema": {"type": "object", "properties": {
         "line": {"type": "string", "description": "一行指令"}},
         "required": ["line"]}},
    {"name": "ib_click",
     "description": "点击 ib_snapshot 里给出的某个 ref。",
     "inputSchema": {"type": "object", "properties": {
         "ref": {"type": "string", "description": "如 e1"}}, "required": ["ref"]}},
    {"name": "ib_type",
     "description": "在某个 ref 里输入文本。",
     "inputSchema": {"type": "object", "properties": {
         "ref": {"type": "string"}, "text": {"type": "string"}},
         "required": ["ref", "text"]}},
    {"name": "ib_state",
     "description": "取全量存档或指定版本之后的增量变动。",
     "inputSchema": {"type": "object", "properties": {
         "since": {"type": "integer", "description": "只取该版本之后的 diff，0 或缺省取全量"},
         "full": {"type": "boolean", "description": "是否包含完整节点表"}}}},
    {"name": "ib_archive",
     "description": "取某一版本的完整存档（含渲染后 HTML）。内容可能较大。",
     "inputSchema": {"type": "object", "properties": {
         "rev": {"type": "integer", "description": "版本号；缺省取最新"}}}},
    {"name": "ib_timeline",
     "description": "列出本空间的存档版本（版本号、时间、标题、节点数、变动摘要）。"
                    "想知道「刚才发生了什么」或要回放某一步时用。",
     "inputSchema": {"type": "object", "properties": {
         "limit": {"type": "integer", "description": "最多返回几版，默认 60"}}}},
    {"name": "ib_replay",
     "description": "取回某一历史版本的完整页面存档（含渲染后 HTML）。",
     "inputSchema": {"type": "object", "properties": {
         "rev": {"type": "integer", "description": "版本号，来自 ib_timeline"}},
         "required": ["rev"]}},
    {"name": "ib_compare",
     "description": "比对任意两版页面存档，列出新增/删除/变化的节点与字段。"
                    "b 缺省为最新版。想确认某次操作到底改了什么时用。",
     "inputSchema": {"type": "object", "properties": {
         "a": {"type": "integer", "description": "起始版本号，来自 ib_timeline"},
         "b": {"type": "integer", "description": "目标版本号，缺省为最新版"}},
         "required": ["a"]}},
    {"name": "ib_ops",
     "description": "查看最近的操作记录：谁（人或哪张授权）、下发了什么指令、结果、产生的版本号。"
                    "怀疑某一步没生效或想核对 AI 做过什么时用。",
     "inputSchema": {"type": "object", "properties": {
         "limit": {"type": "integer", "description": "最多返回几条，默认 60"},
         "space": {"type": "string", "description": "只看某个空间；委托令牌只能看授权内的空间"}}}},
    {"name": "ib_spaces",
     "description": "列出当前接入可见的空间及各空间的最新版本、存档数、占用体量。"
                    "换空间前先看有哪些，别猜名字。",
     "inputSchema": {"type": "object", "properties": {}}},
    {"name": "ib_whoami",
     "description": "查看当前接入方式、归属账号、授权范围与有效期。",
     "inputSchema": {"type": "object", "properties": {}}},
]


def call_tool(name, args):
    ok = True
    if name == "ib_open":
        ok, d = api("POST", "/api/open", json={"session": SPACE, "url": args.get("url", "")})
    elif name == "ib_snapshot":
        ok, d = api("GET", "/api/state", params={"session": SPACE, "full": "1"})
        if ok:
            d = brief_state(d)
    elif name == "ib_line":
        ok, d = api("POST", "/api/command",
                    json={"session": SPACE, "line": args.get("line", "")})
    elif name == "ib_click":
        ok, d = api("POST", "/api/command",
                    json={"session": SPACE, "line": "click " + str(args.get("ref", ""))})
    elif name == "ib_type":
        ok, d = api("POST", "/api/command",
                    json={"session": SPACE,
                          "line": "type %s %s" % (args.get("ref", ""), args.get("text", ""))})
    elif name == "ib_state":
        since = to_int(args.get("since"), 0)
        p = {"session": SPACE}
        if since:
            p["since"] = since
        if args.get("full"):
            p["full"] = "1"
        ok, d = api("GET", "/api/state", params=p)
    elif name == "ib_archive":
        p = {"session": SPACE}
        rev = to_int(args.get("rev"), 0)
        if rev:
            p["rev"] = rev
        ok, d = api("GET", "/api/archive", params=p)
    elif name == "ib_timeline":
        lim = to_int(args.get("limit"), 60)
        ok, d = api("GET", "/api/timeline",
                    params={"session": SPACE, "limit": max(1, min(lim, 200))})
    elif name == "ib_replay":
        rv = to_int(args.get("rev"), 0)
        p = {"session": SPACE}
        if rv:
            p["rev"] = rv
        ok, d = api("GET", "/api/archive", params=p)
    elif name == "ib_compare":
        p = {"session": SPACE, "a": to_int(args.get("a"), 0)}
        bv = to_int(args.get("b"), 0)
        if bv:
            p["b"] = bv
        ok, d = api("GET", "/api/compare", params=p)
    elif name == "ib_ops":
        lim = to_int(args.get("limit"), 60)
        p = {"session": SPACE, "limit": max(1, min(lim, 200))}
        if args.get("space"):
            p["space"] = args["space"]
        ok, d = api("GET", "/api/ops", params=p)
    elif name == "ib_spaces":
        ok, d = api("GET", "/api/spaces")
    elif name == "ib_whoami":
        ok, d = api("GET", "/api/whoami")
    else:
        return {"content": [{"type": "text", "text": "未知工具: " + name}],
                "isError": True}
    text = compact(d) if ok else str(d)
    return {"content": [{"type": "text", "text": text}],
            "isError": not ok}


def handle(msg):
    """返回要写回 stdout 的对象，或 None（通知不回包）。"""
    mid = msg.get("id")
    method = msg.get("method", "")
    if method.startswith("notifications/") or mid is None:
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    if method == "initialize":
        return ok({"protocolVersion": "2024-11-05",
                   "capabilities": {"tools": {"listChanged": False}},
                   "serverInfo": {"name": "gonglan-browser", "version": "1.0.0"}})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        p = msg.get("params") or {}
        try:
            result = call_tool(p.get("name", ""), p.get("arguments") or {})
        except Exception as e:
            # 单个工具的异常只回这一条，绝不能让长驻进程退出。
            return ok({"content": [{"type": "text",
                                    "text": "工具执行失败: %s" % e}],
                       "isError": True})
        return ok(result)
    return {"jsonrpc": "2.0", "id": mid,
            "error": {"code": -32601, "message": "Method not found: " + method}}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        try:
            out = handle(msg)
        except Exception as e:
            # 兜底：即便 handle 自身抛错（畸形 params 等），也按 JSON-RPC 规范
            # 回一条 error，保持进程存活，后续请求照常服务。
            out = {"jsonrpc": "2.0", "id": msg.get("id"),
                   "error": {"code": -32603, "message": "内部错误: %s" % e}}
        if out is not None:
            sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
