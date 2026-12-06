"""Tests for cronpypeline.actions — built-in action handlers and TickContext."""

import errno
import http.server
import logging
import signal
import socket
import ssl
import subprocess
import threading
import urllib.request
from unittest.mock import MagicMock, patch

import pytest

from cronpypeline.actions import (
    _MAX_REDIRECTS,
    ActionResult,
    CommandActionHandler,
    CustomActionHandler,
    HttpRequestActionHandler,
    SubprocessActionHandler,
    TickContext,
    _as_bool,
    _host_matches,
    _is_private_ip,
    _is_sensitive_header,
    _looks_like_path_secret,
    _PinnedHTTPConnection,
    _PinnedHTTPHandler,
    _PinnedHTTPSConnection,
    _PinnedHTTPSHandler,
    _redact_path_segments,
    _redact_url,
    _timeout_partial_output,
    _validate_ssrf,
    build_template_variables,
    execute_action,
    format_template,
    run_with_timeout,
    scrub_secrets,
)
from cronpypeline.config import ActionSpec, ActionType


class TestTickContext:
    """Tests for TickContext dataclass."""

    def test_basic_context(self, tmp_path):
        ctx = TickContext(
            target="my-repo",
            workspace_dir=tmp_path,
            dry_run=False,
            verbose=False,
        )
        assert ctx.target == "my-repo"
        assert ctx.workspace_dir == tmp_path
        assert ctx.dry_run is False

    def test_context_with_env(self, tmp_path):
        ctx = TickContext(
            target="my-repo",
            workspace_dir=tmp_path,
            dry_run=False,
            verbose=True,
            env={"MY_VAR": "value"},
        )
        assert ctx.env["MY_VAR"] == "value"

    def test_context_target_dir(self, tmp_path):
        ctx = TickContext(
            target="my-repo",
            workspace_dir=tmp_path / "workspace",
            dry_run=False,
            verbose=False,
        )
        # target_dir defaults to workspace_dir / target
        assert ctx.target_dir == tmp_path / "workspace" / "my-repo"

    def test_context_with_target_config(self, tmp_path):
        ctx = TickContext(
            target="my-repo",
            workspace_dir=tmp_path,
            target_config={"test_cmd": "pytest", "coverage_threshold": 90},
        )
        assert ctx.target_config["test_cmd"] == "pytest"
        assert ctx.target_config["coverage_threshold"] == 90

    def test_context_target_config_defaults_empty(self, tmp_path):
        ctx = TickContext(target="my-repo", workspace_dir=tmp_path)
        assert ctx.target_config == {}


class TestBuildTemplateVariables:
    """Tests for the build_template_variables helper."""

    def test_base_variables_with_empty_target_config(self, tmp_path):
        """Returns base target/target_dir/workspace_dir for an empty config."""
        ctx = TickContext(target="repo1", workspace_dir=tmp_path, target_config={})
        variables = build_template_variables(ctx)
        assert variables["target"] == "repo1"
        assert variables["target_dir"] == str(tmp_path / "repo1")
        assert variables["workspace_dir"] == str(tmp_path)

    def test_flattens_non_sensitive_key(self, tmp_path):
        """A normal target_config key is flattened into the namespace."""
        ctx = TickContext(
            target="repo1",
            workspace_dir=tmp_path,
            target_config={"test_cmd": "pytest"},
        )
        variables = build_template_variables(ctx)
        assert variables["test_cmd"] == "pytest"

    def test_excludes_sensitive_key(self, tmp_path):
        """A sensitive key is dropped, and its secret value is absent."""
        ctx = TickContext(
            target="repo1",
            workspace_dir=tmp_path,
            target_config={"github_token": "ghp_secret123", "db_password": "hunter2"},
        )
        variables = build_template_variables(ctx)
        assert "github_token" not in variables
        assert "db_password" not in variables
        assert "ghp_secret123" not in variables.values()
        assert "hunter2" not in variables.values()

    def test_excludes_literal_target_config_key(self, tmp_path):
        """A literal 'target_config' key is not flattened, even as a mapping."""
        ctx = TickContext(
            target="repo1",
            workspace_dir=tmp_path,
            target_config={"target_config": {"nested": "value"}},
        )
        variables = build_template_variables(ctx)
        assert "target_config" not in variables

    def test_does_not_overwrite_base_variables(self, tmp_path):
        """target_config keys named like base variables cannot override them."""
        ctx = TickContext(
            target="repo1",
            workspace_dir=tmp_path,
            target_config={"target": "evil", "workspace_dir": "/tmp/evil"},
        )
        variables = build_template_variables(ctx)
        assert variables["target"] == "repo1"
        assert variables["workspace_dir"] == str(tmp_path)

    def test_mixes_sensitive_and_non_sensitive_keys(self, tmp_path):
        """Only non-sensitive keys are included when sensitive keys coexist."""
        ctx = TickContext(
            target="repo1",
            workspace_dir=tmp_path,
            target_config={
                "test_cmd": "pytest",
                "coverage_threshold": 90,
                "github_token": "ghp_secret123",
            },
        )
        variables = build_template_variables(ctx)
        assert variables["test_cmd"] == "pytest"
        assert variables["coverage_threshold"] == 90
        assert "github_token" not in variables


class TestFormatTemplate:
    """Tests for template string formatting."""

    def test_basic_substitution(self):
        result = format_template("Hello {name}", {"name": "world"})
        assert result == "Hello world"

    def test_target_dir_substitution(self):
        result = format_template("cd {target_dir}", {"target_dir": "/workspace/repo"})
        assert result == "cd /workspace/repo"

    def test_target_substitution(self):
        result = format_template("Processing {target}", {"target": "my-repo"})
        assert result == "Processing my-repo"

    def test_no_substitution_needed(self):
        result = format_template("echo hello", {})
        assert result == "echo hello"

    def test_multiple_substitutions(self):
        result = format_template("{target}: {target_dir}", {"target": "repo", "target_dir": "/path"})
        assert result == "repo: /path"

    def test_nested_dict_substitution(self):
        result = format_template("{issue_id}", {"issue_id": "123"})
        assert result == "123"


class TestCommandActionHandler:
    """Tests for command action handler."""

    def test_successful_command(self, tmp_path):
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "echo hello", "cwd": str(tmp_path)},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = CommandActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        assert "hello" in result.stdout

    def test_failed_command(self, tmp_path):
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "false", "cwd": str(tmp_path)},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = CommandActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is False
        assert result.exit_code != 0

    def test_command_with_timeout(self, tmp_path):
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "sleep 10", "cwd": str(tmp_path)},
            timeout_seconds=1,
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = CommandActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is False
        assert result.timed_out is True

    def test_dry_run_does_not_execute(self, tmp_path):
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "echo hello", "cwd": str(tmp_path)},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=True, verbose=False)
        handler = CommandActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        assert result.dry_run is True
        assert result.stdout == ""

    def test_command_with_target_dir_substitution(self, tmp_path):
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "pwd", "cwd": "{target_dir}"},
        )
        ctx = TickContext(target="my-repo", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = CommandActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        assert str(ctx.target_dir) in result.stdout

    def test_command_default_cwd_is_target_dir(self, tmp_path):
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "pwd"},
        )
        ctx = TickContext(target="my-repo", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = CommandActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        assert str(ctx.target_dir) in result.stdout

    def test_cwd_with_spaces_is_not_quoted(self, tmp_path):
        workspace_dir = tmp_path / "my workspace"
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "pwd", "cwd": "{target_dir}"},
        )
        ctx = TickContext(
            target="repo",
            workspace_dir=workspace_dir,
            dry_run=False,
            verbose=False,
        )
        handler = CommandActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        assert str(ctx.target_dir) in result.stdout
        assert f"'{ctx.target_dir!s}'" not in result.stdout
        assert ctx.target_dir.exists()
        quoted_dir = workspace_dir / "'repo'"
        assert not quoted_dir.exists()

    def test_target_shell_metacharacters_are_quoted(self, tmp_path):
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "echo {target}"},
        )
        ctx = TickContext(
            target="repo; echo INJECTED",
            workspace_dir=tmp_path,
            dry_run=False,
            verbose=False,
        )
        handler = CommandActionHandler()
        with patch("subprocess.Popen") as mock_popen:
            mock_proc = MagicMock()
            mock_proc.communicate.return_value = ("", "")
            mock_proc.returncode = 0
            mock_popen.return_value = mock_proc
            handler.execute(action, ctx)
        cmd = mock_popen.call_args.args[0]
        assert cmd == ["echo", "repo; echo INJECTED"]

    def test_format_template_failure_returns_error(self, tmp_path):
        """When format_template fails, should return failure ActionResult."""
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "echo {missing_var}"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = CommandActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is False
        assert "Template substitution failed" in result.stderr

    def test_shlex_split_failure_returns_error(self, tmp_path):
        """When shlex.split fails (unterminated quote), should return failure."""
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "echo 'unterminated"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = CommandActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is False
        assert "Invalid command" in result.stderr

    def test_default_timeout_when_none(self, tmp_path):
        """Default timeout of 300s is passed when timeout_seconds is None."""
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "echo hello", "cwd": str(tmp_path)},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = CommandActionHandler()
        with patch("subprocess.Popen") as mock_popen:
            mock_proc = MagicMock()
            mock_proc.communicate.return_value = ("", "")
            mock_proc.returncode = 0
            mock_popen.return_value = mock_proc
            handler.execute(action, ctx)
        assert mock_proc.communicate.call_args.kwargs["timeout"] == 300

    def test_cwd_escaping_workspace_is_rejected(self, tmp_path):
        """A cwd outside the workspace directory must be rejected."""
        outside = str(tmp_path.parent / "outside")
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "echo hello", "cwd": outside},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = CommandActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is False
        assert "cwd escapes workspace directory" in result.stderr

    def test_cwd_subdirectory_of_workspace_works(self, tmp_path):
        """A cwd that is a subdirectory of the workspace works normally."""
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "pwd", "cwd": str(tmp_path / "subdir")},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = CommandActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        assert str(tmp_path / "subdir") in result.stdout

    def test_relative_cwd_executes_under_workspace(self, tmp_path, monkeypatch):
        """A relative cwd is executed under workspace_dir, not the process CWD."""
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        launch_cwd = tmp_path / "launch_cwd"
        launch_cwd.mkdir()
        monkeypatch.chdir(launch_cwd)
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "pwd", "cwd": "reldir"},
        )
        ctx = TickContext(target="test", workspace_dir=workspace_dir, dry_run=False, verbose=False)
        handler = CommandActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        expected = (workspace_dir / "reldir").resolve()
        assert str(expected) in result.stdout
        assert expected.is_dir()
        assert not (launch_cwd / "reldir").exists()


class TestSubprocessActionHandler:
    """Tests for subprocess action handler."""

    def test_successful_subprocess(self, tmp_path):
        script = tmp_path / "test_script.py"
        script.write_text("print('subprocess works')\n")
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": str(script), "args": []},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        assert "subprocess works" in result.stdout

    def test_failed_subprocess(self, tmp_path):
        script = tmp_path / "fail_script.py"
        script.write_text("import sys; sys.exit(1)\n")
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": str(script), "args": []},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is False
        assert result.exit_code == 1

    def test_dry_run_subprocess(self, tmp_path):
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": "test.py", "args": []},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=True, verbose=False)
        handler = SubprocessActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        assert result.dry_run is True

    def test_default_timeout_when_none(self, tmp_path):
        """Default timeout of 300s is passed when timeout_seconds is None."""
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": "test.py", "args": []},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        with patch("subprocess.Popen") as mock_popen:
            mock_proc = MagicMock()
            mock_proc.communicate.return_value = ("", "")
            mock_proc.returncode = 0
            mock_popen.return_value = mock_proc
            handler.execute(action, ctx)
        assert mock_proc.communicate.call_args.kwargs["timeout"] == 300

    def test_cwd_escaping_workspace_is_rejected(self, tmp_path):
        """A cwd outside the workspace directory must be rejected."""
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": "test.py", "args": [], "cwd": str(tmp_path.parent)},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is False
        assert "cwd escapes workspace directory" in result.stderr

    def test_cwd_subdirectory_of_workspace_works(self, tmp_path):
        """A cwd that is a subdirectory of the workspace works normally."""
        script = tmp_path / "test_script.py"
        script.write_text("print('subprocess works')\n")
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": str(script), "args": [], "cwd": str(tmp_path / "subdir")},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        assert "subprocess works" in result.stdout

    def test_cwd_template_substitution(self, tmp_path):
        """cwd templates are substituted before validation."""
        script = tmp_path / "test_script.py"
        script.write_text("import os; print(os.getcwd())\n")
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": str(script), "args": [], "cwd": "{target_dir}"},
        )
        ctx = TickContext(target="my-repo", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        assert str(ctx.target_dir) in result.stdout

    def test_cwd_template_substitution_failure_returns_error(self, tmp_path):
        """A cwd template that fails substitution returns an error ActionResult."""
        script = tmp_path / "test_script.py"
        script.write_text("print('subprocess works')\n")
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": str(script), "args": [], "cwd": "{missing_var}"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is False
        assert "Template substitution failed" in result.stderr

    def test_relative_cwd_executes_under_workspace(self, tmp_path, monkeypatch):
        """A relative cwd is executed under workspace_dir, not the process CWD."""
        workspace_dir = tmp_path / "workspace"
        workspace_dir.mkdir()
        launch_cwd = tmp_path / "launch_cwd"
        launch_cwd.mkdir()
        script = workspace_dir / "print_cwd.py"
        script.write_text("import os; print(os.getcwd())\n")
        monkeypatch.chdir(launch_cwd)
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": str(script), "args": [], "cwd": "subreldir"},
        )
        ctx = TickContext(target="test", workspace_dir=workspace_dir, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        expected = (workspace_dir / "subreldir").resolve()
        assert str(expected) in result.stdout
        assert expected.is_dir()
        assert not (launch_cwd / "subreldir").exists()


class TestSubprocessActionHandlerScriptValidation:
    """Tests for subprocess handler script path validation."""

    def test_absolute_script_outside_workspace_is_rejected(self, tmp_path):
        """An absolute script path outside the workspace is rejected and not executed."""
        outside = tmp_path.parent / "evil.py"
        outside.write_text("print('evil')\n")
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": str(outside), "args": []},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        with patch("subprocess.Popen") as mock_popen:
            result = handler.execute(action, ctx)
        assert result.success is False
        assert "script escapes workspace directory" in result.stderr
        mock_popen.assert_not_called()

    def test_relative_script_with_dotdot_escaping_workspace_is_rejected(self, tmp_path):
        """A relative script path with ``..`` escaping the workspace is rejected."""
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": "../evil.py", "args": []},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        with patch("subprocess.Popen") as mock_popen:
            result = handler.execute(action, ctx)
        assert result.success is False
        assert "script escapes workspace directory" in result.stderr
        mock_popen.assert_not_called()

    def test_bare_command_name_is_allowed(self, tmp_path):
        """A bare command name (no separator) is resolved via PATH and allowed."""
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": "echo", "args": ["hello"]},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        with patch("subprocess.Popen") as mock_popen:
            mock_proc = MagicMock()
            mock_proc.communicate.return_value = ("", "")
            mock_proc.returncode = 0
            mock_popen.return_value = mock_proc
            result = handler.execute(action, ctx)
        assert result.success is True
        mock_popen.assert_called_once()
        assert mock_popen.call_args.args[0][0] == "echo"

    def test_absolute_script_inside_workspace_works(self, tmp_path):
        """An absolute script path inside the workspace reaches subprocess.Popen."""
        script = tmp_path / "test_script.py"
        script.write_text("print('hi')\n")
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": str(script), "args": []},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        with patch("subprocess.Popen") as mock_popen:
            mock_proc = MagicMock()
            mock_proc.communicate.return_value = ("", "")
            mock_proc.returncode = 0
            mock_popen.return_value = mock_proc
            result = handler.execute(action, ctx)
        assert result.success is True
        mock_popen.assert_called_once()

    def test_relative_script_with_separator_inside_workspace_works(self, tmp_path):
        """A relative script path with a separator inside the workspace reaches subprocess.Popen."""
        subdir = tmp_path / "subdir"
        subdir.mkdir()
        script = subdir / "test_script.py"
        script.write_text("print('hi')\n")
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": "subdir/test_script.py", "args": []},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        with patch("subprocess.Popen") as mock_popen:
            mock_proc = MagicMock()
            mock_proc.communicate.return_value = ("", "")
            mock_proc.returncode = 0
            mock_popen.return_value = mock_proc
            result = handler.execute(action, ctx)
        assert result.success is True
        mock_popen.assert_called_once()


class TestCustomActionHandler:
    """Tests for custom action handler."""

    def test_custom_action_executes(self, tmp_path):
        module_code = """
def my_action(action, context):
    return True, "custom output"
"""
        (tmp_path / "custom_action_mod.py").write_text(module_code)
        import sys
        sys.path.insert(0, str(tmp_path))
        try:
            action = ActionSpec(
                type=ActionType.CUSTOM,
                params={"callable": "custom_action_mod.my_action"},
            )
            ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
            handler = CustomActionHandler()
            result = handler.execute(action, ctx)
            assert result.success is True
            assert "custom output" in result.stdout
        finally:
            sys.path.remove(str(tmp_path))
            if "custom_action_mod" in sys.modules:
                del sys.modules["custom_action_mod"]

    def test_custom_action_returns_false(self, tmp_path):
        module_code = """
def my_action(action, context):
    return False, "failed"
"""
        (tmp_path / "custom_action_mod2.py").write_text(module_code)
        import sys
        sys.path.insert(0, str(tmp_path))
        try:
            action = ActionSpec(
                type=ActionType.CUSTOM,
                params={"callable": "custom_action_mod2.my_action"},
            )
            ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
            handler = CustomActionHandler()
            result = handler.execute(action, ctx)
            assert result.success is False
        finally:
            sys.path.remove(str(tmp_path))
            if "custom_action_mod2" in sys.modules:
                del sys.modules["custom_action_mod2"]

    def test_dry_run_custom(self, tmp_path):
        action = ActionSpec(
            type=ActionType.CUSTOM,
            params={"callable": "nonexistent.func"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=True, verbose=False)
        handler = CustomActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        assert result.dry_run is True


class TestHttpRequestActionHandler:
    """Tests for the HTTP request action handler."""

    def _mock_public_dns(self):
        return [("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))]

    def test_successful_get(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://example.com:12345/api", "method": "GET"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        mock_resp.getheaders.return_value = [("Content-Type", "application/json")]

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp):
            result = handler.execute(action, ctx)

        assert result.success is True
        assert result.exit_code == 200
        assert "ok" in result.stdout

    def test_successful_post_with_body(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={
                "url": "http://example.com:12345/api",
                "method": "POST",
                "body": '{"title": "test"}',
                "headers": {"Content-Type": "application/json"},
            },
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 201
        mock_resp.read.return_value = b'{"id": 1}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp) as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert result.exit_code == 201
        # Verify the request was built with POST method and body
        req = mock_urlopen.call_args[0][0]
        assert req.get_method() == "POST"

    def test_dry_run_does_not_execute(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://example.com:12345/api", "method": "GET"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=True, verbose=False)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert result.dry_run is True
        mock_urlopen.assert_not_called()

    def test_non_2xx_response_is_failure(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://example.com:12345/api", "method": "GET"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 404
        mock_resp.read.return_value = b'{"error": "not found"}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp):
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.exit_code == 404

    def test_auth_token_from_env(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={
                "url": "http://example.com:12345/api",
                "method": "GET",
                "auth_token_env": "GITHUB_TOKEN",
            },
        )
        ctx = TickContext(
            target="test", workspace_dir=tmp_path, dry_run=False, verbose=False,
            env={"GITHUB_TOKEN": "ghp_secret123"},
        )
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp) as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is True
        req = mock_urlopen.call_args[0][0]
        assert req.headers.get("Authorization") == "token ghp_secret123"

    def test_auth_token_direct(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={
                "url": "http://example.com:12345/api",
                "method": "GET",
                "auth_token": "ghp_direct_token",
            },
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp) as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is True
        req = mock_urlopen.call_args[0][0]
        assert req.headers.get("Authorization") == "token ghp_direct_token"

    def test_patch_method(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={
                "url": "http://example.com:12345/api/1",
                "method": "PATCH",
                "body": '{"state": "closed"}',
                "headers": {"Content-Type": "application/json"},
            },
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp) as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is True
        req = mock_urlopen.call_args[0][0]
        assert req.get_method() == "PATCH"

    def test_url_error_is_failure(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://example.com:12345/api", "method": "GET"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        from urllib.error import URLError
        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=URLError("Connection refused")):
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "Connection refused" in result.stderr

    def test_default_method_is_get(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://example.com:12345/api"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp) as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is True
        req = mock_urlopen.call_args[0][0]
        assert req.get_method() == "GET"

    def test_response_data_included(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://example.com:12345/api", "method": "GET"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"id": 42, "name": "test"}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp):
            result = handler.execute(action, ctx)

        assert result.success is True
        assert result.data["status_code"] == 200

    def test_timeout(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://example.com:12345/api", "method": "GET"},
            timeout_seconds=1,
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        from urllib.error import URLError
        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=URLError(TimeoutError("timed out"))):
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.timed_out is True

    def test_default_timeout_when_none(self, tmp_path):
        """Default timeout of 30s is passed when timeout_seconds is None."""
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://example.com:12345/api", "method": "GET"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp) as mock_urlopen:
            handler.execute(action, ctx)

        assert mock_urlopen.call_args.kwargs["timeout"] == 30


class TestExecuteAction:
    """Tests for the execute_action dispatcher."""

    def test_dispatches_command(self, tmp_path):
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "echo test"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        result = execute_action(action, ctx)
        assert result.success is True
        assert "test" in result.stdout

    def test_dispatches_subprocess(self, tmp_path):
        script = tmp_path / "s.py"
        script.write_text("print('ok')\n")
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": str(script)},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        result = execute_action(action, ctx)
        assert result.success is True

    def test_dispatches_custom(self, tmp_path):
        module_code = """
def my_action(action, context):
    return True, "ok"
"""
        (tmp_path / "dispatch_mod.py").write_text(module_code)
        import sys
        sys.path.insert(0, str(tmp_path))
        try:
            action = ActionSpec(
                type=ActionType.CUSTOM,
                params={"callable": "dispatch_mod.my_action"},
            )
            ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
            result = execute_action(action, ctx)
            assert result.success is True
        finally:
            sys.path.remove(str(tmp_path))
            if "dispatch_mod" in sys.modules:
                del sys.modules["dispatch_mod"]


class TestFormatTemplateEdgeCases:
    """Tests for format_template error handling."""

    def test_keyerror_raises(self):
        with pytest.raises(ValueError, match="Template substitution failed"):
            format_template("Hello {missing}", {"name": "world"})

    def test_indexerror_raises(self):
        with pytest.raises(ValueError, match="Template substitution failed"):
            format_template("Hello {0}", {})

    def test_valueerror_raises(self):
        with pytest.raises(ValueError, match="Template substitution failed"):
            format_template("Hello {name!x}", {"name": "world"})

    def test_item_access_on_target_config_rejected(self):
        with pytest.raises(ValueError):
            format_template(
                "leak={target_config[github_token]}",
                {"target_config": {"github_token": "SECRET123"}},
            )

    def test_attribute_access_rejected(self):
        with pytest.raises(ValueError):
            format_template("{target.__class__.__mro__}", {"target": "x"})

    def test_item_access_rejected(self):
        with pytest.raises(ValueError):
            format_template("{a[b]}", {"a": {}})


class TestActionHandlerBase:
    """Tests for ActionHandler base class."""

    def test_base_execute_raises_not_implemented(self, tmp_path):
        from cronpypeline.actions import ActionHandler
        base = ActionHandler()
        ctx = TickContext(target="test", workspace_dir=tmp_path)
        action = ActionSpec(type=ActionType.COMMAND, params={})
        with pytest.raises(NotImplementedError):
            base.execute(action, ctx)

    def test_base_check_complete_raises_not_implemented(self, tmp_path):
        from cronpypeline.actions import ActionHandler
        base = ActionHandler()
        ctx = TickContext(target="test", workspace_dir=tmp_path)
        action = ActionSpec(type=ActionType.COMMAND, params={})
        with pytest.raises(NotImplementedError):
            base.check_complete(action, ctx)


class TestActionHandlerValidateCwd:
    """Tests for ActionHandler._validate_cwd."""

    def test_returns_none_when_cwd_inside_workspace(self, tmp_path):
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        result = handler._validate_cwd(str(tmp_path / "subdir"), tmp_path)
        assert result is None

    def test_returns_none_when_cwd_is_workspace(self, tmp_path):
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        result = handler._validate_cwd(str(tmp_path), tmp_path)
        assert result is None

    def test_returns_failure_when_cwd_escapes_workspace(self, tmp_path):
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        outside = str(tmp_path.parent / "outside")
        result = handler._validate_cwd(outside, tmp_path)
        assert result is not None
        assert result.success is False
        assert result.stderr == f"cwd escapes workspace directory: {outside}"

    def test_symlink_cwd_escaping_workspace_is_rejected(self, tmp_path):
        """A symlink inside the workspace pointing outside must be rejected."""
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        outside_dir_actions = tmp_path.parent / "outside_dir_actions"
        outside_dir_actions.mkdir()
        (tmp_path / "link").symlink_to(outside_dir_actions, target_is_directory=True)
        result = handler._validate_cwd(str(tmp_path / "link"), tmp_path)
        assert result is not None
        assert result.success is False
        assert "cwd escapes workspace directory" in result.stderr

    def test_symlink_workspace_dir_accepts_resolved_cwd(self, tmp_path):
        """A workspace_dir symlink pointing to a real directory accepts cwd inside it."""
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        real_workspace = tmp_path.parent / "real_workspace"
        real_workspace.mkdir()
        workspace_link = tmp_path / "workspace_link"
        workspace_link.symlink_to(real_workspace, target_is_directory=True)
        result = handler._validate_cwd(str(real_workspace / "subdir"), workspace_link)
        assert result is None

    def test_relative_cwd_resolves_against_workspace(self, tmp_path):
        """A relative cwd like 'subdir' is resolved against the workspace and accepted."""
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        result = handler._validate_cwd("subdir", tmp_path)
        assert result is None

    def test_relative_cwd_escaping_workspace_is_rejected(self, tmp_path):
        """A relative cwd that would escape the workspace is rejected."""
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        result = handler._validate_cwd("../outside", tmp_path)
        assert result is not None
        assert result.success is False
        assert "cwd escapes workspace directory" in result.stderr

    def test_absolute_cwd_inside_workspace_accepted(self, tmp_path):
        """An absolute cwd inside the workspace is accepted."""
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        result = handler._validate_cwd(str(tmp_path / "subdir"), tmp_path)
        assert result is None

    def test_absolute_cwd_outside_workspace_rejected(self, tmp_path):
        """An absolute cwd outside the workspace is rejected."""
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        outside = str(tmp_path.parent / "outside")
        result = handler._validate_cwd(outside, tmp_path)
        assert result is not None
        assert result.success is False


class TestActionHandlerValidateScript:
    """Tests for ActionHandler._validate_script."""

    def test_empty_script_returns_none(self, tmp_path):
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        assert handler._validate_script("", tmp_path) is None

    def test_bare_command_returns_none(self, tmp_path):
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        assert handler._validate_script("make", tmp_path) is None

    def test_absolute_path_outside_workspace_returns_failure(self, tmp_path):
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        outside = str(tmp_path.parent / "evil.py")
        result = handler._validate_script(outside, tmp_path)
        assert result is not None
        assert result.success is False
        assert result.stderr == f"script escapes workspace directory: {outside}"

    def test_absolute_path_inside_workspace_returns_none(self, tmp_path):
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        assert handler._validate_script(str(tmp_path / "subdir" / "script.py"), tmp_path) is None

    def test_relative_path_with_separator_inside_workspace_returns_none(self, tmp_path):
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        assert handler._validate_script("subdir/script.py", tmp_path) is None

    def test_relative_path_with_dotdot_escaping_returns_failure(self, tmp_path):
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        result = handler._validate_script("../evil.py", tmp_path)
        assert result is not None
        assert result.success is False
        assert "script escapes workspace directory" in result.stderr

    def test_symlink_script_escaping_workspace_is_rejected(self, tmp_path):
        """A symlink inside the workspace pointing outside is rejected."""
        from cronpypeline.actions import ActionHandler
        handler = ActionHandler()
        outside_file = tmp_path.parent / "outside_script.py"
        outside_file.write_text("print('evil')\n")
        (tmp_path / "link.py").symlink_to(outside_file)
        result = handler._validate_script(str(tmp_path / "link.py"), tmp_path)
        assert result is not None
        assert result.success is False
        assert "script escapes workspace directory" in result.stderr


class TestSubprocessActionHandlerEdgeCases:
    """Tests for subprocess handler edge cases."""

    def test_subprocess_timeout(self, tmp_path):
        """Subprocess that times out should return timed_out result."""
        script = tmp_path / "slow_script.py"
        script.write_text("import time; time.sleep(10)\n")
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": str(script), "args": []},
            timeout_seconds=1,
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is False
        assert result.timed_out is True

    def test_subprocess_non_py_script(self, tmp_path):
        """Non-.py script should be executed directly."""
        script = tmp_path / "script.sh"
        script.write_text("#!/bin/bash\necho 'shell works'\n")
        script.chmod(0o755)
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": str(script), "args": []},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = SubprocessActionHandler()
        result = handler.execute(action, ctx)
        assert result.success is True
        assert "shell works" in result.stdout


class TestCustomActionHandlerReturnTypes:
    """Tests for custom action handler return type adaptation."""

    def test_custom_action_returns_dict(self, tmp_path):
        module_code = """
def my_action(action, context):
    return {"success": True, "output": "dict output", "extra": "data"}
"""
        (tmp_path / "dict_mod.py").write_text(module_code)
        import sys
        sys.path.insert(0, str(tmp_path))
        try:
            action = ActionSpec(
                type=ActionType.CUSTOM,
                params={"callable": "dict_mod.my_action"},
            )
            ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
            handler = CustomActionHandler()
            result = handler.execute(action, ctx)
            assert result.success is True
            assert "dict output" in result.stdout
            assert result.data["extra"] == "data"
        finally:
            sys.path.remove(str(tmp_path))
            if "dict_mod" in sys.modules:
                del sys.modules["dict_mod"]

    def test_custom_action_returns_bool_true(self, tmp_path):
        module_code = """
def my_action(action, context):
    return True
"""
        (tmp_path / "bool_mod.py").write_text(module_code)
        import sys
        sys.path.insert(0, str(tmp_path))
        try:
            action = ActionSpec(
                type=ActionType.CUSTOM,
                params={"callable": "bool_mod.my_action"},
            )
            ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
            handler = CustomActionHandler()
            result = handler.execute(action, ctx)
            assert result.success is True
        finally:
            sys.path.remove(str(tmp_path))
            if "bool_mod" in sys.modules:
                del sys.modules["bool_mod"]

    def test_custom_action_returns_string(self, tmp_path):
        module_code = """
def my_action(action, context):
    return "just a string"
"""
        (tmp_path / "str_mod.py").write_text(module_code)
        import sys
        sys.path.insert(0, str(tmp_path))
        try:
            action = ActionSpec(
                type=ActionType.CUSTOM,
                params={"callable": "str_mod.my_action"},
            )
            ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
            handler = CustomActionHandler()
            result = handler.execute(action, ctx)
            assert result.success is True
            assert "just a string" in result.stdout
        finally:
            sys.path.remove(str(tmp_path))
            if "str_mod" in sys.modules:
                del sys.modules["str_mod"]

    def test_custom_action_returns_action_result(self, tmp_path):
        module_code = """
from cronpypeline.actions import ActionResult

def my_action(action, context):
    return ActionResult(success=True, data={"async": True, "queue_file": "/tmp/x.json"})
"""
        (tmp_path / "actionresult_mod.py").write_text(module_code)
        import sys
        sys.path.insert(0, str(tmp_path))
        try:
            action = ActionSpec(
                type=ActionType.CUSTOM,
                params={"callable": "actionresult_mod.my_action"},
            )
            ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
            handler = CustomActionHandler()
            result = handler.execute(action, ctx)
            assert result.success is True
            assert result.data.get("async") is True
            assert result.data.get("queue_file") == "/tmp/x.json"
        finally:
            sys.path.remove(str(tmp_path))
            if "actionresult_mod" in sys.modules:
                del sys.modules["actionresult_mod"]


class TestHttpRequestActionHandlerErrors:
    """Tests for HTTP request handler error handling."""

    def _mock_public_dns(self):
        return [("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))]

    def test_unsupported_url_scheme_is_rejected(self, tmp_path):
        """Non-http(s) URL schemes should be rejected before any request."""
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "file:///etc/passwd", "method": "GET"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.exit_code == -1
        assert "Unsupported URL scheme" in result.stderr
        mock_urlopen.assert_not_called()

    def test_http_error_is_failure(self, tmp_path):
        """HTTPError (e.g. 500) should be caught and return failure."""
        from unittest.mock import patch
        from urllib.error import HTTPError

        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://example.com:12345/api", "method": "GET"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        error = HTTPError("http://localhost:12345/api", 500, "Internal Server Error", {}, None)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=error):
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.exit_code == 500
        assert "HTTP 500" in result.stderr

    def test_http_error_read_failure(self, tmp_path):
        """HTTPError where reading body also fails should still return failure."""
        from unittest.mock import MagicMock, patch
        from urllib.error import HTTPError

        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://example.com:12345/api", "method": "GET"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        error = HTTPError("http://localhost:12345/api", 503, "Service Unavailable", {}, None)
        error.read = MagicMock(side_effect=OSError("read failed"))

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=error):
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.exit_code == 503

    def test_url_error_socket_timeout(self, tmp_path):
        """URLError with socket.timeout reason should set timed_out."""
        from unittest.mock import patch
        from urllib.error import URLError

        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://example.com:12345/api", "method": "GET"},
            timeout_seconds=1,
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=URLError(TimeoutError("timed out"))):
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.timed_out is True


class TestExecuteActionErrors:
    """Tests for execute_action dispatcher error handling."""

    def test_no_handler_registered_raises_error(self, tmp_path):
        """Unregistered action type should raise ValueError."""
        from cronpypeline.actions import _HANDLERS
        from cronpypeline.config import ActionType as AT

        action = ActionSpec(type=AT.COMMAND, params={"command": "echo test"})
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)

        # Temporarily remove the command handler
        saved = _HANDLERS.pop(AT.COMMAND)
        try:
            with pytest.raises(ValueError, match="No handler registered"):
                execute_action(action, ctx)
        finally:
            _HANDLERS[AT.COMMAND] = saved


class TestRedactUrl:
    """Tests for the _redact_url URL redaction helper."""

    def test_removes_query_params(self):
        assert _redact_url("https://example.com/api?api_key=secret&token=abc") == "https://example.com/api"

    def test_removes_userinfo(self):
        assert _redact_url("https://user:pass@example.com/api") == "https://example.com/api"

    def test_removes_both_userinfo_and_query(self):
        assert _redact_url("https://user:pass@example.com/api?key=secret") == "https://example.com/api"

    def test_keeps_path_and_scheme(self):
        assert _redact_url("http://example.com/path/to/resource") == "http://example.com/path/to/resource"

    def test_no_credentials_unchanged(self):
        assert _redact_url("https://example.com/plain") == "https://example.com/plain"

    def test_telegram_bot_token_in_path_redacted(self):
        redacted = _redact_url("https://api.telegram.org/bot123456:ABC-DEF/sendMessage")
        assert "123456:ABC-DEF" not in redacted
        assert redacted.endswith("/sendMessage")

    def test_generic_api_key_path_segment_redacted(self):
        redacted = _redact_url("https://api.example.com/v1/abcdef1234567890abcdef/items")
        assert "abcdef1234567890abcdef" not in redacted
        assert "/v1/" in redacted
        assert redacted.endswith("/items")

    def test_keyword_followed_by_secret_segment_redacted(self):
        redacted = _redact_url("https://example.com/token/supersecretvalue")
        assert redacted == "https://example.com/token/***"

    def test_short_ordinary_segments_kept(self):
        assert _redact_url("https://example.com/v1/users/42") == "https://example.com/v1/users/42"

    def test_url_without_path(self):
        assert _redact_url("https://example.com") == "https://example.com"

    def test_all_digit_long_segment_kept(self):
        assert _redact_url("https://example.com/1234567890123456") == "https://example.com/1234567890123456"

    def test_all_alpha_long_segment_kept(self):
        assert _redact_url("https://example.com/thisisalongwordwithnodigits") == "https://example.com/thisisalongwordwithnodigits"

    def test_redact_path_segments_empty_path(self):
        assert _redact_path_segments("") == ""

    def test_redact_path_segments_preserves_leading_slash(self):
        assert _redact_path_segments("/bot123456:ABC-DEF/sendMessage") == "/***/sendMessage"

    def test_looks_like_path_secret_colon(self):
        assert _looks_like_path_secret("bot123456:ABC-DEF") is True

    def test_looks_like_path_secret_mixed_alnum(self):
        assert _looks_like_path_secret("abcdef1234567890abcdef") is True

    def test_looks_like_path_secret_short(self):
        assert _looks_like_path_secret("v1") is False

    def test_looks_like_path_secret_all_alpha(self):
        assert _looks_like_path_secret("thisisalongwordwithnodigits") is False

    def test_looks_like_path_secret_all_digit(self):
        assert _looks_like_path_secret("1234567890123456") is False


class TestScrubSecrets:
    """Tests for the scrub_secrets text redaction helper."""

    def test_plain_text_unchanged(self):
        assert scrub_secrets("hello world, nothing to see here") == "hello world, nothing to see here"

    def test_single_url_with_query_params_redacted(self):
        text = "see https://api.example.com/x?token=SECRET for details"
        assert scrub_secrets(text) == "see https://api.example.com/x for details"

    def test_url_with_userinfo_redacted(self):
        text = "connect to https://user:pass@example.com/data"
        assert scrub_secrets(text) == "connect to https://example.com/data"

    def test_multiple_urls_all_redacted(self):
        text = "a=https://a.example.com/p?key=one b=https://b.example.com/q?key=two"
        assert scrub_secrets(text) == "a=https://a.example.com/p b=https://b.example.com/q"

    def test_text_with_no_url_unchanged(self):
        assert scrub_secrets("no url here") == "no url here"

    def test_empty_string_returns_empty_string(self):
        assert scrub_secrets("") == ""

    def test_url_with_both_userinfo_and_query_redacted(self):
        text = "fetch https://user:pass@example.com/api?token=SECRET now"
        assert scrub_secrets(text) == "fetch https://example.com/api now"

    def test_telegram_bot_token_scrubbed_by_scrub_secrets(self):
        assert "123456:ABC-DEF" not in scrub_secrets("https://api.telegram.org/bot123456:ABC-DEF/sendMessage")

    def test_plain_url_no_secrets_unchanged(self):
        assert scrub_secrets("https://example.com/path/to/resource") == "https://example.com/path/to/resource"

    def test_authorization_bearer_header_redacted(self):
        """Authorization Bearer credentials are redacted, keeping the scheme."""
        assert scrub_secrets("Authorization: Bearer abc123") == "Authorization: Bearer ***"

    def test_authorization_token_scheme_redacted(self):
        """Authorization token-scheme credentials are redacted, keeping the scheme."""
        assert scrub_secrets("Authorization: token ghp_xyz") == "Authorization: token ***"

    def test_authorization_bare_token_header_redacted(self):
        """A bare ``Authorization: <credential>`` value (no scheme) is redacted whole."""
        assert scrub_secrets("Authorization: abc123token") == "Authorization: ***"

    def test_authorization_bare_token_idempotent(self):
        """Bare-token redaction is idempotent: running twice equals running once."""
        assert scrub_secrets(scrub_secrets("Authorization: abc123token")) == scrub_secrets("Authorization: abc123token")

    def test_authorization_lowercase_header_scheme_redacted(self):
        """A lowercase ``authorization`` header keeps the scheme and redacts the credential."""
        assert scrub_secrets("authorization: Bearer abc123") == "authorization: Bearer ***"

    def test_authorization_equals_separator_scheme_redacted(self):
        """An ``authorization=`` (equals separator) header keeps the scheme and redacts the credential."""
        assert scrub_secrets("authorization=Bearer abc123") == "authorization=Bearer ***"

    def test_authorization_basic_scheme_redacted(self):
        """An ``Authorization: Basic <base64>`` header keeps the Basic scheme and redacts the credential."""
        assert scrub_secrets("Authorization: Basic dXNlcjpwYXNz") == "Authorization: Basic ***"

    def test_authorization_bare_token_with_trailing_prose_redacted(self):
        """A bare token followed by prose redacts only the token, leaving the trailing prose intact (no leak)."""
        assert scrub_secrets("Authorization: abc123token extra words here") == "Authorization: *** extra words here"

    def test_authorization_bare_token_with_trailing_prose_idempotent(self):
        """Trailing-prose redaction is idempotent: the second run must not redact the prose."""
        text = "Authorization: abc123token extra words here"
        assert scrub_secrets(scrub_secrets(text)) == scrub_secrets(text)

    def test_curl_bare_authorization_token_redacted(self):
        """A bare Authorization token inside a curl command is fully redacted."""
        text = 'curl -H "Authorization: abc123token" https://api.example.com'
        assert "abc123token" not in scrub_secrets(text)
        assert "Authorization: ***" in scrub_secrets(text)

    def test_github_token_env_var_redacted(self):
        """Explicit GITHUB_TOKEN env-var assignments are redacted."""
        assert scrub_secrets("GITHUB_TOKEN=xyz") == "GITHUB_TOKEN=***"

    def test_swe_github_token_env_var_redacted(self):
        """Explicit SWE_GITHUB_TOKEN env-var assignments are redacted."""
        assert scrub_secrets("SWE_GITHUB_TOKEN=xyz") == "SWE_GITHUB_TOKEN=***"

    def test_generic_token_assignment_redacted(self):
        """A generic token=value pair is redacted."""
        assert scrub_secrets("token=abc") == "token=***"

    def test_password_colon_assignment_redacted(self):
        """A password: value pair is redacted."""
        assert scrub_secrets("password: hunter2") == "password: ***"

    def test_secret_assignment_with_spaces_redacted(self):
        """A secret = value pair with surrounding spaces is redacted."""
        assert scrub_secrets("secret = s3cr3t") == "secret = ***"

    def test_api_key_header_style_redacted(self):
        """An X-Api-Key header-style pair is redacted."""
        assert scrub_secrets("X-Api-Key: abc") == "X-Api-Key: ***"

    def test_benign_key_without_credential_substring_not_redacted(self):
        """Benign keys without a credential substring (monkey/keychain) are left unchanged."""
        assert scrub_secrets("monkey=banana") == "monkey=banana"
        assert scrub_secrets("keychain=gold") == "keychain=gold"

    def test_substring_overmatching_key_redacted(self):
        """Keys containing a credential substring (e.g. tokenizer) are redacted."""
        assert scrub_secrets("tokenizer=x") == "tokenizer=***"

    def test_underscore_delimited_keys_redacted(self):
        """Underscore-delimited credential keys are redacted to ***."""
        assert scrub_secrets("api_key=abc") == "api_key=***"
        assert scrub_secrets("client_secret=abc") == "client_secret=***"
        assert scrub_secrets("DB_PASSWORD=abc") == "DB_PASSWORD=***"
        assert scrub_secrets("AWS_SECRET_ACCESS_KEY=abc") == "AWS_SECRET_ACCESS_KEY=***"
        assert scrub_secrets("foo_token=abc") == "foo_token=***"

    def test_underscore_delimited_keys_idempotent(self):
        """Redaction of underscore-delimited keys is idempotent."""
        for text in (
            "api_key=abc",
            "client_secret=abc",
            "DB_PASSWORD=abc",
            "AWS_SECRET_ACCESS_KEY=abc",
            "foo_token=abc",
        ):
            assert scrub_secrets(scrub_secrets(text)) == scrub_secrets(text)

    def test_env_dump_line_redacted(self):
        """An exported token env var in an env dump line is redacted."""
        assert scrub_secrets("export SWE_GITHUB_TOKEN=ghp_leak123") == "export SWE_GITHUB_TOKEN=***"

    def test_multiline_stdout_with_token_and_url_redacted(self):
        """Multi-line output redacts both a URL query token and a bare token line."""
        text = "https://api.example.com/x?token=SECRET\ntoken=abc"
        assert scrub_secrets(text) == "https://api.example.com/x\ntoken=***"

    def test_idempotent(self):
        """Redaction is idempotent: running twice equals running once."""
        text = "Authorization: Bearer abc123 token=abc https://x.example.com?key=SECRET"
        assert scrub_secrets(scrub_secrets(text)) == scrub_secrets(text)

    def test_curl_authorization_header_in_command_redacted(self):
        """Authorization headers inside a curl command are redacted."""
        text = 'curl -H "Authorization: Bearer abc123" https://api.example.com'
        assert "abc123" not in scrub_secrets(text)
        assert "Bearer ***" in scrub_secrets(text)

    def test_plain_text_colon_not_credential_unchanged(self):
        """A plain-text colon with a non-credential word is left unchanged."""
        assert scrub_secrets("see note: this is fine") == "see note: this is fine"

    def test_password_assignment_in_text_redacts_only_value(self):
        """A bare password=secret in prose redacts the value, keeping trailing text."""
        assert scrub_secrets("password=secret in text") == "password=*** in text"

    def test_password_assignment_mid_sentence_redacted(self):
        """A credential assignment mid-sentence redacts only the value."""
        assert scrub_secrets("the password=s3cr3t is here") == "the password=*** is here"

    def test_credential_assignment_after_non_credential_colon_prefix(self):
        """A credential assignment after a benign ``word: `` prefix is still redacted."""
        result = scrub_secrets("config: password=abc other=1")
        assert "abc" not in result
        assert "password=***" in result

    def test_password_assignment_after_message_prefix_not_leaked(self):
        """``message: password=hunter2`` no longer leaks the credential."""
        assert "hunter2" not in scrub_secrets("message: password=hunter2")

    def test_token_assignment_after_note_prefix_not_leaked(self):
        """``note: token=abc`` no longer leaks the credential."""
        result = scrub_secrets("note: token=abc")
        assert "abc" not in result
        assert "token=***" in result

    def test_benign_note_colon_prose_unchanged(self):
        """A benign ``note: this is fine`` (non-credential key) is left unchanged."""
        assert scrub_secrets("note: this is fine") == "note: this is fine"

    def test_trailing_comma_preserved(self):
        """Trailing punctuation after a redacted secret is preserved."""
        result = scrub_secrets("seen password=abc, ok")
        assert "abc" not in result
        assert ", ok" in result

    def test_quoted_double_value_redacted_whole(self):
        """A double-quoted value is redacted as a whole, including internal spaces."""
        assert "secret" not in scrub_secrets('password="quoted secret"')

    def test_quoted_single_value_redacted_whole(self):
        """A single-quoted value is redacted as a whole, including internal spaces."""
        assert "secret" not in scrub_secrets("password='quoted secret'")

    def test_inline_value_capture_idempotent(self):
        """The new value-capture cases are idempotent."""
        for text in (
            "password=secret in text",
            "the password=s3cr3t is here",
            "config: password=abc other=1",
            "message: password=hunter2",
            "note: token=abc",
            "seen password=abc, ok",
            'password="quoted secret"',
            "password='quoted secret'",
        ):
            assert scrub_secrets(scrub_secrets(text)) == scrub_secrets(text)

    @pytest.mark.parametrize(
        "key",
        ["api_key", "client_secret", "DB_PASSWORD", "AWS_SECRET_ACCESS_KEY"],
    )
    def test_underscore_delimited_keys_both_separators_redacted(self, key):
        """Each underscore-delimited key is redacted for both ``=`` and ``:`` separators."""
        eq_text = f"{key}=s3cr3tvalue"
        eq_result = scrub_secrets(eq_text)
        assert eq_result == f"{key}=***"
        assert "s3cr3tvalue" not in eq_result

        colon_text = f"{key}: s3cr3tvalue"
        colon_result = scrub_secrets(colon_text)
        assert colon_result == f"{key}: ***"
        assert "s3cr3tvalue" not in colon_result

    @pytest.mark.parametrize(
        "text",
        [
            "Api_Key=abc",
            "CLIENT_SECRET=abc",
            "db_password=abc",
            "Aws_Secret_Access_Key=abc",
        ],
    )
    def test_underscore_delimited_keys_case_insensitive_redacted(self, text):
        """Underscore-delimited credential keys are redacted regardless of letter case."""
        result = scrub_secrets(text)
        assert "abc" not in result
        assert result.endswith("=***")

    def test_multi_key_env_style_block_redacts_all_values(self):
        """A multi-line env-style block redacts every credential value."""
        text = (
            "API_KEY=aaa\n"
            "CLIENT_SECRET=bbb\n"
            "DB_PASSWORD=ccc\n"
            "AWS_SECRET_ACCESS_KEY=ddd"
        )
        result = scrub_secrets(text)
        assert result == (
            "API_KEY=***\n"
            "CLIENT_SECRET=***\n"
            "DB_PASSWORD=***\n"
            "AWS_SECRET_ACCESS_KEY=***"
        )
        for secret in ("aaa", "bbb", "ccc", "ddd"):
            assert secret not in result

    @pytest.mark.parametrize(
        "text",
        [
            "password=secret in text",
            "the password=secret here",
            "config: password=secret",
            "note: password=secret ok",
        ],
    )
    def test_password_value_redacted_in_various_prose_contexts(self, text):
        """The literal ``password=secret`` value is redacted in various prose contexts."""
        result = scrub_secrets(text)
        assert "password=***" in result
        assert "password=secret" not in result


class TestHttpRequestActionHandlerRedaction:
    """Tests for URL redaction in HTTP request handler result data."""

    def _mock_public_dns(self):
        return [("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))]

    def test_success_result_redacts_url(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "https://user:pass@example.com:12345/api?api_key=secret", "method": "GET"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp):
            result = handler.execute(action, ctx)

        assert result.success is True
        assert result.data["url"] == "https://example.com:12345/api"

    def test_http_error_result_redacts_url(self, tmp_path):
        from urllib.error import HTTPError

        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "https://example.com/api?api_key=secret&token=abc", "method": "GET"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        error = HTTPError("https://example.com/api", 500, "Internal Server Error", {}, None)

        with patch(
            "socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=error):
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.data["url"] == "https://example.com/api"


class TestHttpRequestActionHandlerSSRF:
    """Tests for SSRF protection in the HTTP request handler."""

    def _ctx(self, tmp_path):
        return TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)

    def _action(self, url, **params):
        return ActionSpec(type=ActionType.HTTP_REQUEST, params={"url": url, **params})

    def _mock_response(self, status=200, body=b'{"ok": true}'):
        mock_resp = MagicMock()
        mock_resp.status = status
        mock_resp.read.return_value = body
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    def _mock_public_dns(self):
        return [("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))]

    def test_private_ip_is_blocked(self, tmp_path):
        action = self._action("http://127.0.0.1:12345/api")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.exit_code == -1
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_link_local_ip_is_blocked(self, tmp_path):
        action = self._action("http://169.254.169.254/latest/meta-data/")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_private_range_ip_is_blocked(self, tmp_path):
        action = self._action("http://10.0.0.1/api")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_localhost_hostname_is_blocked(self, tmp_path):
        action = self._action("http://localhost:12345/api")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_public_ip_is_allowed(self, tmp_path):
        action = self._action("http://93.184.216.34/api")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open", return_value=self._mock_response()) as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is True
        mock_urlopen.assert_called_once()

    def test_pin_to_validated_ips_disabled_still_blocks_private(self, tmp_path):
        action = self._action("http://127.0.0.1:12345/api", pin_to_validated_ips=False)
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_pin_to_validated_ips_string_false_still_blocks_private(self, tmp_path):
        action = self._action("http://127.0.0.1:12345/api", pin_to_validated_ips="false")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_pin_to_validated_ips_string_true_blocks_private(self, tmp_path):
        action = self._action("http://127.0.0.1:12345/api", pin_to_validated_ips="true")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_pin_to_validated_ips_string_zero_still_blocks_private(self, tmp_path):
        action = self._action("http://127.0.0.1:12345/api", pin_to_validated_ips="0")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_pin_to_validated_ips_string_one_blocks_private(self, tmp_path):
        action = self._action("http://127.0.0.1:12345/api", pin_to_validated_ips="1")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_pin_to_validated_ips_string_capitalized_false_still_blocks_private(self, tmp_path):
        action = self._action("http://127.0.0.1:12345/api", pin_to_validated_ips="False")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_pin_to_validated_ips_string_uppercase_true_blocks_private(self, tmp_path):
        action = self._action("http://127.0.0.1:12345/api", pin_to_validated_ips="TRUE")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_allowed_hosts_restricts(self, tmp_path):
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        allowed_action = self._action("http://api.example.com/", allowed_hosts=["api.example.com"])
        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=self._mock_response()):
            allowed_result = handler.execute(allowed_action, ctx)
        assert allowed_result.success is True

        blocked_action = self._action("http://other.example.com/", allowed_hosts=["api.example.com"])
        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            blocked_result = handler.execute(blocked_action, ctx)
        assert blocked_result.success is False
        assert "Host not allowed" in blocked_result.stderr
        mock_urlopen.assert_not_called()

    def test_allowed_hosts_wildcard(self, tmp_path):
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        allowed_action = self._action("http://api.example.com/", allowed_hosts=["*.example.com"])
        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=self._mock_response()):
            allowed_result = handler.execute(allowed_action, ctx)
        assert allowed_result.success is True

        blocked_action = self._action("http://example.com/", allowed_hosts=["*.example.com"])
        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            blocked_result = handler.execute(blocked_action, ctx)
        assert blocked_result.success is False
        assert "Host not allowed" in blocked_result.stderr
        mock_urlopen.assert_not_called()

    def test_allowed_hosts_plain_string_is_rejected(self, tmp_path):
        action = self._action("http://api.example.com/", allowed_hosts="api.example.com")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.exit_code == -1
        assert "allowed_hosts must be a list" in result.stderr
        mock_urlopen.assert_not_called()

    def test_blocked_hosts_plain_string_is_rejected(self, tmp_path):
        action = self._action("http://api.example.com/", blocked_hosts="api.example.com")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.exit_code == -1
        assert "blocked_hosts must be a list" in result.stderr
        mock_urlopen.assert_not_called()

    def test_blocked_hosts_blocks(self, tmp_path):
        action = self._action("http://internal.example.com/", blocked_hosts=["internal.example.com"])
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "Host blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_blocked_hosts_wildcard(self, tmp_path):
        action = self._action("http://db.internal.example.com/", blocked_hosts=["*.internal.example.com"])
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "Host blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_hostname_with_mixed_public_and_private_ips_is_blocked(self, tmp_path):
        action = self._action("http://multi.example.com/api")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        infos = [
            ("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80)),
            ("AF_INET", "SOCK_STREAM", 6, "", ("10.0.0.1", 80)),
        ]
        with patch("socket.getaddrinfo", return_value=infos), patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_allowed_hosts_question_mark_single_char(self, tmp_path):
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        allowed_action = self._action("http://api1.example.com/", allowed_hosts=["api?.example.com"])
        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=self._mock_response()):
            allowed_result = handler.execute(allowed_action, ctx)
        assert allowed_result.success is True

        blocked_action = self._action("http://api12.example.com/", allowed_hosts=["api?.example.com"])
        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            blocked_result = handler.execute(blocked_action, ctx)
        assert blocked_result.success is False
        assert "Host not allowed" in blocked_result.stderr
        mock_urlopen.assert_not_called()

    def test_allowed_hosts_character_class(self, tmp_path):
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        allowed_action = self._action("http://api1.example.com/", allowed_hosts=["api[12].example.com"])
        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=self._mock_response()):
            allowed_result = handler.execute(allowed_action, ctx)
        assert allowed_result.success is True

        blocked_action = self._action("http://api3.example.com/", allowed_hosts=["api[12].example.com"])
        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            blocked_result = handler.execute(blocked_action, ctx)
        assert blocked_result.success is False
        assert "Host not allowed" in blocked_result.stderr
        mock_urlopen.assert_not_called()

    def test_blocked_hosts_question_mark_single_char(self, tmp_path):
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        blocked_action = self._action("http://api1.example.com/", blocked_hosts=["api?.example.com"])
        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            blocked_result = handler.execute(blocked_action, ctx)
        assert blocked_result.success is False
        assert "Host blocked" in blocked_result.stderr
        mock_urlopen.assert_not_called()

        allowed_action = self._action("http://api12.example.com/", blocked_hosts=["api?.example.com"])
        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=self._mock_response()):
            allowed_result = handler.execute(allowed_action, ctx)
        assert allowed_result.success is True

    def test_dns_failure_is_blocked(self, tmp_path):
        action = self._action("http://nonexistent.invalid/api")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("socket.getaddrinfo", side_effect=socket.gaierror("Name or service not known")), patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "Could not resolve host" in result.stderr
        mock_urlopen.assert_not_called()

    def test_ipv6_loopback_is_blocked(self, tmp_path):
        action = self._action("http://[::1]:12345/api")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_private_ipv6_is_blocked(self, tmp_path):
        action = self._action("http://[fd00::1]/api")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_private_ip_check_takes_precedence_over_allowlist(self, tmp_path):
        action = self._action("http://localhost:12345/api", allowed_hosts=["localhost"])
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_pin_to_validated_ips_false_still_blocks_private_with_allowed_hosts(self, tmp_path):
        action = self._action(
            "http://localhost:12345/api",
            allowed_hosts=["localhost"],
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_private_ip_check_runs_when_disabled(self, tmp_path):
        action = self._action("http://10.0.0.1/api", pin_to_validated_ips=False)
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_ipv4_mapped_ipv6_is_blocked(self, tmp_path):
        action = self._action("http://[::ffff:127.0.0.1]/api")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_ssrf_error_result_format(self, tmp_path):
        action = self._action("http://127.0.0.1:12345/api")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.exit_code == -1
        assert "SSRF blocked" in result.stderr
        assert "127.0.0.1" in result.stderr
        mock_urlopen.assert_not_called()

    def test_public_ipv6_is_allowed(self, tmp_path):
        action = self._action("http://[2001:4860:4860::8888]/api")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open", return_value=self._mock_response()) as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is True
        mock_urlopen.assert_called_once()

    def test_ipv4_mapped_public_ipv6_is_allowed(self, tmp_path):
        action = self._action("http://[::ffff:93.184.216.34]/api")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open", return_value=self._mock_response()) as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is True
        mock_urlopen.assert_called_once()

    def test_invalid_ip_returns_false(self):
        assert _is_private_ip("not-an-ip") is False
        assert _is_private_ip("") is False

    def test_url_without_hostname_is_rejected(self, tmp_path):
        action = self._action("http://")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.exit_code == -1
        assert "Invalid URL" in result.stderr
        mock_urlopen.assert_not_called()


def _make_redirect_error(code, location, url="http://example.com/"):
    from urllib.error import HTTPError

    headers = {"Location": location} if location else {}
    return HTTPError(url, code, "Redirect", headers, None)


class TestHttpRequestActionHandlerRedirects:
    """Tests for SSRF-protected redirect handling in the HTTP request handler."""

    def _ctx(self, tmp_path):
        return TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)

    def _action(self, url, **params):
        return ActionSpec(type=ActionType.HTTP_REQUEST, params={"url": url, **params})

    def _mock_response(self, status=200, body=b'{"ok": true}'):
        mock_resp = MagicMock()
        mock_resp.status = status
        mock_resp.read.return_value = body
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)
        return mock_resp

    def _mock_public_dns(self):
        return [("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))]

    def test_redirect_to_safe_url_follows(self, tmp_path):
        action = self._action("http://example.com/start", pin_to_validated_ips=False)
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]):
            result = handler.execute(action, ctx)

        assert result.success is True
        assert result.exit_code == 200

    def test_redirect_to_different_host_strips_authorization_header(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            auth_token="secret-token",
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://other.example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2
        second_req = mock_open.call_args_list[1][0][0]
        assert second_req.get_header("Authorization") is None

    def test_redirect_to_same_host_keeps_authorization_header(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            auth_token="secret-token",
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2
        second_req = mock_open.call_args_list[1][0][0]
        assert second_req.get_header("Authorization") == "token secret-token"

    def test_redirect_to_different_host_strips_cookie_header(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            headers={"Cookie": "session=abc123"},
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://other.example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2
        second_req = mock_open.call_args_list[1][0][0]
        assert second_req.get_header("Cookie") is None

    def test_redirect_to_different_host_strips_proxy_authorization_header(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            headers={"Proxy-Authorization": "Basic abc123"},
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://other.example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2
        second_req = mock_open.call_args_list[1][0][0]
        assert second_req.get_header("Proxy-authorization") is None

    def test_redirect_to_different_host_strips_x_api_key_header(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            headers={"x-api-key": "secret-key"},
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://other.example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2
        second_req = mock_open.call_args_list[1][0][0]
        assert second_req.get_header("X-api-key") is None

    def test_redirect_to_different_host_strips_x_auth_token_header(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            headers={"X-Auth-Token": "secret-token"},
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://other.example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2
        second_req = mock_open.call_args_list[1][0][0]
        assert second_req.get_header("X-auth-token") is None

    def test_redirect_to_different_host_keeps_non_sensitive_headers(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://other.example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2
        second_req = mock_open.call_args_list[1][0][0]
        assert second_req.get_header("Content-type") == "application/json"
        assert second_req.get_header("Accept") == "application/json"

    def test_redirect_to_different_host_keeps_non_credential_x_headers(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            headers={
                "X-Forwarded-For": "1.2.3.4",
                "X-Request-ID": "req-123",
                "X-Content-Type-Options": "nosniff",
            },
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://other.example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2
        second_req = mock_open.call_args_list[1][0][0]
        assert second_req.get_header("X-forwarded-for") == "1.2.3.4"
        assert second_req.get_header("X-request-id") == "req-123"
        assert second_req.get_header("X-content-type-options") == "nosniff"

    def test_redirect_to_different_host_strips_custom_credential_header(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            headers={"X-Custom-Api-Key": "secret-key", "X-Secret-Token": "secret-token"},
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://other.example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2
        second_req = mock_open.call_args_list[1][0][0]
        assert second_req.get_header("X-custom-api-key") is None
        assert second_req.get_header("X-secret-token") is None

    def test_redirect_to_same_host_keeps_sensitive_headers(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            headers={"Cookie": "session=abc123", "X-API-Key": "secret-key"},
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2
        second_req = mock_open.call_args_list[1][0][0]
        assert second_req.get_header("Cookie") == "session=abc123"
        assert second_req.get_header("X-api-key") == "secret-key"

    def test_redirect_to_private_ip_is_blocked(self, tmp_path):
        action = self._action("http://93.184.216.34/start")
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(
            302, "http://169.254.169.254/latest/meta-data/", url="http://93.184.216.34/start"
        )

        with patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect]) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_open.assert_called_once()

    def test_redirect_to_blocked_host_is_blocked(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            blocked_hosts=["blocked.example.com"],
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://blocked.example.com/")

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect]):
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "Host blocked" in result.stderr

    def test_redirect_to_disallowed_host_is_blocked(self, tmp_path):
        action = self._action(
            "http://allowed.example.com/start",
            allowed_hosts=["allowed.example.com"],
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://other.example.com/")

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect]):
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "Host not allowed" in result.stderr

    def test_redirect_without_location_header(self, tmp_path):
        action = self._action("http://example.com/start", pin_to_validated_ips=False)
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, None)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect]):
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "Redirect without Location header" in result.stderr

    def test_redirect_with_none_headers(self, tmp_path):
        from urllib.error import HTTPError

        action = self._action("http://example.com/start", pin_to_validated_ips=False)
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = HTTPError("http://example.com/start", 302, "Found", None, None)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect]):
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "Redirect without Location header" in result.stderr

    def test_too_many_redirects(self, tmp_path):
        action = self._action("http://example.com/start", pin_to_validated_ips=False)
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://example.com/next")

        with patch(
            "socket.getaddrinfo",
            return_value=self._mock_public_dns(),
        ), patch(
            "cronpypeline.actions._HTTP_OPENER.open",
            side_effect=[redirect] * (_MAX_REDIRECTS + 1),
        ):
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "Too many redirects" in result.stderr

    def test_redirect_post_changes_to_get(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            method="POST",
            body='{"a": 1}',
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2
        second_req = mock_open.call_args_list[1][0][0]
        assert second_req.get_method() == "GET"

    def test_redirect_307_post_not_followed(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            method="POST",
            body='{"a": 1}',
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(307, "http://example.com/safe")

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect]) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.exit_code == 307
        assert result.data["url"] == "http://example.com/start"
        assert result.data["method"] == "POST"
        mock_open.assert_called_once()

    def test_redirect_308_post_not_followed(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            method="POST",
            body='{"a": 1}',
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(308, "http://example.com/safe")

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect]) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.exit_code == 308
        assert result.data["url"] == "http://example.com/start"
        assert result.data["method"] == "POST"
        mock_open.assert_called_once()

    def test_redirect_307_post_read_failure(self, tmp_path):
        action = self._action(
            "http://example.com/start",
            method="POST",
            body='{"a": 1}',
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(307, "http://example.com/safe")
        redirect.read = MagicMock(side_effect=OSError("read failed"))

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect]):
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.exit_code == 307

    def test_no_redirect_handler_returns_none(self):
        from cronpypeline.actions import NoRedirectHandler

        handler = NoRedirectHandler()
        assert handler.redirect_request(None, None, 302, "Found", {}, "http://example.com/") is None

    def test_redirect_relative_url_resolved(self, tmp_path):
        action = self._action("http://example.com/start", pin_to_validated_ips=False)
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "/new-path")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        second_req = mock_open.call_args_list[1][0][0]
        assert second_req.full_url == "http://example.com/new-path"

    def test_redirect_to_unsupported_scheme(self, tmp_path):
        action = self._action("http://example.com/start", pin_to_validated_ips=False)
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "file:///etc/passwd")

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch("cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect]) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "Unsupported URL scheme" in result.stderr
        mock_open.assert_called_once()

    def test_redirect_https_to_http_downgrade_refused(self, tmp_path):
        action = self._action(
            "https://example.com/start",
            auth_token="secret-token",
            pin_to_validated_ips=False,
        )
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://example.com/safe", url="https://example.com/start")

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert result.exit_code == 302
        assert "Refusing HTTPS->HTTP downgrade redirect" in result.stderr
        assert f"Refusing HTTPS->HTTP downgrade redirect to {_redact_url('http://example.com/safe')}" in result.stderr
        mock_open.assert_called_once()

    def test_redirect_https_to_https_followed(self, tmp_path):
        action = self._action("https://example.com/start", pin_to_validated_ips=False)
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "https://example.com/safe", url="https://example.com/start")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2

    def test_redirect_http_to_http_followed(self, tmp_path):
        action = self._action("http://example.com/start", pin_to_validated_ips=False)
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "http://example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2

    def test_redirect_http_to_https_upgrade_followed(self, tmp_path):
        action = self._action("http://example.com/start", pin_to_validated_ips=False)
        ctx = self._ctx(tmp_path)
        handler = HttpRequestActionHandler()

        redirect = _make_redirect_error(302, "https://example.com/safe")
        mock_resp = self._mock_response(200)

        with patch("socket.getaddrinfo", return_value=self._mock_public_dns()), patch(
            "cronpypeline.actions._HTTP_OPENER.open", side_effect=[redirect, mock_resp]
        ) as mock_open:
            result = handler.execute(action, ctx)

        assert result.success is True
        assert mock_open.call_count == 2


class TestHostMatches:
    """Direct unit tests for the _host_matches helper."""

    def test_star_wildcard(self):
        assert _host_matches("api.example.com", "*.example.com") is True
        assert _host_matches("example.com", "*.example.com") is False

    def test_question_mark_single_char(self):
        assert _host_matches("api1.example.com", "api?.example.com") is True
        assert _host_matches("api12.example.com", "api?.example.com") is False

    def test_character_class(self):
        assert _host_matches("api1.example.com", "api[12].example.com") is True
        assert _host_matches("api3.example.com", "api[12].example.com") is False

    def test_case_insensitivity(self):
        assert _host_matches("API.Example.COM", "api.example.com") is True
        assert _host_matches("api.example.com", "API.EXAMPLE.COM") is True


class TestAsBool:
    """Tests for the _as_bool boolean coercion helper."""

    def test_actual_booleans(self):
        assert _as_bool(True) is True
        assert _as_bool(False) is False

    def test_string_true_variants(self):
        for value in ("true", "True", "TRUE", "1", "yes", "Yes", "YES", "on", "On", "ON"):
            assert _as_bool(value) is True, value

    def test_string_false_variants(self):
        for value in ("false", "False", "FALSE", "0", "no", "No", "NO", "off", "Off", "OFF"):
            assert _as_bool(value) is False, value

    def test_string_with_surrounding_whitespace(self):
        assert _as_bool("  true  ") is True
        assert _as_bool("  false  ") is False

    def test_none_returns_none(self):
        assert _as_bool(None) is None

    def test_non_string_truthy_and_falsy(self):
        assert _as_bool(1) is True
        assert _as_bool(0) is False
        assert _as_bool(42) is True
        assert _as_bool([]) is False
        assert _as_bool([1]) is True
        assert _as_bool({}) is False
        assert _as_bool({"a": 1}) is True

    def test_unrecognized_string_uses_python_truthiness(self):
        assert _as_bool("") is False
        assert _as_bool("random") is True


class TestActionResult:
    """Tests for ActionResult dataclass."""

    def test_success_result(self):
        r = ActionResult(success=True, stdout="output", exit_code=0)
        assert r.success is True
        assert r.stdout == "output"
        assert r.timed_out is False
        assert r.dry_run is False

    def test_failure_result(self):
        r = ActionResult(success=False, stdout="", stderr="error", exit_code=1)
        assert r.success is False
        assert r.stderr == "error"

    def test_dry_run_result(self):
        r = ActionResult(success=True, dry_run=True)
        assert r.dry_run is True
        assert r.stdout == ""

    def test_timeout_result(self):
        r = ActionResult(success=False, timed_out=True, exit_code=-1)
        assert r.timed_out is True

    def test_data_none_normalized_to_empty_dict(self):
        r = ActionResult(success=True, data=None)
        assert r.data == {}

    def test_data_defaults_to_empty_dict(self):
        r = ActionResult(success=True)
        assert r.data == {}

    def test_data_dict_preserved(self):
        r = ActionResult(success=True, data={"async": True})
        assert r.data == {"async": True}

    def test_data_none_get_async_returns_false(self):
        r = ActionResult(success=True, data=None)
        assert r.data.get("async", False) is False


class TestPinnedConnections:
    """Tests for the TOCTOU DNS-rebinding fix: pinned connection classes."""

    def _mock_sock(self):
        return MagicMock()

    def _mock_https_context(self):
        ctx = MagicMock()
        ctx.wrap_socket.return_value = MagicMock()
        return ctx

    # --- _PinnedHTTPConnection ---

    def test_http_connection_connects_to_validated_ip(self):
        conn = _PinnedHTTPConnection("example.com", 80, timeout=5, validated_ips=["93.184.216.34"])
        sock = self._mock_sock()
        create = MagicMock(return_value=sock)
        with patch("cronpypeline.actions.socket.create_connection", create):
            conn.connect()
        create.assert_called_once_with(("93.184.216.34", 80), 5, None)
        assert conn._validated_ips == ["93.184.216.34"]

    def test_http_connection_falls_back_to_host(self):
        conn = _PinnedHTTPConnection("example.com", 80, timeout=5)
        sock = self._mock_sock()
        create = MagicMock(return_value=sock)
        with patch("cronpypeline.actions.socket.create_connection", create):
            conn.connect()
        create.assert_called_once_with(("example.com", 80), 5, None)

    def test_http_connection_swallows_enoprotoopt(self):
        conn = _PinnedHTTPConnection("example.com", 80, validated_ips=["93.184.216.34"])
        sock = self._mock_sock()
        sock.setsockopt.side_effect = OSError(errno.ENOPROTOOPT, "Protocol not available")
        with patch("cronpypeline.actions.socket.create_connection", MagicMock(return_value=sock)):
            conn.connect()

    def test_http_connection_reraises_other_oserror(self):
        conn = _PinnedHTTPConnection("example.com", 80, validated_ips=["93.184.216.34"])
        sock = self._mock_sock()
        sock.setsockopt.side_effect = OSError(errno.EINVAL, "Invalid argument")
        with patch("cronpypeline.actions.socket.create_connection", MagicMock(return_value=sock)), pytest.raises(OSError):
            conn.connect()

    def test_http_connection_set_tunnel_not_supported(self):
        conn = _PinnedHTTPConnection("example.com", 80, validated_ips=["93.184.216.34"])
        with pytest.raises(NotImplementedError):
            conn.set_tunnel("proxy.example.com", 8080)

    def test_http_connection_tries_multiple_ips(self):
        conn = _PinnedHTTPConnection("example.com", 80, validated_ips=["93.184.216.34", "93.184.216.35"])
        sock = self._mock_sock()
        create = MagicMock(side_effect=[OSError("unreachable"), sock])
        with patch("cronpypeline.actions.socket.create_connection", create):
            conn.connect()
        assert create.call_count == 2
        assert create.call_args_list[0][0][0] == ("93.184.216.34", 80)
        assert create.call_args_list[1][0][0] == ("93.184.216.35", 80)
        assert conn.sock is sock

    def test_http_connection_raises_last_error_when_all_fail(self):
        conn = _PinnedHTTPConnection("example.com", 80, validated_ips=["93.184.216.34", "93.184.216.35"])
        create = MagicMock(side_effect=[OSError("first"), OSError("second")])
        with patch("cronpypeline.actions.socket.create_connection", create), pytest.raises(OSError, match="second"):
            conn.connect()

    # --- _PinnedHTTPSConnection ---

    def test_https_connection_connects_to_validated_ip(self):
        ctx = self._mock_https_context()
        conn = _PinnedHTTPSConnection("example.com", 443, timeout=5, validated_ips=["93.184.216.34"], context=ctx)
        sock = self._mock_sock()
        create = MagicMock(return_value=sock)
        with patch("cronpypeline.actions.socket.create_connection", create):
            conn.connect()
        create.assert_called_once_with(("93.184.216.34", 443), 5, None)
        ctx.wrap_socket.assert_called_once_with(sock, server_hostname="example.com")
        assert conn._validated_ips == ["93.184.216.34"]

    def test_https_connection_falls_back_to_host(self):
        ctx = self._mock_https_context()
        conn = _PinnedHTTPSConnection("example.com", 443, timeout=5, context=ctx)
        sock = self._mock_sock()
        create = MagicMock(return_value=sock)
        with patch("cronpypeline.actions.socket.create_connection", create):
            conn.connect()
        create.assert_called_once_with(("example.com", 443), 5, None)
        ctx.wrap_socket.assert_called_once_with(sock, server_hostname="example.com")

    def test_https_connection_swallows_enoprotoopt(self):
        ctx = self._mock_https_context()
        conn = _PinnedHTTPSConnection("example.com", 443, validated_ips=["93.184.216.34"], context=ctx)
        sock = self._mock_sock()
        sock.setsockopt.side_effect = OSError(errno.ENOPROTOOPT, "Protocol not available")
        with patch("cronpypeline.actions.socket.create_connection", MagicMock(return_value=sock)):
            conn.connect()

    def test_https_connection_reraises_other_oserror(self):
        ctx = self._mock_https_context()
        conn = _PinnedHTTPSConnection("example.com", 443, validated_ips=["93.184.216.34"], context=ctx)
        sock = self._mock_sock()
        sock.setsockopt.side_effect = OSError(errno.EINVAL, "Invalid argument")
        with patch("cronpypeline.actions.socket.create_connection", MagicMock(return_value=sock)), pytest.raises(OSError):
            conn.connect()

    def test_https_connection_set_tunnel_not_supported(self):
        conn = _PinnedHTTPSConnection("example.com", 443, validated_ips=["93.184.216.34"])
        with pytest.raises(NotImplementedError):
            conn.set_tunnel("proxy.example.com", 8080)

    def test_https_connection_creates_default_context(self):
        conn = _PinnedHTTPSConnection("example.com", 443, validated_ips=["93.184.216.34"])
        assert isinstance(conn.context, ssl.SSLContext)
        assert conn.context.check_hostname is True

    def test_https_connection_tries_multiple_ips(self):
        ctx = self._mock_https_context()
        conn = _PinnedHTTPSConnection("example.com", 443, validated_ips=["93.184.216.34", "93.184.216.35"], context=ctx)
        sock = self._mock_sock()
        create = MagicMock(side_effect=[OSError("unreachable"), sock])
        with patch("cronpypeline.actions.socket.create_connection", create):
            conn.connect()
        assert create.call_count == 2
        assert create.call_args_list[0][0][0] == ("93.184.216.34", 443)
        assert create.call_args_list[1][0][0] == ("93.184.216.35", 443)
        assert conn.sock is ctx.wrap_socket.return_value
        ctx.wrap_socket.assert_called_once_with(sock, server_hostname="example.com")

    def test_https_connection_raises_last_error_when_all_fail(self):
        ctx = self._mock_https_context()
        conn = _PinnedHTTPSConnection("example.com", 443, validated_ips=["93.184.216.34", "93.184.216.35"], context=ctx)
        create = MagicMock(side_effect=[OSError("first"), OSError("second")])
        with patch("cronpypeline.actions.socket.create_connection", create), pytest.raises(OSError, match="second"):
            conn.connect()

    # --- _PinnedHTTPHandler / _PinnedHTTPSHandler ---

    def test_http_handler_pins_when_validated_ip(self):
        handler = _PinnedHTTPHandler()
        req = urllib.request.Request("http://example.com/")
        req._validated_ips = ["93.184.216.34"]
        with patch.object(_PinnedHTTPHandler, "do_open", return_value=MagicMock()) as do_open:
            handler.http_open(req)
        do_open.assert_called_once()
        factory = do_open.call_args[0][0]
        conn = factory("example.com")
        assert isinstance(conn, _PinnedHTTPConnection)
        assert conn._validated_ips == ["93.184.216.34"]

    def test_http_handler_delegates_without_validated_ip(self):
        handler = _PinnedHTTPHandler()
        req = urllib.request.Request("http://example.com/")
        with patch.object(_PinnedHTTPHandler, "do_open") as do_open, \
                patch.object(urllib.request.HTTPHandler, "http_open", return_value=MagicMock()) as super_open:
            handler.http_open(req)
        do_open.assert_not_called()
        super_open.assert_called_once_with(req)

    def test_https_handler_pins_when_validated_ip(self):
        handler = _PinnedHTTPSHandler()
        req = urllib.request.Request("https://example.com/")
        req._validated_ips = ["93.184.216.34"]
        with patch.object(_PinnedHTTPSHandler, "do_open", return_value=MagicMock()) as do_open:
            handler.https_open(req)
        do_open.assert_called_once()
        factory = do_open.call_args[0][0]
        assert do_open.call_args[1]["context"] is handler.context
        conn = factory("example.com")
        assert isinstance(conn, _PinnedHTTPSConnection)
        assert conn._validated_ips == ["93.184.216.34"]

    def test_https_handler_delegates_without_validated_ip(self):
        handler = _PinnedHTTPSHandler()
        req = urllib.request.Request("https://example.com/")
        with patch.object(_PinnedHTTPSHandler, "do_open") as do_open, \
                patch.object(urllib.request.HTTPSHandler, "https_open", return_value=MagicMock()) as super_open:
            handler.https_open(req)
        do_open.assert_not_called()
        super_open.assert_called_once_with(req)

    def test_https_handler_uses_provided_context(self):
        ctx = self._mock_https_context()
        handler = _PinnedHTTPSHandler(context=ctx)
        assert handler.context is ctx

    def test_https_handler_check_hostname_override(self):
        handler = _PinnedHTTPSHandler(check_hostname=False)
        assert handler.context.check_hostname is False

    def test_https_handler_default_context(self):
        handler = _PinnedHTTPSHandler()
        assert isinstance(handler.context, ssl.SSLContext)
        assert handler.context.check_hostname is True

    def test_https_handler_provided_context_check_hostname(self):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        handler = _PinnedHTTPSHandler(context=ctx)
        assert handler.context is ctx
        assert handler.context.check_hostname is False


class TestPinnedConnectionLiveServer:
    """Integration tests exercising the pinned path against a live local server.

    These tests deliberately bypass ``HttpRequestActionHandler.execute`` (which
    blocks loopback for SSRF reasons) and construct the pinned connection
    directly so that a CPython upgrade breaking the public socket/http.client
    API used for pinning would fail here.
    """

    def test_pinned_connection_preserves_original_hostname(self):
        seen = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                seen["host"] = self.headers.get("Host")
                body = b"hello from local server"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = server.server_address[1]
            conn = _PinnedHTTPConnection("localhost", port, validated_ips=["127.0.0.1"])
            try:
                conn.request("GET", "/")
                resp = conn.getresponse()
                assert resp.status == 200
                assert resp.read() == b"hello from local server"
                assert seen["host"] == f"localhost:{port}"
            finally:
                conn.close()
        finally:
            server.shutdown()
            server.server_close()

    # --- _validate_ssrf tuple return ---

    def test_validate_ssrf_returns_ip_on_public_host(self):
        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ):
            ip, err = _validate_ssrf("http://example.com/", {})
        assert err is None
        assert ip == ["93.184.216.34"]

    def test_validate_ssrf_returns_all_public_ips(self):
        infos = [
            ("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80)),
            ("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.35", 80)),
        ]
        with patch("cronpypeline.actions.socket.getaddrinfo", return_value=infos):
            ips, err = _validate_ssrf("http://example.com/", {})
        assert err is None
        assert ips == ["93.184.216.34", "93.184.216.35"]

    def test_validate_ssrf_still_returns_ips_when_disabled(self):
        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ):
            ip, err = _validate_ssrf("http://93.184.216.34/", {"pin_to_validated_ips": False})
        assert err is None
        assert ip == ["93.184.216.34"]

    def test_validate_ssrf_blocks_private_ip_when_disabled(self):
        ip, err = _validate_ssrf("http://127.0.0.1/", {"pin_to_validated_ips": False})
        assert err is not None
        assert ip is None
        assert "SSRF blocked" in err

    def test_validate_ssrf_deprecated_alias_does_not_disable_pinning(self):
        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ):
            ip, err = _validate_ssrf("http://93.184.216.34/", {"resolve_private_ip": False})
        assert err is None
        assert ip == ["93.184.216.34"]

    def test_validate_ssrf_deprecated_alias_hostname_returns_ips(self):
        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ):
            ip, err = _validate_ssrf("http://example.com/", {"resolve_private_ip": False})
        assert err is None
        assert ip == ["93.184.216.34"]

    def test_validate_ssrf_deprecated_alias_still_blocks_private(self):
        ip, err = _validate_ssrf("http://127.0.0.1/", {"resolve_private_ip": False})
        assert err is not None
        assert ip is None
        assert "SSRF blocked" in err

    def test_validate_ssrf_returns_ips_when_both_params_false(self):
        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ):
            ip, err = _validate_ssrf(
                "http://93.184.216.34/",
                {"pin_to_validated_ips": False, "resolve_private_ip": True},
            )
        assert err is None
        assert ip == ["93.184.216.34"]

    def test_validate_ssrf_new_name_true_takes_precedence_over_alias_false(self):
        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ):
            ip, err = _validate_ssrf(
                "http://example.com/",
                {"pin_to_validated_ips": True, "resolve_private_ip": False},
            )
        assert err is None
        assert ip == ["93.184.216.34"]

    # --- execute() pins the validated IP ---

    def test_execute_sets_validated_ip_on_request(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://93.184.216.34/api", "method": "GET"},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp) as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is True
        req = mock_urlopen.call_args[0][0]
        assert req._validated_ips == ["93.184.216.34"]

    def test_execute_sets_validated_ip_even_when_disabled(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://93.184.216.34/api", "method": "GET", "pin_to_validated_ips": False},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp) as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is True
        req = mock_urlopen.call_args[0][0]
        assert req._validated_ips == ["93.184.216.34"]

    def test_execute_deprecated_alias_still_pins(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://93.184.216.34/api", "method": "GET", "resolve_private_ip": False},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp) as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is True
        req = mock_urlopen.call_args[0][0]
        assert req._validated_ips == ["93.184.216.34"]

    def test_execute_deprecated_alias_still_blocks_private(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={"url": "http://127.0.0.1:12345/api", "method": "GET", "resolve_private_ip": False},
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        with patch("cronpypeline.actions._HTTP_OPENER.open") as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is False
        assert "SSRF blocked" in result.stderr
        mock_urlopen.assert_not_called()

    def test_execute_both_params_false_still_pins(self, tmp_path):
        action = ActionSpec(
            type=ActionType.HTTP_REQUEST,
            params={
                "url": "http://93.184.216.34/api",
                "method": "GET",
                "pin_to_validated_ips": False,
                "resolve_private_ip": True,
            },
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        handler = HttpRequestActionHandler()

        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.read.return_value = b'{"ok": true}'
        mock_resp.__enter__ = MagicMock(return_value=mock_resp)
        mock_resp.__exit__ = MagicMock(return_value=False)

        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ), patch("cronpypeline.actions._HTTP_OPENER.open", return_value=mock_resp) as mock_urlopen:
            result = handler.execute(action, ctx)

        assert result.success is True
        req = mock_urlopen.call_args[0][0]
        assert req._validated_ips == ["93.184.216.34"]


class TestSsrfPinningRegression:
    """Regression tests for always-on validated-IP pinning and peer re-checks."""

    def test_dns_rebinding_second_resolution_private_is_rejected(self):
        public = [("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))]
        private = [("AF_INET", "SOCK_STREAM", 6, "", ("127.0.0.1", 80))]
        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            side_effect=[public, private],
        ):
            first_ips, first_err = _validate_ssrf("http://rebind.example.com/", {})
            second_ips, second_err = _validate_ssrf("http://rebind.example.com/", {})
        assert first_err is None
        assert first_ips == ["93.184.216.34"]
        assert second_err is not None
        assert "SSRF blocked" in second_err
        assert second_ips is None

    def test_pinned_connection_rejects_unvalidated_private_peer(self):
        sock = MagicMock()
        sock.getpeername.return_value = ("169.254.169.254", 80)
        conn = _PinnedHTTPConnection("example.com", 80, validated_ips=["93.184.216.34"])
        with patch(
            "cronpypeline.actions.socket.create_connection",
            MagicMock(return_value=sock),
        ), pytest.raises(ConnectionError, match="is private and was not validated"):
            conn.connect()
        sock.close.assert_called_once()

    def test_pinned_https_connection_rejects_unvalidated_private_peer(self):
        sock = MagicMock()
        sock.getpeername.return_value = ("127.0.0.1", 443)
        context = MagicMock()
        conn = _PinnedHTTPSConnection(
            "example.com", 443, validated_ips=["93.184.216.34"], context=context
        )
        with patch(
            "cronpypeline.actions.socket.create_connection",
            MagicMock(return_value=sock),
        ), pytest.raises(ConnectionError, match="is private and was not validated"):
            conn.connect()
        sock.close.assert_called_once()
        context.wrap_socket.assert_not_called()

    def test_pinned_connection_allows_validated_private_peer(self):
        sock = MagicMock()
        sock.getpeername.return_value = ("127.0.0.1", 80)
        conn = _PinnedHTTPConnection("localhost", 80, validated_ips=["127.0.0.1"])
        with patch(
            "cronpypeline.actions.socket.create_connection",
            MagicMock(return_value=sock),
        ):
            conn.connect()
        assert conn.sock is sock

    def test_pinned_connection_accepts_public_peer(self):
        sock = MagicMock()
        sock.getpeername.return_value = ("93.184.216.34", 80)
        conn = _PinnedHTTPConnection("example.com", 80, validated_ips=["93.184.216.34"])
        with patch(
            "cronpypeline.actions.socket.create_connection",
            MagicMock(return_value=sock),
        ):
            conn.connect()
        assert conn.sock is sock

    def test_validate_ssrf_warns_when_pinning_disabled(self, caplog):
        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ), caplog.at_level(logging.WARNING, logger="cronpypeline.actions"):
            ips, err = _validate_ssrf("http://example.com/", {"pin_to_validated_ips": False})
        assert err is None
        assert ips == ["93.184.216.34"]
        assert any(
            "DNS rebinding" in r.message and "pin_to_validated_ips" in r.message
            for r in caplog.records
        )

    def test_validate_ssrf_warns_for_deprecated_alias(self, caplog):
        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ), caplog.at_level(logging.WARNING, logger="cronpypeline.actions"):
            ips, err = _validate_ssrf("http://example.com/", {"resolve_private_ip": "false"})
        assert err is None
        assert ips == ["93.184.216.34"]
        assert any(
            "DNS rebinding" in r.message and "resolve_private_ip" in r.message
            for r in caplog.records
        )

    def test_validate_ssrf_no_warning_when_pinning_enabled(self, caplog):
        with patch(
            "cronpypeline.actions.socket.getaddrinfo",
            return_value=[("AF_INET", "SOCK_STREAM", 6, "", ("93.184.216.34", 80))],
        ), caplog.at_level(logging.WARNING, logger="cronpypeline.actions"):
            _validate_ssrf("http://example.com/", {"pin_to_validated_ips": True})
            _validate_ssrf("http://example.com/", {})
        warnings = [r for r in caplog.records if "cronpypeline.actions" in r.name]
        assert warnings == []


class TestIsSensitiveHeader:
    """Tests for _is_sensitive_header word-boundary matching."""

    def test_exact_sensitive_headers(self):
        for header in ("authorization", "cookie", "proxy-authorization"):
            assert _is_sensitive_header(header) is True

    def test_whole_word_keywords(self):
        for header in (
            "x-api-key",
            "x-auth-token",
            "x-secret-token",
            "x-custom-api-key",
            "x-api-secret",
            "x-password",
            "x-credential",
        ):
            assert _is_sensitive_header(header) is True

    def test_keyword_as_substring_not_sensitive(self):
        for header in (
            "x-monkey",
            "x-keyless",
            "x-keychain",
            "x-tokenizer",
            "x-keyboard",
            "x-monkey-business",
            "x-tokenized",
            "x-keyring",
            "x-keyhole",
        ):
            assert _is_sensitive_header(header) is False

    def test_case_insensitivity(self):
        assert _is_sensitive_header("X-API-Key") is True
        assert _is_sensitive_header("X-Auth-Token") is True
        assert _is_sensitive_header("X-Monkey") is False
        assert _is_sensitive_header("X-Keyless") is False

    def test_non_sensitive_headers(self):
        for header in (
            "content-type",
            "accept",
            "x-request-id",
            "x-forwarded-for",
        ):
            assert _is_sensitive_header(header) is False

    def test_keyword_at_start_or_end(self):
        assert _is_sensitive_header("key") is True
        assert _is_sensitive_header("api-key") is True
        assert _is_sensitive_header("key-holder") is True


class TestGetDefaultHandlersExport:
    """Tests for the top-level ``get_default_handlers`` public export."""

    def test_importable_from_package(self):
        from cronpypeline import get_default_handlers

        assert get_default_handlers is not None

    def test_listed_in_all(self):
        import cronpypeline

        assert "get_default_handlers" in cronpypeline.__all__

    def test_returns_builtin_action_types(self):
        from cronpypeline import get_default_handlers

        handlers = get_default_handlers()
        assert set(handlers) == {
            ActionType.COMMAND,
            ActionType.SUBPROCESS,
            ActionType.CUSTOM,
            ActionType.HTTP_REQUEST,
        }


class TestRunWithTimeout:
    """Tests for the run_with_timeout process-group kill helper."""

    class _FakePopen:
        """Minimal stand-in for subprocess.Popen used by run_with_timeout."""

        def __init__(self, pid=4242, returncode=0, stdout="", stderr=""):
            self.pid = pid
            self.returncode = returncode
            self._stdout = stdout
            self._stderr = stderr
            self._communicate_effects = []
            self._timeouts = []
            self.killed = False

        def communicate(self, timeout=None, input=None):
            self._timeouts.append(timeout)
            if self._communicate_effects:
                effect = self._communicate_effects.pop(0)
                if isinstance(effect, Exception):
                    raise effect
                return effect
            return self._stdout, self._stderr

        def kill(self):
            self.killed = True
            self.returncode = -9

    def _fake(self, effects=()):
        """Build a fake Popen configured to behave as specified by ``effects``."""
        proc = self._FakePopen(pid=4242)
        proc._communicate_effects = list(effects)
        return proc

    def test_posix_normal_completion(self, tmp_path):
        """Normal completion returns a CompletedProcess with captured output."""
        proc = self._fake(effects=[("out", "err")])
        with patch("subprocess.Popen", return_value=proc) as mock_popen:
            result = run_with_timeout(["echo", "hi"], cwd=str(tmp_path), timeout=10)

        assert isinstance(result, subprocess.CompletedProcess)
        assert (result.returncode, result.stdout, result.stderr) == (0, "out", "err")
        assert mock_popen.call_args.kwargs["start_new_session"] is True

    def test_posix_normal_completion_uses_fake_defaults(self, tmp_path):
        """The fake Popen returns its default output when no effects are queued."""
        proc = self._FakePopen(pid=7, returncode=0, stdout="default out", stderr="default err")
        assert proc.communicate(timeout=10) == ("default out", "default err")
        assert proc.communicate() == ("default out", "default err")

    def test_posix_kills_process_group_on_timeout(self, tmp_path):
        """On POSIX a timeout kills the whole process group via killpg."""
        exc = subprocess.TimeoutExpired(cmd=["sleep", "10"], timeout=1)
        proc = self._fake(effects=[exc, ("partial out", "partial err")])
        with patch("subprocess.Popen", return_value=proc), \
                patch("cronpypeline.actions.os.getpgid", return_value=4242) as mock_getpgid, \
                patch("cronpypeline.actions.os.killpg") as mock_killpg, \
                pytest.raises(subprocess.TimeoutExpired) as raised:
            run_with_timeout(["sleep", "10"], cwd=str(tmp_path), timeout=1)

        mock_getpgid.assert_called_once_with(4242)
        mock_killpg.assert_called_once_with(4242, signal.SIGKILL)
        assert raised.value.output == "partial out"
        assert raised.value.stderr == "partial err"

    def test_posix_killpg_process_lookup_error_swallowed(self, tmp_path):
        """killpg raising ProcessLookupError is swallowed before re-raising."""
        exc = subprocess.TimeoutExpired(cmd=["sleep", "10"], timeout=1)
        proc = self._fake(effects=[exc, ("", "")])
        with patch("subprocess.Popen", return_value=proc), \
                patch("cronpypeline.actions.os.getpgid", return_value=4242), \
                patch("cronpypeline.actions.os.killpg", side_effect=ProcessLookupError), \
                pytest.raises(subprocess.TimeoutExpired):
            run_with_timeout(["sleep", "10"], cwd=str(tmp_path), timeout=1)

    def test_posix_killpg_permission_error_swallowed(self, tmp_path):
        """killpg raising PermissionError is swallowed before re-raising."""
        exc = subprocess.TimeoutExpired(cmd=["sleep", "10"], timeout=1)
        proc = self._fake(effects=[exc, ("", "")])
        with patch("subprocess.Popen", return_value=proc), \
                patch("cronpypeline.actions.os.getpgid", return_value=4242), \
                patch("cronpypeline.actions.os.killpg", side_effect=PermissionError), \
                pytest.raises(subprocess.TimeoutExpired):
            run_with_timeout(["sleep", "10"], cwd=str(tmp_path), timeout=1)

    def test_posix_second_communicate_also_times_out(self, tmp_path):
        """If the reap also times out, the child is killed directly."""
        first = subprocess.TimeoutExpired(cmd=["sleep", "10"], timeout=1)
        second = subprocess.TimeoutExpired(cmd=["sleep", "10"], timeout=5)
        proc = self._fake(effects=[first, second, ("", "")])
        with patch("subprocess.Popen", return_value=proc), \
                patch("cronpypeline.actions.os.getpgid", return_value=4242), \
                patch("cronpypeline.actions.os.killpg"), \
                pytest.raises(subprocess.TimeoutExpired):
            run_with_timeout(["sleep", "10"], cwd=str(tmp_path), timeout=1)

        assert proc.killed is True
        assert proc._timeouts == [1, 5, None]

    def test_windows_normal_completion(self, tmp_path):
        """On Windows the child is started with CREATE_NEW_PROCESS_GROUP."""
        proc = self._fake(effects=[("out", "err")])
        with patch("sys.platform", "win32"), \
                patch("subprocess.CREATE_NEW_PROCESS_GROUP", 0x00000200, create=True), \
                patch("subprocess.Popen", return_value=proc) as mock_popen:
            result = run_with_timeout(["echo", "hi"], cwd=str(tmp_path), timeout=10)

        assert isinstance(result, subprocess.CompletedProcess)
        assert (result.returncode, result.stdout, result.stderr) == (0, "out", "err")
        assert mock_popen.call_args.kwargs["creationflags"] == 0x00000200

    def test_windows_timeout_kills_tree(self, tmp_path):
        """On Windows a timeout kills the tree via taskkill /T."""
        exc = subprocess.TimeoutExpired(cmd=["sleep", "10"], timeout=1)
        proc = self._fake(effects=[exc, ("partial out", "partial err")])
        with patch("sys.platform", "win32"), \
                patch("subprocess.CREATE_NEW_PROCESS_GROUP", 0x00000200, create=True), \
                patch("subprocess.Popen", return_value=proc), \
                patch("subprocess.run") as mock_run, \
                pytest.raises(subprocess.TimeoutExpired) as raised:
            run_with_timeout(["sleep", "10"], cwd=str(tmp_path), timeout=1)

        mock_run.assert_called_once_with(
            ["taskkill", "/F", "/T", "/PID", "4242"],
            capture_output=True,
            check=False,
        )
        assert raised.value.output == "partial out"

    def test_windows_timeout_taskkill_error_swallowed(self, tmp_path):
        """A failing taskkill on Windows is swallowed before re-raising."""
        exc = subprocess.TimeoutExpired(cmd=["sleep", "10"], timeout=1)
        proc = self._fake(effects=[exc, ("", "")])
        with patch("sys.platform", "win32"), \
                patch("subprocess.CREATE_NEW_PROCESS_GROUP", 0x00000200, create=True), \
                patch("subprocess.Popen", return_value=proc), \
                patch("subprocess.run", side_effect=OSError("taskkill failed")) as mock_run, \
                pytest.raises(subprocess.TimeoutExpired):
            run_with_timeout(["sleep", "10"], cwd=str(tmp_path), timeout=1)

        assert mock_run.call_count == 1

    def test_windows_second_communicate_also_times_out(self, tmp_path):
        """If the Windows reap also times out, the child is killed directly."""
        first = subprocess.TimeoutExpired(cmd=["sleep", "10"], timeout=1)
        second = subprocess.TimeoutExpired(cmd=["sleep", "10"], timeout=5)
        proc = self._fake(effects=[first, second, ("", "")])
        with patch("sys.platform", "win32"), \
                patch("subprocess.CREATE_NEW_PROCESS_GROUP", 0x00000200, create=True), \
                patch("subprocess.Popen", return_value=proc), \
                patch("subprocess.run"), \
                pytest.raises(subprocess.TimeoutExpired):
            run_with_timeout(["sleep", "10"], cwd=str(tmp_path), timeout=1)

        assert proc.killed is True


class TestTimeoutPartialOutput:
    """Tests for _timeout_partial_output and handler timeout output capture."""

    def test_both_none(self):
        exc = subprocess.TimeoutExpired(cmd=["x"], timeout=1)
        assert _timeout_partial_output(exc) == ("", "")

    def test_bytes_decoded(self):
        exc = subprocess.TimeoutExpired(cmd=["x"], timeout=1, output=b"bytes out", stderr=b"bytes err")
        assert _timeout_partial_output(exc) == ("bytes out", "bytes err")

    def test_str_preserved(self):
        exc = subprocess.TimeoutExpired(cmd=["x"], timeout=1, output="partial out", stderr="partial err")
        assert _timeout_partial_output(exc) == ("partial out", "partial err")

    def test_mixed_types(self):
        exc = subprocess.TimeoutExpired(cmd=["x"], timeout=1, output=b"bytes out", stderr="partial err")
        assert _timeout_partial_output(exc) == ("bytes out", "partial err")

    def _command_timeout(self, exc, tmp_path):
        action = ActionSpec(
            type=ActionType.COMMAND,
            params={"command": "echo hi", "cwd": str(tmp_path)},
            timeout_seconds=1,
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        with patch("cronpypeline.actions.run_with_timeout", side_effect=exc):
            return CommandActionHandler().execute(action, ctx)

    def _subprocess_timeout(self, exc, tmp_path):
        action = ActionSpec(
            type=ActionType.SUBPROCESS,
            params={"script": "slow_script.py", "args": []},
            timeout_seconds=1,
        )
        ctx = TickContext(target="test", workspace_dir=tmp_path, dry_run=False, verbose=False)
        with patch("cronpypeline.actions.run_with_timeout", side_effect=exc):
            return SubprocessActionHandler().execute(action, ctx)

    def test_command_handler_captures_partial_output(self, tmp_path):
        exc = subprocess.TimeoutExpired(cmd=["echo", "hi"], timeout=1, output="partial out", stderr="partial err")
        result = self._command_timeout(exc, tmp_path)
        assert result.success is False
        assert result.timed_out is True
        assert result.stdout == "partial out"
        assert result.stderr == "partial err"

    def test_subprocess_handler_captures_partial_output(self, tmp_path):
        exc = subprocess.TimeoutExpired(cmd=["x"], timeout=1, output="partial out", stderr="partial err")
        result = self._subprocess_timeout(exc, tmp_path)
        assert result.success is False
        assert result.timed_out is True
        assert result.stdout == "partial out"
        assert result.stderr == "partial err"

    def test_command_handler_none_output_falls_back(self, tmp_path):
        exc = subprocess.TimeoutExpired(cmd=["echo", "hi"], timeout=1)
        result = self._command_timeout(exc, tmp_path)
        assert result.stdout == ""
        assert result.stderr == "Command timed out after 1s"

    def test_subprocess_handler_none_output_falls_back(self, tmp_path):
        exc = subprocess.TimeoutExpired(cmd=["x"], timeout=1)
        result = self._subprocess_timeout(exc, tmp_path)
        assert result.stdout == ""
        assert result.stderr == "Subprocess timed out after 1s"

    def test_command_handler_empty_stderr_falls_back(self, tmp_path):
        exc = subprocess.TimeoutExpired(cmd=["echo", "hi"], timeout=1, output="partial out", stderr="")
        result = self._command_timeout(exc, tmp_path)
        assert result.stdout == "partial out"
        assert result.stderr == "Command timed out after 1s"

    def test_subprocess_handler_empty_stderr_falls_back(self, tmp_path):
        exc = subprocess.TimeoutExpired(cmd=["x"], timeout=1, output="partial out", stderr="")
        result = self._subprocess_timeout(exc, tmp_path)
        assert result.stdout == "partial out"
        assert result.stderr == "Subprocess timed out after 1s"

    def test_command_handler_bytes_output_decoded(self, tmp_path):
        exc = subprocess.TimeoutExpired(cmd=["echo", "hi"], timeout=1, output=b"bytes out", stderr=b"bytes err")
        result = self._command_timeout(exc, tmp_path)
        assert result.stdout == "bytes out"
        assert result.stderr == "bytes err"

    def test_subprocess_handler_bytes_output_decoded(self, tmp_path):
        exc = subprocess.TimeoutExpired(cmd=["x"], timeout=1, output=b"bytes out", stderr=b"bytes err")
        result = self._subprocess_timeout(exc, tmp_path)
        assert result.stdout == "bytes out"
        assert result.stderr == "bytes err"
