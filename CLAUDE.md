# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

A Telegram bot for two people who share expenses. A LangChain agent proposes writes, and nothing is
saved until a person taps the button on a card. `README.md` covers setup, running and data handling.

## Commands

```bash
uv sync
./check.sh                                        # everything: ruff (fixes and formats in place), ty, pytest
uv run pytest tests/test_agent.py                 # one file
uv run pytest tests/test_agent.py::test_card_then_save
docker compose --env-file .env.development up --build -d   # run the development bot
```

Prefer `./check.sh` to a plain `uv run pytest` for the whole suite: it runs the test files in
parallel. Tests need no network, API key or env file.

Without `--env-file .env.development`, every `docker compose` command acts on production.

## Architecture

Compose runs three processes from one image: `expense_bot.db` (creates tables, seeds, exits), then
the bot and `expense_bot.admin` (sqladmin page), which share `expenses.db` in WAL mode. The bot is
the image's default command.

**Path of a message.** `telegram.py` checks the sender and chat, and builds a `ChatContext` (chat,
kind, sender, day). `Conversation` in `agent.py` runs the agent and returns a `Turn` (reply, cards,
report files, widgets). `cards.py` draws the cards. The model never sets the context: the chat decides
whether an expense is shared (group) or personal (private chat), and personal expenses belong to the
sender.

**Cards are LangGraph interrupts.** An open card has no table of its own: it is a pending
`HumanInTheLoopMiddleware` interrupt in the checkpointer (`conversations.db`, one thread per chat),
so it survives a restart. Tapping a button resumes the graph. A new message first cancels the open
cards of its chat. Decisions run with `durability="sync"` so a restart cannot save twice.

**Middleware order matters** (`build_middleware`). `validate` comes before the approval middleware, so
nobody sees a card with invalid values, and the card shows exactly the arguments that will be saved.
`stop_after_decision` ends the run without another model call when all writes were saved or one was
cancelled. `trim` also repairs tool calls that lost their result, because providers reject them.

**Tools per chat.** `WRITE_TOOLS_BY_KIND` and `READ_TOOLS_BY_KIND` in `tools.py` are the allowlist.
It is applied twice: when tools are offered to the model, and again when one is called. A new tool
must be listed there or it is refused; a listed write tool gets validation and approval
automatically, but `render_card` must know how to draw it. Raise `InvalidCallError` for mistakes the
model can correct; any other exception is logged and hidden from it.

**Excel reports.** `report.py` has one report per kind of chat: `build_shared_report` (balance and
paybacks, group) and `build_personal_report` (what the sender bears, whoever paid, private chat). They
only choose rows and totals, and `_write_file` writes both.

**Widgets.** The `show_*` tools answer with a Telegram widget, only in private chats: Telegram refuses
widgets in groups. `widgets/__init__.py` chooses and formats every number, and the HTML files next to
it only draw them. The HTML travels as the tool's artifact, which the model never sees. `_send_widget`
calls `sendWidget` by name, because the library has no method for it, and sends the caption alone if
Telegram refuses. A widget can have at most 4096 bytes compressed and 600 pixels of height, and
Telegram silently drops HTML, CSS and JavaScript outside
[its profile](https://core.telegram.org/bots/widgets).

**The model's SQL.** `query_expenses` runs model-written SQL through `queries.py` on a read-only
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
- Shares are SQLite computed columns. `SHARE_REFERENCE` (SQL) and `split_amount` (Python, used by
  the cards) must round the same way.
- The bot only adds. Correcting or deleting a saved expense happens on the admin page.
- There are no migrations: `init_db` only creates missing tables, so a column change needs a plan for
  existing databases.

## Configuration

- `config.py` is the only module that holds default values. Each settings field names its env var.
  `.env.example` lists every variable with its default, so change both together.
- `MODEL` is `provider:model`. Only the OpenRouter package is installed, and `build_model` passes the
  timeout in milliseconds because its client expects that. Another provider needs both changed.
- `config/` is mounted, not built into the image. Prompt files go through `str.format`, so literal
  braces must be doubled; new placeholders are added in `build_prompt`.
- `Texts` forbids unknown keys, so a new text needs both a `Texts` field and a `texts.yaml` entry.
- Text shown to people is Italian and lives in `config/`. Code, tool descriptions and tool results
  are in English.

## Tests

`tests/fakes.py` has `ScriptedModel`, which plays back a list of answers (text, tool calls, exceptions)
and fails on a history that real providers would refuse. The `talk` fixture runs an async scenario
against a real `Conversation` on temporary SQLite files. Tests use the real `config/` folder, so
editing prompts, texts or seed categories can break them.
