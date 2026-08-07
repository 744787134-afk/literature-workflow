"""doc_ingest 测试：扫描、分类提取、文本提取、端到端同步（dry-run 与真实小样本）。"""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from doc_ingest import category_of, extract_text, safe_stem, scan_text_docs, sync_docs


def _make_docx(path: Path, text: str) -> Path:
    import docx
    d = docx.Document()
    for para in text.split("\n"):
        d.add_paragraph(para)
    d.save(str(path))
    return path


def test_category_of_extracts_second_level(tmp_path):
    p = tmp_path / "分类" / "B_操控" / "20260324" / "x.docx"
    assert category_of(p) == "B_操控"


def test_category_of_defaults_when_missing(tmp_path):
    assert category_of(tmp_path / "a" / "b.docx") == "未分类"


def test_safe_stem_cleans_illegal_chars():
    assert safe_stem("01:06 识别*情感?操控|测试.docx") == "01 06 识别 情感 操控 测试"


def test_scan_text_docs_only_text_formats(tmp_path):
    (tmp_path / "a.docx").write_text("x", encoding="utf-8")
    (tmp_path / "b.md").write_text("x", encoding="utf-8")
    (tmp_path / "c.html").write_text("x", encoding="utf-8")
    (tmp_path / "d.pdf").write_bytes(b"%PDF")
    (tmp_path / "e.json").write_text("{}", encoding="utf-8")
    files = scan_text_docs(tmp_path)
    names = {p.name for p in files}
    assert names == {"a.docx", "b.md", "c.html"}


def test_extract_text_docx(tmp_path):
    p = _make_docx(tmp_path / "t.docx", "第一段\n第二段")
    text = extract_text(p)
    assert "第一段" in text and "第二段" in text


def test_extract_text_html(tmp_path):
    p = tmp_path / "t.html"
    p.write_text("<html><body><h1>标题</h1><p>正文内容</p><script>var x=1</script></body></html>", encoding="utf-8")
    text = extract_text(p)
    assert "标题" in text and "正文内容" in text
    assert "var x" not in text


def test_sync_docs_dry_run_creates_nothing(tmp_path, monkeypatch):
    src = tmp_path / "src"
    (src / "分类" / "B_操控").mkdir(parents=True)
    _make_docx(src / "分类" / "B_操控" / "note.docx",
               "这是一篇测试文档的内容，用于验证只读同步流程的完整链路是否正常工作。测试文字要足够长。")
    vault = tmp_path / "vault"
    data = tmp_path / "data"

    monkeypatch.setenv("DATA_ROOT", str(data))
    monkeypatch.setenv("OBSIDIAN_VAULT_DIR", str(vault))
    from utils import get_settings
    monkeypatch.setattr("utils._settings", None)
    get_settings.cache_clear() if hasattr(get_settings, "cache_clear") else None

    r = sync_docs(src, vault, data, dry_run=True)
    assert r["extracted"] == 1
    assert not (vault / "原始文档").exists()  # dry-run 不写笔记
    assert not (data / "source_import_manifest.json").exists()


def test_sync_docs_real_small(tmp_path, monkeypatch):
    src = tmp_path / "src"
    (src / "分类" / "C_创伤").mkdir(parents=True)
    _make_docx(src / "分类" / "C_创伤" / "doc1.docx", "创伤后应激障碍的治疗方法研究。这里讨论暴露疗法的有效性。" * 20)
    vault = tmp_path / "vault"
    data = tmp_path / "data"

    monkeypatch.setenv("DATA_ROOT", str(data))
    monkeypatch.setenv("OBSIDIAN_VAULT_DIR", str(vault))
    monkeypatch.setenv("DB_PATH", str(data / "test.db"))
    monkeypatch.setenv("REVIEW_EMBED_BACKEND", "remote")  # 走 fake Embedder 而非本地模型
    from utils import get_settings
    monkeypatch.setattr("utils._settings", None)
    try:
        get_settings.cache_clear()
    except AttributeError:
        pass

    # 真实同步（嵌入走本地空 client 会失败 → 用 monkeypatch 假嵌入）
    import litreview.embedder as emb_mod
    import numpy as np

    class FakeEmbedder:
        def __init__(self, *a, **k):
            pass

        def embed_texts(self, texts):
            dim = 64
            rng = np.random.RandomState(0)
            return rng.rand(len(texts), dim).astype(np.float32)

    monkeypatch.setattr(emb_mod, "Embedder", FakeEmbedder)
    monkeypatch.setattr("llm_router.make_deepseek_client", lambda quiet=False: (None, "fake"))

    r = sync_docs(src, vault, data)
    assert r["extracted"] == 1
    assert r["embedded"] == 1
    note = next((vault / "原始文档").rglob("*.md"))
    assert "C_创伤" in str(note)
    # manifest 落盘
    import json
    m = json.loads((data / "source_import_manifest.json").read_text(encoding="utf-8"))
    assert any(v.get("kind") == "doc" and v.get("status") == "imported" for v in m.values())
    # 幂等：再跑一次全部跳过
    r2 = sync_docs(src, vault, data)
    assert r2["extracted"] == 0 and r2["skipped"] == 1
