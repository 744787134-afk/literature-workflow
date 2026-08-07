"""递归、只读地把混合资料库导入 literature-workflow。

- PDF/EPUB 仅复制到项目的暂存队列，原文件永不移动。
- Markdown/TXT/HTML/DOCX 转成 Obsidian 可读 Markdown，并保留相对目录。
- manifest 记录已导入版本，避免流水线归档暂存文件后又被重复排队。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Iterable

DOCUMENT_EXTENSIONS = {".md", ".txt", ".html", ".htm", ".mhtml", ".docx", ".docm"}
PDF_EXTENSIONS = {".pdf"}
BOOK_EXTENSIONS = {".epub"}
DOCUMENT_IMPORTER_VERSION = 2


@dataclass(frozen=True)
class SourceItem:
    source: Path
    relative: Path
    kind: str


@dataclass
class Inventory:
    items: list[SourceItem]
    counts: dict[str, int]


@dataclass(frozen=True)
class PlanItem:
    source: Path
    relative: Path
    destination: Path
    kind: str


@dataclass
class ImportReport:
    planned: int = 0
    imported: int = 0
    skipped: int = 0
    failed: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "planned": self.planned,
            "imported": self.imported,
            "skipped": self.skipped,
            "failed": self.failed,
            "errors": self.errors,
        }


def _kind_for(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in DOCUMENT_EXTENSIONS:
        return "document"
    if ext in PDF_EXTENSIONS:
        return "pdf"
    if ext in BOOK_EXTENSIONS:
        return "book"
    return "unsupported"


def scan_source(source_root: str | Path) -> Inventory:
    root = Path(source_root).resolve()
    if not root.is_dir():
        raise NotADirectoryError(root)
    items: list[SourceItem] = []
    counts: Counter[str] = Counter()
    for path in sorted(root.rglob("*"), key=lambda p: str(p).casefold()):
        if not path.is_file() or path.name.startswith("~$"):
            continue
        kind = _kind_for(path)
        items.append(SourceItem(path, path.relative_to(root), kind))
        counts[kind] += 1
    return Inventory(items, dict(counts))


def _queue_name(relative: Path) -> str:
    token = hashlib.sha256(relative.as_posix().encode("utf-8")).hexdigest()[:12]
    return f"{token}__{relative.name}"


def build_plan(source_root: str | Path, vault_root: str | Path, data_root: str | Path) -> list[PlanItem]:
    source = Path(source_root).resolve()
    vault = Path(vault_root).resolve()
    data = Path(data_root).resolve()
    inventory = scan_source(source).items
    document_targets: Counter[str] = Counter()
    for item in inventory:
        if item.kind == "document":
            relative_md = item.relative if item.source.suffix.lower() == ".md" else item.relative.with_suffix(".md")
            document_targets[relative_md.as_posix().casefold()] += 1
    plan: list[PlanItem] = []
    for item in inventory:
        if item.kind == "document":
            relative_md = item.relative if item.source.suffix.lower() == ".md" else item.relative.with_suffix(".md")
            if document_targets[relative_md.as_posix().casefold()] > 1 and item.source.suffix.lower() != ".md":
                token = hashlib.sha256(item.relative.as_posix().encode("utf-8")).hexdigest()[:8]
                ext = item.source.suffix.lower().lstrip(".") or "file"
                relative_md = relative_md.with_name(f"{relative_md.stem}__{ext}_{token}.md")
            destination = vault / "原始资料" / relative_md
        elif item.kind == "pdf":
            destination = data / "input_pdfs" / _queue_name(item.relative)
        elif item.kind == "book":
            destination = data / "input_books" / _queue_name(item.relative)
        else:
            continue
        plan.append(PlanItem(item.source, item.relative, destination, item.kind))
    return plan


def _fingerprint(path: Path) -> dict:
    stat = path.stat()
    return {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns}


def _content_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _source_category(relative: Path) -> str:
    parents = relative.parts[:-1]
    if len(parents) >= 2 and parents[0] == "分类":
        return parents[1]
    return parents[0] if parents else "未分类"


def _load_manifest(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return data
        # 文件存在但结构异常（非 dict）→ 备份并告警
        _backup_corrupted(path)
        return {}
    except (FileNotFoundError, OSError):
        return {}
    except json.JSONDecodeError:
        _backup_corrupted(path)
        return {}


def _backup_corrupted(path: Path) -> None:
    """将损坏的 manifest 移动到带时间戳的备份文件，防止静默丢弃所有已导入记录。"""
    try:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        bak = path.with_suffix(f".json.bak-{ts}")
        path.rename(bak)
        print(f"[WARNING] manifest 已损坏，已备份至 {bak}。本轮将从空清单开始，"
              f"可能导致已处理文件被重新排队（仅一次）。", file=__import__('sys').stderr)
    except Exception:
        pass


def _write_manifest(path: Path, manifest: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def get_import_metadata(queue_path: str | Path, data_root: str | Path) -> dict:
    """按暂存/归档文件名读取源文件标题与二级分类。"""
    queue_name = Path(queue_path).name.casefold()
    manifest = _load_manifest(Path(data_root) / "source_import_manifest.json")
    for record in manifest.values():
        if not isinstance(record, dict):
            continue
        recorded_name = str(record.get("queue_name") or Path(record.get("destination", "")).name).casefold()
        if recorded_name == queue_name:
            return record
    return {}


def _pandoc_convert(source: Path, destination: Path) -> None:
    pandoc = shutil.which("pandoc")
    if not pandoc:
        raise RuntimeError("未找到 pandoc，无法转换 DOCX/HTML")
    destination.parent.mkdir(parents=True, exist_ok=True)
    media_relative = Path("assets") / destination.stem
    media_dir = destination.parent / media_relative
    media_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(suffix=".md", delete=False, dir=destination.parent) as handle:
        temp_path = Path(handle.name)
    try:
        proc = subprocess.run(
            [pandoc, str(source), "-t", "gfm", f"--extract-media={media_relative.as_posix()}",
             "-o", str(temp_path)],
            capture_output=True,
            cwd=destination.parent,
            timeout=600,
        )
        if proc.returncode != 0:
            error = proc.stderr.decode("utf-8", "ignore").strip()
            raise RuntimeError(f"pandoc 转换失败: {error[:500]}")
        os.replace(temp_path, destination)
    finally:
        temp_path.unlink(missing_ok=True)


def _import_one(item: PlanItem) -> None:
    item.destination.parent.mkdir(parents=True, exist_ok=True)
    ext = item.source.suffix.lower()
    if item.kind in {"pdf", "book"} or ext == ".md":
        # 先写临时文件再原子 rename，防止并发消费者读到不完整副本
        import tempfile
        tmp = tempfile.NamedTemporaryFile(delete=False, dir=item.destination.parent, suffix=ext)
        try:
            with item.source.open("rb") as src:
                shutil.copyfileobj(src, tmp)
            tmp.close()
            os.replace(tmp.name, item.destination)
        except Exception:
            Path(tmp.name).unlink(missing_ok=True)
            raise
    elif ext == ".txt":
        text = item.source.read_text(encoding="utf-8", errors="replace")
        item.destination.write_text(text, encoding="utf-8")
    else:
        _pandoc_convert(item.source, item.destination)


def import_sources(
    source_root: str | Path,
    vault_root: str | Path,
    data_root: str | Path,
    *,
    kinds: set[str] | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    pdf_queue_dir: str | Path | None = None,
) -> ImportReport:
    source = Path(source_root).resolve()
    vault = Path(vault_root).resolve()
    data = Path(data_root).resolve()
    pdf_queue = Path(pdf_queue_dir).resolve() if pdf_queue_dir else data / "input_pdfs"
    if source == vault or source == data:
        raise ValueError("源资料目录不能与输出目录相同")
    if vault.is_relative_to(source) or data.is_relative_to(source):
        raise ValueError("输出目录不能位于源资料目录内部")

    selected = [p for p in build_plan(source, vault, data) if kinds is None or p.kind in kinds]
    if dry_run:
        planned = selected if limit is None else selected[: max(0, limit)]
        return ImportReport(planned=len(planned))

    report = ImportReport()
    manifest_path = data / "source_import_manifest.json"
    manifest = _load_manifest(manifest_path)
    attempted = 0
    source_id = hashlib.sha256(str(source).casefold().encode("utf-8")).hexdigest()[:12]
    content_index = {
        record.get("content_sha256"): key
        for key, record in manifest.items()
        if isinstance(record, dict) and record.get("kind") == "pdf" and record.get("content_sha256")
    }
    for item in selected:
        legacy_key = item.relative.as_posix()
        key = f"{source_id}:{legacy_key}"
        fingerprint = _fingerprint(item.source)
        if item.kind == "document":
            fingerprint["importer_version"] = DOCUMENT_IMPORTER_VERSION
        previous = manifest.get(key) or manifest.get(legacy_key, {})
        content_sha256 = _content_sha256(item.source) if item.kind == "pdf" else ""
        category = _source_category(item.relative)
        queue_name = f"{content_sha256[:12]}__{item.source.name}" if content_sha256 else item.destination.name
        if content_sha256:
            item = replace(item, destination=pdf_queue / queue_name)
        unchanged = previous.get("fingerprint") == fingerprint
        same_destination = (
            previous.get("status") == "failed"
            or previous.get("destination") == str(item.destination)
        )
        if unchanged and (same_destination or item.kind == "pdf"):
            if item.kind == "pdf" and not previous.get("content_sha256"):
                previous.update({
                    "content_sha256": content_sha256,
                    "category": category,
                    "source_title": item.source.stem,
                    "source_relative": item.relative.as_posix(),
                    "queue_name": Path(previous.get("destination", item.destination)).name,
                })
                manifest[key] = previous
                manifest.pop(legacy_key, None)
                content_index[content_sha256] = key
                _write_manifest(manifest_path, manifest)
            report.skipped += 1
            continue
        duplicate_of = content_index.get(content_sha256) if content_sha256 else None
        if duplicate_of and duplicate_of != key:
            manifest[key] = {
                "fingerprint": fingerprint,
                "kind": item.kind,
                "status": "duplicate",
                "content_sha256": content_sha256,
                "duplicate_of": duplicate_of,
                "category": category,
                "source_title": item.source.stem,
                "source_relative": item.relative.as_posix(),
                "imported_at": datetime.now().isoformat(timespec="seconds"),
            }
            manifest.pop(legacy_key, None)
            _write_manifest(manifest_path, manifest)
            report.skipped += 1
            continue
        if limit is not None and attempted >= max(0, limit):
            break
        attempted += 1
        report.planned += 1
        try:
            _import_one(item)
            manifest[key] = {
                "fingerprint": fingerprint,
                "kind": item.kind,
                "status": "imported",
                "destination": str(item.destination),
                "content_sha256": content_sha256 or None,
                "category": category,
                "source_title": item.source.stem,
                "source_relative": item.relative.as_posix(),
                "queue_name": item.destination.name,
                "imported_at": datetime.now().isoformat(timespec="seconds"),
            }
            manifest.pop(legacy_key, None)
            if content_sha256:
                content_index[content_sha256] = key
            _write_manifest(manifest_path, manifest)
            report.imported += 1
        except Exception as exc:
            report.failed += 1
            report.errors.append(f"{item.relative}: {exc}")
            manifest[key] = {
                "fingerprint": fingerprint,
                "kind": item.kind,
                "status": "failed",
                "error": str(exc)[:1000],
                "imported_at": datetime.now().isoformat(timespec="seconds"),
            }
            _write_manifest(manifest_path, manifest)
    return report


def _parse_kinds(raw: str) -> set[str]:
    kinds = {part.strip() for part in raw.split(",") if part.strip()}
    allowed = {"document", "pdf", "book"}
    unknown = kinds - allowed
    if unknown:
        raise argparse.ArgumentTypeError(f"未知类型: {', '.join(sorted(unknown))}")
    return kinds


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="只读导入资料库中的 PDF（其它格式默认跳过）")
    parser.add_argument("action", choices=("scan", "import"))
    parser.add_argument("--source", required=True)
    parser.add_argument("--vault")
    parser.add_argument("--data-root")
    parser.add_argument("--kinds", type=_parse_kinds, default={"pdf"})
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.action == "scan":
        inventory = scan_source(args.source)
        print(json.dumps({"counts": inventory.counts, "total": len(inventory.items)}, ensure_ascii=False, indent=2))
        return 0
    if not args.vault or not args.data_root:
        parser.error("import 需要 --vault 和 --data-root")
    report = import_sources(
        args.source,
        args.vault,
        args.data_root,
        kinds=args.kinds,
        limit=args.limit,
        dry_run=args.dry_run,
    )
    print(json.dumps(report.as_dict(), ensure_ascii=False, indent=2))
    return 1 if report.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
