# DeepSeek-OCR-2 vLLM container

This is an isolated OCR service variant. It does not change the PDF pipeline; point
`PDFDOCX_DEEPSEEK_OCR_URL` at this service's `/ocr` endpoint to try it.

## Official references checked

- DeepSeek-OCR-2 README documents the vLLM path, model
  `deepseek-ai/DeepSeek-OCR-2`, CUDA 11.8 + torch 2.6.0 environment, prompt
  `\n<|grounding|>Convert the document to markdown.`, `max_model_len=8192`,
  `dtype=bfloat16`, `gpu_memory_utilization=0.75`, and note that lower
  concurrency helps when GPU memory is limited:
  https://github.com/deepseek-ai/DeepSeek-OCR-2
- vLLM documents `vllm serve` as an OpenAI-compatible HTTP server:
  https://docs.vllm.ai/en/latest/serving/openai_compatible_server/
- vLLM documents multimodal image input through Chat Completions image content:
  https://docs.vllm.ai/en/v0.7.1/serving/multimodal_inputs.html
- vLLM API docs list `deepseek_ocr2` as an inference-only model compatible with
  Hugging Face weights:
  https://docs.vllm.ai/en/stable/api/vllm/model_executor/models/deepseek_ocr2/

## Build

```bash
docker build -t mcpdoc-ocr-vllm:local ./ocr-vllm
```

The Dockerfile uses `vllm/vllm-openai:v0.31.0-cu129` as its base and installs
`vllm==0.32.0+cu129`. It also applies the `LOG2E` compatibility change required
by the DeepSeek image encoder. To select another base image:

```bash
docker build \
  --build-arg VLLM_IMAGE=vllm/vllm-openai:<tag> \
  -t mcpdoc-ocr-vllm:<tag> \
  ./ocr-vllm
```

## Run

```bash
docker run --rm --runtime nvidia --gpus all \
  --ipc=host \
  -v ~/.cache/huggingface:/root/.cache/huggingface \
  -p 8010:8000 \
  mcpdoc-ocr-vllm:local
```

Then set the converter to:

```bash
PDFDOCX_DEEPSEEK_OCR_URL=http://localhost:8010/ocr
```

The adapter accepts the existing multipart contract:

```bash
curl -F 'prompt=\n<|grounding|>Convert the document to markdown.' \
  -F 'files=@page_1.png' \
  http://localhost:8010/ocr
```

## Runtime knobs

- `MODEL_PATH`, default `deepseek-ai/DeepSeek-OCR-2`
- `DTYPE`, default `bfloat16`
- `MAX_MODEL_LEN`, default `8192`
- `GPU_MEMORY_UTILIZATION`, default `0.75`
- `TENSOR_PARALLEL_SIZE`, default `1`
- `OCR_MAX_CONCURRENCY`, default `1`
- `OCR_TIMEOUT_SECONDS`, default `300`
- `OCR_PROMPT`, default `\n<|grounding|>Convert the document to markdown.`
- `VLLM_EXTRA_ARGS`, appended to `vllm serve`

## GPU and VRAM notes

Start with one GPU and `OCR_MAX_CONCURRENCY=1`. The upstream DeepSeek-OCR-2 vLLM
config says to lower concurrency when GPU memory is limited. If the model does
not fit, reduce `GPU_MEMORY_UTILIZATION`, keep `MAX_MODEL_LEN=8192` unless
quality testing proves a smaller context is acceptable, or use multiple GPUs
with `TENSOR_PARALLEL_SIZE`.

## Risks to verify

- DeepSeek-OCR-2 support is version-sensitive. When changing the base image,
  also check the pinned vLLM, PyTorch and CUDA dependencies in the Dockerfile.
- The `/ocr` adapter sends each uploaded image as a separate Chat Completions
  request and concatenates results in upload order. This is compatible with the
  current PDF client batching, but throughput and page heading quality need real
  GPU testing.
- The adapter strips DeepSeek layout reference blocks from `markdown` and
  `text`, and returns the original model responses in `raw_pages` for the PDF
  converter's layout and formula processing.
