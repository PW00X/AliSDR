"""Run on disposable release runners, using the service manager and a loopback receiver."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer


def main(bundle: Path) -> None:
    heartbeat = threading.Event()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/worker/heartbeat" and payload.get("name"):
                heartbeat.set()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"settings":{},"transcription":{}}')

    with HTTPServer(("127.0.0.1", 0), Receiver) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f"http://127.0.0.1:{server.server_port}"
        if os.name == "nt":
            install = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass",
                       "-File", str(bundle / "Install-Service.ps1"), "-Receiver", url]
            stop = ["sc.exe", "stop", "AliSDRWorker"]
        else:
            install = [str(bundle / "install-service.sh"), url]
            stop = ["systemctl", "--user", "disable", "--now", "alisdr-worker.service"]
        try:
            subprocess.run(install, check=True)
            if not heartbeat.wait(60):
                raise RuntimeError("Installed service did not contact the receiver")
            print("Received heartbeat from installed worker service.", flush=True)
        finally:
            subprocess.run(stop, check=False)
            if os.name == "nt":
                subprocess.run(["sc.exe", "delete", "AliSDRWorker"], check=False)
            server.shutdown()


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve())
