"""Destination 호스트가 메타데이터 주소로 해석되지 않도록 막는 공용 검사.

설정 검증(config)과 실제 요청 전송(transport)이 같은 규칙을 공유해야 하므로
어느 계층에도 의존하지 않는 domain에 둔다.
"""

import ipaddress
import re
import socket
from typing import Any
from urllib.parse import urlsplit

METADATA_NETWORKS = (
    ipaddress.ip_network('169.254.0.0/16'),
    ipaddress.ip_network('100.100.100.200/32'),
    ipaddress.ip_network('fe80::/10'),
)
NAT64_EMBEDDING_NETWORKS = (
    ipaddress.ip_network('64:ff9b::/96'),
)

METADATA_HOSTS = {
    'metadata',
    'metadata.google.internal',
    'metadata.google',
    'instance-data.ec2.internal',
    'metadata.azure.internal',
    'metadata.azure.com',
    'metadata.oraclecloud.com',
}

_NUMERIC_HOST_LABEL = re.compile(r'^(?:0[xX][0-9a-fA-F]+|[0-9]+)$')


def is_noncanonical_numeric_host(host: str) -> bool:
    """inet_aton이 IP로 해석할 수 있는 비표준 숫자형 호스트인지 판별한다.

    정수(2852039166), 16진수(0xa9fea9fe), 8진수·선행 0, 부분 표기(127.1) 등은
    ipaddress가 거부하지만 실제 연결 단계에서는 IP로 해석되므로, 표준 점 표기
    IPv4가 아닌 숫자형 호스트는 모두 거부 대상으로 본다.
    """
    labels = host.split('.')
    return bool(labels) and all(
        _NUMERIC_HOST_LABEL.match(label) for label in labels
    )


def check_address_allowed(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> None:
    """단일 IP가 메타데이터·링크 로컬 등 금지 대상인지 검사한다."""
    if address.is_unspecified or address.is_multicast:
        raise ValueError(
            'Destination URL에 지정되지 않은 IP 또는 멀티캐스트 IP를 사용할 수 없습니다.'
        )
    if any(address in network for network in METADATA_NETWORKS):
        raise ValueError(
            '링크 로컬 또는 클라우드 메타데이터 IP는 Destination 대상으로 사용할 수 없습니다.'
        )
    embedded_ipv4_addresses: list[ipaddress.IPv4Address] = []
    if address.version == 6:
        if address.ipv4_mapped is not None:
            embedded_ipv4_addresses.append(address.ipv4_mapped)
        if address.sixtofour is not None:
            embedded_ipv4_addresses.append(address.sixtofour)
        teredo = address.teredo
        if teredo is not None:
            embedded_ipv4_addresses.extend(teredo)
        address_value = int(address)
        for network in NAT64_EMBEDDING_NETWORKS:
            if address not in network:
                continue
            embedded_ipv4_addresses.append(
                ipaddress.IPv4Address(address_value & 0xFFFFFFFF),
            )
        # RFC 6052의 /32, /40, /48, /56, /64 형식은 IPv4가 u-octet
        # 앞뒤로 나뉜다. 커스텀 Pref64도 알려지지 않은 prefix를 통과하지 않도록
        # 예약된 u-octet과 suffix 구조가 일치하는 주소의 내장 IPv4를 검사한다.
        u_octet = (address_value >> 56) & 0xFF
        if u_octet == 0:
            for prefix_length in (32, 40, 48, 56, 64):
                bits_before_u = 64 - prefix_length
                bits_after_u = 32 - bits_before_u
                suffix_bits = 128 - (72 + bits_after_u)
                suffix_mask = (1 << suffix_bits) - 1
                if address_value & suffix_mask:
                    continue
                before_u = (
                    (address_value >> 64) & ((1 << bits_before_u) - 1)
                    if bits_before_u else 0
                )
                after_u = (
                    (address_value >> suffix_bits) & ((1 << bits_after_u) - 1)
                    if bits_after_u else 0
                )
                embedded_ipv4_addresses.append(ipaddress.IPv4Address(
                    (before_u << bits_after_u) | after_u,
                ))
        # 폐기된 IPv4-compatible IPv6 형식도 호환 계층에서 해석될 수 있다.
        if address_value >> 32 == 0 and address_value & 0xFFFFFFFF > 1:
            embedded_ipv4_addresses.append(
                ipaddress.IPv4Address(address_value & 0xFFFFFFFF),
            )
    if any(
        embedded in network
        for embedded in embedded_ipv4_addresses
        for network in METADATA_NETWORKS
        if network.version == 4
    ):
        raise ValueError('클라우드 메타데이터 주소는 Destination 대상으로 사용할 수 없습니다.')
    if str(address) == 'fd00:ec2::254':
        raise ValueError('클라우드 메타데이터 주소는 Destination 대상으로 사용할 수 없습니다.')


class DestinationHostResolutionError(ValueError):
    """Destination 호스트의 DNS 해석에 실패했음을 나타낸다."""


class ResolvedDestinationHost:
    """검증을 마친 Destination 호스트와 실제 연결에 사용할 IP 목록."""

    __slots__ = ('addresses', 'hostname', 'is_ip_literal', 'port', 'scheme')

    def __init__(
        self, hostname: str, port: int, scheme: str,
        addresses: tuple[str, ...], is_ip_literal: bool,
    ) -> None:
        self.hostname = hostname
        self.port = port
        self.scheme = scheme
        self.addresses = addresses
        self.is_ip_literal = is_ip_literal


def resolve_destination_host(value: Any) -> ResolvedDestinationHost:
    """호스트를 한 번만 해석하고 모든 결과 IP를 검사해 반환한다.

    반환된 IP를 실제 연결에 고정해야 검증과 연결 사이의 DNS 재해석
    (rebinding)을 막을 수 있다. DNS 해석에 실패하면 검증되지 않은 주소로
    연결되지 않도록 요청을 거부한다(fail-closed).
    """
    url = str(value or '').strip()
    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ValueError('Destination URL의 호스트 또는 포트가 올바르지 않습니다.') from exc
    scheme = parts.scheme.lower()
    if scheme not in ('http', 'https'):
        raise ValueError('Destination URL은 유효한 http:// 또는 https:// 주소여야 합니다.')
    host = (hostname or '').rstrip('.').lower()
    if not host:
        raise ValueError('Destination URL의 호스트 형식이 올바르지 않습니다.')
    if host in METADATA_HOSTS:
        raise ValueError('클라우드 메타데이터 주소는 Destination 대상으로 사용할 수 없습니다.')
    if port is None:
        port = 443 if scheme == 'https' else 80

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        check_address_allowed(address)
        return ResolvedDestinationHost(
            host, port, scheme, (str(address),), True,
        )
    if is_noncanonical_numeric_host(host):
        raise ValueError(
            'Destination URL의 IP는 표준 점 표기 IPv4 또는 IPv6 형식이어야 합니다.'
        )

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise DestinationHostResolutionError(
            f'Destination 호스트를 해석할 수 없습니다: {host}'
        ) from exc
    addresses: list[str] = []
    for info in infos:
        resolved = str(info[4][0]).split('%', 1)[0]
        if resolved in addresses:
            continue
        try:
            resolved_address = ipaddress.ip_address(resolved)
        except ValueError:
            continue
        check_address_allowed(resolved_address)
        addresses.append(str(resolved_address))
    if not addresses:
        raise DestinationHostResolutionError(
            f'Destination 호스트를 해석할 수 없습니다: {host}'
        )
    return ResolvedDestinationHost(
        host, port, scheme, tuple(addresses), False,
    )
