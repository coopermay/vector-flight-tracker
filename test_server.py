# python3 test_server.py — checks the proxy without touching the real data sources
import threading, time, gzip, urllib.request, urllib.error, http.server, server

calls = []
def fake_fetch(url):
    calls.append(url); time.sleep(.3)
    return b'{"ac":[]}', 200
server.fetch = fake_fetch
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
base = f"http://127.0.0.1:{srv.server_port}"

def get(path, gz=False):
    req = urllib.request.Request(base + path, headers={"Accept-Encoding": "gzip"} if gz else {})
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, b"", e.headers

# five visitors asking for the same flight at once cost one upstream request, and all get the answer
out = []
ts = [threading.Thread(target=lambda: out.append(get("/api/v2/callsign/TEST1"))) for _ in range(5)]
[t.start() for t in ts]; [t.join() for t in ts]
assert [o[0] for o in out] == [200] * 5 and all(o[1] == b'{"ac":[]}' for o in out), out
assert len(calls) == 1, calls

code, body, h = get("/", gz=True)
assert code == 200 and h["Content-Encoding"] == "gzip" and b"<!doctype html>" in gzip.decompress(body) and h["Cache-Control"] == "no-cache"
assert get("/")[1].startswith(b"<!doctype html>")          # and uncompressed for clients that don't ask for gzip
assert get("/server.py")[0] == 404 and get("/.env")[0] == 404 and get("/api/v2/callsign/a;b")[0] == 400
print("ok")
