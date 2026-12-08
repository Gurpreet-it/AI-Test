# Unica MaxAI DeepEval Suite

DeepEval test suite for the Unica MaxAI orchestrator chatbot/RAG API
(`POST /maxai/orchestrator/v1/query/form`). Sends test questions to the API,
captures the responses, and scores them with DeepEval metrics judged by a
locally hosted LLM through an OpenAI-compatible API.

## Web UI Dashboard

Run the interactive web dashboard with product selection and real-time reporting:

```bash
cd "Guru-WorkSpace/DeepEval"
venv/bin/python -m pip install -r requirements.txt
venv/bin/python ui/server.py --port 8000
# Open http://localhost:8000 in your browser
# Select a product from the dropdown and click "Run Tests"
```

Use the project virtual environment for the dashboard; the system Python may
not have DeepEval installed.

The dashboard features:
- **Product selector** (Campaign, Interact, Journey, Deliver, Offer)
- **Per-product run history** saved locally in `ui/run_history.json` and restored when a product is selected
- **Live test progress** showing every case as queued, running, passed, failed, or errored
- **Same color theme** as DeepEval Dashboard (dark header, light cards, green/red status)
- **Metrics bar** showing subsystem info and token usage
- **Summary bar** with pass/fail/error counts
- **Per-test-case result cards** with scores, thresholds, and details

### Running the Dashboard

1. Start the server from DeepEval root:
   ```bash
  cd "Guru-WorkSpace/DeepEval"
  venv/bin/python ui/server.py --port 8000
   ```

2. Open http://localhost:8000 in your browser

3. Select a product from the dropdown (e.g., "Interact")

4. Click "Run Tests" to execute all test cases for that product

5. View real-time results with scores, reasons, and statistics

**Note:** If you see "Address already in use" error, another instance is running. Check with:
```bash
lsof -i :8000 | grep LISTEN
# To stop the server: kill <PID>
```

The server automatically serves:
- The dashboard UI (`index.html`)
- Test cases API (`/unica_maxai/test_cases.json`), populated from the product Excel files
- API endpoint (`/ask`) for running individual test cases

### Installation of DeepEval

```bash
python3 -m venv venv
venv/bin/python -m pip install -r requirements.txt
```

Run the dashboard with the same `venv/bin/python`; the requirements include
`openpyxl` for loading the product Excel workbooks.

## Contents

```
DeepEval/
├── .env.example                # required config vars (no secrets)
├── requirements.txt
├── run_unica_maxai_suite.py    # CLI entrypoint -> custom report format
├── Unica-MaxAi-DeepEval.py     # pytest / `deepeval test run` entrypoint
└── unica_maxai/
    ├── config.py       # env-driven config: API, auth, LLM judge, thresholds
    ├── api_client.py   # token -> login -> query chain, retries, error handling
    ├── judge.py        # local LLM wrapped as a DeepEval judge
    ├── models.py       # MaxAITestCase data model
    ├── test_cases/     # editable Excel test cases, one workbook per product
    │   ├── campaign.xlsx
    │   ├── interact.xlsx
    │   ├── journey.xlsx
    │   ├── deliver.xlsx
    │   ├── offer.xlsx
    │   └── __init__.py # loads workbooks into TEST_CASES
    ├── metrics.py      # builds the 7 DeepEval metrics
    ├── report.py       # per-test-case + summary report formatting
    ├── html_report.py  # self-contained interactive HTML report
    └── runner.py       # orchestration used by both entrypoints
```

## Setup

```bash
cd "Guru-WorkSpace/DeepEval"
python3 -m venv venv && source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env.local
# edit .env.local: set MAXAI_USERNAME / MAXAI_PASSWORD at minimum

# start a local OpenAI-compatible LLM server, e.g. via Ollama:
ollama pull qwen3:14b
ollama serve
```

`.env.local` is git-ignored — never commit real credentials.

## LangSmith observability for `BasicTest-Deepevalv.py`

The basic answer-relevancy test wraps its OpenAI-compatible Groq judge with
LangSmith's OpenAI integration. To enable tracing:

1. Create a LangSmith API key in [LangSmith settings](https://smith.langchain.com/settings).
2. Add these settings to the project-root `.env.local` (keep your existing settings):

   ```dotenv
   LANGSMITH_TRACING=true
   LANGSMITH_API_KEY=your-langsmith-api-key
   LANGSMITH_PROJECT=deepeval-basic-tests
   ```

3. Install project dependencies if needed, then run the test:

   ```bash
   venv/bin/python -m pip install -r requirements.txt
   venv/bin/python -m pytest -s BasicTest-Deepevalv.py
   ```

Open the `deepeval-basic-tests` project in LangSmith to inspect the judge's
model-call traces. Tracing is disabled unless `LANGSMITH_TRACING=true`; enabling
it without an API key reports a configuration error. Traces include model
prompts and responses and are sent to LangSmith, so avoid enabling tracing for
sensitive test data unless its use is approved.

## Authentication

The orchestrator endpoint is session-protected, so `api_client.py` performs a
three-step chain automatically before the first question. All of it is handled
inside `MaxAIClient` — callers just use `ask()`.

```
1. POST /unica/api/manager/authentication/login   -> m_tokenId       (fetch_token)
2. POST /maxai/platform/login                     -> MAXAISESSIONID  (login)
3. POST /maxai/orchestrator/v1/query/form         -> answer          (ask)
```

| Step | Endpoint | Sends | Returns |
|---|---|---|---|
| 1. Token | `/unica/api/manager/authentication/login` | `m_user_name`, `m_user_password` (query params + headers), `sso_destapp` | `m_tokenId` in the JSON body |
| 2. Login | `/maxai/platform/login` | `m_tokenId`, `sso_destapp`, `api-auth-mode` | `MAXAISESSIONID` cookie |
| 3. Query | `/maxai/orchestrator/v1/query/form` | `m_tokenId`, `m_user_name`, `api_auth_mode`, `sso_destapp`, `Cookie: MAXAISESSIONID=...`, question as `multipart/form-data` | answer JSON |

Notes:

- `m_user_password` is sent **only** in step 1. Steps 2 and 3 authenticate
  with the token and session cookie.
- The token and session id are cached on the client (`client.token_id`,
  `client.session_id`), so the chain runs once per client, not once per
  question.
- **Retry on expiry:** if the query returns `401`/`403`, the client discards
  the cached token/session, re-runs steps 1–2, and retries the question once.
  Likewise, if a reused `MAXAI_TOKEN_ID` is rejected at step 2, a fresh token
  is fetched and login is retried. Non-auth failures (e.g. `500`) are not
  retried.
- Setting `MAXAI_TOKEN_ID` is optional and only skips step 1; leave it empty
  to always fetch a fresh token.

## Running

**Custom report (matches the spec's exact per-test / summary format):**
```bash
python run_unica_maxai_suite.py
python run_unica_maxai_suite.py --output-json results.json
```

### Shareable HTML report

```bash
python run_unica_maxai_suite.py --output-html maxai_report.html
python run_unica_maxai_suite.py --product interact --output-html interact.html
```

Produces one self-contained `.html` file (no CDN or network access needed) —
safe to email or drop in a shared drive. It includes:

- summary cards: total / passed / failed / pass rate / API errors
- average score per metric with bars, `N/A` where a metric wasn't evaluated
- live search across questions, answers and metric reasons
- filters by result (pass/fail), product, and test type
- expandable rows per test case: expected vs actual answer, every metric with
  score / result / judge reason, retrieved context and ground-truth context
- light/dark theme following the viewer's OS setting, and a print-friendly
  layout (all rows expanded) for PDF export

### Speed

Test cases run 4-at-a-time by default; the API call and the local judge are
both I/O-bound so this cuts wall-clock time substantially.

```bash
python run_unica_maxai_suite.py --concurrency 8   # more parallelism
python run_unica_maxai_suite.py --concurrency 1   # sequential
```

All workers share one authenticated client (the suite logs in once up front).
If you see `Request timed out` under high concurrency, raise
`MAXAI_TIMEOUT_SECONDS` or lower `--concurrency`.

**pytest / deepeval CLI (for CI, uses DeepEval's own pass/fail output):**
```bash
deepeval test run Unica-MaxAi-DeepEval.py
# or
pytest Unica-MaxAi-DeepEval.py -v
```

### Running a single product

The 43 shipped cases are split across five products: 10 each for `campaign`,
`deliver`, `journey`, and `offer`, and 3 for `interact`.

```bash
# custom report entrypoint — --product is repeatable
python run_unica_maxai_suite.py --product interact
python run_unica_maxai_suite.py --product interact --product journey

# pytest / deepeval — test ids are prefixed with the product name,
# e.g. "interact: What is Unica Interact used for?"
deepeval test run Unica-MaxAi-DeepEval.py -k interact
pytest Unica-MaxAi-DeepEval.py -v -k "interact or journey"
```

## Test case structure

Add or edit rows in the product's workbook under `unica_maxai/test_cases/`.
Keep the four column headers unchanged:

| Column | Contents |
|---|---|
| `question` | Question sent to the MaxAI API; required |
| `expected_answer` | Reference answer for scoring; multiline text is supported |
| `expected_context` | JSON array of reference passages, e.g. `["passage one", "passage two"]`; use `[]` for none |
| `metadata` | JSON object with the matching product category, e.g. `{"category":"interact","difficulty":"easy","test_type":"simple_factual"}` |

The CLI loads the workbooks at startup. The dashboard reloads them when listing
or starting tests; changes to a workbook do not require editing Python files.
Save and close the workbook before running an evaluation. Install dependencies
with `pip install -r requirements.txt` to include the Excel reader.

The shipped cases are **templates** covering the 10 requested scenarios
(simple factual, multi-step, multi-document, ambiguous wording, answer
present/absent in KB, hallucination probe, irrelevant/misleading input,
incomplete information, insufficient information). Review and correct
`expected_answer` / `expected_context` against your real knowledge base
before treating scores as meaningful — this repo has no access to that KB,
so nothing about it is fabricated here.

## Metrics

| Metric | Category | Needs `retrieval_context`? |
|---|---|---|
| Contextual Precision | Retrieval | Yes |
| Contextual Recall | Retrieval | Yes |
| Contextual Relevancy | Retrieval | Yes |
| Faithfulness | RAG quality | Yes |
| Answer Relevancy | Chatbot quality | No |
| Hallucination | Chatbot quality (factual alignment, higher = better) | No (uses `expected_context` as ground truth) |
| Correctness (G-Eval) | Chatbot quality | No |

`retrieval_context` is the context the MaxAI API *actually retrieved*,
extracted live from its response (see `api_client.py`). If the API doesn't
expose retrieved context, the four retrieval-quality metrics are reported as
`N/A` for that test case — they are never evaluated against invented
context. This keeps **retrieval evaluation** (did the RAG system fetch the
right docs?) cleanly separate from **final-answer evaluation** (is the
chatbot's answer good?), which always runs regardless of retrieval
visibility.

Answer Relevancy treats citations to relevant sources, documents, pages, and
URLs as supporting information rather than irrelevant content. Unrelated
citations and unrelated answer content can still lower the score.

## Configuration

All configuration is via environment variables (`.env.local`), see
`.env.example` for the full list:

**API + auth**

| Variable | Required | Default |
|---|---|---|
| `MAXAI_API_URL` | no | `https://<host>/maxai/orchestrator/v1/query/form` |
| `MAXAI_USERNAME` | **yes** | — |
| `MAXAI_PASSWORD` | **yes** | — |
| `MAXAI_TIMEOUT_SECONDS` | no | `30` |
| `MAXAI_TOKEN_URL` | no | `<host>/unica/api/manager/authentication/login` |
| `MAXAI_LOGIN_URL` | no | `<host>/maxai/platform/login` |
| `MAXAI_TOKEN_ID` | no | empty (token is fetched at runtime) |
| `MAXAI_SSO_DESTAPP` | no | `AION` |
| `MAXAI_AUTH_MODE` | no | `manager` |

`MAXAI_TOKEN_URL` and `MAXAI_LOGIN_URL` are derived from the host in
`MAXAI_API_URL`, so pointing at a different environment normally only
requires changing `MAXAI_API_URL`.

**Judge + thresholds**

- `LLM_MODEL`, `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_TEMPERATURE`
- `THRESH_CONTEXTUAL_PRECISION`, `THRESH_CONTEXTUAL_RECALL`,
  `THRESH_CONTEXTUAL_RELEVANCY`, `THRESH_FAITHFULNESS`,
  `THRESH_ANSWER_RELEVANCY`, `THRESH_HALLUCINATION`, `THRESH_CORRECTNESS`

All thresholds are **minimum** required scores — including
`THRESH_HALLUCINATION`, because DeepEval's `HallucinationMetric` reports the
fraction of the ground-truth context the answer is factually aligned with
(higher is better), not a hallucination rate.

> The judge must return schema-valid JSON for the Hallucination and
> retrieval metrics. `judge.py` requests JSON-schema-constrained output, which
> is what makes small local models (e.g. `llama3.2:3b`) usable; without it they
> fail with "Evaluation LLM outputted an invalid JSON".

## Error handling

`api_client.py` returns a `MaxAIResult` with an `error` string (never raises)
for: request timeouts, connection failures, non-2xx HTTP responses,
non-JSON bodies, responses missing a recognizable answer field, and failures
in the token/login steps. Expired-session `401`/`403` responses are retried
once after re-authenticating (see [Authentication](#authentication)) before
being reported as an error. Test
cases that fail at the API layer are reported with `Overall: FAIL` and the
error message instead of crashing the whole run. Per-metric evaluation
failures (e.g. the local judge being unreachable) are caught individually
and reported as `ERROR` on that metric line, without aborting the rest of
the suite.

## Troubleshooting

| Symptom | Likely cause / fix |
|---|---|
| `MAXAI_USERNAME and MAXAI_PASSWORD must be set` | `.env.local` missing or not filled in |
| `Token response did not contain an m_tokenId field` | Bad credentials, or `MAXAI_TOKEN_URL` points at the wrong host |
| `Login response did not contain a MAXAISESSIONID cookie` | Token rejected by `/maxai/platform/login`; check `MAXAI_SSO_DESTAPP` / `MAXAI_AUTH_MODE` |
| Repeated `API returned HTTP 401` | Re-auth retry also failed — credentials or SSO app value are wrong |
| All retrieval metrics show `N/A` | The API response exposed no retrieved context; expected, see [Metrics](#metrics) |
| Metric lines show `ERROR` | Local judge not running — start `ollama serve` and pull the model configured in `LLM_MODEL` |

## Extending

- **New test case for an existing product:** add a row in its workbook (e.g.
  `test_cases/campaign.xlsx`).
- **New product:** copy a workbook as `test_cases/<product>.xlsx`, update the
  `category` in every metadata cell, and add its name to `PRODUCTS` in
  `test_cases/__init__.py`.
- **New metric:** add it in `metrics.py::build_metrics`, plus a
  `(key, "Display Name")` tuple in `report.py::METRIC_DISPLAY_ORDER`.
- **Different judge model:** point `LLM_BASE_URL` / `LLM_MODEL` at
  any OpenAI-compatible server — `judge.py` doesn't assume Ollama
  specifically.
