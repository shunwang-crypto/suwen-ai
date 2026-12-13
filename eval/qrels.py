"""Independent graded judgments; labels never enter generation prompts."""

import json
import math
from pathlib import Path


def load_qrels(path: Path):
    judgments, metadata = {}, {}
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        record = json.loads(line)
        qid, labels = record["qid"], record["relevance"]
        if not isinstance(qid, str) or not qid or qid in judgments or not isinstance(labels, dict):
            raise ValueError("qrels require unique query IDs and a document-to-grade mapping")
        if any(
            not isinstance(cid, str)
            or not cid
            or isinstance(grade, bool)
            or not isinstance(grade, (int, float))
            or not math.isfinite(grade)
            or not 0 <= grade <= 10
            for cid, grade in labels.items()
        ):
            raise ValueError("Invalid qrels document ID or relevance grade")
        judgments[qid] = labels
        metadata[qid] = {k: v for k, v in record.items() if k != "relevance"}
    return judgments, metadata
