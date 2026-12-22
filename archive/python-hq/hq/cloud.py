"""Local, in-memory read model backed by a single persistent SSH session."""

import asyncio
import json
import shlex
import sqlite3

from . import backends, bridge, store

REMOTE_ENV = 'export PATH="$HOME/.local/bin:$HOME/.opencode/bin:$PATH"; '


class Cloud:
    def __init__(self, host):
        self.host = host
        self.command = [
            "ssh",
            "-T",
            "-C",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=8",
            "-o",
            "ServerAliveInterval=10",
            "-o",
            "ServerAliveCountMax=2",
            "--",
            host,
            REMOTE_ENV
            + "cd ~/projects/workspace && exec ~/bottleneck-hq/.venv/bin/python -m hq.bridge",
        ]
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        store.initialize(self.db)
        self.columns = {
            table: {r["name"] for r in self.db.execute(f"PRAGMA table_info({table})")}
            for table in bridge.VIEWS
        }
        self.lock = asyncio.Lock()
        self.process = None
        self.directory = self.home = ""
        self.logs = {}
        self.connected = False

    def rows(self, sql, args=()):
        return [dict(row) for row in self.db.execute(sql, args)]

    def apply(self, response):
        with self.db:
            for table, rows in response["tables"].items():
                # Older bridges still send removed tables such as relays.
                if table not in self.columns:
                    continue
                allowed = self.columns[table]
                self.db.execute(f"DELETE FROM {table}")
                if rows:
                    keys = [k for k in rows[0] if k in allowed]
                    placeholders = ",".join("?" for _ in keys)
                    self.db.executemany(
                        f"INSERT INTO {table} ({','.join(keys)}) VALUES ({placeholders})",
                        ([r[k] for k in keys] for r in rows),
                    )
        self.directory = response["directory"]
        self.home = response["home"]
        if "log" in response:
            tid, text = response["log"]
            self.logs[tid] = text

    async def request(self, action="sync", *, tid=None, **data):
        async with self.lock:
            try:
                async with asyncio.timeout({"git": 780, "models": 22, "usage": 30}.get(action, 12)):
                    if not self.process:
                        self.process = await asyncio.create_subprocess_exec(
                            *self.command,
                            stdin=asyncio.subprocess.PIPE,
                            stdout=asyncio.subprocess.PIPE,
                            stderr=asyncio.subprocess.PIPE,
                            start_new_session=True,
                            limit=64 * 1024 * 1024,
                        )
                    proc = self.process
                    packet = json.dumps({"action": action, "data": data, "tid": tid})
                    proc.stdin.write(packet.encode() + b"\n")
                    await proc.stdin.drain()
                    line = await proc.stdout.readline()
                    if not line:
                        error = (await proc.stderr.read()).decode(errors="replace").strip()
                        raise OSError(error[-350:] or "SSH connection closed")
                    reply = json.loads(line)
                    if "error" not in reply:
                        self.apply(reply)
                    self.connected = True
            except asyncio.CancelledError:
                await self.disconnect()
                raise
            except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
                await self.disconnect()
                # Never replay writes: the remote side may have committed before disconnect.
                message = str(exc) or "SSH timed out"
                if action not in ("sync", "models", "session"):
                    message += " · Delivery uncertain. Check HQ before retrying."
                raise OSError(message) from exc
            if "error" in reply:
                raise ValueError(reply["error"])
            return reply["value"]

    def interactive(self, task, editor):
        directory = shlex.quote(task["directory"])
        command = (
            'exec "${EDITOR:-vi}" .'
            if editor else shlex.join(["exec", *backends.resume_command(task, remote=True)])
        )
        return [
            "ssh",
            "-t",
            "--",
            self.host,
            REMOTE_ENV + f"cd {directory} && {command}",
        ]

    async def disconnect(self):
        self.connected = False
        proc, self.process = self.process, None
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
