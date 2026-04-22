import os
import subprocess
import asyncio
from typing import Optional, Tuple
from app.core.config import settings

async def generate_sql_backup() -> Tuple[Optional[str], Optional[str]]:
    """
    Generate a SQL backup of the database.
    Returns (sql_content, error_message).
    """
    db_url = settings.DATABASE_URL
    
    if "postgresql" in db_url:
        return await _backup_postgresql(db_url)
    elif "sqlite" in db_url:
        return await _backup_sqlite(db_url)
    else:
        return None, f"Unsupported database type in URL: {db_url}"

async def _backup_postgresql(db_url: str) -> Tuple[Optional[str], Optional[str]]:
    """Backup a PostgreSQL database using pg_dump."""
    try:
        # Convert asyncpg URL to standard postgresql URL if needed
        # pg_dump usually understands postgresql://...
        std_url = db_url.replace("postgresql+asyncpg://", "postgresql://")
        
        # We can pass the URL directly to pg_dump using the --dbname flag or as a positional argument
        # Alternatively, we can set PGPASSWORD if needed, but it's cleaner in the URL
        
        # Using subprocess.run to capture output
        # --no-owner and --no-privileges to make it more portable
        command = ["pg_dump", "--dbname=" + std_url, "--no-owner", "--no-privileges", "--inserts"]
        
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE
        )
        stdout, stderr = await process.communicate()
        
        if process.returncode != 0:
            return None, f"pg_dump failed (exit {process.returncode}): {stderr.decode()}"
        
        return stdout.decode(), None
    except Exception as e:
        return None, f"PostgreSQL backup error: {str(e)}"

async def _backup_sqlite(db_url: str) -> Tuple[Optional[str], Optional[str]]:
    """Backup a SQLite database using sqlite3 .dump."""
    try:
        # sqlite:///path/to/db
        db_path = db_url.replace("sqlite+aiosqlite:///", "").replace("sqlite:///", "")
        
        # Handle relative paths if necessary
        if not os.path.isabs(db_path):
            # Try to find it relative to the backend root
            backend_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            abs_path = os.path.join(backend_root, db_path)
            if os.path.exists(abs_path):
                db_path = abs_path

        if not os.path.exists(db_path):
            return None, f"SQLite database file not found at: {db_path}"

        command = ["sqlite3", db_path, ".dump"]
        
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE
        )
        stdout, stderr = await process.communicate()
        
        if process.returncode != 0:
            return None, f"sqlite3 .dump failed: {stderr.decode()}"
        
        return stdout.decode(), None
    except Exception as e:
        return None, f"SQLite backup error: {str(e)}"
