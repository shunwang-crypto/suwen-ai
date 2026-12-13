"""Paired component measurements with controlled tasks, not production capacity."""

import argparse
import asyncio
import importlib.util
import json
import math
import os
import platform
import subprocess
import sys
import tempfile
import time
import tracemalloc
from pathlib import Path

from eduagents_api.chat_buffer import ChatEventBuffer
from eduagents_api.harness_runtime import HarnessRuntime
from eduagents_core.config import Settings
from eduagents_core.gateway.base import ChatMessage, ChatRequest, ChatResult, GatewayError
from eduagents_core.runtime_resources import ResourceMetrics

BASE = "8ebacebec519b12177ddbe07b312af2c9f6e1021"


def percentiles(values):
    ordered = sorted(values)
    return {f"p{p}_ms": ordered[max(0, math.ceil(len(ordered) * p / 100) - 1)] if ordered else None
            for p in (50, 95, 99)}


class ControlledModel:
    def __init__(self, release):
        self.release = release
        self.active = self.peak = self.calls = 0

    async def chat(self, request):
        self.calls += 1
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await self.release.wait()
            await asyncio.sleep(0.005)
            return ChatResult("controlled", "simulation", "standard", 1, 1, 0, 0, "stub")
        finally:
            self.active -= 1


async def load_case(runtime_class, *, burst):
    settings = Settings(_env_file=None, harness_max_concurrency=4, harness_max_waiting_tasks=4,
                        harness_queue_timeout_seconds=5)
    release = asyncio.Event()
    if not burst:
        release.set()
    model = ControlledModel(release)
    runtime = runtime_class(settings, None)
    if hasattr(runtime._slots, "metrics"):
        runtime._slots.metrics = ResourceMetrics()

    class ControlledTask:
        async def run(self, *_args, **_kwargs):
            return await model.chat(ChatRequest((ChatMessage("user", "controlled"),)))

    async def task_for(*_args):
        return ControlledTask()

    runtime.task_for = task_for
    latencies, rejected = [], 0

    async def invoke(index):
        nonlocal rejected
        started = time.perf_counter()
        try:
            await runtime.run_task("plan", f"plan:controlled:{index}")
            latencies.append((time.perf_counter() - started) * 1000)
        except GatewayError:
            rejected += 1

    started = time.perf_counter()
    if burst:
        tasks = [asyncio.create_task(invoke(i)) for i in range(32)]
        await asyncio.sleep(0.03)
        waiting_peak = len(runtime._active) - model.active
        release.set()
        await asyncio.gather(*tasks)
        samples = 32
    else:
        waiting_peak = 0
        for batch in range(6):
            await asyncio.gather(*(invoke(batch * 4 + i) for i in range(4)))
        samples = 24
    return {"request_samples": samples, "model_calls": model.calls, "accepted": len(latencies),
            "rejected": rejected, "peak_model_active": model.peak, "peak_waiting": waiting_peak,
            "successful_request_latencies": percentiles(latencies),
            "wall_ms": (time.perf_counter() - started) * 1000,
            "latency_scope": "API admission plus controlled replacement domain task; no PG or native SDK"}


def queue_case(after):
    tracemalloc.start()
    started = time.perf_counter()
    queue = ChatEventBuffer(128, 65536) if after else asyncio.Queue()
    for i in range(6000):
        event = {"event": "token", "data": json.dumps({"text": str(i) + "x" * 256})}
        queue.publish(event) if after else queue.put_nowait(event)
    current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    return {"input_events": 6000, "subscriber_reads": 0, "retained_events": len(queue.events) if after else queue.qsize(),
            "retained_chars": queue.chars if after else None, "python_current_bytes": current,
            "python_peak_bytes": peak, "wall_ms": (time.perf_counter() - started) * 1000,
            "subscriber_detached": queue.detached if after else False,
            "scope": "unconsumed event-buffer microbenchmark; overflow ends subscription, not producer"}


async def capture():
    original = subprocess.check_output(["git", "show", BASE + ":apps/api/src/eduagents_api/harness_runtime.py"], text=True)
    original_chat = subprocess.check_output(["git", "show", BASE + ":apps/api/src/eduagents_api/routers/chat.py"], text=True)
    assert "event_queue: asyncio.Queue[dict | None] = asyncio.Queue()" in original_chat
    with tempfile.TemporaryDirectory(prefix="suwen-resource-baseline-") as directory:
        path = Path(directory) / "runtime.py"
        path.write_text(original)
        spec = importlib.util.spec_from_file_location("eduagents_api._paired_resource_runtime", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        result = {"baseline_commit": BASE, "controlled_model": True, "live_model_calls": 0,
                  "hardware": {"platform": platform.platform(), "machine": platform.machine(), "logical_cpus": os.cpu_count()},
                  "warmup": "none; controlled 5ms tasks", "configured_active": 4, "configured_waiting": 4,
                  "before": {}, "after": {}}
        for name, cls in (("before", module.HarnessRuntime), ("after", HarnessRuntime)):
            result[name]["stable"] = await load_case(cls, burst=False)
            result[name]["burst"] = await load_case(cls, burst=True)
            result[name]["unconsumed_buffer"] = queue_case(name == "after")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = asyncio.run(capture())
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps({key: value["burst"] for key, value in result.items() if key in {"before", "after"}}, ensure_ascii=False))


if __name__ == "__main__":
    main()
