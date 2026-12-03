"""Checks whether the search finds the right page for a set of FastAPI questions.

    python -m scripts.check_retrieval             uses the stored index
    python -m scripts.check_retrieval 800 1200    re-chunks and re-embeds in memory with these limits
"""

import sys

from app.chunking import chunk_pages
from app.config import Settings
from app.embeddings import Embedder
from app.index import ChunkIndex, embedding_text, ensure_index
from app.loaders import get_loader

# Each question lists the pages (or folders) that contain its answer.
QUESTIONS = [
    ("How do I declare a path parameter with a type?", ["tutorial/path-params.md"]),
    ("How do I make a query parameter optional?", ["tutorial/query-params.md", "tutorial/query-params-str-validations.md"]),
    ("How do I read a JSON request body?", ["tutorial/body.md"]),
    ("How can I limit the length of a query string parameter?", ["tutorial/query-params-str-validations.md"]),
    ("How do I return a 404 error when an item is not found?", ["tutorial/handling-errors.md"]),
    ("How do I upload a file?", ["tutorial/request-files.md", "tutorial/request-forms-and-files.md"]),
    ("How do I receive form fields instead of JSON?", ["tutorial/request-forms.md", "tutorial/request-form-models.md"]),
    ("How do I run a task in the background after returning the response?", ["tutorial/background-tasks.md"]),
    ("How do I enable CORS?", ["tutorial/cors.md"]),
    ("How do I write tests for my application?", ["tutorial/testing.md"]),
    ("How does dependency injection work?", ["tutorial/dependencies/"]),
    ("How do I protect an endpoint with a bearer token?", ["tutorial/security/"]),
    ("How do I split my application into multiple files?", ["tutorial/bigger-applications.md"]),
    ("How do I change the status code of a response?", ["tutorial/response-status-code.md", "advanced/response-change-status-code.md", "advanced/additional-status-codes.md"]),
    ("How do I serve static files?", ["tutorial/static-files.md"]),
    ("How do I create a WebSocket endpoint?", ["advanced/websockets.md"]),
    ("How do I run code when the application starts and stops?", ["advanced/events.md"]),
    ("How do I deploy my app in a Docker container?", ["deployment/docker.md"]),
    ("When should I use async def instead of def?", ["async.md"]),
    ("How do I add a middleware?", ["tutorial/middleware.md", "advanced/middleware.md"]),
    ("How do I read a cookie from the request?", ["tutorial/cookie-params.md", "tutorial/cookie-param-models.md"]),
    ("How do I read a request header?", ["tutorial/header-params.md", "tutorial/header-param-models.md"]),
    ("How do I hide a field like a password from the response?", ["tutorial/response-model.md", "tutorial/extra-models.md"]),
    ("How do I read settings from environment variables?", ["advanced/settings.md", "environment-variables.md"]),
]


def check(index: ChunkIndex, embedder: Embedder, k: int, label: str) -> None:
    vectors = embedder.embed([question for question, _ in QUESTIONS])
    first_place = top_k = 0
    print(f"\n{label}: {len(index.chunks)} chunks")
    for (question, expected), vector in zip(QUESTIONS, vectors):
        results = index.search(vector, k)
        correct = [
            rank
            for rank, result in enumerate(results, start=1)
            if any(result.chunk.page_path.startswith(page) for page in expected)
        ]
        first_place += correct[:1] == [1]
        top_k += bool(correct)
        place = str(correct[0]) if correct else "-"
        print(f"  {place}  {results[0].score:.3f}  {question}  ->  {results[0].chunk.chunk_id}")
    total = len(QUESTIONS)
    print(f"  right page in first place: {first_place}/{total}, in the top {k}: {top_k}/{total}")


def main(argv: list[str]) -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    settings = Settings.from_env()
    embedder = Embedder(settings.embedding_model)
    if not argv:
        check(ensure_index(settings, embedder), embedder, settings.top_k, "stored index")
        return
    pages = get_loader(settings).load_pages()
    for max_chars in map(int, argv):
        chunks = chunk_pages(pages, max_chars)
        matrix = embedder.embed([embedding_text(chunk) for chunk in chunks])
        info = {"fingerprint": "", "source_id": "", "embedding_model": embedder.model_name}
        check(ChunkIndex(chunks, matrix, info), embedder, settings.top_k, f"limit {max_chars}")


if __name__ == "__main__":
    main(sys.argv[1:])
