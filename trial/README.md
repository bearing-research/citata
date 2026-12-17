# 条文查询 (citata trial)

A small web app in front of a citata knowledge base, for testers (practitioners who will use it) to try it and say
what is right and wrong. For development and testing only; it is not part of the service. Phone first.

The pages are in Chinese when every corpus testers can read is Chinese, and in English otherwise (`TRIAL_LANG`
= `auto`, the default; `zh` or `en` fixes it). Their wording is in `src/citata_trial/i18n.py`.

- **问答**: the tester asks in a sentence. A model answers with citations, using citata's MCP tools
  (`search_provisions`, `read_provision`, ...). The agent loop is [Pydantic AI](https://ai.pydantic.dev)'s; the model is any
  OpenAI-compatible endpoint. Every quotation is checked against the article by citata's quote check before it is
  shown. The tester marks each citation 引用正确 / 引用有误 and can see and open the searches the model ran. Each
  answer shows its time, model calls, tokens and cost, live while it runs (the cost from `TRIAL_MODEL_PRICE` when
  set, else Pydantic AI's price list, genai-prices; not shown when neither knows the model).
- **搜条文**: the tester searches citata directly (no model) and marks each hit 能回答 / 部分相关 / 不相关.
- **The day**: both modes answer from the provisions in force on one day, today unless the tester chooses another (a
  question about an earlier year). The question keeps its day, follow-ups and further searches included; for another
  day than today the model is told which, and the page says that a version of that time may not be held.
- **收录** (`/kb`): the documents in force on a day (today by default), by corpus, with a filter box (citata's
  `Service.contents`).
- **Feedback**: one panel at the end of the question, hidden while an answer runs: in 问答 an answer's rating
  正确 / 部分正确 / 错误 and the right answer (the latest answer; an earlier one through its 评价这个回答 link), in 搜条文
  找到了 / 找到一部分 / 没找到 and a comment, and in both, with a button of its own, where the answer is
  (`会计法第二十三条`), which citata's citation parser resolves. In 问答 the tester's own search (自己搜一搜) is
  folded away below it.
- **Recent feedback** (`/admin`): the 50 questions with the latest feedback (an outcome, a comment, a rating, a right answer
  or a note of where the answer is), with what was written. Testers appear by code there too.
- **Export** (`/admin/export.zip` or `citata-trial export DIR`): `questions.tsv` and `gold.tsv` in the format of
  the search-eval scorer (`questions.tsv` ends with `as_of`, the day the question is about), plus `judgments.tsv`, `misses.tsv`, `answers.tsv`
  and `outcomes.tsv` (搜条文: 找到了 / 找到一部分 / 没找到 and the comment). `truncated` there (in
  `answers.tsv`, `searches_truncated`, one for each search) is 1 where a search had more hits than it returned, 0
  where it returned them all, `-` where that was not recorded. Testers appear by code (`t01`), never by name. A person reviews conflicts before anything becomes gold.

Each answer is labelled with the model name the provider reports in its replies, which can differ from
`TRIAL_MODEL` (a dated version behind an undated name); until the first reply, and if a provider reports none, it is
`TRIAL_MODEL`.

One process serves everything. Answers run as tasks inside it, at most `TRIAL_MAX_RUNNING` at once (default 4),
each with its own `citata mcp` subprocess; the rest wait their turn and say so. Database connections come from a pool
per database (`TRIAL_DB_POOL`, default 20), and running answers have pools of their own, one connection per answer.
A stopping app gives running answers `TRIAL_SHUTDOWN_GRACE` seconds (default 60) to finish and starts no waiting
ones.

The service still calls no model when it is queried: the model sits in this app, a client of citata like any agent.

## Rules

- No working data. Testers are told on every page not to type client names or case details; questions go to an
  external model.
- No secrets in the repository. Settings and keys live in `.env` (ignored by git).
- No deployment's wording in the repository. The model's system prompt, the example questions and the pages'
  placeholders and footer come from a TOML file named by `TRIAL_SITE` (`deploy/site.example.toml`; keys left out
  keep neutral defaults), kept with the deployment.
- Sign-in is by one-time invite links (`citata-trial add-tester NAME`); sessions last 30 days. Only hashes of
  invite codes and session tokens are stored.

## Layout

| Path | Contents |
|---|---|
| `src/citata_trial/web.py` | FastAPI app: pages, judging, admin, export; 问答 runs as a task in the process and the page polls it |
| `src/citata_trial/agent.py` | The agent: instructions from `TRIAL_SITE` (`config.Site`), output (`Reply`: text and citations), citata's MCP server per answer, quote checks |
| `src/citata_trial/kb.py` | citata's `Service`, as the tester (citata's access log shows the tester's code) |
| `src/citata_trial/store.py` | Questions, searches, answers, judgements, misses; every write checks the question is the tester's |
| `src/citata_trial/auth.py` | Testers, invite links, sessions |
| `src/citata_trial/export.py` | The six TSV files |
| `src/citata_trial/schema.sql` | The `trial` schema, in its own database (never in citata's) |
| `deploy/` | Docker Compose for one VM: PostgreSQL 18 with pg_textsearch (citata's `deploy/postgres`), the app, Caddy (HTTPS for the host in `TRIAL_DOMAIN`) |

## Development

This folder is a member of the repository's uv workspace, so it uses the citata next to it. From the repository's
root:

```
uv sync --all-packages
uv run pytest trial/tests   # needs Docker: starts PostgreSQL 18 with testcontainers
```

Tests use an invented regulation (`tests/texts/law_v1.txt`, from citata's tests) and a scripted model
(`FunctionModel`) that drives citata's real MCP server as a subprocess, so they need no network or key.

Run locally against a citata database:

```
export CITATA_DSN=postgresql://.../citata TRIAL_DSN=postgresql://.../trial TRIAL_SECURE_COOKIES=0
export TRIAL_MODEL=... TRIAL_MODEL_BASE_URL=... TRIAL_MODEL_API_KEY=...
export TRIAL_MODEL_FORCED_TOOL_CHOICE=0  # only for a model that refuses tool_choice "required" (Claude Sonnet, Opus 5.5)
export TRIAL_MODEL_PRICE=2,10   # optional: USD per million input,output tokens, for the cost shown
export TRIAL_MAX_MODEL_CALLS=20   # optional: model calls per answer; the last three answer without tools
export TRIAL_MODEL_MAX_TOKENS=32768   # optional: the most tokens one reply may have (default 32768; 0 sends none)
export TRIAL_SITE=path/to/site.toml   # optional: the prompt and wording
uv run --package citata-trial citata-trial init
uv run --package citata-trial citata-trial add-tester 管理员 --admin   # prints an invite link
uv run --package citata-trial citata-trial serve
```

Deployment: `deploy/README.md`.
