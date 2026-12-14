"""SWE issue store plugin — markdown files with YAML frontmatter.

Issues are stored as individual .md files in .SWE/issues/ with YAML frontmatter
containing metadata fields (id, source, type, status, attempts, etc.) and a
markdown body with the issue description.

This module uses a simple built-in frontmatter parser (no external YAML dependency).
"""

import argparse
import os
import re
import sys
import time
import warnings
from dataclasses import dataclass
from dataclasses import field as dc_field
from pathlib import Path
from typing import Any

from cronpypeline.io_utils import write_text_atomic

# ─── Frontmatter parsing/serialization ──────────────────────────────────────


def _split_list_items(inner: str) -> list[str]:
    """Split a list's inner text on commas, respecting quotes.

    Single-quoted items may contain doubled single quotes (``''``) to
    represent a literal single quote; such pairs are preserved in the
    returned token so that :func:`_parse_value` can unescape them.

    :param inner: The text between the enclosing ``[`` and ``]``.
    :returns: List of raw (un-stripped) item strings.
    """
    items: list[str] = []
    current: list[str] = []
    quote: str | None = None
    i = 0
    while i < len(inner):
        ch = inner[i]
        if quote is None:
            if ch in ("'", '"'):
                quote = ch
                current.append(ch)
            elif ch == ",":
                items.append("".join(current))
                current = []
            else:
                current.append(ch)
        else:
            current.append(ch)
            if ch == quote:
                if quote == "'" and i + 1 < len(inner) and inner[i + 1] == "'":
                    current.append("'")
                    i += 1
                else:
                    quote = None
        i += 1
    items.append("".join(current))
    return items


def _parse_value(raw: str) -> Any:
    """Parse a single YAML-like scalar value.

    :param raw: Raw string value to parse.
    :returns: Parsed value (bool, null, int, float, list, or string).
    """
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        inner = raw[1:-1]
        if raw[0] == "'":
            inner = inner.replace("''", "'")
        return inner
    if raw.startswith("[") and raw.endswith("]"):
        inner = raw[1:-1].strip()
        if not inner:
            return []
        return [_parse_value(v.strip()) for v in _split_list_items(inner)]
    if raw.lower() in ("true", "yes"):
        return True
    if raw.lower() in ("false", "no"):
        return False
    if raw.lower() in ("null", "none", "~"):
        return None
    try:
        return int(raw)
    except ValueError:
        pass
    try:
        return float(raw)
    except ValueError:
        pass
    return raw


def parse_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """Parse YAML frontmatter from a markdown string.

    :param text: Markdown text potentially starting with ``---`` frontmatter.
    :returns: Tuple of (frontmatter_dict, body_text).
    """
    if not text.startswith("---"):
        return {}, text

    lines = text.split("\n")
    # First line is ---
    end_idx = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break

    if end_idx is None:
        return {}, text

    fm_lines = lines[1:end_idx]
    body = "\n".join(lines[end_idx + 1:])

    fm: dict[str, Any] = {}
    for line in fm_lines:
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key = key.strip()
        value = value.strip()
        if key in fm:
            warnings.warn(
                f"Duplicate key in frontmatter ignored: {key!r}",
                UserWarning,
                stacklevel=2,
            )
            continue
        # If value starts with a quote, find the matching closing quote
        # to handle values containing colons (e.g., "Fix: Login bug")
        if len(value) >= 2 and value[0] in ("'", '"'):
            quote = value[0]
            if value[-1] == quote:
                close = value.rfind(quote)
            else:
                close = value.find(quote, 1)
            if close != -1:
                trailing = value[close + 1:]
                if trailing.strip():
                    warnings.warn(
                        f"Content after closing quote in frontmatter value for key {key!r} is ignored: {trailing!r}",
                        UserWarning,
                        stacklevel=2,
                    )
                value = value[:close + 1]
        fm[key] = _parse_value(value)

    return fm, body


def _needs_quoting(value: str) -> bool:
    """Return True if a string would be re-parsed as a non-string scalar.

    :param value: String value to inspect.
    :returns: True if the value looks like a bool, null, int, float, or list.
    """
    s = value.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return True
    if s.startswith("[") and s.endswith("]"):
        return True
    if s.lower() in ("true", "yes", "false", "no"):
        return True
    if s.lower() in ("null", "none", "~"):
        return True
    try:
        int(s)
        return True
    except ValueError:
        pass
    try:
        float(s)
        return True
    except ValueError:
        pass
    return False


def _serialize_list_element(value: Any) -> str:
    """Serialize a list element, quoting strings the parser would split.

    String elements containing commas, brackets, quote characters, or
    leading/trailing whitespace are single-quoted with embedded single
    quotes doubled so that they survive a round-trip through
    :func:`_parse_value`.

    :param value: List element to serialize.
    :returns: YAML-like string representation of the element.
    """
    s = _serialize_value(value)
    if isinstance(value, str) and (
        any(c in value for c in ",[]'\"") or value != value.strip()
    ):
        return "'" + value.replace("'", "''") + "'"
    return s


def _serialize_value(value: Any) -> str:
    """Serialize a value to YAML-like scalar format.

    :param value: Value to serialize (list, bool, float, str, etc.).
    :returns: YAML-like string representation.
    :raises ValueError: If a string value contains newlines.
    """
    if isinstance(value, list):
        return "[" + ", ".join(_serialize_list_element(v) for v in value) + "]"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return str(value)
    if value is None:
        return "null"
    if isinstance(value, str):
        if "\n" in value or "\r" in value:
            raise ValueError(f"frontmatter value must not contain newlines: {value!r}")
        if _needs_quoting(value):
            s = value.strip()
            if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
                if s[0] == "'":
                    return '"' + value + '"'
                return "'" + value + "'"
            return "'" + value + "'"
        return value
    return str(value)


def serialize_frontmatter(fm: dict[str, Any]) -> str:
    """Serialize a dict to YAML-like frontmatter text (without --- delimiters).

    :param fm: Frontmatter dict to serialize.
    :returns: YAML-like text string.
    """
    lines = []
    for key, value in fm.items():
        if isinstance(key, str) and ("\n" in key or "\r" in key):
            raise ValueError(f"frontmatter key must not contain newlines: {key!r}")
        lines.append(f"{key}: {_serialize_value(value)}")
    return "\n".join(lines) + "\n"


# ─── Issue dataclass ────────────────────────────────────────────────────────


@dataclass
class Issue:
    """A single issue from the SWE issue store.

    :ivar id: Issue identifier.
    :ivar status: Issue status (e.g. ``"open"``, ``"fixed"``, ``"rejected"``).
    :ivar source: Source of the issue (e.g. ``"github"``, ``"manual"``).
    :ivar type: Issue type (e.g. ``"bug"``, ``"feature"``).
    :ivar attempts: Number of processing attempts.
    :ivar hivemind_score: Optional hivemind score.
    :ivar rank: Optional ranking.
    :ivar repo: Optional repository path.
    :ivar labels: List of labels.
    :ivar github_number: Optional GitHub issue number.
    :ivar github_url: Optional GitHub issue URL.
    :ivar created_at: Optional creation timestamp.
    :ivar body: Markdown body text of the issue.
    """

    id: Any
    status: str = "open"
    source: str | None = None
    type: str | None = None
    attempts: int = 0
    hivemind_score: float | None = None
    rank: int | None = None
    repo: str | None = None
    labels: list[str] = dc_field(default_factory=list)
    github_number: int | None = None
    github_url: str | None = None
    created_at: str | None = None
    body: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Serialize the issue to a dict (excluding None optional fields).

        :returns: Dict with issue fields, omitting optional fields that are None.
        """
        d: dict[str, Any] = {
            "id": self.id,
            "status": self.status,
            "attempts": self.attempts,
            "labels": self.labels,
            "body": self.body,
        }
        if self.source is not None:
            d["source"] = self.source
        if self.type is not None:
            d["type"] = self.type
        if self.hivemind_score is not None:
            d["hivemind_score"] = self.hivemind_score
        if self.rank is not None:
            d["rank"] = self.rank
        if self.repo is not None:
            d["repo"] = self.repo
        if self.github_number is not None:
            d["github_number"] = self.github_number
        if self.github_url is not None:
            d["github_url"] = self.github_url
        if self.created_at is not None:
            d["created_at"] = self.created_at
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Issue":
        """Create an Issue from a dict.

        :param d: Dictionary with issue fields.
        :returns: An :class:`Issue` instance.
        """
        return cls(
            id=d.get("id"),
            status=d.get("status", "open"),
            source=d.get("source"),
            type=d.get("type"),
            attempts=d.get("attempts", 0),
            hivemind_score=d.get("hivemind_score"),
            rank=d.get("rank"),
            repo=d.get("repo"),
            labels=d.get("labels", []),
            github_number=d.get("github_number"),
            github_url=d.get("github_url"),
            created_at=d.get("created_at"),
            body=d.get("body", ""),
        )


# ─── Issue store operations ─────────────────────────────────────────────────


def _issues_dir(target_dir: Path | str | None = None) -> Path:
    """Return the path to the issues directory for a target.

    :param target_dir: Target directory containing the ``.SWE/issues/`` folder.
    :returns: Path to the issues directory.
    :raises ValueError: If ``target_dir`` is None.
    """
    if target_dir is None:
        raise ValueError("target_dir is required")
    return Path(target_dir) / ".SWE" / "issues"


def _read_issue_file(path: Path) -> Issue | None:
    """Read a single issue file and parse frontmatter.

    :param path: Path to the issue ``.md`` file.
    :returns: An :class:`Issue` instance parsed from the file, or None if the
        file cannot be read (missing permissions, non-UTF-8 bytes, etc.).
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    fm, body = parse_frontmatter(text)
    fm["body"] = body
    return Issue.from_dict(fm)


def _serialize_issue(issue: Issue) -> str:
    """Serialize an issue to a full markdown document with frontmatter.

    :param issue: Issue instance to serialize.
    :returns: The full markdown document string (``---`` frontmatter
        delimiters followed by the body).
    """
    fm = issue.to_dict()
    body = fm.pop("body", "")
    fm_text = serialize_frontmatter(fm)
    return f"---\n{fm_text}---\n{body}"


def _write_issue_file(path: Path, issue: Issue) -> None:
    """Write an issue to a file with frontmatter.

    :param path: Path to write the issue ``.md`` file to.
    :param issue: Issue instance to serialize.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    write_text_atomic(path, _serialize_issue(issue))


def load_issues(target_dir: Path | str | None = None) -> list[Issue]:
    """Load all issues from ``.SWE/issues/*.md``.

    :param target_dir: Target directory containing the ``.SWE/issues/`` folder.
    :returns: List of :class:`Issue` objects.
    """
    issues_path = _issues_dir(target_dir)
    if not issues_path.exists():
        return []
    issues = []
    for path in sorted(issues_path.glob("*.md")):
        issue = _read_issue_file(path)
        if issue is None or issue.id is None:
            continue
        issues.append(issue)
    return issues


def get_issue(target_dir: Path | str | None = None, issue_id: Any = None) -> Issue | None:
    """Get a single issue by id.

    :param target_dir: Target directory containing the ``.SWE/issues/`` folder.
    :param issue_id: Issue identifier to look up.
    :returns: The matching :class:`Issue`, or None if not found.
    """
    issues = load_issues(target_dir)
    for issue in issues:
        if issue.id == issue_id:
            return issue
    return None


def set_issue_status(target_dir: Path | str | None = None, issue_id: Any = None, status: str = "open") -> bool:
    """Update an issue's status field.

    :param target_dir: Target directory containing the ``.SWE/issues/`` folder.
    :param issue_id: Issue identifier to update.
    :param status: New status value.
    :returns: True if updated, False if issue not found.
    """
    issues_path = _issues_dir(target_dir)
    if not issues_path.exists():
        return False
    for path in issues_path.glob("*.md"):
        issue = _read_issue_file(path)
        if issue is None:
            continue
        if issue.id == issue_id:
            issue.status = status
            _write_issue_file(path, issue)
            return True
    return False


def issue_filename(issue_id: Any) -> str:
    """Return a safe filename (without ``.md`` extension) for an issue id.

    :param issue_id: Issue identifier to sanitize.
    :returns: Safe filename string, or ``"issue"`` if sanitization yields empty.
    """
    s = str(issue_id)
    if ".." in s:
        raise ValueError(f"Issue id contains '..': {issue_id!r}")
    safe_id = re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-")
    if not safe_id:
        safe_id = "issue"
    return safe_id


def create_issue(target_dir: Path | str | None = None, issue_data: dict[str, Any] | None = None, body: str = "") -> Issue:
    """Create a new issue .md file with frontmatter.

    :param target_dir: Target directory containing the ``.SWE/issues/`` folder.
    :param issue_data: Dict with issue fields (id, status, source, etc.).
    :param body: Markdown body text for the issue.
    :returns: The created :class:`Issue` instance.
    """
    if issue_data is None:
        issue_data = {}
    issue = Issue.from_dict(issue_data)
    issue.body = body
    safe_id = issue_filename(issue.id)
    issues_dir = _issues_dir(target_dir)
    filename = f"{safe_id}.md"
    path = (issues_dir / filename).resolve()
    if not path.is_relative_to(issues_dir.resolve()):
        raise ValueError(f"Issue path escapes issues directory: {filename}")
    path.parent.mkdir(parents=True, exist_ok=True)
    content = _serialize_issue(issue)
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        existing = _read_issue_file(path)
        # A concurrent process may have claimed the filename but not yet
        # finished writing it; the file briefly reads as empty (id is None).
        # Poll briefly (10 x 10 ms = ~0.1 s) so a poisoned filename doesn't
        # stall every tick.
        for _ in range(10):
            if existing is None or existing.id is not None:
                break
            time.sleep(0.01)
            existing = _read_issue_file(path)
        # After the bounded wait, a file that is still unreadable (existing is
        # None) or persistently id-less (existing.id is None) cannot be verified
        # as belonging to this issue, so refuse to overwrite either way.
        if existing is None or existing.id is None:
            raise ValueError(
                f"Cannot read existing issue file {filename!r} to verify id ownership; refusing to overwrite."
            )
        if existing.id != issue.id:
            raise ValueError(
                f"Issue id {issue.id!r} sanitizes to filename {filename!r}, which is "
                f"already used by issue id {existing.id!r}; refusing to overwrite "
                "existing issue."
            )
        # Same id: the pre-existing file belongs to this issue. Overwrite it with
        # the freshly serialized content (new status/body/metadata) so callers can
        # re-queue work under the same id. The O_EXCL claim failed because the file
        # already exists, so a plain atomic write is appropriate here.
        write_text_atomic(path, content)
        return issue
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        # The filename is claimed exclusively via O_EXCL, so a leftover partial
        # file would permanently poison it for every future create_issue() call
        # (they would hit FileExistsError and read back an empty/truncated file).
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        raise
    return issue


def finalize_issue_outcome(target_dir: Path | str | None = None, issue_id: Any = None, outcome: str = "") -> bool:
    """Set final status and increment attempts counter.

    :param target_dir: Target directory containing the ``.SWE/issues/`` folder.
    :param issue_id: Issue identifier to finalize.
    :param outcome: Final status value (e.g. ``"fixed"``, ``"rejected"``).
    :returns: True if finalized, False if issue not found.
    """
    issues_path = _issues_dir(target_dir)
    if not issues_path.exists():
        return False
    for path in issues_path.glob("*.md"):
        issue = _read_issue_file(path)
        if issue is None:
            continue
        if issue.id == issue_id:
            issue.status = outcome
            issue.attempts += 1
            _write_issue_file(path, issue)
            return True
    return False


# ─── CLI ─────────────────────────────────────────────────────────────────────


def _slugify(text: str) -> str:
    """Lowercase, collapse non-alphanumerics to single hyphens, strip ends.

    :param text: Text to slugify.
    :returns: Slug string suitable for use as an issue id or filename.
    """
    return re.sub(r"[^a-zA-Z0-9]+", "-", text.strip().lower()).strip("-")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for filing issues from agent review findings.

    Usage::

        python3 -m cronpypeline.plugins.issue_store file <repo_name> \\
            --type <bug|enhancement|refactor> --title "<title>" \\
            --body-file /tmp/swe_finding.md

    The target directory is assumed to be the current working directory
    (agents ``cd`` into the repo before running this command).

    :param argv: Optional argument list (defaults to ``sys.argv[1:]``).
    :returns: Exit code (0 on success, 1 on error).
    """
    parser = argparse.ArgumentParser(
        prog="issue_store",
        description="SWE issue store CLI — file issues from agent findings.",
    )
    subparsers = parser.add_subparsers(dest="command")

    file_parser = subparsers.add_parser("file", help="File a new issue")
    file_parser.add_argument("repo_name", help="Repository name")
    file_parser.add_argument(
        "--type", dest="issue_type",
        choices=["bug", "enhancement", "refactor"],
        default="bug",
        help="Issue type (default: bug)",
    )
    file_parser.add_argument("--title", required=True, help="Issue title")
    file_parser.add_argument(
        "--body-file", dest="body_file", required=True,
        help="Path to a file containing the issue body (markdown)",
    )

    args = parser.parse_args(argv)

    if args.command == "file":
        body_path = Path(args.body_file)
        if not body_path.exists():
            print(f"error: body file not found: {body_path}", file=sys.stderr)
            return 1
        body = body_path.read_text()

        issue_id = _slugify(args.title)
        if not issue_id:
            print("error: title produces empty slug", file=sys.stderr)
            return 1

        # Resolve target directory from repo_name via the SWE workspace.
        # Falls back to CWD if the workspace dir doesn't exist (backward compat).
        from cronpypeline.plugins.swe_plugin import SWE_WORKSPACE_DIR
        workspace_repo = SWE_WORKSPACE_DIR / "repos" / args.repo_name
        target_dir = workspace_repo if workspace_repo.is_dir() else Path.cwd()
        existing = get_issue(target_dir, issue_id)
        if existing is not None:
            print(f"issue already exists: {issue_id} (status: {existing.status})")
            return 0

        issue = create_issue(
            target_dir,
            issue_data={
                "id": issue_id,
                "status": "open",
                "source": "review",
                "type": args.issue_type,
                "attempts": 0,
                "repo": args.repo_name,
                "labels": [],
            },
            body=body,
        )
        print(f"filed issue: {issue.id} ({issue.type}) -> .SWE/issues/{issue.id}.md")
        return 0

    parser.print_help()
    return 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
