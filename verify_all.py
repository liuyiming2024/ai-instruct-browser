#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""整仓端到端验收：不信任文档，只信任实际跑出来的结果。

用法: python3 verify_all.py
依赖: pip install requests websocket-client playwright（另需本机 Chrome/Chromium）
会自起一个本地目标站 + 主服务 + 真实 Chrome，用 Playwright 驱动用户侧网页，
逐项验证 27 个断言，最后打印 PASS/FAIL 汇总。端口随机，不依赖外部服务。
"""
import atexit, json, os, random, re, shutil, subprocess, sys, time, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import requests
from playwright.sync_api import sync_playwright

APP = os.path.dirname(os.path.abspath(__file__))
LOG = os.path.join(APP, 'verify_server.log')
CHROME = next((shutil.which(n) for n in (
    'google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser', 'chrome'
) if shutil.which(n)), '/usr/bin/google-chrome')
_P = random.randint(21000, 29000)
TARGET_PORT, IB_PORT, CHROME_PORT = _P, _P + 1, _P + 2
B = 'http://127.0.0.1:%d' % IB_PORT
RESULTS = []

def check(name, cond, detail=''):
    RESULTS.append((name, bool(cond), str(detail)[:200]))
    print(('PASS  ' if cond else 'FAIL  ') + name + ('  | ' + str(detail)[:200] if detail else ''), flush=True)

# ---------- 1. 一个「别的网页」：HTTP 站 + JS 动态渲染 ----------
TARGET_HTML = '''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>合规示例站 · Verify</title></head><body>
<h1>合规示例站</h1><p>列表由 JS 延迟渲染，初始 HTML 里没有。</p>
<div id="list"></div><button id="add">加一行</button>
<input id="q" placeholder="搜索词"><p id="echo">回显：（空）</p>
<script>
setTimeout(()=>{const u=document.createElement('ul');
 for(let i=1;i<=3;i++){const l=document.createElement('li');l.textContent='JS 行 '+i;u.appendChild(l)}
 document.getElementById('list').appendChild(u)},300);
let n=0;
document.getElementById('add').onclick=()=>{n++;const l=document.createElement('li');
 l.textContent='服务端口令新增 '+n;document.querySelector('#list ul').appendChild(l)};
document.getElementById('q').addEventListener('input',e=>{
 document.getElementById('echo').textContent='回显：'+e.target.value});
</script></body></html>'''.encode('utf-8')

class Target(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        self.send_response(200)
        self.send_header('Content-Type','text/html; charset=utf-8')
        self.send_header('Content-Length',str(len(TARGET_HTML)))
        self.end_headers(); self.wfile.write(TARGET_HTML)

tsrv = ThreadingHTTPServer(('127.0.0.1', TARGET_PORT), Target)
threading.Thread(target=tsrv.serve_forever, daemon=True).start()

# ---------- 2. 起主服务 ----------
for d in ('data', '.chrome-profile-%d' % CHROME_PORT):
    p = os.path.join(APP, d)
    subprocess.run(['rm','-rf',p])
log = open(LOG,'w')
srv = subprocess.Popen([sys.executable, os.path.join(APP,'server.py'),
                        '--port',str(IB_PORT),'--chrome-port',str(CHROME_PORT)],
                       cwd=APP, stdout=log, stderr=subprocess.STDOUT)
atexit.register(lambda: (tsrv.shutdown(), srv.terminate(), (srv.wait(timeout=5) if srv.poll() is None else None)))
for _ in range(60):
    try: requests.get(B+'/api/health',timeout=1); break
    except Exception: time.sleep(.3)
else:
    print('SERVER DID NOT START'); sys.exit(1)
check('服务启动 /api/health', requests.get(B+'/api/health').json().get('ok'))

# ---------- 3. 全 API ----------
r = requests.post(B+'/api/open', json={'url':'http://127.0.0.1:%d/'%TARGET_PORT}, timeout=60).json()
print('OPEN RAW =', json.dumps(r, ensure_ascii=False)[:500], flush=True)
check('POST /api/open 转接别的网页', r.get('ok') and (r.get('state') or {}).get('url','').startswith('http://127.0.0.1:%d'%TARGET_PORT), 'rev=%s'%r.get('rev'))
check('存档拿到渲染后 refs', set((r.get('state') or {}).get('refs') or {}) >= {'e1','e2'}, list(((r.get('state') or {}).get('refs') or {})))

f = requests.get(B+'/api/state?full=1', timeout=20).json()
check('GET /api/state?full=1 全量节点', f.get('ok') and len((f.get('state') or {}).get('nodes') or []) >= 9,
      'nodes=%d'%len(f['state']['nodes']))
check('JS 延迟渲染内容进首屏存档', 'JS 行 1' in (f['state'].get('text') or ''))

a = requests.get(B+'/api/archive', timeout=20).json()
refs = re.findall(r'data-ib-ref="(e\d+)"', a.get('html') or '')
check('GET /api/archive 完整 HTML + ref 标记', bool(a.get('html')) and set(refs) >= {'e1','e2'},
      'html_len=%d refs=%s'%(len(a.get('html') or ''), refs))

c = requests.post(B+'/api/command', json={'line':'click e1'}, timeout=30).json()
check('POST /api/command 纯文本指令', c.get('ok') and str(c.get('out','')).startswith('CLICKED'), c.get('out'))
check('指令响应直接带增量 diff', c['diff']['op']=='diff' and len(c['diff']['changes'])>0,
      c['diff']['summary'])
check('diff 不重传整页', all('html' not in x for x in c['diff']['changes']))

t = requests.post(B+'/api/command',
                  json={'cmd':'type','ref':'e2','text':'来自指令的文本'}, timeout=30).json()
check('结构化指令 type', str(t.get('out','')).startswith('TYPED'), t.get('out'))
e = requests.post(B+'/api/command',
                  json={'line':'eval document.getElementById("echo").innerText'}, timeout=30).json()
check('eval 读回真实 Chrome 状态', '来自指令的文本' in str(e.get('out','')), e.get('out'))

s = requests.get(B+'/api/state?since=1', timeout=20).json()
check('GET /api/state?since=N 只回增量', s['mode']=='diff' and s['diff_count']>=2,
      'revs=%s'%[d['rev'] for d in s['diffs']])

# 畸形数字参数不应让 API 崩成无 JSON 的 500（分库后新增的服务端健壮性回归）
_bad_state = requests.get(B+'/api/state?since=abc', timeout=10)
check('GET /api/state?since=abc 回 JSON 不崩',
      _bad_state.status_code==200 and _bad_state.json().get('ok') is True,
      'HTTP %s'%_bad_state.status_code)
_bad_arch = requests.get(B+'/api/archive?rev=abc', timeout=10)
try:
    _arch_json = _bad_arch.json()
except Exception:
    _arch_json = {}
check('GET /api/archive?rev=abc 回 JSON 不崩',
      _bad_arch.status_code==200 and bool(_arch_json.get('html')),
      'HTTP %s'%_bad_arch.status_code)

# 版本时间线：查询目录，不反复读大存档
tl = requests.get(B+'/api/timeline?limit=80',timeout=10).json()
check('GET /api/timeline 返回版本目录',
      tl.get('ok') and tl.get('total',0)>=3 and len(tl.get('versions',[]))>=3,
      'total=%s'%tl.get('total'))
check('时间线按版本倒序且带节点数/变动摘要',
      tl['versions'][0]['rev'] > tl['versions'][-1]['rev']
      and all(('nodes' in v and 'title' in v and 'summary' in v) for v in tl['versions']),
      str(tl['versions'][0])[:150])

# 版本比对：发布页承诺「可比对」，这里兑现
cv = requests.get(B+'/api/compare?a=1', timeout=10).json()
check('GET /api/compare 比对任意两版',
      cv.get('ok') and cv.get('a')==1 and cv.get('b')>=3
      and isinstance(cv.get('diff',{}).get('changes'), list)
      and len(cv['diff']['changes'])>0, cv.get('summary'))
check('比对结果带节点级增删与字段变化',
      any(x['op']=='add' for x in cv['diff']['changes'])
      and any('key' in x for x in cv['diff']['changes']),
      str(cv['diff']['changes'][:2])[:180])
cv2 = requests.get(B+'/api/compare?a=1&b=1', timeout=10).json()
check('同一版本互比为零变动', cv2.get('ok') and cv2['diff']['changes']==[],
      cv2.get('summary'))
check('比对不存在版本返回 404 JSON',
      requests.get(B+'/api/compare?a=999999',timeout=10).status_code==404)

# SSE
sse = []; ready = threading.Event()
def listen():
    try:
        with requests.get(B+'/api/stream?since='+str(s['diffs'][-1]['rev']), stream=True, timeout=8) as rr:
            ready.set()
            for line in rr.iter_lines(decode_unicode=True):
                if line and line.startswith('data: '): sse.append(json.loads(line[6:]))
    except Exception:
        pass  # 连接关闭时流式客户端的正常收尾
th = threading.Thread(target=listen, daemon=True); th.start()
ready.wait(timeout=6); time.sleep(.3)
requests.post(B+'/api/command', json={'line':'click e1'}, timeout=30)
th.join(timeout=5)
check('GET /api/stream SSE 推变动', len(sse)>=1, [d['summary'] for d in sse])

check('GET /publish 发布页', requests.get(B+'/publish',timeout=10).status_code==200
      and '共用一个浏览器' in requests.get(B+'/publish',timeout=10).text)
w = requests.get(B+'/api/whoami',timeout=10).json()
check('账号接入状态端点 /api/whoami', w['ok'] and w['auth_required'] is False
      and 'login.html' in w['login'] and w['account'] == 'local', str(w)[:120])
check('health 标注闸门状态与账号归属',
      requests.get(B+'/api/health',timeout=10).json().get('auth_required') is False
      and requests.get(B+'/api/health',timeout=10).json().get('account') == 'local')

# 账号/空间分开：另一个空间是独立会话、独立存档，且会话名不能穿越目录
r2 = requests.post(B+'/api/open?session=space2',
                   json={'url':'http://127.0.0.1:%d/'%TARGET_PORT}, timeout=60).json()
h2 = requests.get(B+'/api/health',timeout=10).json()
check('不同空间是独立会话', r2.get('ok') and 'default' in h2['sessions']
      and 'space2' in h2['sessions'], h2['sessions'])
st2 = requests.get(B+'/api/state?session=space2',timeout=10).json()
check('空间间存档互不串号', st2.get('ok') and '合规示例站' in ((st2.get('state') or {}).get('text') or ''))
requests.get(B+'/api/state?session=..%2F..%2Fevil',timeout=10)
h3 = requests.get(B+'/api/health',timeout=10).json()
check('会话名做路径清洗，防目录穿越',
      all('/' not in x and '..' not in x for x in h3['sessions'])
      and not os.path.exists(os.path.join(os.path.dirname(APP), 'evil')),
      h3['sessions'])

# ---- 空间管理：列自己的空间、范围收窄、清理 ----
sv = requests.get(B+'/api/spaces',timeout=10).json()
check('GET /api/spaces 列出本账号空间',
      sv.get('ok') and {'default','space2'} <= {x['name'] for x in sv.get('spaces',[])},
      [x['name'] for x in sv.get('spaces',[])])
check('空间列表带版本/存档数/体量/运行状态',
      all(all(k in x for k in ('rev','versions','bytes','live')) for x in sv['spaces']),
      str(sv['spaces'][0])[:160])

# ---- AI 接入授权：委托令牌不等于账号会话 ----
g = requests.post(B+'/api/grants', json={'action':'create','label':'验收助手',
                     'spaces':['default'],'scope':'read','days':7}, timeout=15).json()
tok = g.get('grant', {}).get('token')
check('可签发带范围的 AI 接入令牌', bool(tok) and tok.startswith('ibg_'), str(g)[:160])
GH = {'x-grant': tok}
check('只读授权可读存档', requests.get(B+'/api/state',headers=GH,timeout=10).status_code==200)
check('只读授权可查版本时间线',
      requests.get(B+'/api/timeline',headers=GH,timeout=10).json().get('ok') is True)
r = requests.post(B+'/api/command',headers=GH,json={'line':'snapshot'},timeout=15)
check('只读授权禁止操作', r.status_code==403 and 'read-only' in r.json().get('error',''), r.text[:120])
r = requests.get(B+'/api/state?session=space2',headers=GH,timeout=10)
check('授权限定空间，越界被拒', r.status_code==403 and 'space' in r.json().get('error',''), r.text[:120])
check('授权令牌不能管理授权', requests.get(B+'/api/grants',headers=GH,timeout=10).status_code==403)
sgr = requests.get(B+'/api/spaces',headers=GH,timeout=10).json()
check('只读授权只看到授权内的空间',
      sgr.get('ok') and [x['name'] for x in sgr['spaces']] == ['default'],
      [x['name'] for x in sgr.get('spaces',[])])
check('只读授权不能删空间',
      requests.post(B+'/api/spaces',headers=GH,
                    json={'action':'remove','name':'default'},timeout=10).status_code==403)
check('默认空间不可删除',
      requests.post(B+'/api/spaces',json={'action':'remove','name':'default'},timeout=10).status_code==400)
# 用临时空间做删除闭环，不动既有断言依赖的空间
requests.post(B+'/api/open?session=tempspace',
              json={'url':'http://127.0.0.1:%d/'%TARGET_PORT}, timeout=60)
check('临时空间出现在列表中',
      'tempspace' in [x['name'] for x in requests.get(B+'/api/spaces',timeout=10).json()['spaces']])
rm = requests.post(B+'/api/spaces',json={'action':'remove','name':'tempspace'},timeout=10).json()
check('可删除非默认空间并清掉会话与磁盘',
      rm.get('ok') and 'tempspace' not in requests.get(B+'/api/health',timeout=10).json()['sessions']
      and 'tempspace' not in [x['name'] for x in requests.get(B+'/api/spaces',timeout=10).json()['spaces']],
      str(rm)[:140])
check('删空间也进操作审计',
      any('remove space' in o['action'] for o in
          requests.get(B+'/api/ops',timeout=10).json()['ops']))
wi = requests.get(B+'/api/whoami',headers=GH,timeout=10).json()
check('whoami 标明是委托接入', wi.get('via')=='grant' and wi.get('grant',{}).get('scope')=='read')
check('授权列表不泄露令牌摘要',
      all('hash' not in x and 'token' not in x for x in
          requests.get(B+'/api/grants',timeout=10).json()['grants']))
# 暂停/恢复：临时收回但保留，与永久撤销区分
pr = requests.post(B+'/api/grants', json={'action':'pause','id':g['grant']['id']}, timeout=10).json()
check('可暂停一张接入授权', pr.get('ok') and pr.get('updated')==1 and pr.get('paused'))
r = requests.get(B+'/api/state',headers=GH,timeout=10)
check('暂停后立即失效且给出专门错误',
      r.status_code==401 and 'paused' in r.json().get('error',''), r.text[:120])
check('授权列表标出暂停状态',
      any(x.get('paused') for x in requests.get(B+'/api/grants',timeout=10).json()['grants']))
rr = requests.post(B+'/api/grants', json={'action':'resume','id':g['grant']['id']}, timeout=10).json()
check('可恢复已暂停的授权', rr.get('ok') and rr.get('paused') is False)
check('恢复后令牌重新可用',
      requests.get(B+'/api/state',headers=GH,timeout=10).status_code==200)
requests.post(B+'/api/grants', json={'action':'revoke','id':g['grant']['id']}, timeout=10)
r = requests.get(B+'/api/state',headers=GH,timeout=10)
check('撤销立即生效，且不得回落本机模式',
      r.status_code==401 and 'revoked' in r.json().get('error',''), r.text[:120])
check('伪造令牌被拒', requests.get(B+'/api/state',headers={'x-grant':'ibg_fake'},timeout=10).status_code==401)
# 可操作授权
g2 = requests.post(B+'/api/grants', json={'action':'create','label':'操作助手',
                     'spaces':['*'],'scope':'act','days':1}, timeout=15).json()['grant']
r = requests.post(B+'/api/command',headers={'x-grant':g2['token']},
                  json={'line':'snapshot'},timeout=30)
check('可操作授权允许下发指令', r.status_code==200 and r.json().get('ok'), r.text[:120])

# ---------- 4. 真浏览器驱动「用户侧网页」 ----------
base_rev = requests.get(B+'/api/state',timeout=10).json()['rev']
with sync_playwright() as p:
    br = p.chromium.launch(executable_path=CHROME,
                           args=['--no-sandbox','--disable-dev-shm-usage'], headless=True)
    pg = br.new_page(viewport={'width':1280,'height':900})
    errs = []
    pg.on('pageerror', lambda ex: errs.append(str(ex)))
    pg.goto(B+'/', wait_until='domcontentloaded', timeout=30000)
    check('用户侧网页打开无 JS 异常', len(errs)==0, errs[:2])
    pg.wait_for_function("() => document.querySelector('#acct')?.textContent !== '…'", timeout=15000)
    check('工作台显示当前账号与「我的空间」',
          pg.locator('#acct').count() == 1 and pg.locator('#space').count() == 1
          and len(pg.locator('#acct').inner_text().strip()) > 0,
          pg.locator('#acct').inner_text())
    pg.wait_for_function("() => document.querySelector('#grantInfo')?.textContent !== '由你决定范围'", timeout=15000)
    check('工作台可管理 AI 接入授权',
          pg.locator('#gNew').count() == 1 and pg.locator('#gScope').count() == 1
          and pg.locator('.grow').count() >= 1,
          pg.locator('#grantInfo').inner_text())
    pg.wait_for_function("() => document.querySelector('#grantInfo').textContent.includes('即将到期')", timeout=15000)
    check('授权面板提示即将到期',
          '即将到期' in pg.locator('#grantInfo').inner_text(),
          pg.locator('#grantInfo').inner_text())
    check('工作台授权可暂停/恢复而不必撤销',
          any(x in pg.locator('#grantList').inner_text() for x in ('暂停','恢复')),
          pg.locator('#grantList').inner_text()[:120])
    pg.wait_for_function("() => document.querySelectorAll('.orow').length >= 3", timeout=15000)
    pg.wait_for_function("() => document.querySelectorAll('.srow').length >= 2", timeout=15000)
    check('工作台显示我的空间与清理入口',
          pg.locator('#spacelist').count()==1 and pg.locator('.srow').count()>=2
          and pg.locator('.srow button', has_text='删除').count()>=1,
          'rows=%d'%pg.locator('.srow').count())
    check('工作台显示人和 AI 的最近操作',
          pg.locator('#opslist').count()==1 and pg.locator('.orow').count()>=3,
          'rows=%d'%pg.locator('.orow').count())
    check('本地模拟视图默认展示', pg.locator('#mirrorWrap').is_visible())
    pg.wait_for_function("() => document.querySelector('#mirror')?.srcdoc?.length > 200", timeout=15000)
    srcdoc = pg.evaluate("document.querySelector('#mirror').srcdoc")
    check('iframe srcdoc 还原整站存档', '合规示例站' in srcdoc and 'data-ib-ref' in srcdoc,
          'len=%d'%len(srcdoc))
    check('本地模拟禁止快照脚本重跑',
          'allow-scripts' not in (pg.locator('#mirror').get_attribute('sandbox') or ''),
          pg.locator('#mirror').get_attribute('sandbox'))
    # srcdoc 变更两次（回看版→最新版）后 iframe 会重新加载，
    # 必须等内部 DOM 真正就绪，否则 fr.locator 查到的还是旧 document。
    pg.wait_for_function("() => { const f=document.querySelector('#mirror');"
                         " try { return f.contentDocument.querySelectorAll('li').length >= 3; }"
                         " catch(e) { return false; } }", timeout=15000)
    fr = pg.frame_locator('#mirror')
    check('模拟页里能看到 JS 渲染内容', fr.locator('li', has_text='JS 行 1').count()>=1)

    # 用户在「本地模拟」里点按钮 -> 回传服务器 -> 真实 Chrome 执行 -> 重建模拟
    fr.locator('button#add').click()
    pg.wait_for_function("(r) => Number(document.querySelector('#status').textContent.match(/rev (\\d+)/)?.[1]) > r",
                         arg=base_rev, timeout=20000)
    pg.wait_for_timeout(1200)
    new_srcdoc = pg.evaluate("document.querySelector('#mirror').srcdoc")
    check('用户点击回传服务器并重建模拟', '服务端口令新增' in new_srcdoc,
          '新增行已出现在新存档' if '服务端口令新增' in new_srcdoc else new_srcdoc[:120])
    st = requests.get(B+'/api/state',timeout=10).json()
    check('服务器 rev 因用户操作增长', st['rev'] > base_rev, '%d -> %d'%(base_rev, st['rev']))

    # 用户在模拟页输入框里打字 -> type 指令回传
    fr.locator('input#q').fill('本地模拟输入')
    pg.wait_for_timeout(1600)
    ev = requests.post(B+'/api/command',
        json={'line':'eval document.getElementById("echo").innerText'}, timeout=30).json()
    check('模拟页输入回传成 type 指令', '本地模拟输入' in str(ev.get('out','')), ev.get('out'))

    # 视图切换 + 变更流
    pg.locator('.tab[data-view="tree"]').click()
    check('结构树视图可切换', pg.locator('#tree').is_visible() and pg.locator('.node').count()>5,
          'nodes=%d'%pg.locator('.node').count())
    check('变更流有记录', pg.locator('.diff').count()>=1, 'diffs=%d'%pg.locator('.diff').count())

    # 版本回放：读历史存档，只读、不回传指令
    pg.locator('.tab[data-view="replay"]').click()
    pg.wait_for_function("() => document.querySelectorAll('.rv').length >= 3", timeout=15000)
    check('版本回放列表可打开', pg.locator('#replay').is_visible()
          and pg.locator('.rv').count() >= 3, 'rows=%d'%pg.locator('.rv').count())
    pg.locator('.rv').last.locator('button', has_text='对比最新').click()
    pg.wait_for_function("() => document.querySelector('.cmpbox') !== null", timeout=15000)
    check('回放列表可对比该版与最新',
          pg.locator('.cmpbox .ch').count()==1 and pg.locator('.crow').count()>=1
          and 'rev ' in pg.locator('.cmpbox .ch').inner_text(),
          pg.locator('.cmpbox .ch').inner_text())
    pg.locator('.rv').nth(1).click()
    pg.wait_for_function("() => document.querySelector('#mirrorNote').textContent.includes('回放')", timeout=15000)
    check('回放渲染历史完整页面且显示回到最新',
          pg.locator('#mirrorWrap').is_visible() and pg.locator('#liveBtn').is_visible()
          and 'data-ib-ref' in pg.evaluate("document.querySelector('#mirror').srcdoc"),
          pg.locator('#mirrorNote').inner_text())
    rev_before = requests.get(B+'/api/state',timeout=10).json()['rev']
    fr.locator('button#add').click()
    pg.wait_for_timeout(1200)
    rev_after = requests.get(B+'/api/state',timeout=10).json()['rev']
    check('回放期间操作不回传服务器', rev_after == rev_before,
          '%d -> %d'%(rev_before,rev_after))
    pg.locator('#liveBtn').click()
    pg.wait_for_function("() => !document.querySelector('#mirrorNote').textContent.includes('回放')", timeout=15000)
    check('回到最新恢复实时模式', pg.locator('#liveBtn').is_hidden())
    # 操作记录→版本联动放在最后：它会两次改 srcdoc 触发 iframe 重载，
    # 放在前面会干扰「模拟页里能看到 JS 渲染内容」等既有断言。
    pg.locator('.orow').first.click()
    pg.wait_for_function("() => document.querySelector('#mirrorNote').textContent.includes('回放')", timeout=15000)
    check('点操作记录可回看它产生的那一版',
          pg.locator('#liveBtn').is_visible()
          and 'rev ' in pg.locator('#mirrorNote').inner_text(),
          pg.locator('#mirrorNote').inner_text())
    pg.locator('#liveBtn').click()
    pg.wait_for_function("() => !document.querySelector('#mirrorNote').textContent.includes('回放')", timeout=15000)

    # 发布页
    pp = br.new_page(viewport={'width':390,'height':844})
    perr = []
    pp.on('pageerror', lambda ex: perr.append(str(ex)))
    pp.goto(B+'/publish', wait_until='networkidle', timeout=20000)
    check('发布页移动端可渲染', pp.locator('h1').is_visible() and len(perr)==0,
          pp.title())
    check('发布页面向用户而非开发者',
          all(pp.locator('#'+x).count() for x in ('capabilities','start','trust'))
          and 'curl' not in pp.content() and 'pip install' not in pp.content()
          and 'API' not in pp.locator('body').inner_text()
          and pp.locator('a[href="manual.html"]').count() >= 1
          and pp.locator('a[href="connect.html"]').count() >= 1)
    check('发布页内联全站统一身份账号区',
          pp.locator('#acctHost').count() == 1
          and 'assets/identity.js' in pp.content()
          and '共用一个浏览器' in pp.locator('h1').inner_text())
    # 使用手册是子页，不放首页开头
    m = requests.get(B+'/manual',timeout=10)
    check('使用手册子页可访问且含 API 使用方法',
          m.status_code==200 and 'API 使用方法' in m.text and 'curl' in m.text,
          'status=%s len=%s'%(m.status_code,len(m.text)))
    check('使用手册含账号系统章节',
          'id="account"' in m.text and 'IB_REQUIRE_AUTH' in m.text
          and 'x-session' in m.text)
    br.close()

# ---------- 5. MCP 接入层（方便所有 AI 直接调用） ----------
def mcp_session(grant):
    p = subprocess.Popen([sys.executable, os.path.join(APP,'mcp_server.py')],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env=dict(os.environ, IB_ENDPOINT=B, IB_GRANT=grant), cwd=APP)
    def call(i, method, params=None):
        p.stdin.write(json.dumps({'jsonrpc':'2.0','id':i,'method':method,
                                  'params':params or {}})+'\n')
        p.stdin.flush()
        import select
        # 长驻 MCP 若没回包，readline 会永久阻塞，CI 只能等 15 分钟超时。
        if not select.select([p.stdout], [], [], 25)[0]:
            raise RuntimeError('MCP 25s 未回包: %s' % method)
        return json.loads(p.stdout.readline())
    def tool(i, name, args=None):
        r = call(i, 'tools/call', {'name':name,'arguments':args or {}})
        res = r.get('result', {})
        txt = (res.get('content') or [{}])[0].get('text', '')
        try: return res, json.loads(txt)
        except Exception: return res, txt
    return p, call, tool

mp, mc, mt = mcp_session(g2['token'])
ini = mc(1, 'initialize')
check('MCP initialize 握手', ini.get('result',{}).get('serverInfo',{}).get('name')=='gonglan-browser',
      str(ini)[:150])
tl = mc(2, 'tools/list')
names = [t['name'] for t in tl.get('result',{}).get('tools',[])]
check('MCP tools/list 暴露完整指令工具',
      all(x in names for x in ('ib_open','ib_snapshot','ib_line','ib_click','ib_type',
                               'ib_state','ib_archive','ib_timeline','ib_replay',
                               'ib_ops','ib_compare','ib_spaces','ib_whoami')), names)
_, snap = mt(3, 'ib_snapshot')
check('MCP ib_snapshot 给出可读快照与 ref 文案',
      isinstance(snap, dict) and snap.get('rev') and
      any(x.startswith('e') for x in snap.get('interactive', [])), str(snap)[:180])
before = requests.get(B+'/api/state',timeout=10).json()['rev']
res, out = mt(4, 'ib_line', {'line':'snapshot'})
after = requests.get(B+'/api/state',timeout=10).json()['rev']
check('MCP 指令在真实 Chrome 执行并产生新版本',
      res.get('isError') is False and isinstance(out,dict) and out.get('ok')
      and after >= before, 'rev %d -> %d'%(before,after))
_, tlv = mt(11, 'ib_timeline', {'limit':10})
check('MCP ib_timeline 给出版本目录',
      isinstance(tlv, dict) and tlv.get('ok') and len(tlv.get('versions',[]))>=3,
      str(tlv)[:160])
rv = tlv.get('versions',[{}])[-1].get('rev', 1) if isinstance(tlv, dict) else 1
_, rp = mt(12, 'ib_replay', {'rev':rv})
check('MCP ib_replay 取回历史完整 HTML',
      isinstance(rp, dict) and len(rp.get('html',''))>100, str(rp)[:120])
_, cpv = mt(14, 'ib_compare', {'a':1})
check('MCP ib_compare 比对两版并给出差异',
      isinstance(cpv, dict) and cpv.get('ok') and len(cpv.get('diff',{}).get('changes',[]))>=1,
      str(cpv)[:160])
_, spv = mt(15, 'ib_spaces', {})
check('MCP ib_spaces 列出可见空间',
      isinstance(spv, dict) and spv.get('ok') and len(spv.get('spaces',[]))>=1,
      str(spv)[:160])
_, opv = mt(13, 'ib_ops', {'limit':20})
check('MCP ib_ops 给出操作审计',
      isinstance(opv, dict) and opv.get('ok') and len(opv.get('ops',[]))>=3,
      str(opv)[:160])
_, who = mt(5, 'ib_whoami')
check('MCP 标明委托接入方式', isinstance(who,dict) and who.get('via')=='grant', str(who)[:150])
mp.stdin.close(); mp.terminate()
try: mp.wait(timeout=3)
except Exception: mp.kill()

# 只读授权经 MCP 也挡得住
gr = requests.post(B+'/api/grants', json={'action':'create','label':'MCP只读',
                     'spaces':['default'],'scope':'read','days':1}, timeout=15).json()['grant']
mp2, mc2, mt2 = mcp_session(gr['token'])
res, out = mt2(6, 'ib_snapshot')
check('只读授权经 MCP 可读快照', res.get('isError') is False)
res, out = mt2(7, 'ib_click', {'ref':'e1'})
check('MCP 操作越界给出可辨认错误',
      res.get('isError') is True and 'read-only' in str(out), str(out)[:140])
mp2.stdin.close(); mp2.terminate()
requests.post(B+'/api/grants', json={'action':'revoke','id':gr['id']}, timeout=10)
mp3, mc3, mt3 = mcp_session(gr['token'])
res, out = mt3(8, 'ib_snapshot')
check('撤销后 MCP 立即失效', res.get('isError') is True and 'revoked' in str(out), str(out)[:140])
mp3.stdin.close(); mp3.terminate()

# 坏参数健壮性：一条畸形调用不能杀死长驻 MCP 进程（否则 AI 从此断连）
mp4, mc4, mt4 = mcp_session(g2['token'])
mc4(1, 'initialize')
res_bad, out_bad = mt4(9, 'ib_state', {'since': 'not-a-number'})
check('MCP 非法数字参数不致命', isinstance(out_bad, (dict, str)), str(out_bad)[:120])
res_after = mc4(10, 'tools/list')
check('MCP 坏参数后进程仍存活可继续服务',
      len(res_after.get('result', {}).get('tools', [])) >= 8,
      str(res_after)[:120])
mp4.stdin.close(); mp4.terminate()

# ---- 操作审计：谁下发了什么指令，而不只是页面变成什么样 ----
opsv = requests.get(B+'/api/ops?limit=80',timeout=10).json()
check('GET /api/ops 返回操作审计',
      opsv.get('ok') and opsv.get('total',0) >= 5
      and all(('action' in o and 'via' in o and 'rev' in o) for o in opsv['ops']),
      'total=%s'%opsv.get('total'))
check('审计能区分人和 AI，且带授权标识',
      any(o['via']=='session' for o in opsv['ops'])
      and any(o['via']=='grant' and o.get('grant_id') for o in opsv['ops']),
      str([(o['via'],o['action'][:20]) for o in opsv['ops'][:6]]))
check('审计按时间倒序且记录结果',
      opsv['ops'][0]['ts'] >= opsv['ops'][-1]['ts']
      and all('ok' in o and 'elapsed' in o for o in opsv['ops']))
gl = requests.get(B+'/api/grants',timeout=10).json()['grants']
check('授权列表带最后使用时间',
      any(g.get('last_used_human') for g in gl), str(gl)[:160])
rg = requests.post(B+'/api/grants', json={'action':'create','label':'审计只读',
                     'spaces':['default'],'scope':'read','days':1}, timeout=15).json()['grant']
check('只读授权可查本空间审计',
      requests.get(B+'/api/ops',headers={'x-grant':rg['token']},timeout=10).json().get('ok') is True)
check('只读授权越界查别的空间被拒',
      requests.get(B+'/api/ops?space=space2',headers={'x-grant':rg['token']},timeout=10).status_code==403)
requests.post(B+'/api/grants', json={'action':'revoke','id':rg['id']}, timeout=10)

# 过期授权清理：先造一张过期的，再一键清掉，令牌随之失效
xgr = requests.post(B+'/api/grants', json={'action':'create','label':'过期待清理',
                     'spaces':['default'],'scope':'read','days':1}, timeout=15).json()['grant']
_gp = os.path.join(APP,'data','local','grants.json')
_rows = json.load(open(_gp,encoding='utf-8'))
for _r in _rows:
    if _r.get('id') == xgr['id']: _r['exp'] = time.time() - 1
json.dump(_rows, open(_gp,'w',encoding='utf-8'), ensure_ascii=False)
_cc = requests.post(B+'/api/grants', json={'action':'cleanup'}, timeout=10).json()
check('可一键清理已过期授权',
      _cc.get('ok') and _cc.get('removed')>=1, str(_cc)[:120])
check('清理后过期令牌确实失效',
      requests.get(B+'/api/state',headers={'x-grant':xgr['token']},timeout=10).status_code==401)

# 连接 AI 子页：静态生成配置，不上传任何输入
cn = requests.get(B+'/connect',timeout=10)
check('连接 AI 子页可访问', cn.status_code==200 and 'mcpServers' in cn.text
      and 'IB_GRANT' in cn.text and '连接 AI' in cn.text)
with sync_playwright() as pw:
    # CI 只 pip install playwright，没跑 playwright install：
    # 必须复用系统 Chrome，否则会去找不存在的 headless-shell 并崩掉整个验收。
    b = pw.chromium.launch(executable_path=CHROME, headless=True,
                           args=['--no-sandbox'])
    c = b.new_page()
    cerr = []
    c.on('pageerror', lambda ex: cerr.append(str(ex)))
    c.goto(B+'/connect', wait_until='domcontentloaded', timeout=20000)
    c.fill('#endpoint', 'https://demo.hf.space')
    c.fill('#grant', 'ibg_demo_token')
    c.click('#gen')
    cfg = c.locator('#out').inner_text()
    check('连接页生成的 MCP 配置可用且无 JS 异常',
          'https://demo.hf.space' in cfg and 'ibg_demo_token' in cfg
          and '"mcpServers"' in cfg and len(cerr)==0, cfg[:150]+' err='+str(cerr[:1]))
    b.close()

# ---------- 部署蓝图（境外无墙平台） ----------
dp = os.path.join(APP,'deploy')
dep_files = ['README.md','start.sh','render/render.yaml','render/Dockerfile',
             'hf-space/Dockerfile','hf-space/README.md']
check('无墙平台部署蓝图齐全',
      all(os.path.isfile(os.path.join(dp,f)) for f in dep_files), dep_files)
_rb = open(os.path.join(dp,'render','render.yaml'),encoding='utf-8').read()
_hf = open(os.path.join(dp,'hf-space','Dockerfile'),encoding='utf-8').read()
check('部署配置监听 0.0.0.0 且带身份闸门与 Chrome',
      'IB_REQUIRE_AUTH' in _rb and 'IB_PORT' in _rb and 'chromium' in _hf
      and '0.0.0.0' in _hf and '7860' in _hf)
check('通用启动脚本按环境变量注入端口',
      'IB_PORT' in open(os.path.join(dp,'start.sh'),encoding='utf-8').read()
      and 'exec python3 server.py' in open(os.path.join(dp,'start.sh'),encoding='utf-8').read())

# ---------- 6. CLI 版 ----------
p = subprocess.run([sys.executable, os.path.join(APP,'instruct_browser.py'),
                    '--port', str(CHROME_PORT), '--batch',
                    'goto http://127.0.0.1:%d/;wait 600;snapshot' % TARGET_PORT],
                   capture_output=True, text=True, timeout=90)
check('CLI 版纯指令可用', 'NAVIGATED' in p.stdout and 'ref=e1' in p.stdout,
      (p.stdout+p.stderr)[-160:].replace('\n',' | '))

# ---------- 汇总 ----------
ok = sum(1 for _,c,_ in RESULTS if c)
print('\n================ %d/%d PASS ================' % (ok, len(RESULTS)))
for n,c,d in RESULTS:
    if not c: print('  FAILED:', n, '|', d)

# 写回 CI 作业摘要：下次对话直接读这份日志即可，不必现场等跑完
summary = os.environ.get('GITHUB_STEP_SUMMARY')
if summary:
    with open(summary, 'a', encoding='utf-8') as fh:
        fh.write('\n### 端到端验收：%d/%d PASS\n\n' % (ok, len(RESULTS)))
        fh.write('| 断言 | 结果 |\n| --- | --- |\n')
        for n, c, d in RESULTS:
            fh.write('| %s | %s |\n' % (n.replace('|', '/'), 'PASS' if c else 'FAIL ' + d.replace('|', '/')))
        fh.write('\n结论：%s\n' % ('全部通过，可作为部署前置条件' if ok == len(RESULTS) else '存在失败项，禁止部署'))
        fh.write('\ncommit: %s\n' % (os.environ.get('GITHUB_SHA', 'local')))
tsrv.shutdown()
srv.terminate()
try: srv.wait(timeout=3)
except Exception: srv.kill()
sys.exit(0 if ok == len(RESULTS) else 1)
