"""Advertising the broker on the LAN over zeroconf (mDNS / DNS-SD), so a client can find it without a typed URL
(#157, ADR-0018). The Home Assistant integration offers a broker it sees this way.

Off unless ``VRAMSTOKER_ZEROCONF=1``: it is something the broker sends to the network, which it never did before. Even then
nothing is sent when the broker listens on a loopback address, where no other machine could reach what is advertised.

What is advertised is the service ``_vramstoker._tcp`` at the broker's port, with three TXT records: ``version`` (the
package version), ``read_surface_version`` (``/health``'s ``wire.read_surface_version``) and ``name``. Never a token,
and nothing else from the config or the environment: :func:`txt_records` builds them from those three values alone.

A broker listening on every interface (``0.0.0.0``) advertises one address: the one this machine reaches the rest of
the network from (its default route). A GPU host usually has a Docker bridge per compose project, and a client handed
one of those addresses could not connect. To advertise a different interface, listen on its address.

The instance name is ``VRAMSTOKER_ZEROCONF_NAME``, else the host name. ``zeroconf`` is the ``[zeroconf]`` extra (the image
has it); without it the broker logs what to install and runs unadvertised. A failure to advertise never stops the
broker.

In a container, multicast reaches the LAN only on the host's network (``network_mode: host``). On a bridge network
the advertisement stays inside Docker and names an address the LAN cannot reach, so leave it off there.
"""

from __future__ import annotations

import contextlib
import ipaddress
import os
import socket
from dataclasses import dataclass
from typing import Any

import structlog

import vramstoker
from vramstoker.legacy import OLD_SERVICE_TYPE
from vramstoker.read_surface import READ_SURFACE_VERSION

log = structlog.get_logger(__name__)

SERVICE_TYPE = "_vramstoker._tcp.local."
# Also advertised under the type it had as argus-iris, with the same records, for clients that browse for that one
# (ADR-0033).
SERVICE_TYPES = (SERVICE_TYPE, OLD_SERVICE_TYPE)
ENABLE_ENV = "VRAMSTOKER_ZEROCONF"
NAME_ENV = "VRAMSTOKER_ZEROCONF_NAME"
_ANY = {"0.0.0.0", "::", ""}  # noqa: S104 - compared with, never bound


def enabled() -> bool:
    return os.environ.get(ENABLE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def is_loopback(host: str) -> bool:
    """Whether *host*, as given to ``serve --host``, is this machine only."""
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False  # a host name: it resolves to whatever the operator pointed it at


def txt_records(name: str) -> dict[str, str]:
    """The TXT records. Built from these values and nothing else, so no token or setting can end up in one."""
    return {"version": vramstoker.__version__, "read_surface_version": READ_SURFACE_VERSION, "name": name}


@dataclass(frozen=True)
class Advertisement:
    """What to advertise: decided once, at start, from how the broker was told to listen."""

    name: str
    port: int
    host: str  # as given to serve: an address, a host name, or 0.0.0.0 / :: for every interface

    @property
    def every_interface(self) -> bool:
        return self.host in _ANY


def plan(host: str, port: int) -> Advertisement | None:
    """The advertisement for a broker listening on *host*:*port*, or ``None`` when there should be none."""
    if not enabled():
        return None
    if is_loopback(host):
        log.warning("zeroconf_not_advertised", reason="the broker listens on a loopback address", host=host)
        return None
    name = os.environ.get(NAME_ENV, "").strip() or socket.gethostname().split(".")[0] or "vramstoker"
    return Advertisement(name=name, port=port, host=host)


def primary_address() -> str | None:
    """The address this machine uses to reach the rest of the network, or ``None`` without a route. Sends nothing:
    connecting a UDP socket only asks the kernel which source address it would use."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.0.2.1", 9))  # TEST-NET-1: never a real host
            address = probe.getsockname()[0]
        except OSError:
            return None
    return None if ipaddress.ip_address(address).is_loopback else address


def _addresses(ad: Advertisement) -> list[str]:
    """The addresses to publish: the default route's for 0.0.0.0, else the one the broker listens on."""
    if ad.every_interface:
        primary = primary_address()
        return [primary] if primary else []
    try:
        ipaddress.ip_address(ad.host)
    except ValueError:
        infos = socket.getaddrinfo(ad.host, ad.port, type=socket.SOCK_STREAM)
        found = dict.fromkeys(info[4][0] for info in infos)
        return [a for a in found if not ipaddress.ip_address(a).is_loopback]
    return [ad.host]


class Advertiser:
    """Registers the service while the broker runs. ``start`` and ``stop`` never raise."""

    def __init__(self, ad: Advertisement) -> None:
        self.ad = ad
        self._zeroconf: Any = None
        self._infos: list[Any] = []

    async def start(self) -> None:
        try:
            from zeroconf.asyncio import AsyncServiceInfo, AsyncZeroconf  # noqa: PLC0415
        except ImportError:
            log.warning(
                "zeroconf_not_advertised", reason="zeroconf is not installed: pip install 'vramstoker[zeroconf]'"
            )
            return
        try:
            addresses = _addresses(self.ad)
            if not addresses:
                log.warning(
                    "zeroconf_not_advertised", reason="no address other machines could reach", host=self.ad.host
                )
                return
            infos = [
                AsyncServiceInfo(
                    service_type,
                    f"{self.ad.name}.{service_type}",
                    port=self.ad.port,
                    parsed_addresses=addresses,
                    properties=txt_records(self.ad.name),
                    server=f"{socket.gethostname().split('.')[0]}.local.",
                )
                for service_type in SERVICE_TYPES
            ]
            self._zeroconf = AsyncZeroconf(interfaces=addresses)
            # Another broker with this name on the LAN: take "name-2" and carry on. The announcement itself goes out
            # in the background, so a slow network does not hold up the broker's start.
            for info in infos:
                await self._zeroconf.async_register_service(info, allow_name_change=True)
                self._infos.append(info)
        except BaseException as exc:  # a cancelled start is a BaseException: release what was made, then re-raise it
            await self.stop()
            if not isinstance(exc, Exception):
                raise
            # advertising is a convenience: the broker runs without it
            log.warning("zeroconf_not_advertised", reason=f"{type(exc).__name__}: {exc}")
            return
        log.info(
            "zeroconf_advertised", type=SERVICE_TYPE, name=self._infos[0].name, port=self.ad.port, addresses=addresses
        )

    async def stop(self) -> None:
        zc, self._zeroconf = self._zeroconf, None
        infos, self._infos = self._infos, []
        if zc is None:
            return
        for info in infos:
            with contextlib.suppress(Exception):
                # Returns the task that sends the goodbye. Wait for it, or closing would cancel it and clients would
                # keep the broker listed until its records expire.
                goodbye = await zc.async_unregister_service(info)
                if goodbye is not None:
                    await goodbye
        with contextlib.suppress(Exception):
            await zc.async_close()
