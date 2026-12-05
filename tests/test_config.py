# tests/test_config.py
from yt_digest.config import load_config


def test_load_config_from_yaml(tmp_path):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("""
openrouter:
  model: deepseek/deepseek-v4.1-flash

db_path: ~/.yt-digest/data.db
""")
    config = load_config(str(config_file))
    assert config.openrouter.model == "deepseek/deepseek-v4.1-flash"
    assert config.db_path.endswith(".yt-digest/data.db")


def test_config_env_var_substitution(tmp_path, monkeypatch):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("""
openrouter:
  model: ${YT_MODEL}

db_path: /tmp/test.db
""")
    monkeypatch.setenv("YT_MODEL", "deepseek/replaced")
    config = load_config(str(config_file))
    assert config.openrouter.model == "deepseek/replaced"


def test_the_repository_config_needs_no_slack_or_apify(monkeypatch):
    monkeypatch.delenv("SLACK_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("APIFY_API_KEY", raising=False)
    config = load_config("config.yaml")
    assert not hasattr(config, "slack") and not hasattr(config, "apify")
