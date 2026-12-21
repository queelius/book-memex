"""
Tests for core utility modules: config, ident.

Tests focus on behavior and contracts, not implementation details.
"""

import tempfile
import json
from pathlib import Path
from unittest.mock import patch

# Module under test
from book_memex import ident
from book_memex import config


# ============================================================================
# IDENT MODULE TESTS
# ============================================================================





class TestGenerateHashId:
    """Test hash ID generation behavior."""

    def test_returns_hex_string(self):
        """Hash should be a hexadecimal string."""
        entry = {"title": "Test Book", "creators": ["Author"], "language": "en"}
        result = ident.generate_hash_id(entry)
        assert all(c in "0123456789abcdef" for c in result)

    def test_same_entry_same_hash(self):
        """Same metadata should produce same hash."""
        entry = {"title": "Test Book", "creators": ["Author"], "language": "en"}
        hash1 = ident.generate_hash_id(entry)
        hash2 = ident.generate_hash_id(entry)
        assert hash1 == hash2

    def test_different_entries_different_hash(self):
        """Different metadata should produce different hash."""
        entry1 = {"title": "Book One", "creators": ["Author"], "language": "en"}
        entry2 = {"title": "Book Two", "creators": ["Author"], "language": "en"}
        assert ident.generate_hash_id(entry1) != ident.generate_hash_id(entry2)

    def test_empty_entry_still_generates_hash(self):
        """Empty entry should still produce a valid hash (fallback to UUID)."""
        entry = {}
        result = ident.generate_hash_id(entry)
        assert len(result) == 64  # SHA256 hex length

    def test_hash_length_is_64(self):
        """SHA256 hash should be 64 characters."""
        entry = {"title": "Test", "creators": ["Author"], "language": "en"}
        assert len(ident.generate_hash_id(entry)) == 64


class TestAddUniqueId:
    """Test unique ID addition behavior."""

    def test_adds_unique_id_field(self):
        """Function should add 'unique_id' to entry."""
        entry = {"title": "Test Book"}
        result = ident.add_unique_id(entry)
        assert "unique_id" in result

    def test_returns_modified_entry(self):
        """Should return the same entry object, modified."""
        entry = {"title": "Test Book"}
        result = ident.add_unique_id(entry)
        assert result is entry

    def test_unique_id_is_valid_hash(self):
        """Added ID should be a valid hash string."""
        entry = {"title": "Test", "creators": ["Author"], "language": "en"}
        result = ident.add_unique_id(entry)
        assert len(result["unique_id"]) == 64


# ============================================================================
# CONFIG MODULE TESTS
# ============================================================================







class TestConfigFilePaths:
    """Test config file path resolution."""

    def test_get_config_path_returns_path(self):
        """get_config_path should return a Path object."""
        result = config.get_config_path()
        assert isinstance(result, Path)

    def test_config_path_ends_with_json(self):
        """Config file should be JSON format."""
        result = config.get_config_path()
        assert result.name == "config.json"

    def test_config_path_in_user_directory(self):
        """Config should be in user's home directory tree."""
        result = config.get_config_path()
        home = Path.home()
        # Config should be somewhere under home
        assert str(home) in str(result)


class TestLoadConfig:
    """Test configuration loading behavior."""

    def test_returns_ebk_config(self):
        """load_config should return EBKConfig instance."""
        with patch.object(config, 'get_config_path') as mock_path:
            mock_path.return_value = Path("/nonexistent/config.json")
            result = config.load_config()
            assert isinstance(result, config.EBKConfig)

    def test_returns_defaults_when_file_missing(self):
        """Missing config file should return default config."""
        with patch.object(config, 'get_config_path') as mock_path:
            mock_path.return_value = Path("/nonexistent/config.json")
            result = config.load_config()
            # Should have default values
            assert result.server.port == 8000

    def test_loads_from_existing_file(self):
        """Should load values from existing config file."""
        with tempfile.NamedTemporaryFile(
            mode='w', suffix='.json', delete=False
        ) as f:
            json.dump({
                "server": {"port": 9999},
                "cli": {},
                "library": {}
            }, f)
            temp_path = Path(f.name)

        try:
            with patch.object(config, 'get_config_path', return_value=temp_path):
                result = config.load_config()
                assert result.server.port == 9999
        finally:
            temp_path.unlink()

    def test_handles_invalid_json_gracefully(self):
        """Invalid JSON should return defaults, not crash."""
        with tempfile.NamedTemporaryFile(
            mode='w', suffix='.json', delete=False
        ) as f:
            f.write("not valid json {{{")
            temp_path = Path(f.name)

        try:
            with patch.object(config, 'get_config_path', return_value=temp_path):
                # Should not raise, should return defaults
                result = config.load_config()
                assert isinstance(result, config.EBKConfig)
        finally:
            temp_path.unlink()


class TestSaveConfig:
    """Test configuration saving behavior."""

    def test_creates_config_file(self):
        """save_config should create the config file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "ebk" / "config.json"

            with patch.object(config, 'get_config_path', return_value=config_path):
                cfg = config.EBKConfig()
                config.save_config(cfg)

                assert config_path.exists()

    def test_saved_file_is_valid_json(self):
        """Saved config should be valid JSON."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "ebk" / "config.json"

            with patch.object(config, 'get_config_path', return_value=config_path):
                cfg = config.EBKConfig()
                config.save_config(cfg)

                with open(config_path) as f:
                    data = json.load(f)  # Should not raise
                    assert "server" in data

    def test_creates_parent_directories(self):
        """save_config should create parent directories if needed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "deep" / "nested" / "config.json"

            with patch.object(config, 'get_config_path', return_value=config_path):
                cfg = config.EBKConfig()
                config.save_config(cfg)

                assert config_path.parent.exists()


class TestUpdateConfig:
    """Test configuration update behavior."""

    def test_updates_specific_fields(self):
        """update_config should only modify specified fields."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.json"

            # Create initial config
            initial = config.EBKConfig()
            initial.server.port = 1111
            initial.cli.verbose = False

            with patch.object(config, 'get_config_path', return_value=config_path):
                config.save_config(initial)

                # Update only one field
                config.update_config(server_port=2222)

                # Reload and verify
                result = config.load_config()
                assert result.server.port == 2222
                assert result.cli.verbose is False  # Unchanged

    def test_update_server_settings(self):
        """Should be able to update server settings."""
        with tempfile.TemporaryDirectory() as tmpdir:
            config_path = Path(tmpdir) / "config.json"

            with patch.object(config, 'get_config_path', return_value=config_path):
                config.save_config(config.EBKConfig())

                config.update_config(
                    server_host="127.0.0.1",
                    server_port=9000,
                )

                result = config.load_config()
                assert result.server.host == "127.0.0.1"
                assert result.server.port == 9000




class TestComputeUniqueId:
    """BM-4: one canonical durable-id generator, with ISBN normalization."""

    def test_isbn_path_normalizes_formatting(self):
        clean = ident.compute_unique_id(
            {"title": "T", "identifiers": {"isbn": "9780134685991"}}
        )
        hyphenated = ident.compute_unique_id(
            {"title": "T", "identifiers": {"isbn": "978-0-13-468599-1"}}
        )
        assert clean == hyphenated == "isbn_9780134685991"

    def test_hash_path_is_deterministic(self):
        meta = {"title": "Some Book", "creators": ["Alice", "Bob"]}
        a = ident.compute_unique_id(meta)
        b = ident.compute_unique_id(dict(meta))
        assert a == b
        assert len(a) == 16
        assert not a.startswith("isbn_")

    def test_import_service_delegates_to_canonical(self):
        from book_memex.services.import_service import ImportService

        meta = {"title": "X", "identifiers": {"isbn": "978-0-13-468599-1"}}
        assert ImportService._generate_unique_id(meta) == ident.compute_unique_id(meta)

    def test_normalize_isbn_strips_and_uppercases(self):
        assert ident.normalize_isbn("0-201-53082-1") == "0201530821"
        assert ident.normalize_isbn("80-902734-1-x") == "809027341X"
