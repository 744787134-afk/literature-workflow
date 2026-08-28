#!/usr/bin/env python3
"""book_ingest.py — 书籍资料向量化入库（独立 DB + PDF 走 pymupdf/tesseract OCR）。

与 doc_ingest.py 并列，但：
- 输出到独立的向量库 F:\\literature-workflow-data\\books_tracking.db
- 知识库输出到 F:\\个人知识库_书籍版
- PDF：fitz 文字提取 → 空的回退 tesseract OCR（扫描件主力，样本量 89%）
- 文本文件：复用 doc_ingest 的三层提取（python-docx→pandoc→soffice）
- 支持多源目录（一次可传多个 --source）
- 分批推进 + manifest 断点续跑，同 doc_ingest 模式
"""
import argparse
import hashlib
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime
from pathlib import Path

TEXT_EXTS = {".docx", ".doc", ".md", ".markdown", ".txt", ".html", ".htm", ".epub", ".wps"}
PDF_EXT = {".pdf"}


# ── 工具函数 ──────────────────────────────────────────────────────────────

def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while chunk := f.read(65536):
                h.update(chunk)
    except OSError as e:
        print(f"[WARN] 无法打开 {path.name}: {e}，用路径名做占位哈希", file=sys.stderr)
        return hashlib.sha256(str(path).encode()).hexdigest()
    return h.hexdigest()


def safe_stem(name: str) -> str:
    return Path(name).stem


def category_of(path: Path) -> str:
    parts = list(path.relative_to(path.anchor + os.sep).parts) if path.is_absolute() else path.parts
    for p in parts:
        if p not in ("", "02_原始资料", "original") and not p.startswith("."):
            return p.replace(" ", "_").replace("\\", "_").replace("/", "_")[:60]
    return "未分类"


# ── 文本提取（复用 doc_ingest 的逻辑）────────────────────────────────────

def _pandoc_to_text(path: Path) -> str:
    import subprocess
    try:
        proc = subprocess.run(["pandoc", str(path), "-t", "plain"], capture_output=True, text=True, timeout=180)
        return proc.stdout.strip() if proc.returncode == 0 else ""
    except Exception:
        pass
    try:
        import subprocess
        proc = subprocess.run(["soffice", "--headless", "--convert-to", "txt:Text",
                                "--outdir", str(path.parent), str(path)],
                               capture_output=True, timeout=120)
        txt = path.with_suffix(".txt")
        if txt.exists():
            content = txt.read_text(encoding="utf-8", errors="replace")
            try:
                txt.unlink()
            except Exception:
                pass
            return content.strip()
    except Exception:
        pass
    return ""


def extract_text_from_file(path: Path) -> str:
    ext = path.suffix.lower()
    try:
        if ext in (".docx",):
            try:
                import docx
                d = docx.Document(str(path))
                parts = [p.text for p in d.paragraphs if p.text.strip()]
                for table in d.tables:
                    for row in table.rows:
                        cells = [c.text.strip() for c in row.cells if c.text.strip()]
                        if cells:
                            parts.append(" | ".join(cells))
                return "\n".join(parts).strip()
            except Exception:
                return _pandoc_to_text(path)
        if ext in (".md", ".markdown", ".txt"):
            return path.read_text(encoding="utf-8", errors="replace").strip()
        if ext in (".html", ".htm"):
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="replace"), "html.parser")
            for tag in soup(["script", "style", "nav", "footer", "header"]):
                tag.decompose()
            return soup.get_text("\n", strip=True).strip()
        if ext in (".doc", ".wps", ".epub"):
            return _pandoc_to_text(path)
    except Exception as e:
        print(f"[WARN] 提取失败 {path.name}: {e}", file=sys.stderr)
        return ""
    return ""


# ── PDF 提取：MinerU 优先 → pymupdf + tesseract OCR 兜底 ──────────────────

_MINERU_QUEUE_DB = r"F:\literature-workflow-data\mineru_queue.db"
_MINERU_OUTPUT = r"F:\literature-workflow-data\mineru_output"


def _find_mineru_output(pdf_path: Path) -> str | None:
    """查询 MinerU 队列，若已处理则返回 Markdown 正文；否则返回 None。"""
    import sqlite3
    try:
        conn = sqlite3.connect(_MINERU_QUEUE_DB)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT output_dir FROM queue WHERE path=? AND status='done'",
            (str(pdf_path.resolve()),),
        ).fetchone()
        conn.close()
        if not row or not row["output_dir"]:
            return None
        out_dir = os.path.join(_MINERU_OUTPUT, row["output_dir"])
        if not os.path.isdir(out_dir):
            return None
        # MinerU 输出结构: output_dir/pdf_name/ocr/pdf_name.md
        pdf_name = pdf_path.name
        for root, dirs, files in os.walk(out_dir):
            for f in files:
                if f == f"{pdf_name}.md" or f.endswith(".md"):
                    md = open(os.path.join(root, f), encoding="utf-8").read()
                    return md.strip()
        return None
    except Exception:
        return None


def extract_pdf_text(path: Path) -> str:
    """提取 PDF 正文：优先 MinerU 输出 → fitz 文字提取 → OCR 兜底。"""
    # 1. MinerU 已处理？
    mineru_md = _find_mineru_output(path)
    if mineru_md and len(mineru_md) >= 100:
        return mineru_md

    # 2. fitz 文字提取（文字型 PDF）
    import fitz
    text = ""
    try:
        doc = fitz.open(str(path))
        for page in doc:
            t = page.get_text().strip()
            if t:
                text += t + "\n"
        doc.close()
        ch = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
        if ch >= 100:
            return text.strip()
    except Exception:
        pass
    return _ocr_pdf(path)


def _ocr_pdf(path: Path) -> str:
    """对扫描件逐页 OCR（fitz 渲染 → tesseract chi_sim）。"""
    import fitz
    try:
        from PIL import Image
        import io
        import pytesseract
    except ImportError:
        print(f"[WARN] pytesseract/Pillow 未装，跳过 OCR: {path.name}", file=sys.stderr)
        return ""
    # 确保 tesseract 可被 pytesseract 找到（Windows 下 bash 环境 PATH 可能不包含）
    import shutil
    if not shutil.which("tesseract"):
        # 尝试常见 Windows 安装路径
        for candidate in [r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                          r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"]:
            if os.path.exists(candidate):
                pytesseract.pytesseract.tesseract_cmd = candidate
                break
    text = ""
    try:
        doc = fitz.open(str(path))
        for i, page in enumerate(doc):
            if i == 0 or i == len(doc) - 1:
                pix = page.get_pixmap(dpi=150)
            else:
                pix = page.get_pixmap(dpi=200)
            img = Image.open(io.BytesIO(pix.tobytes("png")))
            try:
                page_text = pytesseract.image_to_string(img, lang='chi_sim', timeout=60)
            except Exception:
                page_text = pytesseract.image_to_string(img, lang='chi_sim')
            if page_text.strip():
                text += f"\n--- 第{i+1}页 ---\n{page_text.strip()}\n"
        doc.close()
    except Exception as e:
        print(f"[WARN] OCR 失败 {path.name}: {e}", file=sys.stderr)
    return text.strip()


# ── Manifest 读写（与 doc_ingest 同模式）─────────────────────────────────

def _load_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _write_manifest(path: Path, manifest: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    data = json.dumps(manifest, ensure_ascii=False, indent=1)
    tmp.write_text(data, encoding="utf-8")
    last_err = None
    for attempt in range(5):
        try:
            if path.exists():
                path.unlink()
            tmp.replace(path)
            return
        except PermissionError as e:
            last_err = e
            time.sleep(0.3 * (attempt + 1))
    try:
        path.write_text(data, encoding="utf-8")
    except Exception:
        raise last_err or RuntimeError(f"无法写入 manifest: {path}")


# ── 扫描文件 ────────────────────────────────────────────────────────────

def scan_files(source_roots: list[Path]) -> tuple[list, list]:
    """返回 (文本文件列表, PDF 文件列表)，均去重排序。"""
    texts, pdfs = [], []
    for src in source_roots:
        if not src.is_dir():
            continue
        for p in src.rglob("*"):
            if not p.is_file():
                continue
            ext = p.suffix.lower()
            if ext in TEXT_EXTS:
                texts.append(p)
            elif ext in PDF_EXT:
                pdfs.append(p)
    return sorted(texts), sorted(pdfs)


# ── 主同步函数 ──────────────────────────────────────────────────────────

def sync_books(source_roots: list[Path], vault_root: Path, data_root: Path,
               *, limit: int | None = None, dry_run: bool = False, batch: int = 50) -> dict:
    from litreview.chunker import split_markdown
    from litreview.store import VectorStore, md_hash
    from litreview.embedder import Embedder
    from llm_router import make_deepseek_client
    from utils import get_settings

    settings = get_settings()
    data_root.mkdir(parents=True, exist_ok=True)
    # 书籍专用 manifest 和输出目录
    manifest_path = data_root / "books_import_manifest.json"
    out_root = vault_root / "原始文档"
    pdf_out_root = vault_root / "文献笔记"
    if not dry_run:
        out_root.mkdir(parents=True, exist_ok=True)
        pdf_out_root.mkdir(parents=True, exist_ok=True)

    EMB_BATCH = max(8, min(getattr(settings, "EMBEDDING_BATCH_SIZE", 64), 64))
    csize = getattr(settings, "BOOK_CHUNK_SIZE", 2000)
    coverlap = getattr(settings, "BOOK_CHUNK_OVERLAP", 250)
    DB_PATH = str(data_root / "books_tracking.db")  # 独立书籍向量库

    embedder = None
    store = None
    if not dry_run:
        client, _ = make_deepseek_client(quiet=True)
        embedder = Embedder(client, settings.EMBEDDING_MODEL, settings.EMBEDDING_DIM, EMB_BATCH)
        store = VectorStore(DB_PATH, settings.EMBEDDING_DIM)
        store.ensure_schema()

    report = {"total": 0, "skipped": 0, "extracted": 0, "failed": 0, "embedded": 0, "chunks": 0,
              "pdf_total": 0, "pdf_extracted": 0, "pdf_failed": 0}

    # ── 处理文本文件（DOCX/MD/TXT 等）─────────────────────────────────────
    text_files, pdf_files = scan_files(source_roots)
    report["total"] = len(text_files)
    report["pdf_total"] = len(pdf_files)
    all_files = [(f, "text") for f in text_files] + [(f, "pdf") for f in pdf_files]

    manifest = _load_manifest(manifest_path)
    done_map = {k: v["sha256"] for k, v in manifest.items()
                if isinstance(v, dict) and v.get("kind") in ("book_text", "book_pdf")
                and v.get("status") == "imported"}
    pending = []
    manifest_dirty = False

    for src, kind in all_files:
        try:
            rel = str(src.relative_to(src.anchor + os.sep)) if src.is_absolute() else str(src)
        except ValueError:
            rel = src.name
        rel = rel.replace("\\", "/")

        if rel in done_map:
            report["skipped" if kind == "text" else "skipped"] = report.get("skipped", 0) + 1
            continue
        h = sha256_of(src)
        if h in set(done_map.values()):
            manifest[rel] = {"kind": f"book_{kind}", "status": "imported", "sha256": h, "source": rel}
            manifest_dirty = True
            continue

        # 提取
        if kind == "text":
            text = extract_text_from_file(src)
        else:
            text = extract_pdf_text(src)

        if not text or len(text) < 40:
            manifest[rel] = {"kind": f"book_{kind}", "status": "failed", "sha256": h, "source": rel,
                             "error": "提取后内容过短或为空"}
            manifest_dirty = True
            if kind == "text":
                report["failed"] += 1
            else:
                report["pdf_failed"] += 1
            continue

        title = safe_stem(src.name)
        category = category_of(src)
        doc_id = h
        note_md = (
            f"---\n"
            f'title: "{title}"\n'
            f"category: {category}\n"
            f"format: {kind}\n"
            f"source: {rel}\n"
            f"sha256: {h}\n"
            f'imported_at: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}\n'
            f"---\n\n"
            f"# {title}\n\n"
            f"{text}\n"
        )
        if not dry_run:
            dest_dir = out_root / category if kind == "text" else pdf_out_root / category
            dest_dir.mkdir(parents=True, exist_ok=True)
            (dest_dir / f"{title}.md").write_text(note_md, encoding="utf-8")
        if kind == "text":
            report["extracted"] += 1
        else:
            report["pdf_extracted"] += 1

        if dry_run:
            continue

        # 分块
        try:
            chunks = split_markdown(doc_id, note_md, csize, coverlap)
            if not chunks:
                manifest[rel] = {"kind": f"book_{kind}", "status": "imported", "sha256": h,
                                 "source": rel, "category": category, "n_chunks": 0}
                manifest_dirty = True
                continue
            chunk_ids = store.replace_doc_chunks(doc_id, md_hash(note_md), chunks)
            pending.append((chunk_ids, [c.content for c in chunks], doc_id,
                            title, category, rel, kind, h, md_hash(note_md)))
        except Exception as e:
            print(f"[WARN] 分块失败 {title}: {e}", file=sys.stderr)

        if len(pending) >= batch:
            _embed_pending(pending, embedder, store, settings, report, manifest, manifest_path, kind_label="book")
            pending = []

    if not dry_run and pending:
        _embed_pending(pending, embedder, store, settings, report, manifest, manifest_path, kind_label="book")
    if manifest_dirty:
        _write_manifest(manifest_path, manifest)

    return report


def _embed_pending(pending, embedder, store, settings, report, manifest, manifest_path, kind_label="book"):
    EMB_BATCH = max(8, min(getattr(settings, "EMBEDDING_BATCH_SIZE", 64), 64))
    for start in range(0, len(pending), EMB_BATCH):
        batch = pending[start:start + EMB_BATCH]
        flat_texts, flat_map = [], []
        for (_ids, ts, *_rest) in batch:
            flat_texts.extend(ts)
            flat_map.append(len(ts))
        try:
            vecs = embedder.embed_texts(flat_texts)
        except Exception as e:
            print(f"[WARN] 批量嵌入失败（{len(flat_texts)} 块）: {e}", file=sys.stderr)
            continue
        idx = 0
        for bi, (chunk_ids, _ts, doc_id, title, category, rel, kind, sha, c_hash) in enumerate(batch):
            n = flat_map[bi]
            v = vecs[idx:idx + n]
            idx += n
            try:
                store.save_embeddings(chunk_ids, v, settings.EMBEDDING_MODEL)
                store.mark_embedded(doc_id)
                store.upsert_source_doc(doc_id, title, category, rel, kind, sha)
                report["embedded"] += 1
                report["chunks"] += n
            except Exception as e:
                print(f"[WARN] 落库失败 {title}: {e}", file=sys.stderr)
                continue
            manifest[rel] = {"kind": f"book_{kind}", "status": "imported", "sha256": sha,
                             "source": rel, "category": category, "n_chunks": n}
        _write_manifest(manifest_path, manifest)


# ── CLI ──────────────────────────────────────────────────────────────────

def main():
    from dotenv import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description="书籍资料向量化入库（独立 DB + PDF OCR）")
    parser.add_argument("--source", required=True, nargs="+", help="源目录（可多个）")
    parser.add_argument("--vault", default=None, help="输出知识库根目录（默认 F:\\个人知识库_书籍版）")
    parser.add_argument("--data", default=None, help="数据根目录（默认 F:\\literature-workflow-data）")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--batch", type=int, default=50, help="每批文件数（默认50，含OCR则30更稳）")
    args = parser.parse_args()

    from utils import get_settings
    settings = get_settings()
    source_roots = [Path(s) for s in args.source]
    vault_root = Path(args.vault) if args.vault else Path(r"F:\个人知识库_书籍版")
    data_root = Path(args.data) if args.data else Path(os.path.dirname(settings.DB_PATH))

    text_files, pdf_files = scan_files(source_roots)
    print(f"扫描结果: {len(text_files)} 个文本文件, {len(pdf_files)} 个 PDF")
    if args.dry_run:
        print("（演练模式，不实际写入）")

    r = sync_books(source_roots, vault_root, data_root,
                   limit=args.limit, dry_run=args.dry_run, batch=args.batch)
    print(f"文本: 总计 {r['total']} | 提取 {r['extracted']} | 嵌入 {r['embedded']} ({r['chunks']} 块) | 失败 {r['failed']} | 跳过 {r['skipped']}")
    print(f"PDF:  总计 {r['pdf_total']} | 提取 {r['pdf_extracted']} | 失败 {r['pdf_failed']}")


if __name__ == "__main__":
    main()
