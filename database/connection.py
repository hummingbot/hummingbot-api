import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from .models import Base

logger = logging.getLogger(__name__)


class AsyncDatabaseManager:
    def __init__(self, database_url: str):
        # Convert postgresql:// to postgresql+asyncpg:// for async support
        if database_url.startswith("postgresql://"):
            database_url = database_url.replace("postgresql://", "postgresql+asyncpg://")

        self.engine = create_async_engine(
            database_url,
            # Connection pool settings for async
            pool_size=5,
            max_overflow=10,
            pool_timeout=30,
            pool_recycle=1800,  # Recycle connections after 30 minutes
            pool_pre_ping=True,  # Test connections before using them
            # Engine settings
            echo=False,  # Set to True for SQL query logging
            echo_pool=False,  # Set to True for connection pool logging
            # Connection arguments for asyncpg
            connect_args={
                "server_settings": {"application_name": "hummingbot-api"},
                "command_timeout": 60,
            }
        )
        self.async_session = async_sessionmaker(
            self.engine,
            class_=AsyncSession,
            expire_on_commit=False
        )

    async def create_tables(self):
        """Create all tables defined in the models."""
        try:
            async with self.engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)

                # Run lightweight migrations for existing tables
                await self._run_migrations(conn)

                # Drop Hummingbot's native tables since we use our custom orders/trades tables
                await self._drop_hummingbot_tables(conn)

            logger.info("Database tables created successfully")
        except Exception as e:
            logger.error(f"Failed to create database tables: {e}")
            raise

    async def _run_migrations(self, conn):
        """Run lightweight schema migrations for existing tables."""
        migrations = [
            # Add controller_id to executors table (default "main" for existing rows)
            (
                "executors", "controller_id",
                "ALTER TABLE executors ADD COLUMN controller_id TEXT NOT NULL DEFAULT 'main'"
            ),
            # Add error_log to executors table for storing errors on failed executors
            (
                "executors", "error_log",
                "ALTER TABLE executors ADD COLUMN error_log TEXT"
            ),
            # Add cum_fees_quote to position_holds table for tracking fees
            (
                "position_holds", "cum_fees_quote",
                "ALTER TABLE position_holds ADD COLUMN cum_fees_quote NUMERIC(30,18) NOT NULL DEFAULT 0"
            ),
            # Position-account rent, locked on open and refunded on close. create_all only
            # creates missing tables, so a model gaining a column reaches an existing
            # database only through this list. Both position tables carry the pair: DAMM v2
            # positions are NFTs with their own account, exactly like CLMM ones.
            (
                "gateway_clmm_positions", "position_rent",
                "ALTER TABLE gateway_clmm_positions ADD COLUMN position_rent NUMERIC(30,18)"
            ),
            (
                "gateway_clmm_positions", "position_rent_refunded",
                "ALTER TABLE gateway_clmm_positions ADD COLUMN position_rent_refunded NUMERIC(30,18)"
            ),
            (
                "gateway_amm_positions", "position_rent",
                "ALTER TABLE gateway_amm_positions ADD COLUMN position_rent NUMERIC(30,18)"
            ),
            (
                "gateway_amm_positions", "position_rent_refunded",
                "ALTER TABLE gateway_amm_positions ADD COLUMN position_rent_refunded NUMERIC(30,18)"
            ),
            # The trading type a swap was sent to, when the caller named one. The poller
            # reports a late confirmation under it; `connector` keeps the bare venue name.
            (
                "gateway_swaps", "trading_type",
                "ALTER TABLE gateway_swaps ADD COLUMN trading_type VARCHAR"
            ),
        ]
        for table, column, sql in migrations:
            try:
                # Check if column already exists
                result = await conn.execute(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = :table AND column_name = :column"
                    ),
                    {"table": table, "column": column}
                )
                if result.fetchone() is None:
                    # A migration may need more than the ALTER — a backfill, say — so an
                    # entry can carry several statements, run in order.
                    for statement in ((sql,) if isinstance(sql, str) else sql):
                        await conn.execute(text(statement))
                    logger.info(f"Migration: added {column} to {table}")
            except Exception as e:
                if self._is_duplicate_column_error(e):
                    # Column-already-exists is expected on repeat startups
                    logger.debug(f"Migration check for {table}.{column}: {e}")
                else:
                    message = f"Migration failed for {table}.{column}: {e}"
                    logger.error(message)
                    raise RuntimeError(message) from e

    @staticmethod
    def _is_duplicate_column_error(e: Exception) -> bool:
        """True for Postgres' column-already-exists, however the driver wraps it.

        SQLAlchemy exposes the driver's own exception via `.orig`; match on that first
        since the string test below also matches the statement text, so an ALTER that
        mentions a type or index name containing "already exists" would otherwise be
        misclassified as benign.
        """
        orig = getattr(e, "orig", None)
        if orig is not None:
            return orig.__class__.__name__ == "DuplicateColumnError"
        err_msg = str(e).lower()
        return "already exists" in err_msg or "duplicate column" in err_msg

    async def _drop_hummingbot_tables(self, conn):
        """Drop Hummingbot's native database tables since we use custom ones."""
        hummingbot_tables = [
            "hummingbot_orders",
            "hummingbot_trade_fills",
            "hummingbot_order_status"
        ]

        for table_name in hummingbot_tables:
            try:
                await conn.execute(text(f"DROP TABLE IF EXISTS {table_name}"))
                logger.info(f"Dropped Hummingbot table: {table_name}")
            except Exception as e:
                logger.debug(f"Could not drop table {table_name}: {e}")  # Use debug since table might not exist

    async def close(self):
        """Close all database connections."""
        await self.engine.dispose()
        logger.info("Database connections closed")

    def get_session(self) -> AsyncSession:
        """Get a new database session."""
        return self.async_session()

    @asynccontextmanager
    async def get_session_context(self) -> AsyncGenerator[AsyncSession, None]:
        """
        Get a database session with automatic error handling and cleanup.
        Usage:
            async with db_manager.get_session_context() as session:
                # Use session here
        """
        async with self.async_session() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise
            finally:
                await session.close()

    async def health_check(self) -> bool:
        """
        Check if the database connection is healthy.
        Returns:
            bool: True if connection is healthy, False otherwise.
        """
        try:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            return True
        except Exception as e:
            logger.error(f"Database health check failed: {e}")
            return False
