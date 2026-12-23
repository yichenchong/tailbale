# Deploying tailBale

## Prerequisites

- **A Linux host** with Docker installed
- **Domain** managed in Cloudflare (e.g. `mydomain.com`)
- **Cloudflare API token** scoped to your zone with Zone:Read and DNS:Edit permissions
- **Tailscale account** with both:
  - a reusable auth key from the admin console
  - an API key for tailnet device management
- SSH or terminal access to the host

## Option A: deploy.sh (recommended)

### 1. Clone the repo on your server

```bash
cd /opt
git clone <your-repo-url> tailbale
cd tailbale
```

### 2. Build and start

```bash
# Safe for first-time deploys, upgrades, and non-executable checkouts:
bash ./deploy.sh

# Optional host port, host data path, or runtime override:
HOST_PORT=6790 HOST_DATA_DIR=/opt/tailbale/data COOKIE_SECURE=true bash ./deploy.sh
```

> `deploy.sh` delegates to `redeploy.sh`, which builds both images from the
> repository checkout and replaces any existing `tailbale` container. The script
> forwards the runtime variables listed below (`HOST`, `PORT`, `COOKIE_SECURE`,
> `CORS_ORIGINS`, `JWT_EXPIRY_HOURS`, the login rate-limit settings, and
> data/socket settings).
>
> If you prefer Compose, set `HOST_DATA_DIR` explicitly and use
> `HOST_DATA_DIR=/opt/tailbale/data docker compose -f docker-compose.prod.yml up -d --build`
> (or the v1 `docker-compose` binary). Do not switch between Compose and
> `deploy.sh` without first stopping/removing the container created by the other
> mode; they use different Docker ownership metadata and can otherwise conflict
> on the container name or host port.

### 3. Access the setup wizard

By default the orchestrator publishes **only on `127.0.0.1` (loopback)** — it
controls the Docker socket (host-root), so it must not be reachable in cleartext
on your LAN. Choose how to reach it over your tailnet:

- **HTTPS via `tailscale serve` (recommended):** on the host, run
  `tailscale serve --bg 443 http://127.0.0.1:6780`, then open
  `https://<machine>.<tailnet>.ts.net`. Real cert, tailnet-only, and the session
  cookie auto-upgrades to `Secure` (via `X-Forwarded-Proto`). See "Network access" below.
- **Plain ip:port over the tailnet:** set `BIND_ADDR=<your-tailnet-ip>` (e.g.
  `100.x.y.z`) and open `http://<tailnet-ip>:6780`. WireGuard encrypts the wire,
  but there is no TLS/HSTS and the browser shows "not secure".
- **Local only:** open `http://localhost:6780` on the host itself.

The first-time setup wizard will walk you through:

1. **Account** — create your admin username and password
2. **Domain** — enter your base domain (e.g. `mydomain.com`)
3. **Cloudflare** — zone ID and API token (Zone:Read + DNS:Edit)
4. **ACME Email** — for Let's Encrypt certificate registration
5. **Tailscale** — your reusable auth key and API key
6. **Docker** — socket path (default is correct for most Linux hosts)

### 4. Verify

- Check the dashboard at your chosen address (see step 3 — e.g. `https://<machine>.<tailnet>.ts.net` via `tailscale serve`, or `http://localhost:6780` on the host)
- Go to **Discover** to see your running containers
- Use **Expose** to create your first service

### Rebuilding the Orchestrator

```bash
cd /opt/tailbale
git pull
bash ./deploy.sh
```

---

## Option B: Manual Docker Run

If you prefer to run the Docker commands manually:

### 1. Build the image

```bash
cd /opt/tailbale
docker build -t tailbale:latest .
```

### 2. Build the edge image

```bash
docker build -t tailbale-edge:latest --label "tailbale.version=$(tr -d '\n' < VERSION)" ./edge
```

### 3. Run the orchestrator

```bash
docker run -d \
  --name tailbale \
  --label tailbale.main=true \
  --restart unless-stopped \
  -p 127.0.0.1:6780:8080 \
  -v /opt/tailbale/data:/data \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -e DATA_DIR=/data \
  -e HOST_DATA_DIR=/opt/tailbale/data \
  -e PORT=8080 \
  tailbale:latest
```

> **Important**: `HOST_DATA_DIR` must be set to the **host-side** absolute path
> of the data directory. tailBale creates edge containers via the Docker socket,
> and Docker resolves bind-mount paths on the host — not inside the orchestrator
> container. Without this variable, edge container creation will fail with
> "bind source path does not exist".

Then reach it as described in "Access the setup wizard" above (loopback by default — e.g. `http://localhost:6780` on the host, or your tailnet address) to complete setup.

### Rebuilding the Orchestrator
```bash
docker build -t tailbale:latest .
docker build -t tailbale-edge:latest --label "tailbale.version=$(tr -d '\n' < VERSION)" ./edge
docker rm -f tailbale || true
docker run -d \
  --name tailbale \
  --label tailbale.main=true \
  --restart unless-stopped \
  -p 127.0.0.1:6780:8080 \
  -v /opt/tailbale/data:/data \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -e DATA_DIR=/data \
  -e HOST_DATA_DIR=/opt/tailbale/data \
  -e PORT=8080 \
  tailbale:latest
```

Or use the convenience script directly (auto-detects the host data path, forwards
documented runtime overrides, and is safe on first deploy, even if the scripts
are not executable):

```bash
bash ./deploy.sh
```

If you switch between manual/Compose deployments and `deploy.sh`, stop and remove
the container from the previous mode first so Docker does not keep the old
container name or host port reserved.

---

## Data & Volumes

| Host path | Container path | Purpose |
|---|---|---|
| `/opt/tailbale/data` | `/data` | SQLite DB, secrets, certs, generated configs, Tailscale state |
| `/var/run/docker.sock` | `/var/run/docker.sock` | Docker API access (required to manage edge containers) |

The `/data` volume contains everything persistent. Back it up regularly.

## Security

The JWT signing secret is **auto-generated on first startup** and stored in
`/data/secrets/.jwt_secret`. It never needs to be configured manually. To
invalidate all sessions, delete that file and restart the container — a new
secret will be generated automatically.

### Network access & exposure

The orchestrator wields the Docker socket, so an authenticated session on it is
effectively host-root. It therefore publishes on **`127.0.0.1` only by default**
(`BIND_ADDR`), and the session cookie's `Secure` flag is auto-enabled whenever the
request arrives over HTTPS (honoring `X-Forwarded-Proto`).

To reach it over your tailnet with real HTTPS, run on the host:

```bash
tailscale serve --bg 443 http://127.0.0.1:6780
```

This config lives in the host's `tailscaled`, **not** in the container: you set it
once, it survives container restarts/redeploys (the loopback port is stable), and
it self-heals when the app comes back up (a brief 502 while the container is down).
It is not re-created per deploy, so it never accumulates. Remove it with
`tailscale serve --https=443 off` only if you uninstall tailBale. Avoid
`tailscale funnel` for the admin UI — that exposes it to the public internet.

## Environment Variables Reference

| Variable | Required | Default | Description |
|---|---|---|---|
| `HOST_DATA_DIR` | **Yes** for Compose/manual Docker; auto-detected by `deploy.sh` | repo `data` directory for `deploy.sh` | Absolute host-side path to the data directory. `deploy.sh` resolves relative values before passing them to Docker; Compose requires an explicit absolute value and uses it for both the `/data` bind mount and edge-container bind sources. |
| `DATA_DIR` | No | `/data` | Data directory inside the container |
| `JWT_EXPIRY_HOURS` | No | `24` | Session duration in hours |
| `LOGIN_MAX_FAILURES` | No | `5` | Consecutive failed logins from a client before further attempts are rejected with HTTP 429 for the lockout window. A successful login resets the count. |
| `LOGIN_LOCKOUT_SECONDS` | No | `60` | Lockout window (seconds) applied once `LOGIN_MAX_FAILURES` is hit. |
| `COOKIE_SECURE` | No | `false` (auto on HTTPS) | Force the session cookie's `Secure` flag. Auto-enabled when the request arrives over HTTPS (incl. `X-Forwarded-Proto`); set `true` to force it always. |
| `CORS_ORIGINS` | No | `(empty — CORS middleware disabled; same-origin only)` | Comma-separated allowed origins |
| `PORT` | No | `8080` | Container listen port |
| `HOST_PORT` | No | `6780` | Host port the admin UI is published on: the full mapping is `BIND_ADDR:HOST_PORT` → container `PORT`. Reach the UI at `http://<host-or-tailnet-ip>:HOST_PORT`. |
| `HOST` | No | `0.0.0.0` | Listen address **inside the container** (leave as `0.0.0.0`; Docker forwards the published port to it) |
| `BIND_ADDR` | No | `127.0.0.1` | Host interface the published port binds to. Loopback by default; set to your tailnet IP for `http://<tailnet-ip>:HOST_PORT`, or `0.0.0.0` to expose on all host interfaces. |
| `DOCKER_SOCKET_PATH` | No (Compose only) | `/var/run/docker.sock` | Host-side Unix socket path that Compose bind-mounts into the container at `/var/run/docker.sock`. Use this when Docker's socket is not at `/var/run/docker.sock`; the in-app Docker socket setting can stay at the default because the container path is unchanged. |
| `DOCKER_SOCKET` | No (`deploy.sh`/`redeploy.sh` only) | `unix:///var/run/docker.sock` | Docker socket URL used by `redeploy.sh` to decide which Unix socket to bind-mount into the container. The orchestrator itself does **not** read this env var — its effective socket is configured in the in-app setup wizard (stored in the DB as `docker_socket_path`). If you override this to a non-default path, also update the socket in Settings. Compose ignores this; use `DOCKER_SOCKET_PATH` there. |

## Updating

```bash
cd /opt/tailbale
git pull
bash ./deploy.sh
```

Your data in `/data` is preserved across rebuilds.

## In-app updates (Linux Compose)

In-app updates are opt-in. They use the official public `ghcr.io/yichenchong/tailbale`
image on Linux amd64 or arm64, Docker Compose v2.24.4 or newer, Python 3.10+
and systemd on the Docker host. Use a local rootful Docker daemon without user
namespace remapping. A stable GitHub release must contain
`tailbale-update.json`. Source-built, development and standalone `docker run`
installs continue to use their existing upgrade procedures.

Use a trusted checkout in `/opt/tailbale`, writable only by trusted host
administrators. Create a host `.env` there with your existing production
settings, including the **same canonical, absolute** `HOST_DATA_DIR` (not a
symlink) and any `HOST_PORT`, `BIND_ADDR`, `PORT` or `DOCKER_SOCKET_PATH`
overrides. Use the same Compose project
name as your running install (set `COMPOSE_PROJECT_NAME` in `.env` if customized).
Before enabling in-app updates on **any existing install**, back up your
deployment: the initial Compose cutover bypasses the update helper and its
database backup. Run the pin and pull commands below while the old container
is still running. Initialization keeps an existing pin or pins the latest
published release. Check the running version at `/api/version` and compare
it with the version printed by the `docker run` command below. **Do not proceed**
if the pinned image is older than the running version or you cannot verify
both versions. When migrating from `deploy.sh` or `docker run`, stop and remove
only the old orchestrator after those checks pass. Leave its data, networks,
and edge containers in place. If the stored Docker socket path was custom, set
**Settings → Docker** to `unix:///var/run/docker.sock` after the switch: Compose
binds the socket at that path inside the container regardless of the host path.
Verify Docker discovery before enabling the timer.

```bash
cd /opt/tailbale
docker_context=default  # Set this to the root-owned local context the updater will use.
sudo python3 update-tailbale.py --project-dir /opt/tailbale --init
sudo docker --context "$docker_context" compose --env-file .env --env-file .tailbale-image.env \
  -f docker-compose.prod.yml -f docker-compose.update.yml pull tailbale
sudo docker --context "$docker_context" run --rm --entrypoint cat \
  "$(sudo sed -n 's/^TAILBALE_IMAGE=//p' .tailbale-image.env)" /app/VERSION
# Continue only after verifying the pinned version is not older.
# If migrating from deploy.sh or docker run, stop and remove the old orchestrator now.
sudo docker --context "$docker_context" compose --env-file .env --env-file .tailbale-image.env \
  -f docker-compose.prod.yml -f docker-compose.update.yml up -d --no-deps --remove-orphans=false tailbale
sudo install -m 0644 deploy/tailbale-update.{service,timer} /etc/systemd/system/
```

For a checkout elsewhere, adjust `WorkingDirectory` and `ExecStart` in the
installed service. The helper uses the `default` context unless overridden.
If the daemon uses a different Docker context, configure
`DOCKER_CONTEXT` in the drop-in's `[Service]` section to the same context
used above. For a daemon managed by a unit other than `docker.service`, set
`DOCKER_SERVICE` to its unit in `[Service]`, and add `After=` and `PartOf=`
for that unit under `[Unit]`. This prevents the timer from starting Docker
through its socket and stops an in-flight updater when the daemon is stopped.

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now tailbale-update.timer
```

The helper is installed on the host and is not upgraded by
the in-app flow; refresh it and the unit files from a trusted checkout when
upgrading updater tooling.

In Tailbale, open **Settings → Updates**, check for a release, review the
release notes and confirm the update. The helper pulls the exact published
digest, stops only the orchestrator, and takes a final SQLite backup under
`HOST_DATA_DIR/updates` before starting the new image. Apply pending Compose
changes separately before using the updater. The admin UI is unavailable while
the backup runs and the new image starts. The job result
persists across restarts. On failure, see
`sudo journalctl -u tailbale-update.service`. Backups contain application data;
keep the directory private and prune old backups according to your retention needs.

Automatic rollback is limited to releases explicitly marked compatible with the
previous running image's schema and within the same major version. The updater
does not overwrite the live database with a backup. An incomplete switch or
rollback can be retried after temporary Docker failures. If the job requires
manual recovery, further in-app updates are blocked until it is resolved.
Consult the release notes and the prior digest and backup path in
`HOST_DATA_DIR/updates/job.json`. If `HOST_DATA_DIR` has changed, the
project's `.tailbale-update/active-queue` points to the original `updates`
directory. Restore the original `HOST_DATA_DIR` and Compose settings before
starting the recovered orchestrator. If the update failed before a backup was
recorded, the new image did not start: verify the existing database and restart
the previous image without restoring a backup. For a database restore:

1. Stop **both** `tailbale-update.timer` and `tailbale-update.service`, then stop
   only the Compose `tailbale` service in the **same Docker context** as the updater.
   Confirm the container stopped before touching the database files.

   ```bash
   cd /opt/tailbale
   docker_context=default  # Use the context configured for the host updater.
   sudo systemctl stop tailbale-update.timer tailbale-update.service
   sudo docker --context "$docker_context" compose --env-file .env --env-file .tailbale-image.env \
     -f docker-compose.prod.yml -f docker-compose.update.yml stop tailbale
   ```
2. Move the failed `db/tailbale.db` and any accompanying `-wal`, `-shm`, or
   `-journal` files together to a private recovery directory. Restore the
   recorded SQLite backup as `db/tailbale.db`, preserving ownership and permissions.
3. Set `TAILBALE_IMAGE` in `.tailbale-image.env` to the full `prior_image`
   reference from `job.json`. From the project directory, recreate only the
   orchestrator, then verify its version and health. Do not use `compose start`,
   which would restart the failed container without applying the restored pin.

   ```bash
   sudo docker --context "$docker_context" compose --env-file .env --env-file .tailbale-image.env \
     -f docker-compose.prod.yml -f docker-compose.update.yml \
     up -d --no-deps --remove-orphans=false tailbale
   ```
4. Record the recovery and restart the timer. Do not remove `updates/job.json`;
   the updater keeps the request ID so a browser retry cannot repeat the failed
   update. Retain the backup and failed files until satisfied.

   ```bash
   sudo env DOCKER_CONTEXT="$docker_context" \
     python3 update-tailbale.py --project-dir /opt/tailbale --acknowledge-recovery
   sudo systemctl start tailbale-update.timer
   ```

Keep independent backups for disaster recovery.

For maintainers: the version workflow waits for CI on `main` and makes the
GitHub release public only after the exact registry digest is anonymously
readable. If GHCR denies the lookup on the very first run, verify in the
package owner's account that `tailbale` does not exist, then manually run
**Publish Tailbale image** with `bootstrap_first_package` enabled. Do not use
that option to retry an existing package; grant the repository package access
instead. Once the package exists, make it public and retry the staged draft
with bootstrap off. To retry an existing updater-capable tag
(including one skipped by the publishing queue), run **Publish Tailbale image**
with the corresponding version. Retries also require a version-only bump on
`main` whose parent passed push CI. Set repository
variable `TAILBALE_ROLLBACK_SAFE_VERSION` to that exact target version *before*
publication only if rolling back from it to every supported earlier
same-major version is safe with the updated database. Otherwise leave it unset.

## Pushing Images to a Registry

When you're ready to push images (e.g. to GitHub Container Registry):

```bash
# Tag and push orchestrator
docker tag tailbale:latest ghcr.io/<your-username>/tailbale:latest
docker push ghcr.io/<your-username>/tailbale:latest

# Tag and push edge image
docker tag tailbale-edge:latest ghcr.io/<your-username>/tailbale-edge:latest
docker push ghcr.io/<your-username>/tailbale-edge:latest
```

The orchestrator **always builds the edge image locally** from the bundled
`/app/edge-image` context (`image_builder.ensure_edge_image` checks the local
`tailbale-edge:latest` tag's `tailbale.version` label and rebuilds on mismatch —
it never pulls). Repointing the `EDGE_IMAGE` constant at a registry ref alone
does **not** switch to pulling; you would also have to change `ensure_edge_image`
to pull the image instead of building it. Pushing images to a registry is only
needed to share/back up the built artifacts, not for the default self-hosted flow.

## Troubleshooting

- **"bind source path does not exist"**: `HOST_DATA_DIR` is missing or wrong. Set it to the host path of your data directory (e.g. `/opt/tailbale/data`). `deploy.sh` resolves relative paths to absolute paths; Docker Compose now requires `HOST_DATA_DIR` explicitly so it cannot accidentally use the caller's working directory.
- **Can't connect to Docker**: Ensure the Docker socket is mounted. With Compose, set `DOCKER_SOCKET_PATH` if the host socket is not `/var/run/docker.sock`; with `deploy.sh`, set `DOCKER_SOCKET` and then update the in-app Docker socket setting to match. With manual `docker run`, adjust the `-v` socket bind mount and the in-app setting together.
- **Edge container won't start**: Check the Tailscale auth key is valid and reusable; the API key is also required during setup but is not used for login
- **Certs not issuing / Cloudflare test fails**: Verify the Cloudflare API token is scoped to the zone and has Zone:Read plus DNS:Edit permissions
- **DNS records not updating**: Check Cloudflare zone ID matches your domain
- **Invalidate all sessions**: Delete `/data/secrets/.jwt_secret` and restart the container
