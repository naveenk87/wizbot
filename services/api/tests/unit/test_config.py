from app import config
from app.config import Settings


def test_settings_read_environment_variables(monkeypatch):
    monkeypatch.setenv("API_PORT", "9001")
    monkeypatch.setenv("WHATSAPP_API_VERSION", "v99.0")
    settings = Settings(_env_file=None)
    assert settings.api_port == 9001
    assert settings.whatsapp_api_version == "v99.0"


def test_get_settings_is_cached():
    config.get_settings.cache_clear()
    try:
        assert config.get_settings() is config.get_settings()
    finally:
        config.get_settings.cache_clear()


def test_override_settings_fixture_replaces_get_settings(override_settings):
    custom = override_settings(whatsapp_app_secret="rotated")
    assert config.get_settings() is custom
    assert config.get_settings().whatsapp_app_secret == "rotated"
