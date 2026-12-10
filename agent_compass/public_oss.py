"""Prepare and review public OSS bundles locally. No VM transport is exposed."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit
import re
import subprocess
import sys
import tempfile
import unicodedata

from .vm import MAX_FILES, MAX_MATERIAL, MAX_PROMPT, validate_materials

URL = re.compile(r"https://[A-Za-z0-9][A-Za-z0-9.-]+(?:/[A-Za-z0-9_.-]+)+")
FORGES = {"github.com", "gitlab.com", "codeberg.org"}
OID = re.compile(r"[0-9a-f]{40}")
PATH = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*")
DOMAIN = b"agent-compass-public-oss-v1\0"


def safe_text(value, limit):
    if (not isinstance(value, str) or not value.strip() or len(value.encode()) > limit
            or any(c not in "\n\t" and unicodedata.category(c).startswith("C") for c in value)):
        raise ValueError("expected reviewable UTF-8 text without control characters")
    return value


def validate_source(url, commit, paths):
    if (not URL.fullmatch(url) or urlsplit(url).netloc not in FORGES or any(p in (".", "..") for p in url.split("/")[3:])
            or not OID.fullmatch(commit) or not 1 <= len(paths) <= MAX_FILES):
        raise ValueError("expected anonymous HTTPS URL, full commit SHA and explicit files")
    for path in paths:
        if not PATH.fullmatch(path) or any(p in (".", "..") for p in path.split("/")):
            raise ValueError("invalid Git path")
    names = [PurePosixPath(p).name for p in paths]
    if len(names) != len(set(names)):
        raise ValueError("selected files must have unique basenames")


def fetch(url, commit, paths, prompt):
    validate_source(url, commit, paths)
    safe_text(prompt, MAX_PROMPT)
    with tempfile.TemporaryDirectory(prefix="compass-public-git-") as directory:
        env = {"PATH": "/usr/bin:/bin", "HOME": directory, "XDG_CONFIG_HOME": directory,
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
               "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https"}

        def git(*args):
            return subprocess.run(
                ["/usr/bin/git", "-c", "credential.helper=", "-c", "http.followRedirects=false",
                 "-c", "http.sslVerify=true", "-c", "core.hooksPath=/dev/null", *args],
                cwd=directory, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, check=True, timeout=60,
            ).stdout

        git("init", "--bare", "--quiet")
        git("fetch", "--no-tags", "--depth=1", "--no-recurse-submodules", url, commit)
        if git("cat-file", "-t", commit).strip() != b"commit":
            raise ValueError("requested object is not a commit")
        files = []
        remaining = MAX_MATERIAL
        for path in paths:
            record = git("ls-tree", "-z", commit, "--", path)
            metadata, separator, name = record.partition(b"\t")
            if not separator or name != path.encode() + b"\0":
                raise ValueError("path not found in pinned tree")
            mode, kind, oid = metadata.decode("ascii").split()
            if mode not in {"100644", "100755"} or kind != "blob":
                raise ValueError("only regular Git blobs are accepted")
            size = int(git("cat-file", "-s", oid))
            if not 0 < size <= remaining:
                raise ValueError("material exceeds VM budget")
            data = git("cat-file", "blob", oid)
            if len(data) != size:
                raise ValueError("blob size mismatch")
            remaining -= size
            files.append({"path": path, "text": safe_text(data.decode("utf-8"), MAX_MATERIAL)})
    bundle = {"scope": "public-oss", "url": url, "commit": commit, "prompt": prompt, "files": files}
    digest(bundle)
    return bundle


def digest(bundle):
    if set(bundle) != {"scope", "url", "commit", "prompt", "files"} or bundle["scope"] != "public-oss":
        raise ValueError("wrong approval scope")
    files = bundle["files"]
    if not isinstance(files, list) or any(set(f) != {"path", "text"} for f in files):
        raise ValueError("invalid file list")
    validate_source(bundle["url"], bundle["commit"], [f["path"] for f in files])
    safe_text(bundle["prompt"], MAX_PROMPT)
    validate_materials([(PurePosixPath(f["path"]).name, safe_text(f["text"], MAX_MATERIAL).encode())
                        for f in files])
    return approval_digest(DOMAIN, bundle)


def approval_digest(domain, payload):
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(domain + data).hexdigest()


def verified_bundle(path, approval_path):
    bundle = json.loads(path.read_text(encoding="utf-8"))
    if approval_path.read_text(encoding="ascii").strip() != digest(bundle):
        raise ValueError("public OSS approval mismatch")
    return bundle


def preview(bundle):
    print(f"{bundle['url']} @ {bundle['commit']}")
    for f in bundle["files"]:
        data = f["text"].encode()
        print(f"--- {f['path']} ({len(data)} bytes, SHA256 {hashlib.sha256(data).hexdigest()}) ---")
        print(f["text"])
    print("--- PROMPT ---")
    print(bundle["prompt"])


def write_private(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600),
                   "w", encoding="utf-8") as output:
        output.write(data)


def main():
    parser = argparse.ArgumentParser(description="公開OSS資料のローカル準備・承認。VM送信は無効。")
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("prepare")
    prepare.add_argument("url")
    prepare.add_argument("commit")
    prepare.add_argument("bundle", type=Path)
    prepare.add_argument("--prompt", type=Path, required=True)
    prepare.add_argument("paths", nargs="+")
    for command in ("approve", "check"):
        p = commands.add_parser(command)
        p.add_argument("bundle", type=Path)
        p.add_argument("approval", type=Path)
    args = parser.parse_args()
    try:
        if args.command == "prepare":
            bundle = fetch(args.url, args.commit, args.paths, args.prompt.read_bytes().decode("utf-8"))
            write_private(args.bundle, json.dumps(bundle, ensure_ascii=False))
        elif args.command == "approve":
            bundle = json.loads(args.bundle.read_text(encoding="utf-8"))
            checksum = digest(bundle)
            if not sys.stdout.isatty():
                raise ValueError("approval requires an interactive preview terminal")
            with open("/dev/tty", "r", encoding="utf-8") as terminal:
                preview(bundle)
                print("公開済みで秘密情報を含まないことを確認し、承認する場合は以下のSHA256を入力してください。")
                print(checksum, flush=True)
                if terminal.readline().strip() != checksum:
                    raise ValueError("approval declined")
            write_private(args.approval, checksum + "\n")
        else:
            verified_bundle(args.bundle, args.approval)
            print("公開OSS承認の一致を確認しました。VM送信は無効です。")
    except (OSError, ValueError, TypeError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"公開OSS処理を中止しました ({type(exc).__name__})\n")


if __name__ == "__main__":
    main()
