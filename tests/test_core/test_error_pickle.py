"""예외가 프로세스 경계(pickle)를 넘어도 같은 예외로 돌아온다 (그리기 프로세스 → 서버)."""

import pickle

import pytest

from webchart.core.errors import (
    DatasetNotFoundError,
    FileTooLargeError,
    PyramidBuildingError,
    QueryTooLargeError,
    WebchartError,
)


@pytest.mark.parametrize(
    "error",
    [
        WebchartError("message", "SOME_CODE"),
        DatasetNotFoundError("ds"),
        FileTooLargeError(10, 5),
        QueryTooLargeError(5, 1),
        PyramidBuildingError("ds", "x"),
    ],
    ids=lambda error: type(error).__name__,
)
def test_error_round_trips_through_pickle(error):
    restored = pickle.loads(pickle.dumps(error))

    assert type(restored) is type(error)
    assert (restored.code, restored.message) == (error.code, error.message)
    assert str(restored) == str(error)
    assert restored.__dict__ == error.__dict__


def test_pyramid_building_error_keeps_retry_hint_and_column():
    restored = pickle.loads(pickle.dumps(PyramidBuildingError("ds", "x")))
    assert (restored.dataset_id, restored.x_column, restored.retry_after_s) == ("ds", "x", 5)
