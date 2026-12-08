"""S3 사용자 지정 엔드포인트(MinIO 등)를 SSRF 가드가 검사한 IP로만 접속하게 하는 botocore 처리기.

botocore에는 접속할 주소를 정하는 설정이 없어, 그대로 두면 urllib3가 접속할 때 이름을 다시
푼다. 검사와 접속 사이에 답을 내부 주소로 바꾸는 DNS 리바인딩이 그 틈을 쓴다. 그래서
`before-send` 이벤트(botocore의 공개 확장 지점)에서 서명이 끝난 요청을 받아 검사한 IP로 직접
보내고, botocore의 URLLib3Session과 같은 모양의 AWSResponse를 돌려준다.

boto3가 설치되어 있을 때만 import한다 ([connectors] extra).
"""

import os
from typing import Any
from urllib.parse import urlsplit

import botocore.exceptions as boto_errors
from botocore.awsrequest import AWSHTTPConnectionPool, AWSHTTPSConnectionPool, AWSResponse
from botocore.config import Config
from botocore.httpsession import create_urllib3_context, get_cert_path
from urllib3 import Timeout
from urllib3 import exceptions as urllib3_errors
from urllib3.connectionpool import HTTPConnectionPool
from urllib3.util.retry import Retry

from webchart.services.ingest.common import guard_egress_host

_DEFAULT_PORTS = {"http": 80, "https": 443}


def signed_host_header(url: str) -> str:
    """SigV4가 서명한 Host 값. botocore와 같은 규칙이다 (소문자, 기본 포트는 뺀다).

    서명에 들어간 값과 보낸 Host 헤더가 다르면 서버가 서명 불일치로 거부한다.
    """
    parts = urlsplit(url)
    host = parts.hostname or ""
    if ":" in host:  # IPv6 리터럴
        host = f"[{host}]"
    if parts.port is not None and parts.port != _DEFAULT_PORTS.get(parts.scheme):
        host = f"{host}:{parts.port}"
    return host


def ca_bundle_path() -> str:
    """https 인증서를 검사할 CA 묶음 경로.

    boto3.client를 verify 없이 만들 때와 같은 순서다: AWS_CA_BUNDLE → REQUESTS_CA_BUNDLE →
    certifi(없으면 botocore 내장 묶음). 사설 CA를 쓰는 MinIO는 AWS_CA_BUNDLE로 지정한다.
    """
    verify = os.environ.get("AWS_CA_BUNDLE") or os.environ.get("REQUESTS_CA_BUNDLE") or True
    return str(get_cert_path(verify))


class PinnedEndpointSender:
    """before-send 처리기: 서명이 끝난 요청을 가드가 검사한 IP로 보낸다.

        sender = PinnedEndpointSender(client.meta.config, {"minio.example": "203.0.113.5"})
        client.meta.events.register("before-send.s3", sender)
        ...
        sender.close()

    - 이름은 가드에서 한 번만 푼다. 미리 검사한 주소(checked_addresses)가 없는 이름(virtual
      주소 방식의 bucket.host 등)은 처음 볼 때 검사하고, 그 뒤로는 같은 IP를 쓴다(재시도 포함).
    - Host 헤더는 원래 이름이다. SigV4 서명에 들어간 값이라 그대로 보내야 서명이 맞는다.
    - https는 SNI와 인증서 이름 검사를 원래 이름으로 한다. CA 묶음은 botocore와 같다.
    - 본문은 미리 읽지 않고 스트리밍으로 넘긴다. 크기 상한(CappedDownload)이 받는 동안 끊는다.
    - 가드가 꺼져 있으면(가드가 이름을 그대로 돌려주면) None을 돌려 botocore가 이름으로 보낸다.
    - 프록시 설정(HTTP(S)_PROXY)은 쓰지 않는다. 검사한 IP로 바로 접속해야 고정이 의미가 있다.
    """

    def __init__(self, config: Config, checked_addresses: dict[str, str]) -> None:
        self._addresses = dict(checked_addresses)
        self._timeout = Timeout(connect=config.connect_timeout, read=config.read_timeout)
        self._pools: dict[tuple[str, str, str, int], HTTPConnectionPool] = {}

    def __call__(self, request: Any, **kwargs: Any) -> AWSResponse | None:
        url = urlsplit(request.url)
        host = url.hostname or ""
        address = self._address_for(host)
        if address == host:
            return None
        pool = self._pool_for(url.scheme, host, address, url.port or _DEFAULT_PORTS[url.scheme])

        headers = request.headers.copy()
        if "Host" not in headers:
            headers["Host"] = signed_host_header(request.url)
        target = (url.path or "/") + (f"?{url.query}" if url.query else "")
        transfer_encoding = headers.get("Transfer-Encoding", b"")
        if isinstance(transfer_encoding, str):
            transfer_encoding = transfer_encoding.encode()

        # 오류는 botocore와 같은 예외로 바꾼다 (botocore가 같은 기준으로 재시도한다).
        try:
            raw = pool.urlopen(
                method=request.method,
                url=target,
                body=request.body,
                headers=headers,
                retries=Retry(False),
                redirect=False,
                assert_same_host=False,
                preload_content=False,
                decode_content=False,
                chunked=transfer_encoding.lower() == b"chunked",
                enforce_content_length=False,
            )
        except urllib3_errors.SSLError as e:
            raise boto_errors.SSLError(endpoint_url=request.url, error=e) from e
        except urllib3_errors.NewConnectionError as e:
            raise boto_errors.EndpointConnectionError(endpoint_url=request.url, error=e) from e
        except urllib3_errors.ConnectTimeoutError as e:
            raise boto_errors.ConnectTimeoutError(endpoint_url=request.url, error=e) from e
        except urllib3_errors.ReadTimeoutError as e:
            raise boto_errors.ReadTimeoutError(endpoint_url=request.url, error=e) from e
        except urllib3_errors.ProtocolError as e:
            raise boto_errors.ConnectionClosedError(
                error=e, request=request, endpoint_url=request.url
            ) from e
        except urllib3_errors.HTTPError as e:
            raise boto_errors.HTTPClientError(error=e) from e

        response = AWSResponse(request.url, raw.status, raw.headers, raw)
        if not request.stream_output:
            # botocore처럼 스트리밍이 아닌 응답은 바로 읽어 연결을 풀에 돌려준다
            response.content  # noqa: B018
        return response

    def close(self) -> None:
        """만든 연결 풀을 모두 닫는다."""
        for pool in self._pools.values():
            pool.close()
        self._pools.clear()

    def _address_for(self, host: str) -> str:
        if host not in self._addresses:
            self._addresses[host] = guard_egress_host(host)
        return self._addresses[host]

    def _pool_for(self, scheme: str, host: str, address: str, port: int) -> HTTPConnectionPool:
        """address:port로 접속하는 연결 풀. https면 TLS 이름(SNI·인증서 검사)은 host다."""
        key = (scheme, host, address, port)
        if key not in self._pools:
            if scheme == "https":
                self._pools[key] = AWSHTTPSConnectionPool(
                    address,
                    port,
                    timeout=self._timeout,
                    cert_reqs="CERT_REQUIRED",
                    ca_certs=ca_bundle_path(),
                    ssl_context=create_urllib3_context(),
                    server_hostname=host,
                    assert_hostname=host,
                )
            else:
                self._pools[key] = AWSHTTPConnectionPool(address, port, timeout=self._timeout)
        return self._pools[key]
