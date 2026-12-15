# 纯指令网页浏览器中转站

一个网页，同时是「网上浏览器」和「给 AI 用的浏览器 API」。

它启动一个**真实 Chrome** 打开任意网页，把页面**所有内容**（渲染后的 DOM 树、文本、表单值、链接、图片、标题、URL、滚动位置、完整 HTML）采集成带版本号 `rev` 的全量存档落盘；不靠持续截图当视频流，而是**只把相邻两版的变动（diff）同步出去**。用户和 AI 都通过同一套纯指令 API 下发操作，指令在真实 Chrome 里执行，执行完立刻返回本次变动。

---

## 它解决了什么

以前那种「只能读初始 HTML」的方式看不到 JS 渲染后的内容，点不了按钮、填不了表单、没有登录态。这里：

- 真实 Chrome 渲染 → 看得见 SPA / 延迟加载的内容
- 无头或有头均可，可用独立 Profile 持久化 Cookie / 登录态
- 页面状态以**结构化文本**表达（每个可交互元素带 `ref=eN`），AI 无需截图猜坐标
- 用户侧网页看到的是「页面内容存档 + 变更流」，可直接点元素或输指令操作
- 截图是**按需**的一个指令，不是主链路

---

## 架构

```
用户网页(本地模拟) / AI ──指令──▶ HTTP API ──▶ CDP ──▶ 真实 Chrome ──▶ 目标网页
     ▲                                                        │
     └──── 整站全量存档(rev) + 增量 diff(SSE/轮询) ◀────────────┘
```

1. `capture()`：注入 JS 采集**渲染后的整页内容**，产出 `state`，写 `data/<会话>/rev-XXXXXX.json`（含完整 `outerHTML`）
2. `diff_states()`：按稳定 key 对齐节点，输出 add / remove / change
3. `/api/stream`：SSE 把 diff 推给网页；`/api/state?since=N`：AI 轮询取增量
4. `/api/command`：指令在 Chrome 执行 → 采集新 rev → 响应里直接带本次 diff

稳定 key 不含易变文本，因此插入一行列表不会让后续节点集体报「变动」。

### 本地模拟层（不做截图视频流）

用户侧网页的「本地模拟」标签把某一版存档的完整 HTML 塞进 `srcdoc` iframe：

- **整站保存，不是逐帧截图**：一份 JSON 就是一版页面全部内容，比视频流小得多，可回放、可离线查询
- **sandbox 不给 `allow-scripts`**：快照里的 JS 不会重跑，它只是「保存到本地」的静态页面，不会二次发请求、不会误触发原站脚本
- 采集时给可交互元素打了 `data-ib-ref`，所以本地模拟页天然知道每个元素对应哪个指令编号
- **用户点击/输入 → 父页面捕获 → 转成 `click eN` / `type eN …` 回传服务器 → 真实 Chrome 执行 → 产生新 rev → 重建本地模拟**
- 切到「结构树」标签可看同一份存档的节点表与全部变动记录

这就是「在这边操作，回退回去由服务器跑」：本地只负责呈现与收集意图，所有真实操作都在服务端那台 Chrome 上发生。

### 对 AI 的意义

任何 AI 只要会发 HTTP、会读文本就能用：`snapshot` 拿 `refs` → 发一行指令 → 读返回的 `diff`。不需要视觉模型、不需要截图、不需要浏览器插件。

---

## 账号系统（接入全站统一身份）

**不自建账号体系**：账号、注册审核、失败冻结、权限与退出，全部复用个人主页那套统一身份服务 `assets/identity.js`（`SiteIdentity`）。共览发布页在 `liuyiming2024.github.io/ai-instruct-browser/`，与主站同源，localStorage 里的 `x-session` 令牌自动共享；发布页顶栏由 `SiteIdentity.mount()` 渲染账号区，未登录跳全站唯一的 `login.html` 并回跳本页。

服务端可选开启闸门，不落用户表、不复制身份逻辑：

```bash
IB_REQUIRE_AUTH=1 python3 server.py
# 可选覆盖，默认与 identity.js 一致
IB_IDENTITY_URL=https://...supabase.co  IB_IDENTITY_KEY=sb_publishable_...
```

开启后 `/api/*`（除 `/api/health`）都要求 `x-session` 头，服务端拿它问一次 `whoami` RPC，通过才放行（缓存 60s）；未登录返回 401 并给出 `login` 地址。AI/脚本调用时把主站登录得到的令牌放在 `x-session`，不要放进 `Authorization`（那是网关 key）。`GET /api/whoami` 可查接入状态。

## 空间管理

一个账号下可以有多个空间，每个空间是独立的会话与整套存档（`data/<uid>/<name>/`）。

- `GET /api/spaces`：列本账号的空间，带最新版号、存档版本数、占用字节、是否正在运行。委托授权只返回自己授权范围内的空间（`*` 为全部）。
- `POST /api/spaces {"action":"remove","name":"..."}`：清掉内存会话与磁盘存档，写一条审计；只有人或 `act` 授权可做，`read` 授权 403，`default` 不可删，越界空间 403（不会碰到别人的账号）。
- 工作台侧栏「我的空间」可切换、删除；MCP 工具 `ib_spaces` 让 AI 先看清有哪些空间再操作，不用猜名字。

## 操作审计（谁做了什么）

`data/<uid>/ops.jsonl` 记录**指令级**行为，与 `timeline.jsonl`（页面变成什么样）互补，合起来才是「每一步都有记录」：

| 字段 | 含义 |
| --- | --- |
| `via` / `grant_id` / `grant_label` | `session`（人）/ `grant`（AI，哪张授权） |
| `action` / `ok` / `out` | 下发的指令、成功与否、返回摘要 |
| `rev` / `elapsed` | 产生了哪一版存档、耗时 |

`/api/open`、`/api/command`、`/api/line` 成功与失败都记；`GET /api/ops?limit=60&space=X` 按倒序返回，属只读接口。委托令牌只能查自己被授权空间内的记录（`?space=` 越界 403）。每次 grant 调用成功会更新 `grants.json` 的 `last_used`，授权列表直接显示「用过 / 未用过」。工作台侧栏「最近操作」区分「你」和「AI · 授权名」，**点任意一条可直接回看它产生的那一版页面**——「谁做的」和「页面变成什么样」在这里接上了；MCP 工具 `ib_ops` 让 AI 自查做过什么。

## 版本时间线与回放

存档本来就一版一份完整页面，给它加一层可查询的目录：

- `capture()` 追加一行轻量索引到 `data/<uid>/<name>/timeline.jsonl`（版本、时间、标题、节点数、变动摘要），不反复读大存档；旧目录没有索引时 `/api/timeline` 会从 `rev-*.json` 懒迁移。
- `GET /api/timeline?limit=80` 按倒序返回版本目录，属只读接口，受 `x-grant` 的空间与 `read` 范围约束。
- 工作台「版本回放」tab 列出版本，点任一版把该版 HTML 塞进同一个禁脚本 iframe：**只读回放，点击/输入都不回传**；服务器侧继续变动也不会把回放冲掉，点「回到最新」恢复实时模式。
- 列表每行「对比最新」调 `GET /api/compare?a=N&b=M`（`b` 缺省为最新版），复用 `diff_states` 对两份存档做节点级比对，列出新增/删除/字段变化；同一版互比为零变动，不存在的版本回 404。属只读接口。
- MCP 工具 `ib_timeline` / `ib_replay` / `ib_compare` 让 AI 也能查历史、取回某一版完整 HTML、确认某步到底改了什么。

## AI 直接接入（MCP）

「方便所有 AI 使用一个浏览器」不能只停在「有一套 HTTP API」。`mcp_server.py` 是零额外依赖的 **stdio MCP server**（JSON-RPC 2.0），把指令 API 包成标准 tools，任何支持 stdio MCP 的客户端加几行配置就能连：

```json
{
  "mcpServers": {
    "gonglan": {
      "command": "python3",
      "args": ["/绝对路径/mcp_server.py"],
      "env": {
        "IB_ENDPOINT": "https://<Space>.hf.space",
        "IB_GRANT": "ibg_...",
        "IB_SESSION": "default"
      }
    }
  }
}
```

`docs/connect.html`（发布页子页「连接 AI」）可填地址与令牌直接生成并复制这段配置，全程只在本页浏览器内完成。

| 工具 | 作用 |
| --- | --- |
| `ib_open` | 打开网址 |
| `ib_snapshot` | 精简快照：版本、正文、可交互元素及文案与 `ref` 编号（**AI 每次动手前先调**） |
| `ib_line` | 下发任意一行指令 |
| `ib_click` / `ib_type` | 按 `ref` 点击 / 输入 |
| `ib_state` / `ib_archive` | 增量变动 / 完整存档 |
| `ib_timeline` / `ib_replay` | 版本目录 / 取回某历史版完整页面 |
| `ib_ops` | 最近操作审计（人或 AI、指令、结果、版本） |
| `ib_compare` | 比对任意两版存档的节点级差异 |
| `ib_spaces` | 列出可见空间及版本数、体量 |
| `ib_whoami` | 当前接入方式与授权范围 |

只做协议转换：不复制浏览器逻辑、不复制账号逻辑、不落存档；归属与范围全由服务端按 `x-grant` 判定。401/403 会翻成 AI 看得懂的提示（令牌被撤销、只读授权不能操作等）。`ib_snapshot` 会把 `nodes` 里的按钮文字补进 `interactive`，否则 AI 只看到 `e1 button` 根本不知道能点什么。

> `mcp_server.py` 跑在 **AI 所在的机器**，不进服务镜像；环境变量 `IB_ENDPOINT` 指向服务实例，`IB_GRANT` 是账号签发的委托令牌。

## AI 接入授权（委托令牌）

发布页写着「授权范围由你决定」，得真能兑现。让 AI 直接用主站 `x-session` 不行——那是账号全权，交出去就没法收窄、没法单独收回。

签发**委托令牌** `x-grant`（`ibg_...`）：绑定签发账号、限定可见空间、限定 `read`/`act`、限有效期（1 天～1 年）、随时可撤销。令牌本身只是随机串，不含 uid；磁盘只存 sha256 摘要（`data/<uid>/grants.json`）。

```bash
# 人（会话令牌）签发
curl -X POST localhost:8765/api/grants -H 'Content-Type: application/json' \
  -d '{"action":"create","label":"我的助手","spaces":["default"],"scope":"read","days":30}'
# → {"ok":true,"grant":{"token":"ibg_...", ...}}   token 只返回这一次

# AI 调用
curl -H 'x-grant: ibg_...' localhost:8765/api/state?full=1

# 撤销
curl -X POST localhost:8765/api/grants -H 'Content-Type: application/json' \
  -d '{"action":"revoke","id":"g..."}'
```

| 范围 | 可用接口 |
| --- | --- |
| `read` | `state` / `stream` / `archive` / `health` / `whoami` |
| `act` | 上述 + `open` / `command` / `line` |

`POST /api/grants {"action":"pause"|"resume","id":"g..."}` 可**暂时收回**一张授权而不删除它，之后再点「恢复」原令牌继续有效。暂停期间该令牌返回 401 `grant paused`（与 `invalid or revoked grant` 区分开，AI 客户端能看懂），撤销仍是永久失效。授权列表与工作台显示「暂停 / 恢复 / 已暂停」，配合「用过 / 未用过」可及时发现闲置或可疑接入。到期前 3 天内，工作台会标「即将到期」并在面板头部汇总数量；`POST /api/grants {"action":"cleanup"}` 一键清掉已过期授权（清理后令牌立即失效）。

`GET /api/grants` 列本账号授权（不返回令牌与摘要）。越界 403（`read-only grant` / `space not granted`）；委托令牌不能管理授权；撤销/过期/伪造一律 401 `invalid or revoked grant`，**且不会回落成未授权的本机访问**——否则撤销等于没撤销。`/api/whoami` 会标明 `via: grant` 与范围。工作台侧栏「AI 接入授权」可直接签发、复制、撤销。

### 不同账号必须分开

「共用一个浏览器」指**人和 AI** 共用，不是**不同用户**共用。隔离是三层硬约束：

| 层 | 做法 |
| --- | --- |
| 归属 | 会话 key = `uid/name`。`uid` 由服务端 `whoami` 问出来，前端传的 `session` 只当 `name`，自报别人的 uid 无效 |
| 实例 | 每个账号懒启动**一台独立 Chrome + 独立 user-data-dir**（端口进程内递增）。共用一台 Chrome 就等于共用 Cookie / 登录态 / 目标站会话 |
| 存档 | 落在 `data/<uid>/<name>/`，会话名经 `safe_name()` 清洗，不接受路径分隔符 |

`/api/health` 只列本账号的会话；`/api/whoami` 返回 `account`/`nick`/`role`/`status`。工作台顶栏显示当前账号，并提供「我的空间」切换（同一账号下多个独立空间）。未开启闸门时统一归到 `local`，保持单人本地开箱即用。

前端把主站令牌放进 `x-session` 头；因 EventSource 不能自定义头，变更流改用 `fetch` 读流（浏览器自动解 chunked）。401 时工作台提示去统一登录页。

边界：发布页与主站同源能直接显示账号；浏览器服务部署在别的域名时，由调用方自持令牌交给 API。闸门只校验身份，细粒度权限仍归各项目服务端的 `acl_require`。

## 快速开始

```bash
pip install -r requirements.txt
python3 server.py
# 打开 http://127.0.0.1:8765
```

需要本机有 Chrome / Chromium。常用参数：

```bash
python3 server.py --headful                 # 有界面
python3 server.py --profile /path/to/dir   # 持久化登录态（Cookie）
python3 server.py --port 9000 --chrome-port 9333
python3 server.py --no-chrome              # 连你自己已启动的 Chrome(--remote-debugging-port)
```

自测页：`demo.html` 的列表由 JS 延迟渲染，且按钮/输入框绑定事件，可用来验证「渲染后内容可见、点击与输入生效、diff 正确」。

```bash
curl -X POST localhost:8765/api/open -H 'Content-Type: application/json' \
  -d '{"url":"file:///绝对路径/demo.html"}'
```

---

## API

所有接口都接受 `session`（默认 `default`）；不同会话是不同标签页，互相隔离。

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/` | 用户操作网页 |
| POST | `/api/open` | `{"url":"..."}` 转接网页 |
| POST | `/api/command` | 下发指令（见下） |
| POST | `/api/line` | `{"text":"click e1"}` 纯文本指令 |
| GET | `/api/state?since=0&full=1` | 全量存档；`since=N` 时只返回 N 之后的 diff |
| GET | `/api/stream?since=N` | SSE 实时变更流 |
| GET | `/api/archive?rev=N` | 取任一版本的完整存档 JSON（含 HTML） |
| GET | `/api/timeline?limit=80` | 版本目录（倒序、带变动摘要），见「版本时间线与回放」 |
| GET / POST | `/api/spaces` | 空间列表 / 删除空间，见「空间管理」 |
| GET | `/api/ops?limit=60` | 操作审计（谁下发了什么指令），见「操作审计」 |
| GET | `/api/compare?a=N&b=M` | 两版存档的节点级差异，见「版本时间线与回放」 |
| GET | `/api/whoami` | 当前账号接入状态（见「账号系统」） |
| GET | `/api/health` | 会话列表与闸门状态 |

`/api/command` 两种写法等价：

```bash
# 结构化
curl -X POST localhost:8765/api/command -H 'Content-Type: application/json' \
  -d '{"cmd":"type","ref":"e2","text":"你好"}'

# 纯指令（AI 直接吐一行文本即可）
curl -X POST localhost:8765/api/command -H 'Content-Type: application/json' \
  -d '{"line":"click e1"}'
```

响应示例：

```json
{
  "ok": true,
  "out": "CLICKED BUTTON 点我加一行",
  "rev": 3,
  "diff": {"base":2,"rev":3,"op":"diff","summary":"2 处变动","changes":[
    {"op":"add","key":"/body[1]/div[1]/ul[1]/li[4]", ...},
    {"op":"change","ref":null,"field":"text","from_len":120,"to_len":148}
  ]},
  "state": {"url":"...","title":"...","text":"...","refs":{...}}
}
```

给 AI 的最小循环：**`snapshot` → 读 `refs` → 发 `click/type` → 读返回的 `diff`**，全程纯文本，不需要图片。

---

## 指令集

| 指令 | 说明 |
| --- | --- |
| `goto <url>` / `open <url>` | 转接网页 |
| `snapshot` / `save` | 重新采集全量内容 |
| `click <ref>` | 点击（元素自身 click，兼容 React/Vue） |
| `realclick <ref>` | CDP 真实鼠标坐标点击 |
| `type <ref> <text>` | 输入（native setter + input/change 事件） |
| `press <ref> <key>` | Enter / Tab / Escape 等 |
| `eval <js>` | 执行任意 JS 并返回结果 |
| `text` | 返回 body.innerText |
| `wait <ms>` / `waitfor <css>` | 等待 |
| `scroll <px>` / `back` / `forward` | 滚动与历史 |
| `cookies` | 查看当前域 Cookie |
| `screenshot` | 按需截图（非主链路） |

`instruct_browser.py` 是同一套指令的**纯 CLI / stdin-stdout 版**，不启 HTTP，适合直接接 agent：

```bash
echo 'goto https://example.com' | python3 instruct_browser.py --jsonl
python3 instruct_browser.py --repl --profile /path/to/profile --headful
```

---

## 全量存档

每次采集写一份：

```
data/<session>/rev-000001.json   # 含完整 outerHTML、DOM 节点表、refs、文本、链接、图片、meta
data/<session>/latest.json       # 当前版本指针
data/<session>/shot-N.png        # 仅在调用 screenshot 时产生
```

内存只留最近 60 版，磁盘保留全部，可回放、可比对、可离线查询。

---

## 安全边界（务必读）

- 默认只监听 `127.0.0.1`。**不要把本服务暴露到公网**：任何能访问 API 的人等于拿到了这个 Chrome 的完整控制权（读页面、执行 JS、读 Cookie）。
- 不要在带敏感登录态的 Profile 上接入不可信的 AI 或第三方调用方。
- 目标站点的验证码、登录墙、反自动化策略照常生效；本工具不绕过任何风控，只是把浏览器能力以文本指令暴露出来。
- 采集到的页面内容属于目标站点，存档仅自用，勿公开分发。

---

## 可复现验收（不是嘴上说能跑）

`verify_all.py` 会自起一个带 JS 延迟渲染的本地目标站、主服务、真实 Chrome，
再用 Playwright 驱动**用户侧网页**逐项断言（数量以 `verify_all.py` 为准），含真实的 iframe 点击/输入回传：

```bash
pip install requests websocket-client playwright
python3 verify_all.py          # 端口随机，不依赖外部服务
# 期望输出：================ N/N PASS ================
```

覆盖：全 API、存档完整 HTML 带 `ref`、增量 diff 不重传整页、SSE（Python 客户端也能逐条收）、
本地模拟 iframe 禁脚本、用户点击/输入回传成指令、服务器 rev 增长后重建模拟、
结构树/变更流、发布页移动端渲染、账号接入、委托令牌读写/空间/撤销边界、MCP 接入层、
连接 AI 子页、使用手册、CLI 版。本地曾连续多轮全通过。

验收过程修掉的真实缺陷：完整 HTML 需在打完 `data-ib-ref` 后再取；会话目录被清理后写盘要自动重建；
SSE 需显式 chunked 否则 Python 客户端会缓冲到连接关闭；CDP 消息泵需短超时轮询并按 id 缓存响应，
否则导航期间事件洪流会让指令空等；SIGTERM 要正常收尾以免泄漏 Chrome 子进程；
MCP 长驻进程遇畸形参数（`since`/`rev` 非数字）时不再抛异常退出——数字参数统一收口，
工具级与进程级各有异常兜底，一条坏调用不会让 AI 客户端从此断连；
服务端 `/api/state` `/api/archive` `/api/stream` 的 `since`/`rev` 查询参数同样用 `to_int()` 收口，
外部传 `?since=abc` 不再让请求崩成无 JSON 响应的 500（新增 2 项回归断言）。

## 发布页

`docs/index.html` 是自包含的中文落地页，可直接用 GitHub Pages（`docs/` 目录）发布；
本地运行时也会挂在 `/publish`。内容含架构图、API 示例、免费部署优先级与安全边界。

## 部署选型（永久免费 / 仅邮箱或手机号 / 不绑卡）

**现成部署文件**：`deploy/hf-space/` 有 Hugging Face Spaces 的 `Dockerfile` 与带 front-matter 的 `README.md`（`sdk: docker`、`app_port: 7860`），装 Chromium + 文泉驿微米黑，默认 `IB_REQUIRE_AUTH=1`、监听 `0.0.0.0`。邮箱注册后建 Docker Space（CPU Basic / Free）把文件上传即可，不需要银行卡。注意免费档 48h 无访问休眠、磁盘非持久：重启后 `data/<uid>/` 下的页面存档与授权都要重新签发。

本服务要跑一个真实 Chrome，**内存是第一约束**，静态托管和纯 Serverless 都不够。

| 优先 | 平台 | 注册 | 免费规格 | 主要代价 |
| --- | --- | --- | --- | --- |
| 1 | Hugging Face Spaces（Docker / CPU Basic） | 邮箱 | 2 vCPU / 16GB / 50GB，无卡 | 48h 无访问休眠；磁盘不持久，存档要外挂 |
| 2 | Render Free Web Service | 邮箱 | 512MB / 0.1 CPU，750 实例小时/月，无卡 | 15 分钟无请求休眠、冷启动约 1 分钟；内存跑 Chrome 偏紧 |
| 3 | 三丰云免费云服 | 手机号 + 实名 | 可跑 Docker/Python | 每 5 天手动续期，不承诺永久 |
| 4 | Serv00 | 邮箱（人工审核） | 512MB / FreeBSD / SSH + cron | 90 天要登录保号；TOS 明确禁代理/VPN/隧道 |

- **Supabase**：适合放存档元数据、鉴权、Realtime 广播，**不能跑 Chrome 进程**，只作辅助层。
- **Cloudflare Workers Browser Rendering**：免费档每天仅 10 分钟浏览器时长，只够验证链路。
- 三丰云、Serv00 这类国内/共享主机若要绑自定义域名，需按当地要求备案。

### 关于「访问境外合规站点」

本架构带来的体感改善来自**只回传结构化内容与增量 diff、用户侧只连一个端点、不反复拉取整页资源**，不是网络层穿透。目标站点能否打开取决于服务端所在网络；请只访问你有权访问的合规站点，并遵守当地法规与目标站 TOS。免费主机普遍禁止把服务当代理/VPN/隧道使用，部署时请勿以此用途对外提供。

---

## 许可

MIT。
