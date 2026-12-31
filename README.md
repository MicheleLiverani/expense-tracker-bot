# Expense bot

A Telegram bot for two people who share expenses. Write "Eurospin 20" and it proposes the
expense. Nothing is saved until one of you taps **Salva**.

- **Group chat:** shared expenses, paybacks and the balance, also as an Excel file.
- **Private chat:** your personal expenses. They never count in the balance or in the Excel file of
  the group. The Excel file you get here has everything you bear in a period: your personal
  expenses and your share of the shared ones, whoever paid.
- **Every Monday at 9:00, and on the 1st of the month at 9:01:** a table with the last week or month, by
  category, and the change from the one before. The group gets the shared expenses, and each of you your
  personal ones in the private chat. Press **Start** in your private chat once, or Telegram does not let
  the bot write first. If the bot is off at that time, that summary is skipped. If its computer goes to
  sleep in the days before, the message comes late. The env file can change the times, or
  switch off either one.
- **Tables:** ask for the spending by category, month by month, or one expense at a time. The
  numbers come straight from the database, not from the model.
- The Excel files include both the first and the last day you ask for.
- Both of you can ask about everything, including each other's personal expenses.
- To correct a proposal, write the correction. A saved expense can only be
  changed on the admin page.

## Set up

1. Create a bot with [@BotFather](https://t.me/BotFather). Send `/setprivacy` and choose
   **Disable**, so the bot can read the group.
2. Create a group with both of you and add the bot. Then send `/setjoingroups` to BotFather and
   choose **Disable**, so nobody can add it elsewhere.
3. Copy `.env.example` to `.env.development` and fill it in. Your own id comes from
   [@userinfobot](https://t.me/userinfobot).
4. For the group id, write a message in the group and run this. The id is the negative number
   after `"chat":{"id":`.

   ```bash
   read -rs T; curl -s "https://api.telegram.org/bot$T/getUpdates"
   ```

   The id changes if Telegram turns the group into a supergroup. If the bot goes silent in the
   group, check it again.
5. In the env file, set `COMPOSE_PROJECT_NAME` to `expenses-dev` or `expenses`, `ENV_FILE` to the
   name of the env file itself, `APP_UID` to the output of `id -u` and `APP_GID` to the output of
   `id -g`.
6. Create the folder for the data, so that only you can open it. For development:

   ```bash
   mkdir -p ~/expense-data/expenses-dev && chmod 700 ~/expense-data/expenses-dev
   ```

   For production, the folder is `~/expense-data/expenses`. To use another place, set `DATA_PATH`
   in the env file to its absolute path. Development and production need different folders.

## Run

Development, with its own bot, group and database:

```bash
docker compose --env-file .env.development up --build -d
```

Production, with settings in `.env`:

```bash
docker compose up --build -d
```

The env file selects the project, the settings and the data folder together. Do not add `-p` or
set those variables in the shell, because both win over the file. The other commands below are
for production: for development, add `--env-file .env.development` after `docker compose`.

Logs: `docker compose logs -f bot`. A problem of the model or of the connection takes one line. An
`ERROR` line about the model needs you: `credit` means that the credit or the spending limit at the
provider is used up, `setup` a wrong key or model name, `refused` a message blocked by moderation
or a key without permission. A traceback is a bug. Run the `up` command again after changing the env file. Never
run two bots with the same token.

## Use another model provider

The bot works with any model that LangChain supports and that can call tools. Only the package for
[OpenRouter](https://openrouter.ai) is installed. For another provider:

1. Find its name and its package in the
   [list of LangChain](https://docs.langchain.com/oss/python/integrations/chat).
2. Install the package, for example for Anthropic:

   ```bash
   uv add langchain-anthropic
   ```

3. In the env file, set `MODEL` to `provider:model`, such as `anthropic:<model>`, and `MODEL_API_KEY`
   to your key. Some providers need their own variables instead, such as Cohere, Amazon Bedrock, Vertex AI
   and Azure: add to the env file those named in the page of the provider.
4. Run the `up` command above again. It rebuilds the image with the new package.

If the package is missing, the bot does not start and the log names it.

Some models refuse to change the temperature, such as the recent ones of Claude. Then every answer fails
with a traceback that names `temperature`: set `MODEL_TEMPERATURE=1`.

## Admin page

<http://127.0.0.1:8000/admin>, only on the machine that runs the bot. From another device:

```bash
ssh -L 8000:127.0.0.1:8000 <user>@<mac-mini>
```

Here you correct or delete expenses and manage categories. The shares are calculated for you. A
new share factor applies to new expenses only. It is the part the reference person owes, from 0
to 1: with 0.64, they owe 12.80 of a 20.00 expense.

An expense is personal when the person who paid bears all of it. Tick **Personal** and the factor is
set for you, or untick it to use the one of the category. A group expense that its payer fully bears,
such as their own taxes, shows as personal too: untick the box when you correct its subcategory or
who paid.

## Change how it behaves

| What | Where |
|---|---|
| Limits, language, currency, model, summaries | env file, see `.env.example` |
| Names, Telegram ids, emojis, colors in the Excel files | env file. Past expenses follow, so never swap the two people |
| Instructions and examples for the model | `config/prompt.md`, `config/chat_*.md` |
| Card and button texts | `config/texts.yaml` |
| Starter categories | `config/seed.yaml`, before the first start. Later, the admin page |

After changing a file in `config/`, restart with `docker compose restart bot`. If a prompt file is
missing or has a wrong brace, the bot stops at once and the log names the file.

## Data

- `expenses.db` holds expenses, paybacks and categories. It stores who paid as
  `reference` or `other`, never as a name.
- `conversations.db` holds recent messages and open cards. It can be deleted safely while the
  bot is stopped.
- Both are in `~/expense-data/<COMPOSE_PROJECT_NAME>`, or in `DATA_PATH` if it is set.
  `docker compose down -v` does not delete them.
- Do not copy or open `expenses.db` directly while the containers run: a copy can be incomplete,
  and on macOS opening it can corrupt it. Use the command below.
- Do not use a synced or network folder (Dropbox, iCloud, NFS). It can corrupt the files.
- **There is no automatic backup yet.** To save a copy by hand:

  ```bash
  docker compose exec -T bot sh -c \
    "rm -f /tmp/copy.db && python -c \"import sqlite3; sqlite3.connect('/data/expenses.db').execute('VACUUM INTO \'/tmp/copy.db\'')\" && cat /tmp/copy.db" \
    > backup.tmp && mv backup.tmp "expenses-$(date +%F).db"
  ```

- With `LANGSMITH_TRACING=true`, message texts and amounts go to LangSmith, including personal
  ones. Set it to `false` to stop that.

## Develop

```bash
uv sync
./check.sh   # ruff, ty and pytest
```

With Claude Code, `/work-through-todo` turns the open points of a local `TODO.md` into a few small pull
requests, each reviewed by a second agent. It never merges them.
