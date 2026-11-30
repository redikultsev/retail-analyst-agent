# Retail Analyst Agent

A command line chat agent for retail executives who do not write SQL.
You ask a question in plain language. The agent writes a BigQuery query, runs it safely,
explains the result, and can build a report with action items.

The design, with the architecture diagram and how each requirement is solved, is in
[docs/DESIGN.md](docs/DESIGN.md).

## What it does

- Answers analysis questions over the public dataset `bigquery-public-data.thelook_ecommerce`
  (tables `orders`, `order_items`, `products`, `users`).
- Checks every generated query in code before it runs. The model proposes, the code decides.
- Never shows personal data (PII) in the output.
- Keeps a library of saved reports. Deleting reports needs an explicit confirmation.
- Recovers from SQL errors, empty results and API failures without crashing the chat.
- Records a trace for every question, so you can see what happened and why.

## Setup

You need Python 3.12, [uv](https://docs.astral.sh/uv/) and a Google Cloud project with the
BigQuery API turned on.

```bash
uv sync
cp .env.example .env
gcloud auth application-default login
```

Fill in `.env`:

| Variable | Required | What it is |
| --- | --- | --- |
| `GOOGLE_CLOUD_PROJECT` | yes | Your project id. BigQuery jobs run in it. |
| `GOOGLE_API_KEY` | yes | Gemini API key from Google AI Studio. |
| `DATA_DIR` | no | Folder for the local database. Default: `./data`. |
| `QUERY_MAX_BYTES` | no | How much data one query may read. Default: 10 GB. |
| `QUERY_TIMEOUT_S` | no | How long one query may run, 10 to 600 seconds. Default: 120. |
| `RESULT_MAX_ROWS` | no | Rows kept from one result. Default: 2000. |
| `RESULT_MAX_CHARS` | no | Characters kept from one result. Default: 100000. |
| `GEMINI_MODEL` | no | The Gemini model. Default: `gemini-4-hydrogen`. |
| `GEMINI_FALLBACK_MODEL` | no | The model used when the first one fails. Default: `gemini-3.5-flash-lite`. |
| `AGENT_MAX_MODEL_CALLS` | no | Model calls for one turn. Default: 30. |
| `AGENT_MAX_QUERIES` | no | Queries for one turn. Default: 20. |
| `AGENT_TIMEOUT_S` | no | Seconds for one turn. Default: 900. |
| `MODEL_TIMEOUT_S` | no | Seconds for one model answer, thinking included. Gemini ends the answer at this deadline, and the client waits no longer for any streamed chunk of it, the first one included. Default: 300. |
| `MODEL_ATTEMPTS` | no | Tries per model call, the first one included, before the fallback model. Default: 2. |
| `MODEL_MAX_OUTPUT_TOKENS` | no | Output tokens per model call, thinking included. Default: 65536. |
| `AGENT_MAX_SAVED_REPORTS` | no | Reports saved in one turn. Default: 5. |
| `REPORT_MAX_TITLE_CHARS` | no | Longest report title. Default: 200. |
| `REPORT_MAX_BODY_CHARS` | no | Longest report text. Default: 100000. |
| `REPORT_MAX_LISTED` | no | Reports listed to the model at once; the total is always given. Default: 200. |
| `DELETION_MAX_SHOWN` | no | Reports shown before a deletion; the count is always given. Default: 20. |

On the free tier `gemini-4-hydrogen` allows 20 requests a day. After that every call to it
fails with a 429, is retried once and then the fallback model answers, so each model call
takes a second or two longer. The traces show this. With a paid key, or with
`GEMINI_MODEL=gemini-3.5-flash-lite`, it does not happen.

## Commands

```bash
uv run retail-agent users
```

Lists the people who can use the agent and the brands each of them sees. `alice` sees all
brands. `ben` and `chloe` see only their own.

```bash
uv run retail-agent chat --user ben
```

Starts a chat as that person. It first checks that BigQuery answers and that the person's
brands are in the data. Then you ask questions in plain language.

You can ask it to save a report, to list your reports and to delete them, for example
"Delete all reports mentioning Diesel" or "Delete all the reports we made in this
conversation". Nothing is deleted before you agree. The chat shows the reports (the first 20
and the count, if there are more), waits for your `y`, and only then are those reports deleted:

```text
> Delete all reports mentioning Diesel
  1. Top 3 Products by Revenue in 2025 (2026-11-27)
Delete this report? [y/N] y
The report was deleted.
```

Any other answer deletes nothing. You see and delete only your own reports. A deleted report
is marked as deleted in the local database, not erased.

```bash
uv run retail-agent sql "SELECT name, retail_price FROM products LIMIT 5" --user ben
```

Runs one query through the same checks the agent will use. It prints the query that really
ran (with the brand filter added), the result as a table, and one log line. A query that asks
for personal data or another brand is refused, and the log line says why.

Exit codes: `0` the query ran, `1` it was refused, `2` the setup is wrong.

### Traces

Every question is recorded as one trace: the question, each model call with its tokens, each
tool call with its arguments and result, and how it ended. Traces are recorded with the
Langfuse SDK. Emails, phone numbers, the API key and the project id are removed before a
trace leaves the process.

Without Langfuse keys the chat starts [langfuse-lite](https://github.com/langfuse/langfuse-lite),
a local Langfuse that keeps everything in one SQLite file, `data/langfuse.db`. While the chat
runs, its web viewer is open on a local address that the chat prints at the start
(`Traces: http://127.0.0.1:...`). Nothing leaves
your machine. The file keeps every prompt, so it grows by a few megabytes per long
conversation; delete it to start over. Read the traces back with its own commands:

```bash
uv run langfuse-lite observations --db data/langfuse.db
```

```text
trace_id                          name  type  start                duration  obs  errors  tokens  cost
41f05bd7758470868b1c286c04e21728  turn  SPAN  2026-11-30 04:27:48  5.0s      25   2       4091    $0.0013
71e8229b0be7c72d7f78a79c030c29ab  turn  SPAN  2026-11-30 04:27:40  7.7s      21   1       4012    $0.0044
```

```bash
uv run langfuse-lite tree 41f05bd7 --io --db data/langfuse.db
```

Shows one question step by step, with inputs and outputs. This is where you see why an answer
went wrong: which model failed, which query was refused and why.

```bash
uv run langfuse-lite observations --level ERROR --db data/langfuse.db
```

Lists only the steps that failed.

```bash
uv run langfuse-lite sql "SELECT type, level, count(*) AS n, sum(input_usage) AS tokens_in, sum(output_usage) AS tokens_out, round(avg(latency_ms)) AS avg_ms FROM observations WHERE type IN ('GENERATION', 'TOOL') OR name = 'turn' GROUP BY type, level" --db data/langfuse.db
```

```text
type        level    n  tokens_in  tokens_out  avg_ms
GENERATION  DEFAULT  6  10339      717         1699
GENERATION  ERROR    5                         1897
SPAN        DEFAULT  3                         7274
TOOL        DEFAULT  4                         509
```

Gives the numbers: turns, model calls and how many failed, tool calls, tokens and time.

```bash
uv run langfuse-lite export --out traces.html --db data/langfuse.db
```

Writes the trace viewer with its data as one HTML file.

With `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` and `LANGFUSE_BASE_URL` (or the older
`LANGFUSE_HOST`) set, traces go to that
Langfuse instead and no local one is started. If the local Langfuse cannot start, the chat
says so in one line and works without traces.

## Example run

A real conversation as `chloe`, who manages Polo Ralph Lauren (2026-11-28, answer shortened):

```text
$ uv run retail-agent chat --user chloe
Checking access to the data...
Retail Analyst Agent. Signed in as Chloe Nguyen, Brand manager. Scope: Polo Ralph Lauren. Type
'exit' to quit.
> What were my top 3 products by revenue in 2025?
Your top 3 products by revenue in 2025 (for your brands, Polo Ralph Lauren) were:

 1 Polo Ralph Lauren Custom-Fit Big Pony Flag Rugby — $375.00
 2 Polo Ralph Lauren Mens Slim-fit 5-pocket Chino Pants Boating Kahki — $358.00
 3 Lauren Jeans Co By Ralph Lauren Women's Pullover Designer Knit Sweater Black — $307.84

 • Revenue definition: the sum of sale_price across all order_items created in 2025.
 • For the Chino Pants, 1 item was cancelled and 1 returned. Without them it drops below
   the Down Puffer Reversible Vest ($299.96).
> Save this as a report
I have saved the report to your library.
 • Title: Top 3 Products by Revenue in 2025 (Polo Ralph Lauren)
 • Sections included: Summary, Findings, Action items, Data used
> Delete all reports mentioning Polo
  1. Top 3 Products by Revenue in 2025 (Polo Ralph Lauren) (2026-11-28)
Delete this report? [y/N] y
The report "Top 3 Products by Revenue in 2025 (Polo Ralph Lauren)" has been deleted.
> exit
```

The numbers change as the public dataset is updated.

## Tests

```bash
uv run pytest
```

472 tests, about 3 seconds. They run on fakes and need no Google account.

## Code style

```bash
uv run ruff format && uv run ruff check && uv run pyright && uv run pytest
```

- Formatting and imports: `ruff format` and `ruff check`, line length 100. Types: `pyright`, strict
  for `src`. Layers: `import-linter`, checked by `tests/test_architecture.py`.
- A function reads in paragraphs, as PEP 8 asks ("blank lines in functions, sparingly, to indicate
  logical sections"): guard clauses, then a blank line; each step of the work; a blank line before
  the final `return` that follows a block. A function that is one call needs none.
- A comment says why, not what. Ready library features come before own code.

## Known limits

- Limits and the time limit per turn start again after a deletion confirmation.
- Report dates are in UTC.
- The PII mask does not look at column names and aliases, only at values.
- A phone number followed by a date may hide the year as part of the number.
- Age, city and similar fields can single out a customer; see section 5.2 of the design.
- langfuse-lite is new and was tested on macOS only. Two chats at once on one `langfuse.db` were
  not tested.
- Ctrl+C closes the chat; at the deletion question it means "no".
- Ctrl+C during an answer also reaches the local trace viewer, so the trace of that last turn
  is lost.
- When a turn fails, the agent forgets the conversation so far and says so.

## Documentation

- [docs/DESIGN.md](docs/DESIGN.md): architecture diagram, data flow, how each requirement is solved,
  error handling, and the reasons for each technology choice.
- [docs/GLOSSARY.md](docs/GLOSSARY.md): the words used in the code and the documentation.
