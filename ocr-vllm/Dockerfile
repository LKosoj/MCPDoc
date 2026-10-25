ARG VLLM_IMAGE=vllm/vllm-openai:v0.31.0-cu129
FROM ${VLLM_IMAGE}

RUN python3 -m pip install --no-cache-dir "vllm==0.32.0+cu129" --extra-index-url https://wheels.vllm.ai/0.32.0/cu129

ENV VLLM_USE_V2_MODEL_RUNNER=0

WORKDIR /opt/ocr-vllm

COPY requirements.txt .
RUN python3 -m pip install --no-cache-dir --upgrade \
    pip==26.2 setuptools==80.10.2 wheel==0.47.0 \
    && python3 -m pip install --no-cache-dir --ignore-installed httplib2==0.32.0 \
    && python3 -m pip install --no-cache-dir -r requirements.txt \
    && python3 -m pip install --no-cache-dir google-api-core==2.35.0 nvidia-nccl-cu12==2.29.7 \
    && python3 -m pip uninstall --yes opentelemetry-exporter-otlp-common

RUN python3 -m pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cu129 torchcodec==0.16.0+cu129

RUN python3 -c "from pathlib import Path; p=Path('/usr/local/lib/python3.12/dist-packages/vllm/model_executor/models/deepencoder.py'); s=p.read_text(); old='from vllm.triton_utils import LOG2E, tl, triton'; assert s.count(old)==1; p.write_text(s.replace(old, old+'\nLOG2E = tl.constexpr(LOG2E)'))"

COPY app.py entrypoint.sh ./
RUN chmod +x /opt/ocr-vllm/entrypoint.sh

EXPOSE 8000

ENTRYPOINT ["/opt/ocr-vllm/entrypoint.sh"]
