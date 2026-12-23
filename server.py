# Vector flight tracker server: serves index.html and proxies the live data the page needs, which the sources only
# provide without CORS headers. Positions come from adsb.fi (about 1 request/second allowed), falling back to adsb.lol.
# Run: python3 server.py   then open http://localhost:8787   (HOST=0.0.0.0 to accept other machines, e.g. in Docker)
import http.server, subprocess, re, os, threading, time, collections, gzip

HOST, PORT = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8787"))
CALLSIGN = re.compile(r"^/api/v2/callsign/([A-Z0-9]{1,8})$")
POINT = re.compile(r"^/api/v2/point/(-?[\d.]+)/(-?[\d.]+)/(\d{1,3})$")
WX = re.compile(r"^/wx/([A-Z0-9]{3,4})$")  # airport weather (METAR) from aviationweather.gov
PAGES = {"/", "/index.html"}  # the only file served: nothing else in this folder (e.g. a .env with secrets) is reachable
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")

def sources(path):
    """(seconds a response stays fresh, upstream URLs to try in order) for a page request; None if the page doesn't use it."""
    if m := CALLSIGN.match(path):
        return 2, [f"https://opendata.adsb.fi/api/v2/callsign/{m[1]}", f"https://api.adsb.lol/v2/callsign/{m[1]}"]
    if m := POINT.match(path):
        lat, lon, r = m.groups()
        return 20, [f"https://opendata.adsb.fi/api/v3/lat/{lat}/lon/{lon}/dist/{r}", f"https://api.adsb.lol/v2/point/{lat}/{lon}/{r}"]
    if m := WX.match(path):
        return 300, [f"https://aviationweather.gov/api/data/metar?ids={m[1]}&format=json"]
    return None

def fetch(url):
    # curl, not urllib: python.org's macOS Python often lacks CA certs; every URL is built from regex-checked parts
    try:
        out = subprocess.run(["curl", "-sm", "15", "-A", "vector-flight-tracker", "-w", "\n%{http_code}", url], capture_output=True, check=True).stdout
    except subprocess.CalledProcessError:
        return None, 502
    body, _, code = out.rpartition(b"\n")
    return body, int(code) if code.isdigit() else 502

# Shared by every visitor: identical requests within a few seconds reuse one answer, and the whole server sends at most
# UPSTREAM_PER_SEC data requests a second, so a busy public page can't push this machine past the sources' rate limits.
UPSTREAM_PER_SEC = 2
lock, cache, recent, inflight, page = threading.Lock(), {}, collections.deque(), {}, [None, b""]

def take_upstream_slot(now):
    while recent and now - recent[0] >= 1:
        recent.popleft()
    if len(recent) >= UPSTREAM_PER_SEC:
        return False
    recent.append(now)
    return True

def page_gz():
    """index.html, compressed once and again whenever the file changes (so an update shows without a restart)"""
    with lock:
        m = os.path.getmtime(PAGE)
        if page[0] != m:
            with open(PAGE, "rb") as f:
                page[:] = m, gzip.compress(f.read())
        return page[1]

class H(http.server.BaseHTTPRequestHandler):
    timeout = 30  # drop a connection that goes quiet, so idle ones can't pile up

    def log_request(self, *a):
        pass  # every visitor polls every 3 s: a line each would fill the disk. Errors are still logged.

    def do_GET(self):
        if self.path.split("?")[0] in PAGES:
            return self.reply(page_gz(), "text/html; charset=utf-8", "no-cache")  # no-cache: browsers re-check, so updates show up
        src = sources(self.path)
        if src is None:
            return self.send_error(400 if self.path.startswith(("/api/", "/wx/")) else 404)
        ttl, urls = src
        now = time.monotonic()
        with lock:
            hit = cache.get(self.path)
            if hit and now - hit[0] < ttl:
                return self.reply(hit[1])
            wait = inflight.get(self.path)
            if not wait:
                # the cap protects the flight-data sources; weather is another service and is cached for 5 minutes anyway
                if not self.path.startswith("/wx/") and not take_upstream_slot(now):
                    return self.send_error(429, "busy: too many requests this second")  # the page backs off and retries
                done = inflight[self.path] = threading.Event()
                done.code = 502
                for k in [k for k, (t, _) in cache.items() if now - t > 600]:
                    del cache[k]  # keep the cache from growing without bound
        if wait:
            # another visitor is already fetching this exact answer: share theirs instead of spending a second upstream request
            wait.wait(20)
            with lock:
                hit = cache.get(self.path)
            return self.reply(hit[1]) if wait.code == 200 and hit else self.send_error(wait.code if wait.code >= 400 else 502, "upstream error")
        try:
            for url in urls:
                body, done.code = fetch(url)
                if done.code == 200:
                    gz = gzip.compress(body, 5)  # traffic lists run to hundreds of KB; they shrink about 5x
                    with lock:
                        cache[self.path] = (now, gz)
                    return self.reply(gz)
            # every source failed: pass the last status (e.g. 429 rate limit) through so the page can say what happened
            self.send_error(done.code if done.code >= 400 else 502, "upstream error")
        finally:
            with lock:
                del inflight[self.path]
            done.set()

    def do_HEAD(self):
        self.reply(page_gz(), "text/html; charset=utf-8", "no-cache") if self.path.split("?")[0] in PAGES else self.send_error(404)

    def reply(self, gz, ctype="application/json", cache_control="no-store"):
        zipped = "gzip" in self.headers.get("Accept-Encoding", "")
        body = gz if zipped else gzip.decompress(gz)
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.send_header("Vary", "Accept-Encoding")
        if zipped:
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

assert sources("/api/v2/callsign/UAL782")[1][0].endswith("/api/v2/callsign/UAL782")
assert sources("/api/v2/point/38.5/-90.1/120")[1][0].endswith("/lat/38.5/lon/-90.1/dist/120")
assert sources("/api/v2/callsign/UAL;rm") is None and sources("/index.html") is None
recent.clear(); assert all(take_upstream_slot(100.0) for _ in range(UPSTREAM_PER_SEC)) and not take_upstream_slot(100.5) and take_upstream_slot(101.0)
recent.clear()

if __name__ == "__main__":
    print(f"Vector flight tracker on http://{HOST}:{PORT}", flush=True)
    http.server.ThreadingHTTPServer((HOST, PORT), H).serve_forever()
