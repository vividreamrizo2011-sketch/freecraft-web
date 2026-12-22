# freecraft-web

Browser- and Java-playable Minecraft server that runs on Render's free tier — no paid hosting, no PC left on.

- **Play in a browser:** open the Eaglercraft 1.8.8 web client, go to **Multiplayer → Direct Connect**, and join `wss://<your-service>.onrender.com/` (the exact address is shown on the site's landing page).
- **Play in Java 1.21.11:** download `java-bridge/FreecraftJavaBridge.exe` (or run it from the landing page), wait for **Ready!**, then join `127.0.0.1` in Minecraft Java 1.21.11. The bridge is a small Windows TCP-to-WebSocket tunnel; Render exposes no public TCP port, so a direct connection to the Render hostname is not possible.
- **Stack:** Paper 1.12.2 (build 1620) + Java 17 + EaglerXServer 1.1.1 + EaglerWeb 1.1.1 + ViaVersion/ViaBackwards 5.13.2 + ViaRewind 4.2.1.
- **World storage:** private Hugging Face dataset `Vividream/freecraft-world`, file `world/latest.zip`, downloaded on boot and re-uploaded when the last player leaves, every `BACKUP_EVERY_MIN` minutes while players are online, and on graceful shutdown.

## How it works

Render runs the container at `https://<service>.onrender.com`:

- `/` is a small landing page served by EaglerWeb with both the browser WebSocket address and Java 1.21.11 bridge instructions.
- `wss://<service>.onrender.com/` is the Eaglercraft WebSocket endpoint (EaglerXServer injects into Paper's port, so one port serves both HTTP and WebSocket).
- Render only routes HTTP/WebSocket to one container port. `docker/gateway.py` listens on `$PORT` (10000), peels off WebSocket path `/java` as a raw TCP tunnel to Paper on `127.0.0.1:$BACKEND_PORT` (10001), and forwards everything else byte-for-byte to EaglerXServer/EaglerWeb. EaglerXServer's `dual_stack: true` passes the tunneled vanilla handshake to Paper, where ViaVersion/ViaBackwards translates Java 1.21.11 down to 1.12.2.
- `java-bridge/FreecraftJavaBridge.cs` (compiled to `FreecraftJavaBridge.exe`) runs on the player's PC, wakes the server via `/`, listens on `127.0.0.1:25565`, and relays raw Minecraft TCP bytes over `wss://<service>.onrender.com/java`. The server and player world/player data are shared between browser and Java clients.
- On boot the entrypoint downloads `world/latest.zip` from Hugging Face, starts the gateway and Paper, and runs a 1-minute activity tick. When players are online it marks the world dirty and saves at most every `BACKUP_EVERY_MIN` minutes; when the last player leaves it saves immediately (normally giving the upload many minutes before Render's 15-minute idle spin-down). Each save uses RCON (`save-off` / `save-all`), zips the world, uploads it to Hugging Face, then re-enables saving.
- Backups are skipped when nobody is online and nothing changed, so an idle server doesn't churn HF commits.
- RCON is bound to `127.0.0.1` with a fresh random password per boot. `docker/config/log4j2.xml` filters out the per-second "Rcon connection from" lines caused by Render's port scanner probing loopback ports.
- EaglerXServer keeps its raw socket address (`forward_ip: false`) because Render's `/` health checks carry no `X-Forwarded-For` header. Render appends to `X-Forwarded-For` rather than replacing it, so trusting the first value is spoofable; `X-Real-IP` is not present. Render's Docker proxy connects from `10.219.27.224` (not loopback), so all players and health checks would share one rate-limit bucket; all listener rate limits are therefore disabled in `listener.yml` (`MC_MAX_PLAYERS` still applies).
- The landing page is also used as the Render HTTP health check, so a deploy is marked live only once Paper and EaglerWeb are actually serving (the first boot on 0.1 CPU takes ~2 minutes).
- On `SIGTERM` (Render spin-down or deploy) it attempts one last save (skipped if idle/clean), uploads, and stops Paper gracefully. Render's free tier allows the default 30 s shutdown window, and on 0.1 CPU a cold Python + HF upload can exceed it, so the player-leave save — not the shutdown save — is the reliable last save.

## Free-tier behaviour (important)

- Render free web services **spin down after 15 minutes without inbound traffic** and wake on the next HTTP request or WebSocket connection. The first join after sleeping can take ~2 minutes; if it times out, open the landing page or retry the join and wait.
- Free instance hours are pooled per workspace (750 h/month). Setting `KEEPALIVE=1` keeps the instance hot by pinging itself every 8 minutes, but one always-on service consumes ~730 h of the 750 h pool — anything else running in the workspace will compete for those hours.
- The free instance has 0.1 CPU / 512 MB RAM. The server runs Java with `-Xmx320M` (measured RSS ~380 MB). Keep `MC_MAX_PLAYERS` and `MC_VIEW_DISTANCE` low.
- Render only exposes HTTP/WebSocket; native Java clients use the local bridge to `127.0.0.1:25565`. On the free tier the bridge's wake request can take ~2 minutes; wait for **Ready!** before joining in Minecraft.

## Environment variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `HF_TOKEN` | *(required for backups)* | Hugging Face token with write access to the dataset repo. Passed at runtime, never baked into the image. |
| `HF_BACKUP_REPO` | *(empty)* | Dataset repo, e.g. `Vividream/freecraft-world`. If empty, the world is not persisted. |
| `HF_WORLD_PATH` | `world/latest.zip` | File path inside the dataset repo. |
| `BACKUP_EVERY_MIN` | `30` | Max minutes between saves while players are online. The world is also saved within about a minute after the last player leaves. |
| `KEEPALIVE` | `0` | `1` self-pings every 8 min to prevent spin-down (see tradeoff above). |
| `BACKEND_PORT` | `PORT + 1` | Loopback port Paper/EaglerXServer listens on behind `gateway.py`. |
| `MC_MEMORY_MB` | `320` | Java `-Xmx` in MB. |
| `MC_MAX_PLAYERS` | `8` | `max-players`. |
| `MC_VIEW_DISTANCE` | `4` | `view-distance`. |
| `MC_MOTD` | `freecraft \| web survival` | Server MOTD and landing page tagline. |
| `MC_DIFFICULTY` | `1` | Difficulty (0 peaceful … 3 hard). |
| `MC_GAMEMODE` | `0` | 0 survival, 1 creative, 2 adventure, 3 spectator. |
| `MC_ALLOW_NETHER` | `false` | Whether nether portals work. |
| `MC_SEED` | *(random)* | Optional fixed world seed for fresh worlds. |
| `MC_WHITELIST` | *(empty)* | Comma-separated usernames, e.g. `Vividream,Alice`. Note the server runs `online-mode=false` for browser clients, so names can be spoofed; use the whitelist to lock it to known players. |

## Files

- `Dockerfile` — pinned downloads for Paper/plugins, installs `huggingface_hub`, pre-patches Paperclip at build time so the first 0.1-CPU boot is fast.
- `docker/entrypoint.sh` — boot flow: restore world, generate `server.properties` and landing page, start gateway + Java, activity tick + backup loop, keepalive, graceful `SIGTERM` shutdown.
- `docker/gateway.py` — single-port gateway: `/java` WebSocket-to-TCP tunnel for native Java clients, transparent forwarding to EaglerXServer/EaglerWeb for everything else.
- `docker/backup.py` — stdlib RCON client, world zipper, HF download/upload, idle skip and dirty marker.
- `docker/index.html` — landing page template (`__WSS__`, `__MOTD__`).
- `java-bridge/FreecraftJavaBridge.cs` + `.exe` — Windows local bridge for Minecraft Java 1.21.11 (listens on `127.0.0.1:25565`, relays via `wss://<host>/java`). Compiled with the built-in .NET Framework `csc.exe`; no runtime install needed on Windows 10/11.
- `docker/config/EaglercraftXServer/` — pre-tuned EaglercraftX config (name, MOTD, proxy IP forwarding, rate limits).
- `docker/config/log4j2.xml` — Paper log config that drops Render's RCON port-scan log spam.
- `render.yaml` — optional Render Blueprint with the same settings as the CLI deployment.

## Deploying

With the Render CLI:

```bash
render services create --name freecraft --type web_service --runtime docker \
  --repo https://github.com/vividreamrizo2011-sketch/freecraft-web --branch main \
  --plan free --region oregon --health-check-path / \
  --env-var HF_TOKEN=<token> \
  --env-var HF_BACKUP_REPO=Vividream/freecraft-world \
  --env-var HF_WORLD_PATH=world/latest.zip \
  --env-var BACKUP_EVERY_MIN=30 --env-var KEEPALIVE=0 \
  --env-var MC_MEMORY_MB=320 --env-var MC_MAX_PLAYERS=8 \
  --env-var MC_VIEW_DISTANCE=4 --confirm --output json
```

Or create a Blueprint from `render.yaml` in the Render dashboard and fill in `HF_TOKEN`.

## Local test

The entrypoint can be exercised without Docker, given a base directory containing `paper.jar`, `cache/`, `plugins/*.jar`, `config/EaglercraftXServer`, `server-icon.png`, `backup.py`, `gateway.py`, `entrypoint.sh` and `index.html`:

```bash
FC_BASE=/path/to/base DATA_DIR=/tmp/fc-data PORT=25568 RCON_PORT=25578 \
RENDER_EXTERNAL_URL=https://freecraft-test.onrender.com \
HF_TOKEN=... HF_BACKUP_REPO=Vividream/freecraft-world \
bash docker/entrypoint.sh
```

Open `http://127.0.0.1:25568/` for the landing page. Tested with restore, backup, idle skip, and `SIGTERM` final save/upload/stop.
