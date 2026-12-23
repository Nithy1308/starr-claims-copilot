import os
import shutil
import tempfile
from pathlib import Path

_TEST_ROOT = Path(tempfile.mkdtemp(prefix="starr-tests-"))
os.environ.update(
    {
        "DATA_DIR": str(_TEST_ROOT / "data"),
        "EVAL_HOOK_ENABLED": "true",
        "CORE_LOOKUP_ENABLED": "false",
        "CORE_PUSH_ENABLED": "false",
        "WORKER_ENABLED": "false",
        "LLM_PROVIDER": "none",
        "OCR_PROVIDER": "none",
        "AUTH_ENABLED": "false",
        "WORKER_POLL_SECONDS": "0.05",
    }
)

import pytest


@pytest.fixture(scope="session", autouse=True)
def _cleanup_root():
    yield
    shutil.rmtree(_TEST_ROOT, ignore_errors=True)


@pytest.fixture(autouse=True)
def clean_database():
    from app.config import get_settings
    from app.db import Base, get_engine, init_db

    get_settings.cache_clear()
    init_db()
    engine = get_engine()
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    yield
