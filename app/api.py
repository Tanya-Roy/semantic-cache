import logging
from contextlib import asynccontextmanager
from dataclasses import asdict
from typing import Annotated

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, StringConstraints

from app.answering import LLMResponseError
from app.assistant import Assistant, create_assistant
from app.config import Settings

logger = logging.getLogger(__name__)

MAX_QUESTION_CHARS = 2000


class AskRequest(BaseModel):
    question: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_QUESTION_CHARS)
    ]


class CitationOut(BaseModel):
    number: int
    chunk_id: str
    heading: str
    url: str
    quote: str


class AskResponse(BaseModel):
    answer: str
    supported: bool
    citations: list[CitationOut]
    cache_hit: bool
    similarity: float | None
    matched_question: str | None
    latency_ms: float
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    saved_usd: float
    reuse_check: str | None
    search_attempts: int


class StatsResponse(BaseModel):
    requests: int
    hits: int
    misses: int
    errors: int
    hit_rate: float | None
    average_hit_latency_ms: float | None
    average_miss_latency_ms: float | None
    input_tokens: int
    output_tokens: int
    cost_usd: float
    saved_usd: float
    first_request_at: str | None
    last_request_at: str | None
    reuse_checks_passed: int
    reuse_checks_rejected: int
    reuse_checks_failed: int
    searches_repeated: int
    cache_entries: int
    threshold: float


def create_app(assistant: Assistant | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if assistant is None:
            # Show this project's log lines, including one line per request.
            logging.basicConfig(format="%(asctime)s %(message)s")
            logging.getLogger("app").setLevel(logging.INFO)
            app.state.assistant = create_assistant(Settings.from_env())
            # The model is slow on its first use; pay that at start, not on the first request.
            app.state.assistant.embedder.embed(["warm up"])
            logger.info("Ready: %d answers in the cache", len(app.state.assistant.cache))
        else:
            app.state.assistant = assistant
        yield

    app = FastAPI(title="semantic-cache", lifespan=lifespan)

    @app.post("/ask")
    def ask(body: AskRequest, request: Request) -> AskResponse:
        try:
            result = request.app.state.assistant.ask(body.question)
        except LLMResponseError as error:
            raise HTTPException(status_code=502, detail=str(error))
        except Exception as error:
            if type(error).__module__.split(".")[0] == "anthropic":
                raise HTTPException(
                    status_code=502, detail=f"The language model service failed: {type(error).__name__}"
                )
            raise
        return AskResponse(
            answer=result.answer.text,
            supported=result.answer.supported,
            citations=[CitationOut(**asdict(citation)) for citation in result.answer.citations],
            cache_hit=result.cache_hit,
            similarity=result.similarity,
            matched_question=result.matched_question,
            latency_ms=result.latency_ms,
            model=result.model,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            cost_usd=result.cost_usd,
            saved_usd=result.saved_usd,
            reuse_check=result.reuse_check,
            search_attempts=result.search_attempts,
        )

    @app.get("/stats")
    def stats(request: Request) -> StatsResponse:
        current: Assistant = request.app.state.assistant
        return StatsResponse(
            **asdict(current.request_log.stats()),
            cache_entries=len(current.cache),
            threshold=current.threshold,
        )

    return app


app = create_app()
