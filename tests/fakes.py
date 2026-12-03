"""Stand-ins for the embedding model, the LLM and the index, so tests need neither."""

import math

import numpy as np

from app.answering import Answer, Citation, Generation, LLMResponseError
from app.chunking import Chunk
from app.index import ChunkIndex


def at_angle(similarity: float) -> list[float]:
    """A direction whose cosine similarity with [1, 0] is the given number."""
    return [similarity, math.sqrt(1 - similarity**2)]


VECTORS = {
    "How do I declare a path?": [1.0, 0.0],
    "What is the way to declare a path?": at_angle(0.95),
    "How do I declare a query?": at_angle(0.80),
    "How do I deploy?": [0.0, 1.0],
}


class FakeEmbedder:
    model_name = "fake-model"

    def embed(self, texts: list[str]) -> np.ndarray:
        return np.array([VECTORS[text] for text in texts], dtype=np.float32)


class FakeAnswerer:
    model = "claude-haiku-5-5"

    def __init__(self):
        self.calls: list[tuple[str, list[Chunk]]] = []
        self.failure: Exception | None = None

    def answer(self, question: str, chunks: list[Chunk]) -> Generation:
        self.calls.append((question, chunks))
        if self.failure is not None:
            raise self.failure
        citation = Citation(1, chunks[0].chunk_id, chunks[0].heading, chunks[0].url, chunks[0].text)
        return Generation(
            answer=Answer(text=f"Answer to: {question} [1]", supported=True, citations=[citation]),
            model=self.model,
            input_tokens=1200,
            output_tokens=300,
            cost_usd=0.0003,
            sources=tuple(chunk.chunk_id for chunk in chunks),
        )


def uncited_reply_error() -> LLMResponseError:
    return LLMResponseError(
        "The model gave an answer without citing any of the sources.",
        input_tokens=1100,
        output_tokens=200,
        cost_usd=0.00021,
    )


def make_index() -> ChunkIndex:
    chunks = [
        Chunk(f"guide.md#{n}", "guide.md", f"https://example.com/#{n}", f"Guide > Part {n}", f"Text {n}.")
        for n in range(1, 7)
    ]
    matrix = np.array(
        [[1, 0], [0.9, 0.1], [0.8, 0.2], [0.7, 0.3], [0, 1], [0.1, 0.9]], dtype=np.float32
    )
    info = {"fingerprint": "docs-v1", "source_id": "test", "embedding_model": "fake-model"}
    return ChunkIndex(chunks, matrix, info)
