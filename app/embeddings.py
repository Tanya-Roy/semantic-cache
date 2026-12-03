import sys

import numpy as np

from app.config import Settings


class Embedder:
    def __init__(self, model_name: str):
        self.model_name = model_name
        self._model = None

    def embed(self, texts: list[str]) -> np.ndarray:
        if self._model is None:
            # Imported here because loading the library takes several seconds,
            # and most commands and tests never embed anything.
            from sentence_transformers import SentenceTransformer

            self._model = SentenceTransformer(self.model_name)
        vectors = self._model.encode(texts, convert_to_numpy=True, show_progress_bar=False)
        return vectors.astype(np.float32)


def cosine_similarity(query: np.ndarray, matrix: np.ndarray) -> np.ndarray:
    lengths = np.linalg.norm(matrix, axis=1) * np.linalg.norm(query)
    # A vector of zeros has no direction; it gets similarity 0 instead of a division by zero.
    return (matrix @ query) / np.where(lengths == 0, 1.0, lengths)


def main(argv: list[str]) -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if len(argv) < 2:
        raise SystemExit('Usage: python -m app.embeddings "first text" "text to compare" ...')
    embedder = Embedder(Settings.from_env().embedding_model)
    vectors = embedder.embed(argv)
    scores = cosine_similarity(vectors[0], vectors[1:])
    print(f"Model: {embedder.model_name}, {vectors.shape[1]} numbers per text")
    print(f"Compared with: {argv[0]}\n")
    for score, text in sorted(zip(scores, argv[1:]), reverse=True):
        print(f"{score:6.3f}  {text}")


if __name__ == "__main__":
    main(sys.argv[1:])
