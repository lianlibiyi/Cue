"""Fail releases with common accidental local data or credential inclusions."""

import re
import subprocess
import sys
from pathlib import Path

root = Path(__file__).resolve().parent.parent
files = subprocess.check_output(["git", "ls-files", "-z"], cwd=root).decode().split("\0")
forbidden = re.compile(
    r"(?:/Users/[^/\s]+/|-----BEGIN (?:RSA |OPENSSH )?PRIVATE KEY-----|gh[pousr]_[A-Za-z0-9]{30,})"
)
errors = []
for name in filter(None, files):
    path = root / name
    if path.suffix in {".db", ".sqlite", ".key", ".log", ".env"} or path.name in {
        "admin.token",
        "master.key",
    }:
        errors.append(name + ": local state file")
    if path.name == "audit_release.py":
        continue
    text = path.read_text(errors="replace")
    if forbidden.search(text):
        errors.append(name + ": possible local path or credential")
# Version strings must stay in sync across package metadata and install scripts.
version_match = re.search(r'^version\s*=\s*"([^"]+)"', (root / "pyproject.toml").read_text(encoding="utf-8"), re.M)
package_match = re.search(r'__version__\s*=\s*"([^"]+)"', (root / "cinebridge/__init__.py").read_text(encoding="utf-8"))
sh_match = re.search(r'TARGET_VERSION="([^"]+)"', (root / "scripts/install.sh").read_text(encoding="utf-8"))
ps_match = re.search(r'\$TargetVersion\s*=\s*"([^"]+)"', (root / "scripts/install.ps1").read_text(encoding="utf-8"))
versions = {
    "pyproject.toml": version_match.group(1) if version_match else "",
    "cinebridge/__init__.py": package_match.group(1) if package_match else "",
    "scripts/install.sh": sh_match.group(1) if sh_match else "",
    "scripts/install.ps1": ps_match.group(1) if ps_match else "",
}
if len(set(versions.values())) != 1 or not next(iter(versions.values())):
    errors.append("version mismatch across files: " + ", ".join(f"{k}={v or '?'}" for k, v in versions.items()))
if not files or files == [""]:
    errors.append("No tracked files to audit; stage the intended release first.")
if errors:
    print("\n".join(errors), file=sys.stderr)
    raise SystemExit(1)
print("Release file audit passed:", len(list(filter(None, files))), "tracked files")
