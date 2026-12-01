#!/usr/bin/env python3
"""Assign four existing Duck DNS names to the two VPN servers."""
import argparse
import getpass
import ipaddress
import re
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import urlopen


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ip_a", type=ipaddress.IPv4Address)
    parser.add_argument("ip_b", nargs="?", type=ipaddress.IPv4Address)
    parser.add_argument("--names", required=True, nargs="+", metavar="NAME")
    args = parser.parse_args()
    names = [name.lower().removesuffix(".duckdns.org") for name in args.names]
    if len(names) != (4 if args.ip_b else 3) or len(set(names)) != len(names) or any(
        not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", name) for name in names
    ):
        parser.error("Provide distinct Duck DNS names in panel, subscription, primary, optional reserve order.")
    if args.ip_a == args.ip_b or any(not ip.is_global for ip in (args.ip_a, args.ip_b) if ip):
        parser.error("Provide two distinct public IPv4 addresses.")
    token = getpass.getpass("Duck DNS token: ").strip()
    if not token:
        parser.error("A Duck DNS token is required.")
    records = [(names[:3], args.ip_a)]
    if args.ip_b:
        records.append((names[3:], args.ip_b))
    for group, address in records:
        query = urlencode({"domains": ",".join(group), "token": token, "ip": str(address)})
        try:
            with urlopen(f"https://www.duckdns.org/update?{query}", timeout=20) as response:
                updated = response.read(64).strip() == b"OK"
        except (URLError, OSError):
            raise SystemExit("Unable to reach Duck DNS. Check connectivity and retry.") from None
        if not updated:
            raise SystemExit("Duck DNS rejected the update. Verify ownership of the names and retry.")
        for name in group:
            print(f"{name}.duckdns.org -> {address}")


if __name__ == "__main__":
    main()
