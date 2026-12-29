"""운영 명령: `python -m webchart.cli keys ...` (서버 없이 데이터 디렉터리의 키 파일을 다룬다).

    python -m webchart.cli keys create --name "acme 서버" --tenant acme --role write --days 90
    python -m webchart.cli keys list [--tenant acme]
    python -m webchart.cli keys revoke key_0123456789ab

Docker에서는 `docker compose exec api python -m webchart.cli keys create ...`.
키를 처음 발급하면 인증이 켜진다 (운영자 키 WEBCHART_API_KEYS가 없어도).
"""

import argparse
import json
import sys
from datetime import UTC, datetime

from webchart.application import api_keys
from webchart.core.errors import WebchartError
from webchart.models.auth import ApiKeyCreate, ApiKeyInfo, KeyRole


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m webchart.cli")
    groups = parser.add_subparsers(dest="group", required=True)
    keys = groups.add_parser("keys", help="API 키 발급·목록·폐기").add_subparsers(
        dest="command", required=True
    )

    create = keys.add_parser("create", help="키를 발급한다 (원본은 한 번만 출력된다)")
    create.add_argument("--name", required=True)
    create.add_argument("--tenant", help="데이터 소유 단위. 비우면 이 키만의 테넌트")
    create.add_argument("--role", choices=[r.value for r in KeyRole], default=KeyRole.WRITE.value)
    create.add_argument("--days", type=int, help="만료까지 일 수 (비우면 만료 없음)")
    create.add_argument("--rate-limit", type=int, help="분당 요청 상한 (비우면 서버 기본값)")

    listing = keys.add_parser("list", help="발급한 키 목록")
    listing.add_argument("--tenant")

    revoke = keys.add_parser("revoke", help="키를 폐기한다")
    revoke.add_argument("key_id")

    args = parser.parse_args(argv)
    now = datetime.now(UTC)
    try:
        if args.command == "create":
            raw, record = api_keys.issue_key(
                ApiKeyCreate(
                    name=args.name,
                    tenant=args.tenant,
                    role=KeyRole(args.role),
                    expires_in_days=args.days,
                    rate_limit_per_minute=args.rate_limit,
                )
            )
            _print({"key": raw, **ApiKeyInfo.of(record, now).model_dump(mode="json")})
            print("키 원본은 지금만 보인다. 바로 전달·보관한다.", file=sys.stderr)
        elif args.command == "list":
            records = api_keys.list_keys(args.tenant)
            _print([ApiKeyInfo.of(r, now).model_dump(mode="json") for r in records])
        elif args.command == "revoke":
            _print(ApiKeyInfo.of(api_keys.revoke_key(args.key_id), now).model_dump(mode="json"))
    except WebchartError as error:
        print(f"오류: {error.message}", file=sys.stderr)
        return 1
    return 0


def _print(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    sys.exit(main())
