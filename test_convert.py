#!/usr/bin/env python3
"""
Скрипт для тестирования конвертации PDF → DOCX/MD.

Использование:
    python test_convert.py path/to/file.pdf
    python test_convert.py https://example.com/document.pdf
    python test_convert.py path/to/file.pdf --ocr on --language rus+eng

Результаты сохраняются в папку output/
"""

import argparse
import asyncio
import base64
import os
import sys
from pathlib import Path

# Добавляем корневую папку проекта в путь
sys.path.insert(0, str(Path(__file__).parent))

from pdf_docx_mcp.server import convert_pdf_to_docx, health


async def main():
    parser = argparse.ArgumentParser(
        description="Тестирование конвертации PDF → DOCX/MD",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Примеры:
  python test_convert.py document.pdf
  python test_convert.py https://example.com/doc.pdf
  python test_convert.py document.pdf --ocr on --language rus+eng
  python test_convert.py document.pdf --no-ocr --no-images
        """,
    )
    parser.add_argument(
        "source",
        nargs="?",
        help="Путь к PDF файлу или URL",
    )
    parser.add_argument(
        "--output", "-o",
        default="output",
        help="Папка для сохранения результатов (default: output)",
    )
    parser.add_argument(
        "--ocr",
        choices=["auto", "on", "off"],
        default="auto",
        help="Режим OCR (default: auto)",
    )
    parser.add_argument(
        "--no-ocr",
        action="store_true",
        help="Отключить OCR (эквивалент --ocr off)",
    )
    parser.add_argument(
        "--ocr-force",
        action="store_true",
        help="Принудительный OCR для всех страниц (для сканов)",
    )
    parser.add_argument(
        "--ocr-quality",
        choices=["high", "normal"],
        default="high",
        help="Качество OCR: high=медленнее но лучше (default: high)",
    )
    parser.add_argument(
        "--ocr-backend",
        choices=["auto", "docling", "deepseek", "tesseract"],
        default="auto",
        help="OCR backend: auto/docling/deepseek/tesseract (default: auto)",
    )
    parser.add_argument(
        "--ocr-merge-mode",
        choices=["best", "merge", "deepseek", "docling"],
        default="best",
        help="Как выбирать между DeepSeek OCR и Docling (default: best)",
    )
    parser.add_argument(
        "--ocr-preprocess",
        choices=["auto", "on", "off"],
        default="auto",
        help="Предобработка для OCR: auto=для сканов, on=всегда, off=никогда (default: auto)",
    )
    parser.add_argument(
        "--save-preprocessed",
        action="store_true",
        help="Сохранить предобработанный PDF для анализа",
    )
    parser.add_argument(
        "--language", "-l",
        default="rus+eng",
        help="Языки для OCR (default: rus+eng)",
    )
    parser.add_argument(
        "--images",
        choices=["embed", "extract", "drop"],
        default="embed",
        help="Режим обработки изображений (default: embed)",
    )
    parser.add_argument(
        "--no-images",
        action="store_true",
        help="Не включать изображения (эквивалент --images drop)",
    )
    parser.add_argument(
        "--images-max",
        type=int,
        default=None,
        help="Максимальное количество изображений (default: без лимита)",
    )
    parser.add_argument(
        "--tables",
        choices=["detect", "grid", "flow"],
        default="detect",
        help="Режим обработки таблиц (default: detect)",
    )
    parser.add_argument(
        "--no-docling",
        action="store_true",
        help="Отключить Docling (использовать только OCR)",
    )
    parser.add_argument(
        "--docx-engine",
        choices=["auto", "layout", "semantic", "python-docx"],
        default="auto",
        help="DOCX engine: auto/layout/semantic/python-docx (default: auto)",
    )
    parser.add_argument(
        "--math-ocr-provider",
        choices=["mathpix", "off", "local_im2latex"],
        default="off",
        help="Провайдер OCR формул (default: off)",
    )
    parser.add_argument(
        "--formulas-max-pages",
        type=int,
        default=None,
        help="Сколько страниц отправлять в math OCR (default: env limit)",
    )
    parser.add_argument(
        "--dpi",
        type=int,
        default=200,
        help="DPI для рендеринга страниц (default: 200)",
    )
    parser.add_argument(
        "--health",
        action="store_true",
        help="Показать статус зависимостей и выйти",
    )

    args = parser.parse_args()

    # Health check
    if args.health:
        print("🔍 Проверка зависимостей...")
        result = await health()
        print(f"   Статус: {result['status']}")
        print(f"   Версия: {result['version']}")
        print(f"   Tesseract: {result['deps']['tesseract']}")
        print(f"   Mathpix: {result['deps']['mathpix']}")
        return

    # Проверяем что указан source
    if not args.source:
        parser.error("необходимо указать путь к PDF или URL")

    # Создаём выходную папку
    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)

    # Определяем источник
    source = args.source
    is_url = source.startswith("http://") or source.startswith("https://")

    if is_url:
        print(f"📥 Источник: URL")
        print(f"   {source}")
        source_data = source
        base_name = Path(source.split("?")[0]).stem or "document"
    else:
        # Локальный файл - читаем и конвертируем в base64
        pdf_path = Path(source)
        if not pdf_path.exists():
            print(f"❌ Файл не найден: {source}")
            sys.exit(1)

        print(f"📄 Источник: локальный файл")
        print(f"   {pdf_path.absolute()}")

        with open(pdf_path, "rb") as f:
            pdf_bytes = f.read()

        source_data = base64.b64encode(pdf_bytes).decode("utf-8")
        base_name = pdf_path.stem
        print(f"   Размер: {len(pdf_bytes) / 1024:.1f} KB")

    # Формируем опции
    # Docling включён по умолчанию (лучшее качество с изображениями)
    use_docling = not args.no_docling
    
    options = {
        "ocr": "off" if args.no_ocr else args.ocr,
        "ocr_backend": args.ocr_backend,
        "ocr_merge_mode": args.ocr_merge_mode,
        "ocr_force": args.ocr_force,
        "ocr_quality": args.ocr_quality,
        "ocr_preprocess": args.ocr_preprocess,
        "ocr_preprocess_save": args.save_preprocessed,
        "language": args.language,
        "images": "drop" if args.no_images else args.images,
        "images_max": args.images_max,  # None = без лимита
        "tables_mode": args.tables,
        "math_ocr_provider": args.math_ocr_provider,
        "formulas_max_pages": args.formulas_max_pages,
        "docx_engine": args.docx_engine,
        "dpi": args.dpi,
        "return_docx": True,
        "return_docling_md": use_docling,
    }

    print(f"\n⚙️  Опции:")
    ocr_info = f"{options['ocr']} ({options['language']})"
    if options['ocr_force']:
        ocr_info += " [force]"
    ocr_info += f" качество: {options['ocr_quality']}"
    ocr_info += f" предобработка: {options['ocr_preprocess']}"
    print(f"   OCR: {ocr_info}")
    img_limit = options['images_max'] if options['images_max'] else "без лимита"
    print(f"   Изображения: {options['images']} (max: {img_limit})")
    print(f"   Таблицы: {options['tables_mode']}")
    print(f"   DPI: {options['dpi']}")
    print(f"   Docling: {'включён' if use_docling else 'отключён'}")

    # Конвертируем
    print(f"\n🔄 Конвертация...")

    result = await convert_pdf_to_docx(source=source_data, options=options)

    # Проверяем результат
    if result.get("error"):
        print(f"\n❌ Ошибка: {result['error']}")
        print(f"   {result.get('details', 'Нет деталей')}")
        sys.exit(1)

    print(f"\n✅ Конвертация завершена!")
    print(f"   Статус: {result.get('status')}")
    print(f"   Источник: {result.get('source_kind')}")

    # Показываем выполненные этапы
    if result.get("progress"):
        stages = [p["stage"] for p in result["progress"]]
        print(f"   Выполнено: {' → '.join(stages)}")

    # OCR превью
    if result.get("ocr_preview"):
        print(f"\n📝 OCR превью (первые 2 страницы):")
        for i, page in enumerate(result["ocr_preview"]):
            preview = page.strip()[:200].replace("\n", " ")
            if preview:
                print(f"   [{i + 1}]: {preview}...")

    # Сохраняем DOCX
    # Сохраняем предобработанный PDF (для анализа)
    if result.get("preprocessed_pdf"):
        prep_path = output_dir / f"{base_name}_preprocessed.pdf"
        prep_bytes = base64.b64decode(result["preprocessed_pdf"])
        with open(prep_path, "wb") as f:
            f.write(prep_bytes)
        print(f"\n🖼️  Сохранён предобработанный PDF: {prep_path}")
        print(f"   Размер: {len(prep_bytes) / 1024:.1f} KB")

    if result.get("docx"):
        docx_path = output_dir / f"{base_name}.docx"
        docx_bytes = base64.b64decode(result["docx"])
        with open(docx_path, "wb") as f:
            f.write(docx_bytes)
        print(f"\n📦 Сохранён DOCX: {docx_path}")
        print(f"   Размер: {len(docx_bytes) / 1024:.1f} KB")

    # Сохраняем MD (из Docling или OCR текста)
    md_content = None

    if result.get("docling_md"):
        md_content = result["docling_md"]
        md_source = "Docling"
    elif result.get("ocr_preview"):
        # Собираем MD из OCR текста
        md_lines = [f"# {base_name}\n"]
        for i, page in enumerate(result["ocr_preview"]):
            md_lines.append(f"\n## Страница {i + 1}\n")
            md_lines.append(page.strip())
        md_content = "\n".join(md_lines)
        md_source = "OCR"

    if md_content:
        md_path = output_dir / f"{base_name}.md"
        with open(md_path, "w", encoding="utf-8") as f:
            f.write(md_content)
        print(f"\n📄 Сохранён MD: {md_path}")
        print(f"   Источник: {md_source}")
        print(f"   Размер: {len(md_content)} символов")

    # Mathpix результат
    if result.get("mathpix_preview"):
        mp = result["mathpix_preview"]
        if mp.get("latex_simplified"):
            print(f"\n🔢 Mathpix LaTeX: {mp['latex_simplified'][:100]}...")

    print(f"\n✨ Готово! Файлы сохранены в {output_dir.absolute()}")


if __name__ == "__main__":
    asyncio.run(main())
