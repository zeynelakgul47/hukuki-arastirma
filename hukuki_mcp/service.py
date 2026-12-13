"""Optional local HTTP supervisor. STDIO clients start their own server."""

import json
import subprocess
import sys
import time

from filelock import FileLock, Timeout

from .config import DATA, ROOT


def run():
    DATA.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(DATA / "http-service.lock"), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        print("HTTP MCP zaten çalışıyor.")
        return
    stop = DATA / "http.stop"
    status = DATA / "http-service.json"
    stop.unlink(missing_ok=True)
    child = None
    try:
        failures = 0
        with (DATA / "http.log").open("a", encoding="utf-8") as log:
            while not stop.exists() and failures < 3:
                child = subprocess.Popen(
                    [sys.executable, "-m", "hukuki_mcp.cli", "http"],
                    cwd=ROOT,
                    stdout=log,
                    stderr=log,
                    creationflags=subprocess.CREATE_NO_WINDOW
                    if sys.platform == "win32"
                    else 0,
                )
                status.write_text(
                    json.dumps(
                        {"state": "running", "pid": child.pid, "restarts": failures}
                    ),
                    encoding="utf-8",
                )
                while child.poll() is None and not stop.exists():
                    time.sleep(1)
                if stop.exists():
                    break
                failures += 1
                time.sleep(3)
            if failures >= 3:
                status.write_text(
                    json.dumps(
                        {
                            "state": "failed",
                            "message": "3 kez başlatılamadı; http.log dosyasına bakın.",
                        }
                    ),
                    encoding="utf-8",
                )
    finally:
        if child and child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
        if stop.exists():
            status.write_text('{"state":"stopped"}', encoding="utf-8")
        lock.release()


if __name__ == "__main__":
    run()
