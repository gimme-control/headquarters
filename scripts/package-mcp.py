"""Build the Orc plugin without bundling any personal routes or credentials."""
from pathlib import Path
import json
import re
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

root = Path(__file__).resolve().parents[1]
package = root/"orc.zip"
# CMakeLists.txt is the only place the version is written. The binary gets it there too.
version = re.search(r"project\(orc VERSION (\d+\.\d+\.\d+)", (root/"CMakeLists.txt").read_text())[1]
manifest = {
    "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",
    "name": "orc",
    "version": version,
    "description": "Manage assignments and workers across registered Orc projects.",
    "extensions": {"com.openai":{"interface":{"displayName":"Orc"}}},
}
config = {
    "$schema": "https://agent-plugins.org/schemas/1.0.0/mcp.schema.json",
    "mcpServers": {"orc": {
        "type": "stdio",
        "command": "wsl.exe",
        "args": ["--cd", "${PLUGIN_ROOT}", "--exec", "/usr/bin/python3",
                 "-I", "-B", "server.py", "--registered"],
        "cwd": "${PLUGIN_ROOT}",
    }},
}
temp = package.with_suffix(".zip.new")
with ZipFile(temp, "w") as z:
    for name, data in [("plugin.json",json.dumps(manifest,indent=2)),
                       ("mcp.json",json.dumps(config,indent=2)),
                       ("server.py",(root/"mcp/server.py").read_bytes())]:
        z.writestr(ZipInfo(name), data, compress_type=ZIP_DEFLATED)
with ZipFile(temp) as z:
    assert z.testzip() is None
    assert z.read("server.py") == (root/"mcp/server.py").read_bytes()
temp.replace(package)
