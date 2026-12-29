"""사용자 입력(데이터셋 ID, 컬럼 이름)으로 데이터 디렉터리 밖을 가리키지 못하게 한다."""

import pytest

from webchart.application.windows import pyramid_dir


def test_dataset_id_cannot_escape_data_dir(client, tmp_data_dir):
    keep = tmp_data_dir / "keep.txt"
    keep.write_text("precious")
    # ".."·"."은 HTTP 클라이언트가 경로를 정규화해 다른 라우트로 간다.
    # "%2e%2e"는 서버에서 ".."이 된다
    for dataset_id in ("%2e%2e", "..", ".", "a.b"):
        response = client.delete(f"/api/v1/datasets/{dataset_id}")
        assert response.status_code in (404, 405), (dataset_id, response.status_code)
    for dataset_id in ("%2e%2e", "a.b"):
        assert client.get(f"/api/v1/datasets/{dataset_id}").status_code == 404
    assert keep.read_text() == "precious"
    assert (tmp_data_dir / "datasets").is_dir()


@pytest.mark.parametrize("column", ["../..", "..", "a/b", "/abs", "x\\y", ""])
def test_pyramid_dir_stays_inside_dataset(tmp_data_dir, column):
    path = pyramid_dir("d1", column)
    assert path.parent == tmp_data_dir / "datasets" / "d1" / "pyramid"
    assert path.name.startswith("_h_")


def test_pyramid_dir_keeps_plain_names():
    assert pyramid_dir("d1", "온도 (°C)").name == "온도 (°C)"
