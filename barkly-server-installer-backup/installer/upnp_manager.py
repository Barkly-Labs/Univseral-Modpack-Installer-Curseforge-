import socket
import xml.etree.ElementTree as ET
from urllib.parse import urljoin

import requests

try:
    import miniupnpc
except ImportError:
    miniupnpc = None


SSDP_ADDRESS = ("239.255.255.250", 1900)
SOAP_ENVELOPE = (
    '<?xml version="1.0"?>'
    '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
    's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
    "<s:Body>{action}</s:Body></s:Envelope>"
)


def _discover_gateway(timeout: float = 2.0):
    message = (
        "M-SEARCH * HTTP/1.1\r\n"
        "HOST: 239.255.255.250:1900\r\n"
        'MAN: "ssdp:discover"\r\n'
        "MX: 2\r\n"
        "ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n\r\n"
    ).encode("ascii")
    locations = []
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP) as sock:
        sock.settimeout(timeout)
        sock.sendto(message, SSDP_ADDRESS)
        while True:
            try:
                response, _ = sock.recvfrom(65507)
            except socket.timeout:
                break
            for line in response.decode("utf-8", errors="replace").splitlines():
                if line.lower().startswith("location:"):
                    locations.append(line.split(":", 1)[1].strip())
    for location in dict.fromkeys(locations):
        response = requests.get(location, timeout=timeout)
        response.raise_for_status()
        root = ET.fromstring(response.content)
        for service in root.iter():
            if service.tag.rsplit("}", 1)[-1] != "service":
                continue
            values = {
                child.tag.rsplit("}", 1)[-1]: child.text or "" for child in service
            }
            service_type = values.get("serviceType", "")
            if service_type.endswith(":WANIPConnection:1") or service_type.endswith(
                ":WANPPPConnection:1"
            ):
                return {
                    "control_url": urljoin(location, values.get("controlURL", "")),
                    "service_type": service_type,
                }
    return None


def _soap(gateway, action: str, arguments: str = ""):
    service_type = gateway["service_type"]
    body = SOAP_ENVELOPE.format(
        action=f'<u:{action} xmlns:u="{service_type}">{arguments}</u:{action}>'
    )
    response = requests.post(
        gateway["control_url"],
        data=body.encode("utf-8"),
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPAction": f'"{service_type}#{action}"',
        },
        timeout=10,
    )
    response.raise_for_status()
    return ET.fromstring(response.content)


def _local_ipv4() -> str:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]


def _add_mapping_with_soap(port: int, lan_ip: str | None) -> dict:
    gateway = _discover_gateway()
    if not gateway:
        return {
            "status": "unsupported",
            "message": "No UPnP-capable router was discovered.",
        }
    internal_ip = lan_ip or _local_ipv4()
    arguments = (
        f"<NewRemoteHost></NewRemoteHost><NewExternalPort>{port}</NewExternalPort>"
        f"<NewProtocol>TCP</NewProtocol><NewInternalPort>{port}</NewInternalPort>"
        f"<NewInternalClient>{internal_ip}</NewInternalClient><NewEnabled>1</NewEnabled>"
        "<NewPortMappingDescription>Barkly Minecraft Server</NewPortMappingDescription>"
        "<NewLeaseDuration>0</NewLeaseDuration>"
    )
    _soap(gateway, "AddPortMapping", arguments)
    query = (
        f"<NewRemoteHost></NewRemoteHost><NewExternalPort>{port}</NewExternalPort>"
        "<NewProtocol>TCP</NewProtocol>"
    )
    mapping = _soap(gateway, "GetSpecificPortMappingEntry", query)
    values = {
        child.tag.rsplit("}", 1)[-1]: child.text or "" for child in mapping.iter()
    }
    if values.get("NewInternalClient") != internal_ip or values.get(
        "NewInternalPort"
    ) != str(port):
        return {
            "status": "failed",
            "message": "Router did not confirm the requested TCP port mapping.",
        }
    external = _soap(gateway, "GetExternalIPAddress")
    external_ip = next(
        (
            node.text
            for node in external.iter()
            if node.tag.rsplit("}", 1)[-1] == "NewExternalIPAddress"
        ),
        None,
    )
    return {
        "status": "mapped",
        "lan_ip": internal_ip,
        "external_ip": external_ip,
        "message": "Router confirmed the TCP port mapping; public reachability is not guaranteed.",
    }


def add_tcp_mapping(port: int = 25565, lan_ip: str | None = None) -> dict:
    if not 1 <= port <= 65535:
        raise ValueError("UPnP port must be between 1 and 65535.")
    try:
        if miniupnpc is not None:
            device = miniupnpc.UPNP()
            device.discoverdelay = 200
            if not device.discover() or not device.selectigd():
                return {
                    "status": "unsupported",
                    "message": "No UPnP-capable router was discovered.",
                }
            internal_ip = lan_ip or device.lanaddr
            if not device.addportmapping(
                port, "TCP", internal_ip, port, "Barkly Minecraft Server", ""
            ):
                return {
                    "status": "failed",
                    "message": "Router rejected the TCP port mapping.",
                }
            mapping = device.getportmapping(port, "TCP")
            if not mapping:
                return {
                    "status": "failed",
                    "message": "Router did not confirm the requested TCP mapping.",
                }
            external_ip = device.externalipaddress()
            return {
                "status": "mapped",
                "lan_ip": internal_ip,
                "external_ip": external_ip,
                "message": "Router confirmed the TCP port mapping; public reachability is not guaranteed.",
            }
        return _add_mapping_with_soap(port, lan_ip)
    except (OSError, requests.RequestException, ET.ParseError) as exc:
        return {"status": "error", "message": f"UPnP configuration failed: {exc}"}
