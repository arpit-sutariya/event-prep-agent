"""Start the app and restart it if it crashes, like a process manager would in production.

    python run.py            # http://localhost:8000

The sandbox's "crash" buttons really kill the server process (exit code 3). This script starts it
again, and on startup the app resumes any workflow step that was cut off and settles any email
whose outcome is unknown.
"""
import os
import subprocess
import sys
import time

PORT = os.environ.get("PORT", "8000")


def main():
    restarts = 0
    while True:
        proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", PORT, "--host", "127.0.0.1"])
        try:
            code = proc.wait()
        except KeyboardInterrupt:
            proc.terminate()
            proc.wait()
            return
        if code != 3:
            sys.exit(code)
        restarts += 1
        print(f"\n[run.py] server stopped (simulated crash #{restarts}); restarting...\n", flush=True)
        time.sleep(0.5)


if __name__ == "__main__":
    main()
