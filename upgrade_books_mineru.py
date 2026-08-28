#!/usr/bin/env python3
"""upgrade_books_mineru.py — 将已导入的书籍 PDF 从 pymupdf+tesseract 升级为 MinerU API 输出。

用法: python upgrade_books_mineru.py [--limit N] [--dry-run]

流程:
1. 扫描 books_import_manifest.json，找到 kind=book_pdf 且已导入的文件
2. 查 mineru_queue.db，若 MinerU 已有 done 输出
3. 读取 MinerU full.md → 重新分块 → 删除旧 chunks → 插入新 chunks
4. 更新 manifest 标记，persist 到 books_tracking.db
"""
import argparse, json, os, sqlite3, sys, hashlib
from pathlib import Path

MINERU_QUEUE = r"F:\literature-workflow-data\mineru_queue.db"
MINERU_OUTPUT = r"F:\literature-workflow-data\mineru_output"
MANIFEST_PATH = r"F:\literature-workflow-data\books_import_manifest.json"
BOOKS_DB = r"F:\literature-workflow-data\books_tracking.db"

def find_mineru_output(pdf_path: str) -> str | None:
    """查找 MinerU API 输出的 full.md，返回正文或 None。"""
    try:
        conn = sqlite3.connect(MINERU_QUEUE)
        # 标准化路径分隔符为反斜杠（队列中存的格式）
        norm_path = pdf_path.replace("/", "\\")
        row = conn.execute(
            "SELECT output_dir FROM queue WHERE path=? AND status='done'",
            (norm_path,),
        ).fetchone()
        conn.close()
        if not row or not row[0]:
            return None
        out_dir = row[0]
        # 3 种 output_dir 格式:
        # - job_000001 → MINERU_OUTPUT/job_000001
        # - api_job_000003 → MINERU_OUTPUT/api_job_000003
        # - F:\...\mineru_output\job_000002 → 直接用
        if not os.path.isabs(out_dir):
            out_dir = os.path.join(MINERU_OUTPUT, out_dir)
        full_md = os.path.join(out_dir, "full.md")
        if os.path.exists(full_md):
            return Path(full_md).read_text(encoding="utf-8")
        return None
    except Exception:
        return None


def upgrade(dry_run: bool = False, limit: int | None = None):
    from dotenv import load_dotenv; load_dotenv()
    from litreview.store import VectorStore, md_hash
    from litreview.chunker import split_markdown
    from litreview.embedder import Embedder
    from utils import get_settings

    settings = get_settings()
    manifest = json.loads(Path(MANIFEST_PATH).read_text(encoding="utf-8"))

    # 找已导入的 book_pdf
    pdf_items = []
    for key, val in manifest.items():
        if isinstance(val, dict) and val.get("kind") == "book_pdf" and val.get("status") == "imported":
            # key 已是完整相对路径 (e.g. "obsidian知识库-书籍版3/02_原始资料/...")
            # 拼成绝对路径: E:/ + key
            pdf_path = val.get("path") or ("E:/" + key)
            if os.path.exists(pdf_path):
                pdf_items.append((key, pdf_path, val))
            elif "source" in val:
                # 尝试直接用 source
                trial = val["source"]
                if os.path.exists(trial):
                    pdf_items.append((key, trial, val))

    print(f"已导入 PDF: {len(pdf_items)} 个")
    if limit:
        pdf_items = pdf_items[:limit]
        print(f"限制: {limit} 个")

    upgraded = skipped = errors = 0
    store = None
    embedder = None

    for key, pdf_path, meta in pdf_items:
        # 检查 MinerU 输出
        mineru_md = find_mineru_output(pdf_path)
        if not mineru_md:
            skipped += 1
            continue

        # 检查是否已经是 MinerU 版本
        if meta.get("mineru_upgraded"):
            skipped += 1
            continue

        print(f"[{upgraded+skipped+errors+1}/{len(pdf_items)}] {Path(pdf_path).name[:50]}...", end=" ", flush=True)

        if dry_run:
            print("(dry-run) 可升级")
            upgraded += 1
            continue

        try:
            if store is None:
                from llm_router import make_deepseek_client
                client, _ = make_deepseek_client(quiet=True)
                store = VectorStore(BOOKS_DB, settings.EMBEDDING_DIM)
                EMB_BATCH = getattr(settings, "EMBEDDING_BATCH_SIZE", 32)
                embedder = Embedder(client, settings.EMBEDDING_MODEL, settings.EMBEDDING_DIM, EMB_BATCH)

            # 1. 分块
            csize = getattr(settings, "BOOK_CHUNK_SIZE", 2000)
            coverlap = getattr(settings, "BOOK_CHUNK_OVERLAP", 250)
            doc_hash = md_hash(mineru_md)
            chunks = split_markdown(doc_hash, mineru_md, chunk_size=csize, overlap=coverlap)
            if not chunks:
                print("空分块"); errors += 1; continue

            # 2. 嵌入
            vectors = embedder.embed_texts(chunks)

            # 3. 写入
            doc_title = Path(pdf_path).stem[:200]
            doc_category = meta.get("category", "书籍")
            doc_id = store.upsert_source_doc(doc_hash, doc_title, doc_category, "book_pdf", mineru_md, len(chunks))
            chunk_ids = store.replace_doc_chunks(doc_id, doc_hash, chunks)
            store.save_embeddings(chunk_ids, vectors, settings.EMBEDDING_MODEL)
            store.mark_embedded(doc_id)

            # 4. 更新 manifest
            manifest[key]["mineru_upgraded"] = True
            manifest[key]["n_chunks"] = len(chunks)

            upgraded += 1
            print(f"✅ {len(chunks)}块/{len(mineru_md)}chars")
        except Exception as e:
            errors += 1
            print(f"❌ {e}")

    # 保存 manifest
    if not dry_run:
        tmp = MANIFEST_PATH + ".tmp"
        Path(tmp).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, MANIFEST_PATH)
        if store:
            store._conn().commit()

    print(f"\n结果: {upgraded} 升级 / {skipped} 跳过 / {errors} 失败")


def main():
    parser = argparse.ArgumentParser(description="将已导入书籍 PDF 升级为 MinerU API 输出")
    parser.add_argument("--limit", type=int)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    upgrade(dry_run=args.dry_run, limit=args.limit)


if __name__ == "__main__":
    main()
