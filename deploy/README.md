# 部署：把浏览器放到「没有墙」的那一边

## 为什么部署位置决定加速效果

人这边的网络访问某些境外站点慢或连不上，是因为**跨境那一段**走了家庭宽带/普通国际出口。共览把真实 Chrome 放在服务侧：

```
你（浏览器）  ──只连一个 HTTPS 端点──▶  共览服务（境外免费主机，无墙）
                                          │
                                          └──真实 Chrome ──▶ 目标合规站点
```

- 慢的那段跨境链路不再经过你这边；你与服务端之间只传结构化存档与增量变动，不反复拉整页资源。
- 面板/工作台/发布页都是静态或轻接口，用户侧只要能打开这一个端点即可。
- 它是**受控远程浏览器**，不是通用代理/VPN/隧道：只访问你有权访问的合规站点；多数免费主机 TOS 禁当代理，别越界。
- 反过来，把服务放国内主机（三丰云等）没有加速意义：出境一样慢，还多一跳。

## 无墙平台矩阵（永久免费、仅需邮箱或 GitHub 授权、不绑卡）

| 平台 | 认证方式 | 免费档 | 适合度 |
| --- | --- | --- | --- |
| Hugging Face Spaces | 邮箱注册 | Docker / CPU Basic，2 vCPU · 16GB | **首选**，内存够跑 Chrome |
| Render Blueprint | GitHub 授权 | Web Service Free，512MB · 0.1 CPU | 可用但吃紧，15 分钟无请求休眠 |
| Koyeb | 邮箱/GitHub | 1 Web Service Free，512MB | 备选，同样内存吃紧 |
| Fly.io | 需绑卡（有免费额度） | 256MB 起 | 不满足「无需银行卡」 |
| GitHub Pages | 已有 | 仅静态 | 发布页/手册已用它，跑不了 Chrome |
| Cloudflare Workers | 邮箱 | Browser Rendering 免费档每天 10 分钟 | 跑不动长驻浏览器 |

推荐顺序：**HF Spaces → Render Blueprint → Koyeb**。三丰云/Serv00 只作了解，前者要 5 天一续期、后者 TOS 明确禁代理/VPN 且 90 天保号。

## 环境变量（所有平台通用）

| 变量 | 说明 |
| --- | --- |
| `IB_REQUIRE_AUTH=1` | 开启主站统一身份闸门，按账号隔离（多人用必开） |
| `IB_SUPABASE_URL` / `IB_SUPABASE_ANON_KEY` | 主站 `whoami` 校验，未配置时走本地模式 |
| `IB_PORT` | 服务监听端口，平台给什么就用什么（HF 固定 7860） |
| `IB_DEBUG=1` | 逐变量诊断日志，出问题时打开 |

存档目录 `data/<uid>/<name>/` 与 `grants.json` 落在本地盘。**免费档磁盘多不持久**：重启后存档与授权可能丢失，需要长期留存时把 `rev-*.json` / `timeline.jsonl` / `ops.jsonl` 同步到 Supabase Storage 或对象存储（你之前说的 SUP 正好用在这里，服务端不碰你的账号）。

## 目录

- `hf-space/` —— HF Spaces 的 Dockerfile 与带 front-matter 的 README，传到 Space 即起服务
- `render/render.yaml` —— Render Blueprint，GitHub 连接后一键建 Web Service
- `start.sh` —— 通用启动脚本，任何能跑 Docker 的免费平台都能用

## 我这边能替你做多少

推代码、写配置、验链路都不需要你给账号。唯一替不了的是**平台账号本身**：HF/Render/Koyeb 都要邮箱验证或 GitHub OAuth 那一下。给我 Space 名或一个能推送的写令牌，剩下的传文件、起服务、跑验收我来。
