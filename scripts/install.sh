#!/bin/sh
# Bootstrap with system Python; curl/wget is only needed to fetch this file.
set -eu
if [ -n "${PYTHON:-}" ]; then
    python_bin=$PYTHON
elif command -v python3 >/dev/null 2>&1; then
    python_bin=python3
elif command -v python >/dev/null 2>&1; then
    python_bin=python
else
    echo "MiniAgent requires Python 3.10 or newer." >&2
    exit 1
fi
exec "$python_bin" - "$@" <<'PY'
import sys
import threading
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import urlopen

if sys.version_info < (3, 10):
    sys.exit("MiniAgent requires Python 3.10 or newer.")
if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
    sys.exit("Usage: sh install.sh http://server:8765 [--add-to-path] [--prefix DIR] [--bin-dir DIR]")
url = sys.argv[1].rstrip("/")
parts = urlsplit(url)
if (parts.scheme not in ("https", "http") or not parts.hostname or parts.username
        or parts.password or parts.query or parts.fragment or any(c.isspace() for c in url)):
    sys.exit("Use an HTTP(S) distribution URL without credentials or query parameters.")
def fetch():
    global source
    try:
        with urlopen(url + "/install.py", timeout=10) as response:
            source = response.read(128 * 1024 + 1)
    except HTTPError as error:
        sys.stderr.write("Installer request failed (HTTP %d).\n" % error.code)
    except Exception as error:
        sys.stderr.write("Installer request failed (%s).\n" % type(error).__name__)

print("Downloading MiniAgent installer (15s limit)...", file=sys.stderr, flush=True)
source = None
worker = threading.Thread(target=fetch, daemon=True)
worker.start()
try:
    worker.join(15)
except KeyboardInterrupt:
    sys.exit("Download cancelled.")
if worker.is_alive():
    sys.exit("Installer download timed out. Check network, proxy and server.")
if source is None:
    sys.exit("Unable to download installer. Check network, proxy and server.")
if len(source) > 128 * 1024:
    sys.exit("Installer exceeds the size limit.")
exec(compile(source, "miniagent-install", "exec"), {"__name__": "__main__"})
PY
