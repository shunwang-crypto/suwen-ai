"""Retired Qdrant re-embedding command; use explicit offline compatibility tools."""
if __name__ == "__main__":
    raise SystemExit("Use scripts/legacy/reembed_ollama.py with the legacy-vector extra and frozen writers; Milvus native migration reuses dense vectors")
