# python3 test_server.py — checks the proxy without touching the real data sources
import threading, time, gzip, json, socket, urllib.request, urllib.error, http.server, server

calls, special = [], {}  # special: part of a URL -> (body, status) to answer it with
FILES = {
    "routes.csv": "\ufeffCallsign,Code,Number,AirlineCode,AirportCodes\r\nDAL1336,DAL,1336,DAL,KATL-KORF-KATL\r\nFFT3071,FFT,3071,FFT,KORF-KATL\r\n"
                  "DAL2338,DAL,2338,DAL,KATL-KORF\r\nFFT1306,FFT,1306,FFT,KMCO-KATL-KBDL",
    "airports.csv": "\ufeffCode,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\r\nORF,Norfolk International Airport,KORF,ORF,Norfolk,US,36.89,-76.2,26\r\nATL,Atlanta Airport,KATL,ATL,Atlanta,US,33.64,-84.43,1026\r\n"
                    "4NA0,Lindvig Airstrip,4NA0,,Williston,US,48,-103,2180\r\n",
}
def fake_fetch(url, secs=15):
    calls.append(url); time.sleep(.1)
    for part, answer in special.items():
        if part in url: return answer
    if "/v2/type/" in url:
        return json.dumps({"ac": [{"flight": "UAE1", "t": "A388", "lat": 1, "lon": 2, "alt_baro": 38000, "mlat": []}, {"flight": "UAE2", "lat": 1, "lon": 2, "alt_baro": "ground"}, {"flight": "UAE3"}]}).encode(), 200
    for name, text in FILES.items():
        if name in url: return gzip.compress(text.encode()), 200
    return b'{"ac":[]}', 200
server.fetch = fake_fetch
srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.H)
srv.handle_error = lambda *a: None  # visitors here hang up on purpose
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
code, body, h = get("/apple-touch-icon.png")  # the home screen icon
assert code == 200 and body.startswith(b"\x89PNG") and h["Content-Type"] == "image/png"
assert get("/server.py")[0] == 404 and get("/.env")[0] == 404 and get("/api/v2/callsign/a;b")[0] == 400

# flight finder: which flight numbers fly between two places, and where those aircraft are now
between = lambda a, b: set(server.routes_between(set(a.split()), set(b.split())))
assert between("KORF", "KATL") == {"DAL1336", "FFT3071"}                   # the round trip counts, Atlanta to Norfolk only doesn't
assert between("KMCO KSFB", "KATL") == between("KMCO", "KBDL") == {"FFT1306"}  # any of several airports; across a stop
assert between("", "KORF") == {"DAL1336", "DAL2338"} and between("KORF", "") == {"DAL1336", "FFT3071"}
time.sleep(1); calls.clear()                                               # clear of the requests-per-second cap
code, body, _ = get("/find/KORF/KATL")
assert code == 200 and json.loads(body) == {"routes": {"DAL1336": "KATL-KORF-KATL", "FFT3071": "KORF-KATL"}, "ac": []}, (code, body)
assert len(calls) == 1 and calls[0].endswith("/callsign/DAL1336,FFT3071"), calls  # one request for all; the route list isn't downloaded again
assert json.loads(get("/airports")[1]) == [["KATL", "ATL", "Atlanta", "Atlanta Airport", "US", 33.64, -84.43, 106000000],
    ["KORF", "ORF", "Norfolk", "Norfolk International Airport", "US", 36.89, -76.2, 4890000]]  # busiest first
server.MIN_FLIGHTS = 2
assert json.loads(get("/airline/DAL")[1]) == {"KATL": 3, "KORF": 2}  # how often it uses each airport
assert server.airline("ZZZ") == {} and get("/airline/DAL;x")[0] == 400
assert get("/find/-/-")[0] == 400 and get("/find/KORF/x;y")[0] == 400

# planes of one type: only those in the air with a position, and only the fields the page uses
assert json.loads(get("/type/A388,B748")[1]) == {"ac": [{"flight": "UAE1", "t": "A388", "lat": 1, "lon": 2, "alt_baro": 38000}]} and calls[-1].endswith("/v2/type/A388,B748")
assert get("/type/")[0] == 400 and get("/type/A388;x")[0] == 400

def fresh(**answers):
    """nothing cached and every turn free; answers: routes, airports, metar, type or callsign=(body, status)"""
    for d in (server.cache, server.recent, server.last, calls, special): d.clear()
    special.update({{"routes": "routes.csv", "airports": "airports.csv"}.get(k, f"/{k}"): v for k, v in answers.items()})
def together(*paths):
    out = [None] * len(paths)
    ts = [threading.Thread(target=lambda i=i, p=p: out.__setitem__(i, get(p))) for i, p in enumerate(paths)]
    [t.start() for t in ts]; [t.join() for t in ts]
    return [o[0] for o in out]

# someone who asks for a big answer and doesn't read it holds up nobody: not when it's new, not when it's cached
fresh(callsign=(json.dumps({"ac": [{"x": "y" * 8_000_000}]}).encode(), 200))
for held in "new", "cached":
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 2048); s.connect(("127.0.0.1", srv.server_port))
    s.sendall(b"GET /api/v2/callsign/BIG1 HTTP/1.0\r\n\r\n"); time.sleep(.8)
    assert not server.inflight and server.lock.acquire(timeout=1), held
    server.lock.release(); s.close()

# searches leave room for flight polls, and only so many can wait
fresh(); server.MAX_QUEUED = 2
polls = []; t = threading.Thread(target=lambda: polls.append(together("/type/A001", "/type/A002", "/type/A003"))); t.start(); time.sleep(.1)
assert get("/api/v2/callsign/POLL1")[0] == 200
t.join(); assert sorted(polls[0]) == [200, 200, 503], polls
server.MAX_QUEUED = 10

# two flights in one second: adsb.fi (1 request a second) gets one of them, adsb.lol the other
fresh(); assert together("/api/v2/callsign/TWO1", "/api/v2/callsign/TWO2") == [200, 200]
assert sorted("adsb.fi" in c for c in calls) == [False, True], calls

# weather: "no report" is an answer and is kept; different airports take turns
fresh(metar=(b"", 204)); assert get("/wx/KZZZ")[1] == get("/wx/KZZZ")[1] == b"[]" and len(calls) == 1, calls
t0 = time.monotonic(); assert get("/wx/KZZY")[0] == 200 and time.monotonic() - t0 > .5

# the cache: any order of types is one entry, its time counts from the answer's arrival, and old entries go
fresh(); server.cache["/old"] = 0, b""
get("/type/B748,A388"); t0 = time.monotonic(); assert get("/type/A388,B748")[0] == 200 and len(calls) == 1, calls
assert list(server.cache) == ["/type/A388,B748"] and server.cache["/type/A388,B748"][0] - t0 > 19.5

# a search that matches too much is refused
fresh(); server.MAX_ROUTES = 1; assert get("/find/KORF/KATL")[0] == 400 and not calls; server.MAX_ROUTES = 25000

# answers in an unexpected form: a 502, not kept, and the next source is tried when there is one
for body in b"null", b"[]", b'{"ac":[null]}', b'{"ac":"none"}', b"<html>":
    fresh(type=(body, 200), callsign=(body, 200))
    assert get("/type/A388")[0] == get("/api/v2/callsign/BAD1")[0] == 502 and not server.cache and len(calls) == 3, (body, calls)

# the route list: a failed, cut-off or wrong download is a 502 and isn't tried again at once
good = gzip.compress(FILES["routes.csv"].encode())
for bad in (None, 502), (good[:60], 200), (gzip.compress(b"moved"), 200):
    fresh(routes=bad); server.data.clear()
    assert together("/find/KORF/KATL", "/find/KORF/KBDL") == [502, 502] and len(calls) == 1, (bad, calls)
# when it's a day old, the old copy answers while a new one is fetched, and stays if that fails
fresh(routes=(None, 502)); server.data["routes.csv"] = 0, gzip.decompress(good)
t0 = time.monotonic(); assert between("KORF", "KATL") == {"DAL1336", "FFT3071"} and time.monotonic() - t0 < .2
time.sleep(.5); assert between("KORF", "KATL") == {"DAL1336", "FFT3071"} and len(calls) == 1, calls

for path in "/", "/nope":  # errors too
    h = get(path)[2]; assert (h["Server"], h["X-Content-Type-Options"], h["Content-Security-Policy"]) == ("vector", "nosniff", "frame-ancestors 'none'")
print("ok")
