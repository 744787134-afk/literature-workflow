#!/usr/bin/env python3
"""local_ocr_service.py — 本地 magic-pdf CPU OCR 处理失败的扫描件。

策略:
- 从 mineru_queue.db 取 failed 的扫描件（重新入队处理）
- 用本地 magic-pdf CPU 模式 OCR（模型加载一次）
- 输出 full.md 到 mineru_output/job_{id}/full.md（与 copy_mineru_md.py 兼容）
- 跳过损坏文件（fitz 打不开）
- 每处理完一个打印进度，写日志

用法:
  python local_ocr_service.py              # 常驻，循环处理
  python local_ocr_service.py --once       # 只处理一个
"""
import argparse, logging, os, signal, sys, time
from datetime import datetime
from pathlib import Path

os.environ.setdefault("REVIEW_EMBED_BACKEND", "remote")

LOG_DIR = Path(r"F:\literature-workflow-data\logs")
LOG_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "local_ocr_service.log", encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)

_shutdown = False
def _on_signal(signum, frame):
    global _shutdown
    logging.warning("收到退出信号，完成当前任务后退出...")
    _shutdown = True
signal.signal(signal.SIGINT, _on_signal)
signal.signal(signal.SIGTERM, _on_signal)


class LocalOCREngine:
    def __init__(self):
        t0 = time.time()
        logging.info("加载 magic-pdf 模型 (cpu)...")
        import magic_pdf.model as mc
        mc.__use_inside_model__ = True
        mc.__model_mode__ = "full"
        os.environ["MINERU_DEVICE_MODE"] = "cpu"
        from magic_pdf.tools.common import do_parse
        from magic_pdf.data.data_reader_writer import FileBasedDataReader
        self.do_parse = do_parse
        self.reader = FileBasedDataReader()
        logging.info(f"模型就绪 ({time.time()-t0:.0f}s)")

    def process(self, pdf_path: str, output_dir: str) -> dict:
        os.makedirs(output_dir, exist_ok=True)
        import fitz
        # 预检：文件大小护栏（>200MB 损坏文件直接跳过）
        size_mb = os.path.getsize(pdf_path) // 1024 // 1024
        if size_mb > 200:
            return {"ok": False, "error": f"文件过大({size_mb}MB>200MB),跳过"}
        # 预检：能否打开
        try:
            doc = fitz.open(pdf_path)
            total_pages = len(doc)
            doc.close()
        except Exception as e:
            return {"ok": False, "error": f"PDF无法打开: {e}"}

        try:
            pdf_bytes = self.reader.read(pdf_path)
            self.do_parse(
                str(output_dir),
                os.path.basename(pdf_path),
                pdf_bytes,
                [],
                "ocr",
                f_dump_md=True,
                f_dump_content_list=True,
                f_dump_middle_json=False,
                f_dump_model_json=True,
                f_dump_orig_pdf=False,
            )
            # 找生成的 markdown（可能嵌套在 pdf_name/ocr/ 下）
            md_text = ""
            for root, dirs, files in os.walk(output_dir):
                for f in files:
                    if f.endswith(".md") and not f.endswith("_model.md"):
                        fp = os.path.join(root, f)
                        md_text = Path(fp).read_text(encoding="utf-8")
                        break
                if md_text:
                    break
            if not md_text:
                return {"ok": False, "error": "未生成 markdown"}
            # 统一写成 full.md
            Path(os.path.join(output_dir, "full.md")).write_text(md_text, encoding="utf-8")
            hanzi = sum(1 for c in md_text if '\u4e00' <= c <= '\u9fff')
            return {"ok": True, "pages": total_pages, "hanzi": hanzi, "md_chars": len(md_text)}
        except Exception as e:
            import traceback
            return {"ok": False, "error": f"{e}\n{traceback.format_exc()[-300:]}"}


def run_service(once: bool = False):
    from mineru_queue import OUTPUT_ROOT, ensure_schema, _conn

    ensure_schema()

    # 把 failed 的扫描件重新入队（只处理非"永久"的，但这里都是永久标记的扫描件，全量重试）
    conn = _conn()
    # 取所有 failed 且不是"损坏"的（有路径且文件存在）
    conn.execute("""UPDATE queue SET status='pending', started_at=NULL, error=NULL
                    WHERE status='failed'""")
    conn.commit()
    conn.close()

    engine = LocalOCREngine()
    done = fail = 0
    t_start = time.time()

    while not _shutdown:
        conn = _conn()
        row = conn.execute(
            "SELECT id, path FROM queue WHERE status='pending' ORDER BY id ASC LIMIT 1"
        ).fetchone()
        if not row:
            conn.close()
            s = _conn().execute("SELECT COUNT(*) FROM queue WHERE status='done'").fetchone()[0]
            logging.info(f"队列空，完成 (done={s})")
            break
        job_id, pdf_path = row
        conn.execute("UPDATE queue SET status='processing', started_at=datetime('now','localtime') WHERE id=?", (job_id,))
        conn.commit()
        conn.close()

        out_dir = os.path.join(OUTPUT_ROOT, f"job_{job_id:06d}")
        t0 = time.time()
        pdf_name = os.path.basename(pdf_path)
        logging.info(f"[{done+fail+1}] {pdf_name[:50]}...")

        result = engine.process(pdf_path, out_dir)
        elapsed = time.time() - t0

        conn = _conn()
        if result["ok"]:
            conn.execute("UPDATE queue SET status='done', pages=?, extracted_chars=?, output_dir=?, finished_at=datetime('now','localtime') WHERE id=?",
                         (result.get("pages", 0), result.get("hanzi", 0), out_dir, job_id))
            done += 1
            logging.info(f"✅ {elapsed:.0f}s | {result.get('pages',0)}p | {result.get('hanzi',0)}hanzi")
        else:
            conn.execute("UPDATE queue SET status='failed', error=?, finished_at=datetime('now','localtime') WHERE id=?",
                         (f"[本地OCR]{result['error'][:200]}", job_id))
            fail += 1
            logging.warning(f"❌ {elapsed:.0f}s | {result['error'][:80]}")
        conn.commit()
        conn.close()

        if once:
            break

    logging.info(f"本地 OCR 完成: {done} ok / {fail} failed | 运行 {(time.time()-t_start)/3600:.1f}h")


def main():
    parser = argparse.ArgumentParser(description="本地 magic-pdf CPU OCR 服务")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    run_service(once=args.once)


if __name__ == "__main__":
    main()
