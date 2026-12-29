"""
Fetch the document behind a client_id that is a web address (CIMD).

The address comes from whoever built the sign-in link, so the fetch must not
reach private networks, follow redirects, or tie up a thread: it connects only
to an address it has checked, and has size and total time limits.
"""
import http.client
import ipaddress
import json
import re
import socket
import ssl
import threading
from urllib.parse import urlsplit

MAX_URL_LENGTH = 512
MAX_BYTES = 20 * 1024
TIMEOUT_SECONDS = 5

DEFAULT_CACHE_SECONDS = 60 * 60
MIN_CACHE_SECONDS = 5 * 60
MAX_CACHE_SECONDS = 24 * 60 * 60


class ClientMetadataError(Exception):
    """The document couldn't be fetched, or isn't acceptable."""


def is_client_url(client_id):
    return client_id.startswith("https://")


def fetch_client_document(url):
    """Return ``(document, cache_seconds)`` or raise ``ClientMetadataError``."""
    host, target = _split(url)
    body, cache_control = _get(host, _public_address(host), target)
    try:
        document = json.loads(body)
    except (ValueError, RecursionError):
        raise ClientMetadataError("The app's details aren't valid JSON.")
    if not isinstance(document, dict):
        raise ClientMetadataError("The app's details aren't a JSON object.")
    if document.get("client_id") != url:
        raise ClientMetadataError("The app's details are for a different address.")
    return document, _cache_seconds(cache_control)


def _split(url):
    """Check the address and return its host and the path to request."""
    bad = ClientMetadataError("The app's address isn't valid.")
    if len(url) > MAX_URL_LENGTH or not re.fullmatch(r"[!-\[\]-~]+", url):
        raise bad  # anything but printable ASCII, or a backslash
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise bad
    if (parts.scheme != "https" or not parts.hostname or "@" in parts.netloc
            or port not in (None, 443) or "#" in url or parts.path in ("", "/")):
        raise bad
    if any(part in (".", "..") for part in re.sub("%2e", ".", parts.path, flags=re.I).split("/")):
        raise bad
    return parts.hostname, parts.path + (f"?{parts.query}" if parts.query else "")


def _public_address(host):
    try:
        found = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise ClientMetadataError("The app's address couldn't be found.")
    addresses = [info[4][0] for info in found]
    if not addresses or not all(is_public(a) for a in addresses):
        raise ClientMetadataError("The app's address isn't on the public internet.")
    # Prefer IPv4, which every host can reach.
    return sorted(addresses, key=lambda a: ":" in a)[0]


def is_public(address):
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False  # includes scoped addresses such as fe80::1%eth0
    if ip.version == 6:
        # Ordinary IPv6 only: not the ranges that wrap an IPv4 address.
        if ip not in ipaddress.ip_network("2000::/3") or ip.sixtofour or ip.teredo:
            return False
    return ip.is_global and not ip.is_multicast


def _get(host, address, target):
    """
    GET over TLS from exactly ``address``, so the host can't resolve to
    somewhere else after the check. The certificate must still match ``host``.
    """
    sock = None
    timer = None
    try:
        raw = socket.create_connection((address, 443), timeout=TIMEOUT_SECONDS)
        sock = raw
        sock = ssl.create_default_context().wrap_socket(
            raw, server_hostname=host, do_handshake_on_connect=False)

        # Socket timeouts restart with every byte, so a slow server could hold
        # the thread. This ends the whole exchange.
        timer = threading.Timer(TIMEOUT_SECONDS, _hang_up, [sock])
        timer.daemon = True
        timer.start()
        sock.do_handshake()

        connection = http.client.HTTPConnection(host)
        connection.sock = sock
        connection.request("GET", target, headers={
            "Host": host, "Accept": "application/json", "User-Agent": "Robin", "Connection": "close",
        })
        response = connection.getresponse()
        if response.status != 200:
            raise ClientMetadataError(f"The app's address answered with status {response.status}.")
        body = response.read(MAX_BYTES + 1)
        if len(body) > MAX_BYTES:
            raise ClientMetadataError("The app's details are too large.")
        return body, response.getheader("Cache-Control", "")
    except (OSError, ValueError, AttributeError, http.client.HTTPException):
        # ValueError and AttributeError: the timer closed the socket mid-read.
        raise ClientMetadataError("The app's address didn't respond.")
    finally:
        if timer:
            timer.cancel()
        if sock:
            sock.close()


def _hang_up(sock):
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _cache_seconds(cache_control):
    value = cache_control.lower()
    if "no-store" in value or "no-cache" in value:
        return MIN_CACHE_SECONDS
    match = re.search(r"max-age=(\d{1,9})", value)
    seconds = int(match.group(1)) if match else DEFAULT_CACHE_SECONDS
    return max(MIN_CACHE_SECONDS, min(seconds, MAX_CACHE_SECONDS))
