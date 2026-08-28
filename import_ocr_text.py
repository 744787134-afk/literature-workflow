#!/usr/bin/env python3
"""import_ocr_text.py — 摄入未入库的书籍 OCR 全文（.txt + .docx）到 books_tracking.db。

处理两个来源:
1. OCR全文-MinerU/全文文本/**/*.txt —— MinerU pipeline OCR 全文（元数据头 + Markdown 正文）
2. OCR转写/*.docx —— OCR 转写结果（docx）

只摄入书名不在 books 库且 manifest 未标记 imported 的文件（幂等，可重复运行）。
"""
import os, sys, json, re
from pathlib import Path

os.chdir(r"C:\Users\admin\literature-workflow")
sys.path.insert(0, ".")
os.environ["REVIEW_EMBED_BACKEND"] = "remote"
from dotenv import load_dotenv; load_dotenv()

from litreview.store import VectorStore, md_hash
from litreview.chunker import split_markdown
from litreview.embedder import Embedder
from llm_router import make_deepseek_client
from utils import get_settings

settings = get_settings()
client, _ = make_deepseek_client(quiet=True)
store = VectorStore(r"F:\literature-workflow-data\books_tracking.db", settings.EMBEDDING_DIM)
embedder = Embedder(client, settings.EMBEDDING_MODEL, settings.EMBEDDING_DIM, 32)

csize = getattr(settings, "BOOK_CHUNK_SIZE", 2000)
coverlap = getattr(settings, "BOOK_CHUNK_OVERLAP", 250)

manifest_path = r"F:\literature-workflow-data\books_import_manifest.json"
manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))

# 已入库书名集合（规范化）
def norm(name: str) -> str:
    n = name.lower()
    n = n.replace("（已压缩）", "").replace("(已压缩)", "")
    n = re.sub(r"[()（）\[\]【】]", "", n)
    n = re.sub(r"\s+", "", n)
    n = n.replace(".txt", "").replace(".json", "").replace(".docx", "").replace(".md", "")
    n = re.sub(r"--[a-f0-9]{10,}$", "", n)
    return n

book_titles = set()
for r in store._conn().execute("SELECT title FROM source_docs").fetchall():
    if r[0]:
        book_titles.add(norm(r[0]))

# ── 收集待摄入文件 ─────────────────────────────────────────────
def extract_txt_text(fp: str) -> str:
    """读取 .txt，去掉 MinerU 元数据头（来源/SHA-256/识别工具/生成时间）。"""
    lines = Path(fp).read_text(encoding="utf-8").splitlines()
    body = []
    for ln in lines:
        if ln.startswith(("来源：", "SHA-256：", "识别工具：", "生成时间：")):
            continue
        body.append(ln)
    return "\n".join(body).strip()


def extract_docx_text(fp: str) -> str:
    from docx import Document
    doc = Document(fp)
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    return "\n".join(parts).strip()


files_to_import = []  # (fp, title, category)
for src in [
    (r"E:\obsidian知识库-书籍版2\02_原始资料\OCR全文-MinerU\全文文本", ".txt"),
    (r"E:\obsidian知识库-书籍版2\02_原始资料\OCR转写", ".docx"),
]:
    src_dir, ext = src
    if not os.path.isdir(src_dir):
        continue
    for root, dirs, files in os.walk(src_dir):
        for f in files:
            if not f.endswith(ext):
                continue
            fp = os.path.join(root, f)
            title = f[:-len(ext)].replace("OCR - ", "").strip()
            title = re.sub(r"--[a-f0-9]{10,}$", "", title)
            # 去重/跳过已入库
            if norm(title) in book_titles:
                continue
            rel = fp.replace("\\", "/").replace("E:/", "")
            if rel in manifest and manifest[rel].get("status") == "imported":
                continue
            # 分类：优先用路径里的分类目录
            m = re.search(r"全文文本[/\\]知识库[/\\]([^/\\]+)", fp)
            category = m.group(1) if m else "待优先摄入"
            files_to_import.append((fp, title, category))

print(f"待摄入: {len(files_to_import)} 个 (全文文本 .txt + OCR转写 .docx)")

imported = skipped = errors = 0
for i, (fp, title, category) in enumerate(files_to_import):
    try:
        ext = os.path.splitext(fp)[1].lower()
        if ext == ".txt":
            md = extract_txt_text(fp)
        else:
            md = extract_docx_text(fp)
        if len(md) < 100:
            skipped += 1
            print(f"⏭️ [{i+1}] {title[:40]} (内容过短 {len(md)} 字，跳过)")
            continue

        doc_hash = md_hash(md)
        chunks = split_markdown(doc_hash, md, chunk_size=csize, overlap=coverlap)
        if not chunks:
            skipped += 1
            continue

        vectors = embedder.embed_texts([c.content for c in chunks])
        doc_id = doc_hash
        chunk_ids = store.replace_doc_chunks(doc_id, doc_hash, chunks)
        store.save_embeddings(chunk_ids, vectors, settings.EMBEDDING_MODEL)
        store.mark_embedded(doc_id)
        rel = fp.replace("\\", "/").replace("E:/", "")
        store.upsert_source_doc(doc_id, title[:200], category, rel, "book_ocr", doc_hash)

        manifest[rel] = {"kind": "book_ocr", "status": "imported",
                         "sha256": doc_hash, "n_chunks": len(chunks)}
        imported += 1
        print(f"✅ [{i+1}/{len(files_to_import)}] {title[:45]} | {len(chunks)}块")
    except Exception as e:
        errors += 1
        print(f"❌ [{i+1}] {title[:45]}: {e}")

store._conn().commit()
tmp = manifest_path + ".tmp"
Path(tmp).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
os.replace(tmp, manifest_path)

total_docs = store._conn().execute("SELECT COUNT(*) FROM source_docs").fetchone()[0]
total_chunks = store._conn().execute("SELECT COUNT(*) FROM review_chunks").fetchone()[0]
print(f"\n完成: {imported} 导入 / {skipped} 跳过 / {errors} 失败")
print(f"DB: {total_docs} docs / {total_chunks} chunks")
