FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /srv

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY gateway ./gateway
COPY mocks ./mocks
COPY wsgi.py ./

RUN useradd --system --uid 10001 --create-home gateway \
    && mkdir -p /data \
    && chown -R gateway:gateway /data /srv
USER gateway

EXPOSE 8000
VOLUME ["/data"]

CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "16", "--timeout", "60", "--access-logfile", "-", "wsgi:app"]
