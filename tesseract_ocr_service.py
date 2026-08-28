#!/usr/bin/env python3
"""tesseract_ocr_service.py — 用 fitz 渲染 + tesseract 处理超大/损坏 PDF（fitz 可开的）。

策略:
- fitz 逐页渲染为图 → tesseract chi_sim OCR
- 每页追加写 full.md（增量，可断点续跑）
- 处理完标记 done，失败标记 failed
- 只处理 fitz 能打开的（>200MB 超大文件）

用法:
  python tesseract_ocr_service.py          # 常驻，循环
  python tesseract_ocr_service.py --once   # 只处理一个
"""
import argparse, logging, os, signal, sys, time, subprocess, tempfile
from datetime import datetime
from pathlib import Path

os.environ.setdefault("REVIEW_EMBED_BACKEND", "remote")
os.environ["PATH"] = r"C:\Program Files\Tesseract-OCR" + os.pathsep + os.environ.get("PATH", "")

LOG_DIR = Path(r"F:\literature-workflow-data\logs")
LOG_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "tesseract_ocr_service.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)

_shutdown = False
def _on_signal(signum, frame):
    global _shutdown
    logging.warning("收到退出信号，完成当前页后退出...")
    _shutdown = True
signal.signal(signal.SIGINT, _on_signal)
signal.signal(signal.SIGTERM, _on_signal)


def ocr_page(pix, tmpdir: str) -> str:
    """渲染一页并 OCR，返回文本。"""
    img_path = os.path.join(tmpdir, "page.png")
    pix.save(img_path)
    r = subprocess.run(
        ["tesseract", img_path, "stdout", "-l", "chi_sim", "--psm", "3"],
        capture_output=True, text=True, timeout=120,
    )
    os.remove(img_path)
    return r.stdout.strip()


def process_pdf(pdf_path: str, output_dir: str) -> dict:
    os.makedirs(output_dir, exist_ok=True)
    full_md = os.path.join(output_dir, "full.md")
    import fitz

    try:
        doc = fitz.open(pdf_path)
        total = len(doc)
    except Exception as e:
        return {"ok": False, "error": f"无法打开: {e}"}

    # 断点续跑：检查已处理的页数
    start_page = 0
    if os.path.exists(full_md):
        # 数一下已有多少页标记
        existing = Path(full_md).read_text(encoding="utf-8")
        markers = existing.count("\n\n<!-- page ")
        start_page = markers
        if start_page >= total:
            doc.close()
            return {"ok": True, "pages": total, "hanzi": sum(1 for c in existing if '\u4e00' <= c <= '\u9fff'), "md_chars": len(existing)}

    tmpdir = tempfile.mkdtemp(prefix="tess_")
    buf = []
    if start_page > 0:
        buf.append(Path(full_md).read_text(encoding="utf-8"))

    hanzi = 0
    try:
        for i in range(start_page, total):
            if _shutdown:
                break
            page = doc[i]
            # 渲染（150 dpi 平衡速度与质量）
            pix = page.get_pixmap(dpi=150)
            text = ocr_page(pix, tmpdir)
            buf.append(f"\n\n<!-- page {i+1} -->\n\n{text}")
            hanzi += sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
            # 每 10 页增量写盘
            if (i + 1) % 10 == 0:
                Path(full_md).write_text("".join(buf), encoding="utf-8")
                logging.info(f"  {i+1}/{total} 页 ({hanzi}hanzi)")
    finally:
        doc.close()
        # 最终写盘
        final_text = "".join(buf)
        Path(full_md).write_text(final_text, encoding="utf-8")
        import shutil
        shutil.rmtree(tmpdir, ignore_errors=True)

    if _shutdown:
        return {"ok": False, "error": "中断(部分完成)"}
    return {"ok": True, "pages": total, "hanzi": hanzi, "md_chars": len(final_text)}


def run_service(once: bool = False):
    from mineru_queue import OUTPUT_ROOT, ensure_schema, _conn

    ensure_schema()

    # 只处理 fitz 可开的超大文件（>200MB），损坏的跳过
    import fitz
    conn = _conn()
    rows = conn.execute("SELECT id, path FROM queue WHERE status='failed'").fetchall()
    conn.close()

    processable = []
    for job_id, path in rows:
        try:
            if not os.path.exists(path):
                continue
            if os.path.getsize(path) <= 200 * 1024 * 1024:
                continue  # 只处理超大文件
            doc = fitz.open(path)
            pages = len(doc)
            doc.close()
            if pages > 0:
                processable.append((job_id, path, pages))
        except Exception:
            continue

    logging.info(f"可 tesseract 处理的超大文件: {len(processable)}")

    done = fail = 0
    t_start = time.time()
    for job_id, pdf_path, pages in processable:
        if _shutdown:
            break
        conn = _conn()
        conn.execute("UPDATE queue SET status='processing', started_at=datetime('now','localtime') WHERE id=?", (job_id,))
        conn.commit()
        conn.close()

        out_dir = os.path.join(OUTPUT_ROOT, f"job_{job_id:06d}")
        pdf_name = os.path.basename(pdf_path)
        t0 = time.time()
        logging.info(f"[{done+fail+1}] {pdf_name[:40]} ({pages}页)...")

        result = process_pdf(pdf_path, out_dir)
        elapsed = time.time() - t0

        conn = _conn()
        if result["ok"]:
            conn.execute("UPDATE queue SET status='done', pages=?, extracted_chars=?, output_dir=?, finished_at=datetime('now','localtime') WHERE id=?",
                         (result.get("pages", 0), result.get("hanzi", 0), out_dir, job_id))
            done += 1
            logging.info(f"✅ {elapsed/60:.1f}min | {result.get('pages',0)}p | {result.get('hanzi',0)}hanzi")
        else:
            conn.execute("UPDATE queue SET status='failed', error=?, finished_at=datetime('now','localtime') WHERE id=?",
                         (f"[tesseract]{result['error'][:150]}", job_id))
            fail += 1
            logging.warning(f"❌ {elapsed:.0f}s | {result['error'][:80]}")
        conn.commit()
        conn.close()

        if once:
            break

    logging.info(f"tesseract OCR 完成: {done} ok / {fail} failed | 运行 {(time.time()-t_start)/3600:.1f}h")


def main():
    parser = argparse.ArgumentParser(description="tesseract OCR 服务（超大文件）")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    run_service(once=args.once)


if __name__ == "__main__":
    main()
