"""Finds the stored vectors most similar to a query vector.

Two kinds with the same methods:

- `ExactIndex` compares the query with every stored vector. It never misses, and its time
  grows with the number of vectors.
- `HNSWIndex` (the FAISS library) walks a graph that links each vector to its neighbours. Its
  time grows much more slowly, and it can miss a neighbour now and then.

Measured against each other by `python -m scripts.benchmark_vector_index`.
"""

import numpy as np

EXACT, HNSW = "exact", "hnsw"
KINDS = (EXACT, HNSW)


class ExactIndex:
    kind = EXACT

    def __init__(self):
        self._matrix: np.ndarray | None = None
        self._lengths = np.zeros(0, dtype=np.float32)
        self._count = 0

    def __len__(self) -> int:
        return self._count

    def add(self, vectors: np.ndarray) -> None:
        vectors = _as_rows(vectors)
        needed = self._count + len(vectors)
        if self._matrix is None:
            # The first batch is used as it is, without a copy: a large index that is loaded
            # in one piece then exists once in memory, not twice.
            self._matrix = vectors
        else:
            if needed > len(self._matrix):
                # Room is doubled, so adding one vector at a time does not copy everything each time.
                grown = np.empty((max(needed, 2 * len(self._matrix)), self._matrix.shape[1]), dtype=np.float32)
                grown[: self._count] = self._matrix[: self._count]
                self._matrix = grown
            self._matrix[self._count : needed] = vectors
        self._lengths = np.concatenate([self._lengths, np.linalg.norm(vectors, axis=1)])
        self._count = needed

    def scores(self, query: np.ndarray) -> np.ndarray:
        """Cosine similarity of the query with every stored vector, in the order they were added."""
        if self._count == 0:
            return np.zeros(0, dtype=np.float32)
        lengths = self._lengths * np.linalg.norm(query)
        # A vector of zeros has no direction; it gets similarity 0 instead of a division by zero.
        return (self._matrix[: self._count] @ query) / np.where(lengths == 0, 1.0, lengths)

    def search(self, query: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
        """Positions and similarities of the `k` most similar vectors, best first."""
        scores = self.scores(np.asarray(query, dtype=np.float32))
        best = _best_positions(scores, k)
        return best, scores[best]

    def clear(self) -> None:
        self.__init__()


class HNSWIndex:
    kind = HNSW

    def __init__(self, links: int = 32, build_width: int = 200, search_width: int = 64):
        # links: neighbours kept per vector. build_width and search_width: how many candidates
        # are kept in view while a vector is inserted or searched for. Higher values find
        # more of the true neighbours and take longer.
        self.links, self.build_width, self.search_width = links, build_width, search_width
        self._index = None

    def __len__(self) -> int:
        return 0 if self._index is None else self._index.ntotal

    def add(self, vectors: np.ndarray) -> None:
        vectors = _unit_length(_as_rows(vectors))
        if self._index is None:
            # Imported here so that the exact index works without the library.
            import faiss

            # With vectors of length 1, the inner product is the cosine similarity.
            self._index = faiss.IndexHNSWFlat(vectors.shape[1], self.links, faiss.METRIC_INNER_PRODUCT)
            self._index.hnsw.efConstruction = self.build_width
            self._index.hnsw.efSearch = self.search_width
        self._index.add(vectors)

    def search(self, query: np.ndarray, k: int) -> tuple[np.ndarray, np.ndarray]:
        k = min(k, len(self))
        if k <= 0:
            return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float32)
        self._index.hnsw.efSearch = max(self.search_width, k)
        scores, positions = self._index.search(_unit_length(_as_rows(query)), k)
        # The library reports -1 where the graph walk found fewer than k vectors.
        found = positions[0] >= 0
        return positions[0][found], scores[0][found]

    def clear(self) -> None:
        self._index = None


def create_vector_index(kind: str) -> ExactIndex | HNSWIndex:
    if kind == EXACT:
        return ExactIndex()
    if kind == HNSW:
        return HNSWIndex()
    raise ValueError(f"Unknown vector index {kind!r}. Use one of: {', '.join(KINDS)}")


def _as_rows(vectors: np.ndarray) -> np.ndarray:
    return np.atleast_2d(np.asarray(vectors, dtype=np.float32))


def _unit_length(rows: np.ndarray) -> np.ndarray:
    lengths = np.linalg.norm(rows, axis=1, keepdims=True)
    return rows / np.where(lengths == 0, 1.0, lengths)


def _best_positions(scores: np.ndarray, k: int) -> np.ndarray:
    """The positions of the k highest scores, best first; equal scores in the order they were added."""
    if k <= 0 or len(scores) == 0:
        return np.zeros(0, dtype=np.int64)
    if k >= len(scores):
        return np.argsort(-scores, kind="stable")
    # Sorting everything is wasteful when k is small: find the k-th score, then sort only those.
    kth = np.partition(scores, len(scores) - k)[len(scores) - k]
    above = np.flatnonzero(scores > kth)
    equal = np.flatnonzero(scores == kth)[: k - len(above)]
    chosen = np.concatenate([above, equal])
    return chosen[np.argsort(-scores[chosen], kind="stable")]
