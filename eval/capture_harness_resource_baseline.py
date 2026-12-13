"""Compare real native SDK runs at the fixed prior commit and current code.

Models are controlled fixtures: this measures runtime/persistence overhead and
tool-boundary correctness, not provider latency or educational answer quality.
"""

import argparse
import asyncio
import base64
import importlib.util
import json
import platform
import statistics
import subprocess
import tempfile
import time
from pathlib import Path

from eduagents_core.gateway.base import ChatRequest, ChatResult, GatewayError
from eduagents_core.harness import gateway as current

BASE = "8ebacebec519b12177ddbe07b312af2c9f6e1021"
ASSETS = "packages/core/src/eduagents_core/harness/"
SCHEMA = {"name": "read_step", "description": "Read an authorized learning step.",
          "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}


class Model:
    def __init__(self, *, fail=False):
        self.requests, self.fail = [], fail

    async def chat(self, request):
        self.requests.append(request)
        if self.fail:
            raise GatewayError("PROVIDER_OFFLINE", "controlled outage")
        calls = ({"id": "read-call", "type": "function", "function": {
            "name": "read_step", "arguments": "{}"}},) if len(self.requests) == 1 else ()
        return ChatResult("" if calls else "finished", "controlled", request.tier.value,
                          1, 1, 0, 0, "stub", tool_calls=calls)


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int((len(ordered) - 1) * fraction + 0.5))]


async def sample(module, *, restrict=False, fail=False):
    executions, schemas, checkpoints = [], [], []
    model = Model(fail=fail)

    class Probe(module.HarnessGateway):
        async def _start(self):
            started = time.monotonic()
            await super()._start()
            self.startup_ms = (time.monotonic() - started) * 1000

        async def _model(self, request):
            body = await request.json()
            schemas.append(body["tools"])
            if restrict:
                body["tools"] = []
                request._read_bytes = json.dumps(body).encode()
            return await super()._model(request)

    async def read(_args):
        executions.append("read_step")
        return {"step": "difference quotient"}

    async def checkpoint(archive):
        checkpoints.append(sum(len(base64.b64decode(value)) for value in archive.values()))

    original_limit = module._MAX_ARCHIVE_BYTES
    if fail:
        module._MAX_ARCHIVE_BYTES = 1
    runtime = Probe(model)
    if fail and hasattr(runtime, "archive_max_bytes"):
        runtime.archive_max_bytes = 1
    error = None
    started = time.monotonic()
    try:
        async with runtime:
            await runtime.run_task(ChatRequest(messages=(), feature="agent_qa", max_tokens=512),
                session_id="b" * 32, archive={}, prompt="Read the learning step.", schemas=[SCHEMA],
                handlers={"read_step": read}, checkpoint=None if fail else checkpoint, policy=lambda: "Use authorized tools.")
    except GatewayError as exc:
        error = exc.code
    finally:
        module._MAX_ARCHIVE_BYTES = original_limit
    archive = runtime.native_archive
    return {"startup_ms": runtime.startup_ms, "elapsed_ms": (time.monotonic() - started) * 1000,
            "archive_bytes": sum(len(base64.b64decode(value)) for value in archive.values()),
            "archive_files": len(archive), "checkpoint_count": len(checkpoints),
            "checkpoint_bytes": sum(checkpoints), "model_calls": len(model.requests),
            "executions": executions, "error": error,
            "sdk_schema_keys": sorted(schemas[0][0]) if schemas and schemas[0] else []}


def baseline(directory):
    for name in ("gateway.py", "bridge.mjs", "education.patch.yml"):
        content = subprocess.check_output(["git", "show", f"{BASE}:{ASSETS}{name}"])
        (directory / name).write_bytes(content)
    spec = importlib.util.spec_from_file_location("eduagents_core.harness._baseline_gateway", directory / "gateway.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def capture(iterations):
    with tempfile.TemporaryDirectory(prefix="suwen-harness-baseline-") as temporary:
        before = baseline(Path(temporary))
        phases = {}
        for label, module in (("before", before), ("after", current)):
            await sample(module)  # One discarded runtime warmup per implementation.
            rows = [await sample(module) for _ in range(iterations)]
            phases[label] = {"samples": rows,
                "startup_p50_ms": statistics.median(row["startup_ms"] for row in rows),
                "startup_p95_ms": percentile([row["startup_ms"] for row in rows], 0.95),
                "elapsed_p50_ms": statistics.median(row["elapsed_ms"] for row in rows),
                "elapsed_p95_ms": percentile([row["elapsed_ms"] for row in rows], 0.95),
                "restricted_tools": await sample(module, restrict=True),
                "provider_and_archive_failure": await sample(module, fail=True)}
    return {"baseline_commit": BASE, "sdk": "0.2.2rc2", "actual_native_sdk": True,
            "controlled_model": True, "live_model_called": False, "concurrency": 1,
            "samples_per_implementation": iterations, "warmups_per_implementation": 1,
            "hardware": {"platform": platform.platform(), "processor": platform.processor()},
            "results": phases,
            "limits": {"context_window_tokens": current.DEFAULT_HARNESS_CONTEXT_WINDOW_TOKENS,
                       "archive_bytes_default": current._MAX_ARCHIVE_BYTES},
            "limitations": "Small single-process fixture; model calls and fees are synthetic. No throughput or production-latency claim."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--samples", type=int, default=5)
    args = parser.parse_args()
    if args.samples < 1:
        parser.error("--samples must be positive")
    report = asyncio.run(capture(args.samples))
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({phase: {key: value for key, value in result.items() if key != "samples"}
                      for phase, result in report["results"].items()}, ensure_ascii=False))


if __name__ == "__main__":
    main()
