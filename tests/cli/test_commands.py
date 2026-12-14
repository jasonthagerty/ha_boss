"""Tests for CLI commands."""

from unittest.mock import AsyncMock, patch

import pytest
from typer.testing import CliRunner

from ha_boss.cli.commands import app
from ha_boss.core.config import Config, HomeAssistantConfig, load_config

runner = CliRunner()


@pytest.fixture
def temp_dirs(tmp_path):
    """Create temporary directories for tests."""
    config_dir = tmp_path / "config"
    data_dir = tmp_path / "data"
    config_dir.mkdir()
    data_dir.mkdir()
    return {"config": config_dir, "data": data_dir, "tmp": tmp_path}


@pytest.fixture
def mock_config():
    """Create mock configuration."""
    return Config(
        home_assistant=HomeAssistantConfig(
            url="http://homeassistant.local:8123",
            token="test_token",
        ),
        mode="production",
    )


class TestInitCommand:
    """Tests for init command."""

    def test_init_creates_files(self, temp_dirs):
        """Test that init creates configuration files."""
        result = runner.invoke(
            app,
            [
                "init",
                "--config-dir",
                str(temp_dirs["config"]),
                "--data-dir",
                str(temp_dirs["data"]),
            ],
        )

        assert result.exit_code == 0
        assert (temp_dirs["config"] / "config.yaml").exists()
        assert (temp_dirs["config"] / ".env").exists()
        assert "Initialization complete" in result.stdout

    def test_init_config_mode_settable_by_env(self, temp_dirs, monkeypatch):
        """The config.yaml written by init leaves mode unset, so MODE takes effect."""
        result = runner.invoke(
            app,
            [
                "init",
                "--config-dir",
                str(temp_dirs["config"]),
                "--data-dir",
                str(temp_dirs["data"]),
            ],
        )
        assert result.exit_code == 0, result.output
        monkeypatch.chdir(temp_dirs["tmp"])
        monkeypatch.setenv("HA_URL", "http://h:8123")
        monkeypatch.setenv("HA_TOKEN", "t")
        monkeypatch.setenv("MODE", "dry_run")

        assert load_config(temp_dirs["config"] / "config.yaml").mode == "dry_run"

    def test_init_force_overwrites(self, temp_dirs):
        """Test that init --force overwrites existing files."""
        config_file = temp_dirs["config"] / "config.yaml"
        config_file.write_text("old content")

        result = runner.invoke(
            app,
            [
                "init",
                "--config-dir",
                str(temp_dirs["config"]),
                "--data-dir",
                str(temp_dirs["data"]),
                "--force",
            ],
        )

        assert result.exit_code == 0
        content = config_file.read_text()
        assert "old content" not in content
        assert "home_assistant:" in content

    def test_init_without_force_keeps_existing(self, temp_dirs):
        """Test that init without --force keeps existing files."""
        config_file = temp_dirs["config"] / "config.yaml"
        config_file.write_text("# existing config")

        result = runner.invoke(
            app,
            [
                "init",
                "--config-dir",
                str(temp_dirs["config"]),
                "--data-dir",
                str(temp_dirs["data"]),
            ],
        )

        assert result.exit_code == 0
        assert "already exists" in result.stdout

    def test_init_creates_database(self, temp_dirs):
        """Test that init creates database file."""
        result = runner.invoke(
            app,
            [
                "init",
                "--config-dir",
                str(temp_dirs["config"]),
                "--data-dir",
                str(temp_dirs["data"]),
            ],
        )

        assert result.exit_code == 0
        # Database initialization should succeed
        assert "Database initialized" in result.stdout or "database" in result.stdout.lower()


class TestStartCommand:
    """Tests for start command."""

    @patch("ha_boss.cli.commands.load_config")
    def test_start_attempts_to_run(self, mock_load):
        """Test that start command now attempts to run the service."""
        from ha_boss.core.config import Config, DatabaseConfig, HomeAssistantConfig

        mock_load.return_value = Config(
            home_assistant=HomeAssistantConfig(
                url="http://test:8123",
                token="test_token",
            ),
            database=DatabaseConfig(
                path=":memory:",
                retention_days=30,
            ),
            mode="testing",
        )

        result = runner.invoke(app, ["start", "--foreground"])

        # Service is now implemented, so should NOT show "not implemented"
        assert "not yet implemented" not in result.stdout.lower()
        # Should show it's initializing
        assert "initializing" in result.stdout.lower()


class TestStatusCommand:
    """Tests for status command."""

    @patch("ha_boss.cli.commands.load_config")
    @patch("ha_boss.cli.commands._check_ha_connection")
    @patch("ha_boss.cli.commands._show_db_stats")
    def test_status_shows_config(self, mock_stats, mock_check, mock_load, mock_config):
        """Test that status command shows configuration."""
        mock_load.return_value = mock_config
        mock_check.return_value = AsyncMock()
        mock_stats.return_value = AsyncMock()

        result = runner.invoke(app, ["status"])

        assert "homeassistant.local" in result.stdout
        assert "production" in result.stdout


class TestConfigValidateCommand:
    """Tests for config validate command."""

    @patch("ha_boss.cli.commands.load_config")
    @patch("ha_boss.cli.commands._check_ha_connection")
    def test_validate_config_success(self, mock_check, mock_load, mock_config):
        """Test successful configuration validation."""
        mock_load.return_value = mock_config
        mock_check.return_value = AsyncMock()

        result = runner.invoke(app, ["config", "validate"])

        assert result.exit_code == 0
        assert "valid" in result.stdout.lower()

    @patch("ha_boss.cli.commands.load_config")
    def test_validate_config_invalid(self, mock_load):
        """Test configuration validation with invalid config."""
        from ha_boss.core.exceptions import ConfigurationError

        mock_load.side_effect = ConfigurationError("Invalid config")

        result = runner.invoke(app, ["config", "validate"])

        assert result.exit_code == 1
        assert "Invalid config" in result.stdout or "error" in result.stdout.lower()

    @patch("ha_boss.cli.commands._check_ha_connection")
    def test_validate_config_reads_config_path_env(self, mock_check, tmp_path, monkeypatch):
        """Without --config, the CLI loads the file named by CONFIG_PATH."""
        monkeypatch.chdir(tmp_path)  # no config.yaml on the search paths
        config_file = tmp_path / "custom.yaml"
        config_file.write_text("home_assistant:\n  url: http://h:8123\n  token: t\nmode: testing\n")

        result = runner.invoke(app, ["config", "validate"], env={"CONFIG_PATH": str(config_file)})

        assert result.exit_code == 0, result.stdout
        assert "testing" in result.stdout
        assert f"Loaded from: {config_file}" in result.stdout.replace("\n", "")


class TestDbCleanupCommand:
    """Tests for db cleanup command."""

    @patch("ha_boss.cli.commands.load_config")
    @patch("ha_boss.cli.commands._cleanup_db")
    def test_cleanup_dry_run(self, mock_cleanup, mock_load, mock_config):
        """Test database cleanup with dry-run flag."""
        mock_load.return_value = mock_config
        mock_cleanup.return_value = AsyncMock()

        result = runner.invoke(app, ["db", "cleanup", "--days", "30", "--dry-run"])

        assert result.exit_code == 0
        # Verify dry_run was passed
        mock_cleanup.assert_called_once()
        assert mock_cleanup.call_args[0][2] is True  # dry_run parameter

    @patch("ha_boss.cli.commands.load_config")
    @patch("ha_boss.cli.commands._cleanup_db")
    def test_cleanup_with_days(self, mock_cleanup, mock_load, mock_config):
        """Test database cleanup with custom days parameter."""
        mock_load.return_value = mock_config
        mock_cleanup.return_value = AsyncMock()

        result = runner.invoke(app, ["db", "cleanup", "--days", "7", "--dry-run"])

        assert result.exit_code == 0
        # Verify days parameter was passed correctly
        assert mock_cleanup.call_args[0][1] == 7


class TestErrorHandling:
    """Tests for error handling."""

    @patch("ha_boss.cli.commands.load_config")
    def test_handle_configuration_error(self, mock_load):
        """Test handling of configuration errors."""
        from ha_boss.core.exceptions import ConfigurationError

        mock_load.side_effect = ConfigurationError("Config file not found")

        result = runner.invoke(app, ["status"])

        assert result.exit_code == 1
        assert "Error" in result.stdout or "error" in result.stdout.lower()
        assert "Config file not found" in result.stdout

    @patch("ha_boss.cli.commands.load_config")
    def test_handle_connection_error(self, mock_load):
        """Test handling of connection errors."""
        from ha_boss.core.exceptions import HomeAssistantConnectionError

        mock_load.side_effect = HomeAssistantConnectionError("Cannot connect")

        result = runner.invoke(app, ["status"])

        assert result.exit_code == 1
        assert "Cannot connect" in result.stdout


class TestHelpOutput:
    """Tests for help output."""

    def test_main_help(self):
        """Test main help output."""
        result = runner.invoke(app, ["--help"])

        assert result.exit_code == 0
        assert "HA Boss" in result.stdout
        assert "init" in result.stdout
        assert "start" in result.stdout
        assert "status" in result.stdout
        assert "heal" in result.stdout

    def test_init_help(self):
        """Test init command help."""
        result = runner.invoke(app, ["init", "--help"])

        assert result.exit_code == 0
        assert "config" in result.stdout.lower()
        assert "database" in result.stdout.lower()

    def test_config_validate_help(self):
        """Test config validate command help."""
        result = runner.invoke(app, ["config", "validate", "--help"])

        assert result.exit_code == 0
        assert "validate" in result.stdout.lower()

    def test_db_cleanup_help(self):
        """Test db cleanup command help."""
        result = runner.invoke(app, ["db", "cleanup", "--help"])

        assert result.exit_code == 0
        assert "cleanup" in result.stdout.lower()
        assert "days" in result.stdout.lower()


class TestConfigValidateErrors:
    """Tests for config validate command error handling."""

    @patch("ha_boss.cli.commands.load_config")
    @patch("ha_boss.cli.commands.create_ha_client")
    def test_validate_auth_error(self, mock_client, mock_load, mock_config):
        """Test config validate with authentication error."""
        from ha_boss.core.exceptions import HomeAssistantAuthError

        mock_load.return_value = mock_config

        async def mock_create_client_auth_error(config):
            raise HomeAssistantAuthError("Invalid token")

        mock_client.side_effect = mock_create_client_auth_error

        result = runner.invoke(app, ["config", "validate"])

        assert result.exit_code == 0  # Command doesn't fail, shows error message
        assert "Authentication failed" in result.stdout or "auth" in result.stdout.lower()

    @patch("ha_boss.cli.commands.load_config")
    @patch("ha_boss.cli.commands.create_ha_client")
    def test_validate_connection_error(self, mock_client, mock_load, mock_config):
        """Test config validate with connection error."""
        from ha_boss.core.exceptions import HomeAssistantConnectionError

        mock_load.return_value = mock_config

        async def mock_create_client_conn_error(config):
            raise HomeAssistantConnectionError("Cannot connect")

        mock_client.side_effect = mock_create_client_conn_error

        result = runner.invoke(app, ["config", "validate"])

        assert result.exit_code == 0  # Command doesn't fail, shows error message
        assert "Connection failed" in result.stdout or "connection" in result.stdout.lower()


class TestStatusCommandVariations:
    """Tests for status command with various states."""

    @patch("ha_boss.cli.commands.load_config")
    @patch("ha_boss.cli.commands.create_ha_client")
    def test_status_with_unavailable_entities(self, mock_client, mock_load, mock_config):
        """Test status command showing unavailable entities."""
        mock_load.return_value = mock_config

        mock_ha_client = AsyncMock()
        mock_ha_client.get_states = AsyncMock(
            return_value=[
                {"entity_id": "sensor.test1", "state": "unavailable"},
                {"entity_id": "sensor.test2", "state": "ok"},
            ]
        )
        mock_ha_client.__aenter__ = AsyncMock(return_value=mock_ha_client)
        mock_ha_client.__aexit__ = AsyncMock(return_value=None)

        async def mock_create_client(config):
            return mock_ha_client

        mock_client.side_effect = mock_create_client

        result = runner.invoke(app, ["status"])

        assert result.exit_code == 0

    @patch("ha_boss.cli.commands.load_config")
    @patch("ha_boss.cli.commands.create_ha_client")
    def test_status_connection_error(self, mock_client, mock_load, mock_config):
        """Test status command with connection error."""
        from ha_boss.core.exceptions import HomeAssistantConnectionError

        mock_load.return_value = mock_config

        async def mock_create_client_error(config):
            raise HomeAssistantConnectionError("Cannot connect")

        mock_client.side_effect = mock_create_client_error

        result = runner.invoke(app, ["status"])

        # Should handle error gracefully
        assert result.exit_code != 0 or "error" in result.stdout.lower()


class TestStartCommandFlow:
    """Tests for start command."""

    @patch("ha_boss.cli.commands.load_config")
    def test_start_help(self, mock_load):
        """Test start command help output."""
        result = runner.invoke(app, ["start", "--help"])

        assert result.exit_code == 0
        assert "start" in result.stdout.lower()
        assert "foreground" in result.stdout.lower()

    @patch("ha_boss.cli.commands.load_config")
    @patch("ha_boss.service.main.HABossService")
    def test_start_foreground_mode(self, mock_service_class, mock_load, mock_config):
        """Test start command in foreground mode."""
        mock_load.return_value = mock_config

        # Mock the service
        mock_service = AsyncMock()
        mock_service.start = AsyncMock()
        mock_service_class.return_value = mock_service

        # Mock asyncio.run to avoid actually starting the service
        with patch("ha_boss.cli.commands.asyncio.run") as mock_run:
            result = runner.invoke(app, ["start", "--foreground"])

            # Should attempt to run service
            assert mock_run.called or result.exit_code == 0


class TestInitCommandVariations:
    """Additional tests for init command."""

    def test_init_with_existing_config(self, temp_dirs):
        """Test init when config already exists."""
        # Create existing config
        config_file = temp_dirs["config"] / "config.yaml"
        config_file.write_text("existing: config")

        result = runner.invoke(
            app,
            [
                "init",
                "--config-dir",
                str(temp_dirs["config"]),
                "--data-dir",
                str(temp_dirs["data"]),
            ],
        )

        # Should not overwrite existing config
        assert result.exit_code == 0
        assert config_file.exists()

    def test_init_help(self):
        """Test init command help."""
        result = runner.invoke(app, ["init", "--help"])

        assert result.exit_code == 0
        assert "init" in result.stdout.lower()


class TestDbCommands:
    """Additional tests for database commands."""

    def test_db_help(self):
        """Test db command group help."""
        result = runner.invoke(app, ["db", "--help"])

        assert result.exit_code == 0
        assert "db" in result.stdout.lower() or "database" in result.stdout.lower()

    def test_db_cleanup_help(self):
        """Test db cleanup command help."""
        result = runner.invoke(app, ["db", "cleanup", "--help"])

        assert result.exit_code == 0
        assert "cleanup" in result.stdout.lower()


class TestConfigCommands:
    """Additional tests for config commands."""

    def test_config_help(self):
        """Test config command group help."""
        result = runner.invoke(app, ["config", "--help"])

        assert result.exit_code == 0
        assert "config" in result.stdout.lower()

    @patch("ha_boss.cli.commands.load_config")
    @patch("ha_boss.cli.commands.asyncio.run")
    def test_config_validate_executes(self, mock_run, mock_load, mock_config):
        """Test config validate command executes."""
        mock_load.return_value = mock_config

        result = runner.invoke(app, ["config", "validate"])

        # Should execute
        assert mock_run.called or result.exit_code == 0
