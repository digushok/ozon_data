FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MALLOC_ARENA_MAX=2 \
    MALLOC_TRIM_THRESHOLD_=262144 \
    TZ=Europe/Moscow \
    OZON_DATA_SERVER=1 \
    OZON_DATA_DIR=/data \
    HOST=0.0.0.0 \
    PORT=8765

RUN apt-get update && apt-get install -y --no-install-recommends tzdata ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY version.py .
COPY ozondata ./ozondata
COPY static ./static

VOLUME ["/data"]
EXPOSE 8765
# start-interval: в первую минуту проверять каждые 2 с — контейнер «healthy» через секунды, а не через минуту
HEALTHCHECK --interval=60s --timeout=5s --start-period=60s --start-interval=2s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/api/ping', timeout=4).status == 200 else 1)"

CMD ["python", "-m", "ozondata", "serve"]
