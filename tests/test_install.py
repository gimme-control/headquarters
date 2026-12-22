"""cmake --install puts a working orc in place, also over an older one."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

binary = Path(sys.argv[1]).resolve()
with tempfile.TemporaryDirectory(prefix="orc install ") as tmp:
    root = Path(tmp)
    bin = root/"user/bin"
    env = {k: v for k, v in os.environ.items() if not k.startswith("ORC_") and k != "DESTDIR"}
    env["ORC_HOME"] = str(root/"state")

    def run(*cmd, **options):
        p = subprocess.run([str(c) for c in cmd], env=env, cwd=root, text=True, capture_output=True,
                           timeout=60, **options)
        assert p.returncode == 0, (cmd, p.stdout, p.stderr)
        return p.stdout

    for _ in range(2):
        run("cmake", "--install", binary.parent, "--prefix", root/"user")
    assert run(bin/"orc", "version").startswith("orc ")
    request = json.dumps(dict(v="1", op="init", project="demo"))+"\n"
    assert json.loads(run(bin/"orc", "serve", input=request)) == [{"project": "demo"}]
    assert sorted(p.name for p in bin.iterdir()) == ["orc"]
    # Everything `orc login` sends to a server.
    share = root/"user/share/orc"
    for name in ("CMakeLists.txt", "src/main.cpp", "scripts/server.sh", "scripts/maintenance.py", "mcp/server.py"):
        assert (share/name).is_file(), name
print("Install checks passed")
