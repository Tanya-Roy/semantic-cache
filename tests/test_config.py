from pathlib import Path

import pytest

from app.config import MissingAPIKeyError, Settings


def test_defaults_when_environment_is_empty():
    settings = Settings.from_env({})
    assert settings.anthropic_api_key is None
    assert settings.similarity_threshold == 0.80
    assert settings.embedding_model == "all-MiniLM-L6-v2"
    assert settings.cache_embedding_model == settings.separate_cache_model == "all-mpnet-base-v2"
    assert settings.top_k == 4
    assert settings.db_path.name == "semantic_cache.db"
    assert settings.docs_source == "fastapi"
    assert settings.docs_folder is None
    assert settings.llm_model == "claude-haiku-5-5"


def test_values_are_read_from_the_environment():
    settings = Settings.from_env(
        {
            "ANTHROPIC_API_KEY": "secret-value",
            "SEMCACHE_THRESHOLD": "0.9",
            "SEMCACHE_DB_PATH": "other.db",
            "SEMCACHE_EMBEDDING_MODEL": "some-model",
            "SEMCACHE_DOCS_SOURCE": "folder",
            "SEMCACHE_DOCS_FOLDER": "my-docs",
            "SEMCACHE_LLM_MODEL": "claude-sonnet-5-5",
        }
    )
    assert settings.llm_model == "claude-sonnet-5-5"
    assert settings.require_api_key() == "secret-value"
    assert settings.similarity_threshold == 0.9
    assert settings.db_path == Path("other.db")
    assert settings.embedding_model == "some-model"
    assert settings.docs_source == "folder"
    assert settings.docs_folder == Path("my-docs")


def test_missing_key_only_fails_when_the_key_is_needed():
    settings = Settings.from_env({})
    with pytest.raises(MissingAPIKeyError, match="ANTHROPIC_API_KEY"):
        settings.require_api_key()


def test_empty_key_counts_as_missing():
    with pytest.raises(MissingAPIKeyError):
        Settings.from_env({"ANTHROPIC_API_KEY": ""}).require_api_key()


def test_key_never_appears_when_settings_are_printed():
    settings = Settings.from_env({"ANTHROPIC_API_KEY": "secret-value"})
    assert "secret-value" not in repr(settings)
    assert "secret-value" not in str(settings)


def test_threshold_outside_zero_to_one_is_rejected():
    with pytest.raises(ValueError, match="between 0 and 1"):
        Settings.from_env({"SEMCACHE_THRESHOLD": "85"})
