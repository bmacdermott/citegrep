"""citegrep: read-only, commit-cited, token-budgeted code search over SQLite FTS5."""

__version__ = "0.2.5rc2"

# 6 (0.2.4): lines are counted on \n only, as Git does, and keep their \r and
# a leading BOM. A schema-5 index has the old line model and is refused, so
# an upgraded server never serves its citations.
SCHEMA_VERSION = 6
