# Vector Flight Tracker

Live 3D flight tracker: type a flight number (UA 782, DL 1234…) and follow the aircraft on a night-lights or satellite
map, with chase, orbit and cockpit cameras, the path flown, arrival estimate, destination weather, nearby traffic,
weather radar, the day/night line and the ISS.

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

## Share a public link (Cloudflare Tunnel)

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

## Data sources

- Positions: [adsb.fi](https://adsb.fi) open data (non-commercial use), falling back to [adsb.lol](https://adsb.lol)
- Routes: adsb.lol route database · Weather: aviationweather.gov · Radar: RainViewer · ISS: wheretheiss.at
- Map: NASA Black Marble, Esri World Imagery, OpenFreeMap / OpenStreetMap, AWS terrain tiles

Everything is community or public data: routes can be wrong (airlines reuse flight numbers) and arrival times are
estimates, typically within ±10 minutes once the aircraft is cruising.
