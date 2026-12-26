FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.14 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 PATH="/app/.venv/bin:$PATH"

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev
COPY expense_bot ./expense_bot

# A new named volume copies the owner of this folder.
RUN useradd --uid 10001 --no-create-home app && mkdir /data && chown app /data
USER app

CMD ["python", "-m", "expense_bot.telegram"]
