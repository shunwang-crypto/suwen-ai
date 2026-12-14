"""Real PG/Redis lifecycle and deterministic worker interleaving."""
import asyncio
import uuid
import zipfile
from dataclasses import replace

import pytest
from eduagents_api.db import tenant_session
from eduagents_api.deps import AuthContext
from eduagents_api.models import ErrorImport, TutorTurnReceipt
from eduagents_api.tutor_jobs import TutorJobInput
from eduagents_api.tutor_receipts import accept_turn, read_turn
from eduagents_api.tutor_service import TutorTurnError
from eduagents_core.config import get_settings
from eduagents_core.storage import LocalStorage
from eduagents_worker import tutor_turns
from eduagents_worker.export import export_user_data
from sqlalchemy import select

from .conftest import requires_services
from .test_tutor_async import _login

pytestmark = requires_services


async def test_durable_tutor_receipt_serializes_duplicates_and_survives_redis_loss(client, monkeypatch):
    headers = await _login(client)
    owner = uuid.UUID((await client.get('/api/auth/me', headers=headers)).json()['id'])
    other = await _login(client)
    thread, turn = uuid.uuid4(), uuid.uuid4()
    payload = {'thread_local_id': str(thread), 'message': 'data', 'problem': 'controlled'}
    path = f'/api/tutor/turns/{turn}'
    assert (await client.post(path, headers=headers, json=payload)).status_code == 202
    entered, release = asyncio.Event(), asyncio.Event()
    calls = 0
    async def start(settings):
        return object()
    async def run(*args):
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        return {'reply': 'controlled', 'thread_local_id': str(thread)}
    monkeypatch.setattr(tutor_turns, '_start_tutor_runtime', start)
    monkeypatch.setattr(tutor_turns, 'run_tutor_turn', run)
    ctx = AuthContext(owner, owner, 'student', '')
    async with tenant_session(owner) as session:
        receipt = await session.get(TutorTurnReceipt, (owner, turn))
        assert receipt.status == 'pending'
    # Use the same validated serialized body that the actual endpoint enqueued.
    from eduagents_api.tutor_service import TutorTurn
    job = TutorJobInput(TutorTurn.model_validate(payload).model_dump(mode='json'), {'user_id':str(owner),'tenant_id':str(owner),'role':'admin'})
    worker = {'redis':client._transport.app.state.redis,'settings':get_settings()}
    first = asyncio.create_task(tutor_turns.run_tutor_turn_job(worker, job, turn.hex))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert await tutor_turns.run_tutor_turn_job(worker, job, turn.hex) == {'status':'pending'}
    finally:
        release.set()
    assert (await first)['status'] == 'completed' and calls == 1
    await worker['redis'].delete(f'arq:result:tutor-turn:{owner}:{turn}', f'arq:job:tutor-turn:{owner}:{turn}')
    result = await client.get(path, headers=headers)
    assert result.status_code == 200 and result.json()['result']['reply'] == 'controlled'
    assert (await client.post(path, headers=headers, json=payload)).status_code == 202
    assert (await client.post(path, headers=headers, json={**payload,'message':'changed'})).status_code == 409
    assert (await client.get(path, headers=other)).status_code == 404
    assert (await tutor_turns.run_tutor_turn_job(worker, job, turn.hex))['status'] == 'completed' and calls == 1
    assert (await read_turn(ctx, turn))['status'] == 'completed'


async def test_tutor_receipt_rejects_cross_tenant_and_stale_completion(client):
    headers = await _login(client)
    owner = uuid.UUID((await client.get('/api/auth/me', headers=headers)).json()['id'])
    turn = uuid.uuid4()
    ctx = AuthContext(owner, owner, 'student', '')
    payload = {'thread_local_id':str(uuid.uuid4()),'message':'controlled'}
    await accept_turn(ctx, turn, payload)
    with pytest.raises(TutorTurnError):
        await accept_turn(replace(ctx, tenant_id=uuid.uuid4()), turn, payload)
    from eduagents_api.tutor_receipts import finish_turn
    with pytest.raises(TutorTurnError):
        await finish_turn(ctx, turn, uuid.uuid4(), {'status':'completed'})


async def test_export_streams_sources_and_rejects_total_budget(client, monkeypatch):
    headers = await _login(client)
    owner = uuid.UUID((await client.get('/api/auth/me', headers=headers)).json()['id'])
    settings = get_settings()
    storage = LocalStorage(settings.local_storage_dir)
    identity = uuid.uuid4()
    key = f'{owner}/error-imports/{identity}/source.txt'
    data = b'x' * (3 * 1024 * 1024)
    await storage.save(key, data)
    async with tenant_session(owner) as session:
        session.add(ErrorImport(id=identity, tenant_id=owner, user_id=owner, source_type='document', filename='source.txt', storage_key=key, size_bytes=len(data), status='draft'))
    async def full_read(*args):
        raise AssertionError('Export must stream source files')
    monkeypatch.setattr(LocalStorage, 'load', full_read)
    worker = {'redis':client._transport.app.state.redis, 'settings':settings}
    path = await export_user_data(worker, str(owner))
    with zipfile.ZipFile(storage._path(path)) as archive:
        assert archive.read(f'uploads/error_imports/{identity}/source.txt') == data
    await worker['redis'].delete(f'export:{owner}')
    worker['settings'] = settings.model_copy(update={'export_max_bytes':1024 * 1024})
    with pytest.raises(RuntimeError, match='EXPORT_SIZE_LIMIT'):
        await export_user_data(worker, str(owner))
    assert not await worker['redis'].exists(f'export:{owner}')
    async with tenant_session(owner) as session:
        assert await session.scalar(select(ErrorImport.id).where(ErrorImport.id == identity)) == identity


async def test_real_arq_job_context_shares_worker_resource_limits(client, monkeypatch):
    from arq import create_pool, func
    from arq.connections import RedisSettings
    from arq.worker import Worker
    from eduagents_worker import main as worker_main

    settings = get_settings().model_copy(update={'export_max_concurrency':1})
    monkeypatch.setattr(worker_main, 'get_settings', lambda: settings)
    queue_name = f'test:peripheral:{uuid.uuid4().hex}'
    redis = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    entered, release = asyncio.Event(), asyncio.Event()
    identities, active, peak = set(), 0, 0
    async def controlled_export(ctx):
        nonlocal active, peak
        identities.add(id(ctx['tutor_runtime_state']))
        async with ctx['export_slots']:
            active += 1
            peak = max(peak, active)
            entered.set()
            await release.wait()
            await asyncio.sleep(.01)
            active -= 1
        return 'controlled'
    worker = Worker(functions=[func(controlled_export, name="controlled_export")], redis_pool=redis, queue_name=queue_name,
        burst=True, max_burst_jobs=2, max_jobs=2, handle_signals=False,
        on_startup=worker_main.startup, on_shutdown=worker_main.shutdown)
    for _ in range(2):
        await redis.enqueue_job('controlled_export', _queue_name=queue_name)
    task = asyncio.create_task(worker.async_run())
    try:
        await asyncio.wait_for(entered.wait(), 3)
        await asyncio.sleep(.05)
        assert active == peak == 1
        release.set()
        await asyncio.wait_for(task, 5)
        assert len(identities) == 1 and worker.jobs_complete == 2
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await worker.close()
