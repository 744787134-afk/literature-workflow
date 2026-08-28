#!/usr/bin/env python3
"""mineru_queue.py — MinerU 批量 PDF 处理的可恢复队列（SQLite 持久化）。

设计：
- 队列 DB: F:\\literature-workflow-data\\mineru_queue.db
- 状态流: pending → processing → done / failed
- 断点续跑：服务重启后自动从未完成的 pending 继续
- 支持多源扫描、优先级、去重（sha256）

用法：
  python mineru_queue.py scan --source "E:/..." --source "E:/..."   # 扫描PDF入队
  python mineru_queue.py stats                                       # 查看队列状态
  python mineru_queue.py retry-failed                                # 重试失败项
"""
import argparse
import hashlib
import json
import os
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

DB_PATH = r"F:\literature-workflow-data\mineru_queue.db"
OUTPUT_ROOT = r"F:\literature-workflow-data\mineru_output"

# 源目录扫描配置
DEFAULT_SOURCES = [
    r"E:\obsidian知识库-书籍版2\02_原始资料",
    r"E:\obsidian知识库-书籍版3\02_原始资料",
]


def _conn():
    c = sqlite3.connect(DB_PATH)
    c.execute("PRAGMA journal_mode=WAL")
    c.execute("PRAGMA busy_timeout=30000")
    return c


def ensure_schema():
    c = _conn()
    c.executescript("""
        CREATE TABLE IF NOT EXISTS queue (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            path        TEXT NOT NULL UNIQUE,
            sha256      TEXT,
            status      TEXT NOT NULL DEFAULT 'pending',  -- pending/processing/done/failed
            priority    INTEGER DEFAULT 0,
            pages       INTEGER,
            extracted_chars INTEGER,
            output_dir  TEXT,
            created_at  TEXT DEFAULT (datetime('now','localtime')),
            started_at  TEXT,
            finished_at TEXT,
            error       TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_queue_status ON queue(status);
        CREATE INDEX IF NOT EXISTS idx_queue_path  ON queue(path);
    """)
    c.commit()
    c.close()
    os.makedirs(OUTPUT_ROOT, exist_ok=True)


# ── 扫描入队 ────────────────────────────────────────────────────────────

def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(65536):
            h.update(chunk)
    return h.hexdigest()


def scan_sources(sources: list[str], dry_run: bool = False) -> dict:
    """扫描源目录，将 PDF 入队。返回 {added, skipped, errors}。"""
    ensure_schema()
    c = _conn()
    # 现有队列中的路径（用于去重）
    existing = set(r[0] for r in c.execute("SELECT path FROM queue").fetchall())
    added, skipped, errors = 0, 0, 0

    for src_root in sources:
        src = Path(src_root)
        if not src.is_dir():
            print(f"[WARN] 源目录不存在: {src}")
            errors += 1
            continue
        for p in src.rglob("*.pdf"):
            path_str = str(p.resolve())
            if path_str in existing:
                skipped += 1
                continue
            if dry_run:
                added += 1
                existing.add(path_str)
                continue
            try:
                h = sha256_of(path_str)
                # sha256 去重
                dup = c.execute("SELECT id FROM queue WHERE sha256=?", (h,)).fetchone()
                if dup:
                    skipped += 1
                    continue
                c.execute(
                    "INSERT INTO queue (path, sha256, status) VALUES (?,?,?)",
                    (path_str, h, "pending"),
                )
                added += 1
                existing.add(path_str)
            except Exception as e:
                print(f"[WARN] 入队失败 {p.name}: {e}", file=sys.stderr)
                errors += 1

    c.commit()
    c.close()
    return {"added": added, "skipped": skipped, "errors": errors}


# ── 消费（供 mineru_service.py 调用）───────────────────────────────────

def pop_next() -> dict | None:
    """取出一个 pending 项并标记为 processing。返回 {id, path, sha256, ...} 或 None。"""
    c = _conn()
    row = c.execute(
        "SELECT id, path, sha256 FROM queue WHERE status='pending' ORDER BY priority DESC, id ASC LIMIT 1"
    ).fetchone()
    if not row:
        c.close()
        return None
    c.execute(
        "UPDATE queue SET status='processing', started_at=datetime('now','localtime') WHERE id=?",
        (row[0],),
    )
    c.commit()
    c.close()
    return {"id": row[0], "path": row[1], "sha256": row[2]}


def mark_done(job_id: int, pages: int, chars: int, output_dir: str):
    c = _conn()
    c.execute(
        "UPDATE queue SET status='done',finished_at=datetime('now','localtime'),pages=?,extracted_chars=?,output_dir=? WHERE id=?",
        (pages, chars, output_dir, job_id),
    )
    c.commit()
    c.close()


def mark_failed(job_id: int, error: str):
    c = _conn()
    c.execute(
        "UPDATE queue SET status='failed',finished_at=datetime('now','localtime'),error=? WHERE id=?",
        (error[:500], job_id),
    )
    c.commit()
    c.close()


def reset_stale(seconds: int = 3600):
    """将卡在 processing 超过 N 秒的项重置为 pending。"""
    c = _conn()
    n = c.execute(
        "UPDATE queue SET status='pending',started_at=NULL WHERE status='processing' "
        "AND started_at < datetime('now','localtime',?)",
        (f"-{seconds} seconds",),
    ).rowcount
    c.commit()
    c.close()
    if n:
        print(f"[reset] {n} 个卡住的 processing 项已重置为 pending")


# ── 统计 ────────────────────────────────────────────────────────────────

def stats() -> dict:
    ensure_schema()
    c = _conn()
    total = c.execute("SELECT COUNT(*) FROM queue").fetchone()[0]
    by_status = dict(c.execute(
        "SELECT status, COUNT(*) FROM queue GROUP BY status"
    ).fetchall())
    done = by_status.get("done", 0)
    total_pages = c.execute("SELECT COALESCE(SUM(pages),0) FROM queue WHERE status='done'").fetchone()[0]
    total_chars = c.execute("SELECT COALESCE(SUM(extracted_chars),0) FROM queue WHERE status='done'").fetchone()[0]
    c.close()
    return {
        "total": total, "pending": by_status.get("pending", 0),
        "processing": by_status.get("processing", 0),
        "done": done, "failed": by_status.get("failed", 0),
        "total_pages": total_pages, "total_chars_hanzi": total_chars,
    }


def retry_failed():
    c = _conn()
    n = c.execute("UPDATE queue SET status='pending',error=NULL,started_at=NULL WHERE status='failed' AND error NOT LIKE '[永久]%'").rowcount
    c.commit()
    # 统计永久失败
    perm = c.execute("SELECT COUNT(*) FROM queue WHERE status='failed' AND error LIKE '[永久]%'").fetchone()[0]
    c.close()
    if n:
        print(f"{n} 个 failed 项已重置为 pending")
    if perm:
        print(f"  ({perm} 个永久失败不再重试)")


# ── CLI ──────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="MinerU 批量 PDF 可恢复队列")
    sub = parser.add_subparsers(dest="cmd")

    scan_p = sub.add_parser("scan", help="扫描源目录 PDF 入队")
    scan_p.add_argument("--source", nargs="+", default=DEFAULT_SOURCES)
    scan_p.add_argument("--dry-run", action="store_true")

    sub.add_parser("stats", help="队列统计")
    sub.add_parser("retry-failed", help="重置 failed → pending")
    sub.add_parser("reset-stale", help="重置卡住的 processing 项")

    args = parser.parse_args()
    if args.cmd == "scan":
        r = scan_sources(args.source, dry_run=args.dry_run)
        print(f"扫描完成: 新增 {r['added']}, 跳过 {r['skipped']}, 错误 {r['errors']}")
    elif args.cmd == "stats":
        s = stats()
        print(f"队列: {s['total']} 个PDF | pending={s['pending']} processing={s['processing']} done={s['done']} failed={s['failed']}")
        if s['done']:
            print(f"已完成: {s['total_pages']} 页, {s['total_chars_hanzi']} 汉字")
    elif args.cmd == "retry-failed":
        retry_failed()
    elif args.cmd == "reset-stale":
        reset_stale()
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
