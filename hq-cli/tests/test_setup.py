"""Register a private repository end to end with the real scripts and fake systems."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

root = Path(__file__).resolve().parents[1]
binary = Path(sys.argv[1]).resolve()
with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    oracle, repo, tools, only = home/"oracle", home/"repo", home/".local/bin", home/"min"
    for path in (oracle/".local/bin", oracle/"hq-cli", repo, tools, only):
        path.mkdir(parents=True)
    # No agent from the real machine may be visible, so link just the basics.
    for name in ("bash sh env cat cut grep sed mkdir ln touch date install chmod mv rm rmdir mktemp dirname basename "
                 "realpath nproc sleep id tr head tail ssh-keygen python3").split():
        (only/name).symlink_to(shutil.which(name))
    shutil.copytree(root/"scripts", oracle/"hq-cli/scripts")
    for path in (tools, oracle/".local/bin"):
        (path/"hq-cli").symlink_to(binary)
    env = dict(HOME=tmp, PATH=f"{tools}:{only}", LC_ALL="C", USER="test",
               GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")

    def script(name, body):
        path = tools/name
        path.write_text("#!/bin/bash\n"+body)
        path.chmod(0o700)

    def run(*cmd, ok=True, **extra):
        p = subprocess.run([str(c) for c in cmd], env=dict(env, **extra), cwd=repo, text=True,
                           capture_output=True, stdin=subprocess.DEVNULL, timeout=50)
        assert (p.returncode == 0) == ok, (cmd, p.stdout, p.stderr)
        return p.stdout+p.stderr

    git = shutil.which("git")
    # GitHub is a local folder that only opens with the read-only key.
    script("git", f'''
args=("$@")
if [[ " $* " == *" ls-remote "* || " $* " == *" clone "* ]]; then
  [[ ${{GIT_SSH_COMMAND:-}} == *"/oracle/.ssh/hq-read-demo'"* ]] || exit 128
  args=("${{args[@]/#git@github.com:example\\/demo.git/{home}/github}}")
fi
{git} "${{args[@]}}" || exit
[[ " $* " != *" clone "* ]] || {git} -C "${{@: -1}}" remote set-url origin git@github.com:example/demo.git
''')
    script("sudo", '[[ " $* " != *" tee "* ]] || cat >/dev/null\n')
    script("loginctl", "echo yes")
    script("systemctl", f'''echo "$*" >> "{home}/units"
[[ $2 != start || $3 != hq-backup-demo.service ]] || python3 "$HOME/.local/lib/hq-cli/maintenance.py" \\
  --home "$HOME/.local/state/hq-projects/demo/state" daily
''')
    # The laptop workers never start here, so record that they checked in.
    script("ssh", f'''case " $* " in
  *" bash -s -- "*) export HOME="{oracle}"; exec bash -s -- "${{@: -3}}" ;;
  *" ubuntu@"*"test -x "*) exit 0 ;;
  *" ubuntu@"*) cat >> "{home}/keys" ;;
  *human*) HQ_HOME="{oracle}/.local/state/hq-projects/demo/state" exec "{binary}" serve --project demo ;;
esac
''')
    for name in ("codex", "tmux"):
        script(name, "exit 0")
    run(git, "init", "-qb", "main")
    run(git, "-c", "user.name=a", "-c", "user.email=a@b", "commit", "-qm", "x", "--allow-empty")
    run(git, "clone", "-q", "--bare", repo, home/"github")
    run(git, "remote", "add", "origin", "https://github.com/example/demo")
    register = (sys.executable, "-B", root/"scripts/register.py", "demo", "--oracle", "192.0.2.1", "--private", "--apply")
    state = oracle/".local/state/hq-projects/demo/state"
    for _ in range(2):
        run(*register)
    clone = state/"repos/demo"
    assert run(git, "-C", clone, "config", "remote.origin.pushurl").strip() == str(state/"review.git")
    assert "hq-read-demo" in run(git, "-C", clone, "config", "core.sshCommand")
    assert not (oracle/".ssh/hq-deploy-demo").exists()
    info = json.loads(run("hq-cli", "--json", "doctor"))[0]
    assert info["backup"] == "ok" and abs(time.time()-int(info["last_backup"])) < 60, info
    (state/"last-backup").write_text("1\n")
    assert json.loads(run("hq-cli", "--json", "doctor"))[0]["backup"] == "STALE"
    (state/"last-backup").unlink()
    assert json.loads(run("hq-cli", "--json", "doctor"))[0]["backup"] == "never"
    # Only codex is installed here. Pretend its service has checked in.
    import sqlite3
    with sqlite3.connect(state/"hq.sqlite3") as con:
        con.execute("INSERT INTO workers VALUES('laptop-codex','demo','codex','',3,'',1,strftime('%s','now')+30)")
    assert "Skipping: claude" in run(*register, "--laptop")
    units = [p.name for p in (home/".config/systemd/user").iterdir()]
    assert units == ["hq-demo-codex.service"], units
    assert "enable --now hq-demo-codex\n" in (home/"units").read_text()
    keys = (home/"keys").read_text()
    assert "laptop-codex" in keys and "laptop-claude" not in keys
    # Run directly, the installer names what is missing.
    laptop = ("bash", root/"scripts/laptop-service.sh", repo, "demo", "hq-demo-192-0-2-1")
    assert "no-such-agent is not installed" in run(*laptop, ok=False, HQ_AGENTS="codex no-such-agent")
print("Setup checks passed")
