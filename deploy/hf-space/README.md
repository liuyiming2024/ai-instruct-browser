---
title: 共览 · 人和 AI 共用的线上浏览器
emoji: 🌐
colorFrom: blue
colorTo: indigo
sdk: docker
app_port: 7860
pinned: false
---

# 共览 · 线上浏览器服务

这是**服务实例**的部署文件，不是产品发布页。发布页在仓库 `docs/`，由 GitHub Pages 托管。

## 一键部署（永久免费，仅需邮箱，无需银行卡）

1. 注册 [huggingface.co](https://huggingface.co)（邮箱即可），
   **Create new → Space**，SDK 选 **Docker**，硬件选 **CPU Basic / Free**（2 vCPU、16GB）。
2. 把本目录的 `Dockerfile` 与 `README.md` 传进 Space 根目录，其余文件按 `Dockerfile` 里的
   `COPY` 清单从本仓库一并上传（或直接把仓库整包推到 Space）。
3. 首次构建约几分钟。起来后访问 `https://<你的用户名>-<Space名>.hf.space/` 即是工作台，
   `/publish` 是产品页，`/manual` 是使用手册。

## 环境变量

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `IB_REQUIRE_AUTH` | `1` | 接入全站统一身份；关掉则所有人归到 `local`，**公网勿关** |
| `IB_IDENTITY_URL` | 主站 Supabase | 与主站 `assets/identity.js` 保持一致 |
| `IB_IDENTITY_KEY` | 主站 publishable key | 同上，这是公开 key，不是密钥 |

## 三个必须知道的免费档限制

- **48 小时无访问休眠**：休眠时平台发 SIGTERM，服务会优雅关掉所有账号的 Chrome 子进程；
  唤醒后重新懒启动，账号的授权令牌仍在（存于磁盘），但**页面存档不保证持久**。
- **磁盘非持久**：HF Spaces 免费档重启后磁盘可能重置，`data/<uid>/` 下的存档与
  `grants.json` 会丢。要长期留存请挂付费持久存储或把 `DATA` 指到外部。
- **TOS**：不要把 Space 当通用代理 / VPN / 隧道使用，只访问你有权访问的合规站点。

## 账号与授权

服务与主站 `liuyiming2024.github.io` **不同源**，浏览器里的 `localStorage` 令牌不会自动带过来。
因此：AI 或脚本调用时，把主站登录得到的令牌放在 `x-session` 头；
更推荐在账号下签发**委托令牌**放在 `x-grant` 头（可限空间、限只读、限期限、随时撤销）。

```bash
curl -H 'x-grant: ibg_...' https://<Space>/api/state
```

AI 客户端更推荐用仓库根目录的 `mcp_server.py`（stdio MCP，零额外依赖），它跑在 **AI 所在的机器**，不在本镜像里；把 `IB_ENDPOINT` 指向本 Space、`IB_GRANT` 填委托令牌即可。生成配置可用发布页的「连接 AI」子页。
