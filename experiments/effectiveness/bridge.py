"""Runs inside a network-disabled trial container. No provider address or keys here."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import subprocess
import sys


class Relay(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        size = int(self.headers.get('Content-Length', '0'))
        if self.path != '/v1/responses' or not 0 < size <= 6000000 or self.headers.get('Content-Encoding', 'identity') != 'identity':
            self.send_error(400)
            return
        data = json.loads(self.rfile.read(size))
        print(json.dumps(data, ensure_ascii=False), flush=True)
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        while True:
            size = int(sys.stdin.buffer.readline())
            if not size:
                break
            chunk = sys.stdin.buffer.read(size)
            self.wfile.write(chunk)
            self.wfile.flush()


def main():
    os.environ.update(PATH='/opt/cli:' + os.environ['PATH'], CODEX_HOME='/tmp/cx')
    os.mkdir('/tmp/cx')
    prompt = json.loads(sys.stdin.buffer.readline())
    provider = ('model_providers.test={name="test",base_url="http://127.0.0.1:31258/v1",wire_api="responses",'
                'requires_openai_auth=false,supports_websockets=false,request_max_retries=0,stream_max_retries=0}')
    # The isolated container, not this CLI, provides the trial boundary.
    cmd = ['/opt/cli/codex', 'exec', '--ephemeral', '--json', '-m', 'gpt-6.3-astra', '-c', 'model_provider="test"',
           '-c', provider, '-c', 'model_reasoning_effort="high"', '-c', 'web_search="disabled"',
           '-c', 'shell_environment_policy.inherit="all"', '-c', 'sandbox_mode="danger-full-access"',
           '-c', 'approval_policy="never"', '-']
    with HTTPServer(('127.0.0.1', 31258), Relay) as server, subprocess.Popen(
            cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
        proc.stdin.write(prompt.encode())
        proc.stdin.close()
        server.timeout = .15
        while proc.poll() is None:
            server.handle_request()
        return proc.returncode


if __name__ == '__main__':
    raise SystemExit(main())
