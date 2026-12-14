FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends xorriso xz-utils gnupg tar util-linux \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY app.py index.html favicon.ico entrypoint.sh ./
ENV SOURCE_DIR=/data WORK_DIR=/temp DISC_DEVICE=/dev/sr0 PORT=3000
EXPOSE 3000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import http.client, os, sys; c = http.client.HTTPConnection('127.0.0.1', int(os.environ.get('PORT', '3000')), timeout=3); c.request('GET', '/api/status'); sys.exit(0 if c.getresponse().status == 200 else 1)"
ENTRYPOINT ["sh", "/app/entrypoint.sh"]
CMD ["python", "-u", "app.py"]
