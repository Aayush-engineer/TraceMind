"""Guard against SSRF for any URL a tenant gives us to call (eval webhook_url, alert webhooks)."""
import ipaddress
import os
import socket
from urllib.parse import urlparse


class UnsafeURL(ValueError):
    pass


def _allow_private() -> bool:
    # Self-hosters evaluating an agent on localhost / a docker network need this.
    return os.getenv("ALLOW_PRIVATE_WEBHOOKS", "").lower() in ("1", "true", "yes")


def validate_outbound_url(url: str) -> str:
    """Return the url if it is safe to call, otherwise raise UnsafeURL."""
    parsed = urlparse(url or "")
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise UnsafeURL("URL must be http(s) with a hostname")
    if parsed.username or parsed.password:
        raise UnsafeURL("URL must not contain credentials")
    if _allow_private():
        return url

    try:
        infos = socket.getaddrinfo(parsed.hostname, parsed.port or 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise UnsafeURL(f"Cannot resolve host '{parsed.hostname}'")

    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified):
            raise UnsafeURL(
                "URL resolves to a private/internal address. Set "
                "ALLOW_PRIVATE_WEBHOOKS=true if you run TraceMind on a trusted network."
            )
    return url
