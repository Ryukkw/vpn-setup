#!/usr/bin/env bash
set -Eeuo pipefail
umask 077
cd -- "$(dirname -- "$0")"
die() { printf '%s\n' "$*" >&2; exit 1; }
domain() { [[ $1 =~ ^([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z0-9]+$ ]]; }
ipv4() { python3 -c 'from ipaddress import IPv4Address; import sys; IPv4Address(sys.argv[1])' "$1" 2>/dev/null; }
usage() {
  cat <<'EOF'
sudo bash install.sh panel PANEL_DNS SUB_DNS NODE_DNS EMAIL ADMIN_IPV4_OR_ANY
sudo bash install.sh subscription
sudo bash install.sh prepare NODE_DNS EMAIL
sudo bash install.sh node NODE_DNS PANEL_IPV4
bash install.sh templates
EOF
}
if [[ $# == 0 || $1 == --help ]]; then usage; exit 0; fi
if [[ $1 == templates && $# == 1 ]]; then
  upstream_configs=https://raw.githubusercontent.com/MarselNet86/configs-for-vpn/ca9c035fdccb262f0f26092ad8128f57b57cec1b
  mkdir -p templates
  for path in xray-json/with-reserve.json xray-json/without-reserve.json node/vless-reality-hysteria2.json; do
    target=templates/${path##*/}
    curl -fsSL --connect-timeout 10 --max-time 25 --retry 2 --retry-max-time 60 "$upstream_configs/$path" -o "$target.download"
    python3 -m json.tool "$target.download" >/dev/null
    mv "$target.download" "$target"
  done
  exit 0
fi
(( EUID == 0 )) || die 'Run with sudo.'
. /etc/os-release
case "$ID:$VERSION_ID" in
  ubuntu:24.04|ubuntu:26.04) ;;
  *) die "Unsupported system: ${PRETTY_NAME:-$ID}. Use Ubuntu 24.04 or 26.04 LTS." ;;
esac
exec 9>/run/lock/vpn-setup.lock
flock -n 9 || die 'Another installation is running.'

panel_dir=/opt/remnawave
node_dir=/opt/remnanode
webroot=/var/lib/vpn-setup/acme
proxy_port=8443
control_port=2222
backend_revision=6853666801d6d1925b6aec55824106100485777a
upstream=https://raw.githubusercontent.com/remnawave/backend/$backend_revision

ensure_panel_memory() {
  local total available swapfile=/swap-vpn-setup
  total=$(awk '/^(MemTotal|SwapTotal):/ { total += $2 } END { print total+0 }' /proc/meminfo)
  if (( total >= 2 * 1024 * 1024 )); then return; fi

  printf '%s\n' 'Low memory detected. Preparing 2 GiB of swap for the panel...'
  if ! grep -Fq "$swapfile" /proc/swaps; then
    if [[ ! -e $swapfile ]]; then
      available=$(df -Pk / | awk 'NR == 2 { print $4 }')
      (( available >= 3 * 1024 * 1024 )) || die 'Panel requires more memory. Free at least 3 GiB on / for swap or increase VPS RAM.'
      (umask 077; fallocate -l 2G "$swapfile")
      chmod 600 "$swapfile"
      mkswap "$swapfile"
    fi
    swapon "$swapfile" || die 'Could not activate swap. Increase VPS RAM and retry.'
  fi
  if ! grep -q '^/swap-vpn-setup[[:space:]]' /etc/fstab; then
    printf '%s\n' '/swap-vpn-setup none swap sw 0 0' >>/etc/fstab
  fi
}

install_packages() {
  local package status compose_package=docker-compose-v2
  local missing=()
  for package in ca-certificates curl nginx certbot openssl ufw; do
    status=$(dpkg-query -W -f='${db:Status-Status}' "$package" 2>/dev/null || true)
    if [[ $status != installed ]]; then missing+=("$package"); fi
  done
  if (("${#missing[@]}")) || ! docker compose version >/dev/null 2>&1; then
    timeout --foreground 180 apt-get -o Acquire::Retries=1 -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15 update ||
      die 'APT index refresh failed or timed out.'
    if ! docker compose version >/dev/null 2>&1; then
      if ! apt-cache show "$compose_package" >/dev/null 2>&1; then compose_package=docker-compose; fi
      missing+=(docker.io "$compose_package")
    fi
    if (("${#missing[@]}")); then
      apt-get -o DPkg::Lock::Timeout=30 -o Acquire::Retries=1 -o Acquire::http::Timeout=15 -o Acquire::https::Timeout=15         install -y --no-install-recommends "${missing[@]}"
    fi
  else
    printf '%s
' 'Required packages already installed; skipping APT.'
  fi
  docker compose version || die 'Docker Compose plugin is unavailable.'
  systemctl enable --now docker nginx
  install -d -m 755 "$webroot"
}

check_names() {
  for name in "$@"; do
    domain "$name" || die "Invalid DNS name: $name"
    getent ahostsv4 "$name" >/dev/null || die "DNS has no IPv4 address: $name"
  done
}

certificates() {
  local email=$1 name
  local contact=(--register-unsafely-without-email)
  if [[ -n $email ]]; then contact=(-m "$email"); fi
  shift
  # Nginx runs its workers as www-data and must traverse every challenge directory.
  install -d -m 755 /var/lib/vpn-setup "$webroot" "$webroot/.well-known" "$webroot/.well-known/acme-challenge"
  for name in "$@"; do
    cat >"/etc/nginx/conf.d/vpn-setup-http-$name.conf" <<EOF
server {
    listen 80;
    server_name $name;
    location ^~ /.well-known/acme-challenge/ {
        root $webroot;
        default_type text/plain;
        allow all;
        try_files \$uri =404;
    }
    location / { return 308 https://\$host\$request_uri; }
}
EOF
  done
  nginx -t
  systemctl reload nginx
  local probe file content
  probe="vpn-setup-$(openssl rand -hex 12)"
  file="$webroot/.well-known/acme-challenge/$probe"
  printf '%s' "$probe" >"$file"
  chmod 644 "$file"
  for name in "$@"; do
    content=$(curl -fsS --noproxy '*' --max-time 10 --resolve "$name:80:127.0.0.1" \
      "http://$name/.well-known/acme-challenge/$probe" || true)
    if [[ $content != "$probe" ]]; then
      rm -f -- "$file"
      tail -n 10 /var/log/nginx/error.log >&2 || true
      die "Nginx could not serve the ACME challenge for $name on port 80. Check the errors above."
    fi
  done
  rm -f -- "$file"
  for name in "$@"; do
    (umask 022; certbot certonly --webroot -w "$webroot" -d "$name" --cert-name "$name" \
      --non-interactive --agree-tos "${contact[@]}" --keep-until-expiring)
  done
  printf '%s\n' 'Certificates ready. Enabling automatic renewal...'
  timeout --foreground 45 systemctl enable --now certbot.timer || die 'Could not enable certbot.timer. Run systemctl status certbot.timer.'
  install -d -m 755 /etc/letsencrypt/renewal-hooks/deploy
  cat >/etc/letsencrypt/renewal-hooks/deploy/50-remnawave <<'EOF'
#!/bin/sh
set -eu
systemctl reload nginx
if [ -f /opt/remnanode/cert-domain ] && [ -f /opt/remnanode/docker-compose.yml ] &&
   [ "$RENEWED_LINEAGE" = "/etc/letsencrypt/live/$(cat /opt/remnanode/cert-domain)" ]; then
  docker compose -f /opt/remnanode/docker-compose.yml restart
fi
EOF
  chmod 755 /etc/letsencrypt/renewal-hooks/deploy/50-remnawave
}

proxy() {
  local name=$1 port=$2 access=$3
  cat >"/etc/nginx/conf.d/vpn-setup-https-$name.conf" <<EOF
server {
    listen 443 ssl;
    server_tokens off;
    server_name $name;
    ssl_certificate /etc/letsencrypt/live/$name/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/$name/privkey.pem;
    $access
    location / {
        proxy_pass http://127.0.0.1:$port;
        proxy_http_version 1.1;
        proxy_set_header Host \$host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For \$remote_addr;
        proxy_set_header X-Real-IP \$remote_addr;
        proxy_set_header Upgrade \$http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
EOF
  nginx -t
  systemctl reload nginx
}

compose() { docker compose --project-directory "$1" -f "$1/docker-compose.yml" "${@:2}"; }

case $1 in
panel)
  [[ $# == 6 ]] || { usage; exit 2; }
  panel=$2 sub=$3 node=$4 email=$5 admin=$6
  [[ $panel != "$sub" && $panel != "$node" && $sub != "$node" ]] || die 'Use distinct DNS names.'
  check_names "$panel" "$sub" "$node"
  [[ $admin == any ]] || ipv4 "$admin" || die 'ADMIN_IPV4 must be a public IPv4 address.'
  [[ ! -e $panel_dir/.env || -e $panel_dir/.vpn-setup ]] || die 'Existing unmanaged Remnawave panel detected.'
  install_packages
  ufw allow 80/tcp
  ufw allow 443/tcp
  certificates "$email" "$panel" "$sub" "$node"
  printf '%s\n' 'Preparing Remnawave panel files...'
  install -d -m 700 "$panel_dir"
  touch "$panel_dir/.vpn-setup"
  if [[ ! -e $panel_dir/docker-compose.yml ]]; then
    curl -fsSL --connect-timeout 10 --max-time 25 --retry 2 --retry-max-time 60 "$upstream/docker-compose-prod.yml" -o "$panel_dir/docker-compose.yml.new"
    mv "$panel_dir/docker-compose.yml.new" "$panel_dir/docker-compose.yml"
  fi
  if [[ ! -e $panel_dir/.env ]]; then
    curl -fsSL --connect-timeout 10 --max-time 25 --retry 2 --retry-max-time 60 "$upstream/.env.sample" -o "$panel_dir/.env.new"
    password=$(openssl rand -hex 24)
    sed -i \
      -e "s/^APP_SECRET=.*/APP_SECRET=$(openssl rand -hex 32)/" \
      -e "s/^METRICS_PASS=.*/METRICS_PASS=$(openssl rand -hex 32)/" \
      -e "s/^WEBHOOK_SECRET_HEADER=.*/WEBHOOK_SECRET_HEADER=$(openssl rand -hex 32)/" \
      -e "s/^POSTGRES_PASSWORD=.*/POSTGRES_PASSWORD=$password/" \
      -e "s|^DATABASE_URL=.*|DATABASE_URL=postgresql://postgres:$password@remnawave-db:5432/postgres|" \
      -e "s/^PANEL_DOMAIN=.*/PANEL_DOMAIN=$panel/" \
      -e "s/^FRONT_END_DOMAIN=.*/FRONT_END_DOMAIN=$panel/" \
      -e "s/^SUB_PUBLIC_DOMAIN=.*/SUB_PUBLIC_DOMAIN=$sub/" "$panel_dir/.env.new"
    mv "$panel_dir/.env.new" "$panel_dir/.env"
  fi
  grep -Fxq "PANEL_DOMAIN=$panel" "$panel_dir/.env" || die 'Existing panel has a different domain.'
  grep -Fxq "SUB_PUBLIC_DOMAIN=$sub" "$panel_dir/.env" || die 'Existing panel has a different subscription domain.'
  printf '%s
' 'Downloading Remnawave, PostgreSQL and Valkey images...'
  timeout --foreground 300 docker compose --project-directory "$panel_dir" -f "$panel_dir/docker-compose.yml" --parallel 1 pull --policy missing ||
    die 'Docker image download failed or exceeded five minutes. Check the registry output above.'
  printf '%s
' 'Starting panel containers and waiting for their health checks...'
  if ! timeout --foreground 300 docker compose --project-directory "$panel_dir" -f "$panel_dir/docker-compose.yml" up -d --wait --wait-timeout 240; then
    compose "$panel_dir" ps -a >&2 || true
    die 'Remnawave containers failed to become healthy.'
  fi
  cat >/etc/nginx/conf.d/vpn-setup-default-tls.conf <<'EOF'
server {
    listen 443 ssl default_server;
    ssl_reject_handshake on;
}
EOF
  access='location ~* ^/api/auth/register(/|$) { return 403; }'
  if [[ $admin != any ]]; then access="allow $admin; deny all;"; fi
  proxy "$panel" 3000 "$access"
  printf 'Panel: https://%s\nRemnawave panel is running.\n' "$panel"
  ;;
subscription)
  [[ $# == 1 && -r $panel_dir/.env ]] || die 'Install the panel first.'
  sub=$(sed -n 's/^SUB_PUBLIC_DOMAIN=//p' "$panel_dir/.env")
  domain "$sub" || die 'Invalid subscription domain in panel .env.'
  dir=$panel_dir/subscription
  install -d -m 700 "$dir"
  if [[ ! -e $dir/.env ]]; then
    read -rsp 'Remnawave API token: ' token
    printf '\n'
    [[ $token =~ ^[A-Za-z0-9._~+/=-]+$ ]] || die 'Invalid token format.'
    printf 'APP_PORT=3010\nREMNAWAVE_PANEL_URL=http://remnawave:3000\nREMNAWAVE_API_TOKEN=%s\n' "$token" >"$dir/.env"
  fi
  cat >"$dir/docker-compose.yml" <<'EOF'
services:
  subscription:
    image: remnawave/subscription-page:latest
    restart: unless-stopped
    env_file: .env
    ports:
      - "127.0.0.1:3010:3010"
    networks:
      - remnawave-network
networks:
  remnawave-network:
    external: true
EOF
  compose "$dir" up -d
  proxy "$sub" 3010 ''
  printf 'Subscription page: https://%s\n' "$sub"
  ;;
prepare)
  [[ $# == 3 ]] || { usage; exit 2; }
  check_names "$2"
  install_packages
  ufw allow 80/tcp
  certificates "$3" "$2"
  ;;
node)
  [[ $# == 3 ]] || { usage; exit 2; }
  node=$2 panel_ip=$3
  domain "$node" && ipv4 "$panel_ip" || die 'Invalid node DNS name or panel IPv4.'
  [[ -s /etc/letsencrypt/live/$node/fullchain.pem ]] || die 'Run panel or prepare on this VPS first.'
  install -d -m 700 "$node_dir"
  if [[ -e $node_dir/docker-compose.yml && ! -e $node_dir/cert-domain ]]; then
    die 'Existing unmanaged Remnawave Node detected.'
  fi
  if [[ -e $node_dir/cert-domain ]]; then
    [[ $(cat "$node_dir/cert-domain") == "$node" ]] || die 'Existing node has a different domain.'
    [[ $(cat "$node_dir/panel-ip") == "$panel_ip" ]] || die 'Existing node has a different panel IP.'
  else
    printf '%s\n' "$node" >"$node_dir/cert-domain"
    printf '%s\n' "$panel_ip" >"$node_dir/panel-ip"
  fi
  if [[ ! -e $node_dir/.env ]]; then
    read -rsp 'SECRET_KEY from the node creation form: ' secret
    printf '\n'
    [[ $secret =~ ^[A-Za-z0-9._~+/=-]+$ ]] || die 'Invalid node secret format.'
    printf 'NODE_PORT=%s\nSECRET_KEY=%s\n' "$control_port" "$secret" >"$node_dir/.env"
  fi
  cat >"$node_dir/docker-compose.yml" <<'EOF'
services:
  remnanode:
    image: remnawave/node:latest
    container_name: remnanode
    restart: unless-stopped
    network_mode: host
    env_file: .env
    volumes:
      - /etc/letsencrypt:/etc/letsencrypt:ro
EOF
  ufw insert 1 deny "$control_port/tcp"
  ufw insert 1 allow from "$panel_ip" to any port "$control_port" proto tcp
  if [[ -f $panel_dir/.vpn-setup ]]; then
    panel_network=$(docker network inspect remnawave-network --format '{{(index .IPAM.Config 0).Subnet}}')
    ufw insert 1 allow from "$panel_network" to any port "$control_port" proto tcp
    docker network inspect remnawave-network --format 'Primary node address inside panel: {{(index .IPAM.Config 0).Gateway}}'
  fi
  ufw allow "$proxy_port/tcp"
  ufw allow "$proxy_port/udp"
  if ! LC_ALL=C ufw status | grep -q '^Status: active$' &&
     [[ ${VPN_SETUP_PROVIDER_FIREWALL:-} != 1 ]]; then
    ssh_ports=$(sshd -T | awk '$1 == "port" { print $2 }')
    [[ -n $ssh_ports ]] || die 'Cannot determine SSH ports before enabling UFW.'
    while read -r port; do ufw allow "$port/tcp"; done <<< "$ssh_ports"
    ufw --force enable
  fi
  compose "$node_dir" up -d
  ;;
ssh-keys)
  [[ $# == 3 && $2 =~ ^[0-9]{1,5}$ && $3 =~ ^[0-9]{1,5}$ ]] || die 'Invalid SSH ports.'
  (( 10#$2 > 0 && 10#$2 <= 65535 && 10#$3 > 0 && 10#$3 <= 65535 )) || die 'Invalid SSH ports.'
  cfg=/etc/ssh/sshd_config.d/00-vpn-setup.conf
  rollback=/run/vpn-setup-ssh-rollback
  if [[ -e $cfg ]]; then
    grep -Fxq "Port $3" "$cfg" || die 'SSH was already configured for a different port.'
    exit 0
  fi
  if [[ $2 != "$3" ]] && ss -H -ltn "sport = :$3" | grep -q .; then
    die 'New SSH port is in use.'
  fi
  ufw allow "$3/tcp"
  cat >"$rollback" <<'EOF'
#!/bin/sh
set -eu
[ "$#" -gt 0 ] || rm -f /etc/ssh/sshd_config.d/00-vpn-setup.conf
if systemctl is-active --quiet ssh.socket; then
  systemctl daemon-reload
  systemctl restart ssh.socket
else
  systemctl reload ssh.service
fi
EOF
  chmod 700 "$rollback"
  systemd-run --quiet --unit=vpn-setup-ssh-rollback --on-active=3min "$rollback"
  printf 'Port %s\nPubkeyAuthentication yes\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n' "$3" >"$cfg"
  if ! sshd -t || ! "$rollback" apply; then
    "$rollback"
    systemctl stop vpn-setup-ssh-rollback.timer
    die 'SSH configuration was reverted after a validation error.'
  fi
  ;;
ssh-confirm)
  systemctl stop vpn-setup-ssh-rollback.timer 2>/dev/null || true
  ;;

*)
  usage
  exit 2
  ;;
esac
