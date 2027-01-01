"""假服務：只供串接測試，之後會被模型組與 Agent 組的真正服務取代。

用法：python mock.py model|agent
model 對任何預測請求都回同一份範例，不看內容。agent 只有健康檢查。
"""
import json
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

NAME = sys.argv[1]
PORT = {"agent": 8001, "model": 8002}[NAME]
ROUTES = {("GET", "/health"): json.dumps({"status": "ok", "service": NAME, "is_mock": True}).encode()}
if NAME == "model":
    ROUTES["POST", "/api/v1/predict"] = Path("model-result.json").read_bytes()


class Handler(BaseHTTPRequestHandler):
    def reply(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        body = ROUTES.get((self.command, self.path))
        self.send_response(200 if body else 404)
        body = body or b'{"detail": "Not Found"}'
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = reply


ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
