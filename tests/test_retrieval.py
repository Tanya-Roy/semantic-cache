import numpy as np
import pytest

from app.chunking import Chunk
from app.index import ChunkIndex
from app.retrieval import KeywordIndex, Retriever, fuse_rankings, tokenize


def test_text_is_split_into_lowercase_words_and_numbers():
    assert tokenize("Use `max_length=50` in Query(), OK?") == ["use", "max_length", "50", "in", "query", "ok"]


def test_a_chunk_that_contains_the_words_of_the_question_scores_highest():
    index = KeywordIndex(
        [
            "Request body: declare a Pydantic model to read the JSON body.",
            "Path parameters are declared with braces.",
            "Deploy the application with Docker.",
        ]
    )
    scores = index.scores("How do I read a JSON request body?")
    assert scores.argmax() == 0
    assert scores[2] == 0


def test_a_rare_word_counts_for_more_than_a_common_one():
    index = KeywordIndex(["the parameter", "the parameter", "the parameter", "the lifespan"])
    scores = index.scores("the lifespan")
    assert scores[3] > scores[0] > 0


def test_words_that_appear_nowhere_change_nothing():
    index = KeywordIndex(["path parameters", "query parameters"])
    assert index.scores("kafka").tolist() == [0.0, 0.0]


def test_a_long_chunk_is_not_rewarded_for_its_length():
    short = "lifespan events"
    long = "lifespan events " + "and many other words about something else " * 20
    scores = KeywordIndex([short, long]).scores("lifespan")
    assert scores[0] > scores[1]


def test_fusing_prefers_what_both_rankings_place_high():
    assert fuse_rankings([[1, 2, 3], [3, 1, 4]])[:2] == [1, 3]
    assert fuse_rankings([[5, 6]]) == [5, 6]
    assert set(fuse_rankings([[1, 2], [3]])) == {1, 2, 3}


def make_index() -> ChunkIndex:
    texts = [
        "Introduction to the guide.",
        "More general remarks.",
        "Yet more general remarks.",
        "The lifespan function runs code at startup.",
        "Closing remarks.",
        "An appendix.",
    ]
    chunks = [Chunk(f"guide.md#{n}", "guide.md", "https://example.com/", f"Guide > Part {n}", text) for n, text in enumerate(texts, 1)]
    # By meaning, the chunks are ranked 1, 2, 3, 5, 6, 4: the right one (4) comes last.
    matrix = np.array([[1, 0], [0.9, 0.1], [0.8, 0.2], [0.1, 0.9], [0.6, 0.4], [0.5, 0.5]], dtype=np.float32)
    return ChunkIndex(chunks, matrix, {"fingerprint": "docs-v1", "source_id": "test", "embedding_model": "fake"})


QUERY = np.array([1, 0], dtype=np.float32)


def ids(batch):
    return [chunk.chunk_id for chunk in batch]


def test_the_first_batch_is_the_plain_similarity_search():
    retriever = Retriever(make_index(), max_attempts=1)
    batches = list(retriever.batches("How do I run code at startup with lifespan?", QUERY, k=2))
    assert [ids(batch) for batch in batches] == [["guide.md#1", "guide.md#2"]]


def test_later_batches_also_use_the_words_and_never_repeat_a_chunk():
    retriever = Retriever(make_index(), max_attempts=3)
    batches = [ids(batch) for batch in retriever.batches("How do I run code at startup with lifespan?", QUERY, k=2)]

    assert batches[0] == ["guide.md#1", "guide.md#2"]
    # Chunk 4 is last by meaning but shares the words of the question, so it comes up next.
    assert "guide.md#4" in batches[1]
    assert len(batches) == 3
    seen = [chunk_id for batch in batches for chunk_id in batch]
    assert len(seen) == len(set(seen)) == 6


def test_batches_stop_when_nothing_is_left():
    retriever = Retriever(make_index(), max_attempts=5)
    batches = list(retriever.batches("lifespan", QUERY, k=4))
    assert [len(batch) for batch in batches] == [4, 2]


def test_at_least_one_attempt_is_required():
    with pytest.raises(ValueError, match="at least 1"):
        Retriever(make_index(), max_attempts=0)
