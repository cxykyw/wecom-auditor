from __future__ import annotations

import pytest

from core.config import load_config
from orchestration.runner import BatchRunner
from samples.generator import build_sample_catalog


@pytest.fixture(scope="session")
def full_run(tmp_path_factory):
    root = tmp_path_factory.mktemp("wecom_e2e")
    cfg = load_config()
    cfg["app"]["data_dir"] = str(root)
    catalog = build_sample_catalog(force=True)
    runner = BatchRunner(cfg, catalog)
    res = runner.run(interrupt_after=None, inject_transient_fault=True)
    assert res["status"] == "COMPLETED", res
    return {"cfg": cfg, "runner": runner, "result": res, "catalog": catalog, "root": root}
