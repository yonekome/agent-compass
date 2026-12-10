"""Preview and switch pinned Agent Compass runtimes for local Codex projects."""

import argparse
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib


def config_info(path, server):
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    config = data["mcp_servers"][server]
    runtime = config["env"]["PYTHONPATH"] if isinstance(config.get("env"), dict) else None
    if runtime is None:
        raise ValueError("MCP server must define env.PYTHONPATH")
    return config, Path(runtime)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE)


def resolve_commit(repo, revision):
    return git(repo, "rev-parse", "--verify", "--end-of-options", f"{revision}^{{commit}}").decode().strip()


def package_archive(repo, commit):
    return tarfile.open(fileobj=io.BytesIO(git(repo, "archive", commit, "agent_compass")))


def matches(repo, commit, actual):
    with package_archive(repo, commit) as archive:
        expected = {}
        for entry in archive:
            if entry.isdir():
                continue
            if not entry.isfile():
                return False
            with archive.extractfile(entry) as stream:
                expected[entry.name] = stream.read()
    return bool(expected) and actual == expected


def version(runtime, repo=None):
    marker = runtime / ".agent-compass-version"
    try:
        marked = marker.read_text().strip() if marker.exists() else None
        if repo is None:
            return marked or "unknown"
        package = runtime / "agent_compass"
        if runtime.is_symlink() or package.is_symlink() or not package.is_dir():
            return "unknown"
        actual = {}
        for item in package.rglob("*"):
            if item.is_symlink():
                return "unknown"
            if item.is_dir():
                continue
            if not item.is_file():
                return "unknown"
            relative = item.relative_to(runtime)
            if relative.parent.name == "__pycache__" and item.suffix == ".pyc":
                continue
            actual[relative.as_posix()] = item.read_bytes()

        # The old directory name is a hint for commits that share package contents.
        hint = re.fullmatch(r"runtime-([0-9a-f]{7,64})", runtime.name)
        if marked or hint:
            try:
                candidate = resolve_commit(repo, marked or hint[1])
                if matches(repo, candidate, actual):
                    return candidate
            except subprocess.CalledProcessError:
                pass
            if marked:
                return "unknown"
        candidates = []
        for commit in git(repo, "log", "--all", "--format=%H", "--", "agent_compass").decode().splitlines():
            if matches(repo, commit, actual):
                candidates.append(commit)
        if len(candidates) == 1:
            return candidates[0]
    except (OSError, ValueError, subprocess.SubprocessError, tarfile.TarError):
        pass
    return "unknown"


def plan(project, server, commit, *, state_dir=None, config_path=None, repo=None):
    project = Path(project).resolve()
    config_path = Path(config_path).resolve() if config_path else project / ".codex/config.toml"
    config, current = config_info(config_path, server)
    state = Path(state_dir or Path.home() / ".local/state/agent-compass/runtimes").resolve()
    repo = Path(repo or Path.cwd()).resolve()
    target_commit = resolve_commit(repo, commit)
    target = state / target_commit
    current_version = version(current, repo)
    return {
        "project": str(project), "config": str(config_path), "server": server,
        "current_runtime": str(current), "current_version": current_version,
        "requested_commit": commit, "target_version": target_commit, "target_runtime": str(target),
        "target_exists": target.exists(), "database": next(
            (arg for arg in config.get("args", []) if arg.endswith(".sqlite")), None),
        "enabled_tools": config.get("enabled_tools"),
        "analyze_approval": config.get("tools", {}).get("analyze", {}).get("approval_mode"),
        "apply_required": current_version not in ("unknown", target_commit),
    }


def extract(repo, commit, destination):
    with package_archive(repo, commit) as bundle:
        if any(not (item.isfile() or item.isdir()) for item in bundle.getmembers()):
            raise ValueError("runtime archive contains a non-regular entry")
        bundle.extractall(destination, filter="data")
    (destination / ".agent-compass-version").write_text(commit + "\n")
    for item in destination.rglob("*"):
        item.chmod(item.stat().st_mode & ~0o222)
    destination.chmod(0o555)


def switch(config_path, server, current_runtime, target_runtime):
    text = config_path.read_text(encoding="utf-8")
    expected = tomllib.loads(text)
    env = expected["mcp_servers"][server]["env"]
    if env["PYTHONPATH"] != str(current_runtime):
        raise ValueError("PYTHONPATH changed since planning")
    env["PYTHONPATH"] = str(target_runtime)
    replacement = json.dumps(str(target_runtime), ensure_ascii=False)
    updated = None
    for quoted in (json.dumps(str(current_runtime), ensure_ascii=False), f"'{current_runtime}'"):
        for match in re.finditer(re.escape(quoted), text):
            candidate = text[:match.start()] + replacement + text[match.end():]
            if tomllib.loads(candidate) == expected:
                updated = candidate
                break
        if updated is not None:
            break
    if updated is None:
        raise ValueError("cannot update the selected PYTHONPATH safely")
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=config_path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(updated)
    try:
        if config_path.read_text(encoding="utf-8") != text:
            raise ValueError("configuration changed during update")
        os.chmod(temp, config_path.stat().st_mode & 0o777)
        os.replace(temp, config_path)
    finally:
        temp.unlink(missing_ok=True)


def apply(project, server, commit, *, repo=None, state_dir=None, config_path=None):
    repo = Path(repo or Path.cwd()).resolve()
    details = plan(project, server, commit, state_dir=state_dir, config_path=config_path, repo=repo)
    commit = details["target_version"]
    if details["current_version"] == "unknown":
        raise ValueError("current runtime version is unknown; configuration was not changed")
    if details["current_version"] == commit:
        return {**details, "result": "already_current"}
    target = Path(details["target_runtime"])
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not target.exists():
        staging = Path(tempfile.mkdtemp(prefix=f".{commit}.", dir=target.parent))
        try:
            extract(repo, commit, staging)
            os.replace(staging, target)
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            raise
    if version(target, repo) != commit:
        raise ValueError("target runtime contents do not match the requested commit")
    switch(Path(details["config"]), server, details["current_runtime"], target)
    return {**details, "result": "updated", "current_version": commit}


def status(project, server, *, config_path=None, repo=None):
    project = Path(project).resolve()
    config_path = Path(config_path).resolve() if config_path else project / ".codex/config.toml"
    config, runtime = config_info(config_path, server)
    return {"project": str(project), "config": str(config_path), "server": server, "runtime": str(runtime),
            "version": version(runtime, repo), "enabled_tools": config.get("enabled_tools"),
            "session_restart_required": True,
            "note": "新しいMCPセッションへの反映は次回起動後に確認してください。"}


def command(argv):
    parser = argparse.ArgumentParser(prog="agent-compass deploy", description="実行用固定コピーを確認・更新する")
    commands = parser.add_subparsers(dest="action", required=True)
    for action, label in (("install", "指定版への更新"), ("rollback", "以前の版に戻す")):
        child = commands.add_parser(action, help=label, description=label + "。既定では変更内容だけを表示します。")
        child.add_argument("project", type=Path, help="対象プロジェクトのディレクトリ")
        child.add_argument("--server", required=True, help="MCPサーバー名")
        child.add_argument("--commit", required=True, help="更新先のGitコミット")
        child.add_argument("--repo", type=Path, default=Path.cwd(), help="Agent CompassのGit作業ツリー")
        child.add_argument("--state-dir", type=Path, help="固定コピーの保存先を指定")
        child.add_argument("--config", type=Path, help="使用するMCP設定ファイルを指定")
        child.add_argument("--apply", action="store_true", help="表示した更新計画を適用")
    check = commands.add_parser("status", help="導入済みの版と設定を確認")
    check.add_argument("project", type=Path, help="対象プロジェクトのディレクトリ")
    check.add_argument("--server", required=True, help="MCPサーバー名")
    check.add_argument("--config", type=Path, help="使用するMCP設定ファイルを指定")
    check.add_argument("--repo", type=Path, default=Path.cwd(), help="Agent CompassのGit作業ツリー")
    args = parser.parse_args(argv)
    try:
        if args.action == "status":
            result = status(args.project, args.server, config_path=args.config, repo=args.repo)
        elif not args.apply:
            result = plan(args.project, args.server, args.commit, state_dir=args.state_dir,
                          config_path=args.config, repo=args.repo)
        else:
            result = apply(args.project, args.server, args.commit, repo=args.repo, state_dir=args.state_dir,
                           config_path=args.config)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError, tomllib.TOMLDecodeError) as exc:
        parser.error(f"更新を確認できません: {exc}")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0
