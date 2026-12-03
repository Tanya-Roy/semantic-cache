import math
import re
from collections import Counter, defaultdict
from collections.abc import Iterator

import numpy as np

from app.chunking import Chunk
from app.embeddings import cosine_similarity
from app.index import ChunkIndex, embedding_text

TOKEN = re.compile(r"[a-z0-9_]+")
# How many of the best results of each method are considered when the two are combined.
CANDIDATES = 30


def tokenize(text: str) -> list[str]:
    return TOKEN.findall(text.lower())


class KeywordIndex:
    """Scores chunks by the words they share with a question (the BM25 formula).

    A word counts for more when few chunks contain it, and a chunk is not
    rewarded for merely being long.
    """

    def __init__(self, texts: list[str], k1: float = 1.5, b: float = 0.75):
        documents = [tokenize(text) for text in texts]
        self.count = len(documents)
        self.k1, self.b = k1, b
        self.lengths = np.array([len(document) for document in documents], dtype=np.float64)
        self.average_length = float(self.lengths.mean()) if self.count else 0.0
        self.postings: dict[str, list[tuple[int, int]]] = defaultdict(list)
        for position, document in enumerate(documents):
            for word, frequency in Counter(document).items():
                self.postings[word].append((position, frequency))

    def scores(self, question: str) -> np.ndarray:
        scores = np.zeros(self.count)
        for word in set(tokenize(question)):
            found = self.postings.get(word)
            if not found:
                continue
            rarity = math.log(1 + (self.count - len(found) + 0.5) / (len(found) + 0.5))
            for position, frequency in found:
                length = 1 - self.b + self.b * self.lengths[position] / self.average_length
                scores[position] += rarity * frequency * (self.k1 + 1) / (frequency + self.k1 * length)
        return scores


def fuse_rankings(rankings: list[list[int]], k: int = 60) -> list[int]:
    """Combines several rankings into one (reciprocal rank fusion).

    Each ranking gives an item 1 / (60 + its place); the sums decide the order.
    Only the places are used, so scores on different scales can be mixed.
    """
    totals: dict[int, float] = defaultdict(float)
    for ranking in rankings:
        for place, item in enumerate(ranking, start=1):
            totals[item] += 1.0 / (k + place)
    return sorted(totals, key=lambda item: (-totals[item], item))


class Retriever:
    """Finds chunks for a question, in batches of `k`.

    The first batch is the plain similarity search. If the LLM finds no answer in
    it, the caller asks for the next batch, which also takes shared words into
    account. `max_attempts` limits how many batches are tried.
    """

    def __init__(self, index: ChunkIndex, max_attempts: int = 3):
        if max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        self.index = index
        self.max_attempts = max_attempts
        self.keywords = KeywordIndex([embedding_text(chunk) for chunk in index.chunks])

    def batches(self, question: str, vector: np.ndarray, k: int) -> Iterator[list[Chunk]]:
        similarity = cosine_similarity(vector, self.index.matrix)
        by_meaning = [int(i) for i in np.argsort(-similarity, kind="stable")[:CANDIDATES]]
        first = by_meaning[:k]
        yield [self.index.chunks[i] for i in first]

        if self.max_attempts == 1:
            return
        keyword_scores = self.keywords.scores(question)
        by_words = [int(i) for i in np.argsort(-keyword_scores, kind="stable")[:CANDIDATES] if keyword_scores[i] > 0]
        used = set(first)
        remaining = [i for i in fuse_rankings([by_meaning, by_words]) if i not in used]
        for attempt in range(1, self.max_attempts):
            batch = remaining[(attempt - 1) * k : attempt * k]
            if not batch:
                return
            yield [self.index.chunks[i] for i in batch]
