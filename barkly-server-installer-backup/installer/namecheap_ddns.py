import requests
import socket


def public_ipv4():
    response = requests.get("https://api.ipify.org", timeout=15)
    response.raise_for_status()
    return response.text.strip()


def update(hostname: str, password: str) -> str:
    if not hostname or not password:
        raise ValueError("Namecheap hostname and DDNS password/token are required.")
    host, domain = hostname.split(".", 1)
    ip = public_ipv4()
    url = "https://dynamicdns.park-your-domain.com/update"
    try:
        response = requests.get(
            url,
            params={"host": host, "domain": domain, "password": password, "ip": ip},
            timeout=30,
        )
    except requests.RequestException:
        raise RuntimeError(
            "Namecheap DDNS request failed. Check the network and DDNS settings."
        ) from None
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"Namecheap DDNS returned HTTP {response.status_code}.")
    text = response.text
    if "<ErrCount>0</ErrCount>" not in text and "<ErrCount>1</ErrCount>" not in text:
        raise RuntimeError("Unexpected Namecheap DDNS response.")
    if "<ErrCount>1</ErrCount>" in text:
        raise RuntimeError("Namecheap DDNS rejected the update.")
    return ip


def verify(hostname: str) -> str:
    return socket.gethostbyname(hostname)
