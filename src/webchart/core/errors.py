"""WebchartAPI 예외 계층과 HTTP 응답 변환.

각 예외는 기계가 읽는 `code`를 가지며, API 계층은 `webchart_error_to_http`로
상태 코드와 `{"code", "message"}` 본문을 만든다.
"""

from fastapi import HTTPException, status


class WebchartError(Exception):
    """WebchartAPI 예외의 기반 클래스. `code`가 HTTP 상태 코드 매핑의 키다."""

    def __init__(self, message: str, code: str = "INTERNAL_ERROR"):
        self.message = message
        self.code = code
        super().__init__(message)

    def __reduce__(self) -> tuple[object, ...]:
        """pickle: 하위 클래스 생성자 인자가 달라도 같은 예외로 되살린다.

        그리기 프로세스에서 난 예외(PyramidBuildingError 등)가 서버 프로세스로 돌아올 때 쓴다.
        기본 방식은 `cls(*args)`로 다시 만들어, 생성자 인자가 메시지와 다른 하위 클래스에서
        실패한다 (실패하면 프로세스 풀 전체가 깨진다).
        """
        return (_restore_error, (type(self), self.message, dict(self.__dict__)))


def _restore_error(
    cls: type[WebchartError], message: str, state: dict[str, object]
) -> WebchartError:
    error = cls.__new__(cls)
    Exception.__init__(error, message)
    error.__dict__.update(state)
    return error


class DatasetNotFoundError(WebchartError):
    def __init__(self, dataset_id: str):
        super().__init__(f"Dataset not found: {dataset_id}", "DATASET_NOT_FOUND")


class DatasetProcessingError(WebchartError):
    def __init__(self, message: str):
        super().__init__(message, "DATASET_PROCESSING_ERROR")


class UnsupportedFormatError(WebchartError):
    def __init__(self, fmt: str):
        super().__init__(f"Unsupported format: {fmt}", "UNSUPPORTED_FORMAT")


class SessionNotFoundError(WebchartError):
    def __init__(self, session_id: str):
        super().__init__(f"Session not found: {session_id}", "SESSION_NOT_FOUND")


class ProtocolNotSupportedError(WebchartError):
    def __init__(self, protocol: str):
        super().__init__(f"Unsupported protocol: {protocol}", "PROTOCOL_NOT_SUPPORTED")


class FileTooLargeError(WebchartError):
    def __init__(self, size: int, max_size: int):
        super().__init__(
            f"File size {size} exceeds maximum {max_size}",
            "FILE_TOO_LARGE",
        )


class QueryTooLargeError(WebchartError):
    def __init__(self, row_count: int, max_rows: int):
        super().__init__(
            f"Query would return {row_count} rows (max {max_rows}); narrow the range",
            "QUERY_TOO_LARGE",
        )


class ConnectorError(WebchartError):
    """원격 인제스트 커넥터 실패 (인증, 네트워크, 드라이버 미설치)."""

    def __init__(self, message: str):
        super().__init__(message, "CONNECTOR_ERROR")


class PyramidBuildingError(WebchartError):
    """피라미드를 만드는 중이라 지금은 그리지 않는다 (원본을 예산 넘게 읽어야 해서 너무 느리다).

    클라이언트는 `retry_after_s` 뒤에 다시 요청한다 (HTTP는 Retry-After 헤더).
    """

    retry_after_s = 5

    def __init__(self, dataset_id: str, x_column: str):
        super().__init__(
            f"데이터셋 '{dataset_id}'의 '{x_column}' 피라미드를 만드는 중이다. "
            "잠시 뒤 다시 요청한다",
            "PYRAMID_BUILDING",
        )
        self.dataset_id = dataset_id
        self.x_column = x_column


class ApiKeyNotFoundError(WebchartError):
    def __init__(self, key_id: str):
        super().__init__(f"API key not found: {key_id}", "API_KEY_NOT_FOUND")


class EmbedTokenNotFoundError(WebchartError):
    def __init__(self, token_id: str):
        super().__init__(f"Embed token not found: {token_id}", "EMBED_TOKEN_NOT_FOUND")


class InvalidChartSpecError(WebchartError):
    """차트 명세를 데이터셋에 맞출 수 없다 (없는 컬럼, x축으로 쓸 수 없는 컬럼 등)."""

    def __init__(self, message: str):
        super().__init__(message, "INVALID_CHART_SPEC")


class ForbiddenError(WebchartError):
    """인증은 됐지만 이 일을 할 권한(역할)이 없다."""

    def __init__(self, message: str):
        super().__init__(message, "FORBIDDEN")


def webchart_error_to_http(err: WebchartError) -> HTTPException:
    """WebchartError를 HTTPException으로 바꾼다. 매핑에 없는 code는 500이다."""
    status_map = {
        "DATASET_NOT_FOUND": status.HTTP_404_NOT_FOUND,
        "SESSION_NOT_FOUND": status.HTTP_404_NOT_FOUND,
        "CHART_NOT_FOUND": status.HTTP_404_NOT_FOUND,
        "API_KEY_NOT_FOUND": status.HTTP_404_NOT_FOUND,
        "EMBED_TOKEN_NOT_FOUND": status.HTTP_404_NOT_FOUND,
        "FORBIDDEN": status.HTTP_403_FORBIDDEN,
        "DATASET_MISMATCH": status.HTTP_400_BAD_REQUEST,
        "UNSUPPORTED_FORMAT": status.HTTP_400_BAD_REQUEST,
        "PROTOCOL_NOT_SUPPORTED": status.HTTP_400_BAD_REQUEST,
        "FILE_TOO_LARGE": status.HTTP_413_CONTENT_TOO_LARGE,
        "QUERY_TOO_LARGE": status.HTTP_413_CONTENT_TOO_LARGE,
        "DATASET_PROCESSING_ERROR": status.HTTP_422_UNPROCESSABLE_CONTENT,
        "INVALID_CHART_SPEC": status.HTTP_422_UNPROCESSABLE_CONTENT,
        "CONNECTOR_ERROR": status.HTTP_502_BAD_GATEWAY,
        "PYRAMID_BUILDING": status.HTTP_503_SERVICE_UNAVAILABLE,
    }
    headers = None
    if isinstance(err, PyramidBuildingError):
        headers = {"Retry-After": str(err.retry_after_s)}
    return HTTPException(
        status_code=status_map.get(err.code, status.HTTP_500_INTERNAL_SERVER_ERROR),
        detail={"code": err.code, "message": err.message},
        headers=headers,
    )
