# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

A Telegram bot for two people who share expenses. A LangChain agent proposes writes, and nothing is
saved until a person taps the button on a card. `README.md` covers setup, running and data handling.

## Commands

```bash
uv sync
./check.sh                                        # everything: ruff (fixes and formats in place), ty, pytest
uv run pytest tests/test_agent.py                 # one file
uv run pytest tests/test_agent.py::test_cancel_is_silent
docker compose --env-file .env.development up --build -d   # run the development bot
```

Prefer `./check.sh` to a plain `uv run pytest` for the whole suite: it runs the test files in
parallel. Tests need no network, API key or env file.

Without `--env-file .env.development`, every `docker compose` command acts on production.

## Architecture

Compose runs three processes from one image: `expense_bot.db` (creates tables, seeds, exits), then
`expense_bot.main` (the bot, the default command) and `expense_bot.admin` (sqladmin page), which share
`expenses.db` in WAL mode.

| In `expense_bot/` | What it holds |
|---|---|
| `main.py` | Builds the parts and starts the bot |
| `agent/` | The model, its middleware, its tools and its SQL |
| `chat/` | What people see and do in Telegram: updates, messages and cards |
| `reports/` | What our code computes without the model: Excel files, tables |
| `config.py`, `db.py`, `formatting.py` | Settings, tables, and how names and amounts are written. Every part uses them |

**Path of a message.** `chat/bot.py` checks the sender and chat, and builds a `ChatContext` (chat,
kind, sender, day). `run_agent` in `agent/agent.py` runs the LangChain agent and returns LangGraph's
`GraphOutput`: the messages of the chat and its open interrupts. `Bot` sends the files, the reply and
the cards, which `chat/cards.py` draws. The model never sets the context: the chat decides whether
an expense is shared (group) or personal (private chat), and personal expenses belong to the sender.

**Cards are LangGraph interrupts.** An open card has no table of its own: it is a pending
`HumanInTheLoopMiddleware` interrupt in the checkpointer (`conversations.db`, one thread per chat),
so it survives a restart. Tapping a button resumes the graph. A new message first cancels the open
cards of its chat. Decisions run with `durability="sync"` so a restart does not save twice. One rare gap
is left: if an expense is saved but storing the result fails, only memory knows it, until a restart. The
model runs again only when every card of its last answer is decided.

**Middleware order matters** (`build_middleware`). `validate` comes before the approval middleware, so
nobody sees a card with invalid values, and the card shows exactly the arguments that will be saved.
`stop_after_decision` ends the run without another model call when all writes were saved or one was
cancelled. `trim` also repairs tool calls that lost their result, because providers reject them.

**Failures.** `name_failures` in `agent/middleware.py` turns the failures we expect into a `ModelFailure`
with a reason. `chat/bot.py` picks the text (`model_<reason>` in `texts.yaml`) and logs one line. Any
other exception must keep its traceback, so add to the known ones explicitly. Only `busy` is retried,
inside the deadline of the whole message (`ChatContext.deadline`), which never interrupts a tool.
After a tap on save, never tell the person to try again unless the save failed. What the person reads
instead of an answer goes in the history before their next message (`_unanswered`), so the model knows
why the request failed. It waits in memory, so a restart loses it.

**Tools per chat.** `WRITE_TOOLS_BY_KIND` and `READ_TOOLS_BY_KIND` in `agent/tools.py` are the allowlist.
It is applied twice: when tools are offered to the model, and again when one is called. A new tool
must be listed there or it is refused; a listed write tool gets validation and approval
automatically, but `render_card` must know how to draw it. Raise `InvalidCallError` for mistakes the
model can correct; any other exception is logged and hidden from it.

**Excel reports.** `reports/excel.py` has one report per kind of chat: `build_shared_report` (balance and
paybacks, group) and `build_personal_report` (what the sender bears, whoever paid, private chat). They
only choose rows and totals, and `_write_file` writes both.

**Tables in the chat.** The `show_` tools send a rich message of Telegram, drawn by `reports/tables.py`.
Like the Excel files, a table is a temporary file that is deleted once sent, so it is sent once and stays
out of `conversations.db` and of LangSmith. The model reads only a short summary. If Telegram refuses a
table or a file, the rest of the answer is still sent, and a line says that something is missing. If the
model fails after making a file, `on_message` still sends the file, but only for a `ModelFailure`. The
balance has no table: `get_balance` answers in one sentence, and the Excel file of the group explains it.

**Weekly and monthly summaries.** `plan_summaries` in `main.py` adds jobs for the group (shared expenses)
and for each person (personal ones) to the `JobQueue` of python-telegram-bot, on Monday and on the 1st of
the month. `SummarySettings` has their times, and can switch them off. They send `build_summary_table`,
without the model. A short text takes its place if Telegram refuses it, and is what the model reads before
the next message of that chat, as the answer to a request (`_summaries`). Jobs live in memory, so a summary
due while the bot is off is skipped.

**The model's SQL.** `query_expenses` runs model-written SQL through `agent/queries.py` on a read-only
connection with row and time limits. The system prompt gets the schema from the SQLAlchemy tables, so
a column change reaches the model by itself, but the explanations in `config/prompt.md` do not.

## Domain rules

- The database stores who paid as a role, `reference` or `other`, never a name. Names and Telegram
  ids live only in the settings.
- `share_factor` is always the part the *reference* person owes. Each expense keeps a copy of its
  category's factor, so later category changes do not affect it. The `_set_share_factor` listener in
  `db.py` does this for both the bot and the admin page.
- There is no "personal" column: an expense is personal when its payer bears all of it (factor 1 for
  `reference`, 0 for `other`). This rule is in `Expense.is_personal` and, for the model, in
  `config/prompt.md`.
- Every new expense needs a description: the tools and the admin page refuse a blank one. Older expenses
  can have an empty one, so what shows them must still handle it.
- Shares are SQLite computed columns. `SHARE_REFERENCE` (SQL) and `split_amount` (Python, used by
  the cards) must round the same way.
- The bot only adds. Correcting or deleting a saved expense happens on the admin page.
- There are no migrations: `init_db` only creates missing tables, so a column change needs a plan for
  existing databases.

## Configuration

- `config.py` is the only module that holds default values. Each settings field names its env var.
  `.env.example` lists every variable with its default, so change both together.
- `MODEL` is `provider:model`, and `MODEL_API_KEY` is passed to the package of that provider. Only the
  OpenRouter package is installed. It counts the timeout in milliseconds, unlike the others
  (`build_model`). `_name_failure` reads both the standard errors of LangChain and the plain codes,
  because only some packages raise the first.
- `config/` is mounted, not built into the image. Prompt files go through `str.format`, so literal
  braces must be doubled; new placeholders are added in `build_prompt`. `check_prompts` tries them
  all at startup.
- What a tool does is said only in its docstring and in the descriptions of its arguments, which the
  model reads too. The prompt files say what it cannot learn there: rules about several tools, what
  to ask for in the other chat, and examples.
- `Texts` forbids unknown keys, so a new text needs both a `Texts` field and a `texts.yaml` entry.
- Text shown to people is Italian and lives in `config/`. Code, tool descriptions and tool results
  are in English.

## Tests

`tests/fakes.py` has `ScriptedModel`, which plays back a list of answers (text, tool calls, exceptions)
and fails on a history that real providers would refuse. Two fixtures run an async scenario on a real
agent with temporary SQLite files: `play` gives the `Bot`, and `talk` a `Phone`, which writes and taps
like a person. Tests use the real `config/` folder, so
editing prompts, texts or seed categories can break them.
