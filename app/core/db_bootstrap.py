"""
Zero-Script Database Schema Bootstrap & Cloud `pg_dump` / `pg_restore` Migration Utility
========================================================================================
Guarantees that 100% of PostgreSQL tables, JSONB columns, unique constraints, foreign keys,
and performance indexes are created purely by `app/` (even if `scripts/` is absent or unused),
and supports clean `pg_dump` catalog export & cloud-managed PostgreSQL restoration.

CLI Usage:
  1. Initialize complete schema on configured DATABASE_URL (local or cloud):
       python -m app.core.db_bootstrap --init-schema
  2. Export pure music catalog (`artists`, `albums`, `tracks`) from local DB via `pg_dump`:
       python -m app.core.db_bootstrap --dump-catalog backups/crowdsonic_catalog.dump
  3. Initialize complete schema on Cloud DB & restore catalog dump (non-superuser safe):
       python -m app.core.db_bootstrap --restore-catalog backups/crowdsonic_catalog.dump --target-url "<CLOUD_DATABASE_URL>"
"""

import argparse
import asyncio
import logging
import os
import pathlib
import re
import shutil
import subprocess
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import asyncpg
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import normalize_asyncpg_database_url, settings

# Explicit import of ALL ORM models guarantees `Base.metadata` is 100% populated
# without touching or depending on any file under `scripts/`.
from app.models import (  # noqa: F401
    Album,
    Artist,
    Base,
    Track,
    User,
    UserHistory,
    UserPlatformAuth,
    engine,
)

logger = logging.getLogger("uvicorn.error")

CATALOG_TABLES_ORDERED: Tuple[str, ...] = ("artists", "albums", "tracks")

# Idempotent schema & index guards previously scattered in `scripts/ingest_*.py`,
# consolidated permanently into core `app/` alongside composite search indexes.
IDEMPOTENT_SCHEMA_DDL: Tuple[str, ...] = (
    "ALTER TABLE artists ADD COLUMN IF NOT EXISTS musicbrainz_artist_id VARCHAR(64)",
    "ALTER TABLE artists ADD COLUMN IF NOT EXISTS secondary_genres JSONB DEFAULT '[]'::jsonb",
    "ALTER TABLE artists ADD COLUMN IF NOT EXISTS avatar_url VARCHAR(500)",
    "ALTER TABLE artists ADD COLUMN IF NOT EXISTS verified BOOLEAN DEFAULT TRUE",
    "ALTER TABLE artists ADD COLUMN IF NOT EXISTS popularity_score DOUBLE PRECISION DEFAULT 80.0",
    "ALTER TABLE albums ADD COLUMN IF NOT EXISTS musicbrainz_release_id VARCHAR(64)",
    "ALTER TABLE albums ADD COLUMN IF NOT EXISTS subgenre VARCHAR(100) DEFAULT 'J-Pop Mainstream'",
    "ALTER TABLE albums ADD COLUMN IF NOT EXISTS release_year INTEGER DEFAULT 2024",
    "ALTER TABLE albums ADD COLUMN IF NOT EXISTS cover_url VARCHAR(500)",
    "ALTER TABLE tracks ADD COLUMN IF NOT EXISTS dedup_fingerprint VARCHAR(64)",
    "ALTER TABLE tracks ADD COLUMN IF NOT EXISTS musicbrainz_recording_id VARCHAR(64)",
    "ALTER TABLE tracks ADD COLUMN IF NOT EXISTS isrc VARCHAR(32)",
    "ALTER TABLE tracks ADD COLUMN IF NOT EXISTS release_year INTEGER DEFAULT 2024",
    "ALTER TABLE tracks ADD COLUMN IF NOT EXISTS track_number INTEGER DEFAULT 1",
    "ALTER TABLE tracks ADD COLUMN IF NOT EXISTS spotify_id VARCHAR(128)",
    "ALTER TABLE tracks ADD COLUMN IF NOT EXISTS youtube_video_id VARCHAR(128)",
    "ALTER TABLE tracks ADD COLUMN IF NOT EXISTS apple_music_id VARCHAR(128)",
    "ALTER TABLE tracks ADD COLUMN IF NOT EXISTS preview_url VARCHAR(500)",
    "ALTER TABLE tracks ADD COLUMN IF NOT EXISTS cover_url VARCHAR(500)",
    "ALTER TABLE tracks ADD COLUMN IF NOT EXISTS platform_publishers JSONB DEFAULT '{}'::jsonb NOT NULL",
    "ALTER TABLE tracks ADD COLUMN IF NOT EXISTS platform_links_cache JSONB",
    "ALTER TABLE tracks ADD COLUMN IF NOT EXISTS mood_tags JSONB DEFAULT '[]'::jsonb",
    "UPDATE tracks SET dedup_fingerprint = md5(id::text) WHERE dedup_fingerprint IS NULL",
    "ALTER TABLE tracks ALTER COLUMN dedup_fingerprint SET NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_tracks_dedup_fingerprint ON tracks (dedup_fingerprint)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_user_platform ON user_platform_auths (user_id, platform)",
    "CREATE INDEX IF NOT EXISTS ix_tracks_musicbrainz_recording_id ON tracks (musicbrainz_recording_id)",
    "CREATE INDEX IF NOT EXISTS ix_tracks_apple_music_id ON tracks (apple_music_id)",
    "CREATE INDEX IF NOT EXISTS ix_tracks_release_year ON tracks (release_year)",
    "CREATE INDEX IF NOT EXISTS ix_tracks_official_trust_views ON tracks (is_official_release, crowd_trust_score DESC, view_count DESC)",
    "CREATE INDEX IF NOT EXISTS ix_tracks_genre_official ON tracks (genre, subgenre, is_official_release)",
)


def _is_local_host(hostname: str) -> bool:
    return (hostname or "localhost").lower() in ("localhost", "127.0.0.1", "::1")


async def ensure_postgresql_database_exists(
    raw_database_url: Optional[str] = None,
    explicit_ssl_mode: Optional[str] = None,
) -> None:
    """
    Verify target PostgreSQL connectivity:
      - On local development hosts (`localhost` / `127.0.0.1`), automatically creates the target
        database if it does not exist yet.
      - On cloud-managed PostgreSQL (Supabase, Neon, Render, RDS, Cloud SQL), connects using
        normalized TLS settings and skips superuser `CREATE DATABASE` against `postgres`.
    """
    effective_raw = raw_database_url or settings.RAW_DATABASE_URL or settings.DATABASE_URL
    effective_ssl = explicit_ssl_mode if explicit_ssl_mode is not None else settings.DB_SSL_MODE
    norm_url, conn_args = normalize_asyncpg_database_url(effective_raw, effective_ssl)

    parsed = urllib.parse.urlparse(
        norm_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    )
    target_db = (parsed.path or "/music_recom").lstrip("/") or "music_recom"
    if not re.match(r"^[A-Za-z0-9_\-]{1,63}$", target_db):
        raise RuntimeError("Invalid PostgreSQL database identifier in DATABASE_URL.")

    user = urllib.parse.unquote(parsed.username or "postgres")
    password = urllib.parse.unquote(parsed.password or "")
    host = parsed.hostname or "localhost"
    port = parsed.port or 5432
    ssl_opt = conn_args.get("ssl")

    connect_kwargs: Dict[str, Any] = {
        "user": user,
        "password": password,
        "database": target_db,
        "host": host,
        "port": port,
    }
    if ssl_opt is not None:
        connect_kwargs["ssl"] = ssl_opt
    if "statement_cache_size" in conn_args:
        connect_kwargs["statement_cache_size"] = conn_args["statement_cache_size"]

    try:
        conn = await asyncpg.connect(**connect_kwargs)
        await conn.close()
    except asyncpg.InvalidCatalogNameError:
        if not _is_local_host(host):
            raise RuntimeError(
                f"Cloud-managed PostgreSQL database '{target_db}' on '{host}' was not found. "
                "Please create the database in your cloud provider dashboard and check DATABASE_URL."
            )
        admin_kwargs = dict(connect_kwargs)
        admin_kwargs["database"] = "postgres"
        sys_conn = await asyncpg.connect(**admin_kwargs)
        try:
            await sys_conn.execute(f'CREATE DATABASE "{target_db}"')
            logger.info(f"Automatically created local PostgreSQL database '{target_db}'.")
        finally:
            await sys_conn.close()
    except asyncpg.InvalidPasswordError as exc:
        logger.error(
            "\n======================================================================\n"
            f"PostgreSQL 密碼驗證失敗 (user='{user}', host='{host}:{port}')！\n"
            "請確認環境變數或 .env 檔案中的 DATABASE_URL 憑證正確。\n"
            "======================================================================"
        )
        raise exc


async def ensure_complete_schema_on_connection(conn: AsyncConnection) -> None:
    """
    Create all 6 ORM tables (`artists`, `albums`, `tracks`, `user`, `user_platform_auths`,
    `user_history`) and apply all column/constraint/index guards without using `scripts/`.
    """
    await conn.run_sync(Base.metadata.create_all)
    for stmt in IDEMPOTENT_SCHEMA_DDL:
        await conn.execute(text(stmt))


async def bootstrap_database_schema(target_database_url: Optional[str] = None) -> None:
    """
    Full self-contained database & table bootstrap entrypoint used both by FastAPI `lifespan`
    and standalone cloud deployment initialization (`python -m app.core.db_bootstrap --init-schema`).
    """
    await ensure_postgresql_database_exists(raw_database_url=target_database_url)

    if target_database_url:
        norm_url, conn_args = normalize_asyncpg_database_url(
            target_database_url, settings.DB_SSL_MODE
        )
        temp_engine = create_async_engine(
            norm_url,
            echo=False,
            future=True,
            poolclass=NullPool,
            connect_args=conn_args,
        )
        try:
            async with temp_engine.begin() as conn:
                await ensure_complete_schema_on_connection(conn)
        finally:
            await temp_engine.dispose()
    else:
        async with engine.begin() as conn:
            await ensure_complete_schema_on_connection(conn)


def _find_pg_binary(binary_name: str) -> str:
    """Locate `pg_dump` or `pg_restore` in PATH or standard Windows PostgreSQL installations."""
    found = shutil.which(binary_name)
    if found:
        return found

    if os.name == "nt":
        pg_root = pathlib.Path(r"C:\Program Files\PostgreSQL")
        if pg_root.exists():
            candidates = sorted(
                pg_root.glob(f"*/bin/{binary_name}.exe"),
                key=lambda p: p.parent.parent.name,
                reverse=True,
            )
            if candidates:
                return str(candidates[0])

    raise FileNotFoundError(
        f"找不到 `{binary_name}` 執行檔，請確認已安裝 PostgreSQL client tools 並加入 PATH。"
    )


def _build_pg_cli_conn_params(raw_url: str) -> Tuple[List[str], Dict[str, str]]:
    """
    Build password-redacted CLI flags (`-h`, `-p`, `-U`, `-d`) + subprocess `env` (`PGPASSWORD`,
    `PGSSLMODE`) so database passwords never appear on the OS command-line argument list.
    """
    norm_url, conn_args = normalize_asyncpg_database_url(raw_url, settings.DB_SSL_MODE)
    parsed = urllib.parse.urlparse(
        norm_url.replace("postgresql+asyncpg://", "postgresql://", 1)
    )
    host = parsed.hostname or "localhost"
    port = str(parsed.port or 5432)
    user = urllib.parse.unquote(parsed.username or "postgres")
    password = urllib.parse.unquote(parsed.password or "")
    dbname = (parsed.path or "/music_recom").lstrip("/") or "music_recom"

    cli_flags = ["-h", host, "-p", port, "-U", user, "-d", dbname]
    proc_env = os.environ.copy()
    if password:
        proc_env["PGPASSWORD"] = password
    if conn_args.get("ssl") == "require":
        proc_env["PGSSLMODE"] = "require"
    elif conn_args.get("ssl") is False:
        proc_env["PGSSLMODE"] = "disable"
    return cli_flags, proc_env


def dump_catalog_tables(
    output_path: str,
    source_database_url: Optional[str] = None,
) -> pathlib.Path:
    """
    Export ONLY the pure music catalog tables (`artists`, `albums`, `tracks`) in compressed
    custom format (`-Fc --data-only --no-owner --no-privileges`), excluding local test accounts.
    """
    pg_dump_bin = _find_pg_binary("pg_dump")
    src_url = source_database_url or settings.RAW_DATABASE_URL or settings.DATABASE_URL
    conn_flags, proc_env = _build_pg_cli_conn_params(src_url)

    out_file = pathlib.Path(output_path).resolve()
    out_file.parent.mkdir(parents=True, exist_ok=True)

    cmd = [
        pg_dump_bin,
        *conn_flags,
        "-Fc",
        "--data-only",
        "--no-owner",
        "--no-privileges",
        "-t",
        "public.artists",
        "-t",
        "public.albums",
        "-t",
        "public.tracks",
        "-f",
        str(out_file),
    ]
    subprocess.run(cmd, env=proc_env, check=True)
    return out_file


async def restore_catalog_to_target(
    dump_path: str,
    target_database_url: Optional[str] = None,
) -> None:
    """
    1. Automatically creates all 6 tables, constraints, and indexes on the target (cloud) DB
       using `bootstrap_database_schema` (zero `scripts/` needed).
    2. Restores `artists` -> `albums` -> `tracks` in strict FK parent-first order via `pg_restore`
       so cloud-managed PostgreSQL instances work without requiring superuser `--disable-triggers`.
    """
    dump_file = pathlib.Path(dump_path).resolve()
    if not dump_file.exists():
        raise FileNotFoundError(f"找不到匯入備份檔：{dump_file}")

    pg_restore_bin = _find_pg_binary("pg_restore")
    dst_url = target_database_url or settings.RAW_DATABASE_URL or settings.DATABASE_URL

    # Step 1: Ensure complete schema (all 6 tables + indexes) exists on target DB
    await bootstrap_database_schema(target_database_url=dst_url)

    # Step 2: Restore pure catalog data in parent-first FK order
    conn_flags, proc_env = _build_pg_cli_conn_params(dst_url)
    for table_name in CATALOG_TABLES_ORDERED:
        cmd = [
            pg_restore_bin,
            *conn_flags,
            "--data-only",
            "--no-owner",
            "--no-privileges",
            "-t",
            table_name,
            str(dump_file),
        ]
        subprocess.run(cmd, env=proc_env, check=True)


async def _cli_main() -> None:
    parser = argparse.ArgumentParser(
        description="CrowdSonic Zero-Script Schema Bootstrap & Cloud pg_dump/pg_restore Utility"
    )
    parser.add_argument(
        "--init-schema",
        action="store_true",
        help="Initialize all 6 PostgreSQL tables, constraints, and indexes without scripts/",
    )
    parser.add_argument(
        "--dump-catalog",
        type=str,
        default="",
        help="Export pure catalog tables (artists, albums, tracks) to a compressed .dump file",
    )
    parser.add_argument(
        "--restore-catalog",
        type=str,
        default="",
        help="Initialize schema on target DB and restore catalog from .dump file",
    )
    parser.add_argument(
        "--target-url",
        type=str,
        default="",
        help="Optional target Cloud PostgreSQL URL (defaults to DATABASE_URL in .env)",
    )
    args = parser.parse_args()

    target_url = args.target_url.strip() or None

    if args.init_schema:
        await bootstrap_database_schema(target_database_url=target_url)
        print("[OK] Complete PostgreSQL schema (6 tables + constraints + indexes) initialized.")

    if args.dump_catalog:
        out_path = dump_catalog_tables(output_path=args.dump_catalog)
        size_mb = out_path.stat().st_size / (1024 * 1024)
        print(f"[OK] Exported catalog (artists, albums, tracks) to {out_path} ({size_mb:.2f} MB).")

    if args.restore_catalog:
        await restore_catalog_to_target(
            dump_path=args.restore_catalog,
            target_database_url=target_url,
        )
        print(f"[OK] Schema initialized & catalog restored from {args.restore_catalog}.")

    if not (args.init_schema or args.dump_catalog or args.restore_catalog):
        parser.print_help()


if __name__ == "__main__":
    asyncio.run(_cli_main())
