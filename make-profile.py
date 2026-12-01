#!/usr/bin/env python3
"""Build a Remnawave node profile with TLS certificates for the given host."""
import argparse
import json
import re
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("domain")
parser.add_argument("--vless-only", action="store_true")
args = parser.parse_args()
domain = args.domain.lower()
if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z0-9]+", domain):
    parser.error("Provide the node's DNS name.")

source = Path(__file__).parent / "templates" / "vless-reality-hysteria2.json"
if not source.is_file():
    parser.error("Fetch the upstream templates with bash install.sh templates.")
profile = json.loads(source.read_text(encoding="utf-8"))
cert_dir = f"/etc/letsencrypt/live/{domain}"
cert = {
    "keyFile": f"{cert_dir}/privkey.pem",
    "certificateFile": f"{cert_dir}/fullchain.pem",
}
vless, hysteria = profile["inbounds"]
for inbound in profile["inbounds"]:
    inbound["port"] = 8443
    stream = inbound["streamSettings"]
    stream["security"] = "tls"
    stream["tlsSettings"] = {"certificates": [cert]}
    stream["tlsSettings"]["minVersion"] = "1.3"

vless["tag"] = "VLESS-TLS"
vless["settings"]["flow"] = "xtls-rprx-vision"
vless["streamSettings"].pop("realitySettings")
hysteria["streamSettings"]["tlsSettings"]["alpn"] = ["h3"]
hysteria["streamSettings"]["hysteriaSettings"].pop("masquerade")
if args.vless_only:
    profile["inbounds"] = [vless]
print(json.dumps(profile, indent=2))
