import asyncio
import sqlite3
from contextlib import closing
from datetime import date

import pytest
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy import select
from sqlalchemy.orm import Session

from expense_bot.agent import Conversation, build_model
from expense_bot.config import Settings
from expense_bot.db import Expense, Subcategory
from expense_bot.middleware import build_prompt
from expense_bot.tools import ChatContext
from tests.fakes import ScriptedModel, calls, query, shared

TODAY = date(2026, 12, 26)
GROUP_ID = -100
GROUP = ChatContext("shared", "Anna", TODAY)
ANNA = ChatContext("personal", "Anna", TODAY)


@pytest.fixture
def talk(engine, settings, texts):
    """Run an async scenario against a Conversation stored in the test's data folder."""

    def _talk(model, scenario, settings=settings):
        async def run():
            path = str(settings.app.conversations_db)
            async with AsyncSqliteSaver.from_conn_string(path) as saver:
                return await scenario(Conversation(engine, settings, texts, model, saver))

        return asyncio.run(run())

    return _talk


@pytest.fixture
def amounts(engine):
    def _amounts():
        with Session(engine) as session:
            return [int(a) for a in session.scalars(select(Expense.amount).order_by(Expense.id))]

    return _amounts


def test_card_then_save(talk, amounts):
    model = ScriptedModel(calls(shared()))

    async def scenario(chat):
        turn = await chat.answer_message(GROUP_ID, GROUP, "Eurospin 20")
        (card,) = turn.cards
        assert (card.tool, card.args["amount"], card.args["currency"]) == (
            "add_shared_expense",
            20,
            "EUR",
        )
        assert (turn.reply, turn.reports, amounts()) == (None, [], [])
        outcome, after = await chat.decide_card(GROUP_ID, GROUP, card.id, approve=True)
        assert (outcome, after.reply, after.cards) == ("saved", None, [])
        assert await chat.get_open_cards(GROUP_ID, GROUP) == []

    talk(model, scenario)
    assert amounts() == [20]
    assert len(model.seen) == 1


def test_cancel_is_silent(talk, amounts):
    model = ScriptedModel(calls(shared()), calls(shared(25)))

    async def scenario(chat):
        turn = await chat.answer_message(GROUP_ID, GROUP, "Eurospin 20")
        outcome, after = await chat.decide_card(GROUP_ID, GROUP, turn.cards[0].id, approve=False)
        assert (outcome, after.reply, after.cards) == ("cancelled", None, [])
        assert len(model.seen) == 1
        turn = await chat.answer_message(GROUP_ID, GROUP, "no, erano 25")
        assert turn.cards[0].args["amount"] == 25

    talk(model, scenario)
    assert amounts() == []
    assert any("Cancelled by the user" in str(m.content) for m in model.seen[1])


def test_cancel_open_cancels_every_card(talk, amounts):
    model = ScriptedModel(calls(shared(1), shared(2), shared(3, subcategory="Pizza")), "ciao")

    async def scenario(chat):
        turn = await chat.answer_message(GROUP_ID, GROUP, "tre spese")
        assert await chat.cancel_open_cards(GROUP_ID, GROUP) == turn.cards
        assert await chat.cancel_open_cards(GROUP_ID, GROUP) == []
        assert (await chat.answer_message(GROUP_ID, GROUP, "ciao")).reply == "ciao"

    talk(model, scenario)
    assert amounts() == []
    assert len(model.seen) == 2


def test_invalid_subcategory_never_shows_card(talk):
    model = ScriptedModel(calls(shared(subcategory="Pizza")), calls(shared()))

    async def scenario(chat):
        turn = await chat.answer_message(GROUP_ID, GROUP, "Pizza 20")
        assert [card.args["subcategory"] for card in turn.cards] == ["Supermercato"]

    talk(model, scenario)
    assert "Unknown subcategory" in model.seen[1][-1].content


def test_two_expenses_two_cards(talk, amounts):
    model = ScriptedModel(calls(shared(50), shared(32)))

    async def scenario(chat):
        first, second = (await chat.answer_message(GROUP_ID, GROUP, "benzina e pizza")).cards
        outcome, turn = await chat.decide_card(GROUP_ID, GROUP, second.id, approve=True)
        assert (outcome, turn.cards) == ("saved", [])
        assert await chat.get_open_cards(GROUP_ID, GROUP) == [first]
        assert amounts() == [32]
        outcome, _ = await chat.decide_card(GROUP_ID, GROUP, first.id, approve=False)
        assert outcome == "cancelled"

    talk(model, scenario)
    assert amounts() == [32]


def test_save_plus_invalid_continues(talk, amounts):
    model = ScriptedModel(calls(shared(1), shared(2, payer="Carla")), calls(shared(2)))

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP_ID, GROUP, "due spese")).cards
        outcome, turn = await chat.decide_card(GROUP_ID, GROUP, card.id, approve=True)
        assert outcome == "saved"
        assert [c.args["amount"] for c in turn.cards] == [2]

    talk(model, scenario)
    assert amounts() == [1]


def test_failed_save(talk, amounts, refuse_inserts):
    model = ScriptedModel(calls(shared()), "Non sono riuscito a salvarla.")

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP_ID, GROUP, "Eurospin 20")).cards
        outcome, turn = await chat.decide_card(GROUP_ID, GROUP, card.id, approve=True)
        assert (outcome, turn.reply) == ("failed", "Non sono riuscito a salvarla.")

    talk(model, scenario)
    assert amounts() == []


def test_crash_while_saving_is_a_failed_card(talk, amounts, monkeypatch):
    model = ScriptedModel(calls(shared()), "Non l'ho salvata.", "ciao")

    def crash(*_):
        raise RuntimeError("crash")

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP_ID, GROUP, "Eurospin 20")).cards
        monkeypatch.setattr("expense_bot.tools.find_person", crash)
        outcome, turn = await chat.decide_card(GROUP_ID, GROUP, card.id, approve=True)
        assert (outcome, turn.reply) == ("failed", "Non l'ho salvata.")
        assert (await chat.answer_message(GROUP_ID, GROUP, "ciao")).reply == "ciao"

    talk(model, scenario)
    assert amounts() == []


@pytest.mark.parametrize(
    ("ctx", "call"),
    [
        (GROUP, ("get_balance", {})),
        (GROUP, ("query_expenses", {"sql": "SELECT '\ud800'"})),
        (GROUP, shared(1e30)),
        (ANNA, ("add_settlement", {"payer": "Anna", "amount": 5, "occurred_on": "2026-12-26"})),
        (ANNA, ("no_such_tool", {})),
    ],
)
def test_tool_failure_goes_back_to_the_model(talk, monkeypatch, ctx, call):
    model = ScriptedModel(calls(call), "Non riesco.", "ciao")

    def crash(*_):
        raise RuntimeError("secret detail")

    monkeypatch.setattr("expense_bot.tools.compute_balances", crash)
    chat_id = GROUP_ID if ctx is GROUP else 1

    async def scenario(chat):
        turn = await chat.answer_message(chat_id, ctx, "prova")
        assert (turn.reply, turn.cards) == ("Non riesco.", [])
        assert (await chat.answer_message(chat_id, ctx, "ciao")).reply == "ciao"

    talk(model, scenario)
    result = model.seen[1][-1]
    assert result.status == "error"
    assert "secret detail" not in result.content


def test_interrupted_tool_call_is_repaired(talk):
    model = ScriptedModel("uno", "due")

    async def scenario(chat):
        await chat.answer_message(GROUP_ID, GROUP, "a")
        config = {"configurable": {"thread_id": str(GROUP_ID)}}
        lost = {"messages": [calls(query(), query())]}
        await chat._agents["shared"].aupdate_state(config, lost, as_node="model")
        assert (await chat.answer_message(GROUP_ID, GROUP, "b")).reply == "due"

    talk(model, scenario)
    assert [m.type for m in model.seen[1][1:]] == ["human", "ai", "ai", "tool", "tool", "human"]


def test_slow_model_times_out(talk, env):
    async def slow():
        await asyncio.sleep(30)

    model = ScriptedModel(slow, "eccomi")

    async def scenario(chat):
        with pytest.raises(TimeoutError):
            await chat.answer_message(GROUP_ID, GROUP, "ciao")
        assert (await chat.answer_message(GROUP_ID, GROUP, "ci sei?")).reply == "eccomi"

    talk(model, scenario, Settings.from_env(env | {"MODEL_TIMEOUT_SECONDS": "1"}))


def test_saved_card_is_closed_before_the_model_answers(talk, amounts, engine, settings, texts):
    """A restart while the model answers must not offer the saved card again."""
    seen_by_restarted_bot = []

    async def answer():
        path = str(settings.app.conversations_db)
        async with AsyncSqliteSaver.from_conn_string(path) as saver:
            other = Conversation(engine, settings, texts, ScriptedModel(), saver)
            seen_by_restarted_bot.append(await other.get_open_cards(GROUP_ID, GROUP))
        return "fatto"

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP_ID, GROUP, "20, e quanto dobbiamo?")).cards
        outcome, turn = await chat.decide_card(GROUP_ID, GROUP, card.id, approve=True)
        assert (outcome, turn.reply) == ("saved", "fatto")

    talk(ScriptedModel(calls(shared(), query()), answer), scenario)
    assert seen_by_restarted_bot == [[]]
    assert amounts() == [20]


def test_saved_even_if_the_model_fails_afterwards(talk, amounts, texts):
    model = ScriptedModel(calls(shared(), query()), ConnectionError("down"))

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP_ID, GROUP, "20, e quanto dobbiamo?")).cards
        outcome, turn = await chat.decide_card(GROUP_ID, GROUP, card.id, approve=True)
        assert (outcome, turn.reply, turn.cards) == ("saved", texts.error, [])

    talk(model, scenario)
    assert amounts() == [20]


@pytest.mark.parametrize("one_by_one", [True, False])
def test_cancel_works_after_the_category_changed(talk, engine, one_by_one):
    model = ScriptedModel(calls(shared()), "ciao")

    async def scenario(chat):
        (card,) = (await chat.answer_message(GROUP_ID, GROUP, "Eurospin 20")).cards
        with Session(engine) as session, session.begin():
            session.scalars(select(Subcategory).filter_by(name="Supermercato")).one().name = "Spesa"
        if one_by_one:
            outcome, _ = await chat.decide_card(GROUP_ID, GROUP, card.id, approve=False)
            assert outcome == "cancelled"
        else:
            assert await chat.cancel_open_cards(GROUP_ID, GROUP) == [card]
        assert await chat.get_open_cards(GROUP_ID, GROUP) == []
        assert len(model.seen) == 1
        assert (await chat.answer_message(GROUP_ID, GROUP, "ciao")).reply == "ciao"

    talk(model, scenario)


def test_decide_unknown_or_decided_card(talk, amounts):
    model = ScriptedModel(calls(shared()))

    async def scenario(chat):
        assert await chat.decide_card(GROUP_ID, GROUP, "nope", approve=True) is None
        (card,) = (await chat.answer_message(GROUP_ID, GROUP, "Eurospin 20")).cards
        assert await chat.decide_card(1, ANNA, card.id, approve=True) is None
        await chat.decide_card(GROUP_ID, GROUP, card.id, approve=True)
        assert await chat.decide_card(GROUP_ID, GROUP, card.id, approve=True) is None

    talk(model, scenario)
    assert amounts() == [20]


def test_card_survives_restart(talk, amounts):
    async def ask(chat):
        return (await chat.answer_message(GROUP_ID, GROUP, "Eurospin 20")).cards

    (card,) = talk(ScriptedModel(calls(shared())), ask)

    async def approve(chat):
        await chat.compact_storage()
        return await chat.decide_card(GROUP_ID, GROUP, card.id, approve=True)

    outcome, _ = talk(ScriptedModel(), approve)
    assert outcome == "saved"
    assert amounts() == [20]


def test_history_trimmed(talk):
    model = ScriptedModel(*[f"risposta {i}" for i in range(12)])

    async def scenario(chat):
        for i in range(12):
            await chat.answer_message(GROUP_ID, GROUP, f"messaggio {i}")

    talk(model, scenario)
    system, first, *rest = model.seen[-1]
    assert (system.type, first.type) == ("system", "human")
    assert len(rest) + 1 <= 10
    assert rest[-1].content == "Anna: messaggio 11"


def test_long_turn_not_cut(talk, env):
    model = ScriptedModel(calls(query()), calls(query()), calls(query()), "fatto")

    async def scenario(chat):
        assert (await chat.answer_message(GROUP_ID, GROUP, "quanto?")).reply == "fatto"

    talk(model, scenario, Settings.from_env(env | {"HISTORY_MESSAGES": "2"}))
    messages = model.seen[-1]
    asked = [call["id"] for m in messages if m.type == "ai" for call in m.tool_calls]
    assert asked == [m.tool_call_id for m in messages if m.type == "tool"]
    assert len(asked) == 3


def test_model_error_then_recovery(talk):
    model = ScriptedModel(ConnectionError("down"), "eccomi")

    async def scenario(chat):
        with pytest.raises(ConnectionError):
            await chat.answer_message(GROUP_ID, GROUP, "ciao")
        assert (await chat.answer_message(GROUP_ID, GROUP, "ci sei?")).reply == "eccomi"

    talk(model, scenario)


def test_call_limit(talk, env):
    model = ScriptedModel(*[calls(query()) for _ in range(5)], "ok")

    async def scenario(chat):
        with pytest.raises(Exception, match="limit"):
            await chat.answer_message(GROUP_ID, GROUP, "quanto?")
        model.script[:] = ["ok"]
        assert (await chat.answer_message(GROUP_ID, GROUP, "ciao")).reply == "ok"

    talk(model, scenario, Settings.from_env(env | {"MAX_MODEL_CALLS": "2"}))
    assert len(model.seen) == 3


def test_threads_are_separate_and_group_names_sender(talk):
    model = ScriptedModel("a", "b")

    async def scenario(chat):
        await chat.answer_message(1, ANNA, "segreto")
        await chat.answer_message(GROUP_ID, GROUP, "ciao")

    talk(model, scenario)
    assert [m.content for m in model.seen[0][1:]] == ["segreto"]
    assert [m.content for m in model.seen[1][1:]] == ["Anna: ciao"]


def test_report_is_returned_once(talk, add):
    add()
    period = {"since": "2026-12-01", "until": "2026-12-31"}
    model = ScriptedModel(calls(("export_report", period)), "Ecco il file.", "prego")

    async def scenario(chat):
        turn = await chat.answer_message(GROUP_ID, GROUP, "excel di dicembre")
        assert turn.reply == "Ecco il file."
        (report,) = turn.reports
        assert report.exists()
        assert (await chat.answer_message(GROUP_ID, GROUP, "grazie")).reports == []

    talk(model, scenario)


def test_compact(talk, settings):
    model = ScriptedModel("uno", "due", calls(shared()), "tre")

    async def scenario(chat):
        await chat.answer_message(1, ANNA, "a")
        await chat.answer_message(1, ANNA, "b")
        (card,) = (await chat.answer_message(GROUP_ID, GROUP, "Eurospin 20")).cards
        await chat.compact_storage()
        assert await chat.get_open_cards(GROUP_ID, GROUP) == [card]
        await chat.answer_message(1, ANNA, "c")

    async def compact(chat):
        await chat.compact_storage()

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
    assert "share_a is the part of Anna" in prompt


def test_prompt_uses_current_categories(talk, engine):
    model = ScriptedModel("ok")
    with Session(engine) as session, session.begin():
        session.scalars(select(Subcategory).filter_by(name="Hobby")).one().name = "Passatempi"

    async def scenario(chat):
        await chat.answer_message(1, ANNA, "ciao")

    talk(model, scenario)
    assert "Passatempi" in model.seen[0][0].content


def test_build_model(env, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "key")
    model = build_model(Settings.from_env(env))
    assert type(model).__name__ == "ChatOpenRouter"
    assert vars(model)["request_timeout"] == 60_000  # milliseconds
    assert vars(model)["temperature"] == 0
    warmer = build_model(Settings.from_env(env | {"MODEL_TEMPERATURE": "0.5"}))
    assert vars(warmer)["temperature"] == 0.5
