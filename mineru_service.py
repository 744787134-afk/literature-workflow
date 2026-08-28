#!/usr/bin/env python3
"""mineru_service.py — MinerU 常驻服务（模型加载一次，循环消费队列）。

特性:
- 启动时加载 magic-pdf 模型（仅一次，~15s），之后每个 PDF 只做推理
- 从 mineru_queue.db 循环取 pending 任务 → 处理 → 写输出 → 标记完成
- Ctrl+C 安全退出（当前正在处理的 PDF 回退为 pending）
- 每处理完一个 PDF 打印进度
- 支持 --once 单次模式（处理一个就退出，测试用）

用法:
  python mineru_service.py                  # 常驻模式，循环消费
  python mineru_service.py --once           # 只处理一个，测试用
  python mineru_service.py --batch-size 5   # 每5个停一下确认(默认0=不限)

配合:
  1. python mineru_queue.py scan            # 先扫描 PDF 入队
  2. python mineru_service.py               # 启动常驻服务
  3. python mineru_queue.py stats           # 随时查看进度
  4. python mineru_queue.py retry-failed    # 重试失败项
"""
import argparse
import os
import signal
import sys
import time
from pathlib import Path

os.environ.setdefault("REVIEW_EMBED_BACKEND", "remote")

# ── 全局状态（供信号处理）───────────────────────────────────────────────
_shutdown = False
_current_job = None


def _on_signal(signum, frame):
    global _shutdown
    print("\n[MinerU Service] 收到退出信号，完成当前任务后退出...")
    _shutdown = True


signal.signal(signal.SIGINT, _on_signal)
signal.signal(signal.SIGTERM, _on_signal)


# ── MinerU 引擎（单例，模型只加载一次）──────────────────────────────────

class MinerUEngine:
    def __init__(self, device: str = "cpu"):
        print(f"[MinerU Engine] 加载模型 (device={device})...")
        t0 = time.time()
        import magic_pdf.model as model_config
        model_config.__use_inside_model__ = True
        model_config.__model_mode__ = "full"
        # 强制设备模式
        os.environ["MINERU_DEVICE_MODE"] = device
        from magic_pdf.tools.common import do_parse
        from magic_pdf.data.data_reader_writer import FileBasedDataReader
        self.do_parse = do_parse
        self.reader = FileBasedDataReader()
        self.device = device
        print(f"[MinerU Engine] 模型就绪 ({time.time()-t0:.0f}s)")

    def process(self, pdf_path: str, output_dir: str) -> dict:
        """处理单个 PDF → {ok, md_chars, hanzi, pages, output_dir, error}。"""
        try:
            pdf_bytes = self.reader.read(pdf_path)
            # 限制单次 GPU 推理页面数（防 OOM），超大 PDF 分批处理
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
                end_page_id=50,  # GPU 每次最多 50 页，防 OOM
            )
            # 统计输出
            result = {"ok": True, "output_dir": output_dir}
            pdf_name = os.path.basename(pdf_path)
            nested = os.path.join(output_dir, pdf_name, "ocr")
            if os.path.isdir(nested):
                for fn in os.listdir(nested):
                    fp = os.path.join(nested, fn)
                    if fn.endswith(".md"):
                        md = open(fp, encoding="utf-8").read()
                        result["md_chars"] = len(md)
                        result["hanzi"] = sum(1 for c in md if '\u4e00' <= c <= '\u9fff')
                    elif fn.endswith("_model.json"):
                        import json
                        m = json.load(open(fp, "rb"))
                        result["pages"] = len(m) if isinstance(m, list) else m.get("pages", 0)
            return result
        except Exception as e:
            import traceback
            return {"ok": False, "error": f"{e}\n{traceback.format_exc()[-300:]}"}


# ── 主循环 ──────────────────────────────────────────────────────────────

def run_service(batch_size: int = 0, once: bool = False):
    from mineru_queue import pop_next, mark_done, mark_failed, reset_stale, stats, OUTPUT_ROOT, ensure_schema

    ensure_schema()
    reset_stale()  # 清理上次异常中断卡住的 processing

    engine = MinerUEngine(device="cpu")
    global _current_job

    done_count, fail_count = 0, 0
    last_stats_time = time.time()

    while not _shutdown:
        job = pop_next()
        if job is None:
            s = stats()
            print(f"[MinerU Service] 队列已空 (done={s['done']} failed={s['failed']} pending={s['pending']})，等待新任务...")
            time.sleep(30)
            continue

        _current_job = job
        pdf_path = job["path"]
        pdf_name = os.path.basename(pdf_path)
        out_dir = os.path.join(OUTPUT_ROOT, f"job_{job['id']:06d}")
        os.makedirs(out_dir, exist_ok=True)

        t0 = time.time()
        print(f"[{done_count+fail_count+1}] {pdf_name[:60]}...", end=" ", flush=True)
        result = engine.process(pdf_path, out_dir)
        elapsed = time.time() - t0

        if result["ok"]:
            pages = result.get("pages", 0)
            hanzi = result.get("hanzi", 0)
            mark_done(job["id"], pages, hanzi, out_dir)
            done_count += 1
            print(f"✅ {elapsed:.0f}s | {pages}p | {hanzi}汉字")
        else:
            mark_failed(job["id"], result["error"])
            fail_count += 1
            print(f"❌ {elapsed:.0f}s | {result['error'][:80]}")

        _current_job = None

        if once:
            break
        if batch_size > 0 and (done_count + fail_count) >= batch_size:
            print(f"[MinerU Service] 批次完成 ({done_count} ok / {fail_count} failed)，退出")
            break

    # 退出前回退未完成的 job
    if _current_job:
        print(f"[MinerU Service] 回退当前任务 {_current_job['id']} → pending")
        from mineru_queue import _conn
        c = _conn()
        c.execute("UPDATE queue SET status='pending',started_at=NULL WHERE id=?", (_current_job["id"],))
        c.commit()
        c.close()

    s = stats()
    print(f"\n[MinerU Service] 退出。本轮: {done_count} ok / {fail_count} failed")
    print(f"  队列总计: {s['total']} | done={s['done']} failed={s['failed']} pending={s['pending']}")


# ── CLI ──────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="MinerU 常驻服务")
    parser.add_argument("--once", action="store_true", help="只处理一个任务后退出")
    parser.add_argument("--batch-size", type=int, default=0, help="处理 N 个后退出 (0=无限)")
    args = parser.parse_args()
    run_service(batch_size=args.batch_size, once=args.once)


if __name__ == "__main__":
    main()
