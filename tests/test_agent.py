import asyncio
import re
import shutil
import sqlite3
from contextlib import closing
from dataclasses import replace
from unittest.mock import Mock

import httpx
import pytest
from langchain_core.exceptions import (
    ModelAPIError,
    ModelAuthenticationError,
    ModelConnectionError,
    ModelNotFoundError,
    ModelPermissionDeniedError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy import select
from sqlalchemy.orm import Session

from expense_bot.agent.agent import (
    build_agent,
    build_model,
    build_thread,
    compact_storage,
    run_agent,
)
from expense_bot.agent.middleware import build_prompt, check_prompts
from expense_bot.agent.tools import WRITE_TOOLS_BY_KIND, is_allowed
from expense_bot.config import Settings
from expense_bot.db import Expense, Settlement, Subcategory, find_by_name
from tests.fakes import (
    ANNA,
    GROUP,
    PERSONAL_ARGS,
    ScriptedModel,
    answered,
    calls,
    query,
    read,
    refused,
    shared,
)


@pytest.fixture
def amounts(engine):
    def _amounts():
        with Session(engine) as session:
            return [int(a) for a in session.scalars(select(Expense.amount).order_by(Expense.id))]

    return _amounts


@pytest.mark.parametrize(
    ("ctx", "call", "table"),
    [
        (GROUP, shared(), Expense),
        (
            GROUP,
            ("add_settlement", {"payer": "Anna", "amount": 20, "occurred_on": "2026-12-26"}),
            Settlement,
        ),
        (ANNA, ("add_personal_expense", PERSONAL_ARGS), Expense),
    ],
)
def test_every_write_tool_saves_only_after_approval(talk, engine, ctx, call, table):
    model = ScriptedModel(calls(call))

    def saved():
        with Session(engine) as session:
            return [int(row.amount) for row in session.scalars(select(table))]

    async def scenario(phone):
        (card,) = await phone.write(ctx, "prova")
        assert saved() == []
        assert await phone.tap(ctx, card) == []
        assert card.text.endswith("✅ Salvata")

    talk(model, scenario)
    assert saved() == [20]
    assert len(model.seen) == 1


def test_cancel_is_silent(talk, amounts):
    model = ScriptedModel(calls(shared()), calls(shared(25)))

    async def scenario(phone):
        (card,) = await phone.write(GROUP, "Eurospin 20")
        assert await phone.tap(GROUP, card, 1) == []
        assert card.text.endswith("❌ Annullata")
        assert len(model.seen) == 1
        (card,) = await phone.write(GROUP, "no, erano 25")
        assert "25,00 EUR" in card.text

    talk(model, scenario)
    assert amounts() == []
    assert any("Cancelled by the user" in str(m.content) for m in model.seen[1])


def test_outcome_when_the_model_repeats_an_id(talk, texts, lose_results, engine):
    """Some models start again from the same id at each answer."""

    def propose(amount):
        answer = calls(shared(amount))
        answer.tool_calls[0]["id"] = "call_0"
        return answer

    async def scenario(phone):
        await phone.write(GROUP, "Eurospin 20")
        (card,) = await phone.write(GROUP, "no, 25")
        await phone.tap(GROUP, card)
        assert card.text.endswith(texts.saved)
        (card,) = await phone.write(GROUP, "Coop 30")
        with lose_results(phone.bot):
            await phone.tap(GROUP, card)
        assert card.text.endswith(texts.unknown_outcome)
        (card,) = await phone.write(GROUP, "Lidl 40")
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE expenses")
        await phone.tap(GROUP, card)
        assert card.text.endswith(texts.not_saved)

    script = [propose(amount) for amount in (20, 25, 30, 40)]
    talk(ScriptedModel(*script, "Non salvata."), scenario)


def test_new_message_cancels_every_card(talk, amounts):
    model = ScriptedModel(calls(shared(1), shared(2), shared(3, subcategory="Pizza")), "ciao")

    async def scenario(phone):
        cards = await phone.write(GROUP, "tre spese")
        assert read(await phone.write(GROUP, "ciao")) == ["ciao"]
        assert [card.text.endswith("❌ Annullata") for card in cards] == [True, True]

    talk(model, scenario)
    assert amounts() == []
    assert len(model.seen) == 2


def test_invalid_subcategory_never_shows_card(talk):
    model = ScriptedModel(calls(shared(subcategory="Pizza")), calls(shared()))

    async def scenario(phone):
        (card,) = await phone.write(GROUP, "Pizza 20")
        assert "Supermercato" in card.text

    talk(model, scenario)
    assert "Unknown subcategory" in model.seen[1][-1].content


def test_two_expenses_two_cards(talk, amounts):
    model = ScriptedModel(calls(shared(50), shared(32)))

    async def scenario(phone):
        first, second = await phone.write(GROUP, "benzina e pizza")
        assert await phone.tap(GROUP, second) == []
        assert amounts() == [32]
        assert first.buttons
        assert await phone.tap(GROUP, first, 1) == []
        assert first.text.endswith("❌ Annullata")

    talk(model, scenario)
    assert amounts() == [32]


def test_cards_follow_the_order_of_the_proposals(talk, monkeypatch):
    """LangGraph gives the interrupts in no fixed order."""

    async def shuffle(*args):
        output = await run_agent(*args)
        return replace(output, interrupts=output.interrupts[::-1])

    async def scenario(phone):
        for run in (run_agent, shuffle):
            monkeypatch.setattr("expense_bot.chat.bot.run_agent", run)
            cards = await phone.write(GROUP, "tre spese")
            prices = [card.text.splitlines()[2].split(" EUR")[0] for card in cards]
            assert prices == ["1,00", "2,00", "3,00"]

    three = [calls(shared(1), shared(2), shared(3)) for _ in range(2)]
    talk(ScriptedModel(*three), scenario)


def test_save_plus_invalid_continues(talk, amounts):
    model = ScriptedModel(calls(shared(1), shared(2, payer="Carla")), calls(shared(2)))

    async def scenario(phone):
        (card,) = await phone.write(GROUP, "due spese")
        (new,) = await phone.tap(GROUP, card)
        assert card.text.endswith("✅ Salvata")
        assert "2,00 EUR" in new.text

    talk(model, scenario)
    assert amounts() == [1]


def test_crash_while_saving_is_a_failed_card(talk, amounts, monkeypatch):
    model = ScriptedModel(calls(shared()), "Non l'ho salvata.", "ciao")

    def crash(*_):
        raise RuntimeError("crash")

    async def scenario(phone):
        (card,) = await phone.write(GROUP, "Eurospin 20")
        monkeypatch.setattr("expense_bot.agent.tools.find_by_name", crash)
        assert read(await phone.tap(GROUP, card)) == ["Non l'ho salvata."]
        assert card.text.endswith("⚠️ Non salvata")
        assert read(await phone.write(GROUP, "ciao")) == ["ciao"]

    talk(model, scenario)
    assert amounts() == []


@pytest.mark.parametrize(
    "call",
    [("get_balance", {}), ("query_expenses", {"sql": "SELECT '\ud800'"}), shared(1e30)],
)
def test_tool_failure_goes_back_to_the_model(talk, monkeypatch, call):
    model = ScriptedModel(calls(call), "Non riesco.", "ciao")

    def crash(*_):
        raise RuntimeError("secret detail")

    monkeypatch.setattr("expense_bot.agent.tools.compute_balance", crash)

    async def scenario(phone):
        assert read(await phone.write(GROUP, "prova")) == ["Non riesco."]
        assert read(await phone.write(GROUP, "ciao")) == ["ciao"]

    talk(model, scenario)
    result = model.seen[1][-1]
    assert result.status == "error"
    assert "secret detail" not in result.content


@pytest.mark.parametrize(
    ("ctx", "tools"),
    [
        (GROUP, {"export_shared_report", "add_shared_expense", "add_settlement"}),
        (ANNA, {"export_personal_report", "add_personal_expense"}),
    ],
)
def test_model_is_offered_the_tools_of_the_chat(talk, ctx, tools):
    model = ScriptedModel("ciao")

    async def scenario(phone):
        await phone.write(ctx, "ciao")

    talk(model, scenario)
    show = {"show_category_totals", "show_expenses", "show_monthly_trend"}
    assert model.offered == [{"get_balance", "query_expenses"} | show | tools]


@pytest.mark.parametrize(
    ("ctx", "call"),
    [
        (GROUP, ("add_personal_expense", PERSONAL_ARGS)),
        (ANNA, shared()),
        (ANNA, ("add_settlement", {"payer": "Anna", "amount": 5, "occurred_on": "2026-12-26"})),
        (GROUP, ("export_personal_report", {})),
        (ANNA, ("export_shared_report", {})),
        (ANNA, ("no_such_tool", {})),
    ],
)
def test_tool_of_another_chat_is_refused(talk, add, ctx, call):
    """A model can call a tool it was not offered."""
    add()
    model = ScriptedModel(calls(call), "Non riesco.")

    async def scenario(phone):
        assert read(await phone.write(ctx, "prova")) == ["Non riesco."]
        assert phone.chats[ctx.chat_id].files == []

    talk(model, scenario)
    assert "does not exist in this chat" in model.seen[1][-1].content


def test_interrupted_tool_call_is_repaired(talk):
    model = ScriptedModel("uno", "due")

    async def scenario(phone):
        await phone.write(GROUP, "a")
        lost = {"messages": [calls(query(), query())]}
        await phone.bot._agent.aupdate_state(build_thread(GROUP.chat_id), lost, as_node="model")
        assert read(await phone.write(GROUP, "b")) == ["due"]

    talk(model, scenario)
    assert [m.type for m in model.seen[1][1:]] == ["human", "ai", "ai", "tool", "tool", "human"]


@pytest.fixture
def one_second(env):
    return Settings.from_env(env | {"MODEL_TIMEOUT_SECONDS": "1"})


def test_slow_model_times_out(talk, texts, one_second, caplog):
    async def slow():
        await asyncio.sleep(30)

    async def scenario(phone):
        assert read(await phone.write(GROUP, "ciao")) == [texts.model_slow]
        assert read(await phone.write(GROUP, "ci sei?")) == ["eccomi"]

    talk(ScriptedModel(slow, "eccomi"), scenario, settings=one_second)
    assert "Model slow: no answer in 1 s" in caplog.text


def test_time_limit_covers_every_call_of_a_message(talk, texts, one_second):
    async def look():
        await asyncio.sleep(0.6)
        return calls(query())

    async def scenario(phone):
        assert read(await phone.write(GROUP, "quanto?")) == [texts.model_slow]

    model = ScriptedModel(look, look, "fatto")
    talk(model, scenario, settings=one_second)
    assert len(model.seen) == 2


def test_a_tap_has_its_own_time_limit(talk, one_second):
    async def answer():
        await asyncio.sleep(0.6)
        return "fatto"

    async def propose():
        await asyncio.sleep(0.6)
        return calls(shared(), query())

    async def scenario(phone):
        (card,) = await phone.write(GROUP, "20, e quanto dobbiamo?")
        assert read(await phone.tap(GROUP, card)) == ["fatto"]

    talk(ScriptedModel(propose, answer), scenario, settings=one_second)


BUSY = [
    refused(429),
    refused(408),
    refused(502, status=200),
    refused(402, {"limit_source": "openrouter_in_flight_budget"}),
    httpx.Response(200, json={"strange": True}),
    httpx.RemoteProtocolError("dropped"),
]


@pytest.mark.parametrize("failure", BUSY)
def test_busy_model_is_tried_again(talk, provider, failure):
    model, waiting = provider(failure, failure, answered("eccomi"))

    async def scenario(phone):
        assert read(await phone.write(GROUP, "ciao")) == ["eccomi"]

    talk(model, scenario)
    assert waiting == []


@pytest.mark.parametrize(
    ("response", "reason", "level", "attempts"),
    [
        (refused(429), "busy", "WARNING", 3),
        (refused(402), "credit", "ERROR", 1),
        (refused(402, {"limit_source": "openrouter_credits"}), "credit", "ERROR", 1),
        (refused(402, status=200), "credit", "ERROR", 1),
        (refused(403, {"limit_source": "openrouter_key_limit"}), "credit", "ERROR", 1),
        (refused(403, {"reasons": ["violence"], "flagged_input": "x"}), "refused", "ERROR", 1),
        (refused(403), "refused", "ERROR", 1),
        (refused(401), "setup", "ERROR", 1),
        (refused(404), "setup", "ERROR", 1),
    ],
)
def test_known_failure(talk, provider, texts, caplog, response, reason, level, attempts):
    """The person reads its text, and the log has one line without the words of the provider."""
    model, waiting = provider(*[response] * 4)

    async def scenario(phone):
        assert read(await phone.write(ANNA, "ciao")) == [getattr(texts, f"model_{reason}")]

    talk(model, scenario)
    assert len(waiting) == 4 - attempts
    (line,) = [record for record in caplog.records if record.name == "expense_bot.chat.bot"]
    assert (line.levelname, line.exc_info) == (level, None)
    assert line.getMessage().startswith(f"Model {reason}: ")
    assert line.getMessage().endswith("(chat personal)")
    assert "secret detail" not in caplog.text


class OutOfCredit(ModelRateLimitError):
    """What OpenAI raises when the credit is used up."""

    status_code = 429
    code = "insufficient_quota"


class ServerDown(Exception):
    """What the packages without the errors of LangChain raise."""

    status_code = 503


@pytest.mark.parametrize(
    ("error", "reason", "attempts"),
    [
        (ServerDown, "busy", 3),
        (ModelRateLimitError, "busy", 3),
        (ModelAPIError, "busy", 3),
        (ModelConnectionError, "busy", 3),
        (ModelTimeoutError, "busy", 3),
        (ModelAuthenticationError, "setup", 1),
        (ModelNotFoundError, "setup", 1),
        (ModelPermissionDeniedError, "refused", 1),
        (OutOfCredit, "credit", 1),
    ],
)
def test_known_failure_of_any_provider(talk, texts, caplog, monkeypatch, error, reason, attempts):
    """Most of these are the errors of LangChain, which many packages raise."""
    monkeypatch.setattr("expense_bot.agent.middleware.RETRY_DELAY_SECONDS", 0)
    model = ScriptedModel(*[error("secret detail")] * 3)

    async def scenario(phone):
        assert read(await phone.write(ANNA, "ciao")) == [getattr(texts, f"model_{reason}")]

    talk(model, scenario)
    assert len(model.seen) == attempts
    assert f"Model {reason}: " in caplog.text
    assert "secret detail" not in caplog.text


def test_unknown_failure_keeps_its_traceback(talk, provider, texts, caplog):
    model, waiting = provider(refused(400), answered("mai"))

    async def scenario(phone):
        assert read(await phone.write(ANNA, "ciao")) == [texts.error]

    talk(model, scenario)
    assert len(waiting) == 1
    (line,) = [record for record in caplog.records if record.name == "expense_bot.chat.bot"]
    assert line.levelname == "ERROR"
    assert line.exc_info


def test_saved_card_is_closed_before_the_model_answers(talk, amounts, engine, settings, texts):
    """A restart while the model answers must not offer the saved card again."""
    seen_by_restarted_bot = []

    async def answer():
        path = str(settings.app.conversations_db)
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            other = build_agent(engine, settings, texts, ScriptedModel(), saver)
            state = await other.aget_state(build_thread(GROUP.chat_id))
            seen_by_restarted_bot.append(state.interrupts)
        return "fatto"

    async def scenario(phone):
        (card,) = await phone.write(GROUP, "20, e quanto dobbiamo?")
        assert read(await phone.tap(GROUP, card)) == ["fatto"]

    talk(ScriptedModel(calls(shared(), query()), answer), scenario)
    assert seen_by_restarted_bot == [()]
    assert amounts() == [20]


@pytest.mark.parametrize("one_by_one", [True, False])
def test_cancel_works_after_the_category_changed(talk, engine, one_by_one):
    model = ScriptedModel(calls(shared()), "ciao")

    async def scenario(phone):
        (card,) = await phone.write(GROUP, "Eurospin 20")
        with Session(engine) as session, session.begin():
            find_by_name(session, Subcategory, "Supermercato").name = "Spesa"
        if one_by_one:
            await phone.tap(GROUP, card, 1)
            assert len(model.seen) == 1
        assert read(await phone.write(GROUP, "ciao")) == ["ciao"]
        assert card.text.endswith("❌ Annullata")

    talk(model, scenario)
    assert len(model.seen) == 2


def test_card_survives_restart(talk, amounts, settings):
    async def ask(phone):
        return await phone.write(GROUP, "Eurospin 20")

    (card,) = talk(ScriptedModel(calls(shared())), ask)

    async def approve(phone):
        agent = phone.bot._agent
        await compact_storage(agent, agent.checkpointer, settings)
        await phone.tap(GROUP, card)

    talk(ScriptedModel(), approve)
    assert card.text.endswith("✅ Salvata")
    assert amounts() == [20]


def test_history_trimmed(talk):
    model = ScriptedModel(*[f"risposta {i}" for i in range(12)])

    async def scenario(phone):
        for i in range(12):
            await phone.write(GROUP, f"messaggio {i}")

    talk(model, scenario)
    system, first, *rest = model.seen[-1]
    assert (system.type, first.type) == ("system", "human")
    assert len(rest) + 1 <= 10
    assert rest[-1].content == "Anna: messaggio 11"


def test_long_turn_not_cut(talk, env):
    model = ScriptedModel(calls(query()), calls(query()), calls(query()), "fatto")

    async def scenario(phone):
        assert read(await phone.write(GROUP, "quanto?")) == ["fatto"]

    talk(model, scenario, settings=Settings.from_env(env | {"HISTORY_MESSAGES": "2"}))
    messages = model.seen[-1]
    asked = [call["id"] for m in messages if m.type == "ai" for call in m.tool_calls]
    assert asked == [m.tool_call_id for m in messages if m.type == "tool"]
    assert len(asked) == 3


def test_a_failure_is_told_once_and_only_in_its_chat(talk, texts):
    model = ScriptedModel(ConnectionError("down"), "uno", "due", "tre")

    async def scenario(phone):
        for ctx in (GROUP, ANNA, GROUP, GROUP):
            await phone.write(ctx, "ciao")

    talk(model, scenario)
    told = [[m.content for m in seen].count(texts.error) for seen in model.seen]
    assert told == [0, 0, 1, 1]


BROKEN = {"name": "add_shared_expense", "args": '{"amount": 2', "id": "x", "error": None}


@pytest.mark.parametrize(
    "answer", [AIMessage(""), AIMessage(" \n"), AIMessage("", invalid_tool_calls=[BROKEN])]
)
def test_an_empty_answer_is_never_silent(talk, texts, answer):
    model = ScriptedModel(answer, "eccomi")

    async def scenario(phone):
        assert read(await phone.write(GROUP, "Eurospin 20")) == [texts.model_empty]
        await phone.write(GROUP, "perché?")

    talk(model, scenario)
    assert model.seen[1][-2].content == texts.model_empty


def test_a_file_without_a_reply_is_not_an_error(talk, add):
    add()

    async def scenario(phone):
        assert await phone.write(GROUP, "excel di dicembre") == []
        assert len(phone.chats[GROUP.chat_id].files) == 1

    talk(ScriptedModel(calls(("export_shared_report", {})), ""), scenario)


def test_call_limit(talk, texts, env, caplog):
    model = ScriptedModel(calls(query()), calls(query()), "ok")

    async def scenario(phone):
        assert read(await phone.write(GROUP, "quanto?")) == [texts.model_too_long]
        assert read(await phone.write(GROUP, "ciao")) == ["ok"]

    talk(model, scenario, settings=Settings.from_env(env | {"MAX_MODEL_CALLS": "2"}))
    assert "too_long: more than 2 calls" in caplog.text


def test_threads_are_separate_and_group_names_sender(talk):
    model = ScriptedModel("a", "b")

    async def scenario(phone):
        await phone.write(ANNA, "segreto")
        await phone.write(GROUP, "ciao")

    talk(model, scenario)
    assert [m.content for m in model.seen[0][1:]] == ["segreto"]
    assert [m.content for m in model.seen[1][1:]] == ["Anna: ciao"]


def test_report_is_sent_once(talk, add):
    add()
    model = ScriptedModel(calls(("export_shared_report", {})), "Ecco il file.", "prego")

    async def scenario(phone):
        for text in ("excel di dicembre", "grazie"):
            await phone.write(GROUP, text)
        assert len(phone.chats[GROUP.chat_id].files) == 1

    talk(model, scenario)


def test_file_of_a_failed_request_is_not_sent_later(talk, add):
    add()
    model = ScriptedModel(calls(("export_shared_report", {})), ConnectionError("down"), "ciao")

    async def scenario(phone):
        await phone.write(GROUP, "excel di dicembre")
        assert read(await phone.write(GROUP, "ciao")) == ["ciao"]
        assert phone.chats[GROUP.chat_id].files == []

    talk(model, scenario)


def test_compact(talk, settings):
    model = ScriptedModel("uno", "due", calls(shared()), "tre")

    async def compact(phone):
        agent = phone.bot._agent
        await compact_storage(agent, agent.checkpointer, settings)

    async def scenario(phone):
        await phone.write(ANNA, "a")
        await phone.write(ANNA, "b")
        await phone.write(GROUP, "Eurospin 20")
        await compact(phone)
        await phone.write(ANNA, "c")

    talk(model, scenario)
    assert [m.content for m in model.seen[-1][1:]] == ["a", "uno", "b", "due", "c"]
    talk(model, compact)
    with closing(sqlite3.connect(settings.app.conversations_db)) as connection:
        rows = connection.execute("SELECT count(*) FROM checkpoints WHERE thread_id = '1'")
        assert rows.fetchone() == (1,)


@pytest.mark.parametrize("ctx", [GROUP, ANNA])
def test_prompt_filled(engine, settings, ctx):
    prompt = build_prompt(engine, settings, ctx)
    with Session(engine) as session:
        names = session.scalars(select(Subcategory.name)).all()
    for text in (*names, "Anna", "Bruno", "Italiano", "EUR", "2026-12-26", "CREATE TABLE expenses"):
        assert text in prompt
    assert "{" not in prompt
    other = "add_personal_expense" if ctx is GROUP else "add_shared_expense"
    assert other not in prompt
    assert "share_reference is the part of Anna" in prompt


@pytest.mark.parametrize("name", ["prompt.md", "chat_shared.md", "chat_personal.md"])
@pytest.mark.parametrize("broken", [None, "{", "{typo}", "{}"])
def test_broken_prompt_file_is_named_at_startup(engine, settings, env, tmp_path, name, broken):
    check_prompts(engine, settings)
    folder = tmp_path / "config"
    shutil.copytree(settings.app.config_dir, folder)
    (folder / name).unlink()
    if broken:
        (folder / name).write_text(broken)
    with pytest.raises(SystemExit, match=name):
        check_prompts(engine, Settings.from_env(env | {"CONFIG_DIR": str(folder)}))


@pytest.mark.parametrize("ctx", [GROUP, ANNA])
def test_prompt_names_only_tools_of_the_chat(engine, settings, ctx):
    prompt = build_prompt(engine, settings, ctx)
    named = set(re.findall(r"\b(?:add|export|get|query)_\w+", prompt))
    assert named & WRITE_TOOLS_BY_KIND[ctx.kind]
    assert [name for name in named if not is_allowed(name, ctx.kind)] == []


def test_prompt_uses_current_categories(talk, engine):
    model = ScriptedModel("ok")
    with Session(engine) as session, session.begin():
        find_by_name(session, Subcategory, "Hobby").name = "Passatempi"

    async def scenario(phone):
        await phone.write(ANNA, "ciao")

    talk(model, scenario)
    assert "Passatempi" in model.seen[0][0].content


def test_build_model(env, monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)  # a failure would print a real key
    env |= {"MODEL_API_KEY": "secret-key"}
    model = build_model(Settings.from_env(env))
    assert vars(model)["openrouter_api_key"].get_secret_value() == "secret-key"
    assert type(model).__name__ == "ChatOpenRouter"
    assert vars(model)["request_timeout"] == 60_000  # milliseconds
    assert vars(model)["temperature"] == 0
    changes = {"MODEL_TEMPERATURE": "0.5", "MODEL_BASE_URL": "https://example.com/v1"}
    changed = vars(build_model(Settings.from_env(env | changes)))
    assert changed["temperature"] == 0.5
    assert "https://example.com/v1" in changed.values()


def test_without_a_key_the_provider_package_reads_its_own_variable(env, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "own-key")
    model = build_model(Settings.from_env(env))
    assert vars(model)["openrouter_api_key"].get_secret_value() == "own-key"


def test_other_providers_count_the_timeout_in_seconds(env, monkeypatch):
    build = Mock()
    monkeypatch.setattr("expense_bot.agent.agent.init_chat_model", build)
    build_model(Settings.from_env(env | {"MODEL": "anthropic:some-model"}))
    build.assert_called_once_with("anthropic:some-model", timeout=60, temperature=0)
