"""Starts a built program in an empty folder and checks that it answers:  python smoke.py <program>"""
import json
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    program = Path(shutil.copy(sys.argv[1], tmp))
    process = subprocess.Popen([str(program), "--no-window"], cwd=tmp)
    try:
        session = Path(tmp) / "ai_extender_session.json"
        for _ in range(300):
            if session.exists() or process.poll() is not None:
                break
            time.sleep(0.1)
        time.sleep(0.2)
        url = json.loads(session.read_text(encoding="utf-8"))["url"]
        token = url.split("app=")[1]

        def call(name, **data):
            request = urllib.request.Request(url.split("?")[0] + "app/" + name, json.dumps(data).encode(), {"X-App-Token": token})
            with urllib.request.urlopen(request, timeout=40) as r:
                return json.load(r)

        with urllib.request.urlopen(url, timeout=10) as r:
            assert "AI Extender" in r.read().decode(), "the page isn't served"
        assert call("models")["data"], "no models: HTTPS doesn't work"
        assert call("state")["running"] is False
        call("quit")
        assert process.wait(20) == 0, "it didn't quit cleanly"
        print("The program works")
    finally:
        if process.poll() is None:
            process.kill()
