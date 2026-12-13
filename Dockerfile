FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends xorriso xz-utils gnupg tar \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY app.py index.html ./
ENV SOURCE_DIR=/source WORK_DIR=/work DISC_DEVICE=/dev/sr0 PORT=3000
EXPOSE 3000
CMD ["python", "-u", "app.py"]
