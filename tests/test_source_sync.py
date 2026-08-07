from pathlib import Path
from types import SimpleNamespace

import daemon


def test_source_import_job_only_imports_pdf_to_configured_queue(tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    (source / "ignore.md").write_text("# 不应导入", encoding="utf-8")
    (source / "a.pdf").write_bytes(b"pdf-a")
    (source / "b.pdf").write_bytes(b"pdf-b")
    data = tmp_path / "database-root"
    queue = tmp_path / "custom-queue"
    vault = tmp_path / "vault"
    settings = SimpleNamespace(
        SOURCE_LIBRARY_DIR=str(source),
        SOURCE_PDF_QUEUE_LIMIT=1,
        INPUT_PDF_DIR=str(queue),
        OBSIDIAN_VAULT_DIR=str(vault),
        DB_PATH=str(data / "batch_tracking.db"),
    )
    monkeypatch.setattr(daemon, "settings", settings)

    report = daemon.source_import_job()

    assert set(report) == {"pdf"}
    assert report["pdf"].imported == 1
    assert len(list(queue.glob("*.pdf"))) == 1
    assert not (vault / "原始资料").exists()
    assert (source / "a.pdf").exists() and (source / "b.pdf").exists()


def test_source_import_job_does_nothing_when_source_is_not_configured(monkeypatch):
    monkeypatch.setattr(daemon, "settings", SimpleNamespace(SOURCE_LIBRARY_DIR=""))

    assert daemon.source_import_job() == {}
