#!/usr/bin/env python3
"""bulk_import_mineru.py — 批量导入 .mineru.md 到 books_tracking.db（旁路 manifest）。"""
import os, sys, json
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

sources = [
    r"E:\obsidian知识库-书籍版2\02_原始资料",
    r"E:\obsidian知识库-书籍版3\02_原始资料",
]
files_to_import = []
for src in sources:
    for root, dirs, files in os.walk(src):
        for f in files:
            if f.endswith(".mineru.md"):
                fp = os.path.join(root, f)
                rel = fp.replace("\\", "/").replace("E:/", "")
                if rel not in manifest or manifest[rel].get("status") != "imported":
                    files_to_import.append(fp)

print(f"待导入: {len(files_to_import)} 个")

imported = skipped = errors = 0
for i, fp in enumerate(files_to_import):
    try:
        name = Path(fp).name
        md = Path(fp).read_text(encoding="utf-8")
        if len(md.strip()) < 100:
            skipped += 1
            continue

        doc_hash = md_hash(md)
        chunks = split_markdown(doc_hash, md, chunk_size=csize, overlap=coverlap)
        if not chunks:
            skipped += 1
            continue

        vectors = embedder.embed_texts([c.content for c in chunks])
        title = name.replace(".mineru.md", "")[:200]
        category = fp.split("\\知识库\\")[1].split("\\")[0] if "\\知识库\\" in fp else "书籍"

        doc_id = doc_hash  # doc_id 就是内容哈希
        chunk_ids = store.replace_doc_chunks(doc_id, doc_hash, chunks)
        store.save_embeddings(chunk_ids, vectors, settings.EMBEDDING_MODEL)
        store.mark_embedded(doc_id)
        # 最后登记来源元数据（返回 None）
        rel = fp.replace("\\", "/").replace("E:/", "")
        store.upsert_source_doc(doc_id, title, category, rel, "book_pdf", doc_hash)

        manifest[rel] = {"kind": "book_pdf", "status": "imported", "mineru_upgraded": True,
                         "sha256": doc_hash, "n_chunks": len(chunks)}

        imported += 1
        print(f"✅ [{i+1}/{len(files_to_import)}] {name[:50]} | {len(chunks)}块")
    except Exception as e:
        errors += 1
        print(f"❌ [{i+1}] {Path(fp).name[:50]}: {e}")

store._conn().commit()
tmp = manifest_path + ".tmp"
Path(tmp).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
os.replace(tmp, manifest_path)

total_docs = store._conn().execute("SELECT COUNT(*) FROM source_docs").fetchone()[0]
total_chunks = store._conn().execute("SELECT COUNT(*) FROM review_chunks").fetchone()[0]
print(f"\n完成: {imported} 导入 / {skipped} 跳过 / {errors} 失败")
print(f"DB: {total_docs} docs / {total_chunks} chunks")
