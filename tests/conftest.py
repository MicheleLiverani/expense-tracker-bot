from pathlib import Path

import pytest

from expense_bot.config import Settings, load_texts

CONFIG_DIR = Path(__file__).parent.parent / "config"


@pytest.fixture
def env(tmp_path):
    """Only the required variables, plus test paths."""
    return {
        "TELEGRAM_BOT_TOKEN": "123:secret-token",
        "TELEGRAM_GROUP_ID": "-100",
        "PERSON_A_ID": "1",
        "PERSON_A_NAME": "Anna",
        "PERSON_B_ID": "2",
        "PERSON_B_NAME": "Bruno",
        "MODEL": "openrouter:vendor/model",
        "ADMIN_USER": "admin",
        "ADMIN_PASSWORD": "admin-password",
        "ADMIN_SECRET": "admin-secret",
        "DATA_DIR": str(tmp_path),
        "CONFIG_DIR": str(CONFIG_DIR),
    }


@pytest.fixture
def settings(env):
    return Settings.from_env(env)


@pytest.fixture
def texts(settings):
    return load_texts(settings.config_dir)
