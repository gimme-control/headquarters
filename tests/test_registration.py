"""Exercise registration against a disposable coordinator with simulated SSH."""
import json
import os
from pathlib import Path
import shutil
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
    (tools/"orc").symlink_to(binary)
    env = dict(HOME=tmp, PATH=f"{tools}:/usr/bin:/bin", LC_ALL="C")
    def run(*cmd, ok=True):
        p = subprocess.run(cmd, env=env, cwd=repo, text=True, capture_output=True, stdin=subprocess.DEVNULL, timeout=20)
        assert (p.returncode == 0) == ok, (cmd, p.stdout, p.stderr)
        return p.stdout if ok else p.stdout+p.stderr

    def script(path, body):
        path.write_text("#!/bin/bash\nset -eu\n"+body)
        path.chmod(0o700)

    script(tools/"ssh", r'''
case " $* " in
  *" bash -s -- "*)
    export HOME="$HOME/oracle"
    exec bash -s -- "${@: -3}" ;;
  *" ubuntu@"*) cat >/dev/null ;;
  *" orc-demo-192-0-2-1-human "*)
    export ORC_HOME="$HOME/remote"
    exec orc serve --project demo ;;
  *) exit 7 ;;
esac
''')
    scripts = home/"oracle/orc/scripts"
    scripts.mkdir(parents=True)
    script(scripts/"setup-oracle.sh", '''
# orc-projects/ --private-review
[[ ! -e "$HOME/setup-fails" ]] || exit 1
test "$1" = example/demo
test "$2" = demo
echo "${3:-write}" > "$HOME/mode"
mkdir -p "$HOME/.local/state/orc-projects/demo/state/launch"
ln -sf /bin/true "$HOME/.local/state/orc-projects/demo/state/launch/demo"
''')
    for task in ("backup", "archive"):
        script(scripts/(task+"-timer.sh"), '# orc-projects/\ntest "$1" = demo\n')
    # GitHub: public over HTTPS, private once a deploy key was accepted.
    git = shutil.which("git")
    script(tools/"git", f'''
if [[ $* == *ls-remote* ]]; then
  if [[ $* == *https://* ]]; then [[ ! -e "{tmp}/private" ]]; else
    [[ "$GIT_SSH_COMMAND" == *"/oracle/.ssh/orc-read-demo'"* && -e "{tmp}/key-added" ]]; fi
  exit
fi
exec {git} "$@"
''')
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
    # A private repository is named as the problem before anything is set up.
    (home/"private").touch()
    assert "add --private" in run(*args, "--apply", ok=False)
    assert "Choose --write or --private" in run(*args, "--write", "--private", ok=False)
    oracle = home/"oracle"
    # Without GitHub access on Oracle, the user gets the key and the page to add it on.
    script(tools/"gh", f'echo "$*" >> "{tmp}/gh"; exit 1')
    message = run(*args, "--apply", "--private", ok=False)
    public = " ".join((oracle/".ssh/orc-read-demo.pub").read_text().split()[:2])
    assert "https://github.com/example/demo/settings/keys" in message and public in message
    assert not (oracle/"mode").exists()
    # With access the same key is added read-only. Branch protection is never consulted.
    script(tools/"gh", f'echo "$*" >> "{tmp}/gh"; touch "{tmp}/key-added"')
    (oracle/"setup-fails").touch()
    assert "setup-oracle.sh failed" in run(*args, "--apply", "--private", ok=False)
    calls = (home/"gh").read_text()
    assert "read_only=true" in calls and public in calls
    assert "read_only=false" not in calls and "protection" not in calls
    (oracle/"setup-fails").unlink()
    # An interrupted run may leave a clone without its push address. Finish it.
    clone = oracle/".local/state/orc-projects/demo/state/repos/demo"
    run(git, "init", "-q", clone)
    run(git, "-C", clone, "remote", "add", "origin", "git@github.com:example/demo.git")
    run(*args, "--apply", "--private")
    assert (oracle/"mode").read_text() == "--private-review\n"
    assert " ".join((oracle/".ssh/orc-read-demo.pub").read_text().split()[:2]) == public
    # The finished project cannot silently change mode or repository.
    run(git, "-C", clone, "config", "remote.origin.pushurl", clone.parents[1]/"review.git")
    run(*args, "--apply", "--private")
    script(tools/"gh", 'if [[ $3 == */demo ]]; then echo main; else echo true; fi')
    assert "publication mode" in run(*args, "--apply", "--write", ok=False)
    (home/"private").unlink()
    assert "publication mode" in run(*args, "--apply", ok=False)
    run(git, "-C", clone, "config", "--unset", "remote.origin.pushurl")
    (oracle/".ssh/orc-deploy-demo").touch()
    assert "write key" in run(*args, "--apply", "--private", ok=False)
    # Every missing or old remote script is named.
    shutil.rmtree(oracle/".local"); shutil.rmtree(oracle/".ssh")
    shutil.move(scripts/"archive-timer.sh", home/"moved")
    assert "archive-timer.sh is missing or old" in run(*args, "--apply", ok=False)
    shutil.move(home/"moved", scripts/"archive-timer.sh")
    for _ in range(2):
        run(*args, "--apply")
    timer = (scripts/"backup-timer.sh").read_text()
    script(scripts/"backup-timer.sh", "# orc-projects/\nexit 1")
    assert "Backups are not running" in run(*args, "--apply", ok=False)
    (scripts/"backup-timer.sh").write_text(timer)
    assert (home/".ssh/config").read_text().count("Host ") == 1
    assert json.loads(run(*register, "--list")) == [
        {"project":"demo", "coordinator":"remote", "checkout_registered":True}]
    assert "orc-demo-192-0-2-1-human" in run("orc", "context")
    run("orc", "doctor")
    run(*register, "demo", "--oracle", "192.0.2.2", "--apply", ok=False)
    run(*register, "other", "--oracle", "192.0.2.1", "--apply", ok=False)
    # Laptop workers: only the agents present, and every gap named with its fix.
    # The scripts that start them are replaced, this checks what they are given.
    copy = home/"orc"
    for part in ("scripts", "mcp"):
        shutil.copytree(root/part, copy/part)
    script(copy/"scripts/connect-oracle.sh", f'echo "$ORC_AGENTS|$*" > "{tmp}/connected"')
    laptop = [sys.executable, "-B", copy/"scripts/register.py", *args[3:], "--laptop"]
    env["PATH"] = f"{tools}:{home/'min'}"
    (home/"min").mkdir()
    for name in ("bash", "ssh-keygen", "cat", "cut", "grep", "mkdir", "ln", "touch", "env"):
        (home/"min"/name).symlink_to(shutil.which(name))
    message = run(*laptop, "--apply", ok=False)
    for name in ("claude", "codex", "opencode", "tmux"):
        assert f"{name} is not installed. To install it:" in message, message
    assert "at least one of claude, codex or opencode" in message
    for name in ("codex", "tmux"):
        script(tools/name, "exit 0")
    script(tools/"systemctl", "exit 1")
    assert "systemd=true" in run(*laptop, "--apply", ok=False)
    script(tools/"systemctl", "exit 0")
    message = run(*laptop, "--apply")
    assert "Laptop workers: codex\n" in message
    assert "Skipping: claude is not installed. To install it: curl" in message
    assert (home/"connected").read_text() == "codex|192.0.2.1 --services demo\n"
    script(copy/"scripts/connect-oracle.sh", "exit 1")
    assert "connecting this computer did not finish" in run(*laptop, "--apply", ok=False)
    env["PATH"] = f"{tools}:/usr/bin:/bin"
    run("git", "remote", "set-url", "origin", "https://github.com/example/invalid;echo")
    run(*args, "--apply", ok=False)
print("Registration checks passed")
