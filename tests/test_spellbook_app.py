"""Tests for Spellbook app provisioning.

Covers the spec parsing, the per-target root symlink farm, the generated conf,
port allocation, the app venv wiring, the base install, the server lifecycle,
the install-script runner, the end-to-end ``install_app`` flow, and the
``initialize_repo`` / ``swe_plugin`` wiring.
"""

import configparser
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from cronpypeline.actions import ActionSpec, TickContext
from cronpypeline.config import ActionType
from cronpypeline.plugins import initialize_repo as ir
from cronpypeline.plugins import spellbook_app as sb
from cronpypeline.plugins import swe_plugin

# ─── Helpers ────────────────────────────────────────────────────────────────


def _make_base(tmp_path: Path) -> Path:
    """Build a minimal fake Spellbook base tree."""
    base = tmp_path / "spellbook" / "base"
    (base / "helpers").mkdir(parents=True)
    (base / "helpers" / "__init__.py").write_text("")
    (base / "spellbookserver.py").write_text("")
    (base / "apps").mkdir()
    (base / "apps" / "__init__.py").write_text("")
    (base / "apps" / "Serendipity").mkdir()
    (base / "configuration").mkdir()
    (base / "configuration" / "spellbook.conf").write_text("[RESTAPI]\n")
    return base


def _make_repo(tmp_path: Path, name: str = "TrustMeBro") -> Path:
    """Build a minimal fake app repository."""
    repo = tmp_path / "repos" / name
    repo.mkdir(parents=True)
    (repo / "setup_app.py").write_text("print('setup')\n")
    return repo


def _fake_run_factory(calls: list, base: Path | None = None):
    """Build a fake runner that records calls and materialises a venv/clone.

    The returned callable serves both ``run`` (which returns a
    ``CompletedProcess``) and ``run_streaming`` (which returns the output tail);
    ``ensure_base`` ignores the latter's return value.
    """

    def fake(cmd, cwd=None, check=True, timeout=None, env=None, **kwargs):
        calls.append(list(cmd))
        if "-m" in cmd and "venv" in cmd:
            venv = Path(cmd[-1])
            (venv / "bin").mkdir(parents=True, exist_ok=True)
            (venv / "bin" / "python").write_text("")
            (venv / "lib" / "python3.10" / "site-packages").mkdir(parents=True)
        if cmd[:2] == ["git", "clone"]:
            dest = Path(cmd[-1])
            (dest / ".git").mkdir(parents=True, exist_ok=True)
            (dest / "requirements.txt").write_text("requests\n")
            (dest / "apps").mkdir(exist_ok=True)
            (dest / "configuration").mkdir(exist_ok=True)
            (dest / "configuration" / "spellbook.conf").write_text("[RESTAPI]\n")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    return fake


def _spec(**kwargs) -> sb.SpellbookSpec:
    """Build an enabled spec with sensible test defaults."""
    params = {"app": True, "install_script": "setup_app.py"}
    params.update(kwargs)
    return sb.SpellbookSpec(**params)


# ─── Command runner ─────────────────────────────────────────────────────────


class TestRun:
    def test_failure_includes_stderr(self):
        """git and pip report the real reason on stderr; the error must carry it."""
        code = "import sys; sys.stderr.write('fatal: Remote branch main not found\\n'); sys.exit(128)"
        with pytest.raises(sb.SpellbookInstallError, match="Remote branch main not found"):
            sb.run([sys.executable, "-c", code])

    def test_failure_reports_exit_code(self):
        with pytest.raises(sb.SpellbookInstallError, match=r"exit 3"):
            sb.run([sys.executable, "-c", "raise SystemExit(3)"])

    def test_check_false_returns_process(self):
        proc = sb.run([sys.executable, "-c", "raise SystemExit(3)"], check=False)
        assert proc.returncode == 3


class TestRunStreaming:
    def test_echoes_output_and_returns_tail(self, capsys):
        code = "print('line one'); print('line two')"
        tail = sb.run_streaming([sys.executable, "-c", code])
        out = capsys.readouterr().out
        assert "line one" in out and "line two" in out
        assert tail.splitlines() == ["line one", "line two"]

    def test_merges_stderr_into_the_stream(self, capsys):
        code = "import sys; sys.stderr.write('warning: slow\\n')"
        tail = sb.run_streaming([sys.executable, "-c", code])
        assert "warning: slow" in capsys.readouterr().out
        assert "warning: slow" in tail

    def test_failure_carries_the_tail(self):
        code = "import sys; sys.stderr.write('ERROR: no matching distribution\\n'); sys.exit(1)"
        with pytest.raises(sb.SpellbookInstallError, match="no matching distribution"):
            sb.run_streaming([sys.executable, "-c", code])

    def test_timeout_kills_the_process(self):
        with pytest.raises(subprocess.TimeoutExpired):
            sb.run_streaming([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.5)


# ─── Spec parsing ───────────────────────────────────────────────────────────


class TestSpellbookSpec:
    def test_disabled_returns_none(self):
        assert sb.SpellbookSpec.from_config({"name": "x"}, None) is None
        assert sb.SpellbookSpec.from_config({"name": "x", "spellbook": {"app": False}}) is None

    def test_enabled_from_entry(self):
        spec = sb.SpellbookSpec.from_config({
            "name": "TrustMeBro",
            "spellbook": {"app": True, "install_script": "setup_trustmebro.py"},
        })
        assert spec is not None
        assert spec.app is True
        assert spec.install_script == "setup_trustmebro.py"
        assert spec.app_name == "TrustMeBro"

    def test_defaults_merged_and_entry_wins(self):
        spec = sb.SpellbookSpec.from_config(
            {"name": "app", "spellbook": {"app": True, "port": 43000}},
            {"repo": "https://example/fork.git", "ref": "v1", "port": 42000, "base_port": 42200},
        )
        assert spec is not None
        assert spec.repo == "https://example/fork.git"
        assert spec.ref == "v1"
        assert spec.port == 43000
        assert spec.base_port == 42200

    def test_app_name_defaults_to_entry_name(self):
        spec = sb.SpellbookSpec.from_config({"name": "MyApp", "spellbook": {"app": True}})
        assert spec is not None
        assert spec.app_name == "MyApp"

    def test_unknown_keys_ignored(self):
        spec = sb.SpellbookSpec.from_config({
            "name": "app",
            "spellbook": {"app": True, "nonsense": 1},
        })
        assert spec is not None
        assert not hasattr(spec, "nonsense")

    def test_expected_triggers_defaults_to_empty_list(self):
        spec = sb.SpellbookSpec.from_config({"name": "app", "spellbook": {"app": True}})
        assert spec is not None
        assert spec.expected_triggers == []


# ─── Paths ──────────────────────────────────────────────────────────────────


class TestPaths:
    def test_spellbook_dir_is_sibling_of_repos(self, tmp_path):
        repos = tmp_path / "swe" / "workspace" / "repos"
        assert sb.spellbook_dir(repos) == tmp_path / "swe" / "workspace" / "spellbook"

    def test_base_and_target_root(self, tmp_path):
        swe_root = tmp_path / "spellbook"
        assert sb.base_dir(swe_root) == swe_root / "base"
        assert sb.target_root(swe_root, "TrustMeBro") == swe_root / "TrustMeBro"

    def test_server_url(self):
        assert sb.server_url(42100) == "http://127.0.0.1:42100"


# ─── Root provisioning ──────────────────────────────────────────────────────


class TestProvisionRoot:
    def test_creates_symlink_farm_and_real_dirs(self, tmp_path):
        base = _make_base(tmp_path)
        repo = _make_repo(tmp_path)
        root = tmp_path / "spellbook" / "TrustMeBro"

        sb.provision_root(root, base, "TrustMeBro", repo)

        assert (root / "helpers").is_symlink()
        for real in ("apps", "configuration", "json", "logs", "data_dir"):
            assert (root / real).is_dir()
            assert not (root / real).is_symlink()
        assert (root / "json" / "public" / "triggers").is_dir()
        assert (root / "json" / "private").is_dir()

    def test_top_level_scripts_are_copied_not_symlinked(self, tmp_path):
        """CPython resolves a symlinked script when computing ``sys.path[0]``.

        A symlinked ``spellbookserver.py`` would put the shared base first on
        ``sys.path``, so ``helpers`` would resolve from the base and the server
        would read the base's conf (the live server's port and trigger store).
        """
        base = _make_base(tmp_path)
        (base / "spellbookserver.py").write_text("print('server')\n")
        repo = _make_repo(tmp_path)
        root = tmp_path / "spellbook" / "TrustMeBro"

        sb.provision_root(root, base, "TrustMeBro", repo)

        staged = root / "spellbookserver.py"
        assert not staged.is_symlink()
        assert staged.read_text() == "print('server')\n"

    def test_replaces_stale_script_symlink_without_touching_base(self, tmp_path):
        base = _make_base(tmp_path)
        (base / "spellbookserver.py").write_text("print('server')\n")
        repo = _make_repo(tmp_path)
        root = tmp_path / "spellbook" / "TrustMeBro"
        root.mkdir(parents=True)
        os.symlink(str(base / "spellbookserver.py"), str(root / "spellbookserver.py"))

        sb.provision_root(root, base, "TrustMeBro", repo)

        assert not (root / "spellbookserver.py").is_symlink()
        assert (base / "spellbookserver.py").read_text() == "print('server')\n"

    def test_stages_app_symlink(self, tmp_path):
        base = _make_base(tmp_path)
        repo = _make_repo(tmp_path)
        root = tmp_path / "spellbook" / "TrustMeBro"

        sb.provision_root(root, base, "TrustMeBro", repo)

        staged = root / "apps" / "TrustMeBro"
        assert staged.is_symlink()
        assert Path(os.readlink(staged)) == repo.resolve()
        assert (root / "apps" / "Serendipity").is_symlink()
        assert (root / "apps" / "__init__.py").is_symlink()

    def test_idempotent(self, tmp_path):
        base = _make_base(tmp_path)
        repo = _make_repo(tmp_path)
        root = tmp_path / "spellbook" / "TrustMeBro"

        sb.provision_root(root, base, "TrustMeBro", repo)
        sb.provision_root(root, base, "TrustMeBro", repo)

        assert (root / "apps" / "TrustMeBro").is_symlink()

    def test_replaces_stale_app_symlink(self, tmp_path):
        base = _make_base(tmp_path)
        repo = _make_repo(tmp_path)
        other = tmp_path / "elsewhere"
        other.mkdir()
        root = tmp_path / "spellbook" / "TrustMeBro"
        root.mkdir(parents=True)
        (root / "apps").mkdir()
        os.symlink(str(other), str(root / "apps" / "TrustMeBro"))

        sb.provision_root(root, base, "TrustMeBro", repo)

        assert Path(os.readlink(root / "apps" / "TrustMeBro")) == repo.resolve()


# ─── Conf generation ────────────────────────────────────────────────────────


class TestWriteConf:
    def test_writes_isolated_conf(self, tmp_path):
        root = tmp_path / "spellbook" / "TrustMeBro"
        (root / "configuration").mkdir(parents=True)
        spec = _spec()

        path = sb.write_conf(root, spec, 42123, 42124, "/base/.venv/bin/python")

        conf = configparser.ConfigParser(interpolation=None)
        conf.read(path)
        assert conf.get("RESTAPI", "host") == "127.0.0.1"
        assert conf.get("RESTAPI", "port") == "42123"
        assert conf.get("RESTAPI", "websocket_port") == "42124"
        assert conf.get("RESTAPI", "python_exe") == "/base/.venv/bin/python"
        assert conf.get("APPS", "app_data_dir") == str(root / "data_dir")
        assert conf.getboolean("Transcribe", "enable_transcribe") is False
        assert conf.getboolean("Wallet", "enable_wallet") is False
        assert conf.getboolean("IPFS", "enable_ipfs") is False
        assert conf.getboolean("SMTP", "enable_smtp") is False
        assert conf.getboolean("SSL", "enable_ssl") is False

    def test_authentication_credentials_are_stable_across_rewrites(self, tmp_path):
        """The server only generates api_keys.json once, so the conf must not rotate."""
        root = tmp_path / "root"
        (root / "configuration").mkdir(parents=True)
        spec = _spec()
        first = sb.write_conf(root, spec, 42123, 42124, "python")
        conf_a = configparser.ConfigParser(interpolation=None)
        conf_a.read(first)
        second = sb.write_conf(root, spec, 42125, 42126, "python")
        conf_b = configparser.ConfigParser(interpolation=None)
        conf_b.read(second)
        assert conf_a.get("Authentication", "key") == conf_b.get("Authentication", "key")
        assert conf_a.get("Authentication", "secret") == conf_b.get("Authentication", "secret")
        assert conf_b.get("RESTAPI", "port") == "42125"

    def test_new_credentials_drop_stale_api_keys(self, tmp_path):
        root = tmp_path / "root"
        (root / "configuration").mkdir(parents=True)
        keys = root / "json" / "private" / "api_keys.json"
        keys.parent.mkdir(parents=True)
        keys.write_text("{}")

        sb.write_conf(root, _spec(), 42123, 42124, "python")

        assert not keys.exists()


# ─── Port allocation ────────────────────────────────────────────────────────


class TestPorts:
    def test_allocate_preferred_free(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sb, "_port_is_free", lambda port: True)
        assert sb.allocate_port(43000) == 43000

    def test_allocate_preferred_busy_raises(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            busy = sock.getsockname()[1]
            with pytest.raises(sb.SpellbookServerError):
                sb.allocate_port(busy)

    def test_allocate_scans_range(self, monkeypatch):
        seen = []

        def fake_free(port):
            seen.append(port)
            return port == 42102

        monkeypatch.setattr(sb, "_port_is_free", fake_free)
        assert sb.allocate_port(None, 42100, 10) == 42102
        assert seen == [42100, 42101, 42102]

    def test_allocate_falls_back_to_ephemeral(self, monkeypatch):
        monkeypatch.setattr(sb, "_port_is_free", lambda port: False)
        monkeypatch.setattr(sb, "_ephemeral_port", lambda: 55555)
        assert sb.allocate_port(None, 42100, 2) == 55555


# ─── Venv wiring ────────────────────────────────────────────────────────────


class TestLinkVenv:
    def test_writes_pth_with_base_and_root(self, tmp_path):
        venv = tmp_path / "repo" / ".venv"
        site = venv / "lib" / "python3.10" / "site-packages"
        site.mkdir(parents=True)
        base_venv = tmp_path / "base" / ".venv"
        base_site = base_venv / "lib" / "python3.10" / "site-packages"
        base_site.mkdir(parents=True)
        root = tmp_path / "spellbook" / "TrustMeBro"

        pth = sb.link_venv(venv, base_venv, root)

        assert pth == site / "spellbook.pth"
        lines = pth.read_text().splitlines()
        assert str(base_site.resolve()) in lines
        assert str(root.resolve()) in lines

    def test_missing_site_packages_returns_none(self, tmp_path, capsys):
        pth = sb.link_venv(tmp_path / "venv", tmp_path / "base", tmp_path / "root")
        assert pth is None
        assert "skipping spellbook path wiring" in capsys.readouterr().err


# ─── Base install ───────────────────────────────────────────────────────────


class TestEnsureBase:
    def _patch(self, monkeypatch, calls):
        fake = _fake_run_factory(calls)
        monkeypatch.setattr(sb, "run", fake)
        monkeypatch.setattr(sb, "run_streaming", fake)

    def test_clones_and_installs_once(self, tmp_path, monkeypatch):
        base = tmp_path / "spellbook" / "base"
        calls = []
        self._patch(monkeypatch, calls)

        info = sb.ensure_base(base, _spec())

        assert info["ref"] == "master"
        assert (base / sb.INSTALL_MARKER).is_file()
        assert any(cmd[:2] == ["git", "clone"] for cmd in calls)
        assert any("venv" in cmd for cmd in calls)
        assert any("requirements.txt" in " ".join(cmd) for cmd in calls)

    def test_long_steps_disable_pip_progress_bar(self, tmp_path, monkeypatch):
        """pip's progress bar uses carriage returns and would spam the log."""
        base = tmp_path / "spellbook" / "base"
        calls = []
        self._patch(monkeypatch, calls)

        sb.ensure_base(base, _spec())

        pip_cmds = [cmd for cmd in calls if "pip" in cmd]
        assert pip_cmds
        assert all("--progress-bar" in cmd for cmd in pip_cmds)

    def test_second_call_uses_marker(self, tmp_path, monkeypatch):
        base = tmp_path / "spellbook" / "base"
        calls = []
        self._patch(monkeypatch, calls)
        sb.ensure_base(base, _spec())
        calls.clear()

        sb.ensure_base(base, _spec())

        assert calls == []

    def test_ref_change_reinstalls(self, tmp_path, monkeypatch):
        base = tmp_path / "spellbook" / "base"
        calls = []
        self._patch(monkeypatch, calls)
        sb.ensure_base(base, _spec())
        calls.clear()

        sb.ensure_base(base, _spec(ref="v2"))

        assert any("requirements.txt" in " ".join(cmd) for cmd in calls)

    def test_uses_system_site_packages_flag(self, tmp_path, monkeypatch):
        base = tmp_path / "spellbook" / "base"
        calls = []
        self._patch(monkeypatch, calls)

        sb.ensure_base(base, _spec(reuse_system_site_packages=True))

        venv_cmds = [cmd for cmd in calls if "venv" in cmd]
        assert venv_cmds and "--system-site-packages" in venv_cmds[0]

    def test_base_python_returns_venv_interpreter(self, tmp_path, monkeypatch):
        base = tmp_path / "spellbook" / "base"
        self._patch(monkeypatch, [])

        python = sb.base_python(base, _spec())

        assert python == str(base / ".venv" / "bin" / "python")


# ─── Server lifecycle ───────────────────────────────────────────────────────


class TestServerLifecycle:
    def test_ensure_server_reuses_live_server(self, tmp_path, monkeypatch):
        root = tmp_path / "spellbook" / "TrustMeBro"
        root.mkdir(parents=True)
        server = {"pid": os.getpid(), "port": 42100}
        sb.write_json_atomic(root / sb.SERVER_FILE, server)
        monkeypatch.setattr(sb, "ping", lambda port, timeout=2.0: True)
        monkeypatch.setattr(sb, "start_server", lambda *a, **k: pytest.fail("should not start"))

        assert sb.ensure_server(root, _spec(), "python") == server

    def test_ensure_server_restarts_stale(self, tmp_path, monkeypatch):
        root = tmp_path / "spellbook" / "TrustMeBro"
        (root / "configuration").mkdir(parents=True)
        sb.write_json_atomic(root / sb.SERVER_FILE, {"pid": 999999, "port": 42100})
        monkeypatch.setattr(sb, "_pid_alive", lambda pid: False)
        monkeypatch.setattr(
            sb, "allocate_port",
            lambda preferred, base_port=42100, span=100: preferred or base_port,
        )
        started = {}

        def fake_start(root_arg, python, port, ws_port, timeout):
            started.update({"port": port, "ws": ws_port})
            return {"pid": 1, "port": port}

        monkeypatch.setattr(sb, "start_server", fake_start)

        server = sb.ensure_server(root, _spec(), "python")

        assert server["port"] == started["port"] == 42100
        assert started["ws"] == 42101

    def test_stop_server_terminates_and_clears(self, tmp_path, monkeypatch):
        root = tmp_path / "spellbook" / "TrustMeBro"
        root.mkdir(parents=True)
        sb.write_json_atomic(root / sb.SERVER_FILE, {"pid": 4242, "port": 42100})
        killed = []
        monkeypatch.setattr(sb, "_pid_alive", lambda pid: True)
        monkeypatch.setattr(sb, "_terminate", lambda pid, timeout=15.0: killed.append(pid))

        assert sb.stop_server(root) is True
        assert killed == [4242]
        assert not (root / sb.SERVER_FILE).exists()

    def test_stop_server_noop_without_file(self, tmp_path):
        assert sb.stop_server(tmp_path / "nothing") is False

    def test_reap_servers_stops_unknown_targets(self, tmp_path, monkeypatch):
        swe_root = tmp_path / "spellbook"
        for name in ("keep", "drop"):
            (swe_root / name).mkdir(parents=True)
            sb.write_json_atomic(swe_root / name / sb.SERVER_FILE, {"pid": 1, "port": 1})
        (swe_root / "base").mkdir()
        stopped = []
        monkeypatch.setattr(sb, "stop_server", lambda root, timeout=15.0: stopped.append(root.name) or True)

        result = sb.reap_servers(swe_root, {"keep"})

        assert result == ["drop"]
        assert stopped == ["drop"]


# ─── Install script ─────────────────────────────────────────────────────────


class TestInstallScript:
    def test_missing_script_raises(self, tmp_path):
        with pytest.raises(sb.SpellbookInstallError, match="not found"):
            sb.run_install_script(tmp_path, tmp_path, "setup.py", "python")

    def test_nonzero_exit_raises_with_output(self, tmp_path, monkeypatch):
        repo = _make_repo(tmp_path)
        monkeypatch.setattr(
            sb, "run",
            lambda *a, **k: subprocess.CompletedProcess([], 2, "", "boom: missing helper"),
        )
        with pytest.raises(sb.SpellbookInstallError, match="boom: missing helper"):
            sb.run_install_script(tmp_path, repo, "setup_app.py", "python")

    def test_success_returns_summary(self, tmp_path, monkeypatch):
        repo = _make_repo(tmp_path)
        captured = {}

        def fake_run(cmd, cwd=None, check=True, timeout=None, env=None):
            captured.update({"cmd": cmd, "cwd": cwd, "env": env})
            return subprocess.CompletedProcess(cmd, 0, "ok", "")

        monkeypatch.setattr(sb, "run", fake_run)
        root = tmp_path / "spellbook" / "TrustMeBro"

        summary = sb.run_install_script(root, repo, "setup_app.py", "python")

        assert summary["exit_code"] == 0
        assert summary["stdout"] == "ok"
        assert captured["cwd"] == str(root / "apps")
        assert captured["env"] == {"PYTHONPATH": str(root)}


# ─── End-to-end install ─────────────────────────────────────────────────────


class TestInstallApp:
    def _patch(self, monkeypatch, triggers_before, triggers_after):
        monkeypatch.setattr(sb, "ensure_base", lambda base, spec: {"venv": str(base / ".venv"), "sha": "abc", "ref": "main"})
        monkeypatch.setattr(sb, "provision_root", lambda *a, **k: None)
        monkeypatch.setattr(sb, "link_venv", lambda *a, **k: None)
        monkeypatch.setattr(sb, "ensure_server", lambda root, spec, python: {"pid": 1, "port": 42100})
        calls = {"n": 0}

        def fake_list(port, timeout=10.0):
            calls["n"] += 1
            return triggers_before if calls["n"] == 1 else triggers_after

        monkeypatch.setattr(sb, "list_triggers", fake_list)
        monkeypatch.setattr(sb, "run_install_script", lambda *a, **k: {"exit_code": 0})

    def test_full_flow_writes_summary(self, tmp_path, monkeypatch):
        self._patch(monkeypatch, [], ["TrustMeBroApp", "TrustMeBroCreate"])
        repo = _make_repo(tmp_path)

        summary = sb.install_app(
            repo_dir=repo, target="TrustMeBro", spec=_spec(),
            repos_dir=tmp_path / "repos", venv_dir=repo / ".venv",
        )

        assert summary["port"] == 42100
        assert summary["url"] == "http://127.0.0.1:42100"
        assert summary["added_triggers"] == ["TrustMeBroApp", "TrustMeBroCreate"]
        written = json.loads((repo / ".SWE" / "spellbook_install.json").read_text())
        assert written["triggers"] == ["TrustMeBroApp", "TrustMeBroCreate"]

    def test_expected_triggers_missing_raises(self, tmp_path, monkeypatch):
        self._patch(monkeypatch, [], ["TrustMeBroApp"])
        repo = _make_repo(tmp_path)

        with pytest.raises(sb.SpellbookInstallError, match="TrustMeBroCreate"):
            sb.install_app(
                repo_dir=repo, target="TrustMeBro",
                spec=_spec(expected_triggers=["TrustMeBroApp", "TrustMeBroCreate"]),
                repos_dir=tmp_path / "repos", venv_dir=repo / ".venv",
            )

    def test_no_triggers_raises(self, tmp_path, monkeypatch):
        self._patch(monkeypatch, [], [])
        repo = _make_repo(tmp_path)

        with pytest.raises(sb.SpellbookInstallError, match="registered no triggers"):
            sb.install_app(
                repo_dir=repo, target="TrustMeBro", spec=_spec(),
                repos_dir=tmp_path / "repos", venv_dir=repo / ".venv",
            )

    def test_keeps_server_running_by_default(self, tmp_path, monkeypatch):
        self._patch(monkeypatch, [], ["TrustMeBroApp"])
        monkeypatch.setattr(sb, "stop_server", lambda *a, **k: pytest.fail("should not stop"))
        repo = _make_repo(tmp_path)

        sb.install_app(
            repo_dir=repo, target="TrustMeBro", spec=_spec(),
            repos_dir=tmp_path / "repos", venv_dir=repo / ".venv",
        )

    def test_stops_server_when_keep_running_false(self, tmp_path, monkeypatch):
        self._patch(monkeypatch, [], ["TrustMeBroApp"])
        stopped = []
        monkeypatch.setattr(sb, "stop_server", lambda root, timeout=15.0: stopped.append(root) or True)
        repo = _make_repo(tmp_path)

        sb.install_app(
            repo_dir=repo, target="TrustMeBro", spec=_spec(keep_running=False),
            repos_dir=tmp_path / "repos", venv_dir=repo / ".venv",
        )

        assert stopped == [tmp_path / "spellbook" / "TrustMeBro"]


# ─── initialize_repo wiring ─────────────────────────────────────────────────


class TestInitializeRepoWiring:
    def _paths(self, tmp_path):
        repos = tmp_path / "repos"
        tasks = tmp_path / "tasks"
        registry = tmp_path / "repos.json"
        return repos, tasks, registry

    def _registry(self, path: Path, spellbook: dict | None) -> None:
        entry = {"name": "TrustMeBro"}
        if spellbook is not None:
            entry["spellbook"] = spellbook
        path.write_text(json.dumps({"repos": [entry]}))

    def test_spellbook_step_runs_when_enabled(self, tmp_path, monkeypatch):
        repos, tasks, registry = self._paths(tmp_path)
        self._registry(registry, {"app": True, "install_script": "setup_app.py"})
        monkeypatch.setattr(ir, "run", lambda cmd, cwd=None, check=True, **kw: 0)
        captured = {}
        monkeypatch.setattr(
            ir.spellbook_app, "install_app",
            lambda **kwargs: captured.update(kwargs) or {"root": "/r", "url": "http://x"},
        )

        summary = ir.initialize_repo(
            "https://github.com/ValyrianTech/TrustMeBro.git",
            repos_dir=repos, tasks_dir=tasks, registry_file=registry,
        )

        assert captured["target"] == "TrustMeBro"
        assert captured["spec"].install_script == "setup_app.py"
        assert summary["spellbook"] == {"root": "/r", "url": "http://x"}

    def test_spellbook_step_skipped_when_disabled(self, tmp_path, monkeypatch):
        repos, tasks, registry = self._paths(tmp_path)
        self._registry(registry, None)
        monkeypatch.setattr(ir, "run", lambda cmd, cwd=None, check=True, **kw: 0)
        monkeypatch.setattr(
            ir.spellbook_app, "install_app",
            lambda **kwargs: pytest.fail("should not provision"),
        )

        summary = ir.initialize_repo(
            "https://github.com/ValyrianTech/TrustMeBro.git",
            repos_dir=repos, tasks_dir=tasks, registry_file=registry,
        )

        assert summary["spellbook"] is None

    def test_spellbook_step_skipped_with_no_install(self, tmp_path, monkeypatch):
        repos, tasks, registry = self._paths(tmp_path)
        self._registry(registry, {"app": True})
        monkeypatch.setattr(ir, "run", lambda cmd, cwd=None, check=True, **kw: 0)
        monkeypatch.setattr(
            ir.spellbook_app, "install_app",
            lambda **kwargs: pytest.fail("should not provision"),
        )

        summary = ir.initialize_repo(
            "https://github.com/ValyrianTech/TrustMeBro.git",
            repos_dir=repos, tasks_dir=tasks, registry_file=registry,
            no_install=True,
        )

        assert summary["spellbook"] is None

    def test_force_stops_server_before_removal(self, tmp_path, monkeypatch):
        repos, tasks, registry = self._paths(tmp_path)
        self._registry(registry, {"app": True})
        (repos / "TrustMeBro").mkdir(parents=True)
        monkeypatch.setattr(ir, "run", lambda cmd, cwd=None, check=True, **kw: 0)
        monkeypatch.setattr(ir.spellbook_app, "install_app", lambda **kwargs: None)
        stopped = []
        monkeypatch.setattr(
            ir.spellbook_app, "stop_server",
            lambda root, timeout=15.0: stopped.append(root) or True,
        )

        ir.initialize_repo(
            "https://github.com/ValyrianTech/TrustMeBro.git",
            repos_dir=repos, tasks_dir=tasks, registry_file=registry, force=True,
        )

        assert stopped == [tmp_path / "spellbook" / "TrustMeBro"]

    def test_defaults_are_merged_from_init_params(self, tmp_path, monkeypatch):
        repos, tasks, registry = self._paths(tmp_path)
        self._registry(registry, {"app": True})
        monkeypatch.setattr(ir, "run", lambda cmd, cwd=None, check=True, **kw: 0)
        captured = {}
        monkeypatch.setattr(
            ir.spellbook_app, "install_app",
            lambda **kwargs: captured.update(kwargs) or None,
        )

        ir.initialize_repo(
            "https://github.com/ValyrianTech/TrustMeBro.git",
            repos_dir=repos, tasks_dir=tasks, registry_file=registry,
            spellbook_defaults={"ref": "v9", "base_port": 43000},
        )

        assert captured["spec"].ref == "v9"
        assert captured["spec"].base_port == 43000


# ─── swe_plugin actions ─────────────────────────────────────────────────────


class TestSwePluginActions:
    def _context(self, tmp_path, spellbook: dict | None) -> TickContext:
        config = {"name": "TrustMeBro", "slug": "ValyrianTech/TrustMeBro"}
        if spellbook is not None:
            config["spellbook"] = spellbook
        return TickContext(
            target="TrustMeBro",
            workspace_dir=tmp_path / "repos",
            target_config=config,
        )

    def test_ensure_server_action_returns_url(self, tmp_path, monkeypatch):
        context = self._context(tmp_path, {"app": True})
        monkeypatch.setattr(sb, "base_python", lambda base, spec: "/base/python")
        monkeypatch.setattr(sb, "ensure_server", lambda root, spec, python: {"pid": 1, "port": 42123})

        result = swe_plugin.run_spellbook_ensure_server(
            ActionSpec(type=ActionType.CUSTOM, params={}), context
        )

        assert result.success
        assert result.data["url"] == "http://127.0.0.1:42123"
        assert result.data["port"] == 42123

    def test_ensure_server_action_rejects_non_spellbook_target(self, tmp_path):
        context = self._context(tmp_path, None)

        result = swe_plugin.run_spellbook_ensure_server(
            ActionSpec(type=ActionType.CUSTOM, params={}), context
        )

        assert not result.success
        assert "not a spellbook app" in result.stderr

    def test_ensure_server_action_dry_run(self, tmp_path):
        context = self._context(tmp_path, {"app": True})
        context.dry_run = True

        result = swe_plugin.run_spellbook_ensure_server(
            ActionSpec(type=ActionType.CUSTOM, params={}), context
        )

        assert result.success and result.dry_run

    def test_stop_server_action(self, tmp_path, monkeypatch):
        context = self._context(tmp_path, {"app": True})
        monkeypatch.setattr(sb, "stop_server", lambda root, timeout=15.0: True)

        result = swe_plugin.run_spellbook_stop_server(
            ActionSpec(type=ActionType.CUSTOM, params={}), context
        )

        assert result.success
        assert result.data["stopped"] is True

    def test_run_repo_init_passes_spellbook_defaults(self, tmp_path, monkeypatch):
        context = self._context(tmp_path, {"app": True})
        captured = {}
        monkeypatch.setattr(
            ir, "initialize_repo",
            lambda *a, **kw: captured.update(kw) or {"repo_name": "TrustMeBro"},
        )
        action = ActionSpec(type=ActionType.CUSTOM, params={"spellbook": {"ref": "v3"}})

        result = swe_plugin.run_repo_init(action, context)

        assert result.success
        assert captured["spellbook_defaults"] == {"ref": "v3"}
