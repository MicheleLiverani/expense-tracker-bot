import asyncio
import logging
import shutil
import socket
from typing import cast
from unittest.mock import AsyncMock

import pytest
from telegram.ext import Application, JobQueue

from expense_bot.chat.bot import message_filter
from expense_bot.config import Settings
from expense_bot.main import build_request, main, plan_summaries
from tests.conftest import CONFIG_DIR
from tests.fakes import ANNA, BRUNO, GROUP, NOW


@pytest.fixture
def real_env(env, monkeypatch):
    for name, value in (env | {"MODEL_API_KEY": "key"}).items():
        monkeypatch.setenv(name, value)


def test_main_starts_and_stops_the_bot(real_env, engine, monkeypatch):
    """Only the connection to Telegram is missing."""
    libraries = [logging.getLogger(name) for name in ("httpx", "httpcore")]
    for library in libraries:
        monkeypatch.setattr(library, "level", logging.DEBUG)
    compact = AsyncMock()
    monkeypatch.setattr("expense_bot.main.compact_storage", compact)
    handled, jobs = [], []

    def run(application, allowed_updates):
        async def start_and_stop():
            await application.post_init(application)
            handled.extend(handler.callback.__name__ for handler in application.handlers[0])
            assert application.handlers[0][0].filters is message_filter
            handled.extend(callback.__name__ for callback in application.error_handlers)
            jobs.extend(application.job_queue.jobs())
            await application.post_shutdown(application)

        asyncio.run(start_and_stop())
        assert allowed_updates == ["message", "callback_query"]

    monkeypatch.setattr(Application, "run_polling", run)
    main()
    assert handled == ["on_message", "on_tap", "on_error"]
    monday, first = "2026-12-28T09:00:00+01:00", "2027-01-01T09:01:00+01:00"
    planned = {
        (job.chat_id, *job.data, job.job.trigger.get_next_fire_time(None, NOW).isoformat())
        for job in jobs
    }
    assert planned == {
        (ANNA.chat_id, "week", "Anna", monday),
        (BRUNO.chat_id, "week", "Bruno", monday),
        (GROUP.chat_id, "week", None, monday),
        (ANNA.chat_id, "month", "Anna", first),
        (BRUNO.chat_id, "month", "Bruno", first),
        (GROUP.chat_id, "month", None, first),
    }
    assert len(jobs) == 6
    assert {job.job.misfire_grace_time for job in jobs} == {None}  # late is better than never
    compact.assert_awaited_once()
    # Their lower levels can log the token of the bot.
    assert [library.level for library in libraries] == [logging.WARNING] * 2


@pytest.mark.parametrize(
    ("changes", "planned"),
    [
        ({"WEEKLY_SUMMARY": "false"}, {("month", "2027-01-01T09:01:00+01:00")}),
        ({"MONTHLY_SUMMARY": "false"}, {("week", "2026-12-28T09:00:00+01:00")}),
        ({"WEEKLY_SUMMARY": "false", "MONTHLY_SUMMARY": "false"}, set()),
        (
            {"WEEKLY_SUMMARY_TIME": "18:30", "MONTHLY_SUMMARY_TIME": "7:15", "TIMEZONE": "UTC"},
            {("week", "2026-12-28T18:30:00+00:00"), ("month", "2027-01-01T07:15:00+00:00")},
        ),
    ],
)
def test_summaries_follow_the_settings(env, changes, planned):
    queue = JobQueue()
    plan_summaries(queue, AsyncMock(), Settings.from_env(env | changes))
    jobs = queue.jobs()
    found = {
        (cast("tuple", job.data)[0], job.job.trigger.get_next_fire_time(None, NOW).isoformat())
        for job in jobs
    }
    assert (found, len(jobs)) == (planned, 3 * len(planned))


def test_main_stops_at_once_if_a_prompt_is_broken(real_env, engine, monkeypatch, tmp_path):
    shutil.copytree(CONFIG_DIR, tmp_path / "config")
    (tmp_path / "config" / "prompt.md").write_text("{typo}")
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(Application, "run_polling", lambda *_, **__: None)
    with pytest.raises(SystemExit, match=r"prompt\.md"):
        main()


def test_connection_is_tried_again():
    """The server starts listening only after the first attempt was refused."""

    async def answer(_, writer):
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
        writer.close()

    async def run():
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        async with build_request() as request:
            sending = asyncio.create_task(request.do_request(f"http://127.0.0.1:{port}", "GET"))
            await asyncio.sleep(0.2)
            async with await asyncio.start_server(answer, "127.0.0.1", port):
                assert await sending == (200, b"ok")

    asyncio.run(run())
