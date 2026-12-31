import asyncio
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from telegram import Chat, Message, Update, User
from telegram.error import BadRequest, Conflict, Forbidden, NetworkError, TimedOut

from expense_bot.agent.middleware import ModelFailure
from expense_bot.chat.bot import (
    SUMMARY_REQUEST,
    _format_reset,
    create_chat_context,
    message_filter,
)
from expense_bot.config import Settings
from expense_bot.db import Expense
from tests.fakes import ANNA as ANNA_CHAT
from tests.fakes import (
    CONTEXT,
    NOW,
    PERSONAL_ARGS,
    FakeChat,
    Phone,
    ScriptedModel,
    calls,
    query,
    refused,
    shared,
    tapped,
    written,
)

GROUP, ANNA, BRUNO, STRANGER = -100, 1, 2, 3


@pytest.fixture
def saved(engine):
    def _saved():
        with Session(engine) as session:
            return session.scalar(select(func.count()).select_from(Expense))

    return _saved


@pytest.mark.parametrize(
    ("chat", "user", "kind", "person"),
    [
        (GROUP, ANNA, "shared", "Anna"),
        (GROUP, BRUNO, "shared", "Bruno"),
        (ANNA, ANNA, "personal", "Anna"),
        (BRUNO, BRUNO, "personal", "Bruno"),
        (GROUP, STRANGER, None, None),
        (STRANGER, STRANGER, None, None),
        (-200, ANNA, None, None),
        (BRUNO, ANNA, None, None),
    ],
)
def test_access(settings, chat, user, kind, person):
    ctx = create_chat_context(settings, chat, user, NOW.date())
    assert (ctx and ctx.kind, ctx and ctx.person) == (kind, person)


def test_stranger_gets_no_reply_and_no_model_call(play, saved):
    model = ScriptedModel(calls(shared()))
    group = FakeChat(GROUP)

    async def scenario(bot):
        for chat, user in ((FakeChat(STRANGER), STRANGER), (FakeChat(-200), ANNA)):
            await bot.on_message(written(chat, user, "ciao"), None)
            assert chat.sent == []
        await bot.on_message(written(group, STRANGER, "ciao"), None)
        assert model.seen == []
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        tap = tapped(group, STRANGER, group.sent[0], 0)
        await bot.on_tap(tap, None)
        tap.callback_query.answer.assert_not_awaited()

    play(model, scenario)
    assert saved() == 0
    assert group.sent[0].buttons


def test_refusal_is_logged_with_ids(play, caplog):
    async def scenario(bot):
        await bot.on_message(written(FakeChat(-200), ANNA, "ciao"), None)
        await bot.on_message(written(FakeChat(GROUP), ANNA, "ciao"), None)

    with caplog.at_level("INFO", logger="expense_bot.chat.bot"):
        play(ScriptedModel("eccomi"), scenario)
    assert caplog.messages == ["Refused user 1 in chat -200"]


def test_card_sent_with_buttons(play):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)

    play(ScriptedModel(calls(shared())), scenario)
    (card,) = group.sent
    assert card.text.startswith("👥 CONDIVISA\n🛒 Supermercato · Eurospin")
    (buttons,) = card.buttons.inline_keyboard
    assert [b.text for b in buttons] == ["✅ Salva", "❌ Annulla"]
    assert all(len(b.callback_data.encode()) <= 64 for b in buttons)


@pytest.mark.parametrize(
    ("user", "button", "mark", "count"),
    [
        (ANNA, 0, "✅ Salvata", 1),
        (BRUNO, 0, "✅ Salvata", 1),
        (ANNA, 1, "❌ Annullata", 0),
    ],
)
def test_tap_updates_card(play, saved, user, button, mark, count):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        await bot.on_tap(tapped(group, user, group.sent[0], button), None)

    play(ScriptedModel(calls(shared())), scenario)
    (card,) = group.sent
    assert card.text.startswith("👥 CONDIVISA")
    assert card.text.endswith(mark)
    assert card.buttons is None
    assert saved() == count


def test_failed_save_updates_card(play, refuse_inserts, caplog):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        await bot.on_tap(tapped(group, ANNA, group.sent[0], 0), None)

    play(ScriptedModel(calls(shared()), "Riprova più tardi."), scenario)
    assert group.texts[0].endswith("⚠️ Non salvata")
    assert group.texts[1] == "Riprova più tardi."
    assert "refused by test" in caplog.text
    assert "Eurospin" not in caplog.text


@pytest.mark.parametrize("answer", ["", ConnectionError("down")])
def test_empty_answer_after_a_save_is_not_silent(play, saved, texts, answer):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "20, e quanto dobbiamo?"), None)
        await bot.on_tap(tapped(group, ANNA, group.sent[0], 0), CONTEXT)

    play(ScriptedModel(calls(shared(), query()), answer), scenario)
    assert group.texts[0].endswith("✅ Salvata")
    assert group.texts[1:] == [texts.partial.format(card=group.texts[0])]
    assert saved() == 1


def test_failed_save_can_be_repeated_when_the_model_fails_afterwards(play, refuse_inserts, texts):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        await bot.on_tap(tapped(group, ANNA, group.sent[0], 0), CONTEXT)

    play(ScriptedModel(calls(shared()), ConnectionError("down")), scenario)
    assert group.texts[0].endswith("⚠️ Non salvata")
    assert group.texts[1] == texts.error


def test_answer_lost_after_a_save_never_says_to_try_again(play, saved, texts):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "20, e quanto dobbiamo?"), None)
        group.failures = [TimedOut()]
        await bot.on_tap(tapped(group, ANNA, group.sent[0], 0), CONTEXT)

    play(ScriptedModel(calls(shared(), query()), "Siete in pari."), scenario)
    assert group.texts[1:] == [texts.partial.format(card=group.texts[0])]
    assert saved() == 1


def test_new_cards_lost_after_a_save_are_reported(play, saved, texts):
    """The message must name the saved card, because it comes below one still to decide."""
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "tre spese"), None)
        group.failures = [None, TimedOut()]
        await bot.on_tap(tapped(group, ANNA, group.sent[0], 0), CONTEXT)

    first = calls(shared(20), shared(30, payer="Carla"))
    play(ScriptedModel(first, calls(shared(30), shared(40))), scenario)
    done, waiting, message = group.sent
    assert "30,00 EUR" in waiting.text
    assert waiting.buttons
    assert message.text == texts.missing_cards.format(card=done.text)
    assert "20,00 EUR" in message.text
    assert saved() == 1


@pytest.fixture
def no_wait(monkeypatch):
    monkeypatch.setattr("expense_bot.chat.bot.RESEND_DELAYS", (0, 0))


def test_outcome_arrives_later_when_telegram_is_unreachable(play, saved, no_wait):
    """Then a second tap repeats it, and removes the buttons."""
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        first, second = (tapped(group, ANNA, group.sent[0], 0) for _ in range(2))
        first.callback_query.edit_message_text = AsyncMock(side_effect=TimedOut())
        group.failures = [TimedOut(), TimedOut()]
        await bot.on_tap(first, CONTEXT)
        assert len(group.sent) == 1
        await asyncio.sleep(0.05)
        (late,) = group.texts[1:]
        assert late == f"{group.texts[0]}\n\n✅ Salvata"  # it can come below another card
        assert group.sent[0].buttons
        await bot.on_tap(second, CONTEXT)
        second.callback_query.answer.assert_awaited_once_with("✅ Salvata")

    play(ScriptedModel(calls(shared())), scenario)
    assert group.texts[0].endswith("✅ Salvata")
    assert group.sent[0].buttons is None
    assert len(group.sent) == 2
    assert saved() == 1


def test_unknown_outcome_asks_to_check(play, saved, texts, monkeypatch, caplog):
    """A second tap must not save again what may already be saved."""
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        first, second = (tapped(group, ANNA, group.sent[0], 0) for _ in range(2))
        with monkeypatch.context() as patch:
            broken = AsyncMock(side_effect=OSError("disk full"))
            patch.setattr(bot, "_decide_card", broken)
            await bot.on_tap(first, CONTEXT)
        await bot.on_tap(second, CONTEXT)
        second.callback_query.answer.assert_awaited_once_with(texts.unknown_outcome)

    play(ScriptedModel(calls(shared())), scenario)
    (card,) = group.sent
    assert card.text.endswith(texts.unknown_outcome)
    assert card.buttons is None
    assert saved() == 0
    assert "disk full" in caplog.text


def test_unknown_outcome_does_not_become_cancelled(play, saved, texts, lose_results):
    """The next message closes the card, but the expense is in the database."""
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        first, second = (tapped(group, ANNA, group.sent[0], 0) for _ in range(2))
        with lose_results(bot):
            await bot.on_tap(first, CONTEXT)
        await bot.on_message(written(group, ANNA, "ultime spese?"), None)
        assert group.texts[0].endswith(texts.unknown_outcome)
        await bot.on_tap(second, CONTEXT)
        second.callback_query.answer.assert_awaited_once_with(texts.unknown_outcome)

    model = ScriptedModel(calls(query(), shared()), "Eccole.")
    play(model, scenario)
    assert group.texts[0].endswith(texts.unknown_outcome)
    assert saved() == 1
    assert len(model.seen) == 2  # closing the card needs no answer
    _, result = [m.content for m in model.seen[1] if m.type == "tool"]
    assert "Check with query_expenses" in result
    assert "Nothing was saved" not in result


def test_advice_to_check_covers_paybacks(texts):
    for text in (texts.unknown_outcome, texts.already_decided):
        assert "spese" in text
        assert "rimborsi" in text
        assert len(text) <= 200  # Telegram's limit for the answer to a tap


def test_failed_cancel_can_be_repeated(play, saved, monkeypatch):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        first, second = (tapped(group, ANNA, group.sent[0], 1) for _ in range(2))
        with monkeypatch.context() as patch, pytest.raises(OSError, match="disk full"):
            broken = AsyncMock(side_effect=OSError("disk full"))
            patch.setattr(bot, "_decide_card", broken)
            await bot.on_tap(first, CONTEXT)
        await bot.on_tap(second, CONTEXT)

    play(ScriptedModel(calls(shared())), scenario)
    assert group.texts[0].endswith("❌ Annullata")
    assert saved() == 0


@pytest.mark.parametrize("broken", ["answer", "edit_message_text"])
def test_telegram_failure_still_tells_the_result(play, saved, broken):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        tap = tapped(group, ANNA, group.sent[0], 0)
        setattr(tap.callback_query, broken, AsyncMock(side_effect=TimedOut()))
        await bot.on_tap(tap, None)

    play(ScriptedModel(calls(shared())), scenario)
    assert group.texts[-1].endswith("✅ Salvata")
    assert saved() == 1


def test_double_tap_saves_once(play, saved):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        first, second = (tapped(group, user, group.sent[0], 0) for user in (ANNA, BRUNO))
        await bot.on_tap(first, None)
        await bot.on_tap(second, None)
        second.callback_query.answer.assert_awaited_once_with("✅ Salvata")

    play(ScriptedModel(calls(shared())), scenario)
    assert saved() == 1
    assert group.texts[0].count("✅ Salvata") == 1


def test_tap_from_another_chat_refused(play, saved):
    group, private = FakeChat(GROUP), FakeChat(ANNA)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        await bot.on_tap(tapped(private, ANNA, group.sent[0], 0), None)

    play(ScriptedModel(calls(shared())), scenario)
    assert saved() == 0


def test_new_message_cancels_open_cards(play, saved):
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        await bot.on_message(written(group, BRUNO, "no, erano 25"), None)

    play(ScriptedModel(calls(shared()), calls(shared(25))), scenario)
    old, new = group.sent
    assert old.text.endswith("❌ Annullata")
    assert old.buttons is None
    assert "25,00 EUR" in new.text
    assert new.buttons
    assert saved() == 0


def test_superseded_card_after_restart_loses_buttons_when_tapped(play, saved):
    group = FakeChat(GROUP)

    async def before(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)

    async def after(bot):
        await bot.on_message(written(group, ANNA, "ciao"), None)
        await bot.on_tap(tapped(group, ANNA, group.sent[0], 0), None)

    play(ScriptedModel(calls(shared())), before)
    play(ScriptedModel("ciao"), after)
    assert group.texts[0].endswith("❌ Annullata")
    assert group.sent[0].buttons is None
    assert saved() == 0


def test_card_decided_before_a_restart(play, saved, texts):
    group = FakeChat(GROUP)
    taps = []

    async def before(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20"), None)
        taps.extend(tapped(group, ANNA, group.sent[0], 0) for _ in range(2))
        await bot.on_tap(taps[0], None)

    async def after(bot):
        await bot.on_tap(taps[1], None)

    play(ScriptedModel(calls(shared())), before)
    play(ScriptedModel(), after)
    taps[1].callback_query.answer.assert_awaited_once_with(texts.already_decided)
    assert saved() == 1


def test_too_long_message(play, env):
    model = ScriptedModel("ok")
    chat = FakeChat(ANNA)

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "x" * 6), None)
        assert model.seen == []
        await bot.on_message(written(chat, ANNA, "x" * 5), None)

    play(model, scenario, Settings.from_env(env | {"MAX_MESSAGE_CHARS": "5"}))
    assert chat.texts == ["Messaggio troppo lungo (massimo 5 caratteri).", "ok"]


def test_model_error_replies(play, texts):
    chat, stranger = FakeChat(ANNA), FakeChat(STRANGER)

    async def scenario(bot):
        update = written(chat, ANNA, "ciao")
        with pytest.raises(ConnectionError) as caught:
            await bot.on_message(update, None)
        context = SimpleNamespace(error=caught.value)
        await bot.on_error(update, context)
        await bot.on_error(written(stranger, STRANGER, "ciao"), context)
        await bot.on_error(None, context)
        await bot.on_message(written(chat, ANNA, "ci sei?"), None)

    play(ScriptedModel(ConnectionError("down"), "eccomi"), scenario)
    assert chat.texts == [texts.error, "eccomi"]
    assert stranger.sent == []


def fail(play, model, caplog):
    """Send a message that fails, and return what the person reads and the lines of the log."""
    chat = FakeChat(ANNA)

    async def scenario(bot):
        update = written(chat, ANNA, "ciao")
        try:
            await bot.on_message(update, CONTEXT)
        except Exception as error:
            await bot.on_error(update, SimpleNamespace(error=error, **vars(CONTEXT)))

    play(model, scenario)
    return chat.texts, [r for r in caplog.records if r.name == "expense_bot.chat.bot"]


def test_model_knows_why_the_last_message_failed(play, texts, caplog):
    chat = FakeChat(ANNA)
    model = ScriptedModel(ModelFailure("slow", "detail"), "Il modello era lento.")

    async def scenario(bot):
        update = written(chat, ANNA, "ciao")
        with pytest.raises(ModelFailure) as caught:
            await bot.on_message(update, CONTEXT)
        await bot.on_error(update, SimpleNamespace(error=caught.value, **vars(CONTEXT)))
        await bot.on_message(written(chat, ANNA, "perché?"), CONTEXT)

    play(model, scenario)
    assert [m.content for m in model.seen[1][1:]] == ["ciao", texts.model_slow, "perché?"]


def test_an_old_failure_does_not_follow_a_later_save(play, texts):
    """The model would think that the save failed."""
    group = FakeChat(GROUP)
    model = ScriptedModel(calls(shared()), "prego")

    async def scenario(bot):
        update = written(group, ANNA, "Eurospin 20")
        await bot.on_message(update, CONTEXT)
        # The card arrived, but the confirmation of Telegram did not.
        await bot.on_error(update, SimpleNamespace(error=TimedOut(), **vars(CONTEXT)))
        await bot.on_tap(tapped(group, ANNA, group.sent[0], 0), CONTEXT)
        await bot.on_message(written(group, ANNA, "grazie"), CONTEXT)

    play(model, scenario)
    assert group.texts[1] == texts.error
    assert [m.type for m in model.seen[1][1:]] == ["human", "ai", "tool", "human"]


def test_model_knows_that_the_answer_after_a_save_was_lost(play, texts):
    group = FakeChat(GROUP)
    model = ScriptedModel(calls(shared(), query()), ConnectionError("down"), "Siete in pari.")

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "20, e quanto dobbiamo?"), CONTEXT)
        await bot.on_tap(tapped(group, ANNA, group.sent[0], 0), CONTEXT)
        await bot.on_message(written(group, ANNA, "quindi?"), CONTEXT)

    play(model, scenario)
    told, asked = model.seen[2][-2:]
    # Without the card, so that the model does not learn to write "Salvata" by itself.
    assert (told.type, told.content) == ("ai", texts.partial.format(card="").strip())
    assert asked.content == "Anna: quindi?"


def test_a_save_does_not_hide_that_another_card_never_arrived(play, texts):
    group = FakeChat(GROUP)
    group.failures = [None, TimedOut()]
    model = ScriptedModel(calls(shared(), shared(30)), "Riproviamo.")

    async def scenario(bot):
        update = written(group, ANNA, "Eurospin 20 e 30")
        with pytest.raises(TimedOut) as caught:
            await bot.on_message(update, CONTEXT)
        await bot.on_error(update, SimpleNamespace(error=caught.value, **vars(CONTEXT)))
        await bot.on_tap(tapped(group, ANNA, group.sent[0], 0), CONTEXT)
        await bot.on_message(written(group, ANNA, "e l'altra?"), CONTEXT)

    play(model, scenario)
    assert model.seen[1][-2].content == texts.error


def test_model_knows_that_a_card_never_arrived(play, texts):
    """Without the text, it would see only a proposal that the person cancelled."""
    chat = FakeChat(ANNA)
    chat.failures = [TimedOut()]
    model = ScriptedModel(calls(("add_personal_expense", PERSONAL_ARGS)), "Riproviamo.")

    async def scenario(bot):
        update = written(chat, ANNA, "libro 20")
        with pytest.raises(TimedOut) as caught:
            await bot.on_message(update, CONTEXT)
        await bot.on_error(update, SimpleNamespace(error=caught.value, **vars(CONTEXT)))
        await bot.on_message(written(chat, ANNA, "perché?"), CONTEXT)

    play(model, scenario)
    assert [m.type for m in model.seen[1][1:]] == ["human", "ai", "tool", "ai", "human"]
    assert model.seen[1][-2].content == texts.error


@pytest.mark.parametrize("reason", ["slow", "too_long"])
def test_other_known_failures(play, texts, caplog, reason):
    sent, (line,) = fail(play, ScriptedModel(ModelFailure(reason, "detail")), caplog)
    assert sent == [getattr(texts, f"model_{reason}")]
    assert (line.levelname, line.exc_info) == ("WARNING", None)


def test_limit_says_when_it_ends(play, provider, caplog):
    """Midnight in UTC is one in the morning in Rome."""
    reset = datetime(2099, 1, 1, tzinfo=UTC).timestamp() * 1000
    model, _ = provider(refused(429, headers={"X-RateLimit-Reset": str(int(reset))}))
    sent, (line,) = fail(play, model, caplog)
    assert sent == [
        "🚦 Ho raggiunto il limite di richieste al modello. Riprova dopo le 01:00 del 01/01/2099."
    ]
    assert (line.levelname, line.exc_info) == ("WARNING", None)


@pytest.mark.parametrize(
    ("reset", "text"),
    [
        (datetime(2026, 12, 26, 12, 30, tzinfo=UTC), "13:30"),
        (datetime(2026, 12, 26, 12, 30, 1, tzinfo=UTC), "13:31"),  # never too early
        (datetime(2026, 12, 26, 23, 0, tzinfo=UTC), "00:00 del 27/12/2026"),
    ],
)
def test_end_of_a_limit_names_the_day_only_when_it_is_another(settings, reset, text):
    assert _format_reset(settings, reset, now=NOW) == text


def test_failure_message_arrives_later(play, texts, no_wait):
    chat = FakeChat(ANNA)
    chat.failures = [TimedOut()]

    async def scenario(bot):
        error = SimpleNamespace(error=ModelFailure("slow", "detail"), **vars(CONTEXT))
        await bot.on_error(written(chat, ANNA, "ciao"), error)
        assert chat.texts == []
        await asyncio.sleep(0.05)

    play(ScriptedModel(), scenario)
    assert chat.texts == [texts.model_slow]


@pytest.mark.parametrize(
    ("error", "level", "has_traceback"),
    [
        (NetworkError("httpx.ConnectError: secret"), "WARNING", False),
        (Conflict("two bots"), "ERROR", False),
        (BadRequest("wrong button"), "ERROR", True),
    ],
)
def test_failure_while_waiting_for_messages(play, caplog, error, level, has_traceback):
    async def scenario(bot):
        await bot.on_error(None, SimpleNamespace(error=error))

    play(ScriptedModel(), scenario)
    (line,) = caplog.records
    assert (line.levelname, bool(line.exc_info)) == (level, has_traceback)
    assert "secret" not in line.getMessage()


def test_typing_is_shown_until_the_answer(play, monkeypatch):
    monkeypatch.setattr("expense_bot.chat.bot.TYPING_SECONDS", 0.02)
    chat = FakeChat(ANNA)

    async def slow():
        await asyncio.sleep(0.1)
        return "eccomi"

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "ciao"), None)
        count = len(chat.actions)
        await asyncio.sleep(0.05)
        assert len(chat.actions) == count >= 3

    play(ScriptedModel(slow), scenario)
    assert set(chat.actions) == {"typing"}
    assert chat.texts == ["eccomi"]


def test_long_reply_split_without_parse_mode(play):
    reply = "".join(str(i % 10) for i in range(5000))
    chat = FakeChat(ANNA)

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "racconta"), None)

    play(ScriptedModel(reply), scenario)
    assert [len(text) for text in chat.texts] == [4096, 904]
    assert "".join(chat.texts) == reply
    assert all("parse_mode" not in message.options for message in chat.sent)


def test_every_report_is_sent_and_removed(play, add, tmp_path, monkeypatch):
    add(occurred_on=date(2026, 11, 5))
    add()
    folders = [tmp_path / "first", tmp_path / "second"]
    for folder in folders:
        folder.mkdir()
    unused = iter(folders)
    monkeypatch.setattr("expense_bot.reports.excel.mkdtemp", lambda: str(next(unused)))
    chat = FakeChat(ANNA)
    november = ("export_personal_report", {"since": "2026-11-01", "until": "2026-11-30"})
    december = ("export_personal_report", {"since": "2026-12-01", "until": "2026-12-31"})

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "excel di novembre e dicembre"), None)

    # One after the other, so that both are in different steps of the same turn.
    play(ScriptedModel(calls(november), calls(december), "Ecco."), scenario)
    assert chat.files == [
        ("mie_spese_2026-11-01_2026-11-30.xlsx", b"PK"),
        ("mie_spese_2026-12-01_2026-12-31.xlsx", b"PK"),
    ]
    assert chat.texts == ["Ecco."]
    assert not any(folder.exists() for folder in folders)


def test_report_is_removed_even_if_it_cannot_be_sent(play, add, texts, tmp_path, monkeypatch):
    add()
    folder = tmp_path / "report"
    folder.mkdir()
    monkeypatch.setattr("expense_bot.reports.excel.mkdtemp", lambda: str(folder))
    chat = FakeChat(ANNA)
    chat.send_document = AsyncMock(side_effect=TimedOut())

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "excel"), None)

    play(ScriptedModel(calls(("export_personal_report", {})), "Ecco."), scenario)
    assert not folder.exists()
    assert chat.texts == [f"Ecco.\n\n{texts.not_sent}"]


TABLE = ("show_expenses", {"scope": "shared"})


def test_table_is_sent_once_before_the_answer(play, add, tmp_path, monkeypatch):
    """It must not come back when a card of the same message is decided."""
    add()
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    group = FakeChat(GROUP)
    model = ScriptedModel(
        calls(TABLE), "Avete speso 20 euro.", calls(TABLE, shared()), "Ecco.", "ciao"
    )

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "le spese di dicembre?"), CONTEXT)
        assert (len(group.tables), group.texts) == (1, ["Avete speso 20 euro."])
        await bot.on_message(written(group, ANNA, "ancora, e Eurospin 20"), CONTEXT)
        await bot.on_tap(tapped(group, ANNA, group.sent[1], 0), CONTEXT)
        await bot.on_message(written(group, ANNA, "grazie"), CONTEXT)

    play(model, scenario)
    assert len(group.tables) == 2
    assert all("Eurospin" in table for table in group.tables)
    assert not [*tmp_path.rglob("table.html")]
    assert group.files == []


@pytest.mark.parametrize("tool", [TABLE, ("export_personal_report", {})])
def test_file_is_sent_even_if_the_model_fails_after_making_it(play, add, texts, tool):
    add()
    chat = FakeChat(ANNA)
    model = ScriptedModel(calls(tool), ModelFailure("slow", "detail"), "ciao")

    async def scenario(bot):
        phone = Phone(bot)
        phone.chats[ANNA] = chat
        await phone.write(ANNA_CHAT, "le spese?")
        assert (len(chat.tables + chat.files), chat.texts) == (1, [texts.model_slow])
        await phone.write(ANNA_CHAT, "grazie")

    play(model, scenario)
    assert len(chat.tables + chat.files) == 1


@pytest.mark.parametrize("tool", [TABLE, ("export_personal_report", {})])
def test_refused_file_does_not_hide_why_the_model_failed(play, add, texts, tool):
    add()
    chat = FakeChat(ANNA)
    chat.table_error = BadRequest("unsupported tag")
    chat.send_document = AsyncMock(side_effect=TimedOut())

    async def scenario(bot):
        phone = Phone(bot)
        phone.chats[ANNA] = chat
        await phone.write(ANNA_CHAT, "le spese?")

    play(ScriptedModel(calls(tool), ModelFailure("slow", "detail")), scenario)
    assert chat.texts == [texts.model_slow]


def test_refused_table_leaves_the_answer(play, add, texts, caplog):
    add()
    chat = FakeChat(ANNA)
    chat.table_error = BadRequest("unsupported tag")

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "le spese?"), CONTEXT)

    play(ScriptedModel(calls(TABLE), "Avete speso 20 euro."), scenario)
    assert chat.texts == [f"Avete speso 20 euro.\n\n{texts.not_sent}"]
    assert "table.html was not sent: unsupported tag" in caplog.text


def test_table_and_card_of_the_same_answer_are_both_sent(play, add):
    add()
    group = FakeChat(GROUP)

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "le spese, e Eurospin 20"), CONTEXT)

    play(ScriptedModel(calls(TABLE, shared())), scenario)
    (card,) = group.sent
    assert (len(group.tables), bool(card.buttons)) == (1, True)


def test_refused_table_leaves_the_card(play, add, texts):
    add()
    group = FakeChat(GROUP)
    group.table_error = BadRequest("unsupported tag")

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "le spese, e Eurospin 20"), CONTEXT)

    play(ScriptedModel(calls(TABLE, shared())), scenario)
    line, card = group.sent
    assert (line.text, bool(card.buttons)) == (texts.not_sent, True)


def test_refused_table_does_not_stop_the_next_one(play, add, texts):
    add()
    chat = FakeChat(ANNA)
    chat.do_api_request = AsyncMock(side_effect=[BadRequest("unsupported tag"), None])

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "le spese?"), CONTEXT)

    play(ScriptedModel(calls(TABLE, TABLE), ""), scenario)
    assert chat.do_api_request.await_count == 2
    assert chat.texts == [texts.not_sent]


def test_file_of_an_earlier_message_is_not_an_answer(play, add):
    add()
    chat = FakeChat(ANNA)

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "excel"), CONTEXT)
        with pytest.raises(ModelFailure, match="empty"):
            await bot.on_message(written(chat, ANNA, "e a novembre?"), CONTEXT)

    play(ScriptedModel(calls(("export_personal_report", {})), "Ecco.", ""), scenario)


def test_file_sent_before_the_tap_counts_as_an_answer(play, add):
    """The model may have nothing to add once the card is saved."""
    add()
    group = FakeChat(GROUP)
    model = ScriptedModel(calls(shared(), ("export_shared_report", {})), "")

    async def scenario(bot):
        await bot.on_message(written(group, ANNA, "Eurospin 20, e l'excel"), CONTEXT)
        await bot.on_tap(tapped(group, ANNA, group.sent[0], 0), CONTEXT)

    play(model, scenario)
    assert len(group.files) == 1
    (card,) = group.texts
    assert card.endswith("✅ Salvata")


def test_dates_follow_when_the_message_was_sent(play, add):
    """A message can wait while the bot is off. 23:30 UTC is already the next day in Rome."""
    add(occurred_on=date(2025, 3, 10))
    chat = FakeChat(ANNA)
    model = ScriptedModel(calls(("export_personal_report", {})), "Ecco.")
    sent = datetime(2025, 3, 14, 23, 30, tzinfo=UTC)

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "excel", date=sent), None)

    play(model, scenario)
    prompt = model.seen[0][0].content
    assert "Today is 2025-03-15." in prompt
    assert 'occurred_on="2025-03-14"' in prompt  # yesterday, in the examples
    assert [name for name, _ in chat.files] == ["mie_spese_2025-03-01_2025-03-15.xlsx"]


class FakeTelegram:
    """Stands in for the bot of the library, and sends to one fake chat."""

    def __init__(self, chat):
        self.chat = chat

    async def send_message(self, chat_id, text, **_):
        assert chat_id == self.chat.id
        await self.chat.send_message(text)

    async def do_api_request(self, *args, **options):
        await self.chat.do_api_request(*args, **options)


def start_summary(bot, chat, person="Anna", period="week"):
    """Do what the scheduler does, for one chat."""
    job = SimpleNamespace(chat_id=chat.id, data=(period, person))
    context = SimpleNamespace(job=job, bot=FakeTelegram(chat), **vars(CONTEXT))
    return bot.send_summary(context)


def test_summary_goes_in_the_private_chat_and_in_the_history(play, monkeypatch):
    class SundayNight(datetime):
        """Already Monday in Rome."""

        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 27, 23, 30, tzinfo=UTC).astimezone(tz)

    chat = FakeChat(ANNA)
    monkeypatch.setattr("expense_bot.chat.bot.datetime", SundayNight)
    monkeypatch.setattr(
        "expense_bot.chat.bot.build_summary_table",
        lambda *args: (f"{args[3]} {args[4]} {args[5]}", "<p>"),
    )
    model = ScriptedModel("uno", "due")

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "ciao"), CONTEXT)
        await start_summary(bot, chat)
        await bot.on_message(written(chat, ANNA, "così tanto?"), CONTEXT)

    play(model, scenario)
    assert (chat.tables, chat.texts) == (["<p>"], ["uno", "due"])
    assert [m.content for m in model.seen[1][-2:]] == ["Anna week 2026-12-28", "così tanto?"]


def test_shared_summary_goes_in_the_group_and_only_in_its_history(play):
    group, private = FakeChat(GROUP), FakeChat(ANNA)
    model = ScriptedModel("sì", "ciao")

    async def scenario(bot):
        await start_summary(bot, group, None)
        await bot.on_message(written(group, BRUNO, "così tanto?"), CONTEXT)
        await bot.on_message(written(private, ANNA, "ciao"), CONTEXT)

    play(model, scenario)
    assert "<h3>Spese condivise, " in group.tables[0]
    (request, summary, question), others = [[m.content for m in s[1:]] for s in model.seen]
    assert (request, question, others) == (SUMMARY_REQUEST, "Bruno: così tanto?", ["ciao"])
    assert summary.startswith("Spese condivise, ")


def test_summary_keeps_an_earlier_failure_in_the_history(play, texts):
    chat = FakeChat(ANNA)
    model = ScriptedModel(ModelFailure("slow", "detail"), "due")

    async def scenario(bot):
        update = written(chat, ANNA, "libro 20")
        with pytest.raises(ModelFailure) as caught:
            await bot.on_message(update, CONTEXT)
        await bot.on_error(update, SimpleNamespace(error=caught.value, **vars(CONTEXT)))
        await start_summary(bot, chat)
        await bot.on_message(written(chat, ANNA, "allora?"), CONTEXT)

    play(model, scenario)
    seen = [m.content for m in model.seen[1][1:]]
    assert seen[:3] + seen[4:] == ["libro 20", texts.model_slow, SUMMARY_REQUEST, "allora?"]
    assert "Spese personali di Anna" in seen[3]


def test_model_sees_the_summary_in_an_empty_chat(play):
    """The history must start with a person, so a summary alone would be cut."""
    chat = FakeChat(ANNA)
    model = ScriptedModel("sì")

    async def scenario(bot):
        await start_summary(bot, chat)
        await start_summary(bot, chat)  # only the last one counts
        await bot.on_message(written(chat, ANNA, "così tanto?"), CONTEXT)

    play(model, scenario)
    request, summary, question = [m.content for m in model.seen[0][1:]]
    assert (request, question) == (SUMMARY_REQUEST, "così tanto?")
    assert "Spese personali di Anna" in summary


def test_model_sees_both_summaries_when_a_month_starts_on_monday(play):
    chat = FakeChat(ANNA)
    model = ScriptedModel("sì", "ciao")

    async def scenario(bot):
        await start_summary(bot, chat)
        await start_summary(bot, chat, period="month")
        await bot.on_message(written(chat, ANNA, "così tanto?"), CONTEXT)
        await bot.on_message(written(chat, ANNA, "ciao"), CONTEXT)

    play(model, scenario)
    assert len(chat.tables) == 2
    request, week, request_again, month, question = [m.content for m in model.seen[0][1:]]
    assert (request, request_again, question) == (SUMMARY_REQUEST, SUMMARY_REQUEST, "così tanto?")
    assert "settimana prima" in week
    assert "mese prima" in month
    assert len(model.seen[1]) == len(model.seen[0]) + 2  # they are told only once


@pytest.mark.parametrize("button", [0, 1])
def test_a_tap_does_not_hide_the_summary_from_the_model(play, button):
    chat = FakeChat(ANNA)
    model = ScriptedModel(calls(("add_personal_expense", PERSONAL_ARGS)), "sì")

    async def scenario(bot):
        await bot.on_message(written(chat, ANNA, "libro 20"), CONTEXT)
        await start_summary(bot, chat)
        await bot.on_tap(tapped(chat, ANNA, chat.sent[0], button), CONTEXT)
        await bot.on_message(written(chat, ANNA, "così tanto?"), CONTEXT)

    play(model, scenario)
    assert "Spese personali di Anna" in model.seen[1][-2].content


@pytest.mark.parametrize(
    ("chat_id", "person", "name"), [(ANNA, "Anna", "Anna"), (GROUP, None, "the group")]
)
def test_log_says_who_missed_a_summary_and_why(play, no_wait, caplog, chat_id, person, name):
    """A bot cannot write first to a person who never opened its chat."""
    chat = FakeChat(chat_id)
    chat.table_error = Forbidden("bot can't initiate conversation with a user")
    chat.failures = [Forbidden("bot can't initiate conversation with a user")] * 10

    async def scenario(bot):
        await start_summary(bot, chat, person)
        await asyncio.sleep(0.05)

    play(ScriptedModel(), scenario)
    assert chat.texts == []
    assert f"The week summary for {name} (chat {chat_id}) was not sent as a table" in caplog.text
    assert f"to chat {chat_id} was not delivered: Forbidden: bot can't initiate" in caplog.text


def test_summary_is_a_text_when_the_table_is_not_sent(play, no_wait):
    chat = FakeChat(ANNA)
    chat.table_error = TimedOut()
    chat.failures = [TimedOut()]

    async def scenario(bot):
        await start_summary(bot, chat)
        await asyncio.sleep(0.05)

    play(ScriptedModel(), scenario)
    (text,) = chat.texts
    assert text.startswith("Spese personali di Anna, ")
    assert "Totale: 0,00 EUR" in text


def test_only_new_text_messages_are_handled():
    def message(**content):
        return Message(1, datetime.now(UTC), Chat(1, "private"), User(1, "Anna", False), **content)

    assert message_filter.check_update(Update(1, message=message(text="ciao")))
    assert not message_filter.check_update(Update(1, edited_message=message(text="ciao")))
    assert not message_filter.check_update(Update(1, message=message(caption="foto")))
