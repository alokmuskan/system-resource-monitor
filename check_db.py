#!/usr/bin/env python3
import ast
import sys

try:
    with open("resmon/storage/db.py") as f:
        ast.parse(f.read())
    print("Syntax OK")
except SyntaxError as e:
    print(f"Syntax error: {e}")
    print(f"Line: {e.lineno}")
    sys.exit(1)