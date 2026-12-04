"""One hosted cycle. All mutable private-state writers share the workflow lock."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import time


ROOT = Path(__file__).resolve().parent
STATE = ROOT / "cloud_state"
CLOCK = STATE / "operations.json"


def save_state(clock, task):
    CLOCK.write_text(json.dumps(clock, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    subprocess.run(["git","add","--","cloud_state"], check=True)
    if subprocess.run(["git","diff","--cached","--quiet"]).returncode == 0:
        return
    subprocess.run(["git","commit","-qm","AKM " + task + " checkpoint"],check=True)
    for retry in range(3):
        if subprocess.run(["git","push","-q","origin","HEAD:main"]).returncode == 0:
            return
        subprocess.run(["git","pull","--rebase","origin","main"],check=True)
        time.sleep(2 + retry)
    raise RuntimeError("Could not persist private checkpoint")


def main():
    os.chdir(ROOT)
    radar_credential = os.environ.pop("RADAR_CONTENTS_TOKEN",None)
    STATE.mkdir(exist_ok=True)
    clock = json.loads(CLOCK.read_text(encoding="utf8")) if CLOCK.exists() else {}
    mode = os.getenv("JOB", "auto")
    tasks = {"metrics": ([sys.executable,"metrics/collect.py","--state-dir","cloud_state/metrics"],3600),
             "editor": ([sys.executable,"-m","editor.generate","--root",".","--limit","1"],3600),
             "publisher": ([sys.executable,"cloud_radar.py"],0)}
    if mode == "probe":
        try:
            return subprocess.run([sys.executable,"-m","editor.generate","--root",".","--probe"], timeout=450).returncode
        finally:
            save_state(clock, "probe")
    issues = []
    for task in ("publisher","metrics","editor"):
        if mode not in ("auto",task):
            continue
        cmd, interval = tasks[task]
        start = datetime.now(timezone.utc)
        last = clock.get(task,{})
        if mode == "auto" and interval and last.get("completed_bucket")==int(start.timestamp())//interval:
            continue
        if task == "publisher" and not (ROOT / "cloud_radar.py").is_file():
            print("Publisher deployment pending", flush=True)
            issues.append(task)
            continue
        try:
            child_env = {**os.environ,"RADAR_CONTENTS_TOKEN":radar_credential} if task == "publisher" and radar_credential else None
            code = subprocess.run(cmd,env=child_env,timeout={"publisher":500,"metrics":500,"editor":680}[task]).returncode
        except subprocess.TimeoutExpired:
            code = 124
        end = datetime.now(timezone.utc)
        clock[task] = {**last,"start":start.isoformat(),"end":end.isoformat(),"code":code}
        if code == 0:
            clock[task]["completed_bucket"] = int(start.timestamp())//max(1,interval)
        save_state(clock,task)
        print(f"{task}: exit {code}", flush=True)
        if code not in (0,):
            issues.append(task)
    if mode in {"auto","editor","publisher"} and (STATE / "posts").is_dir():
        tree = subprocess.check_output(["git","rev-parse","HEAD:cloud_state/posts"],text=True).strip()
        index = ROOT / "review/index.md"
        if not index.is_file() or "<!-- posts-tree " + tree + " -->" not in index.read_text(encoding="utf8"):
            refresh = subprocess.run([sys.executable,"-m","review.cli","--refresh-production"],timeout=160)
            if refresh.returncode:
                issues.append("review index")
    return int(bool(issues))


if __name__ == "__main__":
    raise SystemExit(main())
