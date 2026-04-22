import sqlite3
import os
import sys
from datetime import datetime
from dotenv import load_dotenv

# Load .env for DATABASE_URL (RDS) and configuration
load_dotenv()

SQLITE_DB = "polymarket.db"
POSTGRES_URL = os.getenv("DATABASE_URL")

# Check if we have the necessary Postgres driver
try:
    import psycopg2
    from psycopg2 import extras
except ImportError:
    print("❌ ERROR: 'psycopg2' not found. Please install it first using:")
    print("pip install psycopg2-binary")
    sys.exit(1)

def migrate():
    if not os.path.exists(SQLITE_DB):
        print(f"❌ ERROR: SQLite database '{SQLITE_DB}' not found. Please make sure the AI has generated mock data in it first.")
        return

    print(f"📊 Starting RDS Migration: SQLite ({SQLITE_DB}) → RDS Postgres...")

    # Connect to SQLite
    sqlite_conn = sqlite3.connect(SQLITE_DB)
    sqlite_conn.row_factory = sqlite3.Row
    sqlite_cursor = sqlite_conn.cursor()

    # Connect to RDS Postgres
    # psycopg2 does not support +asyncpg scheme, so we need to clean it
    pg_url = POSTGRES_URL.replace("postgresql+asyncpg", "postgresql")
    print(f"🔗 Connecting to RDS: {pg_url[:30]}...")
    try:
        pg_conn = psycopg2.connect(pg_url)
        pg_cursor = pg_conn.cursor()
    except Exception as e:
        print(f"❌ CONNECTION ERROR: Failed to connect to RDS. Details: {e}")
        return

    # 1. Create Tables in Postgres (Simplified Schema matching current project status)
    print("🛠 Creating tables in RDS with increased precision...")
    
    # Drop existing tables to apply new decimal precision
    pg_cursor.execute("""
        DROP TABLE IF EXISTS daily_volume_leaderboard CASCADE;
        DROP TABLE IF EXISTS weekly_volume_leaderboard CASCADE;
        DROP TABLE IF EXISTS monthly_volume_leaderboard CASCADE;
        DROP TABLE IF EXISTS leaderboard_entries CASCADE;
        DROP TABLE IF EXISTS trader_leaderboard CASCADE;
        DROP TABLE IF EXISTS leaderboard_metadata CASCADE;
    """)

    # Volume table schema helper
    def get_volume_table_sql(name):
        return f"""
        CREATE TABLE IF NOT EXISTS {name} (
            id SERIAL PRIMARY KEY,
            wallet_address VARCHAR(42) NOT NULL,
            rank INTEGER,
            name VARCHAR(255),
            pseudonym VARCHAR(255),
            profile_image TEXT,
            pnl DECIMAL(28, 8),
            volume DECIMAL(28, 8),
            roi DECIMAL(18, 4),
            win_rate DECIMAL(18, 4),
            total_trades INTEGER,
            total_trades_with_pnl INTEGER,
            winning_trades INTEGER,
            total_stakes DECIMAL(28, 8),
            score_win_rate DECIMAL(10, 6),
            score_roi DECIMAL(10, 6),
            score_pnl DECIMAL(10, 6),
            score_risk DECIMAL(10, 6),
            final_score DECIMAL(10, 4),
            w_shrunk DECIMAL(20, 10),
            roi_shrunk DECIMAL(20, 10),
            pnl_shrunk DECIMAL(20, 10),
            verified_badge BOOLEAN,
            raw_data TEXT,
            fetched_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
            updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL
        );
        """

    pg_cursor.execute(f"""
        CREATE TABLE IF NOT EXISTS trader_leaderboard (
            id SERIAL PRIMARY KEY,
            wallet_address VARCHAR(42) UNIQUE NOT NULL,
            rank INTEGER,
            name VARCHAR(255),
            pseudonym VARCHAR(255),
            profile_image TEXT,
            pnl DECIMAL(28, 8),
            volume DECIMAL(28, 8),
            roi DECIMAL(18, 4),
            win_rate DECIMAL(18, 4),
            trades_count INTEGER,
            verified_badge BOOLEAN,
            raw_data TEXT,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
            updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL
        );
        
        CREATE TABLE IF NOT EXISTS leaderboard_entries (
            id SERIAL PRIMARY KEY,
            wallet_address VARCHAR(42) NOT NULL,
            name VARCHAR(255),
            pseudonym VARCHAR(255),
            profile_image TEXT,
            total_pnl DECIMAL(28, 8) NOT NULL,
            roi DECIMAL(18, 4) NOT NULL,
            win_rate DECIMAL(18, 4) NOT NULL,
            total_trades INTEGER NOT NULL,
            total_trades_with_pnl INTEGER NOT NULL,
            winning_trades INTEGER NOT NULL,
            w_shrunk DECIMAL(20, 10) NOT NULL,
            roi_shrunk DECIMAL(20, 10) NOT NULL,
            pnl_shrunk DECIMAL(20, 10) NOT NULL,
            score_win_rate DECIMAL(10, 6) NOT NULL,
            score_roi DECIMAL(10, 6) NOT NULL,
            score_pnl DECIMAL(10, 6) NOT NULL,
            score_risk DECIMAL(10, 6) NOT NULL,
            final_score DECIMAL(10, 4) NOT NULL,
            total_stakes DECIMAL(28, 8) NOT NULL,
            winning_stakes DECIMAL(28, 8) NOT NULL,
            sum_sq_stakes DECIMAL(28, 8) NOT NULL,
            max_stake DECIMAL(28, 8) NOT NULL,
            worst_loss DECIMAL(28, 8) NOT NULL,
            population_size INTEGER NOT NULL,
            calculated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
            updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL
        );
        
        CREATE TABLE IF NOT EXISTS leaderboard_metadata (
            id SERIAL PRIMARY KEY,
            w_shrunk_1_percent DECIMAL(20, 10) NOT NULL,
            w_shrunk_99_percent DECIMAL(20, 10) NOT NULL,
            roi_shrunk_1_percent DECIMAL(20, 10) NOT NULL,
            roi_shrunk_99_percent DECIMAL(20, 10) NOT NULL,
            pnl_shrunk_1_percent DECIMAL(20, 10) NOT NULL,
            pnl_shrunk_99_percent DECIMAL(20, 10) NOT NULL,
            roi_median DECIMAL(20, 10) NOT NULL,
            pnl_median DECIMAL(20, 10) NOT NULL,
            population_size INTEGER NOT NULL,
            total_traders INTEGER NOT NULL,
            calculated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
            created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
            updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL
        );
        
        {get_volume_table_sql('daily_volume_leaderboard')}
        {get_volume_table_sql('weekly_volume_leaderboard')}
        {get_volume_table_sql('monthly_volume_leaderboard')}
    """)

    def sync_table(table_name, clear_method="TRUNCATE", cascade=False):
        print(f"📤 Migrating {table_name}...")
        sqlite_cursor.execute(f"SELECT * FROM {table_name}")
        rows = sqlite_cursor.fetchall()
        
        if clear_method == "TRUNCATE":
            cmd = f"TRUNCATE TABLE {table_name} {'CASCADE' if cascade else ''}"
            pg_cursor.execute(cmd)
        else:
            pg_cursor.execute(f"DELETE FROM {table_name}")

        columns = [desc[0] for desc in sqlite_cursor.description]
        if 'id' in columns: columns.remove('id')
        
        query = f"INSERT INTO {table_name} ({','.join(columns)}) VALUES %s"
        
        values = []
        for row in rows:
            row_values = []
            for col in columns:
                val = row[col]
                # Convert SQLite integer booleans (0/1) to Python True/False for Postgres
                if col == 'verified_badge' and val is not None:
                    val = bool(val)
                row_values.append(val)
            values.append(row_values)
            
        extras.execute_values(pg_cursor, query, values)

    # Sync All Tables
    sync_table("trader_leaderboard", cascade=True)
    sync_table("leaderboard_entries")
    sync_table("leaderboard_metadata")
    sync_table("daily_volume_leaderboard")
    sync_table("weekly_volume_leaderboard")
    sync_table("monthly_volume_leaderboard")

    pg_conn.commit()
    print(f"✅ SUCCESS! All leaderboard variants migrated to RDS Postgres.")
    print(f"Daily, Weekly, Monthly, and All Time filters are now fully populated.")

    pg_conn.close()
    sqlite_conn.close()

if __name__ == "__main__":
    migrate()
