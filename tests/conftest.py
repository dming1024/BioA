import os

# Hermetic defaults: never let a developer's BioA/.env enable a real LLM.
os.environ["BIOA_ENV"] = "test"
os.environ["BIOA_LLM_PROVIDER"] = "disabled"
os.environ["BIOA_LLM_BASE_URL"] = ""
os.environ["BIOA_LLM_MODEL"] = ""
os.environ["BIOA_LLM_API_KEY"] = ""
os.environ["BIOA_ALLOWED_DATA_ROOTS"] = ""

import pytest  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402
from sqlalchemy.pool import StaticPool  # noqa: E402

import bioa.db.models  # noqa: E402,F401
from bioa.db.base import Base  # noqa: E402


@pytest.fixture
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, expire_on_commit=False)
    session = Session()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()
