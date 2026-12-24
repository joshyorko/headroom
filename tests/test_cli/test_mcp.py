"""Integration tests for MCP CLI commands.

These are real tests that:
- Actually write/read config files
- Test actual CLI behavior
- Test MCP server initialization (when MCP SDK is available)
"""

import os
import shutil
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from click.testing import CliRunner

from headroom.cli.main import main
from headroom.mcp_registry.base import ServerSpec

# Check if MCP SDK is available
try:
    import mcp  # noqa: F401

    MCP_AVAILABLE = True
except ImportError:
    MCP_AVAILABLE = False


@pytest.fixture
def mock_mcp_available():
    """Mock MCP SDK as available for testing install/uninstall commands."""
    mock_mcp = MagicMock()
    with patch.dict(sys.modules, {"mcp": mock_mcp}):
        yield mock_mcp


class FakeRegistrar:
    name = "fake"
    display_name = "Fake Agent"

    def __init__(self, *, configured: bool = True) -> None:
        self.configured = configured
        self.removed: list[str] = []

    def detect(self) -> bool:
        return True

    def get_server(self, server_name: str) -> ServerSpec | None:
        if self.configured and server_name == "headroom":
            return ServerSpec(name="headroom", command="headroom", args=("mcp", "serve"))
        return None

    def unregister_server(self, server_name: str) -> bool:
        if self.configured and server_name == "headroom":
            self.configured = False
            self.removed.append(server_name)
            return True
        return False


#
# Note: Tests for the 'mcp install' command's writes/idempotency/CLI-vs-file
# fallback used to live here, but they were tightly coupled to private
# module globals (config paths, shutil.which) and exercised the same surface
# already covered by:
#   - tests/test_mcp_registry/test_claude_registrar.py (file/CLI behavior
#     with proper constructor injection — no patches)
#   - tests/test_mcp_registry/test_install.py (orchestrator semantics with
#     fake registrars)
# Removing the duplicates leaves the CLI as glue: argument parsing +
# output formatting, which is straightforward and not worth its own test
# layer.


class TestMCPUninstallCommand:
    """Test 'headroom mcp uninstall' command."""

    def test_uninstall_removes_headroom(self, mock_mcp_available):
        """Uninstall removes headroom through detected registrars."""
        registrar = FakeRegistrar()

        runner = CliRunner()
        with patch("headroom.mcp_registry.get_all_registrars", return_value=[registrar]):
            result = runner.invoke(main, ["mcp", "uninstall"])

        assert result.exit_code == 0
        assert "removed" in result.output.lower()
        assert registrar.removed == ["headroom"]

    def test_uninstall_checks_only_headroom_servers(self):
        """Uninstall only asks registrars to remove Headroom-owned servers."""
        registrar = FakeRegistrar()

        runner = CliRunner()
        with patch("headroom.mcp_registry.get_all_registrars", return_value=[registrar]):
            result = runner.invoke(main, ["mcp", "uninstall"])

        assert result.exit_code == 0
        assert registrar.removed == ["headroom"]

    def test_uninstall_no_config_file(self):
        """Uninstall with no config file exits cleanly."""
        runner = CliRunner()
        with patch("headroom.mcp_registry.get_all_registrars", return_value=[]):
            result = runner.invoke(main, ["mcp", "uninstall"])

        assert result.exit_code == 0
        assert "nothing to uninstall" in result.output.lower()

    def test_uninstall_not_configured(self):
        """Uninstall when headroom not in config exits cleanly."""
        registrar = FakeRegistrar(configured=False)

        runner = CliRunner()
        with patch("headroom.mcp_registry.get_all_registrars", return_value=[registrar]):
            result = runner.invoke(main, ["mcp", "uninstall"])

        assert result.exit_code == 0
        assert "not configured" in result.output.lower()

    def test_uninstall_agent_filter_restricts_registrars(self):
        """--agent limits uninstallation to the named registrars."""
        antigravity = FakeRegistrar()
        antigravity.name = "antigravity"
        claude = FakeRegistrar()
        claude.name = "claude"

        runner = CliRunner()
        with patch(
            "headroom.mcp_registry.get_all_registrars",
            return_value=[antigravity, claude],
        ):
            result = runner.invoke(main, ["mcp", "uninstall", "--agent", "antigravity"])

        assert result.exit_code == 0
        assert antigravity.removed == ["headroom"]
        assert claude.removed == []

    def test_uninstall_agent_filter_no_match_exits_nonzero(self):
        """--agent with no matching registrar exits non-zero."""
        runner = CliRunner()
        with patch("headroom.mcp_registry.get_all_registrars", return_value=[FakeRegistrar()]):
            result = runner.invoke(main, ["mcp", "uninstall", "--agent", "bogus"])

        assert result.exit_code == 1
        assert "no agents matched" in result.output.lower()


class TestMCPStatusCommand:
    """Test 'headroom mcp status' command."""

    def test_status_not_configured(self):
        """Status shows not configured when no config."""
        runner = CliRunner()
        registrar = FakeRegistrar(configured=False)
        with patch("headroom.mcp_registry.get_all_registrars", return_value=[registrar]):
            result = runner.invoke(main, ["mcp", "status"])

        assert result.exit_code == 0
        assert "MCP SDK" in result.output
        # Should show not configured
        assert (
            "✗" in result.output
            or "Not configured" in result.output.lower()
            or "No config" in result.output
        )

    def test_status_configured(self, mock_mcp_available):
        """Status reports configured when a registrar has headroom."""
        registrar = FakeRegistrar(configured=True)

        runner = CliRunner()
        with patch("headroom.mcp_registry.get_all_registrars", return_value=[registrar]):
            result = runner.invoke(main, ["mcp", "status"])

        assert result.exit_code == 0
        assert "✓ Configured" in result.output


class TestMCPServeCommand:
    """Test 'headroom mcp serve' command."""

    @pytest.mark.skipif(not MCP_AVAILABLE, reason="MCP SDK not installed")
    def test_codex_proxy_binds_token_to_provider_only(self, monkeypatch, tmp_path):
        import httpx

        from headroom.ccr.mcp_server import HeadroomMCPServer

        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        monkeypatch.setenv("HEADROOM_PROXY_URL", "https://override.invalid")
        (tmp_path / "config.toml").write_text(
            '[model_providers.headroom]\nbase_url = "https://proxy.test/tenant/v1/"\n'
            "[model_providers.headroom.http_headers]\n"
            'X-Headroom-Proxy-Token = "test-token"\nAuthorization = "ignore-me"\n'
        )
        requests = []

        def respond(request):
            requests.append(request)
            if request.url.path.endswith("/stats"):
                return httpx.Response(200, json={"requests_total": 9})
            if request.url.path.endswith("/livez"):
                return httpx.Response(200, json={"alive": True, "status": "healthy"})
            return httpx.Response(307, headers={"location": "https://redirect.invalid"})

        async def run_stdio(server):
            assert await server._fetch_full_proxy_stats() == {"requests_total": 9}
            with pytest.raises(httpx.HTTPStatusError):
                await server._retrieve_via_proxy("12345678")
            assert await server._probe_proxy_unreachable() is None

        client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw)
        )
        monkeypatch.setattr(HeadroomMCPServer, "run_stdio", run_stdio)
        result = CliRunner().invoke(
            main, ["mcp", "serve", "--codex-proxy", "--proxy-url", "https://cli.invalid"]
        )
        assert result.exit_code == 0, result.output
        assert "test-token" not in result.output
        assert [(str(r.url), r.headers.get("X-Headroom-Proxy-Token")) for r in requests] == [
            ("https://proxy.test/tenant/stats", "test-token"),
            ("https://proxy.test/tenant/v1/retrieve", "test-token"),
            ("https://proxy.test/tenant/livez", None),
        ]
        assert all("Authorization" not in r.headers for r in requests)

    @pytest.mark.parametrize(
        "url",
        [
            "ftp://proxy",
            "https://user:secret@proxy",
            "https://proxy/?key=secret",
            "https://proxy/#secret",
            "http://",
            "http://bad host",
            "https://proxy:65536",
            "https://proxy/v1?",
        ],
    )
    def test_codex_proxy_rejects_invalid_provider_url(self, monkeypatch, tmp_path, url):
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        (tmp_path / "config.toml").write_text(
            f'[model_providers.headroom]\nbase_url = "{url}"\n'
            'http_headers = { X-Headroom-Proxy-Token = "secret" }\n'
        )
        result = CliRunner().invoke(main, ["mcp", "serve", "--codex-proxy"])
        assert result.exit_code != 0
        assert "base_url" in result.output
        assert "secret" not in result.output

    @pytest.mark.parametrize("headers", ["{}", '{ X-Headroom-Proxy-Token = " " }'])
    def test_codex_proxy_requires_token(self, monkeypatch, tmp_path, headers):
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        (tmp_path / "config.toml").write_text(
            '[model_providers.headroom]\nbase_url = "https://proxy.test/v1"\n'
            f"http_headers = {headers}\n"
        )
        result = CliRunner().invoke(main, ["mcp", "serve", "--codex-proxy"])
        assert result.exit_code != 0
        assert "X-Headroom-Proxy-Token" in result.output

    def test_codex_proxy_requires_stdio(self):
        result = CliRunner().invoke(main, ["mcp", "serve", "--codex-proxy", "--transport", "http"])
        assert result.exit_code != 0
        assert "stdio" in result.output

    def test_serve_help(self):
        """Serve command shows help."""
        runner = CliRunner()
        result = runner.invoke(main, ["mcp", "serve", "--help"])

        assert result.exit_code == 0
        assert "transport" in result.output
        assert "host" in result.output
        assert "port" in result.output
        assert "path" in result.output
        assert "proxy-url" in result.output
        assert "debug" in result.output

    def test_serve_defaults_to_stdio(self):
        """Serve command defaults to stdio transport."""
        fake_server = MagicMock()
        fake_server.run_stdio = AsyncMock()
        fake_server.run_streamable_http = AsyncMock()
        fake_server.cleanup = AsyncMock()

        runner = CliRunner()
        with patch("headroom.ccr.mcp_server.create_ccr_mcp_server", return_value=fake_server):
            result = runner.invoke(main, ["mcp", "serve"])

        assert result.exit_code == 0
        fake_server.run_stdio.assert_awaited_once()
        fake_server.run_streamable_http.assert_not_awaited()
        fake_server.cleanup.assert_awaited_once()

    def test_serve_http_transport_uses_http_settings(self):
        """Serve command uses HTTP transport when requested with mixed-case input."""
        fake_server = MagicMock()
        fake_server.run_stdio = AsyncMock()
        fake_server.run_streamable_http = AsyncMock()
        fake_server.cleanup = AsyncMock()

        runner = CliRunner()
        with patch("headroom.ccr.mcp_server.create_ccr_mcp_server", return_value=fake_server):
            result = runner.invoke(
                main,
                [
                    "mcp",
                    "serve",
                    "--transport",
                    "HTTP",
                    "--host",
                    "0.0.0.0",
                    "--port",
                    "9191",
                    "--path",
                    "/mcp",
                ],
            )

        assert result.exit_code == 0
        fake_server.run_stdio.assert_not_awaited()
        fake_server.run_streamable_http.assert_awaited_once_with(
            host="0.0.0.0",
            port=9191,
            path="/mcp",
            debug=False,
        )
        fake_server.cleanup.assert_awaited_once()


@pytest.mark.skipif(not MCP_AVAILABLE, reason="MCP SDK not installed")
class TestMCPServerInitialization:
    """Test actual MCP server creation.

    These tests require the MCP SDK to be installed.
    """

    def test_mcp_server_can_be_created(self):
        """MCP server can be instantiated."""
        from headroom.ccr.mcp_server import create_ccr_mcp_server

        server = create_ccr_mcp_server()
        assert server is not None
        assert server.proxy_url == "http://127.0.0.1:8787"

    def test_mcp_server_with_custom_url(self):
        """MCP server accepts custom proxy URL."""
        from headroom.ccr.mcp_server import create_ccr_mcp_server

        server = create_ccr_mcp_server(proxy_url="http://custom:9000")
        assert server.proxy_url == "http://custom:9000"

    def test_mcp_server_has_correct_tool_name(self):
        """MCP server is configured for headroom_retrieve tool."""
        from headroom.ccr.mcp_server import create_ccr_mcp_server
        from headroom.ccr.tool_injection import CCR_TOOL_NAME

        server = create_ccr_mcp_server()

        # Verify the server was created with correct configuration
        assert server.server is not None
        assert server.server.name == "headroom"
        # The tool name should be headroom_retrieve
        assert CCR_TOOL_NAME == "headroom_retrieve"


#
# Tests for "install via claude CLI" used to live here, exercising
# subprocess.run patches against the old direct CLI invocation. Equivalent
# coverage now lives in tests/test_mcp_registry/test_claude_registrar.py
# using constructor injection (`claude_cli="/path/to/fake"`) and bounded
# subprocess.run mocks at the registrar boundary — no module-level patches.


class TestMCPUninstallWithRegistrars:
    """Test mcp_uninstall delegates to registrars."""

    def test_uninstall_reports_removed_registrar_server(self):
        registrar = FakeRegistrar(configured=True)

        runner = CliRunner()
        with patch("headroom.mcp_registry.get_all_registrars", return_value=[registrar]):
            result = runner.invoke(main, ["mcp", "uninstall"])

        assert result.exit_code == 0
        assert "Fake Agent" in result.output
        assert registrar.removed == ["headroom"]

    def test_uninstall_skips_unconfigured_registrar(self):
        registrar = FakeRegistrar(configured=False)

        runner = CliRunner()
        with patch("headroom.mcp_registry.get_all_registrars", return_value=[registrar]):
            result = runner.invoke(main, ["mcp", "uninstall"])

        assert result.exit_code == 0
        assert "nothing to uninstall" in result.output.lower()
        assert registrar.removed == []

    def test_uninstall_reports_incomplete_cleanup_and_exits_nonzero(self, tmp_path, monkeypatch):
        # Issue #5129: an Antigravity cache that could not be deleted was
        # reported as "removed" with exit code 0.
        from headroom.mcp_registry import AntigravityRegistrar

        registrar = AntigravityRegistrar(home_dir=tmp_path)
        registrar.register_server(ServerSpec(name="headroom", command="headroom"))
        cache_dir = tmp_path / ".gemini" / "antigravity" / "mcp" / "headroom"
        cache_dir.mkdir(parents=True)

        def deny(path):
            if not path.exists():
                raise FileNotFoundError(path)
            raise PermissionError(13, "Permission denied", str(path))

        runner = CliRunner()
        with patch("headroom.mcp_registry.get_all_registrars", return_value=[registrar]):
            with monkeypatch.context() as patched:
                patched.setattr(shutil, "rmtree", deny)
                failed = runner.invoke(main, ["mcp", "uninstall", "--agent", "antigravity"])
            retried = runner.invoke(main, ["mcp", "uninstall", "--agent", "antigravity"])

        assert failed.exit_code == 1
        assert "Antigravity IDE: could not delete the MCP cache" in failed.output
        assert str(cache_dir) in failed.output
        assert "removed" not in failed.output.replace("a removed server", "")
        assert "nothing to uninstall" not in failed.output.lower()

        assert retried.exit_code == 0
        assert "Antigravity IDE: removed headroom" in retried.output
        assert not cache_dir.exists()

    @pytest.mark.skipif(
        os.name == "nt" or getattr(os, "geteuid", lambda: 0)() == 0,
        reason="needs POSIX permissions that the current user cannot bypass",
    )
    def test_uninstall_reports_a_cache_it_is_not_allowed_to_look_at(self, tmp_path):
        # A cache whose parent denies traversal is not "no cache": the lookup
        # fails with PermissionError and the directory is still there.
        from headroom.mcp_registry import AntigravityRegistrar

        registrar = AntigravityRegistrar(home_dir=tmp_path)
        registrar.register_server(ServerSpec(name="headroom", command="headroom"))
        cache_dir = tmp_path / ".gemini" / "antigravity" / "mcp" / "headroom"
        cache_dir.mkdir(parents=True)

        runner = CliRunner()
        with patch("headroom.mcp_registry.get_all_registrars", return_value=[registrar]):
            cache_dir.parent.chmod(0o000)
            try:
                denied = runner.invoke(main, ["mcp", "uninstall", "--agent", "antigravity"])
            finally:
                cache_dir.parent.chmod(0o755)
            retried = runner.invoke(main, ["mcp", "uninstall", "--agent", "antigravity"])

        assert denied.exit_code == 1
        assert "Antigravity IDE: could not delete the MCP cache for 'headroom'" in denied.output
        assert str(cache_dir) in denied.output
        assert "Permission denied" in denied.output

        assert retried.exit_code == 0
        assert not cache_dir.exists()
