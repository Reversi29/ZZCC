FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install -i https://mirrors.aliyun.com/pypi/simple/ --no-cache-dir -r requirements.txt

COPY . .

EXPOSE 8000

# --timeout-graceful-shutdown 30：保底。正常情况下 SSE 会被 main.lifespan
# 的信号钩子主动断开（见 routers/brain.py 的 _sse_shutdown），关机应在秒级
# 走到 lifespan 落盘；万一流没退出，30s 后 uvicorn 取消残留任务并照常执行
# lifespan.shutdown，仍在 docker-compose 的 stop_grace_period: 60s 之内。
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "30"]
