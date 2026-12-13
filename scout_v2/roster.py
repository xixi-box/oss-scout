"""Shared repository boundary for issue and PR automation."""

import json
import tomllib
from pathlib import Path


def repo_key(repo: str) -> str:
    key = repo.strip().lower()
    # GitHub moved the repository without changing its repository ID.
    return "prefecthq/fastmcp" if key == "jlowin/fastmcp" else key


def _worker_repos() -> dict:
    config = Path(__file__).resolve().parents[1] / "cloudflare/wrangler.toml"
    with config.open("rb") as source:
        return tomllib.load(source)["vars"]


def monitored_repo(repo: str) -> bool:
    variables = _worker_repos()
    # PR tracking includes honorary repositories paused for new issue discovery.
    repos = variables.get("TRACKED_REPOS", variables["REPOS"])
    return repo_key(repo) in {repo_key(name) for name in repos.split(",")}


def paused_repos(root: Path) -> set[str]:
    try:
        return set(json.loads((root / "state/repo_participation.json").read_text(encoding="utf-8")))
    except FileNotFoundError:
        return set()


def save_paused_repos(root: Path, paused: set[str]) -> None:
    from .state_store import atomic_json_write

    if paused_repos(root) != paused:
        atomic_json_write(root / "state/repo_participation.json", sorted(paused), backup=False)


def scans_issues(repo: str, root: Path | None = None) -> bool:
    key = repo_key(repo)
    return (key in {repo_key(name) for name in _worker_repos()["REPOS"].split(",")}
            and (root is None or key not in paused_repos(root)))
