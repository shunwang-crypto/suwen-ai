"""Compatibility facade for explicit offline historical maintenance."""
if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.legacy.migrate_legacy_harness import legacy_snapshot as legacy_snapshot
from scripts.legacy.migrate_legacy_harness import main as main
from scripts.legacy.migrate_legacy_harness import migrate as migrate

if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
