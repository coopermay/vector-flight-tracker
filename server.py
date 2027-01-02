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
AIRLINE = re.compile(r"^/airline/([A-Z]{3})$")  # how often an airline flies to each airport
PAGES = {"/", "/index.html"}  # the only files served are this and the icon: nothing else in this folder (e.g. a .env with secrets) is reachable
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "index.html")
# shortcut: a snapshot of Wikidata's yearly figures (Dec 2026, latest full year known), only as good as that; redo it when an airport opens or closes
PASSENGERS = os.path.join(os.path.dirname(PAGE), "passengers.csv")
ICON = os.path.join(os.path.dirname(PAGE), "apple-touch-icon.png")  # phones use it on the home screen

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
        return 86400, []  # built from lists that are downloaded once a day
    if AIRLINE.match(path):
        return 86400, []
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

def fetch_json(url):
    """fetch, but a 502 unless the answer is what the source should send: weather reports, or flight data with a list of aircraft"""
    body, code = fetch(url)
    weather = "/metar?" in url
    if weather and code == 204:
        return b"[]", 200  # this airport has no report; the page knows an empty list, and it can be cached
    if code != 200:
        return None, code
    try:
        j = json.loads(body)
        rows = j if weather else j.get("ac") or []
        ok = isinstance(rows, list) and all(isinstance(r, dict) for r in rows)
    except (ValueError, AttributeError):
        ok = False
    return (body, 200) if ok else (None, 502)

def first_ok(urls):
    """the first source that answers; if none does, the last one's status (e.g. 429 rate limit), so the page can say what happened"""
    with lock:
        busy = time.monotonic() - last["adsb.fi"] < 1
    for url in reversed(urls) if busy else urls:
        if "adsb.fi" in url:
            with lock:
                now = time.monotonic()
                if now - last["adsb.fi"] < 1:  # its limit is 1 request a second
                    body, code = None, 429
                    continue
                last["adsb.fi"] = now
        body, code = fetch_json(url)
        if code == 200:
            break
    return body, code

# Shared by every visitor: identical requests within a few seconds reuse one answer, and the whole server sends at most
# UPSTREAM_PER_SEC data requests a second, so a busy public page can't push this machine past the sources' rate limits.
UPSTREAM_PER_SEC = 2
MAX_QUEUED = 10  # searches, and weather reports, being answered or waiting for a turn; more are refused
lock, cache, recent, inflight, page = threading.Lock(), {}, collections.deque(), {}, [None, b""]
last = collections.defaultdict(lambda: -9.0)  # when the last search, weather report and adsb.fi request went out

def take_upstream_slot(now):
    while recent and now - recent[0] >= 1:
        recent.popleft()
    if len(recent) >= UPSTREAM_PER_SEC:
        return False
    recent.append(now)
    return True

# The flight finder: adsb.lol's route list (which flight numbers fly between which airports) and airport list.
data, data_lock = {}, threading.Lock()

LISTS = {"routes.csv": b"AirportCodes", "airports.csv": b"ICAO"}  # a column each must have, or it isn't the list
MIN_FLIGHTS = 30
MAX_ROUTES = 25000  # the busiest city, London with 8 airports, has about 23,500
scanning = threading.Lock()  # one search at a time reads through the route list: it keeps a processor core busy

def download(name):
    """puts a fresh copy in data, or keeps the old one if there is one; either way with the time to try again"""
    old = data.get(name, (0, b""))[1]
    try:
        gz, code = fetch(f"https://vrs-standing-data.adsb.lol/{name}.gz", 60)
        body = gzip.decompress(gz) if code == 200 else b""
        if LISTS[name] not in body[:200]:
            raise ValueError(f"not the expected list (status {code})")
        data[name] = time.monotonic() + 86400, body
    except Exception as e:
        print(f"{name}: {e!r}", flush=True)
        data[name] = time.monotonic() + (3600 if old else 60), old

def dataset(name):
    """routes.csv or airports.csv as bytes, downloaded once a day; the old copy is used meanwhile, and if a refresh fails"""
    with data_lock:
        due, body = data.get(name, (0, b""))
        if time.monotonic() >= due:
            if body:
                data[name] = time.monotonic() + 3600, body  # so only one refresh starts
                threading.Thread(target=download, args=(name,), daemon=True).start()
            else:
                download(name)
                body = data[name][1]
    if not body:
        raise OSError(f"{name} isn't available")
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
                if len(found) > MAX_ROUTES:
                    return found
    return found

def airline(code):
    """{"KATL": 312}: at how many of its flight numbers' stops an airline uses each airport; empty for one with few in the list,
    such as private jet operators: too little to guess a destination from"""
    rows, stops, i, n = dataset("routes.csv"), collections.Counter(), 0, 0
    while (i := rows.find(b"\n" + code.encode(), i)) >= 0:
        end = rows.find(b"\n", i + 1)
        end = len(rows) if end < 0 else end
        stops.update(rows[i + 1:end].decode("utf-8", "replace").strip().split(",")[-1].split("-"))
        i, n = end, n + 1
    return stops if n >= MIN_FLIGHTS else {}

def wait_turn(kind):
    """wait for a turn instead of failing: a search runs once, not every few seconds. One a second, so flight polls always have a slot."""
    while True:
        with lock:
            now = time.monotonic()
            if now - last[kind] >= 1 and (kind == "weather" or take_upstream_slot(now)):  # weather comes from another service
                last[kind] = now
                return
        time.sleep(.1)

def flying(types):
    """aircraft of these types in the air, with only the fields the page shows (the full answer can pass 500 KB)"""
    wait_turn("search")
    body, code = fetch_json(f"https://api.adsb.lol/v2/type/{types}")  # adsb.fi has no search by type
    if code != 200:
        return None, code
    keep = "hex", "flight", "r", "t", "lat", "lon", "alt_baro", "gs", "track"
    return json.dumps({"ac": [{k: a[k] for k in keep if k in a} for a in json.loads(body).get("ac") or [] if "lat" in a and a.get("alt_baro") != "ground"]}).encode(), 200

def find(orig, dest):
    wait_turn("search")  # before reading the list, so searches that match nothing take turns too
    with scanning:
        routes, ac = routes_between(orig, dest), []
    if len(routes) > MAX_ROUTES:
        return "too many flights: pick fewer airports", 400
    names = list(routes)
    for n in range(0, len(names), 1000):  # a busy airport has thousands of flight numbers; 1,000 fit in one request
        if n:
            wait_turn("search")
        body, code = first_ok([u + ",".join(names[n:n + 1000]) for u in CALLSIGN_SOURCES])
        if code != 200:
            return None, code
        ac += json.loads(body).get("ac") or []
    return json.dumps({"routes": routes, "ac": ac}).encode(), 200

def airports():
    """[ICAO, IATA, city, name, country, lat, lon, passengers a year or 0 if unknown] for every airport some flight in the
    route list uses, busiest first. Passengers, not flight numbers: airlines that change those daily put Gatwick above Heathrow."""
    used = collections.Counter(re.findall(rb"[A-Z0-9]{4}(?=[-\r\n])", dataset("routes.csv")))
    rows = csv.DictReader(dataset("airports.csv").decode("utf-8-sig").splitlines())
    with open(PASSENGERS) as f:
        people = {a["IATA"]: int(a["PassengersAYear"]) for a in csv.DictReader(f)}
    found = [a for a in rows if a["ICAO"].encode() in used and re.fullmatch("[A-Z0-9]{3}", a["IATA"])]
    found.sort(key=lambda a: (people.get(a["IATA"], 0), used[a["ICAO"].encode()]), reverse=True)
    return json.dumps([[a["ICAO"], a["IATA"], a["Location"], a["Name"], a["CountryISO2"], float(a["Latitude"]), float(a["Longitude"]), people.get(a["IATA"], 0)]
        for a in found]).encode()

def answer(path, urls):
    """(body, status) for a page request that isn't cached; when it fails, the body is None or says why"""
    try:
        if path == "/airports":
            return airports(), 200
        if m := AIRLINE.match(path):
            with scanning:
                return json.dumps(airline(m[1])).encode(), 200
        if m := TYPE.match(path):
            return flying(m[1])
        if m := FIND.match(path):
            return find(*({*g.split(",")} - {"-"} for g in m.groups()))
        if WX.match(path):
            wait_turn("weather")
        return first_ok(urls)
    except Exception as e:  # whatever a source sent or didn't: the visitor gets an answer, and nothing is cached
        print(f"{'/api/v2/point' if POINT.match(path) else path[:100]}: {e!r}", flush=True)  # a point can be where a visitor is: not in the log
        return None, 502

QUEUES = ("/find/", "/type/", "/airline/"), ("/wx/",)

def shared(path, ttl, urls):
    """(gzipped body, status, what went wrong) from the cache, from the same request already running, or from upstream.
    It never writes to a visitor: one who reads slowly would keep everybody else waiting."""
    with lock:
        now = time.monotonic()
        expires, gz = cache.get(path, (0, None))
        if now < expires:
            return gz, 200, ""
        run = inflight.get(path)
        first = not run
        if first:
            # the cap protects the flight-data sources; searches and weather wait for their own turns
            if path.startswith("/api/") and not take_upstream_slot(now):
                return None, 429, "busy: too many requests this second"  # the page backs off and retries
            if any(path.startswith(q) and sum(p.startswith(q) for p in inflight) >= MAX_QUEUED for q in QUEUES):
                return None, 503, "busy: too many searches are waiting, try again in a few seconds"
            run = inflight[path] = threading.Event()
            run.result = None, 502, "upstream error"
            for k in [k for k, (expires, _) in cache.items() if now >= expires]:
                del cache[k]  # keep the cache from growing without bound
    if not first:
        # another visitor is already fetching this exact answer: share theirs instead of spending a second upstream request
        run.wait(60)  # the first flight search of the day downloads the route list
        return run.result
    try:
        body, code = answer(path, urls)
        if code == 200:
            gz = gzip.compress(body, 5)  # traffic lists run to hundreds of KB; they shrink about 5x
            run.result = gz, 200, ""
            with lock:
                cache[path] = time.monotonic() + ttl, gz
        else:
            run.result = None, code if code >= 400 else 502, body or "upstream error"
    finally:
        with lock:
            del inflight[path]
        run.set()
    return run.result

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

    def version_string(self):
        return "vector"  # not which Python this is

    def end_headers(self):  # every answer, errors too
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        super().end_headers()

    def log_request(self, *a):
        pass  # every visitor polls every 3 s: a line each would fill the disk. Errors are still logged.

    def static(self):
        """answers a request for the page or its icon; False when it's for something else"""
        path = self.path.split("?")[0]
        if path in PAGES:
            self.reply(page_gz(), "text/html; charset=utf-8", "no-cache")  # no-cache: browsers re-check, so updates show up
        elif path == "/apple-touch-icon.png":
            with open(ICON, "rb") as f:
                self.reply(gzip.compress(f.read()), "image/png", "max-age=86400")
        else:
            return False
        return True

    def do_GET(self):
        if self.static():
            return
        path = "/".join(",".join(sorted(set(p.split(",")))) for p in self.path.split("/"))  # A,B and B,A are one search
        src = sources(path)
        if src is None:
            return self.send_error(400 if path.startswith(("/api/", "/wx/", "/find/", "/type/", "/airline/")) else 404)
        gz, code, why = shared(path, *src)
        self.reply(gz) if code == 200 else self.send_error(code, why)

    def do_HEAD(self):
        self.static() or self.send_error(404)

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
