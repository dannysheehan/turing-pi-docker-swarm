#!/usr/bin/env python3
"""Bind a clean, Git-pinned installation to its inputs and installed content."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile

import yaml

REQUIREMENTS = Path("collections/requirements.yml")
INSTALLED = Path("collections/ansible_collections")
RECEIPT = Path(".ansible/collection-install.json")


def fingerprint(root):
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if "__pycache__" in relative.parts:
            continue
        if path.is_symlink():
            content = b"link:" + bytes(path.readlink())
        elif path.is_file():
            content = b"file:" + path.read_bytes()
        else:
            continue
        digest.update(bytes(relative) + b"\0" + hashlib.sha256(content).digest())
    return digest.hexdigest()


def inspect_tree(root):
    if root.is_symlink() or not root.is_dir():
        sys.exit("Missing or redirected collection directory. Run make setup.")
    text = REQUIREMENTS.read_text()
    pairs = re.findall(
        r"# collection: (\w+\.\w+)\n  - name: .*\n    type: git\n"
        r'    version: "[a-f0-9]{40}" # tag=(\S+)', text
    )
    if not pairs or len(pairs) != len(yaml.safe_load(text)["collections"]):
        sys.exit("Invalid collection pins")
    for name, version in pairs:
        namespace, module = name.split(".")
        manifest = root / namespace / module / "MANIFEST.json"
        if not manifest.is_file():
            sys.exit(f"Missing {name}. Run make setup.")
        info = json.loads(manifest.read_text())["collection_info"]
        if (info["namespace"], info["name"], info["version"]) != (namespace, module, version):
            sys.exit(f"Expected {name} {version}")
    return {"requirements": hashlib.sha256(text.encode()).hexdigest(), "tree": fingerprint(root)}


def install():
    # Force a new Git build even if the same version is visible in another path.
    galaxy = str(Path(sys.executable).with_name("ansible-galaxy"))
    RECEIPT.parent.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=INSTALLED.parent) as tmp:
        subprocess.run(
            [galaxy, "collection", "install", "--force", "--no-deps",
             "-r", str(REQUIREMENTS), "-p", tmp],
            check=True,
        )
        fresh = Path(tmp) / "ansible_collections"
        receipt = inspect_tree(fresh)
        if INSTALLED.is_symlink():
            sys.exit("Refusing to replace a redirected installation")
        previous = Path(tmp) / "previous"
        if INSTALLED.exists():
            INSTALLED.rename(previous)
        try:
            fresh.rename(INSTALLED)
        except OSError:
            if previous.exists():
                previous.rename(INSTALLED)
            raise
        RECEIPT.write_text(json.dumps(receipt))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install", action="store_true")
    if parser.parse_args().install:
        install()
    if not RECEIPT.is_file() or json.loads(RECEIPT.read_text()) != inspect_tree(INSTALLED):
        sys.exit("Collection pins or installed contents changed. Run make setup.")
