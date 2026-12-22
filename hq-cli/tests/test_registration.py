"""Exercise registration against a disposable coordinator with simulated SSH."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

root = Path(__file__).resolve().parents[1]
binary = Path(sys.argv[1]).resolve()
register = [sys.executable, "-B", root/"scripts/register.py"]
with tempfile.TemporaryDirectory() as tmp:
    home = Path(tmp)
    repo = home/"repo"
    repo.mkdir()
    tools = home/".local/bin"
    tools.mkdir(parents=True)
    (tools/"hq-cli").symlink_to(binary)
    env = dict(HOME=tmp, PATH=f"{tools}:/usr/bin:/bin", LC_ALL="C")
    def run(*cmd, ok=True):
        p = subprocess.run(cmd, env=env, cwd=repo, text=True, capture_output=True, timeout=20)
        assert (p.returncode == 0) == ok, (cmd, p.stdout, p.stderr)
        return p.stdout if ok else p.stderr

    def script(path, body):
        path.write_text("#!/bin/bash\nset -eu\n"+body)
        path.chmod(0o700)

    script(tools/"ssh", r'''
case " $* " in
  *" bash -s -- "*)
    export HOME="$HOME/oracle"
    exec bash -s -- "${@: -3}" ;;
  *" ubuntu@"*) cat >/dev/null ;;
  *" hq-demo-192-0-2-1-human "*)
    export HQ_HOME="$HOME/remote"
    exec hq-cli serve --project demo ;;
  *) exit 7 ;;
esac
''')
    scripts = home/"oracle/hq-cli/scripts"
    scripts.mkdir(parents=True)
    script(scripts/"setup-oracle.sh", '''
test "$1" = example/demo
test "$2" = demo
test "$3" = --local-review
mkdir -p "$HOME/.local/state/hq-projects/demo/state/launch"
ln -sf /bin/true "$HOME/.local/state/hq-projects/demo/state/launch/demo"
''')
    for task in ("backup", "archive"):
        script(scripts/(task+"-timer.sh"), '# hq-projects/\ntest "$1" = demo\n')
    script(tools/"gh", 'if [[ $3 == repos/example/demo ]]; then echo main; else echo false; fi')
    run("git", "init", "-q")
    run("git", "-c", "user.name=test", "-c", "user.email=test@example.org",
        "commit", "--allow-empty", "-qm", "first")
    run("git", "remote", "add", "origin", "git@github.com:example/demo.git")
    args = [*register, "demo", "--oracle", "192.0.2.1"]
    assert "Preview only" in run(*args)
    assert not (home/".ssh").exists()
    assert "protected main" in run(*args, "--apply", "--write", ok=False)
    assert not (home/".ssh").exists()
    run(*register, "../demo", "--oracle", "192.0.2.1", "--apply", ok=False)
    for _ in range(2):
        run(*args, "--apply")
    assert (home/".ssh/config").read_text().count("Host ") == 1
    assert json.loads(run(*register, "--list")) == [
        {"project":"demo", "coordinator":"remote", "checkout_registered":True}]
    assert "hq-demo-192-0-2-1-human" in run("hq-cli", "context")
    run("hq-cli", "doctor")
    run(*register, "demo", "--oracle", "192.0.2.2", "--apply", ok=False)
    run(*register, "other", "--oracle", "192.0.2.1", "--apply", ok=False)
    run("git", "remote", "set-url", "origin", "https://github.com/example/invalid;echo")
    run(*args, "--apply", ok=False)
print("Registration checks passed")
