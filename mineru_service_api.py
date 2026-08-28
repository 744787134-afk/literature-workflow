#!/usr/bin/env python3
"""mineru_service_api.py — MinerU API 常驻服务 v2（永不卡住）。

策略:
- 每任务 15 分钟超时，超时就跳过
- 失败标记 failed（含错误原因），不等/不重试，第一时间跳过
- 永久失败（>200MB、损坏）标记后自动跳过
- 每 10 个打印进度，写完整日志到 mineru_api_service.log
"""
import argparse, logging, os, signal, sys, time, tempfile
from datetime import datetime, timedelta
from pathlib import Path

os.environ.setdefault("REVIEW_EMBED_BACKEND", "remote")
from dotenv import load_dotenv; load_dotenv()

_JOB_TIMEOUT = 900      # 单任务超时: 15 分钟
_MAX_DIRECT  = 200      # 直接上传页数上限
_SPLIT_PAGES = 180      # 拆分子页数
_PROGRESS_EVERY = 10    # 每 N 个打印详细进度

_shutdown = False

def _on_signal(signum, frame):
    global _shutdown
    logging.warning("收到退出信号，完成当前任务后退出...")
    _shutdown = True
signal.signal(signal.SIGINT, _on_signal)
signal.signal(signal.SIGTERM, _on_signal)


def setup_logging():
    log_dir = Path(r"F:\literature-workflow-data\logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "mineru_api_service.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )
    return log_file


def split_pdf(pdf_path: str, max_pages: int = _SPLIT_PAGES) -> list[str]:
    import fitz
    doc = fitz.open(pdf_path)
    total = len(doc)
    if total <= max_pages:
        doc.close()
        return [pdf_path]
    parts = []
    base = Path(pdf_path).stem
    tmpdir = tempfile.mkdtemp(prefix="mineru_split_")
    for start in range(0, total, max_pages):
        end = min(start + max_pages, total)
        sub = fitz.open()
        sub.insert_pdf(doc, from_page=start, to_page=end - 1)
        out = os.path.join(tmpdir, f"{base}_p{start+1}-{end}.pdf")
        sub.save(out)
        sub.close()
        parts.append(out)
    doc.close()
    return parts


def merge_markdown(md_files: list[str]) -> str:
    parts = []
    for i, f in enumerate(md_files):
        if os.path.exists(f):
            content = Path(f).read_text(encoding="utf-8")
            parts.append(f"\n<!-- 第{i+1}部分 — 页段分隔 →\n\n{content}")
    return "\n".join(parts)


class MinerUAPIEngine:
    def __init__(self):
        logging.info("初始化 MinerU API Engine...")
        from mineru_client import MinerUClient
        key = os.getenv("MINERU_API_KEY", "")
        if not key:
            logging.error("MINERU_API_KEY 未配置！")
            sys.exit(1)
        self.client = MinerUClient(key)
        logging.info("MinerU API Engine 就绪")

    def _should_skip(self, pdf_path: str) -> str | None:
        """预检: 返回 None=可处理, 字符串=跳过原因。"""
        import fitz
        size_mb = os.path.getsize(pdf_path) // 1024 // 1024
        if size_mb > 200:
            return f"文件过大({size_mb}MB>200MB限制)，永久跳过"
        try:
            doc = fitz.open(pdf_path)
            doc.close()
        except Exception as e:
            return f"PDF损坏无法打开: {e}"
        return None

    def _call_api(self, pdf_path: str, output_dir: str) -> tuple[bool, str]:
        import concurrent.futures
        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                future = ex.submit(self._call_api_inner, pdf_path, output_dir)
                return future.result(timeout=_JOB_TIMEOUT)
        except concurrent.futures.TimeoutError:
            return False, f"API调用超时({_JOB_TIMEOUT}s)"
        except Exception as e:
            return False, f"{type(e).__name__}: {str(e)[:150]}"

    def _call_api_inner(self, pdf_path: str, output_dir: str) -> tuple[bool, str]:
        try:
            result = self.client.process_pdf(pdf_path, output_dir)
            if not result or result.get("status") != "success":
                err = result.get("error", "API返回失败") if result else "API返回空"
                return False, str(err)[:200]
            md = result.get("markdown", "")
            if not md:
                return False, "API返回空markdown"
            out_md = os.path.join(output_dir, "full.md")
            Path(out_md).write_text(md, encoding="utf-8")
            return True, out_md
        except Exception as e:
            return False, f"{type(e).__name__}: {str(e)[:150]}"

    def process(self, pdf_path: str, output_dir: str) -> dict:
        os.makedirs(output_dir, exist_ok=True)
        try:
            # 预检
            skip_reason = self._should_skip(pdf_path)
            if skip_reason:
                return {"ok": False, "error": skip_reason, "permanent": True}

            import fitz
            doc = fitz.open(pdf_path)
            total_pages = len(doc)
            doc.close()

            if total_pages <= _MAX_DIRECT:
                ok, md_path = self._call_api(pdf_path, output_dir)
                if not ok:
                    return {"ok": False, "error": md_path}
                md = Path(md_path).read_text(encoding="utf-8")
            else:
                parts = split_pdf(pdf_path, _SPLIT_PAGES)
                md_parts = []
                for i, part in enumerate(parts):
                    part_dir = os.path.join(output_dir, f"part_{i:02d}")
                    os.makedirs(part_dir, exist_ok=True)
                    ok, md_path = self._call_api(part, part_dir)
                    if not ok:
                        return {"ok": False, "error": f"第{i+1}/{len(parts)}块失败: {md_path}"}
                    md_parts.append(md_path)
                md = merge_markdown(md_parts)

            out_md = os.path.join(output_dir, "full.md")
            Path(out_md).write_text(md, encoding="utf-8")
            hanzi = sum(1 for c in md if '\u4e00' <= c <= '\u9fff')
            return {"ok": True, "output_dir": output_dir, "md_chars": len(md), "hanzi": hanzi, "pages": total_pages}
        except Exception as e:
            import traceback
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}


def run_service(batch_size: int = 0, once: bool = False):
    from mineru_queue import pop_next, mark_done, mark_failed, reset_stale, stats, OUTPUT_ROOT, ensure_schema

    ensure_schema()
    reset_stale()

    engine = MinerUAPIEngine()
    done_count = fail_count = skip_count = 0
    t_start = time.time()

    logging.info(f"服务启动 — 队列: {stats()['total']} 总 | pending={stats()['pending']}")

    while not _shutdown:
        job = pop_next()
        if job is None:
            s = stats()
            logging.info(f"队列空 (done={s['done']} fail={s['failed']})，30s后重试...")
            time.sleep(30)
            continue

        pdf_path, pdf_name = job["path"], os.path.basename(job["path"])
        out_dir = os.path.join(OUTPUT_ROOT, f"api_job_{job['id']:06d}")
        os.makedirs(out_dir, exist_ok=True)

        t0 = time.time()
        result = engine.process(pdf_path, out_dir)
        elapsed = time.time() - t0

        if result["ok"]:
            mark_done(job["id"], result.get("pages", 0), result.get("hanzi", 0), out_dir)
            done_count += 1
            logging.info(f"✅ [{done_count+fail_count+skip_count}] {pdf_name[:40]} | "
                        f"{elapsed:.0f}s | {result.get('pages',0)}p | {result.get('hanzi',0)}hanzi")
        else:
            err = result.get("error", "未知")
            permanent = result.get("permanent", False)
            mark_failed(job["id"], f"{'[永久]' if permanent else ''}{err}")
            fail_count += 1
            logging.warning(f"❌ [{done_count+fail_count+skip_count}] {pdf_name[:40]} | "
                          f"{elapsed:.0f}s | {err[:100]}")

        # 进度汇报
        total_done = done_count + fail_count
        if total_done % _PROGRESS_EVERY == 0:
            s = stats()
            elapsed_total = time.time() - t_start
            rate = total_done / (elapsed_total / 3600) if elapsed_total > 0 else 0
            logging.info(f"📊 进度: {s['done']}/{s['total']} ({100*s['done']//s['total']}%) | "
                        f"成功率 {100*done_count//max(total_done,1)}% | {rate:.1f}/h | "
                        f"运行 {elapsed_total/3600:.1f}h")

        if once:
            break
        if batch_size > 0 and total_done >= batch_size:
            break

    s = stats()
    elapsed_total = time.time() - t_start
    logging.info(f"服务退出: {done_count} ok / {fail_count} failed | "
                f"运行 {elapsed_total/3600:.1f}h | "
                f"队列: done={s['done']} fail={s['failed']} pending={s['pending']}")


def main():
    parser = argparse.ArgumentParser(description="MinerU API 常驻服务 v2 (不卡)")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--batch-size", type=int, default=0)
    args = parser.parse_args()
    log_file = setup_logging()
    logging.info(f"日志文件: {log_file}")
    try:
        run_service(batch_size=args.batch_size, once=args.once)
    except KeyboardInterrupt:
        logging.info("用户中断")
    except Exception as e:
        logging.exception(f"致命错误: {e}")


if __name__ == "__main__":
    main()
