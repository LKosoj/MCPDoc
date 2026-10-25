# syntax=docker/dockerfile:1.6

FROM python:3.11-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive

RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    tesseract-ocr-eng \
    tesseract-ocr-rus \
    pandoc \
    poppler-utils \
    libglib2.0-0 \
    libgl1 \
    libsm6 \
    libxext6 \
    libxrender1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

RUN python -m pip install --no-cache-dir --upgrade \
    pip==26.2 setuptools==83.0.0 wheel==0.47.0

COPY requirements.txt .
RUN pip install --no-cache-dir \
    --index-url https://download.pytorch.org/whl/cu129 \
    --extra-index-url https://pypi.org/simple \
    torch==2.13.0+cu129 torchvision==0.28.0+cu129
RUN pip install --no-cache-dir -r requirements.txt

COPY . .

# Нерутовый пользователь
RUN useradd -m appuser && chown -R appuser:appuser /app
USER appuser

EXPOSE 8000

CMD ["python", "-m", "pdf_docx_mcp.server"]

FROM base AS tesseract-build
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends g++ make autoconf automake libtool pkg-config libleptonica-dev \
    && python -c "import urllib.request; urllib.request.urlretrieve('https://github.com/tesseract-ocr/tesseract/archive/refs/tags/5.5.3.tar.gz', '/tmp/tesseract.tar.gz')" \
    && tar -xzf /tmp/tesseract.tar.gz -C /tmp \
    && cd /tmp/tesseract-5.5.3 \
    && ./autogen.sh \
    && ./configure --prefix=/opt/tesseract --datadir=/usr/share/tesseract-ocr/5 \
    && make -j4 \
    && make install

FROM base
USER root
COPY --from=tesseract-build /opt/tesseract/bin/tesseract /usr/bin/tesseract
COPY --from=tesseract-build /opt/tesseract/lib/*.so* /usr/lib/x86_64-linux-gnu/
RUN ldconfig
USER appuser
