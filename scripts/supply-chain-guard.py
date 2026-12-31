#!/usr/bin/env python3
"""Fail if Ansible dependencies, GitHub Actions, or container images are unpinned."""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from workflow_pins import check_workflow

ROOT = Path(__file__).resolve().parents[1]
REQUIRED = ["collections/requirements.yml"]
errors: list[str] = []


def fail(path: str, line: int, message: str) -> None:
    errors.append(f"{path}:{line}: {message}")


def tracked() -> list[str]:
    if (ROOT / ".git").exists():
        out = subprocess.check_output(["git", "ls-files", "-z"], cwd=ROOT)
        return [p for p in out.decode().split("\0") if p]
    return sorted(str(p.relative_to(ROOT)) for p in ROOT.rglob("*") if p.is_file())


files = tracked()
texts: dict[str, str] = {}
for relative in files:
    path = ROOT / relative
    if path.is_symlink() or not path.is_file():
        continue
    try:
        texts[relative] = path.read_text()
    except UnicodeDecodeError:
        pass


def fnmatch_renovate(pattern: str, path: str) -> bool:
    if pattern.startswith("/") and pattern.endswith("/"):
        return re.search(pattern[1:-1], path) is not None
    return pattern == path


config = None
for name in ("renovate.json", ".github/renovate.json"):
    if name in texts:
        config = json.loads(texts[name])
        break
if config is None:
    errors.append("renovate.json: missing Renovate configuration")
    config = {}

# Find declared requirement files and any additional files used by install commands.
requirements = set(REQUIRED)
for path, text in texts.items():
    base = os.path.basename(path)
    if re.fullmatch(r"(galaxy|requirements)(\.ansible)?\.ya?ml", base):
        if re.search(r"(?m)^(collections|roles|dependencies):", text):
            requirements.add(path)
    if path.endswith(".md") or path == "scripts/supply-chain-guard.py":
        continue
    logical = text.replace("\\\n", " ")
    for match in re.finditer(
        r"ansible-galaxy\s+(?:(collection|role)\s+)?(?:install|i)\b([^\n]*)",
        logical,
    ):
        args = match.group(2)
        line = logical[: match.start()].count("\n") + 1
        line_start = logical.rfind("\n", 0, match.start()) + 1
        if logical[line_start : match.start()].lstrip().startswith("#"):
            continue
        try:
            tokens = shlex.split(args, comments=True)
        except ValueError:
            tokens = args.split()
        refs: list[str] = []
        direct: list[str] = []
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if token in ("&&", ";", "||", "|"):
                break
            if token in ("-r", "--requirements-file") and i + 1 < len(tokens):
                refs.append(tokens[i + 1])
                i += 2
                continue
            if token.startswith("--requirements-file="):
                refs.append(token.split("=", 1)[1])
            elif token in ("-p", "--collections-path", "--roles-path", "-s", "--server"):
                i += 1
            elif not token.startswith("-"):
                direct.append(token)
            i += 1
        if direct:
            fail(path, line, "direct ansible-galaxy install; use a pinned requirements file")
        for ref in refs:
            if "$" in ref:
                candidates = [
                    item
                    for item in files
                    if os.path.basename(item) == os.path.basename(ref)
                    and item.startswith(os.path.dirname(path) + "/")
                ]
                if not candidates:
                    fail(path, line, f"cannot resolve requirements file {ref}")
                requirements.update(candidates)
            else:
                requirements.add(os.path.normpath(ref))
        if "--no-deps" not in tokens and "-n" not in tokens:
            fail(path, line, "add --no-deps so Ansible cannot fetch undeclared dependencies from Galaxy")


def check_requirements(path: str) -> None:
    if path not in texts:
        fail(path, 1, "required requirements file is missing or untracked")
        return
    text = texts[path]
    section = None
    entries: list[dict[str, str]] = []
    if os.path.basename(path).startswith("galaxy."):
        match = re.search(r"(?m)^dependencies:[ \t]*(.*)$", text)
        if match and match.group(1).strip() not in ("{}", ""):
            fail(path, 1, "unsupported galaxy.yml dependencies")
        elif match and not match.group(1).strip():
            rest = text[match.end() :].splitlines()[1:]
            for line in rest:
                if line.strip() and not line.lstrip().startswith("#"):
                    if line[0].isspace():
                        fail(path, 1, "unsupported galaxy.yml dependencies")
                    break
        return
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped == "---" or stripped.startswith("#"):
            continue
        match = re.fullmatch(r"(collections|roles):(?:\s*\[\])?", line)
        if match:
            section = match.group(1)
            continue
        match = re.fullmatch(r"  - (name|src):\s*(.+)", line)
        if match and section:
            entries.append(
                {
                    "section": section,
                    "line": str(number),
                    match.group(1): match.group(2).strip().strip("\"'"),
                }
            )
            continue
        match = re.fullmatch(r"    (name|src|type|version|scm):\s*(.+)", line)
        if match and entries:
            value = match.group(2).strip()
            quoted = re.match(r"""(["'])(.*?)\1(?:\s+#.*)?$""", value)
            value = quoted.group(2) if quoted else value.split(" #", 1)[0].strip()
            if match.group(1) in entries[-1]:
                fail(path, number, "duplicate field")
            entries[-1][match.group(1)] = value
            continue
        fail(path, number, "unsupported requirements syntax; use the block format for Git-pinned dependencies")

    covered = []
    for manager in config.get("customManagers", []):
        if manager.get("customType") != "regex" or manager.get("depTypeTemplate") != "ansible-git":
            continue
        if not any(fnmatch_renovate(pattern, path) for pattern in manager.get("managerFilePatterns", [])):
            continue
        for pattern in manager.get("matchStrings", []):
            python_pattern = re.sub(r"\(\?<([A-Za-z]\w*)>", r"(?P<\1>", pattern)
            for match in re.finditer(python_pattern, text):
                covered.append(
                    (
                        match,
                        text[: match.start()].count("\n") + 1,
                        text[: match.end()].count("\n") + 1,
                    )
                )

    managers = config.get("enabledManagers")
    if managers is not None and "custom.regex" not in managers:
        fail(path, 1, "Renovate custom.regex manager is disabled")

    ansible_galaxy = config.get("ansible-galaxy", {})
    if ansible_galaxy.get("enabled", True):
        fail(path, 1, "Renovate ansible-galaxy manager must stay disabled")

    for entry in entries:
        number = int(entry["line"])
        if entry["section"] == "collections":
            source = entry.get("name", "")
            kind = entry.get("type")
            field_ok = kind == "git"
        else:
            source = entry.get("src", "")
            field_ok = entry.get("scm", "git") == "git" and "src" in entry
        version = entry.get("version", "")
        source_match = re.fullmatch(r"https://github\.com/([\w.-]+/[\w.-]+)\.git", source)
        if not field_ok or not source_match:
            fail(path, number, "dependency must come directly from an upstream GitHub repository")
        if not re.fullmatch(r"[a-f0-9]{40}", version):
            fail(path, number, "dependency must be pinned to a full 40-character commit SHA")
        hits = [
            item
            for item, start, end in covered
            if start <= number <= end and item.groupdict().get("currentDigest") == version
        ]
        if len(hits) != 1 or (
            source_match and hits[0].groupdict().get("depName") != source_match.group(1)
        ):
            fail(path, number, "Renovate must match this dependency exactly once")


for path in sorted(requirements):
    check_requirements(path)


def scalar(value: str) -> str:
    value = re.split(r"\s+#", value.strip(), maxsplit=1)[0].strip().rstrip(",")
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value


keypat = re.compile(
    r"""^\s*(?:-\s+)?(?:image|image\.params\.image|[A-Za-z0-9_]*_image)\s*[:=]\s*(.*)$"""
)
variables: dict[str, list[str]] = {}


def declarations(text: str):
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = re.match(r"^\s*(?:-\s+)?([A-Za-z0-9_]+|[A-Za-z0-9_.]+)\s*[:=]\s*(.*)$", line)
        if not match:
            continue
        value = match.group(2).strip()
        if value in (">", ">-", "|", "|-"):
            value = next((item.strip() for item in lines[index + 1 :] if item.strip()), "")
        yield index + 1, line, match.group(1), scalar(value)


for path, text in texts.items():
    if path.endswith((".yml", ".yaml", ".j2", ".toml")):
        for _number, _line, key, value in declarations(text):
            variables.setdefault(key, []).append(value)

DIGEST = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:-]*@sha256:[a-f0-9]{64}$")


def image_ok(value: str, depth: int = 0) -> bool:
    if DIGEST.fullmatch(value):
        return True
    if depth > 5:
        return False
    match = re.fullmatch(r"(.*?)\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}(.*)", value)
    if not match:
        return False
    vals = variables.get(match.group(2), [])
    return bool(vals) and all(
        image_ok(match.group(1) + item + match.group(3), depth + 1) for item in vals
    )


for path, text in texts.items():
    if path.endswith(".md"):
        continue
    base = os.path.basename(path)
    if path.startswith(".github/workflows/") or base in ("action.yml", "action.yaml"):
        for number, line in enumerate(text.splitlines(), 1):
            match = re.match(r"^\s*-?\s*uses:\s*(.+)", line)
            if match:
                value = scalar(match.group(1))
                if value.startswith("./"):
                    continue
                if value.startswith("docker://"):
                    if not image_ok(value[len("docker://") :]):
                        fail(path, number, f"container action is not digest pinned: {value}")
                elif not re.fullmatch(r"[\w.-]+/[\w./-]+@[a-f0-9]{40}", value):
                    fail(path, number, f"GitHub Action is not pinned to a commit SHA: {value}")

    if base.startswith(("Dockerfile", "Containerfile")) or base.endswith(
        (".Dockerfile", ".dockerfile")
    ):
        stages = {"scratch"}
        for number, line in enumerate(text.splitlines(), 1):
            match = re.match(
                r"^\s*FROM\s+(?:--platform=\S+\s+)?(\S+)(?:\s+AS\s+(\S+))?",
                line,
                re.I,
            )
            if match:
                image, alias = match.groups()
                if image.lower() not in stages and not DIGEST.fullmatch(image):
                    fail(path, number, f"base image is not digest pinned: {image}")
                if alias:
                    stages.add(alias.lower())

    if path.endswith((".yml", ".yaml", ".j2", ".toml")):
        for number, line, key, value in declarations(text):
            if not keypat.match(line) or not value:
                continue
            if value.lower() in ("true", "false"):
                continue
            if not image_ok(value):
                fail(path, number, f"container image is not digest pinned: {value}")

for workflow_path, workflow_text in texts.items():
    if workflow_path.startswith(".github/workflows/") and workflow_path.endswith((".yml", ".yaml")):
        for problem in check_workflow(workflow_text):
            fail(workflow_path, 1, problem)

if errors:
    print("\n".join(errors), file=sys.stderr)
    sys.exit(1)
print("Supply-chain pinning checks passed.")
