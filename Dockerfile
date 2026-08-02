# 卡密提取站 —— 纯标准库,不需要装 Python 依赖
FROM python:3.12-slim

# checker.py 在被 Cloudflare 挑战时会 fallback 到 curl,容器里装上
RUN apt-get update && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# 只拷运行需要的代码;data/ 由 volume 挂载,不进镜像
COPY server.py store.py checker.py ./
COPY static/ ./static/

# 日志直接输出,不缓冲
ENV PYTHONUNBUFFERED=1

# 容器内监听 8870;对外由 compose 只绑到 127.0.0.1,再经 nginx 反代
EXPOSE 8870

CMD ["python", "server.py", "--host", "0.0.0.0", "--port", "8870"]
