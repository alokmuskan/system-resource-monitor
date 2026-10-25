#!/usr/bin/env python3
import sys
sys.path.insert(0, '/d/User/Desktop/system-resource-monitor')

from resmon.storage.db import init_schema
import sqlite3

con = sqlite3.connect(':memory:')
init_schema(con)
cur = con.cursor()
cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
tables = [r[0] for r in cur.fetchall()]
print("Tables:", tables)
print("Has samples:", 'samples' in tables)
print("Has runs:", 'runs' in tables)
print("Has episodes:", 'episodes' in tables)