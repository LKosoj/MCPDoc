from pydantic import AnyHttpUrl, Field
from pydantic_settings import BaseSettings
from typing import Optional


class Settings(BaseSettings):
    # Server
    host: str = Field("0.0.0.0", description="Host binding")
    port: int = Field(8000, description="HTTP port")
    max_upload_mb: int = Field(50, description="Max upload size in MB")
    max_pages: int = Field(500, description="Max pages per document")
    timeout_ms: int = Field(120_000, description="Conversion timeout ms")
    job_workers: int = Field(2, ge=1, description="Concurrent conversion jobs")
    job_queue_size: int = Field(8, ge=0, description="Queued conversion jobs")
    job_ttl_seconds: int = Field(3_600, ge=60, description="Completed job retention")

    # OCR
    ocr_default_language: str = Field(
        "rus+eng", description="Default OCR languages"
    )
    tesseract_path: Optional[str] = Field(
        None, description="Custom tesseract binary path"
    )
    tessdata_prefix: Optional[str] = Field(
        None, description="Path to tessdata"
    )

    # External vision OCR service
    deepseek_ocr_url: Optional[str] = Field(
        None, description="DeepSeek OCR /ocr endpoint URL"
    )
    deepseek_ocr_timeout_ms: int = Field(
        300_000, description="Timeout for DeepSeek OCR requests"
    )
    deepseek_ocr_max_pages: int = Field(
        30, description="Max pages to send to DeepSeek OCR"
    )
    deepseek_ocr_batch_pages: int = Field(
        4, description="Pages per DeepSeek OCR request"
    )
    deepseek_ocr_concurrency: int = Field(
        2, description="Concurrent DeepSeek OCR batch requests"
    )
    deepseek_ocr_dpi: int = Field(
        220, description="Render DPI for DeepSeek OCR page images"
    )
    deepseek_skip_docling_min_score: float = Field(
        8.0,
        description="Minimum DeepSeek Markdown quality score to use it as trusted OCR text in best mode",
    )
    docling_use_gpu: bool = Field(
        False, description="Use GPU for Docling EasyOCR when CUDA is available"
    )
    ocr_preprocess_workers: int = Field(
        4, description="Worker threads for OCR preprocessing"
    )

    # LLM translation
    translation_base_url: Optional[str] = Field(
        None, description="OpenAI-compatible base URL, e.g. http://gateway:8000/v1"
    )
    translation_api_key: Optional[str] = Field(
        None, description="API key for the translation LLM endpoint"
    )
    translation_model: str = Field(
        "llmgateway/light_model", description="Chat model for document translation"
    )
    translation_timeout_ms: int = Field(
        200_000, description="Timeout for each translation chunk"
    )
    translation_chunk_chars: int = Field(
        8_000, description="Approximate max source characters per translation chunk"
    )
    translation_concurrency: int = Field(
        4, description="Concurrent translation chunk requests"
    )
    translation_max_tokens: int = Field(
        32_000, description="Max output tokens for each translation chunk"
    )

    # Math OCR (Mathpix)
    mathpix_app_id: Optional[str] = None
    mathpix_app_key: Optional[str] = None
    mathpix_timeout_ms: int = Field(
        15_000, description="Timeout for math OCR calls"
    )
    mathpix_max_pages: int = Field(
        10, description="Max pages to send to Mathpix per document"
    )

    # Temp
    tmp_dir: str = Field("/tmp/pdf_docx_mcp", description="Working temp dir")

    # Allowlist for URLs
    allowlist_url_prefix: Optional[AnyHttpUrl] = None
    url_download_timeout_ms: int = Field(
        30_000, description="Timeout for URL downloads"
    )

    model_config = {
        "env_prefix": "PDFDOCX_",
        "env_file": ".env",
        "case_sensitive": False,
    }


settings = Settings()  # type: ignore
