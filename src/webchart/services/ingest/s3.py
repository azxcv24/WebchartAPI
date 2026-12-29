"""S3 / MinIO 인제스트 백엔드.

MinIO는 S3 호환이라 boto3 기반 백엔드 하나로 둘 다 처리한다. MinIO는
options.endpoint_url(예: http://minio:9000)을 주면 되고, 사용자 지정 엔드포인트가 있으면
path-style 주소 방식이 자동으로 선택된다.

URI:     s3://bucket/key/path.parquet   (또는 minio://bucket/key)
creds:   access_key, secret_key, [session_token]
options: endpoint_url, region, addressing_style ('path'|'virtual'|'auto')

사용자 지정 엔드포인트는 SSRF 가드가 검사한 IP로만 접속한다 (s3_pinning.PinnedEndpointSender).
SigV4 서명과 Host 헤더, TLS 이름은 원래 엔드포인트 이름 그대로다.
"""

from pathlib import Path
from urllib.parse import unquote, urlparse

from webchart.config import settings
from webchart.core.concurrency import run_in_thread
from webchart.core.errors import ConnectorError, WebchartError
from webchart.models.dataset import DatasetMeta, RemoteSourceSpec
from webchart.services.ingest.common import (
    CappedDownload,
    enforce_size,
    guard_egress_host,
    temp_download_path,
    validate_remote_format,
)
from webchart.services.ingest.ingest_options import IngestOptions
from webchart.services.ingest.upload import convert_to_parquet


class S3IngestBackend:
    """S3/MinIO에서 객체를 내려받아 Parquet으로 변환한다."""

    @property
    def supported_protocols(self) -> list[str]:
        return ["s3", "minio"]

    @staticmethod
    def _parse(uri: str) -> tuple[str, str]:
        """s3://bucket/key 를 (bucket, key)로 나눈다."""
        parsed = urlparse(uri)
        bucket = parsed.netloc
        key = unquote(parsed.path).lstrip("/")
        if not bucket or not key:
            raise ConnectorError(f"Invalid S3 URI (need s3://bucket/key): {uri}")
        return bucket, key

    @staticmethod
    def _client(spec: RemoteSourceSpec):
        """spec의 자격 증명·옵션으로 boto3 S3 클라이언트를 만든다."""
        import boto3
        from botocore.config import Config

        creds = spec.credentials
        opts = spec.options

        kwargs: dict = {
            "service_name": "s3",
            "aws_access_key_id": creds.get("access_key") or creds.get("aws_access_key_id"),
            "aws_secret_access_key": (
                creds.get("secret_key") or creds.get("aws_secret_access_key")
            ),
            "region_name": opts.get("region") or opts.get("region_name") or "us-east-1",
        }
        if creds.get("session_token"):
            kwargs["aws_session_token"] = creds["session_token"]

        endpoint = opts.get("endpoint_url")
        if endpoint:
            kwargs["endpoint_url"] = endpoint

        # MinIO와 대부분의 자체 호스팅 게이트웨이는 path-style 주소 방식만 지원한다.
        addressing = opts.get("addressing_style") or ("path" if endpoint else "auto")
        kwargs["config"] = Config(
            signature_version="s3v4",
            s3={"addressing_style": addressing},
            connect_timeout=settings.connector_timeout,
            read_timeout=settings.connector_timeout,
        )
        return boto3.client(**kwargs)

    async def ingest_to_parquet(self, spec: RemoteSourceSpec, dest: Path) -> DatasetMeta:
        dataset_id = dest.name
        suffix = validate_remote_format(spec.uri)
        temp_path = temp_download_path(dataset_id, suffix)

        # 사용자 지정 엔드포인트(MinIO)는 임의 주소일 수 있어 검사하고, 검사한 IP로만 접속한다.
        # 없으면 AWS S3 공개 엔드포인트라 검사하지 않는다.
        endpoint = spec.options.get("endpoint_url")
        checked_addresses: dict[str, str] = {}
        if endpoint:
            endpoint_host = urlparse(endpoint).hostname or ""
            checked_addresses[endpoint_host] = guard_egress_host(endpoint_host)

        def _download() -> None:
            bucket, key = self._parse(spec.uri)
            client = self._client(spec)
            sender = None
            if endpoint:
                from webchart.services.ingest.s3_pinning import PinnedEndpointSender

                sender = PinnedEndpointSender(client.meta.config, checked_addresses)
                client.meta.events.register("before-send.s3", sender)
            try:
                # 내려받기 전에 ContentLength로 너무 큰 객체를 거부하고, 받는 동안에도
                # 실제로 받은 양으로 다시 끊는다 (그 사이 객체가 바뀌어도 상한을 지킨다).
                # 본문은 도중에 끊어도 연결이 남지 않게 with로 닫는다.
                obj = client.get_object(Bucket=bucket, Key=key)
                with obj["Body"] as body:
                    enforce_size(int(obj.get("ContentLength", 0)), suffix)
                    with CappedDownload(temp_path, suffix) as out:
                        out.copy_from(body)
            except WebchartError:
                temp_path.unlink(missing_ok=True)
                raise
            except Exception as e:
                temp_path.unlink(missing_ok=True)
                raise ConnectorError(f"S3 download failed for {spec.uri}: {e}") from e
            finally:
                if sender is not None:
                    sender.close()

        await run_in_thread(_download)
        # convert_to_parquet은 끝나면 temp_path를 스스로 지운다.
        options = IngestOptions.from_mapping(spec.options)
        return await run_in_thread(convert_to_parquet, temp_path, dataset_id, options=options)
