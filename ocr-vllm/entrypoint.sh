#!/usr/bin/env bash
set -euo pipefail

export VLLM_USE_V1="${VLLM_USE_V1:-0}"

MODEL_PATH="${MODEL_PATH:-deepseek-ai/DeepSeek-OCR-2}"
SERVED_MODEL_NAME="${SERVED_MODEL_NAME:-}"
VLLM_HOST="${VLLM_HOST:-127.0.0.1}"
VLLM_PORT="${VLLM_PORT:-8001}"
ADAPTER_HOST="${ADAPTER_HOST:-0.0.0.0}"
ADAPTER_PORT="${ADAPTER_PORT:-8000}"
DTYPE="${DTYPE:-bfloat16}"
MAX_MODEL_LEN="${MAX_MODEL_LEN:-8192}"
GPU_MEMORY_UTILIZATION="${GPU_MEMORY_UTILIZATION:-0.75}"
TENSOR_PARALLEL_SIZE="${TENSOR_PARALLEL_SIZE:-1}"
MM_PROCESSOR_CACHE_GB="${MM_PROCESSOR_CACHE_GB:-0}"

VLLM_SERVED_MODEL_ARGS=()
if [[ -n "${SERVED_MODEL_NAME}" ]]; then
  VLLM_SERVED_MODEL_ARGS=(--served-model-name "${SERVED_MODEL_NAME}")
fi

vllm serve "${MODEL_PATH}" \
  --host "${VLLM_HOST}" \
  --port "${VLLM_PORT}" \
  --dtype "${DTYPE}" \
  --max-model-len "${MAX_MODEL_LEN}" \
  --gpu-memory-utilization "${GPU_MEMORY_UTILIZATION}" \
  --tensor-parallel-size "${TENSOR_PARALLEL_SIZE}" \
  "${VLLM_SERVED_MODEL_ARGS[@]}" \
  --no-enable-prefix-caching \
  --mm-processor-cache-gb "${MM_PROCESSOR_CACHE_GB}" \
  --logits_processors vllm.model_executor.models.deepseek_ocr:NGramPerReqLogitsProcessor \
  ${VLLM_EXTRA_ARGS:-} &

VLLM_PID=$!
trap 'kill "${VLLM_PID}" 2>/dev/null || true; wait "${VLLM_PID}" 2>/dev/null || true' EXIT

export VLLM_BASE_URL="${VLLM_BASE_URL:-http://${VLLM_HOST}:${VLLM_PORT}/v1}"
export OCR_MODEL="${OCR_MODEL:-${SERVED_MODEL_NAME:-${MODEL_PATH}}}"

python3 -m uvicorn app:app --host "${ADAPTER_HOST}" --port "${ADAPTER_PORT}"
