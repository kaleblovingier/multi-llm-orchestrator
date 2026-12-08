# Deploy the hub on Oracle Cloud Always Free (Ampere A1, Ubuntu)

This is a setup guide only. Do not start from this repo's author — create the instance in your own Oracle Cloud account.

## 1. Create an Always Free Ampere A1 instance

1. Sign in to the Oracle Cloud console.
2. Compute → Instances → Create instance.
3. Image: Canonical Ubuntu (22.04 or 24.04).
4. Shape: `VM.Standard.A1.Flex` (Ampere ARM). Always Free allows up to 4 OCPU and 24 GB across A1 instances; 1 OCPU / 6 GB is plenty for this hub.
5. Networking: assign a public IPv4 address.
6. Add your SSH public key. Note the public IP.
7. Create the instance and SSH in: `ssh ubuntu@<PUBLIC_IP>`

## 2. Open port 443 (and 80 for ACME)

Two places, both required:

**Security list / NSG** (Oracle networking, for the subnet or the VNIC):

- Ingress: TCP 443 from `0.0.0.0/0` (HTTPS)
- Ingress: TCP 80 from `0.0.0.0/0` (Let's Encrypt HTTP-01; optional if you use DNS-01 or a self-signed cert)
- Ingress: TCP 22 from your IP only
- Do not expose 8000 publicly; Caddy proxies to it on localhost.

**iptables / ufw on the VM:**

```bash
sudo ufw allow OpenSSH
sudo ufw allow 80/tcp
sudo ufw allow 443/tcp
sudo ufw enable
sudo ufw status
```

If you are using iptables directly instead of ufw:

```bash
sudo iptables -I INPUT -p tcp --dport 443 -j ACCEPT
sudo iptables -I INPUT -p tcp --dport 80 -j ACCEPT
# persist, e.g. iptables-persistent / netfilter-persistent
```

## 3. DNS (recommended)

Point an A record at the public IP (for example `hub.example.com`). Caddy will obtain a Let's Encrypt certificate for that name. Without a name you can still run Caddy with a self-signed cert, or test over SSH-tunneled HTTP, but the laptop client should talk HTTPS.

## 4. Install (systemd, no Docker)

```bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv python3-pip git caddy

sudo useradd --system --home /opt/multi-llm-orchestrator --shell /usr/sbin/nologin hub || true
sudo mkdir -p /opt/multi-llm-orchestrator /var/lib/multi-llm-hub
# copy this repo into /opt/multi-llm-orchestrator (scp, git clone, or the release tarball)
sudo chown -R hub:hub /opt/multi-llm-orchestrator /var/lib/multi-llm-hub

sudo -u hub python3 -m venv /opt/multi-llm-orchestrator/.venv
sudo -u hub /opt/multi-llm-orchestrator/.venv/bin/pip install -r /opt/multi-llm-orchestrator/requirements.txt

sudo cp /opt/multi-llm-orchestrator/.env.example /opt/multi-llm-orchestrator/.env
sudo chown hub:hub /opt/multi-llm-orchestrator/.env
sudo chmod 600 /opt/multi-llm-orchestrator/.env
# edit .env: HUB_CLIENTS, XAI_API_KEY, spend caps, etc.

sudo cp /opt/multi-llm-orchestrator/deploy/multi-llm-hub.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now multi-llm-hub
```

Caddy, with the bundled Caddyfile (edit the domain first):

```bash
sudo cp /opt/multi-llm-orchestrator/deploy/Caddyfile /etc/caddy/Caddyfile
# set the site address to your DNS name, or: export HUB_DOMAIN=hub.example.com
sudo systemctl enable --now caddy
sudo systemctl reload caddy
```

Check: `curl -fsS https://hub.example.com/health` → `{"status":"ok"}`.

## 5. Install (Docker, optional)

The Dockerfile is multi-arch (works on Ampere arm64).

```bash
sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2
# put a .env at the repo root (see .env.example)
export HUB_DOMAIN=hub.example.com
# Use the Docker Caddyfile so the proxy talks to the hub service, not localhost:
# in docker-compose.yml the caddy volume should mount Caddyfile.docker
cd /opt/multi-llm-orchestrator
sudo docker compose -f deploy/docker-compose.yml up -d --build
```

If you use compose, mount `deploy/Caddyfile.docker` as `/etc/caddy/Caddyfile` (the compose file ships pointed at `Caddyfile`; switch it, or copy `Caddyfile.docker` over `Caddyfile` before starting compose).

## 6. Environment

See `../.env.example`. Minimum to set before going live:

- `HUB_CLIENTS` — per-client bearer tokens, including a unique token for the laptop (`qwen_local`)
- `XAI_API_KEY` and `XAI_MODEL` if the Grokbot wrapper and Qwen summarizer should call xAI
- Monthly spend caps (`SPEND_CAP_*`) and token prices (`PRICE_*_USD_PER_MTOK`, fill from each provider's pricing page)
- Also set the same hard limits in each provider's billing console as a second layer

Then start the hub-side Grokbot wrapper (same machine, talks to localhost):

```bash
cd /opt/multi-llm-orchestrator
export HUB_URL=http://127.0.0.1:8000
export HUB_TOKEN=...          # grokbot token
export XAI_API_KEY=...
sudo -u hub /opt/multi-llm-orchestrator/.venv/bin/python -m wrappers.grokbot
# or a second systemd unit modelled on multi-llm-hub.service
```

## 7. Free-tier notes

Ampere A1 Always Free VMs stay up (they do not spin down like some other free-tier containers). That matters: the 120-second stale-task reaper only runs while the hub process is alive. Still set spending limits; a runaway loop can burn paid API keys even when the VM is free.

Oracle may reclaim unused Always Free resources. Take a snapshot or keep the repo/tarball so you can rebuild.
