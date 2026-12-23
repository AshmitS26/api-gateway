import os
import subprocess
import sys
import time
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def start(module, port, **settings):
    return subprocess.Popen(
        [sys.executable, "-m", "uvicorn", module, "--host", "127.0.0.1",
         "--port", str(port), "--no-proxy-headers"],
        cwd=ROOT, env={**os.environ, **settings},
    )


def main():
    processes = []
    try:
        for index, name in enumerate(("users", "products", "orders")):
            for replica in (1, 2):
                instance = f"{name}-{replica}"
                delay = os.getenv("SLOW_DELAY_MS", "90") if instance == "orders-2" else os.getenv("DEMO_DELAY_MS", "30")
                processes.append(start("services.main:app", 8100 + index * 2 + replica,
                                       SERVICE_NAME=name, INSTANCE_ID=instance, DEMO_DELAY_MS=delay))
        processes.append(start("gateway.main:app", 8000))
        while all(process.poll() is None for process in processes):
            time.sleep(0.5)
        raise SystemExit("A service stopped. See its uvicorn output above.")
    except KeyboardInterrupt:
        pass
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    main()
