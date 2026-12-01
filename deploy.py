#!/usr/bin/env python3
"""Configure two existing Ubuntu VPS and provision a Remnawave subscription."""
import argparse
import datetime as dt
import getpass
import ipaddress
import json
import os
import re
import secrets
import socket
import shlex
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent


def remote(target, command, secret=None, capture=False, check=True, port=22):
    return subprocess.run(
        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "-p", str(port),
         "-o", f"HostKeyAlias={target.split('@')[1]}", target, shlex.join(command)],
        input=secret + "\n" if secret is not None else None,
        capture_output=capture, text=True, check=check,
    )


class Panel:
    def __init__(self, domain, local=False):
        self.domain = domain
        self.local = local
        self.base = "http://127.0.0.1:3000/api" if local else f"https://{domain}/api"
        self.token = ""

    def call(self, endpoint, data=None, method=None, missing=False):
        headers = {"Accept": "application/json", "X-Remnawave-Client-Type": "browser"}
        if self.local:
            headers.update({"Host": self.domain, "X-Forwarded-Proto": "https",
                            "X-Forwarded-Host": self.domain, "X-Forwarded-For": "127.0.0.1"})
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if data is not None:
            headers["Content-Type"] = "application/json"
        request = Request(self.base + endpoint, headers=headers,
                          data=json.dumps(data).encode() if data is not None else None,
                          method=method)
        try:
            with urlopen(request, timeout=30) as reply:
                return json.load(reply)["response"]
        except HTTPError as error:
            if missing and error.code == 404:
                return None
            raise SystemExit(f"Remnawave: {request.get_method()} {endpoint} returned HTTP {error.code}.") from None
        except (URLError, OSError):
            raise SystemExit(f"Cannot connect to Remnawave at {self.base}.") from None

    def ensure(self, endpoint, data, field="name", collection=None):
        items = self.call(endpoint)
        if collection:
            items = items[collection]
        for item in items:
            if item.get(field) == data[field]:
                return item
        return self.call(endpoint, data)



def detect_primary_ipv4():
    connection = os.environ.get("SSH_CONNECTION", "").split()
    if len(connection) == 4:
        try:
            address = ipaddress.IPv4Address(connection[2])
            if address.is_global:
                return str(address)
        except ValueError:
            pass
    try:
        with urlopen("https://api4.ipify.org/", timeout=8) as response:
            address = ipaddress.IPv4Address(response.read(64).decode("ascii").strip())
            if address.is_global:
                return str(address)
    except (OSError, ValueError):
        pass
    return ""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--primary", help="SSH user and IPv4, e.g. ubuntu@198.51.100.10")
    parser.add_argument("--reserve", help="SSH user and IPv4")
    parser.add_argument("--domains", nargs="+", metavar="DNS",
                        help="panel, subscription, primary node, reserve node")
    parser.add_argument("--email", help="ACME email")
    parser.add_argument("--admin-ip", type=ipaddress.IPv4Address)
    parser.add_argument("--vless-only", action="store_true")
    parser.add_argument("--duckdns", action="store_true", help="Update the four existing Duck DNS names")
    parser.add_argument("--provider-firewall", action="store_true",
                        help="Confirm provider rules protect node API on TCP 2222")
    parser.add_argument("--ssh-port", type=int, default=22, help="SSH port after hardening")
    parser.add_argument("--current-ssh-port", type=int, default=22, help="SSH port used on both VPS before setup")
    parser.add_argument("--keep-ssh", action="store_true", help="Leave SSH configuration alone")
    parser.add_argument("--local-primary", action="store_true", help="Run directly on the primary Ubuntu VPS")
    interactive = sys.argv[1:] in ([], ["--local-primary"])
    args = parser.parse_args()
    if interactive:
        print("Remnawave: установка на Ubuntu 24.04 / 26.04 LTS")
        if args.local_primary:
            address = detect_primary_ipv4()
            if address:
                print(f"IPv4 основного VPS: {address}")
            else:
                address = input("Не удалось определить IPv4. Введи публичный адрес этого VPS: ").strip()
            args.primary = f"local@{address}"
        else:
            args.primary = input("Основной VPS (ubuntu@IPv4): ").strip()
        args.reserve = input("Резервный VPS (ubuntu@IPv4, Enter — пропустить): ").strip()
        mode = input("DNS: 1 — бесплатные автоматические sslip.io, 2 — свои имена, 3 — Duck DNS [1]: ").strip() or "1"
        if mode not in {"1", "2", "3"}:
            parser.error("Выбери 1, 2 или 3.")
        if mode != "1":
            labels = ["Домен панели", "Домен подписки", "Домен основной ноды"]
            if args.reserve:
                labels.append("Домен резервной ноды")
            args.domains = [input(f"{label}: ").strip() for label in labels]
            args.duckdns = mode == "3"
        args.email = input("Email для Let's Encrypt [Enter — пропустить]: ").strip()
        if not args.local_primary:
            try:
                args.admin_ip = ipaddress.IPv4Address(input("Внешний IPv4 для админки: ").strip())
            except ValueError:
                parser.error("Введи корректный IPv4 или запусти установщик прямо на VPS.")
        while True:
            answer = input("Добавить Hysteria2? [Y/n]: ").strip().lower()
            if answer in {"", "y", "n"}:
                args.vless_only = answer == "n"
                break
            print("Введи y или n, либо нажми Enter.")
        if args.local_primary and not args.reserve:
            args.keep_ssh = True
        else:
            label = "резервном VPS" if args.local_primary else "обоих VPS"
            args.current_ssh_port = input(f"Текущий порт SSH на {label} [22]: ").strip() or "22"
            while True:
                new_port = input("Новый порт SSH [Enter — сохранить порт, 0 — пропустить настройку SSH]: ").strip()
                if not new_port or (new_port.isascii() and new_port.isdecimal()
                                    and int(new_port) in range(65536)
                                    and int(new_port) not in {80, 443, 2222, 8443}):
                    break
                print("Укажи свободный порт от 1 до 65535. Порты 80, 443, 2222 и 8443 заняты установщиком.")
            args.keep_ssh = new_port == "0"
            args.ssh_port = new_port or args.current_ssh_port
    if not args.primary:
        parser.error("Укажи основной VPS или запусти интерактивное меню.")
    email = args.email or ""
    if not args.local_primary and not args.admin_ip:
        parser.error("Укажи --admin-ip при запуске с другого компьютера.")
    hosts = [args.primary] + ([args.reserve] if args.reserve else [])
    for host in hosts:
        if not re.fullmatch(r"[a-z_][a-z0-9_-]*@[0-9.]+", host):
            parser.error("Use user@IPv4 for both SSH targets.")
    try:
        ips = [str(ipaddress.IPv4Address(host.split("@")[1])) for host in hosts]
        ip_a, ip_b = ips[0], ips[-1]
    except ValueError:
        parser.error("Both SSH targets must use IPv4.")
    if args.reserve and ip_a == ip_b:
        parser.error("The primary and reserve must have distinct IPv4 addresses.")
    if args.duckdns and not args.domains:
        parser.error("--duckdns requires --domains.")
    if not args.domains:
        a, b = (ip.replace(".", "-") for ip in (ip_a, ip_b))
        args.domains = [f"panel.{a}.sslip.io", f"sub.{a}.sslip.io", f"node.{a}.sslip.io"]
        if args.reserve:
            args.domains.append(f"node.{b}.sslip.io")
    domains = [domain.lower() for domain in args.domains]
    if len(domains) != len(hosts) + 2 or len(set(domains)) != len(domains) or any(
        not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9]+", domain)
        for domain in domains
    ):
        parser.error("Provide three distinct DNS names for one VPS, or four for two VPS.")
    panel_domain, sub_domain, dns_a, *reserve_domains = domains
    dns_b = reserve_domains[0] if reserve_domains else None
    if args.duckdns:
        if any(not domain.endswith(".duckdns.org") for domain in domains):
            parser.error("--duckdns requires four duckdns.org names.")
        subprocess.run([sys.executable, str(ROOT / "duckdns.py"), *ips, "--names", *domains], check=True)

    for domain, expected_ip in zip(domains, (ip_a, ip_a, ip_a, ip_b)):
        for _ in range(24):
            try:
                addresses = {entry[4][0] for entry in socket.getaddrinfo(domain, 443, socket.AF_INET)}
                if addresses == {expected_ip}:
                    break
            except socket.gaierror:
                pass
            time.sleep(5)
        else:
            raise SystemExit(f"DNS: {domain} must resolve to {expected_ip}.")
    if args.local_primary and not sys.platform.startswith("linux"):
        parser.error("--local-primary must be run on the primary Ubuntu VPS.")

    def connect(target, command, *, secret=None, capture=False, check=True):
        if args.local_primary and target == args.primary:
            return subprocess.run(command, cwd=ROOT, text=True, check=check, capture_output=capture,
                                  input=secret + "\n" if secret is not None else None)
        return remote(target, command, port=args.current_ssh_port, secret=secret, capture=capture, check=check)

    for host in hosts:
        connect(host, ["sudo", "-n", "true"])
        if args.local_primary and host == args.primary:
            continue
        subprocess.run(["scp", "-o", "BatchMode=yes", "-P", str(args.current_ssh_port),
                        "-o", f"HostKeyAlias={host.split('@')[1]}", str(ROOT / "install.sh"),
                        str(ROOT / "make-profile.py"), host + ":"], check=True)

    install = ["sudo", "-n", "bash", "install.sh"]
    connect(args.primary, [*install, "panel", panel_domain, sub_domain, dns_a,
                          email, str(args.admin_ip) if args.admin_ip else "any"])
    if args.reserve:
        connect(args.reserve, [*install, "prepare", dns_b, email])
    connect(args.primary, ["bash", "install.sh", "templates"])

    panel = Panel(panel_domain, local=args.local_primary)
    auth = panel.call("/auth/status")
    if auth["isRegisterAllowed"]:
        password = "Aa1-" + secrets.token_urlsafe(27)
        print(f"Создаю админку https://{panel_domain}\nЛогин: vpnadmin\nПароль: {password}", flush=True)
    else:
        password = getpass.getpass("Пароль существующего администратора vpnadmin: ")
    path = "/auth/register" if auth["isRegisterAllowed"] else "/auth/login"
    panel.token = panel.call(path, {"username": "vpnadmin", "password": password})["accessToken"]

    subscription_exists = connect(
        args.primary, ["sudo", "-n", "test", "-s", "/opt/remnawave/subscription/.env"], check=False
    ).returncode == 0
    token = None
    if not subscription_exists:
        token = panel.call("/tokens", {"name": "VPN subscription page", "expiresInDays": 365})["token"]
    connect(args.primary, [*install, "subscription"], secret=token)

    secret = panel.call("/keygen")["secretKey"]
    node_command = ["sudo", "-n"]
    if args.provider_firewall:
        node_command += ["VPN_SETUP_PROVIDER_FIREWALL=1"]
    for host, domain in zip(hosts, (dns_a, dns_b)):
        connect(host, [*node_command, "bash", "install.sh", "node", domain, ip_a], secret=secret)

    gateway = connect(args.primary, [
        "sudo", "-n", "docker", "network", "inspect", "remnawave-network",
        "--format", "{{(index .IPAM.Config 0).Gateway}}",
    ], capture=True).stdout.strip()

    templates = {}
    for mode in ("with-reserve", "without-reserve"):
        raw = connect(args.primary, ["cat", f"templates/{mode}.json"], capture=True).stdout
        result = panel.ensure("/subscription-templates",
                              {"name": mode, "templateType": "XRAY_JSON"}, collection="templates")
        templates[mode] = result["uuid"]
        panel.call("/subscription-templates",
                   {"uuid": result["uuid"], "templateJson": json.loads(raw)}, method="PATCH")

    nodes = []
    definitions = [("primary", dns_a, gateway)]
    if dns_b:
        definitions.append(("reserve", dns_b, dns_b))
    for label, domain, address in definitions:
        command = ["python3", "make-profile.py", domain]
        if args.vless_only:
            command.append("--vless-only")
        config = json.loads(connect(args.primary, command, capture=True).stdout)
        profile = panel.ensure("/config-profiles",
                               {"name": f"vpn-{label}", "config": config}, collection="configProfiles")
        inbounds = {item["tag"]: item["uuid"] for item in profile["inbounds"]}
        expected = {item["tag"] for item in config["inbounds"]}
        if inbounds.keys() != expected:
            raise SystemExit("An existing profile has different transports. Use the same options on retry.")
        node = panel.ensure("/nodes", {
            "name": f"vpn-{label}", "address": address, "port": 2222,
            "configProfile": {"activeConfigProfileUuid": profile["uuid"],
                              "activeInbounds": list(inbounds.values())},
        })
        nodes.append(node["uuid"])
        for transport, inbound in inbounds.items():
            tag = "VPN_HY2" if transport == "HY2" else "VPN_VLESS"
            host_config = {
                "inbound": {"configProfileUuid": profile["uuid"], "configProfileInboundUuid": inbound},
                "remark": f"{transport} {label}", "address": domain, "port": 8443,
                "sni": domain, "tags": [tag], "isHidden": label == "reserve", "nodes": [node["uuid"]],
            }
            if label == "primary":
                host_config["xrayJsonTemplateUuid"] = templates["with-reserve" if dns_b else "without-reserve"]
            panel.ensure("/hosts", host_config, field="remark")

    squad = panel.ensure("/internal-squads", {"name": "VPN setup", "inbounds": [
        inbound["uuid"] for profile in panel.call("/config-profiles")["configProfiles"]
        if profile["name"] in ("vpn-primary", "vpn-reserve") for inbound in profile["inbounds"]
    ]}, collection="internalSquads")
    subscription_settings = panel.call("/subscription-settings")
    if not subscription_settings["serveJsonAtBaseSubscription"]:
        panel.call("/subscription-settings", {
            "uuid": subscription_settings["uuid"], "serveJsonAtBaseSubscription": True,
        }, method="PATCH")

    username = "vpn-client"
    user = panel.call("/users/by-username/" + quote(username), missing=True)
    if user is None:
        expires = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=365)
        user = panel.call("/users", {"username": username, "expireAt": expires.isoformat(),
                                     "activeInternalSquads": [squad["uuid"]]})
    for _ in range(24):
        connected = {node["uuid"] for node in panel.call("/nodes") if node["isConnected"]}
        if set(nodes) <= connected:
            break
        time.sleep(5)
    else:
        raise SystemExit("At least one provisioned node is still disconnected. Check node logs and retry.")
    if not args.keep_ssh:
        for host in hosts:
            if args.local_primary and host == args.primary:
                print("SSH основного VPS сохранён: проверка нового входа требует запуска с другого компьютера.")
                continue
            connect(host, [*install, "ssh-keys", str(args.current_ssh_port), str(args.ssh_port)])
            try:
                remote(host, [*install, "ssh-confirm"], port=args.ssh_port)
            except subprocess.CalledProcessError:
                print(f"{host}: вход на порту {args.ssh_port} не подтверждён. VPS откатит изменение SSH через 3 минуты.",
                      file=sys.stderr)
            else:
                print(f"{host}: вход по ключу на порту {args.ssh_port} проверен.")
    print(f"Панель: https://{panel_domain}\nЛогин: vpnadmin\nПароль: {password}")
    print(f"Подписка для Happ: {user['subscriptionUrl']}")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError:
        raise SystemExit("A local or SSH command failed. Check its output and retry.") from None
