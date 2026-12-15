#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
server.py — 纯指令网页浏览器中转站（服务端）

设计要点（按需求）：
1. 一个真实 Chrome 跑目标网页（CDP 驱动），网页本身可「转接」任意 URL。
2. 不靠持续截图当视频流：每次把页面「所有内容」采集成结构化全量存档
   （渲染后 DOM 树 / 文本 / 表单值 / 链接 / 图片 / 标题 / URL / 滚动位置 / HTML），
   带版本号 rev 落盘。
3. 相邻两版做 diff，只把「变动」同步给前端（SSE 实时推 / API 轮询取）。
4. 用户与 AI 都通过同一套指令 API 下发操作，指令在真实 Chrome 里执行，
   执行完立刻采集新版本并返回本次 diff —— 一次往返拿到「指令 + 变动」。

仅监听 127.0.0.1。请勿把本服务暴露到公网，也勿在带敏感登录态的
Chrome 上接入不可信的调用方。
"""

import argparse
import base64
import copy
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

import requests
import websocket  # websocket-client

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, "data")
WEB = os.path.join(ROOT, "web")


# ------------------------------------------------------------ 诊断日志
# IB_DEBUG=1 时按「逐变量」粒度打印，专门用于线上 CI 定位挂点：
# 每条带 [DBG] 前缀、单调时钟、线程名和关键变量值，直接进 stderr，
# workflow 用 tee 收进 verify_server.log，失败时随诊断一起上报。
DEBUG = os.environ.get("IB_DEBUG", "0") in ("1", "true")
_T0 = time.time()


def dbg(where, **kv):
    if not DEBUG:
        return
    try:
        parts = ["%s=%r" % (k, v) for k, v in kv.items()]
        print("[DBG] +%.3fs th=%s %s | %s" %
              (time.time() - _T0, threading.current_thread().name, where, " ".join(parts)),
              file=sys.stderr, flush=True)
    except Exception:
        pass


def to_int(v, default=0):
    """把 URL 查询参数收口成整数：非法值回退默认，绝不抛异常。

    since/rev 来自外部请求（?since=abc），裸 int() 会让该请求 500 且无 JSON 响应体。
    """
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ CDP

class CDP:
    def __init__(self, ws_url, timeout=20):
        dbg("CDP.__init__ enter", ws_url=ws_url[:100], timeout=timeout)
        self.ws = websocket.create_connection(ws_url, timeout=timeout)
        dbg("CDP.__init__ connected", ws_url=ws_url[:100])
        self.seq = 0
        self.lock = threading.RLock()
        self.responses = {}   # id -> 响应；任何 call 读到的响应都先存这里，避免错配丢弃
        self.events = []

    def _pump(self, want_id, deadline):
        """短超时读一条：CDP 会在指令回包之间夹带大量 Page/Network 事件，
        一次性长 recv 容易在事件间隙里空等，故用 0.2s 粒度轮询。"""
        dbg("_pump enter", want_id=want_id, wait_s=round(deadline - time.time(), 2),
            cached=list(self.responses)[:6], events=len(self.events))
        n = 0
        while time.time() < deadline:
            if want_id in self.responses:
                return self.responses.pop(want_id)
            left = deadline - time.time()
            self.ws.settimeout(min(0.2, max(0.05, left)))
            try:
                raw = self.ws.recv()
            except Exception as e:
                name = type(e).__name__
                if "Timeout" in name or "timeout" in str(e).lower():
                    continue
                raise
            if not raw:
                continue
            msg = json.loads(raw)
            n += 1
            if "id" in msg:
                dbg("_pump recv RESPONSE", want_id=want_id, got_id=msg["id"],
                    n=n, has_error="error" in msg, cache=list(self.responses)[:6])
                self.responses[msg["id"]] = msg
            elif "method" in msg:
                dbg("_pump recv EVENT", want_id=want_id, n=n,
                    method=msg.get("method"), events=len(self.events))
                self.events.append(msg)
                if len(self.events) > 200:
                    self.events.pop(0)
        dbg("_pump exit TIMEOUT", want_id=want_id, n=n,
            cache=list(self.responses)[:6], events=len(self.events))
        return None

    def call(self, method, params=None, timeout=25):
        t = time.time()
        with self.lock:
            self.seq += 1
            mid = self.seq
            dbg("CDP.call enter", mid=mid, method=method, timeout=timeout,
                params=str(params or {})[:160])
            self.ws.send(json.dumps({"id": mid, "method": method,
                                     "params": params or {}}, ensure_ascii=False))
            msg = self._pump(mid, time.time() + timeout)
            dbg("CDP.call exit", mid=mid, method=method,
                elapsed=round(time.time() - t, 3), got=("result" if msg else None))
            if msg is None:
                raise TimeoutError("CDP %s 超时" % method)
            if "error" in msg:
                raise RuntimeError("CDP %s: %s" % (method, msg["error"]))
            return msg.get("result", {})

    def send_nowait(self, method, params=None):
        """发指令不阻塞等响应：慢站导航时 Page.navigate 的回包可能很晚，
        后续靠轮询 location/readyState 判断结果，滞留回包进 events 无害。"""
        with self.lock:
            self.seq += 1
            mid = self.seq
            dbg("CDP.send_nowait", mid=mid, method=method, params=str(params or {})[:160])
            self.ws.send(json.dumps({"id": mid, "method": method,
                                     "params": params or {}}, ensure_ascii=False))

    def js(self, expr, await_promise=False, timeout=25):
        dbg("CDP.js enter", expr=str(expr)[:120], timeout=timeout)
        r = self.call("Runtime.evaluate", {
            "expression": expr, "returnByValue": True,
            "awaitPromise": await_promise, "userGesture": True,
        }, timeout=timeout)
        dbg("CDP.js exit", expr=str(expr)[:80], value=str(r.get("result", {}).get("value"))[:100],
            has_exception="exceptionDetails" in r)
        if "exceptionDetails" in r:
            d = r["exceptionDetails"]
            raise RuntimeError("JS 异常: " + str(d.get("text", d)))
        return r.get("result", {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


# ------------------------------------------- 全量采集：把页面所有内容存下来

CAPTURE_JS = r"""
(() => {
  const SKIP = new Set(['SCRIPT','STYLE','NOSCRIPT','TEMPLATE','LINK','META','HEAD','SVG','PATH']);
  const INTERACTIVE = 'a[href],button,input,textarea,select,summary,[role="button"],[role="link"],[role="textbox"],[contenteditable="true"],[onclick],[tabindex]';
  const ROLES = {A:'link',BUTTON:'button',INPUT:'textbox',TEXTAREA:'textbox',
    SELECT:'combobox',SUMMARY:'button',H1:'heading',H2:'heading',H3:'heading',
    H4:'heading',H5:'heading',H6:'heading',LI:'listitem',UL:'list',OL:'list',
    IMG:'img',TABLE:'table',TR:'row',TD:'cell',TH:'columnheader',NAV:'navigation',
    FORM:'form',MAIN:'main',ARTICLE:'article',SECTION:'section'};

  const nodes = [];
  let n = 0;

  function visible(el) {
    if (!(el instanceof Element)) return false;
    if (el.closest('[hidden],[aria-hidden="true"]')) return false;
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    return !(r.width === 0 && r.height === 0 && s.position !== 'fixed');
  }

  function role(el) {
    const tag = el.tagName;
    if (el.getAttribute('role')) return el.getAttribute('role');
    if (tag === 'INPUT') {
      return ({checkbox:'checkbox',radio:'radio',submit:'button',button:'button',
               range:'slider',file:'button'})[el.type] || 'textbox';
    }
    return ROLES[tag] || tag.toLowerCase();
  }

  function accessibleName(el) {
    let s = el.getAttribute('aria-label') || el.getAttribute('alt') || '';
    if (!s && el.id) {
      const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (l) s = l.innerText.trim();
    }
    if (!s && el.closest('label')) s = el.closest('label').innerText.trim();
    if (!s && el.placeholder) s = el.placeholder;
    return s.replace(/\s+/g,' ').slice(0,90);
  }

  function nthOfType(el) {
    let i = 1, p = el.previousElementSibling;
    while (p) { if (p.tagName === el.tagName) i += 1; p = p.previousElementSibling; }
    return i;
  }

  // 稳定 key：不含易变的文本/值，插入兄弟节点不会让已有节点集体改 key
  function keyOf(el, parentKey) {
    const tag = el.tagName.toLowerCase();
    let k = parentKey + '/' + tag + '[' + nthOfType(el) + ']';
    if (el.id) k += '#' + el.id;
    const ph = el.getAttribute('placeholder');
    if (ph) k += '{p:' + ph.slice(0,16) + '}';
    const al = el.getAttribute('aria-label');
    if (al) k += '{a:' + al.slice(0,16) + '}';
    return k;
  }

  function attrs(el) {
    const out = {};
    for (const k of ['id','class','name','type','href','src','target','title','role']) {
      const v = el.getAttribute(k);
      if (v) out[k] = String(v).slice(0,160);
    }
    if (el.href) out.hrefResolved = el.href.slice(0,300);
    if (el.currentSrc) out.srcResolved = el.currentSrc.slice(0,300);
    return out;
  }

  function walk(el, parentKey, depth) {
    if (depth > 20 || nodes.length > 900) return;
    for (const child of el.children) {
      if (!(child instanceof Element)) continue;
      if (SKIP.has(child.tagName) || !visible(child)) continue;
      const key = keyOf(child, parentKey);
      const tag = child.tagName.toLowerCase();
      const hasElChild = [...child.children].some(c => c instanceof Element && visible(c));
      const leafText = hasElChild ? '' : (child.innerText || '').replace(/\s+/g,' ').trim().slice(0,240);
      const nm = accessibleName(child);
      const node = {
        key: key, parent: parentKey, tag: tag, role: role(child),
        name: nm, text: leafText, depth: depth,
        attrs: attrs(child),
      };
      if (tag === 'input' || tag === 'textarea' || tag === 'select') {
        node.value = String(child.value).slice(0,300);
      }
      if (child.disabled) node.disabled = true;
      if (child.checked === true) node.checked = true;
      if (child.matches(INTERACTIVE)) {
        n += 1;
        node.ref = 'e' + n;
        child.setAttribute('data-ib-ref', node.ref);
      }
      nodes.push(node);
      walk(child, key, depth + 1);
    }
  }

  // 清旧编号，避免上一轮残留 ref 误导指令
  document.querySelectorAll('[data-ib-ref]').forEach(e => e.removeAttribute('data-ib-ref'));

  const bodyText = (document.body ? document.body.innerText : '').replace(/\s+$/,'');
  const state = {
    url: location.href,
    title: document.title,
    readyState: document.readyState,
    scroll: {x: window.scrollX, y: window.scrollY},
    viewport: {w: innerWidth, h: innerHeight},
    html: '',   // 等 walk 打完 data-ib-ref 后再取，见末尾
    text: bodyText,
    nodes: nodes,
    links: [...document.querySelectorAll('a[href]')].slice(0,120)
      .map(a => ({text:(a.innerText||'').trim().slice(0,80), href:a.href})),
    images: [...document.querySelectorAll('img')].slice(0,80)
      .map(i => ({alt:i.alt||'', src:i.currentSrc || i.src})),
    meta: Object.fromEntries([...document.querySelectorAll('meta[name],meta[property]')]
      .slice(0,30).map(m => [m.getAttribute('name')||m.getAttribute('property'),
                             (m.getAttribute('content')||'').slice(0,300)])),
    forms: nodes.filter(x => 'value' in x).map(x => ({ref:x.ref, key:x.key, value:x.value})),
    refs: Object.fromEntries(nodes.filter(x => x.ref)
      .map(x => [x.ref, {tag:x.tag, role:x.role, name:x.name, key:x.key}])),
  };
  walk(document.body || document.documentElement, '', 0);
  // walk 在 state 组装后才跑，需要把结果挂回去
  state.nodes = nodes;
  state.refs = Object.fromEntries(nodes.filter(x => x.ref)
    .map(x => [x.ref, {tag:x.tag, role:x.role, name:x.name, key:x.key}]));
  state.forms = nodes.filter(x => 'value' in x)
    .map(x => ({ref:x.ref, key:x.key, value:x.value}));
  // 此时所有可交互元素已带上 data-ib-ref，本地模拟页才能把点击映射成 click eN
  state.html = document.documentElement.outerHTML;
  return state;
})()
"""

CLICK_JS = """(() => {
  const el = document.querySelector('[data-ib-ref="__REF__"]');
  if (!el) return 'NO_SUCH_REF';
  el.scrollIntoView({block:'center'}); el.click();
  return 'CLICKED ' + el.tagName + ' ' + (el.innerText || el.value || '').trim().slice(0,80);
})()"""

TYPE_JS = """(() => {
  const el = document.querySelector('[data-ib-ref="__REF__"]');
  if (!el) return 'NO_SUCH_REF';
  const val = __VAL__;
  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype
              : el.tagName === 'SELECT'  ? HTMLSelectElement.prototype
              : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  if (setter) setter.call(el, val); else el.value = val;
  el.dispatchEvent(new Event('input', {bubbles:true}));
  el.dispatchEvent(new Event('change', {bubbles:true}));
  el.focus();
  return 'TYPED ' + JSON.stringify(el.value).slice(0,160);
})()"""

RECT_JS = """(() => {
  const el = document.querySelector('[data-ib-ref="__REF__"]');
  if (!el) return null;
  el.scrollIntoView({block:'center'});
  const r = el.getBoundingClientRect();
  return {x:r.left + r.width/2, y:r.top + r.height/2};
})()"""

PRESS_JS = """(() => {
  const el = document.querySelector('[data-ib-ref="__REF__"]');
  if (!el) return 'NO_SUCH_REF';
  el.focus();
  const k = __KEY__;
  const map = {Enter:13,Tab:9,Escape:27,Backspace:8,ArrowDown:40,ArrowUp:38,Space:32};
  const code = map[k] || (k.length === 1 ? k.toUpperCase().charCodeAt(0) : 13);
  for (const t of ['keydown','keyup'])
    el.dispatchEvent(new KeyboardEvent(t,{key:k,code:k,keyCode:code,which:code,bubbles:true}));
  if (k === 'Enter' && el.form)
    el.form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
  return 'PRESSED ' + k;
})()"""

FIELDS = ("tag", "role", "name", "text", "value", "disabled", "checked", "attrs", "ref")


def wait_stable(cdp, settle_ms=350, max_ms=2500):
    """等 JS 渲染把 DOM 稳定下来，避免把「刚渲染出来」误报成指令产生的变动。"""
    start = time.time()
    last, same = None, 0
    round_n = 0
    dbg("wait_stable enter", settle_ms=settle_ms, max_ms=max_ms)
    while (time.time() - start) * 1000 < max_ms:
        round_n += 1
        sig = cdp.js("document.body ? "
                     "[document.body.children.length, "
                     "document.body.innerText.length, "
                     "document.querySelectorAll('*').length].join(',') : '0'")
        dbg("wait_stable round", round_n=round_n, sig=sig, last=last, same=same,
            elapsed_ms=round((time.time() - start) * 1000))
        if sig == last:
            same += 1
        else:
            same, last = 0, sig
        if same >= 2 and (time.time() - start) * 1000 >= settle_ms:
            break
        time.sleep(0.12)
    dbg("wait_stable exit", rounds=round_n, last=last, same=same,
        elapsed_ms=round((time.time() - start) * 1000))


def diff_states(old, new):
    """只输出变动，不重传整页内容。"""
    if old is None:
        return {"base": None, "rev": new["rev"], "op": "full",
                "summary": "首次全量采集", "changes": []}
    changes = []
    for f in ("url", "title", "readyState", "scroll", "viewport"):
        if old.get(f) != new.get(f):
            changes.append({"op": "change", "field": f,
                            "from": old.get(f), "to": new.get(f)})
    if old.get("text") != new.get("text"):
        changes.append({"op": "change", "field": "text",
                        "from_len": len(old.get("text") or ""),
                        "to_len": len(new.get("text") or ""),
                        "preview": (new.get("text") or "")[:160]})
    a = {x["key"]: x for x in old.get("nodes", [])}
    b = {x["key"]: x for x in new.get("nodes", [])}
    for k in b:
        if k not in a:
            x = b[k]
            changes.append({"op": "add", "key": k, "tag": x["tag"],
                            "role": x["role"], "ref": x.get("ref"),
                            "name": x.get("name", ""), "text": (x.get("text") or "")[:120]})
        else:
            for f in FIELDS:
                if a[k].get(f) != b[k].get(f):
                    changes.append({"op": "change", "key": k, "ref": b[k].get("ref"),
                                    "field": f, "from": a[k].get(f), "to": b[k].get(f)})
    for k in a:
        if k not in b:
            changes.append({"op": "remove", "key": k, "tag": a[k]["tag"],
                            "ref": a[k].get("ref"), "name": a[k].get("name", "")})
    changes.sort(key=lambda c: (0 if c["op"] == "remove" else 1, c.get("key", "")))
    return {"base": old["rev"], "rev": new["rev"], "op": "diff",
            "summary": "%d 处变动" % len(changes), "changes": changes[:400]}


# ------------------------------------------------------------------ 会话

class Session:
    def __init__(self, name, cdp, directory):
        self.name = name
        self.uid = name.split("/", 1)[0]     # 归属账号，用于 health 过滤
        self.cdp = cdp
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.rev = 0
        self.states = {}     # rev -> 全量 state（内存）
        self.diffs = {}      # rev -> diff
        self.dir = directory
        os.makedirs(self.dir, exist_ok=True)
        cdp.call("Page.enable")
        cdp.call("Runtime.enable")
        cdp.call("Network.enable")

    def capture(self):
        """采集全量内容 -> 落盘 -> 算 diff -> 通知订阅者。"""
        t = time.time()
        dbg("capture enter", session=self.name, rev=self.rev, dir=self.dir)
        with self.lock:
            dbg("capture got lock", session=self.name, rev=self.rev)
            raw = self.cdp.js(CAPTURE_JS)
            dbg("capture js returned", session=self.name,
                keys=list(raw or {})[:10], nodes=len((raw or {}).get("nodes") or []),
                html_len=len((raw or {}).get("html") or ""),
                elapsed=round(time.time() - t, 3))
            self.rev += 1
            st = {"rev": self.rev, "ts": time.time(),
                  "ts_human": time.strftime("%Y-%m-%d %H:%M:%S"),
                  **{k: v for k, v in raw.items() if k != "html"}}
            st["html_len"] = len(raw.get("html") or "")
            # 「所有内容」全量存档写文件（含完整 HTML），API 默认不重传大字段
            full = dict(st)
            full["html"] = raw.get("html") or ""
            # 目录可能被外部清理或落在临时盘上，写盘前重新确保存在
            os.makedirs(self.dir, exist_ok=True)
            with open(os.path.join(self.dir, "rev-%06d.json" % self.rev), "w",
                      encoding="utf-8") as f:
                json.dump(full, f, ensure_ascii=False)
            with open(os.path.join(self.dir, "latest.json"), "w",
                      encoding="utf-8") as f:
                json.dump({"rev": self.rev, "url": st["url"], "title": st["title"]},
                          f, ensure_ascii=False)
            prev = self.states.get(self.rev - 1)
            d = diff_states(prev, st)
            self.states[self.rev] = st
            self.diffs[self.rev] = d
            # 时间线索引：只追加一行元信息，回放列表不必反复读大存档
            with open(os.path.join(self.dir, "timeline.jsonl"), "a",
                      encoding="utf-8") as f:
                f.write(json.dumps({"rev": self.rev, "ts": st["ts"],
                                    "ts_human": st["ts_human"],
                                    "url": st.get("url"), "title": st.get("title"),
                                    "html_len": st.get("html_len"),
                                    "nodes": len(st.get("nodes") or []),
                                    "summary": d.get("summary", "")},
                                   ensure_ascii=False) + "\n")
            # 只保留最近 60 版内存
            for r in list(self.states):
                if r < self.rev - 60:
                    self.states.pop(r, None)
                    self.diffs.pop(r, None)
            self.cond.notify_all()
            dbg("capture done", session=self.name, rev=self.rev,
                diff_summary=d.get("summary"), changes=len(d.get("changes") or []),
                elapsed=round(time.time() - t, 3))
            return st, d

    def public(self, st, full=False):
        d = {k: v for k, v in st.items() if k != "nodes" or full}
        if not full:
            d["node_count"] = len(st.get("nodes", []))
            d["ref_count"] = len(st.get("refs", {}))
            d.pop("nodes", None)
            d.pop("links", None)
            d.pop("images", None)
            d.pop("meta", None)
        return d

    def command(self, cmd, ref="", text="", js="", ms="300", url="", key="Enter",
                settle=350):
        c = self.cdp
        dbg("Session.command enter", cmd=cmd, ref=ref, text=str(text)[:80],
            url=str(url)[:120], ms=ms, settle=settle, session=self.name)
        if cmd in ("goto", "open", "navigate"):
            target = url or text
            c.send_nowait("Page.navigate", {"url": target})
            # ⚠ 总时限：Chrome 冷启动或慢站时，Runtime.evaluate 可能连续挂住。
            #   原实现最多 60×(0.15+2)≈129s，HTTP 客户端早就超时了，
            #   服务端线程还在空转。到点就继续采集当前状态，不把请求挂死。
            cur = ""
            deadline = time.time() + 12
            poll = 0
            dbg("goto enter", target=target, deadline_s=12)
            while time.time() < deadline:
                poll += 1
                try:
                    cur = c.js("location.href", timeout=1) or ""
                    dbg("goto poll", poll=poll, cur=cur,
                        left_s=round(deadline - time.time(), 2))
                    if cur and cur != "about:blank":
                        break
                except Exception as e:
                    dbg("goto poll EXC", poll=poll, exc=type(e).__name__,
                        msg=str(e)[:120], left_s=round(deadline - time.time(), 2))
                time.sleep(0.15)
            dbg("goto loop exit", polls=poll, cur=cur, target=target)
            # DOM 是否稳定交给 wait_stable + capture 判断
            out = "NAVIGATED " + str(cur or target)
        elif cmd == "click":
            out = c.js(CLICK_JS.replace("__REF__", ref))
        elif cmd == "realclick":
            pt = c.js(RECT_JS.replace("__REF__", ref))
            if not pt:
                out = "NO_SUCH_REF"
            else:
                for t in ("mousePressed", "mouseReleased"):
                    c.call("Input.dispatchMouseEvent", {
                        "type": t, "x": pt["x"], "y": pt["y"],
                        "button": "left", "clickCount": 1})
                out = "REALCLICK (%.0f,%.0f)" % (pt["x"], pt["y"])
        elif cmd == "type":
            out = c.js(TYPE_JS.replace("__REF__", ref)
                       .replace("__VAL__", json.dumps(text, ensure_ascii=False)))
        elif cmd == "press":
            out = c.js(PRESS_JS.replace("__REF__", ref)
                       .replace("__KEY__", json.dumps(key)))
        elif cmd == "eval":
            out = "EVAL " + json.dumps(c.js(js or text, await_promise=True),
                                       ensure_ascii=False, default=str)[:4000]
        elif cmd == "text":
            out = "TEXT " + str(c.js("document.body.innerText"))[:4000]
        elif cmd == "wait":
            time.sleep(min(int(ms or 300), 20000) / 1000.0)
            out = "WAITED %sms" % ms
        elif cmd == "waitfor":
            sel = json.dumps(text)
            for _ in range(80):
                if c.js("!!document.querySelector(%s)" % sel):
                    out = "FOUND " + text
                    break
                time.sleep(0.15)
            else:
                out = "TIMEOUT " + text
        elif cmd == "scroll":
            c.js("window.scrollBy(0, %s)" % (text or "400"))
            out = "SCROLLED"
        elif cmd in ("back", "forward"):
            c.js("history.%s()" % cmd)
            out = "HISTORY " + cmd
        elif cmd == "cookies":
            ck = c.call("Network.getCookies").get("cookies", [])
            out = "COOKIES " + json.dumps(
                [{"name": x["name"], "domain": x["domain"]} for x in ck[:40]],
                ensure_ascii=False)
        elif cmd == "screenshot":
            path = os.path.join(self.dir, "shot-%d.png" % self.rev)
            r = c.call("Page.captureScreenshot", {"format": "png"})
            with open(path, "wb") as f:
                f.write(base64.b64decode(r["data"]))
            out = "SCREENSHOT " + path
        elif cmd in ("snapshot", "save", "refresh"):
            out = "CAPTURE"
        elif cmd == "help":
            out = ("指令: goto/open <url> | snapshot | click <ref> | realclick <ref> | "
                   "type <ref> <text> | press <ref> <key> | eval <js> | text | "
                   "wait <ms> | waitfor <css> | scroll <px> | back | forward | "
                   "cookies | screenshot")
        else:
            raise ValueError("未知指令: " + cmd)
        settle = max(0, min(int(settle or 0), 5000))
        dbg("command pre-settle", cmd=cmd, out=str(out)[:160], settle=settle,
            rev=self.rev, session=self.name)
        if settle and cmd not in ("wait", "cookies", "screenshot", "help"):
            wait_stable(self.cdp, settle)
        dbg("command pre-capture", cmd=cmd, session=self.name, rev=self.rev)
        st, d = self.capture()
        dbg("command done", cmd=cmd, rev=st["rev"],
            diff_summary=d.get("summary"), session=self.name)
        return {"ok": True, "out": out, "rev": st["rev"], "diff": d,
                "state": self.public(st)}

    def line(self, s):
        """兼容纯文本指令：'type e2 你好元宝'。"""
        s = s.strip()
        if not s:
            raise ValueError("空指令")
        cmd, _, arg = s.partition(" ")
        arg = arg.strip()
        if cmd == "type":
            parts = arg.split(None, 1)
            return self.command("type", ref=parts[0], text=parts[1] if len(parts) > 1 else "")
        if cmd == "press":
            parts = arg.split(None, 1)
            return self.command("press", ref=parts[0], key=parts[1] if len(parts) > 1 else "Enter")
        if cmd in ("goto", "open", "navigate"):
            return self.command("goto", url=arg)
        if cmd in ("click", "realclick", "snapshot", "save", "refresh", "text",
                   "back", "forward", "cookies", "screenshot", "help"):
            return self.command(cmd, ref=arg)
        if cmd == "eval":
            return self.command("eval", js=arg)
        if cmd == "wait":
            return self.command("wait", ms=arg or "300")
        if cmd in ("waitfor", "scroll"):
            return self.command(cmd, text=arg)
        raise ValueError("未知指令: " + cmd)


SESSIONS = {}            # "uid/name" -> Session
SESS_LOCK = threading.Lock()
BROWSERS = {}            # uid -> {port, proc, profile}：一个账号一台独立 Chrome
BROWSER_LOCK = threading.Lock()
CHROME_PORT = 9222
HEADFUL = False
NO_CHROME = False


def chrome_base(port=None):
    return "http://127.0.0.1:%d" % (port if port is not None
                                    else (BROWSERS.get("local") or {}).get("port", CHROME_PORT))


def safe_name(name):
    """会话名只做路径片段，防目录穿越。"""
    s = re.sub(r"[^A-Za-z0-9_-]", "", str(name or ""))[:40]
    return s or "default"


def safe_uid(uid):
    return re.sub(r"[^A-Za-z0-9_-]", "", str(uid or ""))[:64] or "local"


def get_browser(uid):
    """每个账号一台独立 Chrome + 独立 user-data-dir。

    ⚠ 这是「不同账号要分开」的实质：同一台 Chrome 只有一个用户目录，
      共用就等于 Cookie / 登录态 / 目标站会话串号。所以按账号懒启动实例，
      端口在进程内递增分配，绝不冲突。
    """
    with BROWSER_LOCK:
        if uid in BROWSERS:
            return BROWSERS[uid]["port"]
        port = CHROME_PORT + len(BROWSERS)
        dbg("get_browser enter", uid=uid, port=port, existing=list(BROWSERS),
            no_chrome=NO_CHROME, headful=HEADFUL)
        proc = None
        profile = ((os.environ.get("IB_LOCAL_PROFILE") if uid == "local" else None)
                   or os.path.join(ROOT, ".chrome-profile-%s-%d" % (safe_uid(uid), port)))
        if not NO_CHROME:
            proc = start_chrome(port, profile, HEADFUL)
            dbg("get_browser chrome started", uid=uid, port=port,
                pid=(proc.pid if proc else None), profile=profile)
        ready = False
        # CI 上 Chrome 冷启动偶发要 15s 以上；给到 36s，且每次都记诊断。
        for i in range(240):
            try:
                requests.get("http://127.0.0.1:%d/json/version" % port, timeout=0.5)
                ready = True
                dbg("get_browser chrome ready", uid=uid, port=port, tries=i + 1)
                break
            except Exception as e:
                if i % 10 == 0:
                    dbg("get_browser waiting", uid=uid, port=port, tries=i + 1,
                        exc=type(e).__name__)
                time.sleep(0.15)
        if not ready:
            dbg("get_browser NOT READY", uid=uid, port=port,
                pid=(proc.pid if proc else None))
            raise RuntimeError("账号浏览器调试端口未就绪: %d" % port)
        BROWSERS[uid] = {"port": port, "proc": proc, "profile": profile}
        return port


def new_tab(port, url="about:blank"):
    b = "http://127.0.0.1:%d" % port
    try:
        return requests.put(b + "/json/new?" + url, timeout=8).json()["webSocketDebuggerUrl"]
    except Exception:
        return requests.get(b + "/json/list", timeout=8).json()[0]["webSocketDebuggerUrl"]


def session_key(uid, name):
    return safe_uid(uid) + "/" + safe_name(name)


def get_session(uid, name):
    uid, name = safe_uid(uid), safe_name(name)
    key = session_key(uid, name)
    with SESS_LOCK:
        dbg("get_session enter", uid=uid, name=name, key=key,
            existing=list(SESSIONS)[:10])
        if key in SESSIONS:
            return SESSIONS[key]
        port = get_browser(uid)
        directory = os.path.join(DATA, uid, name)
        dbg("get_session new", key=key, port=port, directory=directory)
        ws = new_tab(port)
        dbg("get_session new_tab", key=key, ws=ws[:100])
        s = Session(key, CDP(ws), directory)
        SESSIONS[key] = s
        s.capture()
        dbg("get_session ready", key=key, rev=s.rev)
        return s


def start_chrome(port, profile, headful):
    dbg("start_chrome enter", port=port, profile=profile, headful=headful)
    exe = None
    for n in ("google-chrome", "google-chrome-stable", "chromium",
              "chromium-browser", "chrome"):
        exe = shutil.which(n)
        if exe:
            break
    if not exe:
        raise RuntimeError("未找到 Chrome/Chromium")
    args = [exe, "--remote-debugging-port=%d" % port,
            "--user-data-dir=%s" % profile, "--no-sandbox",
            "--disable-dev-shm-usage", "--disable-gpu", "--no-first-run",
            "--no-default-browser-check", "--remote-allow-origins=*"]
    if not headful:
        args.append("--headless=new")
    args.append("about:blank")
    dbg("start_chrome spawn", exe=exe, port=port, pid="pending", args=args)
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    dbg("start_chrome spawned", pid=proc.pid, port=port, poll=proc.poll())
    return proc


# --------------------------------------------------- 账号闸门（接入全站统一身份）
#
# ⚠ 这里**不实现登录、不建用户表、不复制一份身份逻辑**。
#   账号由个人主页的 assets/identity.js 统一提供：同源 localStorage 共享
#   x-session 令牌，服务端只拿这个令牌去问一次 whoami。
#   这样不会出现「A 项目冻结 15 分钟、B 项目不冻结」的边界漂移。
# 默认关闭（本地/自托管开箱即用）；公开部署时设 IB_REQUIRE_AUTH=1。

IDENTITY_URL = os.environ.get(
    "IB_IDENTITY_URL", "https://pimryrsxkwyafmponegp.supabase.co")
IDENTITY_KEY = os.environ.get(
    "IB_IDENTITY_KEY", "sb_publishable_jPrK6j5l9NGbnLKcytTegg_di1njO8t")
LOGIN_PAGE = "https://liuyiming2024.github.io/login.html"
REQUIRE_AUTH = os.environ.get("IB_REQUIRE_AUTH", "0") in ("1", "true")
_SESSION_CACHE = {}          # token -> (expire_at, 身份对象)


def identity(tok):
    """问统一身份服务：这个 x-session 是谁。返回 {ok, id, nick, role, status}。

    ⚠ 用户 id 是**服务端问出来的**，绝不接受调用方自报 ——
      否则 ?session=别人的id 就能读别人的浏览器与存档。
    """
    none = {"ok": False, "id": None, "nick": None, "role": None, "status": None}
    if not tok:
        return none
    hit = _SESSION_CACHE.get(tok)
    if hit and hit[0] > time.time():
        return hit[1]
    try:
        r = requests.post(
            IDENTITY_URL + "/rest/v1/rpc/whoami",
            headers={"apikey": IDENTITY_KEY,
                     "Authorization": "Bearer " + IDENTITY_KEY,
                     "Content-Type": "application/json",
                     "x-session": tok},
            json={}, timeout=4)
        d = r.json() if r.ok else {}
        got = ({"ok": True, "id": d.get("id"), "nick": d.get("nick"),
                "role": d.get("role"), "status": d.get("status")}
               if isinstance(d, dict) and d.get("ok") and d.get("id") else none)
    except Exception:
        # 身份服务连不上 ≠ 用户没登录，保守拒绝但给出可辨认的错误
        return none
    _SESSION_CACHE[tok] = (time.time() + 60, got)
    if len(_SESSION_CACHE) > 500:
        _SESSION_CACHE.clear()
    return got


# --------------------------------------------------- AI 接入授权（grant）
#
# 为什么不能让 AI 直接用 x-session：
#   用户会话令牌 = 这个账号的全部权限，且服从主站的 14 天有效期。
#   把它交给一个 agent，等于「授权」变成了「把账号交出去」，
#   和发布页上「授权范围由你决定」是两回事。
#
# grant 是账号自己签发的委托凭据，只在本服务内有效：
#   · 绑定签发账号（uid 由服务端问出来，不进令牌内容）
#   · 限定可见空间 spaces、限定动作范围 scope(read / act)、限定到期时间
#   · 随时可撤销，撤销只影响这一把，不碰主站账号会话
# 存 data/<uid>/grants.json，账号之间天然隔离。

ACT_PATHS = {"/api/open", "/api/command", "/api/line"}
READ_PATHS = {"/api/state", "/api/stream", "/api/archive", "/api/timeline",
              "/api/compare", "/api/spaces", "/api/ops", "/api/health", "/api/whoami"}
GRANT_LOCK = threading.Lock()


def grants_path(uid):
    return os.path.join(DATA, safe_uid(uid), "grants.json")


def grants_load(uid):
    try:
        with open(grants_path(uid), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, list) else []
    except Exception:
        return []


def grants_save(uid, rows):
    d = os.path.dirname(grants_path(uid))
    os.makedirs(d, exist_ok=True)
    with open(grants_path(uid), "w", encoding="utf-8") as f:
        json.dump(rows, f, ensure_ascii=False, indent=2)


def grant_new(uid, label, spaces, scope, days):
    """签发。令牌用 secrets.token_urlsafe，绝不把 uid 编进去。"""
    import secrets
    rows = grants_load(uid)
    tok = "ibg_" + secrets.token_urlsafe(24)
    g = {"id": "g" + secrets.token_hex(4), "hash": hashlib.sha256(tok.encode()).hexdigest(),
         "label": (label or "AI 接入")[:40], "spaces": spaces or ["*"],
         "scope": scope if scope in ("read", "act") else "act",
         "exp": time.time() + max(1, min(int(days or 30), 365)) * 86400,
         "created": time.strftime("%Y-%m-%d %H:%M:%S")}
    rows.append(g)
    grants_save(uid, rows)
    return {"token": tok, **{k: v for k, v in g.items() if k != "hash"}}


def grant_resolve(tok):
    """校验委托令牌。返回 {uid, spaces, scope, id} 或 None。

    ⚠ 要按账号查文件，所以先遍历账号目录；令牌本身只有随机串，
      磁盘上存的是 sha256，泄露 grants.json 也不能直接拿来调用。
    """
    import glob
    if not tok or not tok.startswith("ibg_"):
        return None
    h = hashlib.sha256(tok.encode()).hexdigest()
    try:
        dirs = [os.path.basename(os.path.dirname(p)) for p in
                glob.glob(os.path.join(DATA, "*", "grants.json"))]
    except Exception:
        return None
    for uid in dirs:
        for g in grants_load(uid):
            if g.get("hash") != h:
                continue
            base = {"uid": uid, "spaces": g.get("spaces") or ["*"],
                    "scope": g.get("scope", "act"), "id": g.get("id"),
                    "exp": g.get("exp")}
            if g.get("exp", 0) <= time.time():
                return None
            if g.get("paused"):
                return dict(base, paused=True)
            return base
    return None


def spaces_list(uid, allowed=None):
    """列一个账号自己的空间：目录 + 每个空间的最新版本与体量。"""
    root = os.path.join(DATA, safe_uid(uid))
    out = []
    try:
        names = sorted(n for n in os.listdir(root)
                       if os.path.isdir(os.path.join(root, n)))
    except Exception:
        names = []
    for n in names:
        if allowed and "*" not in allowed and n not in allowed:
            continue
        d = os.path.join(root, n)
        rev, title, url, versions = 0, "", "", 0
        try:
            with open(os.path.join(d, "latest.json"), encoding="utf-8") as f:
                lat = json.load(f)
            rev, title, url = lat.get("rev", 0), lat.get("title") or "", lat.get("url") or ""
        except Exception:
            pass
        try:
            with open(os.path.join(d, "timeline.jsonl"), encoding="utf-8") as f:
                versions = sum(1 for _ in f)
        except Exception:
            pass
        size = 0
        for base, _, files in os.walk(d):
            for fn in files:
                try: size += os.path.getsize(os.path.join(base, fn))
                except Exception: pass
        out.append({"name": n, "rev": rev, "title": title, "url": url,
                    "versions": versions, "bytes": size,
                    "live": (safe_uid(uid) + "/" + n) in SESSIONS})
    return out


def space_remove(uid, name):
    """删一个空间：内存会话 + 磁盘存档一起清掉，不碰其他账号。"""
    key = safe_uid(uid) + "/" + safe_name(name)
    with SESS_LOCK:
        s = SESSIONS.pop(key, None)
    if s:
        try: s.cdp.close()
        except Exception: pass
    d = os.path.join(DATA, safe_uid(uid), safe_name(name))
    if os.path.isdir(d):
        shutil.rmtree(d, ignore_errors=True)
    return key


def ops_path(uid, space):
    return os.path.join(DATA, safe_uid(uid), "ops.jsonl")


def op_log(uid, space, ctx, action, ok, out, rev, elapsed):
    """记一条操作审计：谁（人或哪张授权）、做了什么、结果、产生哪一版。

    与 timeline.jsonl 的区别：时间线记「页面变成什么样」，ops 记「谁下发了什么指令」。
    两者合起来才是「每一步都有记录」。
    """
    g = ctx["grant"]
    try:
        line = {"ts": time.time(), "ts_human": time.strftime("%Y-%m-%d %H:%M:%S"),
                "uid": uid, "session": safe_name(space),
                "via": "grant" if g else "session",
                "grant_id": g["id"] if g else None,
                "grant_label": None,
                "action": str(action)[:300], "ok": bool(ok),
                "out": str(out)[:300], "rev": rev,
                "elapsed": round(elapsed, 3)}
        if g:
            for row in grants_load(uid):
                if row.get("id") == g["id"]:
                    line["grant_label"] = row.get("label")
                    break
        os.makedirs(os.path.dirname(ops_path(uid, space)), exist_ok=True)
        with open(ops_path(uid, space), "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
    except Exception:
        pass
    if g:
        try:
            with GRANT_LOCK:
                rows = grants_load(uid)
                for row in rows:
                    if row.get("id") == g["id"]:
                        row["last_used"] = time.time()
                        row["last_used_human"] = time.strftime("%Y-%m-%d %H:%M:%S")
                        break
                grants_save(uid, rows)
        except Exception:
            pass


def ops_load(uid, spaces, limit=60, space=None):
    """读审计流。委托令牌只能看自己被授权空间内的记录。"""
    out = []
    try:
        with open(ops_path(uid, "default"), encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except Exception:
                    continue
                if space and r.get("session") != space:
                    continue
                if spaces and "*" not in spaces and r.get("session") not in spaces:
                    continue
                out.append(r)
    except Exception:
        pass
    return out[-max(1, min(limit, 200)):][::-1]


def grant_public(g):
    """列表展示：不返回 hash，另给可读状态。"""
    return {"id": g.get("id"), "label": g.get("label"), "spaces": g.get("spaces"),
            "scope": g.get("scope"), "exp": g.get("exp"), "created": g.get("created"),
            "last_used": g.get("last_used"), "last_used_human": g.get("last_used_human"),
            "paused": bool(g.get("paused")),
            "active": g.get("exp", 0) > time.time() and not g.get("paused")}


# ----------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        pass

    def _send(self, obj, code=200, ctype="application/json; charset=utf-8"):
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path, ctype):
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            self._send({"ok": False, "error": "not found"}, 404)
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _ctx(self):
        """当前账号上下文。uid 只从身份服务或委托令牌来，前端传什么都覆盖不了。"""
        supplied = self.headers.get("x-grant")
        g = grant_resolve(supplied)
        if g and g.get("paused"):
            # 暂停 = 暂时收回但保留，可随时恢复；与撤销区分开便于 AI 看懂
            return {"uid": None, "grant": None, "ok": False,
                    "grant_error": "paused", "grant_paused": True,
                    "ident": {"ok": False, "id": None, "nick": None,
                              "role": None, "status": None}}
        if g:
            return {"uid": g["uid"], "grant": g, "ok": True, "grant_error": False,
                    "ident": {"ok": True, "id": g["uid"], "nick": "AI 接入",
                              "role": None, "status": "active"}}
        if supplied:
            # ⚠ 显式带了委托令牌却无效（撤销/过期/伪造），绝不能回落到本机模式，
            #   否则「撤销」等于没撤销。
            return {"uid": None, "grant": None, "ok": False, "grant_error": True,
                    "ident": {"ok": False, "id": None, "nick": None,
                              "role": None, "status": None}}
        if not REQUIRE_AUTH:
            return {"uid": "local", "grant": None, "ok": True, "grant_error": False,
                    "ident": {"ok": True, "id": "local", "nick": "本机",
                              "role": None, "status": "active"}}
        ident = identity(self.headers.get("x-session"))
        return {"uid": safe_uid(ident["id"]) if ident["ok"] else None,
                "grant": None, "ok": ident["ok"], "grant_error": False,
                "ident": ident}

    def _authorize(self, ctx, path, want):
        """委托令牌的三道限制：动作范围、可见空间、管理接口不可用。"""
        g = ctx["grant"]
        if not g:
            return True
        if path == "/api/grants":
            self._send({"ok": False, "error": "grant cannot manage grants"}, 403)
            return False
        if path in ACT_PATHS and g["scope"] != "act":
            self._send({"ok": False, "error": "read-only grant"}, 403)
            return False
        # /api/spaces 自带空间集合过滤与删除时校验，别用单个 want 误拒列表查询
        if path != "/api/spaces" and g["spaces"] != ["*"] \
                and "*" not in g["spaces"] and want not in g["spaces"]:
            self._send({"ok": False, "error": "space not granted"}, 403)
            return False
        return True

    def _need_login(self, bad_grant=False):
        if bad_grant == "paused":
            return self._send({"ok": False, "error": "grant paused"}, 401)
        if bad_grant:
            return self._send({"ok": False,
                               "error": "invalid or revoked grant"}, 401)
        return self._send({"ok": False, "error": "login required",
                           "login": LOGIN_PAGE}, 401)

    def do_GET(self):
        t = time.time()
        u = urlparse(self.path)
        q = parse_qs(u.query)
        p = u.path
        dbg("HTTP enter", method="GET", path=self.path[:180],
            x_session=bool(self.headers.get("x-session")),
            x_grant=bool(self.headers.get("x-grant")),
            thr=threading.current_thread().name)
        ctx = self._ctx()
        uid, ident, allowed = ctx["uid"], ctx["ident"], ctx["ok"]
        want = (q.get("session") or ["default"])[0]
        if p.startswith("/api/") and p != "/api/health" and not allowed:
            return self._need_login(ctx["grant_error"])
        if p.startswith("/api/") and allowed and not self._authorize(ctx, p, want):
            return
        dbg("HTTP ctx", method="GET", path=p, uid=uid, allowed=allowed,
            grant=bool(ctx["grant"]), grant_error=ctx["grant_error"],
            want=want, query=str(q)[:160])

        if p == "/api/grants" and allowed:
            return self._send({"ok": True, "account": uid,
                               "grants": [grant_public(x) for x in grants_load(uid)]})

        if p in ("/", "/index.html"):
            return self._file(os.path.join(WEB, "index.html"), "text/html; charset=utf-8")
        if p == "/web/app.js":
            return self._file(os.path.join(WEB, "app.js"), "application/javascript; charset=utf-8")
        if p == "/web/style.css":
            return self._file(os.path.join(WEB, "style.css"), "text/css; charset=utf-8")
        if p in ("/publish", "/docs", "/docs/index.html"):
            return self._file(os.path.join(ROOT, "docs", "index.html"),
                              "text/html; charset=utf-8")
        if p in ("/manual", "/manual.html", "/docs/manual.html"):
            return self._file(os.path.join(ROOT, "docs", "manual.html"),
                              "text/html; charset=utf-8")
        if p in ("/connect", "/connect.html", "/docs/connect.html"):
            return self._file(os.path.join(ROOT, "docs", "connect.html"),
                              "text/html; charset=utf-8")

        if p == "/api/state":
            s = get_session(uid, want)
            since = to_int((q.get("since") or ["0"])[0])
            full = (q.get("full") or ["0"])[0] in ("1", "true")
            with s.lock:
                rev = s.rev
                if since and since < rev:
                    diffs = [s.diffs[r] for r in range(since + 1, rev + 1) if r in s.diffs]
                    return self._send({"ok": True, "rev": rev, "mode": "diff",
                                       "diffs": diffs, "diff_count": len(diffs)})
                st = s.states.get(rev)
                return self._send({"ok": True, "rev": rev, "mode": "full",
                                   "state": s.public(st, full=full),
                                   "diff": s.diffs.get(rev)})

        if p == "/api/archive":
            s = get_session(uid, want)
            rev = to_int((q.get("rev") or ["0"])[0]) or s.rev
            path = os.path.join(s.dir, "rev-%06d.json" % rev)
            if not os.path.exists(path):
                return self._send({"ok": False, "error": "rev not found"}, 404)
            with open(path, encoding="utf-8") as f:
                return self._send(json.load(f))

        if p == "/api/timeline":
            s = get_session(uid, want)
            limit = max(1, min(to_int((q.get("limit") or ["60"])[0], 60), 200))
            path = os.path.join(s.dir, "timeline.jsonl")
            rows = []
            if not os.path.exists(path):
                # 旧存档目录没有索引：从 rev-*.json 懒迁移，只取元信息
                import glob
                for f in sorted(glob.glob(os.path.join(s.dir, "rev-*.json"))):
                    try:
                        with open(f, encoding="utf-8") as fh:
                            a = json.load(fh)
                        rows.append({"rev": a.get("rev"), "ts": a.get("ts"),
                                     "ts_human": a.get("ts_human"), "url": a.get("url"),
                                     "title": a.get("title"),
                                     "html_len": len(a.get("html") or ""),
                                     "nodes": len(a.get("nodes") or []),
                                     "summary": ""})
                    except Exception:
                        pass
            else:
                with open(path, encoding="utf-8") as f:
                    for line in f:
                        try:
                            rows.append(json.loads(line))
                        except Exception:
                            pass
            return self._send({"ok": True, "session": safe_name(want),
                               "rev": s.rev, "total": len(rows),
                               "versions": rows[-limit:][::-1]})

        if p == "/api/compare":
            s = get_session(uid, want)
            a = to_int((q.get("a") or ["0"])[0], 0)
            b = to_int((q.get("b") or ["0"])[0], 0) or s.rev
            def load(rev):
                path = os.path.join(s.dir, "rev-%06d.json" % rev)
                if not os.path.exists(path):
                    return None
                try:
                    with open(path, encoding="utf-8") as f:
                        return json.load(f)
                except Exception:
                    return None
            sa, sb = load(a), load(b)
            if not sa or not sb:
                return self._send({"ok": False, "error": "rev not found"}, 404)
            d = diff_states(sa, sb)
            return self._send({"ok": True, "session": safe_name(want),
                               "a": a, "b": b, "diff": d,
                               "summary": d["summary"],
                               "a_title": sa.get("title"), "b_title": sb.get("title"),
                               "a_url": sa.get("url"), "b_url": sb.get("url")})

        if p == "/api/spaces":
            allowed = ctx["grant"]["spaces"] if ctx["grant"] else ["*"]
            rows = spaces_list(uid, allowed)
            return self._send({"ok": True, "account": uid,
                               "total": len(rows), "spaces": rows})

        if p == "/api/ops":
            limit = max(1, min(to_int((q.get("limit") or ["60"])[0], 60), 200))
            space = (q.get("space") or [None])[0]
            sp = ctx["grant"]["spaces"] if ctx["grant"] else ["*"]
            # 未指定 space：ops_load 已按授权空间集合过滤，直接收窄即可；
            # 只有显式指定了一个授权外的空间才拒绝。
            if ctx["grant"] and space and "*" not in sp and space not in sp:
                return self._send({"ok": False, "error": "space not granted"}, 403)
            rows = ops_load(uid, sp, limit, space)
            return self._send({"ok": True, "account": uid,
                               "total": len(rows), "ops": rows})

        if p == "/api/stream":
            s = get_session(uid, want)
            since = to_int((q.get("since") or ["0"])[0])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            # 显式 chunked：不发 Content-Length 时 urllib3/requests 会缓冲到连接关闭，
            # 浏览器 EventSource 能流式读、Python 客户端却收不到逐条事件。
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-Accel-Buffering", "no")
            self.end_headers()

            def emit(payload):
                b = payload.encode("utf-8")
                self.wfile.write(("%x\r\n" % len(b)).encode() + b + b"\r\n")
                self.wfile.flush()

            try:
                with s.lock:
                    cur = s.rev
                if since and since < cur:
                    with s.lock:
                        for r in range(since + 1, cur + 1):
                            if r in s.diffs:
                                emit("data: " + json.dumps(s.diffs[r], ensure_ascii=False) + "\n\n")
                last = cur
                # 主动按版本号轮询：不依赖条件变量唤醒，连续变动绝不漏推
                while True:
                    with s.lock:
                        cur = s.rev
                        pending = [s.diffs[r] for r in range(last + 1, cur + 1)
                                   if r in s.diffs]
                    if pending:
                        for d in pending:
                            emit("data: " + json.dumps(d, ensure_ascii=False) + "\n\n")
                        last = cur
                    else:
                        emit(": ping\n\n")
                    time.sleep(0.3)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return

        if p == "/api/health":
            mine = [k.split("/", 1)[1] for k in SESSIONS if k.startswith(uid + "/")]
            if ctx["grant"] and "*" not in ctx["grant"]["spaces"]:
                mine = [x for x in mine if x in ctx["grant"]["spaces"]]
            return self._send({"ok": True, "sessions": mine,
                               "chrome": chrome_base(),
                               "auth_required": REQUIRE_AUTH,
                               "account": uid,
                               "via": "grant" if ctx["grant"] else "session"})
        if p == "/api/whoami":
            return self._send({"ok": True, "auth_required": REQUIRE_AUTH,
                               "signed_in": bool(ident["ok"]),
                               "account": uid, "nick": ident.get("nick"),
                               "role": ident.get("role"),
                               "status": ident.get("status"),
                               "via": "grant" if ctx["grant"] else "session",
                               "grant": ({"id": ctx["grant"]["id"],
                                          "scope": ctx["grant"]["scope"],
                                          "spaces": ctx["grant"]["spaces"],
                                          "exp": ctx["grant"]["exp"]}
                                         if ctx["grant"] else None),
                               "login": LOGIN_PAGE})

        return self._send({"ok": False, "error": "unknown path"}, 404)

    def do_POST(self):
        t = time.time()
        u = urlparse(self.path)
        p = u.path
        dbg("HTTP enter", method="POST", path=self.path[:180],
            x_session=bool(self.headers.get("x-session")),
            x_grant=bool(self.headers.get("x-grant")),
            clen=self.headers.get("Content-Length"),
            thr=threading.current_thread().name)
        ctx = self._ctx()
        uid, allowed = ctx["uid"], ctx["ok"]
        if p.startswith("/api/") and not allowed:
            return self._need_login(ctx["grant_error"])
        b = self._body()
        name = (b.get("session")
                or (parse_qs(u.query).get("session") or ["default"])[0])
        if p.startswith("/api/") and allowed and not self._authorize(ctx, p, name):
            return
        dbg("HTTP ctx", method="POST", path=p, uid=uid, allowed=allowed,
            grant=bool(ctx["grant"]), name=name, body=str(b)[:220])

        try:
            if p == "/api/grants" and allowed:
                with GRANT_LOCK:
                    if b.get("action") == "cleanup":
                        rows = grants_load(uid)
                        left = [x for x in rows if x.get("exp", 0) > time.time()]
                        grants_save(uid, left)
                        return self._send({"ok": True,
                                           "removed": len(rows) - len(left)})
                    if b.get("action") in ("pause", "resume"):
                        rows = grants_load(uid)
                        hit = 0
                        for x in rows:
                            if x.get("id") == b.get("id"):
                                x["paused"] = (b["action"] == "pause")
                                hit += 1
                        grants_save(uid, rows)
                        return self._send({"ok": True, "updated": hit,
                                           "paused": b["action"] == "pause"})
                    if b.get("action") == "revoke":
                        rows = grants_load(uid)
                        left = [x for x in rows if x.get("id") != b.get("id")]
                        grants_save(uid, left)
                        return self._send({"ok": True, "revoked": len(rows) - len(left)})
                    if b.get("action") == "create":
                        spaces = b.get("spaces") or ["*"]
                        if isinstance(spaces, str):
                            spaces = [spaces]
                        # '*' 是「全部空间」通配符，不能被 safe_name 洗成 default，
                        # 否则选「全部空间」实际只授权了一个空间。
                        g = grant_new(uid, b.get("label"),
                                      [(x if x == "*" else safe_name(x)) for x in spaces] or ["*"],
                                      b.get("scope"), b.get("days"))
                        return self._send({"ok": True, "grant": g})
                return self._send({"ok": False, "error": "unknown action"}, 400)

            if p == "/api/spaces":
                if ctx["grant"] and ctx["grant"]["scope"] != "act":
                    return self._send({"ok": False, "error": "read-only grant"}, 403)
                if ctx["grant"] and "*" not in ctx["grant"]["spaces"] \
                        and safe_name(b.get("name")) not in ctx["grant"]["spaces"]:
                    return self._send({"ok": False, "error": "space not granted"}, 403)
                if b.get("action") != "remove":
                    return self._send({"ok": False, "error": "unknown action"}, 400)
                nm = safe_name(b.get("name"))
                if nm == "default":
                    return self._send({"ok": False, "error": "cannot remove default"}, 400)
                key = space_remove(uid, nm)
                op_log(uid, nm, ctx, "remove space " + nm, True, key, None, time.time() - t)
                return self._send({"ok": True, "removed": key})

            if p == "/api/open":
                s = get_session(uid, name)
                r = s.command("goto", url=b.get("url", ""))
                op_log(uid, name, ctx, "goto " + str(b.get("url", "")),
                       r.get("ok"), r.get("out"), r.get("rev"), time.time() - t)
                return self._send(r)

            if p == "/api/command":
                s = get_session(uid, name)
                action = (b.get("line") or b.get("text") or b.get("cmd") or "")
                if b.get("ref"):
                    action += " " + str(b["ref"])
                try:
                    if "line" in b or b.get("cmd") == "line":
                        r = s.line(b.get("line") or b.get("text") or "")
                    else:
                        r = s.command(
                            b.get("cmd", ""), ref=b.get("ref", ""),
                            text=b.get("text", ""), js=b.get("js", ""),
                            ms=str(b.get("ms", "300")), url=b.get("url", ""),
                            key=b.get("key", "Enter"), settle=b.get("settle", 350))
                except Exception as e:
                    op_log(uid, name, ctx, action, False, str(e), None, time.time() - t)
                    raise
                op_log(uid, name, ctx, action, r.get("ok"), r.get("out"),
                       r.get("rev"), time.time() - t)
                return self._send(r)

            if p == "/api/line":
                s = get_session(uid, name)
                r = s.line(b.get("text", ""))
                op_log(uid, name, ctx, str(b.get("text", "")), r.get("ok"),
                       r.get("out"), r.get("rev"), time.time() - t)
                return self._send(r)

            return self._send({"ok": False, "error": "unknown path"}, 404)
        except Exception as e:
            dbg("HTTP POST EXC", path=p, exc=type(e).__name__, msg=str(e)[:200],
                elapsed=round(time.time() - t, 3))
            return self._send({"ok": False, "error": str(e)}, 400)
        finally:
            dbg("HTTP leave", method="POST", path=p, elapsed=round(time.time() - t, 3))


def main():
    global CHROME_PORT, HEADFUL, NO_CHROME
    ap = argparse.ArgumentParser(description="纯指令网页浏览器中转站")
    ap.add_argument("--host", default=os.environ.get("IB_HOST", "127.0.0.1"))
    # 平台只给环境变量不给命令行时，IB_PORT / IB_CHROME_PORT 直接生效
    ap.add_argument("--port", type=int, default=to_int(os.environ.get("IB_PORT"), 8765))
    ap.add_argument("--chrome-port", type=int, default=to_int(os.environ.get("IB_CHROME_PORT"), 9222))
    ap.add_argument("--profile", help="本机模式的 Chrome 用户目录")
    ap.add_argument("--headful", action="store_true")
    ap.add_argument("--no-chrome", action="store_true", help="连已启动的 Chrome")
    a = ap.parse_args()

    CHROME_PORT = a.chrome_port
    HEADFUL = a.headful
    NO_CHROME = a.no_chrome
    if a.profile:
        os.environ["IB_LOCAL_PROFILE"] = a.profile
    os.makedirs(DATA, exist_ok=True)

    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    srv.daemon_threads = True
    print("纯指令网页浏览器中转站: http://%s:%d" % (a.host, a.port), flush=True)
    print("API: /api/open  /api/command  /api/state  /api/stream  /api/archive  /api/whoami", flush=True)
    print("账号: " + ("已接入全站统一身份（IB_REQUIRE_AUTH=1）" if REQUIRE_AUTH
                      else "未开启闸门，设 IB_REQUIRE_AUTH=1 接入全站统一身份"), flush=True)
    # 平台调度停止 / 休眠时发 SIGTERM，转成正常收尾，避免 Chrome 子进程泄漏
    signal.signal(signal.SIGTERM,
                  lambda *_: threading.Thread(target=srv.shutdown, daemon=True).start())
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        with BROWSER_LOCK:
            procs = [b["proc"] for b in BROWSERS.values() if b["proc"]]
        for proc in procs:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    main()
