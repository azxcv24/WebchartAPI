"""SMB / CIFS 인제스트 백엔드 (smbprotocol의 smbclient).

URI:     smb://host/share/path/file.csv
creds:   username, password, [domain]
options: port (기본 445)

TCP 연결은 SSRF 가드가 검사한 IP로만 연다. 인증 대상 이름(SPN)과 UNC 경로는 원래 이름이다
(register_pinned_session 참고).
"""

from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import unquote, urlparse

from webchart.config import settings
from webchart.core.concurrency import run_in_thread
from webchart.core.errors import ConnectorError, WebchartError
from webchart.models.dataset import DatasetMeta, RemoteSourceSpec
from webchart.services.ingest.common import (
    CappedDownload,
    guard_egress_host,
    require_lib,
    temp_download_path,
    validate_remote_format,
)
from webchart.services.ingest.ingest_options import IngestOptions
from webchart.services.ingest.upload import convert_to_parquet

SMB_DEFAULT_PORT = 445


def register_pinned_session(
    smbclient: ModuleType,
    connection_cache: dict[str, Any],
    *,
    host: str,
    address: str,
    port: int,
    username: str | None,
    password: str | None,
    timeout_s: float,
) -> Any:
    """address로 TCP 연결을 열고 host 이름으로 인증한 세션을 connection_cache에 넣어 둔다.

    smbclient는 UNC의 서버 이름으로 이 캐시를 찾고, 없을 때만 그 이름으로 새로 접속한다
    (이름을 다시 풀어 DNS 리바인딩이 통한다). smbclient.register_session과 같은 키
    "{이름}:{포트}"에 미리 넣어 두면 open_file이 DNS를 풀지 않고 이 연결을 쓴다.
    연결 객체를 돌려준다 (호출자가 이 연결만 쓰였는지 확인한다).

    인증: Session의 hostname_override(smbprotocol 1.17+)로 SPNEGO 대상 이름을 원래 이름
    (cifs/<host>)으로 둔다.
    - Kerberos: 서비스 티켓을 이 SPN으로 받으므로 IP로 접속해도 그대로 동작한다. UNC에 IP를
      넣는 방식은 SPN이 cifs/<IP>가 되어 Kerberos가 실패하고 NTLM으로만 인증된다.
      (Kerberos는 python-gssapi가 있을 때만 쓰인다. 없으면 negotiate가 NTLM으로 인증한다.)
    - NTLM: 대상 이름(MsvAvTargetName)도 cifs/<host>라, SMB 서버 이름 강화(SPN 대상 검사)를
      켠 Windows 서버에서도 이름으로 접속한 것과 같다.
    IP로 바뀌는 것은 TCP 접속과 SMB 3.1.1 협상의 NETNAME 컨텍스트(서버가 참고만 한다)뿐이다.
    """
    connection_module = require_lib("smbprotocol.connection", "connectors")
    session_module = require_lib("smbprotocol.session", "connectors")
    config = smbclient.ClientConfig()

    connection = connection_module.Connection(
        config.client_guid, address, port, require_signing=True
    )
    # 협상·인증이 실패해도 reset_connection_cache가 소켓과 수신 스레드를 닫도록 먼저 넣는다
    connection_cache[f"{host.lower()}:{port}"] = connection
    connection.connect(timeout=timeout_s)
    session = session_module.Session(
        connection,
        username=username,
        password=password,
        require_encryption=False,
        hostname_override=host,
        auth_protocol=config.auth_protocol,
    )
    session.connect()
    return connection


class SmbIngestBackend:
    """SMB 공유에서 파일을 내려받아 Parquet으로 변환한다."""

    @property
    def supported_protocols(self) -> list[str]:
        return ["smb"]

    @staticmethod
    def _unc_path(uri: str) -> str:
        # smb://host/share/dir/file.csv  ->  UNC 경로 \\host\share\dir\file.csv
        parsed = urlparse(uri)
        host = parsed.hostname
        path = unquote(parsed.path)
        if not host or not path.strip("/"):
            raise ConnectorError(f"Invalid SMB URI (need smb://host/share/path): {uri}")
        return "\\\\" + host + path.replace("/", "\\")

    async def ingest_to_parquet(self, spec: RemoteSourceSpec, dest: Path) -> DatasetMeta:
        smbclient = require_lib("smbclient", "connectors")

        dataset_id = dest.name
        suffix = validate_remote_format(spec.uri)
        temp_path = temp_download_path(dataset_id, suffix)
        host = urlparse(spec.uri).hostname
        address = guard_egress_host(host)
        unc = self._unc_path(spec.uri)
        port = int(spec.options.get("port") or SMB_DEFAULT_PORT)

        creds = spec.credentials
        open_kwargs: dict = {"port": port, "connection_timeout": settings.connector_timeout}
        if creds.get("username"):
            open_kwargs["username"] = creds["username"]
        if creds.get("password"):
            open_kwargs["password"] = creds["password"]
        if creds.get("domain"):
            # smbprotocol은 DOMAIN\user 형식을 받는다. 이미 도메인이 붙은 이름은 그대로 둔다
            user = open_kwargs.get("username", "")
            if user and "\\" not in user:
                open_kwargs["username"] = f"{creds['domain']}\\{user}"

        def _download() -> None:
            # 연결·세션은 이 요청 전용 캐시에 두고 끝나면 닫는다. smbclient의 기본 전역 캐시는
            # 같은 서버에 사용자 이름이 같으면(이름이 없으면 아무 세션이나) 앞 요청이 인증한
            # 세션을 비밀번호 확인 없이 다시 써서, 다른 요청이 틀린 비밀번호로도 읽게 된다.
            connection_cache: dict = {}
            try:
                pinned_connection = None
                if host and address != host:  # 가드가 꺼져 있으면 이름으로 접속한다
                    pinned_connection = register_pinned_session(
                        smbclient,
                        connection_cache,
                        host=host,
                        address=address,
                        port=port,
                        username=open_kwargs.get("username"),
                        password=open_kwargs.get("password"),
                        timeout_s=settings.connector_timeout,
                    )
                # 읽기 공유(share_access="r")로 연다. 기본값은 독점 열기라 다른 클라이언트가
                # 열어 둔 파일이나 같은 파일을 동시에 가져오는 요청이 공유 위반으로 실패한다.
                with (
                    smbclient.open_file(
                        unc,
                        mode="rb",
                        share_access="r",
                        connection_cache=connection_cache,
                        **open_kwargs,
                    ) as src,
                    CappedDownload(temp_path, suffix) as out,
                ):
                    # 읽기 전에 고정한 연결만 쓰였는지 확인한다. smbclient가 이름으로 따로
                    # 접속했다면(다른 서버로 가는 DFS 참조 등) 검사하지 않은 주소라 받지 않는다.
                    if pinned_connection is not None and any(
                        connection is not pinned_connection
                        for connection in connection_cache.values()
                    ):
                        raise ConnectorError(
                            f"Refusing SMB connection outside the checked address for host "
                            f"{host!r} (e.g. a DFS referral to another server)"
                        )
                    out.copy_from(src)
            except WebchartError:
                temp_path.unlink(missing_ok=True)
                raise
            except Exception as e:
                temp_path.unlink(missing_ok=True)
                raise ConnectorError(f"SMB download failed for {spec.uri}: {e}") from e
            finally:
                smbclient.reset_connection_cache(
                    fail_on_error=False, connection_cache=connection_cache
                )

        await run_in_thread(_download)
        options = IngestOptions.from_mapping(spec.options)
        return await run_in_thread(convert_to_parquet, temp_path, dataset_id, options=options)
