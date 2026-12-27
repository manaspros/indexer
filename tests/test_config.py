import os
import stat
import subprocess

import pytest

from indexer import config as cfg
from indexer.config import Config, ConfigError, Secret


def test_config_round_trips(tmp_path):
    config = Config.create(tmp_path)
    config.sources = {"github": True, "slack": False}
    config.excluded_containers = frozenset({'slack:channel:"odd"\\name'})
    config.save()
    assert Config.load(tmp_path) == config


def test_defaults_bind_to_localhost_and_publish_limits(tmp_path):
    config = Config.create(tmp_path)
    assert config.host == "127.0.0.1"
    assert config.extra_tools is False
    assert (config.max_age_restricted_minutes, config.max_age_members_minutes) == (60, 1440)


def test_create_keeps_an_existing_server_id(tmp_path):
    assert Config.create(tmp_path).server_id == Config.create(tmp_path).server_id


@pytest.mark.parametrize("line", [
    "port = 0", 'port = "8765"', "extra_tools = 1", "access_minutes = 40", "unknown = 1",
    "content_minutes = -1", "rerank_depth = 0", "long_passages = -1",
    "short_passage_chars = 50", 'github_api = "http://api.example"',
    'excluded_sources = "slack"', 'excluded_sources = ["Slack"]', 'excluded_containers = ["C0123"]',
    'public_url = "context.example"', 'public_url = "https://context.example/x"',
])
def test_bad_settings_are_refused(tmp_path, line):
    Config.create(tmp_path)
    path = tmp_path / "config.toml"
    key = line.split(" =")[0]
    kept = [old for old in path.read_text("utf-8").splitlines() if not old.startswith(f"{key} =")]
    path.write_text("\n".join([line, *kept]), "utf-8")
    with pytest.raises(ConfigError):
        Config.load(tmp_path)


def test_missing_config_says_what_to_run(tmp_path):
    with pytest.raises(ConfigError, match="indexer init"):
        Config.load(tmp_path)


def test_environment_secret_wins_over_file(tmp_path, monkeypatch):
    config = Config.create(tmp_path)
    monkeypatch.delenv("INDEXER_GITHUB_TOKEN", raising=False)
    assert config.secret("github") is None
    config.save_secret("github", "from-file")
    assert config.secret("github").reveal() == "from-file"
    monkeypatch.setenv("INDEXER_GITHUB_TOKEN", "from-env")
    assert config.secret("github").reveal() == "from-env"


def test_secret_never_shows_itself():
    secret = Secret("hunter2")
    assert "hunter2" not in f"{secret} {secret!r} {[secret]}"


@pytest.mark.skipif(os.name == "nt", reason="POSIX permissions")
def test_secret_file_is_private_and_loose_files_are_refused(tmp_path):
    config = Config.create(tmp_path)
    config.save_secret("github", "s")
    path = config.secret_path("github")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    path.chmod(0o644)
    with pytest.raises(ConfigError, match="other users"):
        config.secret("github")


@pytest.mark.skipif(os.name != "nt", reason="Windows permissions")
def test_secret_file_is_private_and_loose_files_are_refused_on_windows(tmp_path):
    import subprocess
    config = Config.create(tmp_path)
    config.save_secret("github", "s")
    path = config.secret_path("github")
    assert config.secret("github").reveal() == "s"
    subprocess.run(["icacls", str(path), "/grant", "*S-1-1-0:R"], check=True, capture_output=True)  # Everyone
    with pytest.raises(ConfigError, match="other users"):
        config.secret("github")


@pytest.mark.parametrize("sddl, loose", [
    ("D:P(A;;FA;;;S-1-5-21-1-2-3-1001)", False),
    ("D:P(A;;FA;;;SY)(A;;FA;;;BA)(A;;FA;;;S-1-5-21-1-2-3-1001)", False),
    ("D:P(A;;FR;;;WD)", True), ("D:AI(A;ID;0x1200a9;;;BU)", True), ("D:(A;;FR;;;AU)", True),
    ("D:P(A;;FA;;;S-1-5-21-1-2-3-1001)(A;;FR;;;S-1-5-21-1-2-3-1002)", True),
    ("D:NO_ACCESS_CONTROL", True), ("", True),
])
def test_windows_permission_text_is_judged(sddl, loose):
    assert cfg.sddl_is_loose(sddl) is loose


@pytest.mark.parametrize("existing", [False, True])
def test_a_folder_others_can_read_is_refused(tmp_path, existing):
    home = tmp_path / "shared"
    home.mkdir()
    if existing:
        Config.create(home)
    if os.name == "nt":
        subprocess.run(["icacls", str(home), "/grant", "*S-1-1-0:(OI)(CI)R"], capture_output=True, check=True)
        with pytest.raises(ConfigError, match="other users"):
            Config.create(home)
        assert (home / "config.toml").exists() is existing
    else:
        home.chmod(0o755)
        Config.create(home)
        assert not cfg.readable_by_others(home)
