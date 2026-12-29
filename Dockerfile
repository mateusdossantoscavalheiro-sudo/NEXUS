FROM python:3.12-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY engine ./engine
COPY dashboard ./dashboard
COPY examples ./examples

RUN mkdir -p /app/data

ENV NEXUS_HOST=0.0.0.0 \
    NEXUS_PORT=8050 \
    NEXUS_ERP_DB=/app/data/nexus_erp.db \
    NEXUS_AUTH_DB=/app/data/nexus_auth.db

EXPOSE 8050

HEALTHCHECK --interval=15s --timeout=3s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8050/health')"

CMD ["python", "dashboard/app.py"]
