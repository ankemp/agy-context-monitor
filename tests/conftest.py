import pytest


@pytest.fixture(autouse=True)
def _isolate_agy_projects_dir(monkeypatch: pytest.MonkeyPatch, tmp_path):
    monkeypatch.setenv("AGY_PROJECTS_DIR", str(tmp_path / "_no_projects_config"))
