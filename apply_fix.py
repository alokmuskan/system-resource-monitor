#!/usr/bin/env python3
import re

# Read the current db.py
with open('resmon/storage/db.py', 'r', encoding='utf-8') as f:
    content = f.read()

# Read the full implementation from db_fixed.py
with open('resmon/storage/db_fixed.py', 'rb') as f:
    fixed_data = f.read()

# Convert to Unix line endings
fixed_unix = fixed_data.replace(b'\r\n', b'\n').replace(b'\r', b'')
fixed_text = fixed_unix.decode('utf-8')

# Now replace each stub function with the full implementation
# We'll do this by replacing function signatures

# 1. Replace init_schema stub
old_init = "def init_schema(con): pass"
# Find the full init_schema in fixed_text and extract it
# The fixed file has the full implementation

# Let me just copy the full init_schema from fixed_text
# I'll search for the function definition
import_sub = re.search(r'def init_schema\(con: sqlite3\.Connection\) -> None:.*?con\.commit\(\)', fixed_text, re.DOTALL)
if import_sub:
    new_init = import_sub.group(0)
    content = content.replace(old_init, new_init)
    print(f"Replaced init_schema, new length: {len(content)}")

# Write intermediate
with open('resmon/storage/db.py', 'w', encoding='utf-8', newline='') as f:
    f.write(content)

print("Step 1 done")