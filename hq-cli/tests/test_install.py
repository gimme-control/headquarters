"""cmake --install puts hq in place, keeps hq-cli working and leaves an old Python hq intact."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

binary = Path(sys.argv[1]).resolve()
with tempfile.TemporaryDirectory(prefix="hq install ") as tmp:
    root = Path(tmp)
    bin = root/"user/bin"
    bin.mkdir(parents=True)
    # What an upgraded machine has: both names are links to something older.
    old = {"hq": root/"venv-hq", "hq-cli": root/"lib-hq-cli"}
    for name, target in old.items():
        target.write_text("#!/usr/bin/python3\nprint('old')\n")
        (bin/name).symlink_to(target)
    env = {k: v for k, v in os.environ.items() if not k.startswith("HQ_") and k != "DESTDIR"}
    env["HQ_HOME"] = str(root/"state")

    def run(*cmd, **options):
        p = subprocess.run([str(c) for c in cmd], env=env, cwd=root, text=True, capture_output=True,
                           timeout=60, **options)
        assert p.returncode == 0, (cmd, p.stdout, p.stderr)
        return " ".join((p.stdout+p.stderr).split())  # CMake wraps its warnings

    install = ("cmake", "--install", binary.parent, "--prefix", root/"user")
    assert "retired Python HQ" in run(*install)
    assert "retired Python HQ" not in run(*install)  # and it is safe to repeat
    assert all("print('old')" in target.read_text() for target in old.values())
    assert not (bin/"hq").is_symlink() and os.readlink(bin/"hq-cli") == "hq"
    assert run(bin/"hq", "version") == run(bin/"hq-cli", "version")
    # Older clients and SSH forced commands still ask for hq-cli serve.
    request = json.dumps(dict(v="1", op="init", project="demo"))+"\n"
    assert json.loads(run(bin/"hq-cli", "serve", input=request)) == [{"project": "demo"}]
    assert (bin/"hq-register").is_file() and (root/"user/lib/hq-cli/maintenance.py").is_file()
print("Install checks passed")
