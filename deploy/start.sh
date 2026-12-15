#!/bin/sh
# 通用启动：端口全部由环境变量注入，任何能跑 Docker 的免费平台都能用。
# 平台不给 IB_PORT 时按 8765（本机）；HF Spaces 请固定 7860。
set -e
: "${IB_HOST:=0.0.0.0}"
: "${IB_PORT:=8765}"
: "${IB_CHROME_PORT:=9333}"
export IB_HOST IB_PORT IB_CHROME_PORT
echo "共览启动: http://${IB_HOST}:${IB_PORT}  chrome=${IB_CHROME_PORT}  auth=${IB_REQUIRE_AUTH:-0}"
exec python3 server.py
