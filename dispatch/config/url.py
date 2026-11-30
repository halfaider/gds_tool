"""Destination URL 보안 검증 기능."""

import ipaddress
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit


_METADATA_NETWORKS = (
    ipaddress.ip_network('169.254.0.0/16'),
    ipaddress.ip_network('100.100.100.200/32'),
    ipaddress.ip_network('fe80::/10'),
)

_METADATA_HOSTS = {
    'metadata',
    'metadata.google.internal',
    'metadata.google',
    'instance-data.ec2.internal',
    'metadata.azure.internal',
    'metadata.azure.com',
    'metadata.oraclecloud.com',
}


def validate_destination_url(value: Any) -> str:
    """Destination URL의 형식과 위험한 대상을 검증하고 정규화한다.

    내부망과 루프백 주소는 허용한다. 메타데이터·링크 로컬 주소, URL 인증정보,
    fragment, 경로 우회 및 제어 문자는 거부한다. Query String은 보존한다.
    """
    url = str(value or '').strip()
    if (
        not url
        or len(url) > 2048
        or any(ord(char) < 32 or ord(char) == 127 for char in url)
    ):
        raise ValueError('Destination URL이 비어 있거나 길이/문자 형식이 올바르지 않습니다.')

    try:
        parts = urlsplit(url)
        hostname = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ValueError('Destination URL의 호스트 또는 포트가 올바르지 않습니다.') from exc

    if parts.scheme.lower() not in ('http', 'https') or not parts.netloc or not hostname:
        raise ValueError('Destination URL은 유효한 http:// 또는 https:// 주소여야 합니다.')
    if (
        any(char.isspace() for char in hostname)
        or chr(92) in hostname
        or '%' in hostname
        or parts.netloc.endswith(':')
    ):
        raise ValueError('Destination URL의 호스트 형식이 올바르지 않습니다.')
    if parts.username is not None or parts.password is not None:
        raise ValueError(
            'Destination URL에 사용자명이나 비밀번호를 포함하지 마세요. 인증 설정을 사용하세요.'
        )
    if '#' in url:
        raise ValueError('Destination URL에는 fragment를 포함할 수 없습니다.')
    if port is not None and not 1 <= port <= 65535:
        raise ValueError('Destination URL의 포트는 1~65535 범위여야 합니다.')

    host = hostname.rstrip('.').lower()
    if not host:
        raise ValueError('Destination URL의 호스트 형식이 올바르지 않습니다.')
    if host in _METADATA_HOSTS:
        raise ValueError('클라우드 메타데이터 주소는 Destination 대상으로 사용할 수 없습니다.')

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None

    if address is not None:
        if address.is_unspecified or address.is_multicast:
            raise ValueError(
                'Destination URL에 지정되지 않은 IP 또는 멀티캐스트 IP를 사용할 수 없습니다.'
            )
        if any(address in network for network in _METADATA_NETWORKS):
            raise ValueError(
                '링크 로컬 또는 클라우드 메타데이터 IP는 Destination 대상으로 사용할 수 없습니다.'
            )
        mapped_ipv4 = (
            address.ipv4_mapped
            if address.version == 6 else None
        )
        if mapped_ipv4 is not None and any(
            mapped_ipv4 in network
            for network in _METADATA_NETWORKS
            if network.version == 4
        ):
            raise ValueError('클라우드 메타데이터 주소는 Destination 대상으로 사용할 수 없습니다.')
        if str(address) == 'fd00:ec2::254':
            raise ValueError('클라우드 메타데이터 주소는 Destination 대상으로 사용할 수 없습니다.')

    # 이중 인코딩된 경로 우회와 역슬래시도 차단하도록 반복해서 디코딩한다.
    decoded_path = parts.path or ''
    while True:
        decoded_path_next = unquote(decoded_path)
        if decoded_path_next == decoded_path:
            break
        decoded_path = decoded_path_next

    if chr(92) in decoded_path or any(
        ord(char) < 32 or ord(char) == 127 for char in decoded_path
    ):
        raise ValueError('Destination URL 경로에 역슬래시나 제어 문자를 사용할 수 없습니다.')
    if any(segment in ('.', '..') for segment in decoded_path.split('/')):
        raise ValueError('Destination URL 경로에 . 또는 .. 요소를 사용할 수 없습니다.')

    return urlunsplit((
        parts.scheme.lower(), parts.netloc, parts.path.rstrip('/'), parts.query, '',
    ))
