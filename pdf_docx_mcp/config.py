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

    # Math OCR (Mathpix)
    mathpix_app_id: Optional[str] = None
    mathpix_app_key: Optional[str] = None
    mathpix_timeout_ms: int = Field(
        15_000, description="Timeout for math OCR calls"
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

