from __future__ import annotations

import tempfile
import os
from typing import List


def extract_tables(
    pdf_bytes: bytes, flavor: str = "lattice", max_tables: int = 5
) -> List[List[List[str]]]:
    """
    Извлекает таблицы через Camelot (если установлен).
    Создает временный файл, так как Camelot требует путь к файлу.
    """
    try:
        import camelot
    except Exception:
        return []

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".pdf", delete=False) as tmp:
            tmp.write(pdf_bytes)
            tmp_path = tmp.name

        tables = camelot.read_pdf(
            tmp_path,
            pages="all",
            flavor=flavor,
            strip_text="\n",
        )
        results: List[List[List[str]]] = []
        for tbl in tables[:max_tables]:
            data = tbl.df.fillna("").values.tolist()
            results.append(data)
        return results
    except Exception:
        return []
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except Exception:
                pass
