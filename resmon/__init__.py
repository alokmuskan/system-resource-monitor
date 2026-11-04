"""Real-Time System Resource Monitoring and Performance Visualization.

Packages: ``collector`` (psutil -> readings, cadence, process table), ``anomaly`` (threshold and
z-score episodes), ``storage`` (SQLite schema and every query), ``api`` (read-only HTTP API and the
dashboard). Entry point: ``python -m resmon`` (``cli.py``). See ``README.md`` and ``docs/``.
"""

__version__ = "1.0.0"
