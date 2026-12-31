ARG BASE_IMAGE=python:3.11-slim
FROM ${BASE_IMAGE}

WORKDIR /app
ENV PYTHONUNBUFFERED=1

COPY serve.py index.html app.js style.css demo-config.json manifest.json sw.js ./
COPY icons ./icons

EXPOSE 8955

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8955/ping', timeout=3)" || exit 1

CMD ["python3", "serve.py", "8955"]
