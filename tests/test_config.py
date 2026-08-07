"""配置与凭据校验边界：纯本地命令可启动，网络客户端在使用时才校验。"""

import pytest

import utils
from llm_router import LLMRouter, make_deepseek_client
from mineru_client import MinerUClient


_CREDENTIAL_VARS = (
    "MINERU_API_KEY",
    "DEEPSEEK_API_KEY",
    "GEMINI_API_KEY",
    "SILICONFLOW_API_KEY",
    "SILICONFLOW_API_BASE",
    "LOCAL_EMBEDDING_MODEL_PATH",
)


def _clear_credentials(monkeypatch):
    for name in _CREDENTIAL_VARS:
        monkeypatch.delenv(name, raising=False)


def test_settings_load_without_api_credentials(monkeypatch):
    """status/history/types 只读本地数据，不应被外部服务凭据挡住。"""
    _clear_credentials(monkeypatch)
    monkeypatch.setattr(utils, "_settings", None)

    settings = utils.get_settings()

    assert settings.MINERU_API_KEY == ""
    assert settings.DEEPSEEK_API_KEY == ""
    assert settings.GEMINI_API_KEY == ""
    assert settings.LOCAL_EMBEDDING_MODEL_PATH == ""


def test_source_import_settings_are_configurable(monkeypatch):
    monkeypatch.setenv("SOURCE_LIBRARY_DIR", "E:/source")
    monkeypatch.setenv("SOURCE_IMPORT_INTERVAL_MINUTES", "45")
    monkeypatch.setenv("SOURCE_DOCUMENT_BATCH_LIMIT", "25")
    monkeypatch.setenv("SOURCE_PDF_QUEUE_LIMIT", "7")
    monkeypatch.setenv("BOOK_INTAKE_ENABLED", "false")
    monkeypatch.setattr(utils, "_settings", None)

    settings = utils.get_settings()

    assert settings.SOURCE_LIBRARY_DIR == "E:/source"
    assert settings.SOURCE_IMPORT_INTERVAL_MINUTES == 45
    assert settings.SOURCE_DOCUMENT_BATCH_LIMIT == 25
    assert settings.SOURCE_PDF_QUEUE_LIMIT == 7
    assert settings.BOOK_INTAKE_ENABLED is False


def test_negative_queue_limit_is_graceful(monkeypatch):
    monkeypatch.setenv("SOURCE_PDF_QUEUE_LIMIT", "-1")
    monkeypatch.setattr(utils, "_settings", None)
    from pydantic import ValidationError
    import pytest
    # Pydantic int 字段不拒绝负数（int 没有 gt=0 约束），应静默通过并在 daemon 层 clamp 到 0。
    # 我们只校验 Settings 不崩溃即可。
    settings = utils.get_settings()
    assert settings.SOURCE_PDF_QUEUE_LIMIT == -1


def test_network_clients_validate_credentials_when_created(monkeypatch):
    _clear_credentials(monkeypatch)

    with pytest.raises(ValueError, match="MINERU_API_KEY"):
        MinerUClient("")

    with pytest.raises(ValueError, match="SILICONFLOW_API_KEY"):
        make_deepseek_client(quiet=True)


def test_gemini_is_optional_for_current_llm_route(monkeypatch):
    _clear_credentials(monkeypatch)

    router = LLMRouter(deepseek_api_key="test-only-deepseek-key")

    assert router.gemini_client is None
