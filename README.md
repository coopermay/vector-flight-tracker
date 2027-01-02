# Vector Flight Tracker

Live 3D flight tracker: type a flight number (UA 782, DL 1234…) and follow the aircraft on a night-lights or satellite
map, with chase, orbit and cockpit cameras, the path flown, arrival estimate, destination weather, nearby traffic,
weather radar, the day/night line and the ISS.

![Chase camera behind an airliner over New York on the satellite map, with the whole flight drawn as one line along the bottom and its altitude, speed, distance to go and arrival time under it](screenshot.jpg)

Don't know the flight number? The finder under the search box lists flights by where they're coming from, where they're
going and about when they land. It covers flights in the air now; flights that haven't left are listed without a time.

"Near me" lists the planes in the sky around you and where to look for each one. It needs your location, which browsers
only share on an `https://` link (or type a city or airport); only a position rounded to about half a mile is sent, and it isn't saved.

"By type" shows every plane of one model that's flying, on the map and in a list: pick a maker, then a model.

It is one page (`index.html`) plus a small Python server (`server.py`). The server is needed because the live flight
data sources don't allow browsers to call them directly; it also shares and caps requests so a public page stays inside
their rate limits.

## Run it on a homelab with Docker

```bash
git clone https://github.com/<you>/vector-flight-tracker.git
cd vector-flight-tracker
docker compose up -d --build
```

Open `http://<homelab-ip>:8787` from any device on your home network. It restarts on its own after a reboot.

Update to the latest version later with:

```bash
git pull && docker compose up -d --build
```

## Share a public link (Tailscale Funnel)

[Tailscale Funnel](https://tailscale.com/kb/1223/funnel) gives the homelab a free public `https://` address, with no
domain to buy and no ports opened on your router:

```bash
curl -fsSL https://tailscale.com/install.sh | sh && sudo tailscale up
```

```bash
sudo tailscale funnel --bg --https=8443 8787
```

The first time, the second command prints a link to turn Funnel on for your account: open it, approve, and run the
command again. It then prints the public address, like `https://homelab.your-tailnet.ts.net:8443`. That's the link to
share. It keeps working after reboots; `sudo tailscale funnel --https=8443 off` turns it off.

Port 8443 keeps the main address (`https://homelab.your-tailnet.ts.net`, port 443) free for other apps on the same
machine: each port can send traffic to only one app, so running Funnel on 443 would replace whatever was there.
Funnel can make ports 443, 8443 and 10000 public. Check what's set with `tailscale serve status`.

## Public link on your own domain (Cloudflare Tunnel, alternative)

A tunnel gives the tracker a public `https://` address without opening any ports on your router. You need a free
Cloudflare account and a domain that uses Cloudflare for its DNS.

1. In the Cloudflare dashboard go to **Zero Trust → Networks → Tunnels → Create a tunnel**, choose **Cloudflared**,
   and name it (e.g. `vector`).
2. On the install screen, copy the token (the long string after `--token`). You don't need to run their install command.
3. Add a **public hostname**: pick a subdomain (e.g. `flights.yourdomain.com`), set **Service** to `HTTP` and the URL
   to `vector:8787`.
4. On the homelab, next to `compose.yaml`, create a file named `.env`:

   ```
   COMPOSE_PROFILES=public
   TUNNEL_TOKEN=paste-the-token-here
   ```

5. Run `docker compose up -d`. The link works within a minute.

`.env` is in `.gitignore` and the server never serves it. Keep the token private: anyone who has it can point your
hostname somewhere else. If it leaks, delete the tunnel in Cloudflare and make a new one.

## Run it without Docker

```bash
python3 server.py
```

Then open http://localhost:8787. Needs Python 3.8+ and `curl`. Set `HOST=0.0.0.0` to allow other machines to connect.

`python3 test_server.py` checks the server (it uses a stand-in for the data sources, so it needs no network).

## Data sources

- Positions: [adsb.fi](https://adsb.fi) open data (non-commercial use), falling back to [adsb.lol](https://adsb.lol), which also answers searches by plane type
- Routes and airports: adsb.lol route database (the flight finder downloads its full list once a day, about 6 MB) · Weather: aviationweather.gov · Radar: RainViewer · ISS: wheretheiss.at
- Map: NASA Black Marble, Esri World Imagery, OpenFreeMap / OpenStreetMap, AWS terrain tiles

Everything is community or public data: routes can be wrong (airlines reuse flight numbers) and arrival times are
estimates, typically within ±10 minutes once the aircraft is cruising. When an airline flight has no usable route,
the page guesses from its heading, height and where that airline flies, and says how sure it is: one place, two when it's
torn, or "Not sure". In a test on 3,353 flights with their routes hidden, "Likely" was right 93% of the time, "Maybe" 70%
and one of the two places 78%. It never guesses for private operators or aircraft whose owners asked not to be tracked.
