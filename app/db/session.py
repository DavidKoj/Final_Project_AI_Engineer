"""Database engine and session factory."""

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.db.models import Base


def make_engine(url: str, **kwargs) -> Engine:
    """Create an engine; SQLite gets WAL mode, foreign keys and a lock timeout for concurrent users."""
    if not url.startswith("sqlite"):
        return create_engine(url, **kwargs)
    connect_args = {"check_same_thread": False, "timeout": 30, **kwargs.pop("connect_args", {})}
    engine = create_engine(url, connect_args=connect_args, **kwargs)

    @event.listens_for(engine, "connect")
    def _configure_sqlite(dbapi_connection, _record) -> None:
        """Enable WAL journaling and foreign-key enforcement on every new SQLite connection."""
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


engine = make_engine(settings.database_url)
SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)


def init_db() -> None:
    """Create any missing tables (the schema is defined by the models; there are no migrations)."""
    Base.metadata.create_all(engine)
