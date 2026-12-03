# semantic-cache

A semantic cache that reduces LLM API calls for a RAG assistant, built and
evaluated on the FastAPI documentation.

When a question means the same as one that was answered before, the stored
answer is returned and the LLM is not asked again. Otherwise the assistant
searches the docs, asks the LLM for an answer with citations, and stores it.

Everything here was built step by step, and every step is written up in
[PROJECT_LOG.md](PROJECT_LOG.md): what was built, why, what went wrong, and
what is still weak. This README is the short version.

## How a question is handled

1. The question is embedded with a local sentence-transformers model
   (`all-MiniLM-L6-v2`).
2. The cache is searched for the most similar earlier question (cosine
   similarity in NumPy; entries in SQLite).
3. If the similarity is at or above the threshold (0.85), a second check asks
   the LLM whether the earlier answer really fits the new question. If yes,
   the stored answer is returned: a **hit**.
4. Otherwise it is a **miss**: the 4 most relevant chunks of the docs are
   retrieved and sent to the LLM (`claude-haiku-5-5`) with the question.
5. The answer must cite its sources, with a word-for-word quote from each one
   that the code verifies. If the 4 chunks do not contain the answer, the
   search tries further chunks before the reply is "the docs do not cover
   this".
6. Question, embedding and answer are stored in the cache. Every request is
   logged with hit or miss, latency, tokens and estimated cost.

## Results

All numbers come from replaying 100 questions about FastAPI: 45 new
questions, 40 paraphrases of earlier ones, and 15 "lookalikes" that are
worded like an earlier question but need a different answer.

**With the threshold alone** (no second check), no value was both useful and
safe:

| Threshold | Hit rate | Wrong reuses | Share of hits that are wrong | Paraphrase hits that are still correct |
| --- | --- | --- | --- | --- |
| 0.80 | 21% | 4 | 19% | 14 of 18 |
| 0.85 | 16% | 4 | 25% | 9 of 13 |
| 0.90 | 9% | 1 | 11% | 7 of 9 |
| 0.95 | 3% | 1 | 33% | 1 of 3 |

The embedding model scores "How can I make a query parameter not required?"
against "How do I make a query parameter required?" at 0.964, above every
threshold tested.

**With the second check,** wrong reuses disappeared in this test:

| Threshold | Hits | Correct | Wrong |
| --- | --- | --- | --- |
| 0.90 | 8 | 8 | 0 |
| 0.85 (default) | 12 | 12 | 0 |
| 0.80 | 17 | 17 | 0 |
| 0.70 | 25 | 25 | 0 |

**The full system before and after the three safeguards** (second check,
search that looks further, quote check), at threshold 0.90:

| Measure | Before | After |
| --- | --- | --- |
| Wrong reuses | 1 of 9 hits | 0 of 8 hits |
| "Not covered" although the docs cover it | 9 questions | 1 question |
| Answers with a statement the sources do not back up | 12% | 6% |
| Citations with a quote found in the source | not checked | 196 of 196 |
| Average time of a hit | 21 ms | 1,357 ms |
| Average time of a miss | 1,909 ms | 2,763 ms |
| Cost of the 100 questions | $0.0235 | $0.0375 |

The safeguards make the answers more trustworthy and the system slower and
about 60% more expensive. A hit is now about twice as fast as a miss; without
the second check it was 90 times faster.

## What these results do not show

- The questions and their labels were written by the same person who built
  the system, and 100 questions are few. Most shares rest on 3 to 25 hits.
- The second check was tested on the questions it was designed around, not on
  new ones.
- Only the FastAPI documentation was used. Another documentation set needs
  its own loader and its own measurement of the threshold.
- "Unsupported statements" were found by a second LLM call with the same
  model, and reviewed by the author.
- With `claude-haiku-5-5` one call costs a fraction of a cent, so the money
  saved is tiny. The whole project cost about $0.33 in API calls.

The full list of weaknesses, per step, is in the log.

## Setup

Requires Python 3.10 or newer and an Anthropic API key. The commands are for
Windows PowerShell; on macOS or Linux use `.venv/bin/python` in place of
`.venv\Scripts\python.exe`.

```powershell
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Save the key as an environment variable. It is never written to a file:

```powershell
[Environment]::SetEnvironmentVariable('ANTHROPIC_API_KEY', 'your-key', 'User')
```

Open a new terminal afterwards. Then build the index, which downloads the
FastAPI docs (release 0.165.0) and embeds 1,534 chunks. This takes a few
minutes once:

```powershell
.venv\Scripts\python.exe -m app.index
```

## Usage

Run the API (ready after about 45 seconds, when it prints
`Application startup complete`):

```powershell
.venv\Scripts\python.exe -m uvicorn app.api:app --port 8000
```

Then open `http://127.0.0.1:8000/docs`, or:

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/ask -ContentType "application/json" -Body '{"question": "How do I enable CORS?"}'
Invoke-RestMethod http://127.0.0.1:8000/stats
```

Other commands:

| Command (after `.venv\Scripts\python.exe`) | What it does |
| --- | --- |
| `-m app.assistant "question one" "question two"` | asks questions through the cache from the command line |
| `-m app.cache` / `-m app.cache clear` | lists or empties the cache |
| `-m app.request_log` | the last 20 requests and the totals |
| `-m scripts.replay --dry-run` | replays the 100 questions without LLM answers: hits and misses only, free |
| `-m scripts.replay` | the real replay (about $0.04) |
| `-m scripts.compare_thresholds` | the comparison of the four thresholds, from stored result files |
| `-m scripts.check_faithfulness` | checks stored answers against their sources (about $0.04) |
| `-m pytest` | 207 tests, no network and no key needed |

The server has no password and no request limit. Keep it on `127.0.0.1`.

## Settings

| Environment variable | Default | Meaning |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | none | required for LLM calls |
| `SEMCACHE_THRESHOLD` | `0.85` | similarity from which a cached answer is a candidate for reuse |
| `SEMCACHE_REUSE_CHECK` | `on` | second check before reuse; with `off`, use a threshold of 0.90 |
| `SEMCACHE_SEARCH_ATTEMPTS` | `3` | batches of 4 chunks tried before "not covered" |
| `SEMCACHE_LLM_MODEL` | `claude-haiku-5-5` | the LLM |
| `SEMCACHE_EMBEDDING_MODEL` | `all-MiniLM-L6-v2` | the embedding model |
| `SEMCACHE_DB_PATH` | `data/semantic_cache.db` | the SQLite file |
| `SEMCACHE_DOCS_SOURCE` | `fastapi` | `fastapi`, or `folder` for any folder of Markdown files |
| `SEMCACHE_DOCS_FOLDER` | none | the folder, when the source is `folder` |

## Layout

| Path | Content |
| --- | --- |
| `app/config.py` | settings |
| `app/loaders/` | download and clean the FastAPI docs; or read a folder of Markdown |
| `app/chunking.py` | split pages into chunks |
| `app/embeddings.py` | embeddings and cosine similarity |
| `app/index.py` | chunk index in SQLite |
| `app/retrieval.py` | search in batches |
| `app/answering.py` | the LLM call, citations, quote check, cost |
| `app/reuse_check.py` | the second check before reuse |
| `app/cache.py` | the semantic cache |
| `app/assistant.py` | the whole flow |
| `app/request_log.py` | per-request log and totals |
| `app/api.py` | FastAPI app: `POST /ask`, `GET /stats` |
| `scripts/` | replay, threshold comparison, faithfulness check, search check |
| `eval/questions.json` | the 100 labelled questions |
| `eval/results/` | result files of the runs reported above |
| `tests/` | the tests |
| `PROJECT_LOG.md` | the full record of every step |
