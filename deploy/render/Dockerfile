# Render Blueprint 用；与 hf-space/Dockerfile 同源，端口由 IB_PORT 注入（Render 默认 10000）
FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
        chromium fonts-wqy-microhei ca-certificates \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    IB_HOST=0.0.0.0 IB_PORT=10000 IB_CHROME_PORT=9333 IB_REQUIRE_AUTH=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py instruct_browser.py verify_all.py ./
COPY web ./web
COPY docs ./docs
COPY deploy/start.sh ./start.sh
RUN chmod +x start.sh

EXPOSE 10000
CMD ["./start.sh"]
