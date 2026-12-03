import socket
import subprocess
import requests
import ipaddress


def public_ipv4() -> str:
    for url in ("https://api.ipify.org", "https://icanhazip.com"):
        response = requests.get(url, timeout=15)
        response.raise_for_status()
        value = response.text.strip()
        if value:
            return value
    raise RuntimeError("Could not retrieve public IPv4 address.")


def lan_ipv4() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]


def possible_double_nat(router_external_ip: str | None, public_ip: str | None) -> bool:
    if not router_external_ip:
        return False
    address = ipaddress.ip_address(router_external_ip)
    if address.is_private or address.is_link_local:
        return True
    cgnat = ipaddress.ip_network("100.64.0.0/10")
    return address in cgnat or bool(
        public_ip and address != ipaddress.ip_address(public_ip)
    )


def ensure_firewall_rule(port: int = 25565) -> str:
    if not __import__("sys").platform.startswith("win"):
        return "Firewall rule not applicable outside Windows."
    name = f"Barkly Minecraft Server TCP {port}"
    check = subprocess.run(
        ["netsh", "advfirewall", "firewall", "show", "rule", f"name={name}"],
        capture_output=True,
        text=True,
    )
    if "No rules match" not in check.stdout and check.returncode == 0:
        return "Existing firewall rule detected."
    subprocess.run(
        [
            "netsh",
            "advfirewall",
            "firewall",
            "add",
            "rule",
            f"name={name}",
            "dir=in",
            "action=allow",
            "protocol=TCP",
            f"localport={port}",
        ],
        check=True,
    )
    return "Firewall rule created."
