#!/usr/bin/env python3
"""brieflow_env_file.py — create and validate analysis/.env for LLM annotation.

Creates <analysis-dir>/.env with mode 0600, ensures .env is git-ignored in the
screen repository, and validates that the provider API key for a given model is
present and non-placeholder — without ever printing or returning the secret.

CLI:
  brieflow_env_file.py init  --analysis-dir <dir> [--model <model>]
  brieflow_env_file.py check --analysis-dir <dir> [--model <model>]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path

#: Model-name prefix -> environment variable holding the provider API key.
PROVIDER_KEY_ENV: dict[str, str] = {
    "claude": "ANTHROPIC_API_KEY",
    "gpt": "OPENAI_API_KEY",
    "o1": "OPENAI_API_KEY",
    "o3": "OPENAI_API_KEY",
    "o4": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
}

_PLACEHOLDER_PATTERNS = (
    re.compile(r"^your[_-]?.*key", re.IGNORECASE),
    re.compile(r"^<.*>$"),
    re.compile(r"^(changeme|placeholder|replace[_-]?me|xxx+|todo|none|null)$", re.IGNORECASE),
)

_ENV_TEMPLATE = """# Provider API keys for brieflow's mozzarellm cluster annotation stage.
# Permissions are restricted to owner-only (0600); this file is git-ignored.
# Uncomment and set the key matching MOZZARELLM_MODEL in 7_analyze.py:
# ANTHROPIC_API_KEY=
# OPENAI_API_KEY=
# GEMINI_API_KEY=
"""


def provider_env_var(model: str | None) -> str:
    """Return the provider API-key env var name for a model identifier."""
    low = str(model or "claude-sonnet-5").strip().lower()
    for prefix, env_var in PROVIDER_KEY_ENV.items():
        if low.startswith(prefix):
            return env_var
    return "ANTHROPIC_API_KEY"


def _find_repo_root(analysis_dir: Path) -> Path:
    """Locate the enclosing git repository root, falling back to analysis_dir.parent."""
    cur = analysis_dir.resolve()
    for cand in (cur, *cur.parents):
        if (cand / ".git").exists():
            return cand
    return cur.parent if cur.name == "analysis" else cur


def _ensure_gitignored(repo_root: Path) -> bool:
    """Ensure .env is listed in <repo_root>/.gitignore. Returns True if already or newly ignored."""
    gi = repo_root / ".gitignore"
    try:
        lines = gi.read_text(encoding="utf-8").splitlines() if gi.exists() else []
    except OSError:
        return False
    stripped = {ln.strip() for ln in lines}
    if ".env" in stripped or "**/.env" in stripped or "analysis/.env" in stripped:
        return True
    try:
        prefix = "\n" if lines and lines[-1] != "" else ""
        with open(gi, "a", encoding="utf-8") as fh:
            fh.write(f"{prefix}# Provider API keys (created by brieflow-auto)\n.env\n")
        return True
    except OSError:
        return False


def _is_gitignored(repo_root: Path) -> bool:
    gi = repo_root / ".gitignore"
    if not gi.is_file():
        return False
    try:
        stripped = {ln.strip() for ln in gi.read_text(encoding="utf-8").splitlines()}
    except OSError:
        return False
    return bool(stripped & {".env", "**/.env", "analysis/.env"})


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Parse KEY=VALUE pairs from a .env file without expanding or printing secrets."""
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    try:
        text = env_path.read_text(encoding="utf-8")
    except OSError:
        return values
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1].strip()
        if key:
            values[key] = val
    return values


def _looks_valid_key(val: str | None) -> tuple[bool, str]:
    if not val or not val.strip():
        return False, "empty"
    v = val.strip()
    if any(p.search(v) for p in _PLACEHOLDER_PATTERNS):
        return False, "placeholder value"
    if len(v) < 12 or any(ch.isspace() for ch in v):
        return False, "invalid format"
    return True, "ok"


def ensure_env_file(analysis_dir: str | Path, *, repo_root: Path | None = None) -> dict:
    """Create <analysis_dir>/.env (mode 0600) if absent and ensure .env is git-ignored.

    Existing .env contents are never overwritten; overly permissive permissions are
    tightened to 0600.
    """
    ad = Path(analysis_dir).resolve()
    ad.mkdir(parents=True, exist_ok=True)
    env_path = ad / ".env"
    created = False
    if not env_path.exists():
        fd = os.open(env_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            os.write(fd, _ENV_TEMPLATE.encode("utf-8"))
        finally:
            os.close(fd)
        created = True
    try:
        os.chmod(env_path, 0o600)
        mode_ok = (stat.S_IMODE(env_path.stat().st_mode) & 0o077) == 0
    except OSError:
        mode_ok = False
    root = Path(repo_root).resolve() if repo_root else _find_repo_root(ad)
    gitignored = _ensure_gitignored(root)
    return {
        "env_path": str(env_path),
        "created": created,
        "mode_ok": mode_ok,
        "gitignored": gitignored,
    }


def check_api_key(
    analysis_dir: str | Path,
    model: str | None = "claude-sonnet-5",
    *,
    repo_root: Path | None = None,
) -> dict:
    """Verify the provider API key for ``model`` is present and valid without printing it.

    Checks <analysis_dir>/.env first, then the process environment. Never returns or
    logs the secret value itself.
    """
    ad = Path(analysis_dir).resolve()
    env_path = ad / ".env"
    env_var = provider_env_var(model)
    root = Path(repo_root).resolve() if repo_root else _find_repo_root(ad)
    gitignored = _is_gitignored(root)
    mode_ok = False
    if env_path.is_file():
        try:
            mode_ok = (stat.S_IMODE(env_path.stat().st_mode) & 0o077) == 0
        except OSError:
            mode_ok = False

    parsed = _parse_env_file(env_path)
    source: str | None = None
    raw_val: str | None = None
    if env_var in parsed and parsed[env_var]:
        source = "env_file"
        raw_val = parsed[env_var]
    elif os.environ.get(env_var):
        source = "environ"
        raw_val = os.environ.get(env_var)

    ok, detail = _looks_valid_key(raw_val)
    if ok:
        reason = f"{env_var} present in {source}"
    elif not env_path.is_file() and source is None:
        reason = f"{env_var} not set and {env_path} does not exist"
    else:
        reason = f"{env_var} missing or invalid ({detail}) in {env_path}"

    return {
        "ok": ok,
        "env_var": env_var,
        "source": source,
        "env_path": str(env_path),
        "env_exists": env_path.is_file(),
        "mode_ok": mode_ok,
        "gitignored": gitignored,
        "reason": reason,
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("init", "check"):
        s = sub.add_parser(name)
        s.add_argument("--analysis-dir", type=Path, required=True)
        s.add_argument("--model", default="claude-sonnet-5")
    args = p.parse_args(argv)
    if args.cmd == "init":
        info = ensure_env_file(args.analysis_dir)
        status = check_api_key(args.analysis_dir, model=args.model)
        print(json.dumps({**info, "key_check": status}, indent=2))
        return 0
    status = check_api_key(args.analysis_dir, model=args.model)
    print(json.dumps(status, indent=2))
    return 0 if status["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
