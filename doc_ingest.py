"""doc_ingest.py — 文本资料（DOCX/MD/HTML/TXT 等）只读同步 + 向量化。

与 PDF 流水线互补：
- PDF      → MinerU 解析 → LLM Batch 分析 → 笔记 + 附件（papers 表）
- 文本资料  → 直接提取正文 → Obsidian 笔记 → 分块 → 嵌入（source_docs 表 + review_chunks）

原则（与 source_importer 一致）：
- 源目录保持只读，任何情况下不移动/修改/删除源文件
- 内容哈希去重（manifest 复用 source_import_manifest.json，kind='doc'）
- 幂等：重复运行只处理新增/变化的文件

用法：
    python doc_ingest.py scan   --source E:/.../02_原始资料
    python doc_ingest.py sync   --source E:/.../02_原始资料 --limit 100 --dry-run
    python doc_ingest.py sync   --source E:/.../02_原始资料 --full
"""
import argparse
import hashlib
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

# 需要提取正文的文本格式（PDF 走现有流水线，代码/杂项文件不算资料）
TEXT_EXTS = {".docx", ".doc", ".md", ".markdown", ".html", ".htm", ".txt", ".wps", ".epub"}
# 明确跳过的非资料格式
SKIP_EXTS = {".json", ".css", ".jsx", ".bat", ".tmp", ".dat", ".js", ".ts", ".xml", ".zip", ".rar", ".7z"}

_CATEGORY_RE = re.compile(r"(?:^|[/\\])分类[/\\]([^/\\]+)[/\\]")


def category_of(path: Path) -> str:
    """从源路径提取二级分类（`分类/B_操控/...` → `B_操控`）；取不到返回 '未分类'。"""
    m = _CATEGORY_RE.search(str(path))
    return m.group(1) if m else "未分类"


def sha256_of(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def safe_stem(name: str) -> str:
    """清洗文件名为合法/可读的 Obsidian 文件名。"""
    stem = Path(name).stem
    stem = re.sub(r"[\\/:*?\"<>|\r\n]+", " ", stem).strip()
    return re.sub(r"\s+", " ", stem)[:120] or "untitled"


def _pandoc_to_text(path: Path) -> str:
    """用 pandoc 提取纯文本（可处理宏文档 .docm、部分损坏 .docx、老式 .doc/.wps）。

    pandoc 失败时退回 LibreOffice (soffice --headless)，它能解部分 pandoc 打不开的容器。
    """
    import subprocess
    import tempfile
    # 1) pandoc
    try:
        proc = subprocess.run(
            ["pandoc", str(path), "-t", "plain", "--wrap=none"],
            capture_output=True, timeout=120,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.decode("utf-8", errors="replace").strip()
    except Exception:
        pass
    # 2) LibreOffice 兜底（改为转 txt 再读）
    try:
        outdir = tempfile.mkdtemp(prefix="soffice_txt_")
        proc = subprocess.run(
            ["soffice", "--headless", "--convert-to", "txt:Text", "--outdir", outdir, str(path)],
            capture_output=True, timeout=180,
        )
        # 输出 txt 是 basename 去后缀
        outfile = Path(outdir) / (path.stem + ".txt")
        if proc.returncode == 0 and outfile.exists():
            text = outfile.read_text(encoding="utf-8", errors="replace").strip()
            if text:
                return text
    except Exception:
        pass
    return ""


def extract_text(path: Path) -> str:
    """按格式提取纯文本正文。失败返回空字符串（调用方记录跳过）。

    .docx 先用 python-docx；遇到宏文档/损坏容器时它抛异常，退回 pandoc。
    """
    ext = path.suffix.lower()
    try:
        if ext in (".docx",):
            try:
                import docx
                d = docx.Document(str(path))
                parts = [p.text for p in d.paragraphs if p.text.strip()]
                for table in d.tables:
                    for row in table.rows:
                        cells = [c.text.strip() for c in row.cells if c.text.strip()]
                        if cells:
                            parts.append(" | ".join(cells))
                return "\n".join(parts).strip()
            except Exception:
                # 宏文档(.docm 内容类型)或损坏容器 → pandoc 兜底
                return _pandoc_to_text(path)
        if ext in (".md", ".markdown", ".txt"):
            return path.read_text(encoding="utf-8", errors="replace").strip()
        if ext in (".html", ".htm"):
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(path.read_text(encoding="utf-8", errors="replace"), "html.parser")
            for tag in soup(["script", "style", "nav", "footer", "header"]):
                tag.decompose()
            return soup.get_text("\n", strip=True).strip()
        if ext in (".doc", ".wps", ".epub"):
            # 老格式走 pandoc（LibreOffice 兜底由 pandoc 内部处理）
            return _pandoc_to_text(path)
    except Exception as e:
        print(f"[WARN] 提取失败 {path.name}: {e}", file=sys.stderr)
        return ""
    return ""


def _load_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}


def _write_manifest(path: Path, manifest: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    data = json.dumps(manifest, ensure_ascii=False, indent=1)
    tmp.write_text(data, encoding="utf-8")
    # Windows 上 manifest 可能被其他进程短暂占用（如 daemon 正在读），os.replace 会
    # 抛 PermissionError。重试多次，先删残留 tmp 再替换；仍失败则直接覆盖原文件。
    last_err = None
    for attempt in range(5):
        try:
            if path.exists():
                path.unlink()          # 先删目标，避免 replace 对已打开句柄失败
            tmp.replace(path)
            return
        except PermissionError as e:
            last_err = e
            import time
            time.sleep(0.3 * (attempt + 1))
    # 兜底：直接覆写（不名 tmp ），注释说明这是最后手段
    try:
        path.write_text(data, encoding="utf-8")
    except Exception:
        raise last_err or RuntimeError(f"无法写入 manifest: {path}")


# 必须排除的目录名：MinerU 解析中间产物目录，误导入会导致大量 title='full' 垃圾 doc
_EXCLUDE_DIR_PARTS = {"mineru_output", "literature-workflow-data", "_Mineru副本"}


def scan_text_docs(source_root: Path) -> list:
    """递归扫描所有文本资料文件（只读），排除 MinerU 输出目录。"""
    out = []
    for p in source_root.rglob("*"):
        if not p.is_file():
            continue
        # 跳过 MinerU 中间产物目录（full.md/docx/html、ocr/*.md 等，内容已在书籍库）
        if any(part in _EXCLUDE_DIR_PARTS for part in p.parts):
            continue
        ext = p.suffix.lower()
        if ext in TEXT_EXTS:
            out.append(p)
    return sorted(out)


def sync_docs(source_root: Path, vault_root: Path, data_root: Path,
              *, limit: int | None = None, dry_run: bool = False, batch: int = 100) -> dict:
    """只读同步文本资料并向量化。按批推进（提取→嵌入→写manifest），断点续跑。

    每处理一批就立即嵌入并落盘 manifest：进程中断后重跑只会补齐夹生批次，
    不会从头再来。返回统计 dict。
    """
    from litreview.chunker import split_markdown
    from litreview.store import VectorStore, md_hash
    from litreview.embedder import Embedder
    from llm_router import make_deepseek_client
    from utils import get_settings

    settings = get_settings()
    data_root.mkdir(parents=True, exist_ok=True)
    manifest_path = data_root / "source_import_manifest.json"
    out_root = vault_root / "原始文档"
    if not dry_run:
        out_root.mkdir(parents=True, exist_ok=True)

    EMB_BATCH = max(8, min(getattr(settings, "EMBEDDING_BATCH_SIZE", 64), 64))
    csize = getattr(settings, "BOOK_CHUNK_SIZE", 1200)
    coverlap = getattr(settings, "BOOK_CHUNK_OVERLAP", 150)

    embedder = None
    store = None
    if not dry_run:
        backend = os.getenv("REVIEW_EMBED_BACKEND", "local").lower()
        if backend == "local":
            from litreview.local_embedder import LocalEmbedder
            model_path = os.getenv("LOCAL_EMBEDDING_MODEL_PATH", "").strip()
            if not model_path:
                raise ValueError("REVIEW_EMBED_BACKEND=local 需设置 LOCAL_EMBEDDING_MODEL_PATH")
            embedder = LocalEmbedder(
                model_path, settings.EMBEDDING_DIM,
                batch_size=getattr(settings, "EMBEDDING_LOCAL_BATCH_SIZE", 8),
                threads=int(os.getenv("EMBED_THREADS", "16")),
                device=os.getenv("LOCAL_EMBEDDING_DEVICE", "auto"))
        else:
            client, _ = make_deepseek_client(quiet=True)  # 无显式 key → SiliconFlow
            embedder = Embedder(client, settings.EMBEDDING_MODEL, settings.EMBEDDING_DIM, EMB_BATCH)
        store = VectorStore(settings.DB_PATH, settings.EMBEDDING_DIM)
        store.ensure_schema()

    report = {"total": 0, "skipped": 0, "extracted": 0, "failed": 0, "embedded": 0, "chunks": 0}
    files = scan_text_docs(source_root)
    report["total"] = len(files)
    processed = 0
    embedded_this_run = 0

    # manifest 只加载一次，循环内只改内存 dict，落到 _embed_pending / 收尾统一写盘。
    # 之前对每个文件 write 一次:全量 14k 文件=上万次全量 JSON 序列化+原子替换,
    # 高频触发 Windows 文件锁竞争(PermissionError/FileNotFoundError)。
    manifest = _load_manifest(manifest_path)
    done_map = {
        k: v["sha256"] for k, v in manifest.items()
        if isinstance(v, dict) and v.get("kind") == "doc" and v.get("status") == "imported"
    }

    # 暂存本批待嵌入
    pending = []  # (chunk_ids, texts, doc_id, title, category, rel, fmt, sha, c_hash)
    manifest_dirty = False  # 提取阶段是否有改动需在收尾写盘

    for src in files:
        rel = str(src.relative_to(source_root)).replace("\\", "/")

        if rel in done_map:
            report["skipped"] += 1
            continue
        h = sha256_of(src)
        if h in set(done_map.values()):
            manifest[rel] = {"kind": "doc", "status": "imported", "sha256": h, "source": rel}
            manifest_dirty = True
            report["skipped"] += 1
            continue

        text = extract_text(src)
        if not text or len(text) < 40:
            manifest[rel] = {"kind": "doc", "status": "failed", "sha256": h, "source": rel,
                             "error": "提取后内容过短或为空"}
            manifest_dirty = True
            report["failed"] += 1
            continue

        title = safe_stem(src.name)
        category = category_of(src)
        doc_id = h
        note_md = (
            f"---\n"
            f'title: "{title}"\n'
            f"category: {category}\n"
            f"format: {src.suffix.lower().lstrip('.')}\n"
            f"source: {rel}\n"
            f"sha256: {h}\n"
            f'imported_at: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}\n'
            f"---\n\n"
            f"# {title}\n\n"
            f"{text}\n"
        )
        if not dry_run:
            dest_dir = out_root / category
            dest_dir.mkdir(parents=True, exist_ok=True)
            (dest_dir / f"{title}.md").write_text(note_md, encoding="utf-8")
        report["extracted"] += 1
        fmt = src.suffix.lower().lstrip(".")

        if dry_run:
            processed += 1
            if limit and processed >= limit:
                break
            continue

        # 分块
        try:
            chunks = split_markdown(doc_id, note_md, csize, coverlap)
            if not chunks:
                manifest[rel] = {"kind": "doc", "status": "imported", "sha256": h,
                                 "source": rel, "dest": f"原始文档/{category}/{title}.md",
                                 "category": category, "n_chunks": 0}
                manifest_dirty = True
                processed += 1
                continue
            chunk_ids = store.replace_doc_chunks(doc_id, md_hash(note_md), chunks)
            pending.append((chunk_ids, [c.content for c in chunks], doc_id,
                            title, category, rel, fmt, h, md_hash(note_md)))
        except Exception as e:
            print(f"[WARN] 分块失败 {title}: {e}", file=sys.stderr)
            report["failed"] += 1

        processed += 1
        if limit and processed >= limit:
            break

        # ── 每满一批立即嵌入（内部写 manifest）──
        if len(pending) >= batch:
            _embed_pending(pending, embedder, store, settings, report, manifest)
            pending = []

    # 收尾：嵌入剩余
    if not dry_run and pending:
        _embed_pending(pending, embedder, store, settings, report, manifest)

    # 提取阶段有改动但没走嵌入批次（如全部 failed/0chunks/纯跳过）时也落盘
    if manifest_dirty:
        _write_manifest(manifest_path, manifest)

    embedded_this_run = report["embedded"]
    return report


def _embed_pending(pending, embedder, store, settings, report, manifest: dict = None) -> None:
    """把 pending 批次批量嵌入并落库、写 manifest。

    manifest 由调用方传入（提取循环统一持有），避免这里对每个文档重新 load+write 造成文件锁竞争。
    """
    from litreview.store import md_hash
    manifest_path = Path(settings.DB_PATH).parent / "source_import_manifest.json"
    if manifest is None:
        manifest = _load_manifest(manifest_path)
    EMB_BATCH = max(8, min(getattr(settings, "EMBEDDING_BATCH_SIZE", 64), 64))
    for start in range(0, len(pending), EMB_BATCH):
        batch = pending[start:start + EMB_BATCH]
        flat_texts, flat_map = [], []
        for (_ids, ts, *_rest) in batch:
            flat_texts.extend(ts)
            flat_map.append(len(ts))
        try:
            vecs = embedder.embed_texts(flat_texts)
        except Exception as e:
            print(f"[WARN] 批量嵌入失败（{len(flat_texts)} 块）: {e}", file=sys.stderr)
            report["failed"] += 1
            continue
        idx = 0
        for bi, (chunk_ids, _ts, doc_id, title, category, rel, fmt, sha, c_hash) in enumerate(batch):
            n = flat_map[bi]
            v = vecs[idx:idx + n]
            idx += n
            try:
                store.save_embeddings(chunk_ids, v, settings.EMBEDDING_MODEL)
                store.mark_embedded(doc_id)
                store.upsert_source_doc(doc_id, title, category, rel, fmt, sha)
                report["embedded"] += 1
                report["chunks"] += n
            except Exception as e:
                print(f"[WARN] 落库失败 {title}: {e}", file=sys.stderr)
                report["failed"] += 1
                continue
            manifest[rel] = {"kind": "doc", "status": "imported", "sha256": sha,
                             "source": rel, "dest": f"原始文档/{category}/{title}.md",
                             "category": category, "n_chunks": n}
        # 每批嵌入完成统一写一次 manifest（而非每篇写一次）
        _write_manifest(manifest_path, manifest)


def main():
    from dotenv import load_dotenv
    load_dotenv()
    parser = argparse.ArgumentParser(description="只读同步文本资料（DOCX/MD/HTML/TXT）并向量化")
    parser.add_argument("action", choices=("scan", "sync"))
    parser.add_argument("--source", required=True)
    parser.add_argument("--vault", default=None)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    from utils import get_settings
    settings = get_settings()
    source_root = Path(args.source)
    vault_root = Path(args.vault) if args.vault else Path(settings.OBSIDIAN_VAULT_DIR)
    data_root = Path(os.path.dirname(settings.DB_PATH))

    if args.action == "scan":
        files = scan_text_docs(source_root)
        print(f"扫描到 {len(files)} 个文本资料文件:")
        from collections import Counter
        for ext, n in Counter(p.suffix.lower() for p in files).most_common():
            print(f"  {ext or '(无)'}: {n}")
        return

    print(f"同步文本资料: {source_root} → {vault_root / '原始文档'}")
    r = sync_docs(source_root, vault_root, data_root, limit=args.limit, dry_run=args.dry_run)
    print(f"总计 {r['total']} | 已跳过 {r['skipped']} | 提取 {r['extracted']} | "
          f"嵌入 {r['embedded']} ({r['chunks']} 块) | 失败 {r['failed']}")


if __name__ == "__main__":
    main()
