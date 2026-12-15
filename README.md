<p align="center"><img src="assets/logo.svg" alt="FunFile Docker logo" width="128"></p>

# FunFile Seedbox IP (Docker)

A small Docker container that keeps the seedbox IP list on your FunFile account
in step with your public IP, so torrents keep working when your ISP changes
your address. No Home Assistant needed.

(Using Home Assistant? See the
[FunFile Seedbox IP integration](https://github.com/diytechtrek/funfile-ha) instead.)

## Features

- Checks your public IP on a schedule; two independent lookup services must agree
- Adds the new IP and removes the old one, or replaces the whole list
- Keeps addresses you list (a remote seedbox, say) untouched
- Optional IPv6
- Check-only mode: logs a warning instead of changing your list
- Optional webhook when your list changes (Discord, ntfy, Home Assistant, ...)
- Manual commands: `update`, `list`, `add`, `remove`, `replace`, `status`
- Docker health check: unhealthy when checks fail or your IP is not on FunFile
- No dependencies beyond Python; runs as a non-root user; amd64, arm64 and armv7

## Quick start

1. Get your API key and secret from your FunFile account.
2. Make a folder with [`docker-compose.yml`](docker-compose.yml) and a `.env`
   file copied from [`.env.example`](.env.example). Fill in `FUNFILE_API_KEY`
   and `FUNFILE_SECRET`.
3. Start it:

   ```sh
   docker compose up -d
   docker compose logs -f
   ```

Or with plain `docker run`:

```sh
docker run -d --name funfile-ip --restart unless-stopped \
  -e FUNFILE_API_KEY=your-key -e FUNFILE_SECRET=your-secret \
  -v funfile-data:/data \
  ghcr.io/diytechtrek/funfile-docker:latest
```

On Unraid, Synology, TrueNAS or Portainer, add a container from
`ghcr.io/diytechtrek/funfile-docker:latest`, set the variables below and map
a folder or volume to `/data`. If you map a host folder, it must be writable by
user ID 1000.

## Settings

All settings are environment variables.

| Variable | Default | What it does |
|---|---|---|
| `FUNFILE_API_KEY` | *(required)* | Your FunFile API key. |
| `FUNFILE_SECRET` | *(required)* | Your FunFile API secret. |
| `FUNFILE_API_KEY_FILE`, `FUNFILE_SECRET_FILE` | | Read the key or secret from a file instead (Docker secrets). See [`docker-compose.secrets.yml`](docker-compose.secrets.yml). |
| `AUTO_UPDATE` | `true` | `false`: only check the IP and log a warning when it is missing from FunFile. Push it with `docker exec funfile-ip funfile-ip update`. |
| `UPDATE_MODE` | `add` | `add`: add your new IP, leave the rest. `replace`: overwrite the list with your current IP plus `KEEP_IPS`. |
| `REMOVE_PREVIOUS` | `true` | In add mode, remove the IP this container added before. IPs you added yourself are never touched. |
| `KEEP_IPS` | | Comma separated public IPs that are never removed and always included in replace mode. |
| `INCLUDE_IPV6` | `false` | Also register your public IPv6 address. |
| `CHECK_INTERVAL` | `10` | Minutes between public IP checks (1–1440). This asks the IP lookup services, not FunFile. |
| `LIST_REFRESH` | `6` | Hours between re-reads of your FunFile list while your IP stays the same, to notice edits made on the website. `0` = never. |
| `WEBHOOK_URL` | | If set, a JSON message is POSTed here each time your list changes. |
| `RUN_ONCE` | `false` | Check once and exit (exit code 0 or 1), for cron or scheduled tasks. |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`. |
| `TZ` | `UTC` | Time zone for log timestamps, e.g. `Europe/London`. |

## Commands

Run these against the running container:

```sh
docker exec funfile-ip funfile-ip status          # last check, public IP, list, errors
docker exec funfile-ip funfile-ip list            # read your list from FunFile (changes nothing)
docker exec funfile-ip funfile-ip update          # detect your IP and push it now
docker exec funfile-ip funfile-ip add 81.2.69.10
docker exec funfile-ip funfile-ip remove 81.2.69.10
docker exec funfile-ip funfile-ip replace 81.2.69.10 94.142.241.2
```

## Webhook

When your list changes, the container POSTs JSON like this to `WEBHOOK_URL`:

```json
{
  "event": "funfile_ip_updated",
  "message": "FunFile seedbox IP is now 81.2.69.20",
  "old_ips": ["81.2.69.10"],
  "new_ips": ["81.2.69.20"],
  "seedbox_ips": ["81.2.69.20", "94.142.241.2"],
  "content": "FunFile seedbox IP is now 81.2.69.20",
  "text": "FunFile seedbox IP is now 81.2.69.20"
}
```

A Discord webhook URL works as is (it shows `content`). So does a Home
Assistant webhook trigger, if you use both.

## Registering a VPN's IP

To register the IP of a VPN container (such as gluetun) instead of your home IP,
share its network so the lookups go through the VPN:

```yaml
    network_mode: "container:gluetun"
```

## How often FunFile is contacted

- **Your IP changes** (or your current IP is missing from the last list read): a
  read, an add, a remove of the old IP if needed, and a read to confirm.
- **Your IP stays the same:** one read per `LIST_REFRESH` period; none if it is `0`.
- **Restarts** do not trigger a read: the last list is remembered in `/data`.
- **Wrong credentials:** the container logs an error and waits at least an hour
  before trying again.

## Security

- Your secret is never sent: it only signs requests. It is never logged.
- Requests go only to `https://www.funfile.org/api`, over HTTPS, and redirects are never followed.
- Only public IP addresses are accepted (no private, local, carrier-grade NAT or reserved ranges).
- Your public IP is trusted only when two independent lookup services agree on it.
- No more than 20 requests a minute are sent to FunFile, whatever triggers them.
- If FunFile keeps failing, the container waits longer between tries (up to an hour).
  If your IP still isn't on the list right after it was added, it waits an hour
  before adding it again rather than trying on every check.
- Settings saved in `/data` are checked when read back: only public IPs are used.
- The container runs as an unprivileged user, and the compose files also make its
  filesystem read-only (except `/data`) and drop all extra privileges.
- The base image and the GitHub build tools are pinned to exact versions;
  Dependabot proposes updates.
- Anyone who can run `docker inspect` on your server can see environment
  variables. To keep the key and secret out of them, use the `_FILE` settings
  (see `docker-compose.secrets.yml`). Keep your `.env` file private.
- The logs show your public IP. Remove it before posting logs publicly.

## Building it yourself

```sh
docker build -t funfile-docker .
pip install pytest && pytest      # run the tests
```

Pushing to `main` (or a `v*` tag) builds and publishes the multi-arch image to
GitHub Container Registry through `.github/workflows/docker.yml`.

## Credits and license

Request signing follows the
[FunFile API CLI](https://github.com/FunFile-FF/funfile_api).
Like that project, this is licensed under the GNU GPL v3.0; see `LICENSE`.
