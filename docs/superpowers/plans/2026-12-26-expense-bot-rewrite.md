# Expense Bot Rewrite Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A small Telegram bot that records shared and personal expenses, with a human approving every write.

**Architecture:** One Python package, two processes (bot and admin) sharing a SQLite file. LangChain's `create_agent` runs the conversation. `HumanInTheLoopMiddleware` pauses each write, and Telegram buttons resume it. All settings come from env vars, and all longer content from `config/`.

**Tech Stack:** Python 3.12, uv, LangChain, langchain-openrouter, SQLAlchemy, SQLAdmin, python-telegram-bot, openpyxl, Docker Compose, LangSmith.

**Spec:** `docs/superpowers/specs/2026-12-26-expense-bot-rewrite-design.md`

## Global Constraints

- Use uv only. Never `pip install`, and never edit `uv.lock` by hand.
- Approved runtime dependencies: `langchain>=1.7`, `langchain-openrouter`, `langgraph-checkpoint-sqlite>=3.2`, `python-telegram-bot>=22.8`, `sqlalchemy>=2.1`, `sqladmin>=0.34`, `itsdangerous`, `uvicorn`, `openpyxl`, `pyyaml`. Development: `pytest`, `ruff`, `ty`. Ask before adding any other.
- Type hints and NumPy docstrings everywhere.
- **No hardcoded settings.** Names, limits, paths, currency, language, user-facing texts and categories come from `Settings`, `Texts` or `config/`. Defaults appear only in `config.py`.
- No custom LangGraph graph.
- Never read or commit `.env` files. Only `.env.example` is committed.
- Before each commit: `uv run ruff check && uv run ruff format && uv run ty check && uv run pytest`.
- Commit messages: one imperative line of at most 50 characters.
- Tests use no network. Async tests call `asyncio.run(...)`, so no extra pytest plugin is needed.

## Owner changes during the build

These override anything below that disagrees.

- No income: the `Entrate` category and `INCOME_CATEGORY` are gone.
- No fallback subcategory: the agent picks an existing one, and asks when it is not clear which one fits. `FALLBACK_SUBCATEGORY` and "Spese Non Categorizzate" are gone, which leaves 48 subcategories in 10 categories.
- `Settings` is split into groups: `telegram`, `people`, `model`, `admin`, `locale`, `limits`, `app`. For example `settings.people.a.name`, `settings.locale.currency`, `settings.limits.history_messages`, `settings.app.conversations_db`.
- Table `people` (rows `PERSON_A = 1`, `PERSON_B = 2`: telegram_id, name, emoji) is synced from the env file by `init_db`. Expenses and settlements link to it. Cards show each person's emoji before the name, from `PERSON_A_EMOJI` and `PERSON_B_EMOJI`, default 👤.
- `check_write` returns cleaned arguments and raises `InvalidWrite`.

## Review Focus

1. Both people tap Save, or one taps twice: exactly one expense is saved (Task 8).
2. The model provider is down: the user gets the error text, and the next message works (Tasks 6 and 8).
3. The bot restarts with a card open: its buttons still work (Task 6).
4. A category still used by expenses is deleted in the admin: refused, nothing orphaned (Task 2).
5. A reply is longer than Telegram's 4,096 characters: it is split, not lost (Task 8).

## File Structure

| File | Responsibility |
|---|---|
| `expense_bot/config.py` | `Settings`, `Texts`, loading `config/` |
| `expense_bot/db.py` | tables, share hook, balance, init and seeding |
| `expense_bot/admin.py` | SQLAdmin views and login |
| `expense_bot/queries.py` | read-only SQL |
| `expense_bot/report.py` | Excel file |
| `expense_bot/tools.py` | agent tools and write validation |
| `expense_bot/middleware.py` | stop, trim, prompt, validate |
| `expense_bot/agent.py` | model, agents, `Conversation` |
| `expense_bot/cards.py` | card text |
| `expense_bot/telegram.py` | access, handlers, entry point |
| `config/` | `prompt.md`, `examples_shared.md`, `examples_personal.md`, `texts.yaml`, `seed.yaml` |

`cards.py` and `queries.py` are split from the spec's list so they can be tested alone.

---

### Task 1: Project and configuration

**Files:**
- Create: `pyproject.toml`, `.gitignore`, `.env.example`, `expense_bot/__init__.py`, `expense_bot/config.py`, `config/texts.yaml`, `config/seed.yaml`
- Test: `tests/conftest.py`, `tests/test_config.py`

**Interfaces:**
- Produces:
  - `Person(id: int, name: str)`, frozen Pydantic model
  - `Settings.from_env(env: Mapping[str, str] = os.environ) -> Settings`, frozen. Fields are the lowercase names of the spec's variables, except: people are `person_a: Person` and `person_b: Person`; `admin_password` and other secrets are `SecretStr`; `data_dir` and `config_dir` are `Path`.
  - `Settings.people -> tuple[Person, Person]`, `.expenses_db -> Path`, `.conversations_db -> Path`, `.today() -> date` (in `timezone`)
  - `Texts`, a Pydantic model with `extra="forbid"`, and `load_texts(config_dir: Path) -> Texts`
  - Fixtures `settings` (temporary `data_dir`, the repo's `config/`, people `Anna` id 1 and `Bruno` id 2, group id -100) and `texts`

- [ ] **Step 1: Scaffold.** Run `git init -b main`, `uv init --bare --python 3.12`, then `uv add` and `uv add --dev` with the approved dependencies. Copy `../ExpenseTrackerBot/seed.yaml` to `config/seed.yaml`, keeping only the `taxonomy` key. `.gitignore` covers `.env`, `.env.*` (except `.env.example`), `.venv`, `data/` and caches. Copy ruff's rule selection from the old `pyproject.toml`.

- [ ] **Step 2: Write the failing tests**

```python
def test_defaults(env):                      # env: dict with only the required variables
    s = Settings.from_env(env)
    assert (s.language, s.default_currency, s.timezone) == ("Italiano", "EUR", "Europe/Rome")
    assert (s.history_messages, s.max_model_calls, s.max_message_chars) == (10, 8, 1000)
    assert (s.sql_max_rows, s.sql_timeout_seconds) == (100, 5)
    assert s.fallback_subcategory == "Spese Non Categorizzate"
    assert s.income_category == "Entrate (Lorde)"

def test_blank_optional_uses_default(env):
    assert Settings.from_env(env | {"LANGUAGE": ""}).language == "Italiano"

@pytest.mark.parametrize("name", ["TELEGRAM_BOT_TOKEN", "TELEGRAM_GROUP_ID", "PERSON_A_ID",
                                  "PERSON_B_NAME", "MODEL", "ADMIN_PASSWORD", "ADMIN_SECRET"])
def test_missing_required_names_the_variable(env, name):
    with pytest.raises(SystemExit, match=name):
        Settings.from_env({k: v for k, v in env.items() if k != name})

@pytest.mark.parametrize("change", [{"TIMEZONE": "Mars/Base"}, {"HISTORY_MESSAGES": "0"},
                                    {"PERSON_B_ID": "1"}, {"PERSON_B_NAME": "Anna"}])
def test_invalid_values_rejected(env, change):
    with pytest.raises(SystemExit):
        Settings.from_env(env | change)

def test_secrets_not_in_repr(env):
    assert env["TELEGRAM_BOT_TOKEN"] not in repr(Settings.from_env(env))

def test_env_example_lists_every_variable():
    ...  # parse .env.example keys; assert they equal Settings' variables | {"OPENROUTER_API_KEY",
         # "LANGSMITH_TRACING", "LANGSMITH_API_KEY", "LANGSMITH_PROJECT"}
```

- [ ] **Step 3: Run** `uv run pytest tests/test_config.py -v`. Expected: FAIL, no module `expense_bot.config`.

- [ ] **Step 4: Implement `config.py`, `texts.yaml` and `.env.example`.** `from_env` turns a validation error into `SystemExit` listing the variable names and never their values. `Texts` starts with these fields and Italian values; later tasks add none without also adding them here:

```yaml
shared: "👥 CONDIVISA"
personal: "🔒 PERSONALE"
settlement: "🤝 RIMBORSO"
edit: "✏️ MODIFICA"
paid_by: "pagato da {name}"
settlement_line: "{payer} → {payee}"
save: "✅ Salva"
cancel: "❌ Annulla"
saved: "✅ Salvata"
cancelled: "❌ Annullata"
not_saved: "⚠️ Non salvata"
already_decided: "Già gestita"
error: "Qualcosa è andato storto. Riprova tra poco."
too_long: "Messaggio troppo lungo (massimo {max} caratteri)."
report_name: "spese_{since}_{until}.xlsx"
report_headers: [Data, Descrizione, Totale, Categoria, Sottocategoria, Quota, "Importo {a}", "Importo {b}", "Pagato {a}", "Pagato {b}"]
report_settlement: "Rimborso"
```

- [ ] **Step 5: Run** the tests. Expected: PASS.
- [ ] **Step 6: Commit** `Add project setup and configuration`. Include the spec and plan.

---

### Task 2: Database

**Files:**
- Create: `expense_bot/db.py`
- Test: `tests/test_db.py`; add an `engine` fixture (seeded) to `tests/conftest.py`

**Interfaces:**
- Consumes: `Settings`
- Produces:
  - ORM models `Category`, `Subcategory`, `Expense`, `Settlement` with the spec's columns, plus relationships `Subcategory.category` and `Expense.subcategory`
  - `make_engine(settings) -> Engine`: WAL and `foreign_keys=ON` on every connection
  - `init_db(engine, settings) -> None`: creates tables, and seeds when `categories` is empty
  - `split(amount: Decimal, factor: Decimal) -> tuple[Decimal, Decimal]`
  - `balances(session, settings) -> dict[str, Decimal]`: positive means B owes A; zero balances are left out
  - `python -m expense_bot.db` runs `init_db`

- [ ] **Step 1: Write the failing tests**

```python
def test_split_remainder_goes_to_b():
    assert split(Decimal("20.00"), Decimal("0.6398")) == (Decimal("12.80"), Decimal("7.20"))
    assert split(Decimal("0.01"), Decimal("0.5")) == (Decimal("0.01"), Decimal("0.00"))

def test_seed_once(engine, settings):
    # 57 subcategories; rename one, call init_db again, the rename survives and count stays 57

def test_shared_shares_computed_on_insert(engine):        # 20.00 Supermercato -> 0.6398, 12.80, 7.20
def test_personal_has_no_shares(engine):                  # share_factor, share_a, share_b are None
def test_amount_edit_recomputes(engine):                  # 20 -> 30: 19.19 and 10.81
def test_category_factor_change_keeps_old_expense(engine):  # then editing amount still uses 0.6398
def test_moving_subcategory_applies_new_factor(engine):   # to "Ristoranti e Bar": factor 0.5
def test_kind_change_sets_or_clears_shares(engine):

def test_balance(engine, settings):
    # Anna pays 20 Supermercato (+7.20), Bruno pays 10 Ristoranti e Bar (-5.00): {"EUR": 2.20}
    # a personal expense changes nothing; Bruno pays back 2.20: {}
    # a USD expense appears under its own key

@pytest.mark.parametrize("amount", ["0", "-5"])
def test_non_positive_amount_rejected(engine, amount):    # IntegrityError, for both tables
def test_deleting_used_category_or_subcategory_refused(engine):   # IntegrityError, rows remain
```

Write each commented test out with exactly those values.

- [ ] **Step 2: Run** `uv run pytest tests/test_db.py -v`. Expected: FAIL on import.

- [ ] **Step 3: Implement `db.py`.** Register one function for the `before_insert` and `before_update` mapper events of `Expense`. It reads the factor through the event's connection when `share_factor` is empty or `subcategory_id` changed, then sets the shares with `split`. Quantize the amount to cents first. Money columns are `Numeric(10, 2)` and factors `Numeric(5, 4)`. Use check constraints for positive amounts and valid kinds, and `passive_deletes="all"` on the parent relationships. `balances` sums `Decimal` values in Python.

- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `Add expense database`

---

### Task 3: Admin page

**Files:**
- Create: `expense_bot/admin.py`
- Test: `tests/test_admin.py`

**Interfaces:**
- Consumes: Task 2 models, `make_engine`
- Produces: `create_app(settings: Settings, engine: Engine) -> Starlette`; `python -m expense_bot.admin` serves it with uvicorn on `0.0.0.0:8000` inside the container

- [ ] **Step 1: Write the failing tests**, using Starlette's `TestClient`

```python
def test_requires_login(client):          # GET /admin/expense/list redirects to /admin/login
def test_wrong_password_refused(client):
def test_create_expense_computes_shares(logged_in, engine):
    # the create form lists "Supermercato" as an option and has no share_a field;
    # posting 20.00 shared gives share_a 12.80
def test_edit_expense_recomputes(logged_in, engine):      # 20 -> 30 gives 19.19
def test_can_delete_expense(logged_in, engine):
```

- [ ] **Step 2: Run** them. Expected: FAIL on import.
- [ ] **Step 3: Implement.** One `ModelView` per table with search, sorting and newest first for expenses. `kind`, `person` and `currency` are select fields; people come from settings. An `AuthenticationBackend` compares both credentials with `secrets.compare_digest` and stores a flag in the session signed with `admin_secret`. The session cookie uses `same_site="strict"`.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Check by eye.** Start it against a temporary `DATA_DIR`, then add and edit an expense in a browser. If it is awkward to use, stop and tell the owner, as the spec requires.
- [ ] **Step 6: Commit** `Add admin page`

---

### Task 4: Read-only SQL and Excel report

**Files:**
- Create: `expense_bot/queries.py`, `expense_bot/report.py`
- Test: `tests/test_queries.py`, `tests/test_report.py`

**Interfaces:**
- Consumes: Task 2 models, `Settings`, `Texts`
- Produces:
  - `run_query(settings: Settings, sql: str) -> str`: a header line plus rows separated by ` | `, or `Error: ...`
  - `schema() -> str`: the `CREATE TABLE` statements, for the prompt
  - `build_report(engine, settings, texts, since: date, until: date) -> Path | None`: a file in a new temporary directory, or `None` when empty

- [ ] **Step 1: Write the failing tests**

```python
def test_select(...):                     # returns header and values
@pytest.mark.parametrize("sql", ["DELETE FROM expenses", "UPDATE expenses SET amount = 1",
    "DROP TABLE expenses", "ATTACH '/data/conversations.db' AS c", "SELECT 1; SELECT 2"])
def test_writes_and_tricks_refused(...):  # starts with "Error", row count unchanged
def test_row_cap(...):                    # SQL_MAX_ROWS=2: two rows and a "truncated" line
def test_timeout(...):                    # endless recursive CTE with a 1 s limit returns "Error"

def test_report_contents(...):
    # EUR and USD sheets, headers with real names, date order, settlement row bold,
    # different fill per payer, share values 12.80 and 7.20, personal expense absent
def test_report_dates_inclusive(...):
def test_empty_period_returns_none(...):
def test_text_starting_with_equals_is_not_a_formula(...):  # description "=1+1" stays text
```

- [ ] **Step 2: Run** them. Expected: FAIL on import.
- [ ] **Step 3: Implement.** `run_query` opens `file:...?mode=ro` with the standard `sqlite3` module, calls `setlimit(SQLITE_LIMIT_ATTACHED, 0)`, and uses `set_progress_handler` for the time limit. The report follows `../ExpenseTrackerBot/expenses/agent/reports.py` for colours and layout, with none of its argument repair code. Set the description cell's `data_type` to `"s"`.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `Add read-only queries and Excel report`

---

### Task 5: Tools and validation

**Files:**
- Create: `expense_bot/tools.py`
- Test: `tests/test_tools.py`

**Interfaces:**
- Consumes: Tasks 2 and 4
- Produces:
  - `ChatContext(kind: Literal["shared", "personal"], person: str)`, frozen dataclass; `person` is the sender
  - `WRITE_TOOLS: frozenset[str]` = `add_shared_expense`, `add_personal_expense`, `edit_expense`, `add_settlement`
  - `build_tools(engine, settings, texts, kind) -> list[BaseTool]`, following the spec's table
  - `check_write(engine, settings, ctx: ChatContext, tool: BaseTool, args: dict) -> str | None`: an error for the model, or `None`

`occurred_on` is required, so a card approved after midnight keeps the date it showed. `currency` stays optional.

- [ ] **Step 1: Write the failing tests**

```python
def test_toolsets(...):       # group has 6 tools; private has add_personal_expense and
                              # neither add_shared_expense nor add_settlement
def test_add_shared(...):     # saved with payer, default currency and shares
def test_add_personal_owner_from_context(...):   # person == ctx.person
def test_edit_changes_only_given_fields(...):
def test_settlement(...):
def test_database_failure_is_error_message(...):  # engine raises OperationalError:
                              # ToolMessage status "error", nothing raised
def test_report_tool(...):    # artifact is the file path; None when the period is empty

# check_write returns None for valid arguments, and for these an error containing:
#   subcategory "Pizza"            -> every valid subcategory name
#   payer "Carla"                  -> "Anna" and "Bruno"
#   amount 0, -1, nan, 0.001       -> "amount"
#   occurred_on "2026-02-31"       -> "occurred_on"
#   currency "euro"                -> "currency"
#   edit of an unknown id          -> "id"
#   edit of a shared expense from a private chat, of the partner's personal expense,
#     or of a personal expense from the group -> "cannot be edited"
#   edit with no changed field, or with payer on a personal expense -> an error
```

- [ ] **Step 2: Run** them. Expected: FAIL on import.
- [ ] **Step 3: Implement.** Tools are closures over `engine` and receive `ChatContext` through a `ToolRuntime` parameter, which the model does not see. `check_write` first validates against `tool.tool_call_schema`, because LangChain would otherwise do so only after approval. Then it checks the database rules. Amount is `Annotated[float, Field(gt=0, allow_inf_nan=False)]`, converted with `Decimal(str(x))` and rejected if it rounds to zero. Write tools turn `SQLAlchemyError` into `ToolException` with `handle_tool_error=True`. `export_report` uses `response_format="content_and_artifact"`. `get_balance` answers in words, such as `Bruno owes Anna 7.20 EUR`.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `Add agent tools and validation`

---

### Task 6: Agent and conversation

**Files:**
- Create: `expense_bot/middleware.py`, `expense_bot/agent.py`, `config/prompt.md`, `config/examples_shared.md`, `config/examples_personal.md`
- Test: `tests/fakes.py`, `tests/test_agent.py`

**Interfaces:**
- Consumes: Task 5
- Produces:
  - `build_middleware(engine, settings) -> list[AgentMiddleware]`, in the spec's order
  - `Card(id: str, tool: str, args: dict)`, frozen; `id` is the interrupt id
  - `Turn(reply: str | None, cards: list[Card], report: Path | None)`, frozen
  - `Outcome = Literal["saved", "cancelled", "failed"]`
  - `class Conversation(engine, settings, texts, model, saver)` with:
    - `async open_cards(chat_id: int, ctx) -> list[Card]`
    - `async cancel_open(chat_id: int, ctx) -> list[Card]`: the cards it cancelled
    - `async send(chat_id: int, ctx, text: str) -> Turn`: assumes no open cards
    - `async decide(chat_id: int, ctx, card_id: str, approve: bool) -> tuple[Outcome, Turn] | None`: `None` when the card is not open
    - `async compact() -> None`
  - `build_model(settings) -> BaseChatModel`
  - `tests/fakes.py`: `ScriptedModel(messages)`, a `GenericFakeChatModel` whose `bind_tools` returns itself and which records each input in `.seen`; an exception in the script is raised

- [ ] **Step 1: Write the failing tests**

```python
def test_card_then_save(...):         # one card, nothing saved; approve -> "saved", one row,
                                      # one model call in total, reply None
def test_cancel_is_silent(...):       # "cancelled", no rows, no further model call; the next
                                      # model input contains "Cancelled by the user"
def test_invalid_subcategory_never_shows_card(...):   # bad then good: one card, two calls
def test_two_expenses_two_cards(...): # approve one: the other stays open and nothing is
                                      # listed as new; then cancel it
def test_save_plus_invalid_continues(...):  # one valid, one invalid call: after Save the
                                      # model is called again and can fix the second
def test_failed_save(...):            # "failed", and the model explains
def test_decide_unknown_card(...):    # None
def test_card_survives_restart(...):  # new saver and Conversation on the same file: approve works
def test_history_trimmed(...):        # 12 plain turns: the model sees at most 10 messages plus
                                      # the system prompt, and the first is human
def test_long_turn_not_cut(...):      # HISTORY_MESSAGES=2 with three read tool calls: every
                                      # tool result keeps its call
def test_model_error_then_recovery(...):  # send raises; the next send works
def test_call_limit(...):             # MAX_MODEL_CALLS=2 with endless reads raises
def test_threads_are_separate(...):   # the private chat's history is not in the group's input
def test_group_message_has_sender(...):   # "Anna: Eurospin 20" in the group, no prefix in private
def test_compact(...):                # checkpoint rows per idle thread drop to 1, history is kept,
                                      # and an open card is untouched
def test_prompt_filled(...):          # today, names, language, all subcategories; no "{" left
                                      # over; the private prompt has no add_shared_expense
```

- [ ] **Step 2: Run** them. Expected: FAIL on import.

- [ ] **Step 3: Implement `middleware.py`.** Decisions the tests do not show:
  - Stop looks at the trailing `ToolMessage`s from `WRITE_TOOLS`. It ends the run if **any** was cancelled, or if **every** trailing tool message is a successful write.
  - The cancel text is the constant `CANCELLED = "Cancelled by the user. Nothing was saved."`, used in the rejection and in Stop. It is a protocol marker for the model, not a user-facing text.
  - Trim uses `trim_messages(strategy="last", token_counter=len, start_on="human")` with `REMOVE_ALL_MESSAGES`, and does nothing if the result is empty.
  - Validate is an async `wrap_tool_call` and applies only to `WRITE_TOOLS`.
  - `ModelCallLimitMiddleware(run_limit=settings.max_model_calls, exit_behavior="error")`.
  - `HumanInTheLoopMiddleware` comes last, with `interrupt_mode="per_call"`.

- [ ] **Step 4: Implement `agent.py`.** Decisions:
  - Two `create_agent` instances with `context_schema=ChatContext`, chosen by `ctx.kind`. `thread_id` is the chat id. Every call passes `context=ctx` and `durability="exit"`.
  - Resume with `Command(resume={card_id: {"type": "approve"}})`, or `{"type": "reject", "message": CANCELLED}`.
  - The outcome comes from the `ToolMessage` in the result with the card's `tool_call_id`: success is saved, `CANCELLED` in the text is cancelled, anything else is failed.
  - `Turn.cards` lists only cards that were not open before the call. `reply` is the final AI text of this turn. `report` is an artifact produced after the last human message.
  - `compact` covers the group and both private chats. For idle threads it reads the messages, calls `adelete_thread`, then `aupdate_state(..., as_node="__start__")`.
  - `build_model` calls `init_chat_model(settings.model)`, adding `base_url` only when set.

- [ ] **Step 5: Write the prompt files.** Take the text from the spec. `prompt.md` holds everything up to `# Examples`, plus `{schema}` with the instruction to use `ROUND(SUM(amount), 2)` and to filter by `kind`, and ends with `{examples}`. Split the examples by chat, add `occurred_on` to every add and settlement example, and write the private ones with `add_personal_expense` and no sender prefix. Use `{today}` and `{yesterday}`.

- [ ] **Step 6: Run** the tests. Expected: PASS.
- [ ] **Step 7: Commit** `Add agent with human approval`

---

### Task 7: Cards

**Files:**
- Create: `expense_bot/cards.py`
- Test: `tests/test_cards.py`

**Interfaces:**
- Consumes: `Card`, `ChatContext`, `split`, `Texts`
- Produces: `render_card(engine, settings, texts, ctx, card) -> str`

- [ ] **Step 1: Write the failing tests**, comparing full text

```python
def test_shared_card(...):
    assert render_card(...) == (
        "👥 CONDIVISA\n🛒 Supermercato · Eurospin\n"
        "20,00 EUR · 26/12/2026 · pagato da 👤 Anna\n👤 Anna 12,80 / 👤 Bruno 7,20")
def test_personal_card(...):          # personal header, no payer, no shares
def test_card_without_description(...):   # no trailing " · "
def test_edit_card(...):              # "20,00 → 45,00"; only changed fields, plus new shares
def test_settlement_card(...):        # "👤 Bruno → 👤 Anna", amount, date
def test_thousands(...):              # 1234.5 -> "1.234,50"
```

- [ ] **Step 2: Run** them. Expected: FAIL on import.
- [ ] **Step 3: Implement.** Separators and date format come from `settings.locale`. Emojis come from the database.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `Add approval cards`

---

### Task 8: Telegram

**Files:**
- Create: `expense_bot/telegram.py`
- Test: `tests/test_telegram.py`

**Interfaces:**
- Consumes: `Conversation`, `render_card`
- Produces:
  - `chat_context(settings, chat_id: int, user_id: int) -> ChatContext | None`
  - `class Bot(settings, texts, engine, conversation)` with async `on_message(update, context)`, `on_tap(update, context)` and `on_error(update, context)`
  - `python -m expense_bot.telegram` runs the bot

- [ ] **Step 1: Write the failing tests**, with `AsyncMock` updates

```python
@pytest.mark.parametrize("chat, user, kind, person", [
    (-100, 1, "shared", "Anna"), (-100, 2, "shared", "Bruno"), (1, 1, "personal", "Anna"),
    (-100, 3, None, None), (3, 3, None, None), (-200, 1, None, None), (2, 1, None, None)])
def test_access(...):

def test_stranger_gets_no_reply_and_no_model_call(...):    # message and button tap
def test_card_sent_with_buttons(...):    # callback data at most 64 bytes
def test_save_updates_card(...):         # card text plus "✅ Salvata", buttons removed
def test_failed_save_updates_card(...):  # "⚠️ Non salvata"
def test_partner_can_save(...):
def test_double_tap_saves_once(...):     # second tap answers "Già gestita"
def test_new_message_cancels_open_cards(...):   # old card edited to "❌ Annullata", then handled
def test_tap_from_another_chat_refused(...):
def test_too_long_message(...):          # 1001 characters: too_long text, no model call
def test_model_error_replies(...):       # error text sent
def test_long_reply_split(...):          # 5000 characters: two messages, nothing lost
def test_reply_has_no_parse_mode(...):
def test_report_sent_and_file_removed(...):
```

- [ ] **Step 2: Run** them. Expected: FAIL on import.
- [ ] **Step 3: Implement.** Callback data is `s:<card id>` or `c:<card id>`. A dict in memory maps card ids to Telegram message ids, used only to edit superseded cards. After a restart, a superseded card keeps its buttons until tapped, and then loses them. Handlers accept new text messages only (`filters.UpdateType.MESSAGE & filters.TEXT & ~filters.COMMAND`), and updates are processed one at a time, which is the library's default. The entry point opens `AsyncSqliteSaver` and calls `compact()` in `post_init`, closes it in `post_shutdown`, and polls with `allowed_updates=["message", "callback_query"]`. Set the `httpx` logger to WARNING, because its INFO logs contain the bot token.
- [ ] **Step 4: Run** the tests. Expected: PASS.
- [ ] **Step 5: Commit** `Add Telegram bot`

---

### Task 9: Docker, README and live check

**Files:**
- Create: `Dockerfile`, `.dockerignore`, `compose.yaml`, `README.md`

- [ ] **Step 1: Write the Dockerfile.** Base `python:3.12-slim`, uv copied from its official image, `uv sync --frozen --no-dev`, a non-root user that owns `/data`. `.dockerignore` excludes `.env*`, `.git`, `.venv`, tests and docs.

- [ ] **Step 2: Write `compose.yaml`** with three services from one image:
  - `init` runs `python -m expense_bot.db` once.
  - `bot` and `admin` wait for `init` with `service_completed_successfully` and use `restart: unless-stopped`.
  - All mount the named volume `data` at `/data` and `./config` read-only at `/config`, and use `env_file: ${ENV_FILE:-.env}`, `read_only: true`, `tmpfs: /tmp`, `cap_drop: [ALL]` and `no-new-privileges`.
  - Only `admin` publishes a port: `${ADMIN_BIND:-127.0.0.1}:${ADMIN_PORT:-8000}:8000`.

- [ ] **Step 3: Check the containers** with a throwaway env file of dummy values

Run: `docker compose --env-file "$F" -p expenses-test config -q`, then `ENV_FILE="$F" docker compose --env-file "$F" -p expenses-test up --build -d init admin`
Expected: `init` exits 0, the admin login page answers on `127.0.0.1`, and `docker compose exec admin id -u` is not 0. Then remove only this test project and its volume.

- [ ] **Step 4: Write the README**, one page: BotFather setup (privacy mode off, block new groups after joining), finding ids, env files, dev and production commands, changing categories, texts and prompt, the SSH tunnel, turning LangSmith off, and a note that there is no automatic backup yet. Also note that a group's id changes if Telegram upgrades it to a supergroup.

- [ ] **Step 5: Live check with the owner.** They create the dev bot, the dev group and `.env.dev`. In both chats try: a new expense, Cancel, a correction by message, two expenses at once, an edit, a payback, a question, the Excel report, and a restart with a card open. Confirm that traces appear in LangSmith, and tune the prompt from them.

- [ ] **Step 6: Commit** `Add Docker setup and README`
