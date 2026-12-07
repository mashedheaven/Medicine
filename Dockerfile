# MedPi container. Build for a Raspberry Pi (64-bit) from a Mac:
#   docker buildx build --platform linux/arm64 -t medpi:latest --load .
FROM python:3.11-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    MEDPI_DATA_DIR=/data \
    MEDPI_HOST=0.0.0.0 \
    MEDPI_PORT=8000

RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md ./
COPY medpi ./medpi
RUN pip install ".[ocr,barcode,heic,notify,fuzzy]" \
    && pip uninstall -y opencv-python \
    && pip install opencv-python-headless

RUN useradd --system --create-home --home-dir /home/medpi medpi \
    && mkdir -p /data && chown medpi:medpi /data
USER medpi
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=60s --timeout=5s --start-period=30s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=4)"

CMD ["medpi", "serve"]
