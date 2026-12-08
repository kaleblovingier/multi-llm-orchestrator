# Multi-arch (amd64 / arm64) hub image. Built for Oracle Ampere A1 (ARM) as well as local x86.
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DB_PATH=/data/blackboard.db

RUN mkdir -p /data

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY hub /app/hub
COPY wrappers /app/wrappers

EXPOSE 8000

CMD ["uvicorn", "hub.main:app", "--host", "0.0.0.0", "--port", "8000"]
