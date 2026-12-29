"""Append validated release cases and open an idempotent corpus PR."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

from history_ci import SHA, append_cases


def run(
    *command: str, cwd: Path, check: bool = True
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command, cwd=cwd, check=check, capture_output=True, text=True
        )
    except subprocess.CalledProcessError as error:
        print(error.stderr, file=sys.stderr)
        raise


def publish(
    source: Path,
    checkout: Path,
    *,
    version: str,
    revision: str,
    repository: str,
    run_url: str,
) -> None:
    if not SHA.fullmatch(revision):
        raise ValueError("Expected a full SDK source commit")
    branch = f"python-histories/{version}"
    run("git", "check-ref-format", "--branch", branch, cwd=checkout)
    remote = run(
        "git",
        "ls-remote",
        "--exit-code",
        "--heads",
        "origin",
        branch,
        cwd=checkout,
        check=False,
    )
    if remote.returncode == 0:
        run("git", "fetch", "origin", branch, cwd=checkout)
        run("git", "switch", "-c", branch, "FETCH_HEAD", cwd=checkout)
    elif remote.returncode == 2:
        run("git", "switch", "-c", branch, cwd=checkout)
    else:
        raise RuntimeError(remote.stderr)
    append_cases(source, checkout / "python", version, revision)
    # All fresh cases may already be represented by an older SDK version.
    run("git", "add", "--", "python", cwd=checkout)
    changed = run("git", "diff", "--cached", "--quiet", cwd=checkout, check=False)
    if changed.returncode == 1:
        run("git", "config", "user.name", "github-actions[bot]", cwd=checkout)
        run(
            "git",
            "config",
            "user.email",
            "41898282+github-actions[bot]@users.noreply.github.com",
            cwd=checkout,
        )
        run(
            "git",
            "commit",
            "-m",
            f"Add Python {version} replay histories",
            cwd=checkout,
        )
        # The App token remains in GH_TOKEN, not in a remote URL or Git config.
        run(
            "git",
            "-c",
            "credential.helper=",
            "-c",
            "credential.helper=!gh auth git-credential",
            "push",
            "--set-upstream",
            "origin",
            branch,
            cwd=checkout,
        )
    elif changed.returncode:
        raise RuntimeError(changed.stderr)
    existing = json.loads(
        run(
            "gh",
            "pr",
            "list",
            "--repo",
            repository,
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "url",
            cwd=checkout,
        ).stdout
    )
    if existing:
        print(existing[0]["url"])
        return
    # A rerun after merge needs neither another commit nor another PR.
    difference = run(
        "git",
        "diff",
        "--quiet",
        "origin/main",
        "HEAD",
        "--",
        f"python/{version}",
        cwd=checkout,
        check=False,
    )
    if difference.returncode == 0:
        print("Release histories are already represented on main.")
        return
    if difference.returncode != 1:
        raise RuntimeError(difference.stderr)
    result = run(
        "gh",
        "pr",
        "create",
        "--repo",
        repository,
        "--base",
        "main",
        "--head",
        branch,
        "--title",
        f"Add Python {version} replay histories",
        "--body",
        f"Add histories generated and replay-validated with the verified Python "
        f"{version} release wheel at SDK commit `{revision}`.\n\n"
        f"Source run: {run_url}\n\n"
        "After merging, manually open an sdk-python PR updating "
        "`.github/history-corpus-revision` to the merged corpus commit.",
        cwd=checkout,
    )
    print(result.stdout)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--checkout", type=Path, required=True)
    parser.add_argument("--version", required=True)
    parser.add_argument("--source-revision", required=True)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--run-url", required=True)
    args = parser.parse_args()
    publish(
        args.source,
        args.checkout,
        version=args.version,
        revision=args.source_revision,
        repository=args.repository,
        run_url=args.run_url,
    )


if __name__ == "__main__":
    main()
