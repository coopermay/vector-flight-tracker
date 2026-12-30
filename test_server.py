# python3 test_server.py — checks the proxy without touching the real data sources
import threading, time, gzip, json, urllib.request, urllib.error, http.server, server

calls = []
FILES = {
    "routes.csv": "\ufeffCallsign,Code,Number,AirlineCode,AirportCodes\r\nDAL1336,DAL,1336,DAL,KATL-KORF-KATL\r\nFFT3071,FFT,3071,FFT,KORF-KATL\r\n"
                  "DAL2338,DAL,2338,DAL,KATL-KORF\r\nFFT1306,FFT,1306,FFT,KMCO-KATL-KBDL",
    "airports.csv": "\ufeffCode,Name,ICAO,IATA,Location,CountryISO2,Latitude,Longitude,AltitudeFeet\r\nORF,Norfolk International Airport,KORF,ORF,Norfolk,US,36.89,-76.2,26\r\n"
                    "4NA0,Lindvig Airstrip,4NA0,,Williston,US,48,-103,2180\r\n",
}
def fake_fetch(url, secs=15):
    calls.append(url); time.sleep(.3)
    if "/v2/type/" in url:
        return json.dumps({"ac": [{"flight": "UAE1", "t": "A388", "lat": 1, "lon": 2, "alt_baro": 38000, "mlat": []}, {"flight": "UAE2", "lat": 1, "lon": 2, "alt_baro": "ground"}, {"flight": "UAE3"}]}).encode(), 200
    for name, text in FILES.items():
        if name in url: return gzip.compress(text.encode()), 200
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

# flight finder: which flight numbers fly between two places, and where those aircraft are now
between = lambda a, b: set(server.routes_between(set(a.split()), set(b.split())))
assert between("KORF", "KATL") == {"DAL1336", "FFT3071"}                   # the round trip counts, Atlanta to Norfolk only doesn't
assert between("KMCO KSFB", "KATL") == between("KMCO", "KBDL") == {"FFT1306"}  # any of several airports; across a stop
assert between("", "KORF") == {"DAL1336", "DAL2338"} and between("KORF", "") == {"DAL1336", "FFT3071"}
time.sleep(1); calls.clear()                                               # clear of the requests-per-second cap
code, body, _ = get("/find/KORF/KATL")
assert code == 200 and json.loads(body) == {"routes": {"DAL1336": "KATL-KORF-KATL", "FFT3071": "KORF-KATL"}, "ac": []}, (code, body)
assert len(calls) == 1 and calls[0].endswith("/callsign/DAL1336,FFT3071"), calls  # one request for all; the route list isn't downloaded again
assert json.loads(get("/airports")[1]) == [["KORF", "ORF", "Norfolk", "Norfolk International Airport", "US", 36.89, -76.2]]
assert get("/find/-/-")[0] == 400 and get("/find/KORF/x;y")[0] == 400

# planes of one type: only those in the air with a position, and only the fields the page uses
assert json.loads(get("/type/A388,B748")[1]) == {"ac": [{"flight": "UAE1", "t": "A388", "lat": 1, "lon": 2, "alt_baro": 38000}]} and calls[-1].endswith("/v2/type/A388,B748")
assert get("/type/")[0] == 400 and get("/type/A388;x")[0] == 400
print("ok")
