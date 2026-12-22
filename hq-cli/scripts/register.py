#!/usr/bin/env python3
"""Register the current committed GitHub checkout on a provisioned HQ Oracle host."""
import argparse
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE if Path(__file__).name == "register.py" else HERE.parent/"lib/hq-cli/registration"
STATE = Path.home()/".local/state/hq-cli"

# Arguments are validated before crossing the SSH command boundary.
REMOTE = r'''
set -euo pipefail
cd "$HOME/hq-cli"
repo=$1
project=$2
mode=$3
state="$HOME/.local/state/hq-projects/$project/state"
clone="$state/repos/$project"
[[ ! -e "$HOME/.local/state/hq-cli/launch/$project" ]] || {
  echo "Existing primary project. Use its saved SSH alias with init." >&2; exit 1;
}
for script in setup-oracle backup-timer archive-timer; do test -f "scripts/$script.sh"; done
grep -q 'hq-projects/' scripts/backup-timer.sh
grep -q 'hq-projects/' scripts/archive-timer.sh
if [[ -e $clone ]]; then
  if [[ $mode == write ]]; then
    expected="git@github.com:$repo.git"
    push="$expected"
  else
    expected="https://github.com/$repo.git"
    push="$state/review.git"
  fi
  [[ $(git -C "$clone" remote get-url origin) == "$expected" &&
     $(git -C "$clone" remote get-url --push origin) == "$push" ]] || {
    echo "Oracle project already uses another repository or publication mode" >&2; exit 1;
  }
fi
if [[ $mode == write ]]; then
  [[ $(gh api "repos/$repo" --jq .default_branch) == main ]] &&
  [[ $(gh api "repos/$repo/branches/main/protection" --jq '
    .required_pull_request_reviews != null and .enforce_admins.enabled == true and
    .allow_force_pushes.enabled == false and .allow_deletions.enabled == false') == true ]] || {
    echo "Write mode requires protected main with mandatory PRs, including admins, and no force pushes or deletion." >&2; exit 1;
  }
  bash scripts/setup-oracle.sh "$repo" "$project"
else
  bash scripts/setup-oracle.sh "$repo" "$project" --local-review
fi
test -x "$state/launch/$project"
bash scripts/backup-timer.sh "$project"
bash scripts/archive-timer.sh "$project"
'''

def git(*args, optional=False):
    p = subprocess.run(["git", *args], text=True, stdout=subprocess.PIPE)
    if optional and p.returncode == 1:
        return ""
    p.check_returncode()
    return p.stdout.rstrip("\n")


def origin(url):
    m = re.fullmatch(r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
                     r"([a-zA-Z0-9][a-zA-Z0-9-]*/[a-zA-Z0-9_.-]+)", url)
    if not m or m[1].removesuffix(".git").split("/")[1] in ("", ".", ".."):
        raise ValueError("Expected a GitHub origin using HTTPS or SSH")
    return m[1].removesuffix(".git")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", nargs="?", help="unique HQ name")
    parser.add_argument("--list", action="store_true", help="show registered projects")
    parser.add_argument("--oracle", type=IPv4Address, help="Oracle IPv4 address")
    parser.add_argument("--write", action="store_true", help="grant a GitHub deploy key after checking main protection")
    parser.add_argument("--laptop", action="store_true", help="also install WSL worker services")
    parser.add_argument("--apply", action="store_true", help="perform setup (default is an offline preview)")
    a = parser.parse_args()
    if os.getenv("HQ_MAIL"):
        parser.error("Use a human terminal")
    adapter = HERE.parent/"mcp" if SCRIPTS == HERE else SCRIPTS
    sys.path.insert(0, str(adapter))
    from server import Projects
    registry = Projects("hq-cli", Path(os.environ.get("HQ_HOME", STATE)).absolute())
    if a.list:
        if a.project or a.oracle or a.apply or a.write or a.laptop:
            parser.error("--list takes no other options")
        print(registry.call("projects", {}))
        return
    if not a.oracle or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,79}", a.project or ""):
        parser.error("Supply PROJECT (up to 80 safe characters) and --oracle IP")
    if Path(os.environ.get("HQ_HOME", STATE)).absolute() != STATE:
        parser.error("Oracle services use the default HQ_HOME")
    for key in ("HQ_PROJECT", "HQ_CONNECT"):
        os.environ.pop(key, None)
    root = Path(git("rev-parse", "--show-toplevel")).resolve()
    git("rev-parse", "--verify", "HEAD^{commit}")
    repo = origin(git("remote", "get-url", "origin"))
    alias = f"hq-{a.project}-{str(a.oracle).replace('.', '-')}-human"
    if git("config", "--local", "--get", "hq.project", optional=True) not in ("", a.project):
        parser.error("This clone is registered under another name")
    if git("config", "--local", "--get", "hq.connect", optional=True) not in ("", alias):
        parser.error("This clone uses a different coordinator")
    route = STATE/"routes"/a.project
    record = STATE/"checkouts"/(a.project+".json")
    if registry.catalog().get(a.project) is False:
        parser.error("This name is already registered locally. Choose another name.")
    if route.exists() and route.read_text().strip() != alias:
        parser.error("A different coordinator already owns this name")
    if record.exists() and Path(json.loads(record.read_text())["repo"]).resolve() != root:
        parser.error("This name belongs to another checkout")
    if a.laptop and not re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(root)):
        parser.error("Laptop services need a simple checkout path without spaces")
    mode = "write" if a.write else "local-review"
    print(f"{a.project} | {repo} | {root}\nOracle {a.oracle} | separate queue, worker, backups and archives"
          f"\nGitHub write key: {a.write} | install laptop workers: {a.laptop}", flush=True)
    if not a.apply:
        print("Preview only. Repeat with --apply to provision and pin the route.")
        return
    if not shutil.which("hq-cli") or not (SCRIPTS/"connect-oracle.sh").is_file():
        parser.error("Missing HQ CLI or connection helper")
    if a.laptop:
        os.environ["PATH"] = f"{Path.home()}/.local/bin:{Path.home()}/.opencode/bin:"+os.environ["PATH"]
        for tool in ("claude","codex","opencode","tmux"):
            if not shutil.which(tool):
                parser.error(f"Missing {tool}")
        subprocess.run(["systemctl","--user","show-environment"], stdout=subprocess.DEVNULL, check=True)
    subprocess.run(["ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
                    f"ubuntu@{a.oracle}", "bash", "-s", "--", repo, a.project, mode],
                   input=REMOTE, text=True, check=True)
    subprocess.run(["bash", str(SCRIPTS/"connect-oracle.sh"), str(a.oracle),
                    "--services" if a.laptop else "--oracle-only", a.project], check=True)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Registration failed: {exc}")
