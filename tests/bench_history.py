"""Compare bounded reads and contended idle claims in a private Orc home."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sqlite3
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter

binary = Path(sys.argv[1]).resolve()
with TemporaryDirectory() as tmp:
    env = {k:v for k,v in os.environ.items() if not k.startswith("ORC_")}
    env["ORC_HOME"] = tmp
    def server():
        return subprocess.Popen([binary,"serve"],env=env,stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE,text=True)
    def rpc(p, op, **fields):
        p.stdin.write(json.dumps(dict(v="1",op=op,project="demo",**fields))+"\n")
        p.stdin.flush()
        data = json.loads(p.stdout.readline())
        if isinstance(data,dict):
            raise RuntimeError(data)
        return data
    peers = [server() for _ in range(9)]
    try:
        main = peers[-1]
        rpc(main,"init")
        with sqlite3.connect(Path(tmp)/"orc.sqlite3") as db:
            db.executemany("INSERT INTO tasks(project,prompt,agent,tags,base,status) VALUES('demo','x','default','','','completed')",
                           [()]*5000)
            db.execute("INSERT INTO tasks(project,prompt,agent,tags,base) VALUES('demo','live','default','','')")
            plan = db.execute("""EXPLAIN QUERY PLAN SELECT id FROM tasks WHERE project='demo'
                AND status='queued' AND instr(',default,',','||agent||',')>0 ORDER BY id LIMIT 1""")
            print([row[-1] for row in plan])
        fields = dict(slots="1",agent="default",interactive="0")
        job = rpc(main,"claim",worker="busy",**fields)[0]
        def measure(i):
            times, errors = [], 0
            for _ in range(50):
                start = perf_counter()
                try:
                    if i == 8:
                        rpc(main,"beat",worker="busy",token=job["token"])
                    else:
                        rpc(peers[i],"claim",worker=f"idle-{i}",**fields)
                except RuntimeError as e:
                    if "locked" not in str(e) and "busy" not in str(e):
                        raise
                    errors += 1
                times.append((perf_counter()-start)*1000)
            return times,errors
        with ThreadPoolExecutor(9) as pool:
            results = list(pool.map(measure,range(9)))
        print("busy errors",sum(err for _,err in results))
        for name,group in (("idle",results[:-1]),("beat",results[-1:])):
            times = sorted(t for batch,_ in group for t in batch)
            print(name,"median/p95 ms",round(median(times),3),round(times[int(.95*len(times))],3))
        args = [binary,"--json","list","--project","demo"]
        if "--limit" in subprocess.check_output([binary,"--help"],text=True):
            args.extend(["--limit","1"])
        times = []
        for _ in range(3):
            start = perf_counter()
            out = subprocess.check_output(args,env=env)
            times.append((perf_counter()-start)*1000)
        print("list bytes",len(out),"median ms",round(median(times),2))
    finally:
        for p in peers:
            p.communicate(timeout=10)
