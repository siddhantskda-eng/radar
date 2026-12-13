# Deploying Radar

Radar is one process (`radar serve`): the scheduler, the link service that answers the
links in emails (port 8600) and the web UI (port 8501). Everything it keeps is in `data/`.

## Docker Compose

```sh
cp config.example.yaml config.yaml     # edit email.from, sender, models, public_base_url
cp .env.example .env                   # OPENAI_API_KEY, LINK_SECRET, SMTP_PASSWORD or RESEND_API_KEY
echo "LINK_SECRET=$(openssl rand -hex 32)" >> .env
mkdir -p data && sudo chown 1000:1000 data   # the container runs as uid 1000
docker compose up -d
docker compose exec radar radar init         # creates the database and data/profile.md
docker compose exec radar radar doctor
docker compose logs -f
```

Both ports are published on 127.0.0.1 only. Commands run inside the container:
`docker compose exec radar radar competitor add Acme acme.io`.

Upgrading: `git pull && docker compose up -d --build`. The database is migrated when Radar
starts. Back up by copying `data/` (stop the container first, or use
`sqlite3 data/radar.db ".backup backup.db"`).

## Email links over HTTPS

Confirm, feedback, mute and unsubscribe links point at `email.public_base_url`. For links
that work from any device, serve the link service on a public HTTPS name and set
`public_base_url` to it. With [Caddy](https://caddyserver.com) on the same machine:

```
# /etc/caddy/Caddyfile
radar-links.your-domain.com {
    reverse_proxy 127.0.0.1:8600
}
```

```yaml
# config.yaml
email:
  public_base_url: "https://radar-links.your-domain.com"
```

Expose only the link service. Its pages show one button and change nothing until it is
pressed, and every link is signed with `LINK_SECRET`.

## The web UI

The UI has no login: keep it private. Use an SSH tunnel
(`ssh -L 8501:127.0.0.1:8501 your-server`, then open http://localhost:8501), a VPN, or
basic auth at the proxy:

```
radar.your-domain.com {
    basic_auth {
        you <hash from `caddy hash-password`>
    }
    reverse_proxy 127.0.0.1:8501
}
```

If you publish the UI under another address, set `email.ui_url` so the budget warning
email links to it.

## Without Docker

```sh
uv sync --no-dev
uv run radar init
uv run radar serve        # stop with Ctrl+C; run it under systemd or similar to keep it up
```

A minimal systemd unit:

```ini
[Unit]
Description=Radar
After=network-online.target

[Service]
WorkingDirectory=/opt/radar
ExecStart=/opt/radar/.venv/bin/radar serve
Restart=on-failure
User=radar

[Install]
WantedBy=multi-user.target
```

## Email sending

Set `email.transport` to `smtp` (with `email.smtp` and `SMTP_PASSWORD`) or `resend` (with
`RESEND_API_KEY`). Either way, add SPF, DKIM and DMARC records for the sending domain;
`radar doctor` checks them (set `email.dkim_selector` for the DKIM check).
