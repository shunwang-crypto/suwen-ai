"""Compatibility facade for explicit offline historical maintenance."""
if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.legacy.purge_runtime_data import PRESERVED_TABLES as PRESERVED_TABLES
from scripts.legacy.purge_runtime_data import RUNTIME_TABLES as RUNTIME_TABLES
from scripts.legacy.purge_runtime_data import _display_target as _display_target
from scripts.legacy.purge_runtime_data import _local_objects as _local_objects

if __name__ == "__main__":
    raise SystemExit("Bulk purge is offline-only; use scripts/legacy/purge_runtime_data.py only after separate authorization")
