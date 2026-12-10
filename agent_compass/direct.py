"""Explicit Native worktree editing through the official CLI."""

import argparse
import asyncio
from contextlib import contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import time

from .config import add_project_argument, load_settings, require_enabled
from .failures import EMPTY_RESPONSE, INTERRUPTED, failure_code
from .fixture import FIXTURE_MODEL, FixtureFactory, native_environment
from .providers import DEFAULT_DELEGATE, DELEGATE_LABELS
from .providers import DEFAULT_MAIN_PROVIDER, PROVIDER_LABELS, validate_delegate
from .providers.antigravity import AntigravityProvider, AntigravitySingleShot
from .providers.common import Failure, ProviderError
from .providers.copilot import CopilotProvider
from .providers.opencode import OpenCodeProvider, MODEL as OPENCODE_MODEL
from .public_oss import safe_text
from .telemetry import Store, new_id, token_record

SETTINGS = {
    "allowNonWorkspaceAccess": False, "toolPermission": "request-review", "useG1Credits": False,
    "permissions": {"deny": ["command(*)", "mcp(*)", "read_url(*)", "execute_url(*)", "download_url(*)"]},
}
GUIDANCE = (
    "Edit only the approved project in the current directory. Do not inspect unrelated files, "
    "change Git metadata, commit, push, contact external services, or use terminal tools. "
    "Use built-in project file tools. Return a short JSON object with string fields "
    "summary, tests and unresolved. Mark tests not run if you did not verify them.\n\n"
)


def git(root, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return subprocess.run(
        ["git", "--no-pager", "-c", "core.fsmonitor=false", "-C", str(root), *args],
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        check=True, timeout=20,
    ).stdout


@contextmanager
def project_lock(root):
    root = root.resolve(strict=True)
    if Path(os.fsdecode(git(root, "rev-parse", "--show-toplevel").rstrip(b"\n"))) != root:
        raise ValueError("Git作業ツリーのルートを指定してください")
    common = Path(os.fsdecode(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip(b"\n")))
    fd = os.open(common / "agent-compass-direct.lock",
                 os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("ロックファイルの形式が不正です")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("同じGitリポジトリでAgent Compassが実行中です") from None
        yield root
    finally:
        os.close(fd)


def status(root):
    return git(root, "status", "--porcelain=v1", "-z", "--no-renames", "--untracked-files=all",
               "--ignore-submodules=none")


def changes(root, baseline, paths=None):
    result = []
    raw = git(root, "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
              "--numstat", "-z", baseline, "--")
    for entry in raw.split(b"\0"):
        if entry:
            added, removed, path = entry.split(b"\t", 2)
            name = os.fsdecode(path)
            if paths is not None and name not in paths:
                continue
            result.append({"path": name, "added": int(added) if added.isdigit() else None,
                           "removed": int(removed) if removed.isdigit() else None})
    for path in git(root, "ls-files", "--others", "--exclude-standard", "-z").split(b"\0"):
        if path:
            name = os.fsdecode(path)
            if paths is not None and name not in paths:
                continue
            info = (root / name).lstat()
            result.append({"path": name, "added": None, "removed": None,
                           "bytes": info.st_size if stat.S_ISREG(info.st_mode) else None, "untracked": True})
    return result


def file_state(root, name):
    """Compare content and mode without following links outside the worktree."""
    parts = name.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("invalid Git path")
    directory = os.open(root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        info = os.stat(parts[-1], dir_fd=directory, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            return info.st_mode, os.readlink(parts[-1], dir_fd=directory)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("unsupported nonregular worktree entry")
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            current = os.fstat(stream.fileno())
            if not stat.S_ISREG(current.st_mode) or (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                raise ValueError("worktree entry changed during scan")
            return info.st_mode, hashlib.file_digest(stream, "sha256").hexdigest(), info.st_nlink
    except (FileNotFoundError, NotADirectoryError):
        return None
    finally:
        os.close(directory)


def status_snapshot(root, raw, extra=()):
    states = {os.fsdecode(entry[3:]): entry[:2].decode("ascii")
              for entry in raw.split(b"\0") if entry}
    return {name: (states.get(name), file_state(root, name)) for name in states.keys() | set(extra)}


def approved_scope(root, index, before, edit_files):
    if not isinstance(edit_files, (tuple, list)) or not edit_files or len(set(edit_files)) != len(edit_files):
        raise ValueError("許可する既存ファイルを重複なく指定してください")
    tracked = {os.fsdecode(entry.split(b"\t", 1)[1]) for entry in index.split(b"\0") if entry}
    scope = {}
    for name in edit_files:
        safe_text(name, 1024)
        if name not in tracked:
            raise ValueError("委託対象には追跡済みの既存ファイルを指定してください")
        if name in before:
            raise ValueError("委託対象が既存変更と重複しています")
        entry = file_state(root, name)
        if entry is None or not stat.S_ISREG(entry[0]) or entry[2] != 1:
            raise ValueError("委託対象には通常ファイルを指定してください")
        scope[name] = (None, entry)
    return scope


def scoped_changes(root, baseline, before, after, scope):
    changed = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    old_dirty = {name for name, (code, _) in before.items() if code is not None}
    violations = {name: "existing_change_modified" if name in old_dirty else "outside_edit_scope"
                  for name in changed - scope}
    for name in changed & scope:
        old_file, new_file = before[name][1], after[name][1]
        if new_file is None or new_file[0] != old_file[0] or new_file[2] != 1:
            violations[name] = "edit_type_or_mode_changed"
    stats = {row["path"]: row for row in changes(root, baseline, changed - old_dirty)}
    result = []
    for name in sorted(changed):
        row = stats.get(name, {"path": name, "added": None, "removed": None})
        if name in violations:
            row["violation"] = violations[name]
        result.append(row)
    return result, bool(violations)


def summary(reply):
    payload = reply.strip() if isinstance(reply, str) else ""
    lines = payload.splitlines()
    candidate = "\n".join(lines[1:-1]) if (
        len(lines) >= 3 and lines[0].lower() in {"```json", "```"} and lines[-1] == "```"
    ) else payload
    try:
        data = json.loads(candidate)
    except (ValueError, TypeError):
        # A plain-text reply can still provide an unverified short summary.
        data = {"summary": lines[0]} if lines and not payload.startswith(("{", "[", "```")) else {}
    if not isinstance(data, dict):
        data = {}
    result = {}
    for key in ("summary", "tests", "unresolved"):
        value = data.get(key)
        if not isinstance(value, str):
            result[key] = None
            continue
        # Only a short report reaches Codex, never the raw response.
        result[key] = "".join(c for c in value[:800] if c.isprintable() or c in "\n\t").strip() or None
    return result


async def official_edit(root, prompt):
    executable = shutil.which("agy")
    if executable is None or os.geteuid() == 0:
        raise ProviderError(Failure.WORKSPACE)
    env = native_environment()
    await FixtureFactory(0).check_quota(AntigravityProvider(
        (executable, "usage", "--output-format", "json"), cwd=root, env=env))
    common = os.fsdecode(git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").rstrip(b"\n"))
    git_dir = os.fsdecode(git(root, "rev-parse", "--absolute-git-dir").rstrip(b"\n"))
    protected = sorted({str(root / ".git"), common, git_dir})
    if any(any(c in path for c in "*()\n\r") for path in protected):
        raise ProviderError(Failure.WORKSPACE)
    settings = {**SETTINGS, "permissions": {"deny": SETTINGS["permissions"]["deny"] + [
        f"{action}({path})" for path in protected for action in ("read_file", "write_file")
    ]}}
    session = AntigravitySingleShot((
        executable, "--model", FIXTURE_MODEL.name, "--effort", FIXTURE_MODEL.effort,
        "--mode", "accept-edits", "--sandbox", "--output-format", "json",
        "--disable-slash-commands", "--settings=" + json.dumps(settings, separators=(",", ":")),
    ), cwd=root, env=env)
    return await session.turn(prompt)


async def run_edit(root, instruction, store, *, editor=None, run=None, connection=None,
                   allow_dirty=False, edit_files=(), provider=DEFAULT_DELEGATE, main_provider=DEFAULT_MAIN_PROVIDER):
    if provider not in DELEGATE_LABELS:
        raise ValueError("不明な委託先です")
    validate_delegate(main_provider, provider)
    copilot = provider == "copilot"
    opencode = provider == "opencode"
    if (copilot or opencode) and not (allow_dirty and edit_files):
        raise ValueError(f"{DELEGATE_LABELS[provider]}には明示的な編集範囲が必要です")
    safe_text(instruction, 32 * 1024)
    with project_lock(root) as root:
        baseline = git(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip()
        index = git(root, "ls-files", "-v", "--stage", "-z")
        if any(entry[:1] != b"H" for entry in index.split(b"\0") if entry):
            raise ValueError("変更検出を省略するGitインデックス設定があるため、委託を開始しません")
        raw_status = status(root)
        if raw_status and not allow_dirty:
            raise ValueError("未コミット変更または未追跡ファイルがあるため、委託を開始しません")
        if edit_files and not allow_dirty:
            raise ValueError("編集範囲の指定には --allow-dirty が必要です")
        preflight = None
        prompt = GUIDANCE + instruction
        if allow_dirty:
            before = status_snapshot(root, raw_status)
            approved = approved_scope(root, index, before, edit_files)
            scope = set(approved)
            before.update(approved)
            preflight = {
                "head": baseline, "index_sha256": hashlib.sha256(index).hexdigest(),
                "status_sha256": hashlib.sha256(raw_status).hexdigest(),
                "preexisting_paths": sum(code is not None for code, _ in before.values()),
            }
            prompt += "\n\nOnly edit these exact existing paths: " + json.dumps(sorted(scope)) + "."
        started = time.monotonic()
        work = new_id()
        turn = None
        failure = None
        try:
            if copilot:
                turn = await (editor or CopilotProvider().edit)(root, prompt, sorted(scope))
            elif opencode:
                turn = await (editor or OpenCodeProvider().edit)(root, prompt, sorted(scope))
            else:
                turn = await (editor or official_edit)(root, prompt)
            if not turn.response.strip():
                failure = EMPTY_RESPONSE
        except ProviderError as exc:
            failure = failure_code(exc.reason)
        except asyncio.CancelledError:
            failure = INTERRUPTED
            raise
        finally:
            elapsed = time.monotonic() - started
            if copilot:
                tokens = {"source": "copilot_cli_jsonl", "models": turn.model_tokens if turn else {}}
                provider_fields = {"provider": provider, "nano_ai_units": turn.nano_ai_units if turn else None}
                model_fields = {}
            elif opencode:
                tokens = {"source": "opencode_cli_json", "usage": turn.tokens if turn else None}
                provider_fields = {"provider": provider, "execution_tool": "opencode",
                                   "provider_model": OPENCODE_MODEL, "cost": turn.cost if turn else None,
                                   "quota_remaining": None, "quota_reset_at": None,
                                   "cli_version": turn.cli_version if turn else None}
                model_fields = {"model": OPENCODE_MODEL}
            else:
                tokens = token_record(turn.delta if turn else None, "antigravity_json")
                provider_fields = {}
                model_fields = {"model": FIXTURE_MODEL.name, "effort": FIXTURE_MODEL.effort}
            head_changed = None
            files = None
            index_changed = None
            scope_violation = None
            try:
                head_changed = git(root, "rev-parse", "--verify", "HEAD").decode("ascii").strip() != baseline
                index_changed = git(root, "ls-files", "-v", "--stage", "-z") != index
                if allow_dirty:
                    after = status_snapshot(root, status(root), scope)
                    files, scope_violation = scoped_changes(root, baseline, before, after, scope)
                else:
                    files = changes(root, baseline)
            except (OSError, ValueError, subprocess.SubprocessError):
                failure = failure or "changes_unavailable"
            if head_changed:
                failure = failure or "head_changed"
            if index_changed:
                failure = failure or "index_changed"
            if scope_violation:
                failure = failure or "scope_violation"
            if turn is None:
                failure = failure_code(failure)
            store.append(run or work, connection or work, None, work, "native_direct", {
                "elapsed_seconds": elapsed, "elapsed_evidence": "measured", "tokens": tokens,
                "failure": failure, "main_provider": main_provider, "changed_files": len(files) if files is not None else None,
                "head_changed": head_changed, "index_changed": index_changed,
                **({"preflight": preflight, "scope_violation": scope_violation} if allow_dirty else {}),
                **model_fields, **provider_fields,
            })
        report = summary(turn.response if turn else None)
        return {"success": failure is None, "failure": failure, "work_id": work, "baseline": baseline,
                "report_untrusted": True, "head_changed": head_changed, "index_changed": index_changed,
                **({"scope_violation": scope_violation} if allow_dirty else {}),
                "changes": files[:50] if files is not None else None,
                "changed_file_count": len(files) if files is not None else None,
                "changes_truncated": len(files) > 50 if files is not None else None,
                "summary": report["summary"], "tests": {"report": report["tests"],
                "source": f"{provider}_self_report" if report["tests"] else "unavailable"},
                "unresolved": report["unresolved"], "elapsed_seconds": elapsed, "tokens": tokens, **provider_fields}


def command(argv):
    parser = argparse.ArgumentParser(prog="agent-compass direct", description="利用者が承認した作業ツリーを指定のProviderに編集委託")
    parser.add_argument("--provider", choices=DELEGATE_LABELS, default=DEFAULT_DELEGATE, help="委託先（既定: antigravity）")
    parser.add_argument("--main-provider", choices=PROVIDER_LABELS)
    add_project_argument(parser)
    parser.add_argument("--project", required=True, type=Path, help="対象のGit作業ツリー")
    parser.add_argument("--db", required=True, type=Path, help="計測DBのパス（作業ツリーの外）")
    parser.add_argument("--allow-project-edit", action="store_true", help="承認済みの作業ツリーの編集を許可")
    parser.add_argument("--allow-dirty", action="store_true", help="編集範囲を指定して既存変更のある作業ツリーを許可")
    parser.add_argument("--edit-file", action="append", default=[], help="編集を許可する相対パス。複数回指定可能")
    parser.add_argument("instruction", help="利用者が承認した編集指示")
    args = parser.parse_args(argv)
    if not args.allow_project_edit:
        parser.error("--allow-project-edit が必要です")
    if args.allow_dirty != bool(args.edit_file):
        parser.error("--allow-dirty と --edit-file を同時に指定してください")
    root = args.project.resolve()
    if args.db.resolve().is_relative_to(root):
        parser.error("計測DBは作業ツリーの外を指定してください")
    store = None
    try:
        settings = load_settings(args.config_project or root, main_provider=args.main_provider)
        validate_delegate(settings.main_provider, args.provider)
        require_enabled(args.provider, settings.disabled_delegates)
        store = Store(args.db)
        result = asyncio.run(run_edit(root, args.instruction, store,
                                      allow_dirty=args.allow_dirty, edit_files=args.edit_file,
                                      provider=args.provider, main_provider=settings.main_provider))
    except ValueError as exc:
        parser.exit(1, f"直接委託を開始または完了できません: {exc}\n")
    except (OSError, subprocess.SubprocessError):
        parser.exit(1, "Git作業ツリーまたは計測DBを確認できません\n")
    finally:
        if store is not None:
            store.close()
    print(json.dumps(result, ensure_ascii=True))
    return int(not result["success"])
