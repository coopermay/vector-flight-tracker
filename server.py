# Vector flight tracker server: serves index.html and proxies the live data the page needs, which the sources only
# provide without CORS headers. Positions come from adsb.fi (about 1 request/second allowed), falling back to adsb.lol.
# Run: python3 server.py   then open http://localhost:8787   (HOST=0.0.0.0 to accept other machines, e.g. in Docker)
import http.server, subprocess, re, os, functools, threading, time, collections

HOST, PORT = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8787"))
# The one other website allowed to read this server's data, e.g. https://coopermay.github.io for the GitHub Pages copy.
# Unset: only pages served by this server itself can use the data (browsers block everyone else).
ALLOW_ORIGIN = os.environ.get("ALLOW_ORIGIN", "")
CALLSIGN = re.compile(r"^/api/v2/callsign/([A-Z0-9]{1,8})$")
POINT = re.compile(r"^/api/v2/point/(-?[\d.]+)/(-?[\d.]+)/(\d{1,3})$")
WX = re.compile(r"^/wx/([A-Z0-9]{3,4})$")  # airport weather (METAR) from aviationweather.gov
PAGES = {"/", "/index.html"}  # the only files served: nothing else in this folder (e.g. a .env with secrets) is reachable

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
lock, cache, recent = threading.Lock(), {}, collections.deque()

def take_upstream_slot(now):
    while recent and now - recent[0] >= 1:
        recent.popleft()
    if len(recent) >= UPSTREAM_PER_SEC:
        return False
    recent.append(now)
    return True

class H(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        src = sources(self.path)
        if src is None:
            if self.path.startswith(("/api/", "/wx/")):
                return self.send_error(400)
            return super().do_GET() if self.path.split("?")[0] in PAGES else self.send_error(404)
        ttl, urls = src
        now = time.monotonic()
        with lock:
            hit = cache.get(self.path)
            if hit and now - hit[0] < ttl:
                return self.reply(hit[1])
            # the cap protects the flight-data sources; weather is another service and is cached for 5 minutes anyway
            if not self.path.startswith("/wx/") and not take_upstream_slot(now):
                return self.send_error(429, "busy: too many requests this second")  # the page backs off and retries
            for k in [k for k, (t, _) in cache.items() if now - t > 600]:
                del cache[k]  # keep the cache from growing without bound
        code = 502
        for url in urls:
            body, code = fetch(url)
            if code == 200:
                with lock:
                    cache[self.path] = (now, body)
                return self.reply(body)
        # every source failed: pass the last status (e.g. 429 rate limit) through so the page can say what happened
        self.send_error(code if code >= 400 else 502, "upstream error")

    def do_HEAD(self):
        # without this, HEAD falls through to the stock handler and confirms that any file in the folder exists (and its size)
        return super().do_HEAD() if self.path.split("?")[0] in PAGES else self.send_error(404)

    def end_headers(self):
        # on every data response, errors too: the page must be able to read a 429 to know it should slow down
        if ALLOW_ORIGIN and self.path.startswith(("/api/", "/wx/")):
            self.send_header("Access-Control-Allow-Origin", ALLOW_ORIGIN)
        super().end_headers()

    def reply(self, body):
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(body)

assert sources("/api/v2/callsign/UAL782")[1][0].endswith("/api/v2/callsign/UAL782")
assert sources("/api/v2/point/38.5/-90.1/120")[1][0].endswith("/lat/38.5/lon/-90.1/dist/120")
assert sources("/api/v2/callsign/UAL;rm") is None and sources("/index.html") is None
recent.clear(); assert all(take_upstream_slot(100.0) for _ in range(UPSTREAM_PER_SEC)) and not take_upstream_slot(100.5) and take_upstream_slot(101.0)
recent.clear()

if __name__ == "__main__":
    # serve this script's folder, not whatever folder the terminal happens to be in
    handler = functools.partial(H, directory=os.path.dirname(os.path.abspath(__file__)))
    print(f"Vector flight tracker on http://{HOST}:{PORT}", flush=True)
    http.server.ThreadingHTTPServer((HOST, PORT), handler).serve_forever()
