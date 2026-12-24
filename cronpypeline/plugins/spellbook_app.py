"""Provision Spellbook-framework app targets into the SWE workspace.

A Spellbook app is not a standalone package. It only works when it sits inside a
Spellbook tree at ``apps/<AppName>/``, imports ``helpers.*`` from that tree, and
registers its HTTP endpoints by calling a *running* server's REST API from a
``setup_*.py`` script. This module reproduces that environment per target:

* ``<swe>/spellbook/base`` -- one pinned clone of ValyrianSpellbook plus a venv
  with its requirements installed once. Shared and read-only afterwards.
* ``<swe>/spellbook/<target>`` -- a per-target root built as a symlink farm over
  ``base``, with real ``apps/``, ``configuration/``, ``json/``, ``logs/`` and
  ``data_dir/`` directories, so the temp server never touches the live tree.
* a detached server per target on its own port, kept running so later pipeline
  stages can exercise the app's HTTP endpoints.

The per-target root is what makes parallel spellbook-app targets safe. The
server reads its host and port from ``configuration/spellbook.conf`` and has no
``--port`` flag, so a separate conf file is the only way to run a second
instance. Each root also gets its own trigger store (``json/``), its own
``APPS.app_data_dir`` and its own port, so two targets can never collide.

The app venv is wired to the base install with a ``.pth`` file instead of
environment variables: ``<repo>/.venv/.../site-packages/spellbook.pth`` lists the
base venv's site-packages and the per-target root. That keeps every existing
``.venv/bin/pytest`` style command working unchanged while making
``import helpers`` and ``import apps.<AppName>`` resolve.
"""

from __future__ import annotations

import configparser
import json
import os
import secrets
import shutil
import signal
import socket
import string
import subprocess  # nosec B404 - subprocess is used by design to run git/pip/the spellbook server
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cronpypeline.io_utils import write_json_atomic, write_text_atomic

DEFAULT_REPO = "https://github.com/ValyrianTech/ValyrianSpellbook.git"
DEFAULT_REF = "master"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_BASE_PORT = 42100
DEFAULT_PORT_SPAN = 100
DEFAULT_START_TIMEOUT = 180.0
DEFAULT_INSTALL_TIMEOUT = 300.0
DEFAULT_STOP_TIMEOUT = 15.0

SERVER_FILE = "server.json"
INSTALL_MARKER = ".installed.json"
LOCK_FILE = ".install.lock"
LOCK_TIMEOUT = 3600.0
LOCK_STALE_SECONDS = 3600.0

PING_PATH = "/spellbook/ping"
TRIGGERS_PATH = "/spellbook/triggers"

#: Value written for every credential option of a disabled integration. The
#: generated conf is per-target and never carries real credentials, so these are
#: deliberately empty rather than omitted (Spellbook's config getters require
#: the option to exist).
_NO_CREDENTIAL = ""

#: Top-level entries of the base tree that must be real directories in a
#: per-target root (or are meaningless there) instead of symlinks.
_ROOT_EXCLUDES = frozenset({
    "apps",
    "configuration",
    "json",
    "logs",
    "data_dir",
    ".venv",
    ".git",
    ".installed.json",
    ".install.lock",
    "__pycache__",
})


class SpellbookError(RuntimeError):
    """Base class for Spellbook provisioning failures."""


class SpellbookInstallError(SpellbookError):
    """Raised when an app's install (setup) script fails or registers nothing."""


class SpellbookServerError(SpellbookError):
    """Raised when the per-target Spellbook server cannot be started."""


@dataclass
class SpellbookSpec:
    """Resolved Spellbook settings for one target.

    Built by :meth:`from_config` from the pipeline-level defaults (the ``init``
    action's ``spellbook`` params) merged with the registry entry's ``spellbook``
    block, so a registry entry only has to spell out what differs.

    :ivar app: Whether this target is a Spellbook app at all.
    :ivar install_script: Setup script path relative to the repo root, or None.
    :ivar app_name: Directory name under ``apps/``; defaults to the target name.
    :ivar repo: Git URL of the Spellbook framework.
    :ivar ref: Branch or tag of the framework to pin.
    :ivar python: Interpreter used to create the base venv.
    :ivar port: Fixed server port, or None to auto-allocate.
    :ivar websocket_port: Fixed websocket port, or None to auto-allocate.
    :ivar start_timeout: Seconds to wait for the server to answer its ping.
    :ivar install_timeout: Seconds allowed for the install script.
    :ivar expected_triggers: Trigger ids that must exist after the install.
    :ivar keep_running: Keep the server running after the install.
    :ivar reuse_system_site_packages: Seed the base venv from system packages.
    :ivar base_port: First port tried when auto-allocating.
    :ivar port_span: Number of ports tried when auto-allocating.
    """

    app: bool = False
    install_script: str | None = None
    app_name: str | None = None
    repo: str = DEFAULT_REPO
    ref: str = DEFAULT_REF
    python: str | None = None
    port: int | None = None
    websocket_port: int | None = None
    start_timeout: float = DEFAULT_START_TIMEOUT
    install_timeout: float = DEFAULT_INSTALL_TIMEOUT
    expected_triggers: list[str] = field(default_factory=list)
    keep_running: bool = True
    reuse_system_site_packages: bool = False
    base_port: int = DEFAULT_BASE_PORT
    port_span: int = DEFAULT_PORT_SPAN

    @classmethod
    def from_config(cls, entry: dict[str, Any] | None,
                    defaults: dict[str, Any] | None = None) -> SpellbookSpec | None:
        """Build a spec from a registry entry merged over pipeline defaults.

        :param entry: The target's repos.json entry (may be empty or None).
        :param defaults: Pipeline-level defaults from the init action params.
        :returns: A spec, or None when the target is not a Spellbook app.
        """
        merged: dict[str, Any] = dict(defaults or {})
        merged.update((entry or {}).get("spellbook") or {})
        if not merged.get("app"):
            return None
        known = {f for f in cls.__dataclass_fields__ if f != "app"}
        kwargs = {k: v for k, v in merged.items() if k in known}
        if not kwargs.get("app_name"):
            kwargs["app_name"] = (entry or {}).get("name")
        if kwargs.get("expected_triggers") is None:
            kwargs["expected_triggers"] = []
        return cls(app=True, **kwargs)


def spellbook_dir(repos_dir: Path) -> Path:
    """Return the directory holding the shared base and the per-target roots.

    :param repos_dir: The SWE workspace repos directory.
    :returns: ``<swe>/spellbook``, a sibling of the repos directory.
    """
    return Path(repos_dir).parent / "spellbook"


def base_dir(swe_root: Path) -> Path:
    """Return the shared Spellbook base clone directory.

    :param swe_root: The ``<swe>/spellbook`` directory.
    :returns: ``<swe>/spellbook/base``.
    """
    return Path(swe_root) / "base"


def target_root(swe_root: Path, target: str) -> Path:
    """Return the per-target Spellbook root directory.

    :param swe_root: The ``<swe>/spellbook`` directory.
    :param target: Target name.
    :returns: ``<swe>/spellbook/<target>``.
    """
    return Path(swe_root) / target


def server_url(port: int) -> str:
    """Return the base URL of a per-target Spellbook server.

    :param port: The server's REST API port.
    :returns: ``http://127.0.0.1:<port>``.
    """
    return f"http://{DEFAULT_HOST}:{port}"


def run(cmd: list[str], cwd: str | None = None, check: bool = True,
        timeout: float | None = 600, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    """Run a command, capturing its output.

    Every external command (git clone, venv creation, pip installs, the server)
    runs with a timeout so a stalled network or a hanging resolver cannot block
    the pipeline. ``GIT_TERMINAL_PROMPT`` is forced to ``"0"`` so an unattended
    clone fails fast instead of waiting on an invisible credential prompt.

    :param cmd: The command and arguments to run (list of strings).
    :param cwd: Working directory to run the command in, or None.
    :param check: If True, raise on a non-zero exit code.
    :param timeout: Maximum seconds to wait, or None to wait forever.
    :param env: Extra environment variables for the command.
    :returns: The completed process with captured stdout/stderr.
    :raises SpellbookInstallError: If ``check`` is True and the command fails,
        carrying the tail of the command's stderr (git and pip report the real
        reason there, and ``CalledProcessError`` alone does not).
    :raises subprocess.TimeoutExpired: If the command does not finish in time.
    """
    print(f"$ {' '.join(cmd)}" + (f"  (cwd={cwd})" if cwd else ""))
    full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    try:
        return subprocess.run(  # nosec B603 - arg list, no shell
            cmd, cwd=cwd, check=check, timeout=timeout, env=full_env,
            capture_output=True, text=True,
        )
    except subprocess.TimeoutExpired:
        print(f"ERROR: command timed out after {timeout}s: {' '.join(cmd)}", file=sys.stderr)
        raise
    except subprocess.CalledProcessError as exc:
        detail = _tail_text(exc.stderr or exc.stdout)
        raise SpellbookInstallError(
            f"command failed (exit {exc.returncode}): {' '.join(cmd)}"
            + (f"\n{detail}" if detail else "")
        ) from exc


def run_streaming(cmd: list[str], cwd: str | None = None,
                  timeout: float | None = None,
                  env: dict[str, str] | None = None) -> str:
    """Run a long command, echoing its output live while keeping a tail.

    The clone and the requirements install take minutes and produce hundreds of
    lines. Capturing them silently makes a working install look like a hang, so
    each line is echoed as it arrives (the init action runs synchronously and its
    stdout is what the operator watches) while the last lines are retained for
    the error message.

    :param cmd: The command and arguments to run (list of strings).
    :param cwd: Working directory to run the command in, or None.
    :param timeout: Maximum seconds to wait, or None to wait forever.
    :param env: Extra environment variables for the command.
    :returns: The tail of the command's combined output.
    :raises SpellbookInstallError: If the command fails, carrying the tail.
    :raises subprocess.TimeoutExpired: If the command does not finish in time.
    """
    print(f"$ {' '.join(cmd)}" + (f"  (cwd={cwd})" if cwd else ""), flush=True)
    full_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    proc = subprocess.Popen(  # nosec B603 - arg list, no shell
        cmd, cwd=cwd, env=full_env, text=True, bufsize=1,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    tail: deque[str] = deque(maxlen=40)

    def _pump() -> None:
        """Echo each output line and remember the last few."""
        if proc.stdout is None:
            return
        for line in proc.stdout:
            tail.append(line.rstrip("\n"))
            print(line, end="", flush=True)

    reader = threading.Thread(target=_pump, daemon=True)
    reader.start()
    try:
        code = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        print(f"ERROR: command timed out after {timeout}s: {' '.join(cmd)}", file=sys.stderr)
        raise
    finally:
        reader.join(timeout=10)

    detail = "\n".join(tail)
    if code != 0:
        raise SpellbookInstallError(
            f"command failed (exit {code}): {' '.join(cmd)}"
            + (f"\n{detail}" if detail else "")
        )
    return detail


def _now() -> str:
    """Return the current UTC time as an ISO-8601 string.

    :returns: ISO-8601 timestamp.
    """
    return datetime.now(timezone.utc).isoformat()


def _venv_python(venv: Path) -> Path:
    """Return the interpreter path inside a virtualenv.

    :param venv: The virtualenv directory.
    :returns: ``bin/python``, falling back to the Windows ``Scripts/python.exe``.
    """
    python = Path(venv) / "bin" / "python"
    if not python.exists():
        python = Path(venv) / "Scripts" / "python.exe"
    return python


def _site_packages(venv: Path) -> Path | None:
    """Return the site-packages directory of a virtualenv, if present.

    :param venv: The virtualenv directory.
    :returns: The site-packages path, or None when it cannot be located.
    """
    candidates = sorted(Path(venv).glob("lib/python*/site-packages"))
    candidates += sorted(Path(venv).glob("Lib/site-packages"))
    return candidates[0] if candidates else None


def _tail(path: Path, lines: int = 40) -> str:
    """Return the last ``lines`` lines of a text file.

    :param path: File to read.
    :param lines: Maximum number of trailing lines to return.
    :returns: The trailing text, or an empty string when the file is unreadable.
    """
    try:
        content = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(content.splitlines()[-lines:])


def _tail_text(text: str | None, lines: int = 40) -> str:
    """Return the last ``lines`` lines of a string.

    :param text: The text to trim, or None.
    :param lines: Maximum number of trailing lines to return.
    :returns: The trailing text, or an empty string.
    """
    if not text:
        return ""
    return "\n".join(text.splitlines()[-lines:])


def _lock_is_stale(path: Path) -> bool:
    """Return True when an install lock file is older than the stale threshold.

    :param path: The lock file path.
    :returns: True if the lock can be considered abandoned.
    """
    try:
        return (time.time() - path.stat().st_mtime) > LOCK_STALE_SECONDS
    except OSError:
        return False


@contextmanager
def _install_lock(path: Path, timeout: float = LOCK_TIMEOUT) -> Iterator[None]:
    """Serialise base installs across concurrent targets with a lock file.

    Uses ``O_CREAT | O_EXCL`` so the lock works on every platform without
    ``fcntl``/``msvcrt``. A lock file left behind by a crashed process is
    reclaimed once it is older than :data:`LOCK_STALE_SECONDS`.

    :param path: The lock file path.
    :param timeout: Maximum seconds to wait for the lock.
    :yields: None while the lock is held.
    :raises TimeoutError: If the lock cannot be acquired in time.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    fd = -1
    while True:
        try:
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            break
        except FileExistsError:
            if _lock_is_stale(path):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"timed out waiting for spellbook install lock {path}")
            time.sleep(1.0)
    try:
        os.write(fd, str(os.getpid()).encode())
        yield
    finally:
        os.close(fd)
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _git_sha(repo: Path) -> str | None:
    """Return the checked-out commit of a git repository.

    :param repo: The repository directory.
    :returns: The commit sha, or None when it cannot be determined.
    """
    try:
        proc = run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=False, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() or None


def ensure_base(base: Path, spec: SpellbookSpec) -> dict[str, Any]:
    """Clone and install the pinned Spellbook framework once.

    The clone and the ``pip install -r requirements.txt`` are guarded by a lock
    file so parallel targets wait for a single install instead of racing. A
    matching :data:`INSTALL_MARKER` short-circuits everything on later runs.

    :param base: The shared base directory (``<swe>/spellbook/base``).
    :param spec: The target's Spellbook spec (repo, ref, python).
    :returns: The install marker contents (repo, ref, sha, venv, installed_at).
    :raises SpellbookInstallError: If the clone or pip install fails.
    """
    base = Path(base)
    marker = base / INSTALL_MARKER
    cached = _read_marker(marker, spec)
    if cached is not None:
        return cached

    with _install_lock(base / LOCK_FILE):
        cached = _read_marker(marker, spec)
        if cached is not None:
            return cached

        if not (base / ".git").is_dir():
            base.parent.mkdir(parents=True, exist_ok=True)
            if base.exists():
                shutil.rmtree(base)
            print(f"Cloning Spellbook {spec.repo} ({spec.ref}) into {base} ...", flush=True)
            run_streaming(
                ["git", "clone", "--depth", "1", "--branch", spec.ref, spec.repo, str(base)],
                timeout=1800,
            )

        venv = base / ".venv"
        if not _venv_python(venv).exists():
            cmd = [spec.python or sys.executable, "-m", "venv"]
            if spec.reuse_system_site_packages:
                cmd.append("--system-site-packages")
            cmd.append(str(venv))
            print(f"Creating Spellbook venv at {venv} ...")
            run(cmd, timeout=600)

        requirements = base / "requirements.txt"
        if requirements.is_file():
            python = str(_venv_python(venv))
            print("Installing Spellbook requirements (this can take a while) ...", flush=True)
            run_streaming([python, "-m", "pip", "install", "--progress-bar", "off",
                           "--upgrade", "pip"], timeout=600)
            run_streaming([python, "-m", "pip", "install", "--progress-bar", "off",
                           "-r", str(requirements)], timeout=3600)

        data: dict[str, Any] = {
            "repo": spec.repo,
            "ref": spec.ref,
            "sha": _git_sha(base),
            "venv": str(venv),
            "installed_at": _now(),
        }
        write_json_atomic(marker, data)
        return data


def _read_marker(marker: Path, spec: SpellbookSpec) -> dict[str, Any] | None:
    """Return the install marker when it matches the requested repo and ref.

    :param marker: The marker file path.
    :param spec: The target's Spellbook spec.
    :returns: The marker contents, or None when a (re)install is required.
    """
    if not marker.is_file():
        return None
    try:
        data = json.loads(marker.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("repo") != spec.repo or data.get("ref") != spec.ref:
        return None
    if not _venv_python(Path(str(data.get("venv", "")))).exists():
        return None
    return data


def base_python(base: Path, spec: SpellbookSpec) -> str:
    """Ensure the shared base install exists and return its interpreter path.

    :param base: The shared base directory (``<swe>/spellbook/base``).
    :param spec: The target's Spellbook spec.
    :returns: Path to the base venv's Python interpreter.
    """
    info = ensure_base(base, spec)
    venv = Path(str(info.get("venv") or (Path(base) / ".venv")))
    return str(_venv_python(venv))


def _ensure_symlink(link: Path, target: Path) -> None:
    """Create ``link`` as a symlink to ``target``, replacing a stale symlink.

    A real file or directory already present at ``link`` is left untouched so
    re-provisioning a root never destroys data.

    :param link: The symlink path to create.
    :param target: The symlink target.
    """
    if link.is_symlink():
        if os.readlink(link) == str(target):
            return
        link.unlink()
    elif link.exists():
        return
    os.symlink(str(target), str(link))


def provision_root(root: Path, base: Path, app_name: str, repo_dir: Path) -> None:
    """Build the per-target Spellbook root as a symlink farm over the base.

    ``apps/``, ``configuration/``, ``json/``, ``logs/`` and ``data_dir/`` are
    real directories so the temp server writes only inside the root. Directories
    (``helpers/``, ``data/``, ``trigger/``, ...) are symlinked into the shared
    base, but top-level ``*.py`` files are **copied**: CPython resolves a
    symlinked script when computing ``sys.path[0]``, so a symlinked
    ``spellbookserver.py`` would put the *base* directory first on ``sys.path``,
    making ``helpers`` resolve from the base and pointing the server at the
    base's conf (i.e. the live server's port and trigger store).

    :param root: The per-target root directory.
    :param base: The shared base directory.
    :param app_name: Directory name the app is staged under inside ``apps/``.
    :param repo_dir: The cloned app repository to stage.
    """
    root = Path(root)
    base = Path(base)
    root.mkdir(parents=True, exist_ok=True)

    for entry in sorted(base.iterdir()):
        if entry.name in _ROOT_EXCLUDES:
            continue
        if entry.is_file() and entry.suffix == ".py":
            dest = root / entry.name
            if dest.is_symlink():
                dest.unlink()
            shutil.copy2(entry, dest)
            continue
        _ensure_symlink(root / entry.name, entry)

    apps = root / "apps"
    apps.mkdir(exist_ok=True)
    base_apps = base / "apps"
    if base_apps.is_dir():
        for entry in sorted(base_apps.iterdir()):
            if entry.name == app_name:
                continue
            _ensure_symlink(apps / entry.name, entry)
    _ensure_symlink(apps / app_name, Path(repo_dir).resolve())

    conf_dir = root / "configuration"
    if not conf_dir.is_dir():
        shutil.copytree(base / "configuration", conf_dir)

    for sub in ("public/actions", "public/triggers", "private"):
        (root / "json" / sub).mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(exist_ok=True)
    (root / "data_dir").mkdir(exist_ok=True)


def _random_credential(length: int = 32) -> str:
    """Return a random alphanumeric credential string.

    :param length: Number of characters to generate.
    :returns: A random string of letters and digits.
    """
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def _existing_credentials(conf_path: Path) -> tuple[str, str] | None:
    """Return the Authentication key/secret already present in a conf file.

    :param conf_path: Path of the conf file to read.
    :returns: The (key, secret) pair, or None when absent or incomplete.
    """
    if not conf_path.is_file():
        return None
    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read(conf_path)
        key = parser.get("Authentication", "key")
        secret = parser.get("Authentication", "secret")
    except (configparser.Error, KeyError):
        return None
    if key and secret:
        return key, secret
    return None


def write_conf(root: Path, spec: SpellbookSpec, port: int, websocket_port: int,
               python_exe: str) -> Path:
    """Write the per-target ``configuration/spellbook.conf``.

    The conf is deliberately minimal and side-effect free: transcribe, wallet,
    IPFS, SMTP and SSL are all disabled so the server starts fast and never
    loads a Whisper model, decrypts a wallet, or binds a TLS port.

    The Authentication key/secret are reused from an existing conf when present.
    The server only generates ``json/private/api_keys.json`` when that file is
    missing, so regenerating the credentials on every rewrite would leave the
    conf and the key store out of sync and every signed request would fail with
    "Invalid API key". When no credentials exist yet a fresh pair is generated
    and any stale key store is removed so the server regenerates both together.

    :param root: The per-target root directory.
    :param spec: The target's Spellbook spec.
    :param port: REST API port for this instance.
    :param websocket_port: Websocket port for this instance.
    :param python_exe: Interpreter the setup scripts use to call the CLI.
    :returns: The path of the written conf file.
    """
    path = Path(root) / "configuration" / "spellbook.conf"
    credentials = _existing_credentials(path)
    if credentials is None:
        credentials = (_random_credential(), _random_credential())
        try:
            (Path(root) / "json" / "private" / "api_keys.json").unlink()
        except FileNotFoundError:
            pass

    conf = configparser.ConfigParser(interpolation=None)
    conf["RESTAPI"] = {
        "host": DEFAULT_HOST,
        "port": str(port),
        "notification_email": "",
        "mail_on_exception": "false",
        "python_exe": python_exe,
        "websocket_port": str(websocket_port),
        "allowed_origins": "",
    }
    conf["Authentication"] = {
        "key": credentials[0],
        "secret": credentials[1],
    }
    conf["SMTP"] = {
        "enable_smtp": "false",
        "from_address": "spellbook@localhost",
        "host": _NO_CREDENTIAL,
        "port": "25",
        "user": _NO_CREDENTIAL,
        "password": _NO_CREDENTIAL,
    }
    conf["Wallet"] = {
        "enable_wallet": "false",
        "wallet_dir": str(Path(root) / "wallet"),
        "default_wallet": "hot_wallet",
        "use_testnet": "false",
    }
    conf["Transactions"] = {
        "minimum_output_value": "1000",
        "max_tx_fee_percentage": "0",
    }
    conf["IPFS"] = {
        "enable_ipfs": "false",
        "api_host": DEFAULT_HOST,
        "api_port": "5001",
        "gateway_host": DEFAULT_HOST,
        "gateway_port": "9001",
    }
    conf["APPS"] = {"app_data_dir": str(Path(root) / "data_dir")}
    conf["SSL"] = {
        "enable_ssl": "false",
        "domain_name": "localhost",
        "certificate": "",
        "private_key": "",
        "certificate_chain": "",
    }
    conf["Twitter"] = {
        "enable_twitter": "false",
        "consumer_key": _NO_CREDENTIAL,
        "consumer_secret": _NO_CREDENTIAL,
        "access_token": _NO_CREDENTIAL,
        "access_token_secret": _NO_CREDENTIAL,
        "bearer_token": _NO_CREDENTIAL,
    }
    conf["OpenAI"] = {
        "enable_openai": "false",
        "api_key": _NO_CREDENTIAL,
        "organization": _NO_CREDENTIAL,
    }
    conf["Mastodon"] = {
        "enable_mastodon": "false",
        "client_id": _NO_CREDENTIAL,
        "client_secret": _NO_CREDENTIAL,
        "access_token": _NO_CREDENTIAL,
        "api_base_url": _NO_CREDENTIAL,
    }
    conf["Nostr"] = {"enable_nostr": "false", "nsec": _NO_CREDENTIAL}
    conf["LLMs"] = {
        "default_model": "auto",
        "enable_oobabooga": "false",
        "enable_together_ai": "false",
        "together_ai_bearer_token": _NO_CREDENTIAL,
    }
    conf["Uploads"] = {
        "enable_uploads": "false",
        "uploads_dir": str(Path(root) / "uploads"),
        "max_file_size": "5000000",
        "allowed_extensions": "jpg,jpeg,gif,png",
    }
    conf["Transcribe"] = {
        "enable_transcribe": "false",
        "model_size": "tiny",
        "max_file_size": "5000000",
        "allowed_extensions": "mp3,mp4",
    }

    path = Path(root) / "configuration" / "spellbook.conf"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        conf.write(handle)
    return path


def _port_is_free(port: int) -> bool:
    """Return True when a TCP port can be bound on the loopback interface.

    :param port: The port to probe.
    :returns: True if the port is available.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((DEFAULT_HOST, port))
        except OSError:
            return False
    return True


def _ephemeral_port() -> int:
    """Ask the kernel for a free TCP port.

    :returns: A currently free port number.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind((DEFAULT_HOST, 0))
        return int(sock.getsockname()[1])


def allocate_port(preferred: int | None, base_port: int = DEFAULT_BASE_PORT,
                  span: int = DEFAULT_PORT_SPAN) -> int:
    """Pick a free port, preferring a configured one.

    :param preferred: A configured port that must be used, or None.
    :param base_port: First port of the auto-allocation range.
    :param span: Number of ports in the auto-allocation range.
    :returns: A free port number.
    :raises SpellbookServerError: If the configured port is already in use.
    """
    if preferred:
        if _port_is_free(int(preferred)):
            return int(preferred)
        raise SpellbookServerError(f"configured spellbook port {preferred} is already in use")
    for port in range(int(base_port), int(base_port) + int(span)):
        if _port_is_free(port):
            return port
    return _ephemeral_port()


def ping(port: int, timeout: float = 2.0) -> bool:
    """Return True when the Spellbook server on ``port`` answers its ping route.

    :param port: The server's REST API port.
    :param timeout: Per-request timeout in seconds.
    :returns: True if the server responded with a 2xx status.
    """
    url = f"{server_url(port)}{PING_PATH}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # nosec B310 - loopback URL
            return 200 <= int(response.status) < 300
    except (urllib.error.URLError, OSError, ValueError):
        return False


def list_triggers(port: int, timeout: float = 10.0) -> list[str]:
    """Return the trigger ids registered on the server at ``port``.

    :param port: The server's REST API port.
    :param timeout: Per-request timeout in seconds.
    :returns: The trigger ids, or an empty list when the call fails.
    """
    url = f"{server_url(port)}{TRIGGERS_PATH}"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:  # nosec B310 - loopback URL
            data = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return []
    if isinstance(data, list):
        return [str(item) for item in data]
    return []


def read_server(root: Path) -> dict[str, Any] | None:
    """Return the recorded server state for a per-target root.

    :param root: The per-target root directory.
    :returns: The ``server.json`` contents, or None when absent/unreadable.
    """
    path = Path(root) / SERVER_FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _pid_alive(pid: Any) -> bool:
    """Return True when a process id is still running.

    :param pid: The process id to check.
    :returns: True if the process exists.
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _terminate(pid: int, timeout: float = DEFAULT_STOP_TIMEOUT) -> None:
    """Terminate a process, escalating from SIGTERM to SIGKILL.

    :param pid: The process id to terminate.
    :param timeout: Seconds to wait for a graceful exit before killing.
    """
    try:
        os.kill(pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return
        time.sleep(0.2)
    try:
        os.kill(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def start_server(root: Path, python_exe: str, port: int, websocket_port: int,
                 timeout: float = DEFAULT_START_TIMEOUT) -> dict[str, Any]:
    """Start a detached Spellbook server for a per-target root.

    The server is started in its own session so it survives the cron tick that
    spawned it, with stdout/stderr appended to ``<root>/logs/server.log``.

    :param root: The per-target root directory.
    :param python_exe: Interpreter with the Spellbook requirements installed.
    :param port: REST API port to bind.
    :param websocket_port: Websocket port recorded in the conf.
    :param timeout: Seconds to wait for the server to answer its ping.
    :returns: The recorded server state.
    :raises SpellbookServerError: If the server exits or never becomes ready.
    """
    root = Path(root)
    log_path = root / "logs" / "server.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    print(f"Starting Spellbook server for {root.name} on port {port} ...")
    with open(log_path, "ab") as log:
        proc = subprocess.Popen(  # nosec B603 - arg list, no shell
            [python_exe, str(root / "spellbookserver.py")],
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env={**os.environ, "PYTHONPATH": str(root)},
        )

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise SpellbookServerError(
                f"spellbook server exited with code {proc.returncode}: {_tail(log_path)}"
            )
        if ping(port):
            server: dict[str, Any] = {
                "pid": proc.pid,
                "port": port,
                "websocket_port": websocket_port,
                "python": python_exe,
                "root": str(root),
                "log": str(log_path),
                "started_at": _now(),
            }
            write_json_atomic(root / SERVER_FILE, server)
            return server
        time.sleep(0.5)

    _terminate(proc.pid)
    raise SpellbookServerError(
        f"spellbook server did not become ready within {timeout}s: {_tail(log_path)}"
    )


def stop_server(root: Path, timeout: float = DEFAULT_STOP_TIMEOUT) -> bool:
    """Stop the per-target Spellbook server, if one is recorded.

    :param root: The per-target root directory.
    :param timeout: Seconds to wait for a graceful exit before killing.
    :returns: True if a running server was stopped.
    """
    root = Path(root)
    server = read_server(root)
    stopped = False
    if server:
        pid = server.get("pid")
        if isinstance(pid, int) and _pid_alive(pid):
            print(f"Stopping Spellbook server for {root.name} (pid {pid}) ...")
            _terminate(pid, timeout)
            stopped = True
    try:
        (root / SERVER_FILE).unlink()
    except FileNotFoundError:
        pass
    return stopped


def ensure_server(root: Path, spec: SpellbookSpec, python_exe: str) -> dict[str, Any]:
    """Ensure a per-target Spellbook server is running, starting one if needed.

    Reuses a live server (pid alive *and* ping answering), replaces a stale one,
    and otherwise allocates a port, writes the conf and starts a new server.

    :param root: The per-target root directory.
    :param spec: The target's Spellbook spec.
    :param python_exe: Interpreter with the Spellbook requirements installed.
    :returns: The recorded server state.
    :raises SpellbookServerError: If the server cannot be started.
    """
    root = Path(root)
    server = read_server(root)
    if server and _pid_alive(server.get("pid")) and ping(int(server.get("port", 0))):
        return server
    if server:
        stop_server(root)

    port = allocate_port(spec.port, spec.base_port, spec.port_span)
    websocket_port = spec.websocket_port or allocate_port(None, port + 1, spec.port_span)
    if websocket_port == port:
        websocket_port = _ephemeral_port()
    write_conf(root, spec, port, websocket_port, python_exe)
    return start_server(root, python_exe, port, websocket_port, spec.start_timeout)


def reap_servers(swe_root: Path, valid_targets: set[str] | None = None) -> list[str]:
    """Stop servers whose target no longer exists.

    :param swe_root: The ``<swe>/spellbook`` directory.
    :param valid_targets: Target names that may keep their server, or None to
        keep every server.
    :returns: The names of the targets whose server was stopped.
    """
    swe_root = Path(swe_root)
    if not swe_root.is_dir():
        return []
    stopped: list[str] = []
    for entry in sorted(swe_root.iterdir()):
        if not entry.is_dir() or entry.name == "base":
            continue
        if valid_targets is not None and entry.name in valid_targets:
            continue
        if read_server(entry) is None:
            continue
        if stop_server(entry):
            stopped.append(entry.name)
    return stopped


def run_install_script(root: Path, repo_dir: Path, script: str, python_exe: str,
                       timeout: float = DEFAULT_INSTALL_TIMEOUT) -> dict[str, Any]:
    """Run an app's setup script against the per-target server.

    The script runs with ``cwd=<root>/apps`` because Spellbook resolves trigger
    script paths relative to the apps directory, and with ``PYTHONPATH=<root>``
    so ``helpers.*`` resolves to the per-target tree.

    :param root: The per-target root directory.
    :param repo_dir: The cloned app repository.
    :param script: Setup script path relative to the repo root.
    :param python_exe: Interpreter with the Spellbook requirements installed.
    :param timeout: Seconds allowed for the script.
    :returns: A summary dict with the exit code and captured output.
    :raises SpellbookInstallError: If the script is missing or fails.
    """
    script_path = Path(repo_dir) / script
    if not script_path.is_file():
        raise SpellbookInstallError(f"install script not found: {script_path}")
    print(f"Running Spellbook install script {script} ...")
    proc = run(
        [python_exe, str(script_path)],
        cwd=str(Path(root) / "apps"),
        timeout=timeout,
        check=False,
        env={"PYTHONPATH": str(root)},
    )
    summary = {
        "script": str(script_path),
        "exit_code": proc.returncode,
        "stdout": proc.stdout,
        "stderr": proc.stderr,
    }
    if proc.returncode != 0:
        raise SpellbookInstallError(
            f"install script {script} failed with exit code {proc.returncode}: "
            f"{_tail_text(proc.stderr or proc.stdout)}"
        )
    return summary


def link_venv(venv_dir: Path, base_venv: Path, root: Path) -> Path | None:
    """Wire an app venv to the shared Spellbook install with a ``.pth`` file.

    The ``.pth`` file adds the base venv's site-packages and the per-target root
    to ``sys.path`` for every interpreter invocation of the app venv, so
    ``import helpers`` and ``import apps.<AppName>`` work without environment
    variables and every ``.venv/bin/...`` command keeps working unchanged.

    :param venv_dir: The app's virtualenv directory.
    :param base_venv: The shared Spellbook virtualenv directory.
    :param root: The per-target root directory.
    :returns: The written ``.pth`` path, or None when site-packages is missing.
    """
    site = _site_packages(Path(venv_dir))
    if site is None:
        print(f"WARNING: no site-packages in {venv_dir}; skipping spellbook path wiring",
              file=sys.stderr)
        return None
    lines = [str(Path(root).resolve())]
    base_site = _site_packages(Path(base_venv))
    if base_site is not None:
        lines.insert(0, str(base_site.resolve()))
    pth = site / "spellbook.pth"
    write_text_atomic(pth, "\n".join(lines) + "\n")
    return pth


def _verify_triggers(spec: SpellbookSpec, after: list[str]) -> None:
    """Check that the install registered the triggers it was supposed to.

    :param spec: The target's Spellbook spec.
    :param after: Trigger ids present after the install script ran.
    :raises SpellbookInstallError: If expected triggers are missing or nothing
        was registered at all.
    """
    missing = [trigger for trigger in spec.expected_triggers if trigger not in after]
    if missing:
        raise SpellbookInstallError(
            f"install script did not register expected triggers: {', '.join(missing)}"
        )
    if spec.install_script and not after:
        raise SpellbookInstallError("install script registered no triggers")


def install_app(*, repo_dir: Path, target: str, spec: SpellbookSpec,
                repos_dir: Path, venv_dir: Path) -> dict[str, Any]:
    """Provision a Spellbook app target end to end.

    Ensures the shared base install, builds the per-target root, stages the app
    under ``apps/<AppName>``, wires the app venv, starts (or reuses) the server,
    runs the install script and verifies the registered triggers.

    :param repo_dir: The cloned app repository.
    :param target: Target name (used for the per-target root directory).
    :param spec: The target's Spellbook spec.
    :param repos_dir: The SWE workspace repos directory.
    :param venv_dir: The app's virtualenv directory.
    :returns: A summary dict written to ``.SWE/spellbook_install.json``.
    :raises SpellbookError: If any provisioning step fails.
    """
    swe_root = spellbook_dir(repos_dir)
    base = base_dir(swe_root)
    base_info = ensure_base(base, spec)

    root = target_root(swe_root, target)
    app_name = spec.app_name or target
    provision_root(root, base, app_name, repo_dir)

    base_venv = Path(str(base_info.get("venv") or (base / ".venv")))
    link_venv(venv_dir, base_venv, root)
    python_exe = str(_venv_python(base_venv))

    server = ensure_server(root, spec, python_exe)
    port = int(server.get("port", 0))
    before = list_triggers(port)

    install: dict[str, Any] | None = None
    if spec.install_script:
        install = run_install_script(root, repo_dir, spec.install_script, python_exe,
                                     spec.install_timeout)

    after = list_triggers(port)
    added = [trigger for trigger in after if trigger not in before]
    _verify_triggers(spec, after)

    summary: dict[str, Any] = {
        "target": target,
        "app_name": app_name,
        "root": str(root),
        "base": str(base),
        "base_sha": base_info.get("sha"),
        "base_ref": base_info.get("ref"),
        "port": port,
        "url": server_url(port),
        "server": server,
        "install_script": spec.install_script,
        "install": install,
        "triggers": after,
        "added_triggers": added,
        "installed_at": _now(),
    }
    write_json_atomic(Path(repo_dir) / ".SWE" / "spellbook_install.json", summary)

    if not spec.keep_running:
        stop_server(root)

    return summary
