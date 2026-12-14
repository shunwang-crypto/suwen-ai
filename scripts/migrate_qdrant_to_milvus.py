"""Compatibility facade for explicit offline historical maintenance."""
if __name__ == "__main__" and not __package__:
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.legacy.migrate_qdrant_to_milvus import _to_point as _to_point
from scripts.legacy.migrate_qdrant_to_milvus import _verify_batch as _verify_batch
from scripts.legacy.migrate_qdrant_to_milvus import copy_index as copy_index
from scripts.legacy.migrate_qdrant_to_milvus import main as main

if __name__ == "__main__":
    main()
