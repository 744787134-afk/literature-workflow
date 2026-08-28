#!/usr/bin/env python3
"""copy_mineru_md.py — 将 MinerU API 输出的 full.md 复制到源 PDF 旁作为 .mineru.md，
book_ingest 下次扫描时会自动将其作为新文本文件导入。"""
import os, sqlite3, shutil
from pathlib import Path

QUEUE_DB = r"F:\literature-workflow-data\mineru_queue.db"
OUT_ROOT = r"F:\literature-workflow-data\mineru_output"

def main():
    conn = sqlite3.connect(QUEUE_DB)
    rows = conn.execute("SELECT path, output_dir FROM queue WHERE status='done'").fetchall()
    conn.close()

    copied = skipped = errors = 0
    for pdf_path, out_dir in rows:
        # 确定 full.md 位置
        if os.path.isabs(out_dir):
            md_dir = out_dir
        else:
            md_dir = os.path.join(OUT_ROOT, out_dir)
        full_md = os.path.join(md_dir, "full.md")
        if not os.path.exists(full_md):
            continue

        # 目标: PDF 同目录下的 .mineru.md
        pdf = Path(pdf_path)
        dst = pdf.with_suffix(".mineru.md")
        if dst.exists():
            existing_size = dst.stat().st_size
            new_size = os.path.getsize(full_md)
            if abs(existing_size - new_size) < 100:  # 已是最新版
                skipped += 1
                continue

        try:
            shutil.copy2(full_md, dst)
            copied += 1
            if copied <= 5:
                print(f"✅ {dst.name}")
        except Exception as e:
            errors += 1
            if errors <= 5:
                print(f"❌ {dst.name}: {e}")

    print(f"\n完成: {copied} 个复制, {skipped} 个已有, {errors} 个失败")
    print("下次运行 book_ingest.py 时即自动发现这些 .mineru.md 文件并嵌入")


if __name__ == "__main__":
    main()
