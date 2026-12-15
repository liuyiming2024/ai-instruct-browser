/* 纯指令网页浏览器中转站 — 前端
 * 不做截图视频流：本地保存一份「页面全部内容」的结构化存档，
 * 服务端只推 diff，前端把 diff 应用到本地存档并就地刷新。
 */
const $ = s => document.querySelector(s);
const qs = new URLSearchParams(location.search);
const SESSION = qs.get('session') || 'default';
const API = p => p + (p.includes('?') ? '&' : '?') + 'session=' + encodeURIComponent(SESSION);

/* 与主站 assets/identity.js 共用同一份令牌（同源 localStorage）。
   账号由服务端从令牌问出来，前端传的 session 只是「我自己的第几个空间」。 */
const TOKEN = localStorage.getItem('wxlg_sb_token') || sessionStorage.getItem('wxlg_sb_token') || '';
const H = TOKEN ? {'x-session': TOKEN} : {};
const req = (p, opts = {}) => {
  opts.headers = Object.assign({}, H, opts.headers || {});
  return fetch(p, opts).then(r => {
    if (r.status === 401) {
      status('请先登录全站统一账号', true);
      const d = {ok:false, error:'login required', login:'https://liuyiming2024.github.io/login.html'};
      return r.json().catch(() => d).then(x => { throw new Error('NEED_LOGIN:' + (x.login || d.login)); });
    }
    return r;
  });
};

let rev = 0;
let nodes = new Map();       // key -> node
let order = [];              // 渲染顺序（DFS）
let meta = {};               // url / title / text 等顶层字段
let es = null;
let currentView = 'mirror';
let pendingType = null;
let replayRev = null;        // null = 实时模式；数字 = 只读回放该版本

function status(txt, bad) {
  $('#status').textContent = txt;
  $('#status').style.color = bad ? '#ff8f8f' : '';
}

/* ---------------- 渲染本地存档 ---------------- */
function renderTree() {
  const box = $('#tree');
  box.innerHTML = '';
  const frag = document.createDocumentFragment();
  for (const k of order) {
    const n = nodes.get(k);
    if (!n) continue;
    const row = document.createElement('div');
    row.className = 'node' + (n.ref ? ' interactive' : '');
    row.style.paddingLeft = (6 + Math.min(n.depth || 0, 12) * 14) + 'px';
    const tag = document.createElement('span');
    tag.className = 'tag';
    tag.textContent = n.tag;
    const role = document.createElement('span');
    role.className = 'role';
    role.textContent = n.role || '';
    row.append(tag, role);
    if (n.ref) {
      const b = document.createElement('b');
      b.className = 'ref';
      b.textContent = n.ref;
      row.appendChild(b);
      row.dataset.ref = n.ref;
      row.title = '点击可下发指令';
    }
    const label = n.name || n.text || (n.value !== undefined ? n.value : '');
    if (label) {
      const t = document.createElement('span');
      t.className = 'label';
      t.textContent = '「' + label.slice(0, 110) + '」';
      row.appendChild(t);
    }
    if (n.value !== undefined && n.value !== '') {
      const v = document.createElement('span');
      v.className = 'val';
      v.textContent = ' = ' + String(n.value).slice(0, 60);
      row.appendChild(v);
    }
    frag.appendChild(row);
  }
  box.appendChild(frag);
  $('#nodeInfo').textContent = nodes.size + ' 节点 / ' +
    [...nodes.values()].filter(x => x.ref).length + ' 可交互';
}

function renderMeta() {
  $('#textview').textContent = (meta.text || '').slice(0, 1200) || '（页面无文本）';
  $('#dl').href = API('/api/archive?rev=' + rev);
  status('rev ' + rev + ' · ' + (meta.title || meta.url || '—'));
}

function loadFull() {
  return req(API('/api/state?full=1')).then(r => r.json()).then(d => {
    if (!d.ok) throw new Error(d.error || 'state 失败');
    rev = d.rev;
    const st = d.state;
    nodes = new Map();
    order = [];
    for (const n of (st.nodes || [])) { nodes.set(n.key, n); order.push(n.key); }
    meta = st;
    renderTree(); renderMeta(); renderMirror();
  });
}

/* ---------------- 本地模拟：把整站存档还原成可点的页面 ----------------
 * 存档里的完整 outerHTML 直接塞进 srcdoc；sandbox 不给 allow-scripts，
 * 所以快照里的 JS 不会重跑，它只是一个「保存到本地」的静态页面。
 * 所有点击/输入被父页面捕获，转成纯指令回传服务器，在真实 Chrome 里执行；
 * 执行产生新 rev 后重新拉取存档重建模拟 —— 这就是「回退回去由服务器操作」。
 */
function renderMirror() {
  if (currentView !== 'mirror') return;
  const want = replayRev === null ? rev : replayRev;
  req(API('/api/archive?rev=' + want)).then(r => r.json()).then(a => {
    if (!a || a.rev !== want || !a.html) return;
    const base = (a.url || '').replace(/"/g, '&quot;');
    const guard = `<base href="${base}"><style>
      html,body{background:#fff;color:#111}
      img{max-width:100%}
      [data-ib-ref]{outline:1px dashed rgba(0,140,255,.28);cursor:pointer}
      [data-ib-ref]:hover{outline:2px solid #008cff;background:rgba(0,140,255,.06)}
      input,textarea,select{outline:1px solid #7aa7d9}
    </style>`;
    let html = a.html || '';
    if (/<head[^>]*>/i.test(html)) html = html.replace(/<head([^>]*)>/i, '<head$1>' + guard);
    else html = guard + html;
    const f = $('#mirror');
    f.srcdoc = html;
    $('#liveBtn').hidden = replayRev === null;
    $('#mirrorNote').textContent = (replayRev === null
      ? '本地快照 rev ' + want + ' · ' + (a.url || '') + ' · 操作回传服务器执行'
      : '回放 rev ' + want + ' · 只读存档，操作不回传；点「回到最新」继续') ;
    if (replayRev !== null) $('#dl').href = API('/api/archive?rev=' + want);
  }).catch(() => {});
}

function bindMirror(doc) {
  if (!doc || doc.__ibBound) return;
  doc.__ibBound = true;
  doc.addEventListener('click', e => {
    if (replayRev !== null) return;   // 回放是只读存档，不做任何回传
    const el = e.target.closest && e.target.closest('[data-ib-ref]');
    if (!el) return;
    e.preventDefault();
    e.stopPropagation();
    const ref = el.getAttribute('data-ib-ref');
    if (el.tagName === 'A' && el.getAttribute('href')) {
      let href = el.getAttribute('href');
      try { href = new URL(href, doc.baseURI).href; } catch (_) {}
      send('goto ' + href);
    } else {
      send('click ' + ref);
    }
  }, true);
  const onInput = e => {
    if (replayRev !== null) return;
    const el = e.target;
    if (!el || !el.getAttribute) return;
    const ref = el.getAttribute('data-ib-ref');
    if (!ref) return;
    const val = el.value !== undefined ? el.value : el.innerText;
    clearTimeout(pendingType);
    pendingType = setTimeout(() => send('type ' + ref + ' ' + val), 450);
  };
  doc.addEventListener('input', onInput, true);
  doc.addEventListener('change', onInput, true);
  doc.addEventListener('submit', e => {
    e.preventDefault();
    status('表单提交已拦截，请用 press eN Enter 指令');
  }, true);
}

$('#mirror').addEventListener('load', () => {
  try { bindMirror($('#mirror').contentDocument); } catch (_) {}
});

/* ---------------- 版本时间线 / 回放 ----------------
 * 存档本来就是一版一份完整页面，这里只是给它一个可查询的目录。
 * 回放 = 把某个历史 rev 的 HTML 塞进同一个 iframe，只读、不回传指令。 */
function renderTimeline() {
  const box = $('#replay');
  return req(API('/api/timeline?limit=80')).then(r => r.json()).then(d => {
    box.innerHTML = '';
    const head = document.createElement('div');
    head.className = 'rhead';
    head.textContent = '共 ' + (d.total || 0) + ' 版存档 · 当前最新 rev ' +
      (d.rev || 0) + ' · 点任一版本查看当时的完整页面';
    box.appendChild(head);
    for (const v of (d.versions || [])) {
      const row = document.createElement('div');
      row.className = 'rv' + (v.rev === (replayRev === null ? rev : replayRev) ? ' cur' : '');
      const n = document.createElement('span');
      n.className = 'rn'; n.textContent = 'rev ' + v.rev;
      const t = document.createElement('span');
      t.className = 'rt';
      const b = document.createElement('b');
      b.textContent = v.title || v.url || '（无标题）';
      const sm = document.createElement('small');
      sm.textContent = (v.ts_human || '') + ' · ' + (v.url || '');
      t.append(b, sm);
      const s = document.createElement('span');
      s.className = 'rs';
      s.textContent = (v.nodes || 0) + ' 节点 · ' + (v.summary || '首次采集');
      const cmp = document.createElement('button');
      cmp.textContent = '对比最新';
      cmp.onclick = e => {
        e.stopPropagation();
        req(API('/api/compare?a=' + v.rev)).then(r => r.json()).then(c => {
          let out = box.querySelector('.cmpbox');
          if (!out) {
            out = document.createElement('div');
            out.className = 'cmpbox';
            box.insertBefore(out, head.nextSibling);
          }
          out.innerHTML = '';
          const h = document.createElement('div');
          h.className = 'ch';
          h.textContent = 'rev ' + (c.a || v.rev) + ' → rev ' + (c.b || '最新') +
            ' · ' + (c.summary || '无变动');
          out.appendChild(h);
          for (const ch of (c.diff && c.diff.changes || []).slice(0, 40)) {
            const cr = document.createElement('div');
            cr.className = 'crow ' + ch.op;
            cr.textContent = ch.op.toUpperCase().padEnd(6) + ' ' +
              (ch.ref ? '[' + ch.ref + '] ' : '') +
              (ch.field ? (ch.field + ': ' + JSON.stringify(ch.from ?? ch.from_len ?? '') +
                           ' → ' + JSON.stringify(ch.to ?? ch.to_len ?? ch.preview ?? ''))
                        : ((ch.key || '').split('/').slice(-2).join('/') + ' ' +
                           (ch.tag || '') + ' ' + (ch.name || ch.text || '')));
            out.appendChild(cr);
          }
          if (!(c.diff && c.diff.changes || []).length) {
            const none = document.createElement('div');
            none.className = 'rhead'; none.textContent = '两版内容一致';
            out.appendChild(none);
          }
        }).catch(() => {});
      };
      row.append(n, t, s, cmp);
      row.onclick = () => {
        replayRev = v.rev;
        currentView = 'mirror';
        document.querySelectorAll('.tab[data-view]').forEach(x =>
          x.classList.toggle('active', x.dataset.view === 'mirror'));
        $('#mirrorWrap').hidden = false; $('#mirrorNote').hidden = false;
        $('#tree').hidden = true; $('#replay').hidden = true;
        renderMirror();
      };
      box.appendChild(row);
    }
  }).catch(() => {});
}

$('#liveBtn').onclick = () => {
  replayRev = null;
  $('#liveBtn').hidden = true;
  loadFull().then(renderMirror);
};

/* ---------------- 只应用变动 ---------------- */
function applyDiff(d) {
  if (!d || d.rev <= rev) return false;
  if (replayRev !== null) {
    // 回放时页面继续在服务器侧变动，但用户看的是历史存档，别把回放冲掉
    rev = d.rev;
    renderMeta();
    if (currentView === 'replay') renderTimeline();
    return true;
  }
  if (d.op === 'full') { loadFull(); return true; }
  for (const c of d.changes) {
    if (c.op === 'add') {
      const parent = c.key.slice(0, c.key.lastIndexOf('/'));
      const n = {key:c.key, tag:c.tag, role:c.role, name:c.name || '',
                 text:c.text || '', ref:c.ref, parent:parent,
                 depth:Math.max(1, c.key.split('/').length - 1)};
      nodes.set(c.key, n);
      // 插到同父最后一个兄弟之后，保持 DFS 顺序
      let at = -1;
      for (let i = order.length - 1; i >= 0; i--) {
        const cur = nodes.get(order[i]);
        if (cur && (cur.key === parent || cur.parent === parent)) { at = i + 1; break; }
      }
      if (at >= 0) order.splice(at, 0, c.key); else order.push(c.key);
    } else if (c.op === 'remove') {
      nodes.delete(c.key);
      const i = order.indexOf(c.key);
      if (i >= 0) order.splice(i, 1);
    } else if (c.op === 'change') {
      if (!c.key) {
        if (c.field === 'text')
          meta.text = (c.preview || '') + '\n…（增量预览；完整文本见 /api/archive）';
        else meta[c.field] = c.to;
      } else {
        const n = nodes.get(c.key);
        if (n) {
          n[c.field] = c.to;
          if (c.field === 'ref') n.ref = c.to;
        } else {
          nodes.set(c.key, {key:c.key, [c.field]:c.to, depth:1});
          order.push(c.key);
        }
      }
    }
  }
  rev = d.rev;
  renderTree(); renderMeta(); renderMirror();
  return true;
}

function pushDiff(d) {
  if (!applyDiff(d)) return;
  const box = $('#diffs');
  const item = document.createElement('div');
  item.className = 'diff';
  item.innerHTML = '<div class="dh">rev ' + d.rev + ' ← ' + (d.base ?? '—') +
                   ' · ' + d.summary + '</div>';
  for (const c of (d.changes || []).slice(0, 40)) {
    const row = document.createElement('div');
    row.className = 'dc ' + c.op;
    let s = c.op.toUpperCase().padEnd(6) + ' ';
    if (c.ref) s += '[' + c.ref + '] ';
    if (c.key) s += c.key.split('/').slice(-2).join('/') + ' ';
    if (c.field) s += c.field + ': ' + JSON.stringify(c.from ?? c.from_len ?? '') +
                      ' → ' + JSON.stringify(c.to ?? c.to_len ?? c.preview ?? '');
    else s += (c.tag || '') + ' ' + (c.name || c.text || '');
    row.textContent = s.slice(0, 260);
    item.appendChild(row);
  }
  box.prepend(item);
  while (box.children.length > 60) box.lastChild.remove();
  $('#diffInfo').textContent = d.summary;
}

/* ---------------- SSE 变更同步 ----------------
 * EventSource 不能带自定义头，账号令牌送不出去；改用 fetch 读流，
 * 浏览器自动解 chunked，剩下就是标准 SSE 的 data: 分块。 */
async function connectStream() {
  if (es) es.abort();
  const ctl = new AbortController();
  es = ctl;
  try {
    const r = await req(API('/api/stream?since=' + rev), {signal: ctl.signal});
    status('rev ' + rev + ' · 已连接');
    const reader = r.body.getReader(), dec = new TextDecoder();
    let buf = '';
    while (true) {
      const {done, value} = await reader.read();
      if (done) break;
      buf += dec.decode(value, {stream: true});
      let i;
      while ((i = buf.indexOf('\n\n')) >= 0) {
        const block = buf.slice(0, i);
        buf = buf.slice(i + 2);
        const line = block.split('\n').find(x => x.startsWith('data: '));
        if (line) { try { pushDiff(JSON.parse(line.slice(6))); } catch (_) {} }
      }
    }
  } catch (e) {
    if (e.name !== 'AbortError') status('同步断开，重试中…', true);
  }
  if (es === ctl) setTimeout(connectStream, 1500);
}

/* ---------------- 指令 ---------------- */
function send(line) {
  if (!line.trim()) return;
  return req(API('/api/command'), {
    method:'POST', headers:{'Content-Type':'application/json'},
    body: JSON.stringify({session:SESSION, line})
  }).then(r => r.json()).then(d => {
    $('#cmdout').textContent = d.ok
      ? '> ' + line + '\n' + d.out + '\nrev ' + d.rev + ' · ' + (d.diff?.summary || '')
      : 'ERROR ' + d.error;
    if (d.ok) {
      if (d.diff) pushDiff(d.diff);
      if (d.state) {
        meta.url = d.state.url; meta.title = d.state.title;
        meta.text = d.state.text;
        renderMeta();
      }
      renderMirror();
      loadOps();
    }
  }).catch(e => { $('#cmdout').textContent = 'ERROR ' + e; });
}

/* ---------------- 事件 ---------------- */
$('#openBtn').onclick = () => send('goto ' + $('#url').value.trim());
$('#url').onkeydown = e => { if (e.key === 'Enter') $('#openBtn').click(); };
$('#sendBtn').onclick = () => { send($('#cmd').value); $('#cmd').value = ''; };
$('#cmd').onkeydown = e => { if (e.key === 'Enter') $('#sendBtn').click(); };
document.querySelectorAll('[data-cmd]').forEach(b => {
  b.onclick = () => send(b.dataset.cmd);
});
document.querySelectorAll('.tab[data-view]').forEach(b => {
  b.onclick = () => {
    currentView = b.dataset.view;
    document.querySelectorAll('.tab[data-view]').forEach(x => x.classList.toggle('active', x === b));
    $('#mirrorWrap').hidden = currentView !== 'mirror';
    $('#mirrorNote').hidden = currentView !== 'mirror';
    $('#tree').hidden = currentView !== 'tree';
    $('#replay').hidden = currentView !== 'replay';
    $('#liveBtn').hidden = replayRev === null;
    if (currentView === 'mirror') renderMirror();
    else if (currentView === 'tree') renderTree();
    else renderTimeline();
  };
});

let activeRef = null;
$('#tree').onclick = e => {
  const row = e.target.closest('.node.interactive');
  if (!row) return;
  activeRef = row.dataset.ref;
  const n = [...nodes.values()].find(x => x.ref === activeRef);
  $('#actlabel').textContent = activeRef + ' · ' + (n?.tag || '') + ' · ' + (n?.name || n?.text || '').slice(0, 40);
  $('#actbar').hidden = false;
};
$('#actClick').onclick = () => { send('click ' + activeRef); $('#actbar').hidden = true; };
$('#actType').onclick = () => {
  send('type ' + activeRef + ' ' + $('#actInput').value);
  $('#actInput').value = ''; $('#actbar').hidden = true;
};
$('#actInput').onkeydown = e => { if (e.key === 'Enter') $('#actType').click(); };
$('#actClose').onclick = () => { $('#actbar').hidden = true; };

/* ---------------- 账号与「我的空间」 ----------------
 * 服务端按账号把浏览器、Cookie、存档全部分开；这里只让用户在
 * 自己名下的多个空间之间切换，看不到也切不到别人的。 */
function initAccount() {
  req('/api/whoami').then(r => r.json()).then(d => {
    if (!d.ok) return;
    $('#acct').textContent = d.nick || d.account || '未登录';
    $('#acct').title = '当前账号：' + (d.nick || d.account) +
      (d.auth_required ? '' : '（本机模式）');
    return req('/api/health').then(r => r.json()).then(h => {
      const sel = $('#space');
      sel.innerHTML = '';
      const names = Array.from(new Set((h.sessions || []).concat([SESSION])));
      names.forEach(n => {
        const o = document.createElement('option');
        o.value = n; o.textContent = n;
        if (n === SESSION) o.selected = true;
        sel.appendChild(o);
      });
      const add = document.createElement('option');
      add.value = '__new__'; add.textContent = '＋ 新建空间';
      sel.appendChild(add);
    });
  }).catch(() => { $('#acct').textContent = '未登录'; });
  $('#space').onchange = e => {
    let v = e.target.value;
    if (v === '__new__') {
      v = (prompt('新空间名称（字母、数字、-、_）', 'space2') || '').replace(/[^A-Za-z0-9_-]/g, '').slice(0, 40);
      if (!v) return;
    }
    location.search = '?session=' + encodeURIComponent(v);
  };
}

/* ---------------- 最近操作（人和 AI 的每一步） ---------------- */
function loadOps() {
  return req(API('/api/ops?limit=40')).then(r => r.json()).then(d => {
    const box = $('#opslist');
    const rows = (d.ops || []).slice(0, 40);
    box.innerHTML = '';
    $('#opsInfo').textContent = (d.total || 0) + ' 条记录';
    if (!rows.length) { box.textContent = '尚无操作记录。'; return; }
    rows.forEach(o => {
      const row = document.createElement('div');
      row.className = 'orow' + (o.ok ? '' : ' bad');
      const t = document.createElement('span');
      t.className = 'ot'; t.textContent = (o.ts_human || '').slice(11) || '—';
      const v = document.createElement('span');
      v.className = 'ov';
      v.textContent = o.via === 'grant' ? ('AI · ' + (o.grant_label || o.grant_id || '接入'))
                                        : '你';
      const a = document.createElement('span');
      a.className = 'oa';
      a.textContent = (o.action || '') + (o.rev ? ('  → rev ' + o.rev) : '') +
        (o.ok ? '' : ('  ' + (o.out || '失败')));
      a.title = (o.out || '') + ' · ' + (o.ts_human || '') +
        (o.rev ? ' · 点击回看 rev ' + o.rev : '');
      if (o.rev) {
        row.style.cursor = 'pointer';
        row.onclick = () => {
          replayRev = o.rev;
          currentView = 'mirror';
          document.querySelectorAll('.tab[data-view]').forEach(x =>
            x.classList.toggle('active', x.dataset.view === 'mirror'));
          $('#mirrorWrap').hidden = false; $('#mirrorNote').hidden = false;
          $('#tree').hidden = true; $('#replay').hidden = true;
          renderMirror();
        };
      }
      row.append(t, v, a);
      box.appendChild(row);
    });
  }).catch(() => {});
}

/* ---------------- 我的空间：切换与清理 ---------------- */
function loadSpaces() {
  return req('/api/spaces').then(r => r.json()).then(d => {
    const box = $('#spacelist');
    const rows = d.spaces || [];
    box.innerHTML = '';
    $('#spaceInfo').textContent = rows.length + ' 个空间 · 仅本账号';
    if (!rows.length) { box.textContent = '尚无空间。'; return; }
    rows.forEach(s => {
      const row = document.createElement('div');
      row.className = 'srow' + (s.name === SESSION ? ' cur' : '');
      const n = document.createElement('span');
      n.className = 'sn'; n.textContent = s.name;
      const m = document.createElement('span');
      m.className = 'sm';
      m.textContent = 'rev ' + (s.rev || 0) + ' · ' + (s.versions || 0) + ' 版 · ' +
        (s.bytes > 1024 ? Math.round(s.bytes / 1024) + ' KB' : (s.bytes || 0) + ' B') +
        (s.live ? ' · 运行中' : '');
      const go = document.createElement('button');
      go.textContent = '切换';
      go.onclick = () => { location.search = '?session=' + encodeURIComponent(s.name); };
      row.append(n, m, go);
      if (s.name !== 'default') {
        const del = document.createElement('button');
        del.textContent = '删除';
        del.onclick = () => {
          if (!confirm('删除空间「' + s.name + '」及其全部存档？此操作不可恢复。')) return;
          req('/api/spaces', {
            method:'POST', headers:{'Content-Type':'application/json'},
            body: JSON.stringify({action:'remove', name:s.name})
          }).then(r => r.json()).then(x => {
            if (!x.ok) { status(x.error || '删除失败', true); return; }
            if (s.name === SESSION) { location.search = '?session=default'; return; }
            loadSpaces(); loadOps();
          });
        };
        row.append(del);
      }
      box.appendChild(row);
    });
  }).catch(() => {});
}

/* ---------------- AI 接入授权 ----------------
 * 签发的是委托令牌，不是主站账号会话：可限空间、限只读、限期限、随时撤销。 */
function loadGrants() {
  return req('/api/grants').then(r => r.json()).then(d => {
    const box = $('#grantList');
    const rows = (d.grants || []).slice().reverse();
    box.innerHTML = '';
    if (!rows.length) { box.textContent = '尚未授权任何 AI 接入。'; return; }
    rows.forEach(g => {
      const row = document.createElement('div');
      row.className = 'grow' + (g.active ? '' : ' off');
      const l = document.createElement('span');
      l.className = 'gl'; l.textContent = g.label || g.id;
      const m = document.createElement('span');
      m.className = 'gm';
      const soon = g.active && g.exp * 1000 - Date.now() < 3 * 86400 * 1000;
      if (soon) row.classList.add('soon');
      m.textContent = (g.scope === 'read' ? '只读' : '可操作') + ' · ' +
        ((g.spaces || []).join(',') || '*') + ' · ' +
        (g.last_used_human ? ('用过 ' + g.last_used_human.slice(5, 16))
                           : '未用过') +
        (g.paused ? ' · 已暂停' : (g.active ? (soon ? ' · 即将到期' : '') : ' · 已过期'));
      const pause = document.createElement('button');
      pause.textContent = g.paused ? '恢复' : '暂停';
      pause.onclick = () => req('/api/grants', {
        method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({action: g.paused ? 'resume' : 'pause', id:g.id})
      }).then(r => r.json()).then(loadGrants);
      const btn = document.createElement('button');
      btn.textContent = '撤销';
      btn.onclick = () => req('/api/grants', {
        method:'POST', headers:{'Content-Type':'application/json'},
        body: JSON.stringify({action:'revoke', id:g.id})
      }).then(r => r.json()).then(loadGrants);
      row.append(l, m, pause, btn);
      box.appendChild(row);
    });
    const soonN = rows.filter(x => x.active &&
      x.exp * 1000 - Date.now() < 3 * 86400 * 1000).length;
    $('#grantInfo').textContent = rows.filter(x => x.active).length + ' 个有效授权' +
      (soonN ? ' · ' + soonN + ' 个即将到期' : '');
  }).catch(() => {});
}

function initGrants() {
  const sp = $('#gSpace');
  sp.innerHTML = '';
  const cur = document.createElement('option');
  cur.value = SESSION; cur.textContent = '仅「' + SESSION + '」';
  sp.appendChild(cur);
  const all = document.createElement('option');
  all.value = '*'; all.textContent = '全部空间';
  sp.appendChild(all);

  $('#gNew').onclick = () => {
    req('/api/grants', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({
        action:'create', label:$('#gLabel').value.trim(),
        spaces:[$('#gSpace').value], scope:$('#gScope').value,
        days:Number($('#gDays').value)
      })
    }).then(r => r.json()).then(d => {
      if (!d.ok) { $('#grantOut').hidden = false; $('#grantOut').textContent = 'ERROR ' + d.error; return; }
      const tok = d.grant.token;
      const out = $('#grantOut');
      out.hidden = false;
      out.textContent = '接入令牌（只显示这一次，请复制给 AI）：\n' + tok +
        '\n\nAI 调用时在请求头带：x-grant: ' + tok +
        '\n范围：' + (d.grant.scope === 'read' ? '只读' : '可操作') +
        ' · 空间 ' + d.grant.spaces.join(',') +
        ' · 有效期至 ' + new Date(d.grant.exp * 1000).toLocaleString();
      const cp = document.createElement('button');
      cp.textContent = '复制令牌';
      cp.onclick = () => { navigator.clipboard.writeText(tok); cp.textContent = '已复制'; };
      out.appendChild(document.createElement('br'));
      out.appendChild(cp);
      $('#gLabel').value = '';
      loadGrants();
    });
  };
  loadGrants();
}

initAccount();
initGrants();
loadSpaces();
loadOps();
loadFull().then(connectStream).catch(e => {
  const m = String(e && e.message || e);
  if (m.startsWith('NEED_LOGIN:')) {
    $('#cmdout').textContent = '需要登录全站统一账号：' + m.slice(11);
  } else {
    status('初始化失败: ' + e, true);
  }
});
