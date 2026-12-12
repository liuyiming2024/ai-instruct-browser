#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
instruct_browser.py — 给 AI 用的「纯指令版」浏览器（自写实现）

不依赖 Playwright MCP / browser-use / puppeteer，只通过 Chrome DevTools Protocol
驱动一个真实 Chrome，自己把页面压成带 ref 编号的紧凑文本快照。

AI 与它的全部接口就是「一行指令 -> 一段文本」：
    goto <url>              打开页面（等 document.readyState）
    snapshot                返回渲染后的语义树，交互元素带 [ref=eN]
    click <ref>             点击（走元素自身 click，兼容 React/Vue）
    realclick <ref>         用 CDP 真实鼠标坐标点击
    type <ref> <text>       输入（native setter + input/change 事件）
    press <ref> <key>       在元素上按 Enter/Tab 等
    eval <js>               执行 JS，返回 JSON 结果
    text                    返回 body.innerText
    wait <ms>               等待
    waitfor <css>           等到选择器出现
    screenshot <path>       截图
    cookies                 查看当前域 Cookie
    help / quit

三种运行方式：
    python3 instruct_browser.py --repl                  交互式
    echo 'goto https://x' | python3 instruct_browser.py     纯文本行进 / 行出
    echo '{"cmd":"click","arg":"e1"}' | python3 instruct_browser.py --jsonl   JSONL，给 agent 用

接已有登录态：
    python3 instruct_browser.py --repl --profile /path/to/profile --headful
    python3 instruct_browser.py --repl --port 9222     （连你自己已启动的 Chrome）
"""

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

import requests
import websocket  # websocket-client


# ---------------------------------------------------------------- CDP 客户端

class CDP:
    def __init__(self, ws_url, timeout=15):
        self.ws = websocket.create_connection(ws_url, timeout=timeout)
        self.seq = 0
        self.events = []

    def call(self, method, params=None, timeout=20):
        self.seq += 1
        mid = self.seq
        self.ws.send(json.dumps({"id": mid, "method": method,
                                 "params": params or {}}, ensure_ascii=False))
        deadline = time.time() + timeout
        while time.time() < deadline:
            raw = self.ws.recv()
            if not raw:
                continue
            msg = json.loads(raw)
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"CDP {method}: {msg['error']}")
                return msg.get("result", {})
            if "method" in msg:
                self.events.append(msg)
                if len(self.events) > 200:
                    self.events.pop(0)
        raise TimeoutError(f"CDP {method} 超时")

    def js(self, expr, await_promise=False):
        r = self.call("Runtime.evaluate", {
            "expression": expr,
            "returnByValue": True,
            "awaitPromise": await_promise,
            "userGesture": True,
        })
        if "exceptionDetails" in r:
            d = r["exceptionDetails"]
            raise RuntimeError("JS 异常: " + str(d.get("text", d)))
        return r.get("result", {}).get("value")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


# ------------------------------------------------------- 自研快照（核心）

SNAPSHOT_JS = r"""
(() => {
  const SKIP = new Set(['SCRIPT','STYLE','NOSCRIPT','SVG','PATH','TEMPLATE','LINK','META','HEAD']);
  const INTERACTIVE = 'a[href],button,input,textarea,select,summary,[role="button"],[role="link"],[role="textbox"],[contenteditable="true"],[onclick],[tabindex]';
  const lines = [];
  let n = 0;

  function visible(el) {
    if (!(el instanceof Element)) return false;
    if (el.closest('[hidden],[aria-hidden="true"]')) return false;
    const s = getComputedStyle(el);
    if (s.display === 'none' || s.visibility === 'hidden' || s.opacity === '0') return false;
    const r = el.getBoundingClientRect();
    if (r.width === 0 && r.height === 0 && s.position !== 'fixed') return false;
    return true;
  }

  function label(el) {
    const tag = el.tagName.toLowerCase();
    let role = el.getAttribute('role') || ({
      A:'link', BUTTON:'button', INPUT:'input', TEXTAREA:'textbox',
      SELECT:'combobox', SUMMARY:'button', H1:'heading', H2:'heading',
      H3:'heading', LI:'listitem', UL:'list', OL:'list', IMG:'img',
      TABLE:'table', TR:'row', TD:'cell', TH:'columnheader'
    })[tag] || tag;
    if (tag === 'input') role = ({checkbox:'checkbox', radio:'radio',
      submit:'button', button:'button'})[el.type] || 'textbox';
    return role;
  }

  function hasVisibleElChild(el) {
    for (const c of el.children) if (c instanceof Element && visible(c)) return true;
    return false;
  }

  // 容器只取短标签（aria-label / placeholder），避免把整棵子树文本塞进一行；
  // 叶子元素才用 innerText，且不再单独输出它的文本子节点。
  function name(el, container) {
    let s = el.getAttribute('aria-label') || el.getAttribute('alt') || '';
    if (!s && el.id) {
      const l = document.querySelector('label[for="' + CSS.escape(el.id) + '"]');
      if (l) s = l.innerText.trim();
    }
    if (!s && el.closest('label')) s = el.closest('label').innerText.trim();
    if (!s && el.placeholder) s = el.placeholder;
    if (!s && !container) s = (el.innerText || el.value || '').trim();
    s = s.replace(/\s+/g, ' ').slice(0, 90);
    return s;
  }

  function walk(el, depth) {
    if (depth > 14 || lines.length > 220) return;
    for (const child of el.childNodes) {
      if (!(child instanceof Element)) {
        if (child.nodeType === 3) {
          const t = child.nodeValue.replace(/\s+/g, ' ').trim();
          // 容器里的散文本一般是空白；叶子文本已在 name 里，不重复输出
          if (t && t.length > 1 && hasVisibleElChild(el)) {
            lines.push('  '.repeat(depth) + '- text "' + t.slice(0,120) + '"');
          }
        }
        continue;
      }
      if (SKIP.has(child.tagName) || !visible(child)) continue;
      const tag = child.tagName.toLowerCase();
      const container = hasVisibleElChild(child);
      const role = label(child);
      let line = '  '.repeat(depth) + '- ' + role;
      const nm = name(child, container);
      if (nm) line += ' "' + nm + '"';
      if (child.matches(INTERACTIVE)) {
        n += 1;
        const ref = 'e' + n;
        child.setAttribute('data-ib-ref', ref);
        line += ' [ref=' + ref + ']';
        if (tag === 'input' || tag === 'textarea') {
          line += ' value="' + String(child.value).slice(0,60) + '"';
        }
        if (child.disabled) line += ' [disabled]';
        if (child.checked === true) line += ' [checked]';
      }
      lines.push(line);
      if (container) walk(child, depth + 1);
    }
  }

  // 清掉上一轮编号，避免残留 ref 误导
  document.querySelectorAll('[data-ib-ref]').forEach(e => e.removeAttribute('data-ib-ref'));
  lines.push('[page] ' + document.title + ' | ' + location.href);
  walk(document.body, 0);
  return { text: lines.join('\n'), refs: n };
})()
"""

CLICK_JS = r"""
(() => {
  const el = document.querySelector('[data-ib-ref="__REF__"]');
  if (!el) return 'NO_SUCH_REF';
  el.scrollIntoView({block:'center'});
  el.click();
  return 'CLICKED ' + el.tagName + ' ' + (el.innerText || el.value || '').trim().slice(0,60);
})()
"""

TYPE_JS = r"""
(() => {
  const el = document.querySelector('[data-ib-ref="__REF__"]');
  if (!el) return 'NO_SUCH_REF';
  const val = __VAL__;
  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype
              : el.tagName === 'SELECT'  ? HTMLSelectElement.prototype
              : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  if (setter) setter.call(el, val); else el.value = val;
  el.dispatchEvent(new Event('input',  {bubbles:true}));
  el.dispatchEvent(new Event('change', {bubbles:true}));
  el.focus();
  return 'TYPED ' + JSON.stringify(el.value).slice(0,120);
})()
"""

RECT_JS = r"""
(() => {
  const el = document.querySelector('[data-ib-ref="__REF__"]');
  if (!el) return null;
  el.scrollIntoView({block:'center'});
  const r = el.getBoundingClientRect();
  return {x: r.left + r.width/2, y: r.top + r.height/2};
})()
"""

KEY_JS = r"""
(() => {
  const el = document.querySelector('[data-ib-ref="__REF__"]');
  if (!el) return 'NO_SUCH_REF';
  el.focus();
  const k = __KEY__;
  const map = {Enter:13, Tab:9, Escape:27, Backspace:8, ArrowDown:40, ArrowUp:38, Space:32};
  const code = map[k] || (k.length === 1 ? k.toUpperCase().charCodeAt(0) : 13);
  el.dispatchEvent(new KeyboardEvent('keydown', {key:k, code:k, keyCode:code, which:code, bubbles:true}));
  el.dispatchEvent(new KeyboardEvent('keyup',   {key:k, code:k, keyCode:code, which:code, bubbles:true}));
  if (k === 'Enter' && el.form) el.form.dispatchEvent(new Event('submit', {bubbles:true, cancelable:true}));
  return 'PRESSED ' + k;
})()
"""


# ------------------------------------------------------------ 指令路由器

class InstructBrowser:
    def __init__(self, cdp):
        self.c = cdp
        self.c.call("Page.enable")
        self.c.call("Runtime.enable")
        self.c.call("Network.enable")

    @staticmethod
    def _ref(arg):
        r = (arg or "").strip().split()[0] if arg.strip() else ""
        if not r.startswith("e"):
            raise ValueError("需要 ref，例如 e3；先跑 snapshot")
        return r

    def run(self, line):
        line = line.strip()
        if not line or line.startswith("#"):
            return ""
        cmd, _, arg = line.partition(" ")
        arg = arg.strip()
        c = self.c

        if cmd == "help":
            return ("指令: goto <url> | snapshot | click <ref> | realclick <ref> | "
                    "type <ref> <text> | press <ref> <key> | eval <js> | text | "
                    "wait <ms> | waitfor <css> | screenshot <path> | cookies | quit")

        if cmd == "goto":
            c.call("Page.navigate", {"url": arg})
            for _ in range(60):
                if c.js("document.readyState") == "complete":
                    break
                time.sleep(0.1)
            return "NAVIGATED " + str(c.js("location.href"))

        if cmd == "snapshot":
            r = c.js(SNAPSHOT_JS)
            return r["text"] + f"\n[refs={r['refs']}]"

        if cmd == "click":
            return c.js(CLICK_JS.replace("__REF__", self._ref(arg)))

        if cmd == "realclick":
            ref = self._ref(arg)
            pt = c.js(RECT_JS.replace("__REF__", ref))
            if not pt:
                return "NO_SUCH_REF"
            for typ in ("mousePressed", "mouseReleased"):
                c.call("Input.dispatchMouseEvent", {
                    "type": typ, "x": pt["x"], "y": pt["y"],
                    "button": "left", "clickCount": 1})
            return f"REALCLICK at ({pt['x']:.0f},{pt['y']:.0f})"

        if cmd == "type":
            parts = arg.split(None, 1)
            if len(parts) < 2:
                raise ValueError("用法: type e3 要输入的内容")
            ref, val = parts[0], parts[1]
            return c.js(TYPE_JS.replace("__REF__", ref).replace("__VAL__", json.dumps(val, ensure_ascii=False)))

        if cmd == "press":
            parts = arg.split(None, 1)
            if len(parts) < 2:
                raise ValueError("用法: press e3 Enter")
            ref, key = parts[0], parts[1]
            return c.js(KEY_JS.replace("__REF__", ref).replace("__KEY__", json.dumps(key)))

        if cmd == "eval":
            v = c.js(arg, await_promise=True)
            return "EVAL " + json.dumps(v, ensure_ascii=False, default=str)[:4000]

        if cmd == "text":
            return "TEXT " + str(c.js("document.body.innerText"))[:4000]

        if cmd == "wait":
            time.sleep(min(int(arg or "300"), 20000) / 1000.0)
            return f"WAITED {arg or '300'}ms"

        if cmd == "waitfor":
            sel = json.dumps(arg)
            for _ in range(80):
                if c.js(f"!!document.querySelector({sel})"):
                    return "FOUND " + arg
                time.sleep(0.15)
            return "TIMEOUT " + arg

        if cmd == "screenshot":
            path = arg or "ib_shot.png"
            r = c.call("Page.captureScreenshot", {"format": "png"})
            with open(path, "wb") as f:
                f.write(base64.b64decode(r["data"]))
            return "SCREENSHOT " + os.path.abspath(path)

        if cmd == "cookies":
            ck = c.call("Network.getCookies").get("cookies", [])
            return "COOKIES " + json.dumps(
                [{"name": x["name"], "domain": x["domain"]} for x in ck[:40]],
                ensure_ascii=False)

        if cmd in ("quit", "close", "exit"):
            raise SystemExit

        raise ValueError("未知指令: " + cmd + "（help 看全部）")


# -------------------------------------------------------------- Chrome 启动

def find_chrome():
    for name in ("google-chrome", "google-chrome-stable", "chromium",
                 "chromium-browser", "chrome"):
        p = shutil.which(name)
        if p:
            return p
    raise RuntimeError("没找到 Chrome/Chromium，请装一个或用 --port 连已有实例")


def start_chrome(port, profile, headful):
    args = [find_chrome(), f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}", "--no-sandbox",
            "--disable-dev-shm-usage", "--disable-gpu",
            "--no-first-run", "--no-default-browser-check",
            "--remote-allow-origins=*"]
    if not headful:
        args.append("--headless=new")
    args.append("about:blank")
    return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def connect(port):
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            requests.get(base + "/json/version", timeout=0.5)
            break
        except Exception:
            time.sleep(0.15)
    else:
        raise RuntimeError("Chrome 调试端口没起来")
    try:
        tab = requests.put(base + "/json/new?about:blank", timeout=5).json()
    except Exception:
        tab = requests.get(base + "/json/list", timeout=5).json()[0]
    return tab["webSocketDebuggerUrl"]


# ------------------------------------------------------------------- main

def emit(out, jsonl, ok=True, cmd=""):
    if jsonl:
        print(json.dumps({"ok": ok, "cmd": cmd, "out": out}, ensure_ascii=False), flush=True)
    else:
        print(out, flush=True)


def main():
    ap = argparse.ArgumentParser(description="纯指令版浏览器（自写 CDP 实现）")
    ap.add_argument("--repl", action="store_true", help="交互式 REPL")
    ap.add_argument("--jsonl", action="store_true", help="JSONL 输入/输出，给 agent 用")
    ap.add_argument("--batch", help="分号分隔的一次性指令串")
    ap.add_argument("--port", type=int, default=0, help="连已有 Chrome 的调试端口")
    ap.add_argument("--profile", help="Chrome 用户目录（持久化登录态）")
    ap.add_argument("--headful", action="store_true", help="有界面（配合已登录的 Chrome）")
    ap.add_argument("--keep", action="store_true", help="退出时不关 Chrome")
    a = ap.parse_args()

    port = a.port or 9222
    owned = not a.port
    profile = a.profile or tempfile.mkdtemp(prefix="ib-profile-")
    proc = start_chrome(port, profile, a.headful) if owned else None

    try:
        cdp = CDP(connect(port))
        ib = InstructBrowser(cdp)

        if a.batch:
            for line in a.batch.split(";"):
                line = line.strip()
                if not line:
                    continue
                try:
                    emit(ib.run(line), a.jsonl, cmd=line)
                except (ValueError, RuntimeError, TimeoutError) as e:
                    emit("ERROR " + str(e), a.jsonl, ok=False, cmd=line)
            return

        if a.repl:
            print("纯指令浏览器就绪。输入 help 看指令，quit 退出。", flush=True)
            while True:
                try:
                    line = input("ib> ").strip()
                except (EOFError, KeyboardInterrupt):
                    break
                try:
                    print(ib.run(line), flush=True)
                except SystemExit:
                    break
                except Exception as e:
                    print("ERROR " + str(e), flush=True)
            return

        # 默认：stdin 一行指令 -> stdout 一段文本（或 JSONL）
        for raw in sys.stdin:
            line = raw.strip()
            if not line:
                continue
            if a.jsonl:
                try:
                    obj = json.loads(line)
                    line = (obj.get("cmd", "") + " " + obj.get("arg", "")).strip()
                except json.JSONDecodeError:
                    pass
            try:
                emit(ib.run(line), a.jsonl, cmd=line)
            except SystemExit:
                break
            except Exception as e:
                emit("ERROR " + str(e), a.jsonl, ok=False, cmd=line)
    finally:
        try:
            cdp.close()
        except Exception:
            pass
        if proc and not a.keep:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()


if __name__ == "__main__":
    main()
