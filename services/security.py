# services/security.py
import asyncio
import ipaddress
import logging
import socket
import time
import urllib.parse
from collections import OrderedDict
from typing import Tuple, Optional
import aiohttp

logger = logging.getLogger(__name__)

# Запрещенные IP-диапазоны (RFC 1918, Loopback, Link-Local, Cloud Metadata, Multicast, Unspecified)
BLOCKED_NETWORKS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),  # AWS/GCP/Azure Instance Metadata 169.254.169.254
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
    ipaddress.ip_network("::/128"),
)

_SHORT_DOMAINS = (
    "ya.cc", "clck.ru", "vk.cc", "t.co", "goo.gl",
    "bit.ly", "spotify.link", "band.link", "tinyurl.com",
)
_DNS_SAFETY_CACHE: OrderedDict[Tuple[str, int], Tuple[bool, str, float]] = OrderedDict()
_DNS_SAFETY_TTL = 60.0
_DNS_SAFETY_MAX = 256


def _is_short_domain(hostname: str) -> bool:
    host = hostname.lower().rstrip(".")
    return any(host == sd or host.endswith("." + sd) for sd in _SHORT_DOMAINS)


def is_ip_blocked(ip_str: str) -> bool:
    """Проверяет, входит ли данный IP адрес в список запрещенных приватных/локальных сетей."""
    try:
        ip_obj = ipaddress.ip_address(ip_str)
        if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
            ip_obj = ip_obj.ipv4_mapped
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_reserved or ip_obj.is_unspecified:
            return True
        for net in BLOCKED_NETWORKS:
            if ip_obj in net:
                return True
        return False
    except ValueError:
        return True


def _validate_url_syntax(url: str) -> Tuple[Optional[Tuple[str, int]], Tuple[bool, str]]:
    """Быстрая синхронная проверка схемы, хоста и прямых IP без DNS."""
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception:
        return None, (False, "Возникла ошибка 53. Проверьте ссылку.")

    if parsed.scheme.lower() not in ("http", "https"):
        return None, (False, "Возникла ошибка 54. Проверьте ссылку.")

    hostname = parsed.hostname
    if not hostname:
        return None, (False, "Возникла ошибка 55. Проверьте ссылку.")

    if hostname.lower() in ("localhost", "127.0.0.1", "0.0.0.0", "::1"):
        return None, (False, "Возникла ошибка 56. Проверьте ссылку.")

    try:
        ip_obj = ipaddress.ip_address(hostname)
        if is_ip_blocked(str(ip_obj)):
            return None, (False, "Возникла ошибка 57. Проверьте ссылку.")
        return None, (True, "")
    except ValueError:
        pass

    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    return (hostname.lower(), port), (True, "")


def _dns_cache_get(key: Tuple[str, int]) -> Optional[Tuple[bool, str]]:
    entry = _DNS_SAFETY_CACHE.get(key)
    if entry is None:
        return None
    ok, reason, exp = entry
    if time.monotonic() > exp:
        _DNS_SAFETY_CACHE.pop(key, None)
        return None
    _DNS_SAFETY_CACHE.move_to_end(key)
    return ok, reason


def _dns_cache_set(key: Tuple[str, int], ok: bool, reason: str) -> None:
    _DNS_SAFETY_CACHE[key] = (ok, reason, time.monotonic() + _DNS_SAFETY_TTL)
    _DNS_SAFETY_CACHE.move_to_end(key)
    if len(_DNS_SAFETY_CACHE) > _DNS_SAFETY_MAX:
        _DNS_SAFETY_CACHE.popitem(last=False)


def is_safe_url(url: str) -> Tuple[bool, str]:
    """
    Проверяет URL на допустимость и отсутствие SSRF:
    - Схема только http или https;
    - DNS resolution проверяет все полученные IP;
    - Запрещает localhost, 127.0.0.1, 169.254.169.254, RFC1918 и IPv6 аналоги.
    """
    host_port, immediate = _validate_url_syntax(url)
    if host_port is None:
        return immediate

    hostname, port = host_port
    try:
        addr_info = socket.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
        if not addr_info:
            return False, "Возникла ошибка 59. Проверьте ссылку и попробуйте ещё раз."
        for _family, _socktype, _proto, _canonname, sockaddr in addr_info:
            if is_ip_blocked(sockaddr[0]):
                return False, "Возникла ошибка 58. Проверьте ссылку."
    except socket.gaierror:
        return False, "Возникла ошибка 60. Проверьте ссылку и попробуйте ещё раз."
    except Exception:
        return False, "Возникла ошибка 61. Проверьте ссылку и попробуйте ещё раз."

    return True, ""


async def is_safe_url_async(url: str) -> Tuple[bool, str]:
    """Неблокирующая проверка URL на SSRF через loop.getaddrinfo с коротким TTL-кэшем."""
    host_port, immediate = _validate_url_syntax(url)
    if host_port is None:
        return immediate

    cached = _dns_cache_get(host_port)
    if cached is not None:
        return cached

    hostname, port = host_port
    loop = asyncio.get_running_loop()
    try:
        addr_info = await loop.getaddrinfo(hostname, port, proto=socket.IPPROTO_TCP)
        if not addr_info:
            return False, "Возникла ошибка 59. Проверьте ссылку и попробуйте ещё раз."
        for _family, _socktype, _proto, _canonname, sockaddr in addr_info:
            if is_ip_blocked(sockaddr[0]):
                _dns_cache_set(host_port, False, "Возникла ошибка 58. Проверьте ссылку.")
                return False, "Возникла ошибка 58. Проверьте ссылку."
    except socket.gaierror:
        return False, "Возникла ошибка 60. Проверьте ссылку и попробуйте ещё раз."
    except Exception:
        return False, "Возникла ошибка 61. Проверьте ссылку и попробуйте ещё раз."

    _dns_cache_set(host_port, True, "")
    return True, ""


async def safe_unshorten_url(url: str, session: aiohttp.ClientSession, max_redirects: int = 5) -> str:
    """
    Безопасно раскрывает сокращенные ссылки (ya.cc, clck.ru, spotify.link и т.д.)
    с валидацией SSRF перед КАЖДЫМ шагом редиректа.
    """
    current_url = url
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    }

    for _ in range(max_redirects):
        is_safe, reason = await is_safe_url_async(current_url)
        if not is_safe:
            logger.warning("SSRF заблокирован при редиректе: %s (%s)", current_url, reason)
            raise ValueError("Возникла ошибка 62. Проверьте ссылку и попробуйте ещё раз.")

        parsed = urllib.parse.urlparse(current_url)
        if not _is_short_domain(parsed.hostname or parsed.netloc):
            return current_url

        try:
            async with session.head(current_url, headers=headers, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                if resp.status in (301, 302, 303, 307, 308):
                    loc = resp.headers.get("Location")
                    if not loc:
                        break
                    next_url = urllib.parse.urljoin(current_url, loc)
                    current_url = next_url
                    continue
                else:
                    break
        except Exception:
            try:
                async with session.get(current_url, headers=headers, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=4)) as resp:
                    if resp.status in (301, 302, 303, 307, 308):
                        loc = resp.headers.get("Location")
                        if not loc:
                            break
                        next_url = urllib.parse.urljoin(current_url, loc)
                        current_url = next_url
                        continue
                    else:
                        break
            except Exception:
                break

    return current_url
