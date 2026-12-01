"""Check redaction of the complete log record and Nginx upstream failures."""

import argparse
import http.client
import io
import logging
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def check_application():
    from shop_bot.utils.logging_utils import SensitiveUrlFormatter
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(SensitiveUrlFormatter("%(levelname)s %(message)s"))
    log = logging.Logger("fixture")
    log.addHandler(handler)

    try:
        raise RuntimeError(
            "GET /sub/fixture-subscription failed. Max retries exceeded "
            "with url: /fixture-panel-base/panel/api (connection refused)"
        )
    except RuntimeError:
        log.exception(
            "Panel %s; backup %s; config %s",
            "https://fixture-user:fixture-password@example.invalid:8443/panel-secret/api",
            "https://backup.example.invalid?auth=fixture-query",
            "vless://fixture-uuid@example.invalid:443",
        )
    result = output.getvalue()
    for secret in (
        "fixture-user", "fixture-password", "panel-secret", "fixture-query",
        "fixture-uuid", "fixture-subscription", "fixture-panel-base",
    ):
        assert secret not in result, secret
    for context in ("ERROR", "example.invalid:8443", "RuntimeError", "failed"):
        assert context in result, context


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=2)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def check_nginx():
    nginx_files = ROOT / "scripts/nginx"
    with tempfile.TemporaryDirectory(prefix="stopurban-nginx-") as tmp:
        directory = Path(tmp)
        spec = (nginx_files / "stopurban-safe-server-logging.conf").read_text()
        spec = spec.replace("/var/log/nginx/stopurban-requests.log", f"{tmp}/safe.log")
        (directory / "safe-server.conf").write_text(spec)
        (directory / "nginx.conf").write_text(
            f"""error_log {tmp}/default.log error;
pid {tmp}/nginx.pid;
daemon off;
master_process off;
events {{}}
http {{
    include {nginx_files}/stopurban-safe-log-format.conf;
    server {{
        listen unix:{tmp}/http.sock default_server;
        include {tmp}/safe-server.conf;
        location / {{ proxy_pass http://unix:{tmp}/unavailable.sock:; }}
        location /happ/ {{ return 302 /sub/fixture-response-secret; }}
    }}
}}
"""
        )
        command = ["nginx", "-p", tmp, "-c", f"{tmp}/nginx.conf"]
        subprocess.run([*command, "-t"], check=True, capture_output=True)
        with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as nginx:
            try:
                for _ in range(100):
                    if (directory / "http.sock").exists():
                        break
                    if nginx.poll() is not None:
                        raise RuntimeError("fixture nginx exited")
                    time.sleep(0.02)
                for path, status in (
                    ("/sub/fixture-sub-token?nonce=fixture-query", 502),
                    ("/incy/fixture-incy-token", 502),
                    ("/cryptobot-webhook/fixture-hook-token", 502),
                    ("/happ/fixture-happ-token", 302),
                    ("/healthz", 502),
                ):
                    conn = UnixHTTPConnection(f"{tmp}/http.sock")
                    try:
                        conn.request("GET", path, headers={"Referer": "https://fixture.invalid/sub/fixture-referrer"})
                        response = conn.getresponse()
                        assert response.status == status
                        response.read()
                    finally:
                        conn.close()
            finally:
                nginx.terminate()
                nginx.wait(timeout=5)
        safe = (directory / "safe.log").read_text()
        ordinary = (directory / "default.log").read_text()
        assert "fixture-" not in safe + ordinary
        assert "route=subscription status=502 upstream_status=502" in safe
        assert "route=cryptobot_webhook status=502" in safe
        assert "route=subscription_redirect status=302" in safe
        assert "route=health status=502" in safe


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--nginx", action="store_true")
    args = parser.parse_args()
    check_application()
    if args.nginx:
        check_nginx()
    print("Private logging checks passed")
