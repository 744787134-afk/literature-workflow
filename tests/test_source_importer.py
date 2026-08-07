"""只读源资料导入器：递归扫描、保留目录结构、绝不移动原文件。"""
import base64
from pathlib import Path

import pytest

from source_importer import build_plan, get_import_metadata, import_sources, scan_source


def test_scan_source_recurses_and_groups_supported_files(tmp_path):
    source = tmp_path / "source"
    (source / "分类" / "A").mkdir(parents=True)
    (source / "分类" / "A" / "paper.pdf").write_bytes(b"pdf")
    (source / "分类" / "A" / "note.docx").write_bytes(b"docx")
    (source / "分类" / "A" / "page.html").write_text("<p>x</p>", encoding="utf-8")
    (source / "分类" / "A" / "readme.md").write_text("# x", encoding="utf-8")
    (source / "分类" / "A" / "book.epub").write_bytes(b"epub")
    (source / "分类" / "A" / "ignore.tmp").write_text("x", encoding="utf-8")
    (source / "分类" / "A" / "~$draft.docx").write_bytes(b"lock")

    inventory = scan_source(source)

    assert inventory.counts == {"document": 3, "pdf": 1, "book": 1, "unsupported": 1}
    assert all("~$draft" not in str(item.source) for item in inventory.items)


def test_build_plan_preserves_relative_paths_and_uses_separate_staging(tmp_path):
    source = tmp_path / "source"
    vault = tmp_path / "vault"
    data = tmp_path / "data"
    nested = source / "分类" / "心理"
    nested.mkdir(parents=True)
    pdf = nested / "同名.pdf"
    md = nested / "笔记.md"
    epub = nested / "书.epub"
    pdf.write_bytes(b"pdf-content")
    md.write_text("# 内容", encoding="utf-8")
    epub.write_bytes(b"epub-content")

    plan = build_plan(source, vault, data)
    by_name = {item.source.name: item for item in plan}

    assert by_name["笔记.md"].destination == vault / "原始资料" / "分类" / "心理" / "笔记.md"
    assert by_name["同名.pdf"].destination.parent == data / "input_pdfs"
    assert by_name["同名.pdf"].destination.name.endswith("__同名.pdf")
    assert by_name["书.epub"].destination.parent == data / "input_books"
    assert by_name["书.epub"].destination.name.endswith("__书.epub")


def test_build_plan_avoids_markdown_destination_collisions(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "same.md").write_text("# markdown", encoding="utf-8")
    (source / "same.docx").write_bytes(b"docx")

    destinations = [
        item.destination
        for item in build_plan(source, tmp_path / "vault", tmp_path / "data")
        if item.kind == "document"
    ]

    assert len(destinations) == len(set(destinations)) == 2
    assert all(path.suffix == ".md" for path in destinations)


def test_import_markdown_is_idempotent_and_never_changes_source(tmp_path):
    source = tmp_path / "source"
    vault = tmp_path / "vault"
    data = tmp_path / "data"
    source.mkdir()
    original = source / "说明.md"
    original.write_text("# 原文", encoding="utf-8")

    first = import_sources(source, vault, data, kinds={"document"})
    second = import_sources(source, vault, data, kinds={"document"})

    assert original.read_text(encoding="utf-8") == "# 原文"
    assert (vault / "原始资料" / "说明.md").read_text(encoding="utf-8") == "# 原文"
    assert first.imported == 1
    assert second.skipped == 1


def test_destination_change_reimports_unchanged_source(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "note.md").write_text("# note", encoding="utf-8")
    data = tmp_path / "data"

    import_sources(source, tmp_path / "vault-one", data, kinds={"document"})
    report = import_sources(source, tmp_path / "vault-two", data, kinds={"document"})

    assert report.imported == 1
    assert (tmp_path / "vault-two" / "原始资料" / "note.md").exists()


def test_limit_applies_to_new_items_not_already_imported_items(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.md").write_text("# A", encoding="utf-8")
    (source / "b.md").write_text("# B", encoding="utf-8")
    vault = tmp_path / "vault"
    data = tmp_path / "data"

    first = import_sources(source, vault, data, kinds={"document"}, limit=1)
    second = import_sources(source, vault, data, kinds={"document"}, limit=1)

    assert first.imported == 1
    assert second.imported == 1
    assert (vault / "原始资料" / "a.md").exists()
    assert (vault / "原始资料" / "b.md").exists()


def test_unchanged_failed_document_does_not_starve_later_files(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.docx").write_bytes(b"not-a-valid-docx")
    (source / "b.md").write_text("# B", encoding="utf-8")
    vault = tmp_path / "vault"
    data = tmp_path / "data"

    first = import_sources(source, vault, data, kinds={"document"}, limit=1)
    second = import_sources(source, vault, data, kinds={"document"}, limit=1)

    assert first.failed == 1
    assert second.imported == 1
    assert (vault / "原始资料" / "b.md").exists()


def test_dry_run_writes_nothing(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "说明.md").write_text("# 原文", encoding="utf-8")
    vault = tmp_path / "vault"
    data = tmp_path / "data"

    report = import_sources(source, vault, data, dry_run=True)

    assert report.planned == 1
    assert not vault.exists()
    assert not data.exists()


def test_rejects_output_directory_inside_source_tree(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "note.md").write_text("# note", encoding="utf-8")

    with pytest.raises(ValueError, match="输出目录不能位于源资料目录内部"):
        import_sources(source, source / "vault", tmp_path / "data")


def test_docx_image_links_are_relative_to_obsidian_note(tmp_path):
    from docx import Document

    source = tmp_path / "source"
    source.mkdir()
    png = source / "pixel.png"
    png.write_bytes(base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
    ))
    docx_path = source / "with-image.docx"
    document = Document()
    document.add_paragraph("正文")
    document.add_picture(str(png))
    document.save(docx_path)
    vault = tmp_path / "vault"

    report = import_sources(source, vault, tmp_path / "data", kinds={"document"})
    markdown = (vault / "原始资料" / "with-image.md").read_text(encoding="utf-8")

    assert report.failed == 0
    assert "assets/with-image/" in markdown.replace("\\", "/")
    assert str(vault).replace("\\", "/") not in markdown.replace("\\", "/")


def test_pdf_import_deduplicates_content_and_records_category(tmp_path):
    source = tmp_path / "source"
    first_dir = source / "分类" / "B_操控" / "一组"
    second_dir = source / "分类" / "B_操控" / "二组"
    first_dir.mkdir(parents=True)
    second_dir.mkdir(parents=True)
    (first_dir / "原始标题.pdf").write_bytes(b"same-pdf-content")
    (second_dir / "重复副本.pdf").write_bytes(b"same-pdf-content")
    data = tmp_path / "data"

    report = import_sources(source, tmp_path / "vault", data, kinds={"pdf"}, limit=10)
    queued = list((data / "input_pdfs").glob("*.pdf"))

    assert report.imported == 1
    assert len(queued) == 1
    metadata = get_import_metadata(queued[0], data)
    assert metadata["category"] == "B_操控"
    assert metadata["source_title"] in {"原始标题", "重复副本"}
    assert metadata["content_sha256"]
