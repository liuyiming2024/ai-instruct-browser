FROM python:3.12-slim

# 真实 Chrome + 中文字体（页面存档里中文不能变方块）
RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium fonts-wqy-microhei ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    IB_REQUIRE_AUTH=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY server.py instruct_browser.py verify_all.py ./
COPY web ./web
COPY docs ./docs
COPY demo.html ./

# HF Spaces 固定 7860；必须监听 0.0.0.0 才能被平台反代到
EXPOSE 7860
CMD ["python3", "server.py", "--host", "0.0.0.0", "--port", "7860", "--chrome-port", "9333"]
