FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends xorriso xz-utils gnupg tar \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY app.py index.html ./
COPY testenv/fakedrive.py testenv/xorriso testenv/run_test_app.py testenv/shelf.html /testenv/
# The wrapper shadows the real xorriso for drive operations only.
RUN chmod +x /testenv/xorriso && ln -s /testenv/xorriso /usr/local/bin/xorriso
ENV SOURCE_DIR=/source WORK_DIR=/work CONFIG_DIR=/config DISC_DEVICE=/dev/sr0 DISCS_DIR=/discs PORT=3001 CONTROL_PORT=3002
EXPOSE 3001 3002
CMD ["python", "-u", "/testenv/run_test_app.py"]
