import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

from app.vector_index import EXACT, KINDS

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class MissingAPIKeyError(RuntimeError):
    pass


def _on_or_off(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    choices = {"on": True, "true": True, "1": True, "off": False, "false": False, "0": False}
    if value.strip().lower() not in choices:
        raise ValueError(f"Expected 'on' or 'off', got {value!r}")
    return choices[value.strip().lower()]


@dataclass(frozen=True)
class Settings:
    # repr=False keeps the key out of logs and error messages that print Settings.
    anthropic_api_key: str | None = field(default=None, repr=False)
    embedding_model: str = "all-MiniLM-L6-v2"
    # The model that compares a new question with the cached questions. None: the same
    # model as for the search in the docs. Chosen in PROJECT_LOG.md, step 17.
    cache_embedding_model: str | None = "all-mpnet-base-v2"
    llm_model: str = "claude-haiku-5-5"
    db_path: Path = PROJECT_ROOT / "data" / "semantic_cache.db"
    # At or above this similarity a cached answer is a candidate for reuse; the second check
    # then decides. The value belongs to the cache's embedding model: another model has
    # another scale. History of the value: PROJECT_LOG.md, steps 9, 11, 15 and 17.
    similarity_threshold: float = 0.80
    top_k: int = 4
    docs_source: str = "fastapi"
    docs_folder: Path | None = None
    # Ask the LLM whether a cached answer fits the new question before reusing it.
    reuse_check: bool = True
    # How many batches of 4 chunks the search may try before the answer is "not covered".
    search_attempts: int = 3
    # How many cached questions at or above the threshold may be examined for one new
    # question: when the closest is rejected, the next closest is tried.
    reuse_candidates: int = 3
    # "exact" compares with every stored vector; "hnsw" is an approximate index for large
    # numbers of vectors. See app/vector_index.py.
    vector_index: str = EXACT

    def __post_init__(self):
        if not 0.0 <= self.similarity_threshold <= 1.0:
            raise ValueError(
                f"similarity_threshold must be between 0 and 1, got {self.similarity_threshold}"
            )
        if self.search_attempts < 1:
            raise ValueError(f"search_attempts must be at least 1, got {self.search_attempts}")
        if self.reuse_candidates < 1:
            raise ValueError(f"reuse_candidates must be at least 1, got {self.reuse_candidates}")
        if self.vector_index not in KINDS:
            raise ValueError(f"vector_index must be one of {', '.join(KINDS)}, got {self.vector_index!r}")

    @property
    def separate_cache_model(self) -> str | None:
        """The cache's own embedding model, or None when the model of the search does both jobs."""
        model = self.cache_embedding_model
        return None if model in (None, self.embedding_model) else model

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        defaults = cls()
        return cls(
            anthropic_api_key=env.get("ANTHROPIC_API_KEY") or None,
            embedding_model=env.get("SEMCACHE_EMBEDDING_MODEL", defaults.embedding_model),
            cache_embedding_model=env.get("SEMCACHE_CACHE_EMBEDDING_MODEL") or defaults.cache_embedding_model,
            llm_model=env.get("SEMCACHE_LLM_MODEL", defaults.llm_model),
            db_path=Path(env.get("SEMCACHE_DB_PATH", defaults.db_path)),
            similarity_threshold=float(
                env.get("SEMCACHE_THRESHOLD", defaults.similarity_threshold)
            ),
            docs_source=env.get("SEMCACHE_DOCS_SOURCE", defaults.docs_source),
            docs_folder=Path(folder) if (folder := env.get("SEMCACHE_DOCS_FOLDER")) else None,
            reuse_check=_on_or_off(env.get("SEMCACHE_REUSE_CHECK"), defaults.reuse_check),
            search_attempts=int(env.get("SEMCACHE_SEARCH_ATTEMPTS", defaults.search_attempts)),
            reuse_candidates=int(env.get("SEMCACHE_REUSE_CANDIDATES", defaults.reuse_candidates)),
            vector_index=env.get("SEMCACHE_VECTOR_INDEX", defaults.vector_index).strip().lower(),
        )

    def require_api_key(self) -> str:
        if not self.anthropic_api_key:
            raise MissingAPIKeyError(
                "ANTHROPIC_API_KEY is not set. Set it in your shell before starting the app, "
                'for example in PowerShell: $env:ANTHROPIC_API_KEY = "your-key"'
            )
        return self.anthropic_api_key


if __name__ == "__main__":
    settings = Settings.from_env()
    print(settings)
    print("ANTHROPIC_API_KEY:", "set" if settings.anthropic_api_key else "NOT set")
