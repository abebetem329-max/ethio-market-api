import os
import psycopg
from psycopg.rows import dict_row

DATABASE_URL = os.getenv("DATABASE_URL")

def get_conn():
    if not DATABASE_URL or not DATABASE_URL.startswith(("postgres://", "postgresql://")):
        raise RuntimeError("DATABASE_URL must be a valid postgres:// or postgresql:// connection string")
    return psycopg.connect(DATABASE_URL, row_factory=dict_row)
