"""Normal imports fail the test if they touch retired frameworks/backends."""

import os
import subprocess
import sys


def test_formal_api_worker_and_operational_scripts_do_not_import_retired_packages():
    program = '''
import importlib.abc, sys
class RetiredBlocker(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'langgraph', 'qdrant_client'}:
            raise RuntimeError('Retired dependency imported: ' + fullname)
sys.meta_path.insert(0, RetiredBlocker())
from eduagents_core.config import Settings
from eduagents_api.main import create_app
from eduagents_worker.main import WorkerSettings
from eduagents_core.cache.answer_cache import AnswerCache
from eduagents_core.vectorstore import create_vector_store
from scripts import repair_missing_vectors, check_vector_drift, diagnose_pending_cleanup
from eval import compare_bm25_retrieval, run_retrieval_eval
from eduagents_api.legacy_cleanup import cleanup_legacy_checkpoints
settings = Settings(_env_file=None, vector_store_backend='milvus', embedding_mode='stub', gateway_mode='stub')
assert create_vector_store(settings).__class__.__name__ == 'MilvusStore'
assert create_app()
assert WorkerSettings.functions
'''
    result = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, env={**os.environ, "APP_ENV": "test"})
    assert result.returncode == 0, result.stderr
