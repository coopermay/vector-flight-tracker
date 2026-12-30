# Vector flight tracker server: serves index.html and proxies the live data the page needs, which the sources only
# provide without CORS headers. Positions come from adsb.fi (about 1 request/second allowed), falling back to adsb.lol.
# Run: python3 server.py   then open http://localhost:8787   (HOST=0.0.0.0 to accept other machines, e.g. in Docker)
import http.server, subprocess, re, os, threading, time, collections, gzip, json, csv

HOST, PORT = os.environ.get("HOST", "127.0.0.1"), int(os.environ.get("PORT", "8787"))
CALLSIGN = re.compile(r"^/api/v2/callsign/([A-Z0-9]{1,8})$")
CALLSIGN_SOURCES = ["https://opendata.adsb.fi/api/v2/callsign/", "https://api.adsb.lol/v2/callsign/"]  # one callsign, or many with commas
POINT = re.compile(r"^/api/v2/point/(-?[\d.]+)/(-?[\d.]+)/(\d{1,3})$")
WX = re.compile(r"^/wx/([A-Z0-9]{3,4})$")  # airport weather (METAR) from aviationweather.gov
FIND = re.compile(r"^/find/(-|[A-Z0-9]{4}(?:,[A-Z0-9]{4}){0,11})/(-|[A-Z0-9]{4}(?:,[A-Z0-9]{4}){0,11})$")  # from / to, "-" = anywhere
TYPE = re.compile(r"^/type/([A-Z0-9]{2,4}(?:,[A-Z0-9]{2,4}){0,11})$")  # every aircraft of these types that is flying
PAGES = {"/", "/index.html"}  # the only file served: nothing else in this folder (e.g. a .env with secrets) is reachable
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")

def sources(path):
    """(seconds a response stays fresh, upstream URLs to try in order) for a page request; None if the page doesn't use it."""
    if m := CALLSIGN.match(path):
        return 2, [u + m[1] for u in CALLSIGN_SOURCES]
    if m := POINT.match(path):
        lat, lon, r = m.groups()
        return 20, [f"https://opendata.adsb.fi/api/v3/lat/{lat}/lon/{lon}/dist/{r}", f"https://api.adsb.lol/v2/point/{lat}/{lon}/{r}"]
    if m := WX.match(path):
        return 300, [f"https://aviationweather.gov/api/data/metar?ids={m[1]}&format=json"]
    # built here by answer(), not passed through from one URL
    if path == "/airports":
        return 600, []
    if TYPE.match(path) or (FIND.match(path) and path != "/find/-/-"):
        return 20, []
    return None

def fetch(url, secs=15):
    # curl, not urllib: python.org's macOS Python often lacks CA certs; every URL is built from regex-checked parts
    try:
        out = subprocess.run(["curl", "-sm", str(secs), "-A", "vector-flight-tracker", "-w", "\n%{http_code}", url], capture_output=True, check=True).stdout
    except subprocess.CalledProcessError:
        return None, 502
    body, _, code = out.rpartition(b"\n")
    return body, int(code) if code.isdigit() else 502

def first_ok(urls):
    """the first source that answers; if none does, the last one's status (e.g. 429 rate limit), so the page can say what happened"""
    for url in urls:
        body, code = fetch(url)
        if code == 200:
            break
    return body, code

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

# The flight finder: adsb.lol's route list (which flight numbers fly between which airports) and airport list.
data, data_lock = {}, threading.Lock()

def dataset(name):
    """routes.csv or airports.csv as bytes, downloaded once a day; an old copy is kept if a refresh fails"""
    with data_lock:
        at, body = data.get(name, (0, b""))
        if not body or time.monotonic() - at > 86400:
            gz, code = fetch(f"https://vrs-standing-data.adsb.lol/{name}.gz", 60)
            if code == 200:
                body = gzip.decompress(gz)
            elif not body:
                raise OSError(f"{name}: {code}")
            # after a failed refresh the old copy is good for another hour
            data[name] = (time.monotonic() if code == 200 else time.monotonic() - 82800, body)
        return body

def routes_between(orig, dest):
    """{callsign: "KATL-KORF-KATL"} for flights that stop at one of orig and later at one of dest (an empty set = anywhere)"""
    rows, found = dataset("routes.csv"), {}
    for code in dest or orig:
        i, code = 0, code.encode()
        while (i := rows.find(code, i)) >= 0:  # jumping between matches takes milliseconds; parsing all 600,000 rows doesn't
            end = rows.find(b"\n", i)
            end = len(rows) if end < 0 else end
            f = rows[rows.rfind(b"\n", 0, i) + 1:end].decode("utf-8", "replace").strip().split(",")
            i, stops = end, f[-1].split("-")
            if re.fullmatch("[A-Z0-9]{2,8}", f[0]) and any((not orig or a in orig) and (not dest or b in dest) for n, a in enumerate(stops) for b in stops[n + 1:]):
                found[f[0]] = f[-1]
    return found

def wait_turn():
    """wait for an upstream slot instead of failing: a search runs once, not every few seconds"""
    while True:
        with lock:
            if take_upstream_slot(time.monotonic()):
                return
        time.sleep(.2)

def flying(types):
    """aircraft of these types in the air, with only the fields the page shows (the full answer can pass 500 KB)"""
    wait_turn()
    body, code = fetch(f"https://api.adsb.lol/v2/type/{types}")  # adsb.fi has no search by type
    if code != 200:
        return None, code
    keep = "hex", "flight", "r", "t", "lat", "lon", "alt_baro", "gs", "track"
    return json.dumps({"ac": [{k: a[k] for k in keep if k in a} for a in json.loads(body).get("ac") or [] if "lat" in a and a.get("alt_baro") != "ground"]}).encode(), 200

def find(orig, dest):
    routes, ac = routes_between(orig, dest), []
    names = list(routes)
    for n in range(0, len(names), 1000):  # a busy airport has about 2,500 flight numbers; 1,000 fit in one request
        wait_turn()
        body, code = first_ok([u + ",".join(names[n:n + 1000]) for u in CALLSIGN_SOURCES])
        if code != 200:
            return None, code
        ac += json.loads(body).get("ac") or []
    return json.dumps({"routes": routes, "ac": ac}).encode(), 200

def airports():
    """[ICAO, IATA, city, name, country, lat, lon] for every airport some flight in the route list uses"""
    used = set(re.findall(rb"[A-Z0-9]{4}(?=[-\r\n])", dataset("routes.csv")))
    rows = csv.DictReader(dataset("airports.csv").decode("utf-8-sig").splitlines())
    return json.dumps([[a["ICAO"], a["IATA"], a["Location"], a["Name"], a["CountryISO2"], float(a["Latitude"]), float(a["Longitude"])]
        for a in rows if a["ICAO"].encode() in used and re.fullmatch("[A-Z0-9]{3}", a["IATA"])]).encode()

def answer(path, urls):
    """(body, status) for a page request that isn't cached"""
    try:
        if path == "/airports":
            return airports(), 200
        if m := TYPE.match(path):
            return flying(m[1])
        if m := FIND.match(path):
            return find(*({*g.split(",")} - {"-"} for g in m.groups()))
    except (OSError, ValueError, KeyError) as e:  # a list couldn't be downloaded, or isn't in the format expected
        print("flight finder:", e, flush=True)
        return None, 502
    return first_ok(urls)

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
            return self.send_error(400 if self.path.startswith(("/api/", "/wx/", "/find/", "/type/")) else 404)
        ttl, urls = src
        now = time.monotonic()
        with lock:
            hit = cache.get(self.path)
            if hit and now - hit[0] < ttl:
                return self.reply(hit[1])
            wait = inflight.get(self.path)
            if not wait:
                # the cap protects the flight-data sources; searches wait for their own turns, and the rest comes from other services
                if self.path.startswith("/api/") and not take_upstream_slot(now):
                    return self.send_error(429, "busy: too many requests this second")  # the page backs off and retries
                done = inflight[self.path] = threading.Event()
                done.code = 502
                for k in [k for k, (t, _) in cache.items() if now - t > 600]:
                    del cache[k]  # keep the cache from growing without bound
        if wait:
            # another visitor is already fetching this exact answer: share theirs instead of spending a second upstream request
            wait.wait(60)  # the first flight search of the day downloads the route list
            with lock:
                hit = cache.get(self.path)
            return self.reply(hit[1]) if wait.code == 200 and hit else self.send_error(wait.code if wait.code >= 400 else 502, "upstream error")
        try:
            body, done.code = answer(self.path, urls)
            if done.code == 200:
                gz = gzip.compress(body, 5)  # traffic lists run to hundreds of KB; they shrink about 5x
                with lock:
                    cache[self.path] = (now, gz)
                return self.reply(gz)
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
