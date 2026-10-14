# Server image: OCR (Docling + EasyOCR) on the CPU, the LLM in the cloud (OPENAI_API_KEY), no Ollama.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
# OpenCV (EasyOCR, Docling) needs these system libraries.
RUN apt-get update && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --uid 1000 app && mkdir /data && chown app /data

WORKDIR /app
COPY requirements.txt .
# The CPU build of PyTorch first: the default one brings several GB of CUDA libraries.
RUN pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu \
    && pip install -r requirements.txt

COPY app app
COPY static static
COPY scripts scripts
COPY tests/make_sample_invoice.py tests/make_sample_invoice.py

USER app
# Run one extraction now: Docling and EasyOCR download their models into the image, so the server
# needs no downloads at runtime (HF_HUB_OFFLINE below).
RUN python tests/make_sample_invoice.py /tmp/warmup \
    && DOCLING_DEVICE=cpu DATA_DIR=/tmp/warmup python -c "from pathlib import Path; from app.extraction import extract_document; extract_document(Path('/tmp/warmup/sample_invoice.pdf')); extract_document(Path('/tmp/warmup/sample_invoice.png'))" \
    && rm -rf /tmp/warmup

ENV HF_HUB_OFFLINE=1 DATA_DIR=/data DOCLING_DEVICE=cpu OLLAMA_ENABLED=false PYTHONPATH=/app
VOLUME /data
EXPOSE 8000
# One process: the processing queue lives in memory. Behind Caddy, which sets X-Forwarded-*.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", \
     "--proxy-headers", "--forwarded-allow-ips", "*"]
