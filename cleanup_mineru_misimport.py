#!/usr/bin/env python3
"""cleanup_mineru_misimport.py — 清理误导入论文库的 MinerU 中间产物。

删除 source_rel 含 'mineru_output' 的所有 doc（full.md/docx/html 及本地 ocr/*.md），
这些是书籍 PDF 的 MinerU 解析中间产物，内容已在书籍库(books_tracking.db)，
被 doc_ingest.py 从 E 盘误放的副本扫描导入，属于垃圾数据。
"""
import sqlite3
import sys

DB = r"F:\literature-workflow-data\batch_tracking.db"


def main():
    con = sqlite3.connect(DB, timeout=300)
    cur = con.cursor()

    # 1. 找出待删除 doc_id
    doc_ids = [r[0] for r in cur.execute(
        "SELECT doc_id FROM source_docs WHERE source_rel LIKE '%mineru_output%'"
    ).fetchall()]
    n_docs = len(doc_ids)
    print(f"待删除 doc: {n_docs}")
    if n_docs == 0:
        print("无垃圾数据，退出")
        return

    # 2. 统计 chunks / meta
    n_chunks = cur.execute(
        "SELECT COUNT(*) FROM review_chunks WHERE doc_id IN (%s)" % ",".join("?" * n_docs),
        doc_ids
    ).fetchone()[0]
    n_meta = cur.execute(
        "SELECT COUNT(*) FROM review_index_meta WHERE doc_id IN (%s)" % ",".join("?" * n_docs),
        doc_ids
    ).fetchone()[0]
    print(f"待删除 chunks: {n_chunks}, meta: {n_meta}")

    # 3. 分批删除 chunks（避免长事务锁表）
    BATCH = 200
    del_chunks = 0
    for i in range(0, n_docs, BATCH):
        batch = doc_ids[i:i + BATCH]
        q = ",".join("?" * len(batch))
        cur.execute(f"DELETE FROM review_chunks WHERE doc_id IN ({q})", batch)
        del_chunks += cur.rowcount
        con.commit()
        if (i // BATCH) % 10 == 0:
            print(f"  已删 chunks {del_chunks}/{n_chunks} (doc {i+BATCH}/{n_docs})")

    # 4. 删除 meta 和 source_docs
    q = ",".join("?" * n_docs)
    cur.execute(f"DELETE FROM review_index_meta WHERE doc_id IN ({q})", doc_ids)
    cur.execute(f"DELETE FROM source_docs WHERE doc_id IN ({q})", doc_ids)
    con.commit()

    # 5. 验证
    left_docs = cur.execute("SELECT COUNT(*) FROM source_docs").fetchone()[0]
    left_chunks = cur.execute("SELECT COUNT(*) FROM review_chunks").fetchone()[0]
    left_full = cur.execute("SELECT COUNT(*) FROM source_docs WHERE title='full'").fetchone()[0]
    left_null_emb = cur.execute("SELECT COUNT(*) FROM review_chunks WHERE embedding IS NULL").fetchone()[0]
    print(f"\n✅ 清理完成")
    print(f"  剩余 source_docs: {left_docs}")
    print(f"  剩余 review_chunks: {left_chunks}")
    print(f"  剩余 title='full': {left_full}")
    print(f"  剩余未嵌入 chunks: {left_null_emb}")
    con.close()


if __name__ == "__main__":
    main()
