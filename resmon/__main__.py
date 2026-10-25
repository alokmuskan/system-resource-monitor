"""Entry point for ``python -m resmon`` (FR-19)."""

import sys

from resmon.cli import main

if __name__ == "__main__":
    sys.exit(main())
