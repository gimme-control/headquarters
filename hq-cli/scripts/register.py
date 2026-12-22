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
die() { echo "Oracle: $*" >&2; exit 1; }
trap 'echo "Oracle: stopped at: $BASH_COMMAND" >&2' ERR
again="Fix the error above, then run the same command again."
repo=$1
project=$2
mode=$3
cd "$HOME/hq-cli" || die "HQ scripts are missing from ~/hq-cli. Copy the current source there."
state="$HOME/.local/state/hq-projects/$project/state"
clone="$state/repos/$project"
[[ ! -e "$HOME/.local/state/hq-cli/launch/$project" ]] ||
  die "Existing primary project. Use its saved SSH alias with init."
for script in setup-oracle backup-timer archive-timer; do
  grep -qs 'hq-projects/' "scripts/$script.sh" || die "~/hq-cli/scripts/$script.sh is missing or old. Update it."
done
[[ $mode != private-review ]] || grep -q -- --private-review scripts/setup-oracle.sh ||
  die "~/hq-cli/scripts/setup-oracle.sh is too old for private repositories. Update it."
url="git@github.com:$repo.git"
[[ $mode != local-review ]] || url="https://github.com/$repo.git"
if [[ -e $clone ]]; then
  # Setup may have stopped before it chose where to push. That is safe to finish.
  push=$(git -C "$clone" config --get remote.origin.pushurl || true)
  review="$state/review.git"
  [[ $mode != write ]] || review=
  [[ $(git -C "$clone" config --get remote.origin.url) == "$url" && ( -z $push || $push == "$review" ) ]] ||
    die "This project already uses another repository or publication mode."
fi
if [[ $mode == write ]]; then
  command -v gh >/dev/null || die "GitHub CLI is missing. Install gh, then run: gh auth login"
  [[ $(gh api "repos/$repo" --jq .default_branch) == main ]] &&
  [[ $(gh api "repos/$repo/branches/main/protection" --jq '
    .required_pull_request_reviews != null and .enforce_admins.enabled == true and
    .allow_force_pushes.enabled == false and .allow_deletions.enabled == false') == true ]] ||
    die "Write mode requires protected main with mandatory PRs, including admins, and no force pushes or deletion.
Without --write HQ needs no protection. Add --private if the repository is private."
elif [[ $mode == private-review ]]; then
  [[ ! -e $HOME/.ssh/hq-deploy-$project ]] || die "This project already has a GitHub write key, so it cannot become read-only."
  key=$HOME/.ssh/hq-read-$project
  mkdir -p -m 700 "$HOME/.ssh"
  [[ -s $key ]] || ssh-keygen -q -t ed25519 -N '' -C "hq-read-$project" -f "$key" </dev/null
  readable() {
    GIT_SSH_COMMAND="ssh -i '$key' -o IdentitiesOnly=yes -o IdentityAgent=none -o BatchMode=yes -o ConnectTimeout=10" \
      git ls-remote --exit-code "$url" HEAD </dev/null >/dev/null
  }
  if ! readable 2>/dev/null; then
    public=$(ssh-keygen -y -P '' -f "$key" </dev/null | cut -d' ' -f1,2)
    ! command -v gh >/dev/null || gh api "repos/$repo/keys" -f title="HQ read-only on Oracle" \
      -f key="$public" -F read_only=true </dev/null >/dev/null || true
    readable || die "Oracle cannot read $repo yet. Open https://github.com/$repo/settings/keys and add this key.
Leave \"Allow write access\" off:
$public
Then run the same command again."
  fi
else
  GIT_TERMINAL_PROMPT=0 git -c credential.helper= ls-remote --exit-code "$url" HEAD </dev/null >/dev/null ||
    die "Cannot read $repo without a login. If it is private, add --private."
fi
option=()
[[ $mode == write ]] || option=("--$mode")
bash scripts/setup-oracle.sh "$repo" "$project" "${option[@]}" </dev/null || die "setup-oracle.sh failed. $again"
[[ -x $state/launch/$project ]] || die "setup-oracle.sh did not create the project launcher. $again"
bash scripts/backup-timer.sh "$project" </dev/null || die "Backups are not running. $again"
bash scripts/archive-timer.sh "$project" </dev/null || die "Weekly cleanup is not running. $again"
'''

INSTALL = {
    "claude": "curl -fsSL https://claude.ai/install.sh | bash",
    "codex": "npm install -g @openai/codex",
    "opencode": "npm install -g opencode-ai",
    "tmux": "sudo apt install tmux",
    "ssh": "sudo apt install openssh-client",
    "hq-cli": "cmake --install BUILD --prefix ~/.local, from the HQ source",
}


def missing(*tools):
    return [f"{t} is not installed. To install it: {INSTALL[t]}" for t in tools if not shutil.which(t)]


def step(problem, *cmd, **options):
    if code := subprocess.run(cmd, **options).returncode:
        raise ValueError(f"{problem} (exit {code}). Rerunning the same command is safe.")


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
    parser.add_argument("--private", action="store_true", help="read a private repository with a read-only deploy key")
    parser.add_argument("--laptop", action="store_true", help="also install WSL worker services for the agents you have")
    parser.add_argument("--apply", action="store_true", help="perform setup (default is an offline preview)")
    a = parser.parse_args()
    if os.getenv("HQ_MAIL"):
        parser.error("Use a human terminal")
    adapter = HERE.parent/"mcp" if SCRIPTS == HERE else SCRIPTS
    sys.path.insert(0, str(adapter))
    from server import Projects
    registry = Projects("hq-cli", Path(os.environ.get("HQ_HOME", STATE)).absolute())
    if a.list:
        if a.project or a.oracle or a.apply or a.write or a.private or a.laptop:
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
    if a.write and a.private:
        parser.error("Choose --write or --private. --write also works for private repositories")
    mode = "write" if a.write else "private-review" if a.private else "local-review"
    access = dict(write="read and write key", **{"private-review": "read-only key", "local-review": "none, public"})
    print(f"{a.project} | {repo} | {root}\nOracle {a.oracle} | separate queue, worker, backups and archives"
          f"\nGitHub access: {access[mode]} | install laptop workers: {a.laptop}", flush=True)
    os.environ["PATH"] = f"{Path.home()}/.local/bin:{Path.home()}/.opencode/bin:"+os.environ["PATH"]
    problems = missing("hq-cli", "ssh", *(["tmux"] if a.laptop else []))
    agents = []
    if a.laptop:
        agents = [t for t in ("claude", "codex", "opencode") if shutil.which(t)]
        print("Laptop workers:", ", ".join(agents) or "none")
        for note in missing("claude", "codex", "opencode"):
            print("Skipping:", note)
        if not agents:
            problems.append("--laptop needs at least one of claude, codex or opencode")
    if a.apply and problems:
        parser.error("\n".join(problems))
    for problem in problems:
        print("Needed before --apply:", problem)
    sys.stdout.flush()
    if not a.apply:
        print("Preview only. Repeat with --apply to provision and pin the route.")
        return
    if not (SCRIPTS/"connect-oracle.sh").is_file():
        parser.error(f"Missing connect-oracle.sh in {SCRIPTS}. Install HQ again")
    if a.laptop:
        step("systemd user services are not running. In WSL set systemd=true under [boot] in /etc/wsl.conf, "
             "then run wsl.exe --shutdown", "systemctl", "--user", "show-environment", stdout=subprocess.DEVNULL)
        os.environ["HQ_AGENTS"] = " ".join(agents)
    # BatchMode never prompts, so an unknown host or missing key ends here with SSH's own message.
    step(f"Oracle setup did not finish, see above. If SSH itself failed, first try: ssh ubuntu@{a.oracle}",
         "ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", f"ubuntu@{a.oracle}", "bash", "-s", "--",
         repo, a.project, mode, input=REMOTE, text=True)
    step("Oracle is ready, but connecting this computer did not finish, see above",
         "bash", str(SCRIPTS/"connect-oracle.sh"), str(a.oracle),
         "--services" if a.laptop else "--oracle-only", a.project)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Registration failed: {exc}")
