"""Durable, instance-local delivery work. Never acquires source/account permits."""
import json
from pathlib import Path
import shutil
import time
import uuid

from sqlalchemy import select
from webapp.database import delivery_work, tasks
from webapp.tasks.video.delivery import artifacts as ledger
from webapp.tasks.video.delivery.verify import media_output, convert, verify, inspect, stream_codec, LocalDeliveryError
from webapp.disk_budget import DiskBudget, DISK_FIELDS, safe_path, size_of, file_lock, alive
from webapp.downloads import DownloadProgress
from webapp.tasks.storage.configuration import CLOUD_MODES


def enqueue(session, *, resume_network=False):
    # Persist only settings needed for local delivery, never Cookies or resolved
    # source URLs. The parent task retains its pinned contract/session snapshot.
    keys = ('path', 'dir', 'storage_mode', 'shard_downloads', '_media_root', '_delivery_contract',
            '_delivery_version', '_oss_namespace', '_task_storage')
    config = {key: session.config[key] for key in keys if key in session.config}
    config['_delivery_contract'] = {key: value for key, value in config['_delivery_contract'].items() if key != 'storage'}
    from webapp.tasks.video.delivery.space import refine_processing_estimates, processing_peak
    refine_processing_estimates(session.local_jobs)
    # Acquisition now knows the actual files. Release the larger extraction
    # estimate before captions/local work can strand its unwritten promise.
    from webapp.disk_budget import size_of, MIB
    used = size_of(Path(session.payload['_disk_workspace']))
    extra = processing_peak(session.local_jobs, test_mode=session.test_mode)
    session.progress.state['space_plan'] = dict(source_bytes=used, processing_bytes=extra,
        peak_bytes=used + extra + 16 * MIB, estimated=bool(extra))
    if not resume_network:
        session.progress.save(force=True)
    plan = dict(jobs=session.local_jobs, config=config, base=str(session.base),
        current_video=session.current_video, output_files=session.output_files,
        billable_bytes=session.billable_bytes, progress=session.progress.state, resume_network=resume_network)
    plan['progress']['source_account_id'] = session.progress.state.get('cookie_profile_id') or session.progress.state.get('source_account_id')
    with session.store.connect() as db:
        task = ledger.fenced_run(session.store, db, session.payload['_task_id'])
        db.execute(session.store.db.upsert(delivery_work, dict(task_id=session.payload['_task_id'],
            instance_id=session.store.fleet.id if session.store.fleet else 'local',
            workspace=session.payload['_disk_workspace'], disk_lease=session.payload['_disk_lease'],
            plan=json.dumps(plan, ensure_ascii=False), created_at=time.time(), attempts=0,
            source_attempts=task['attempts']), ['task_id']))
    from webapp.worker.idle import notify_processing
    notify_processing(session.store.directory)
    if not resume_network:
        session.progress.state.update(stage='waiting_processing', speed=None, eta=None,
            cookie_profile_id=None, cookie_profile_name=None, wait_reason='网络下载完成，等待本地处理。')
        session.progress.save(force=True)
    # On source failure, keep the actual stage/account until the queue records
    # its evidence and recovery decision. Settlement then releases the account.
    return dict(processing_pending=True, message='网络下载完成，已交给本地处理队列。',
                file_count=len(session.output_files), file_bytes=sum(session.output_files.values()))


def checkpoint(store, task_id, plan):
    with store.connect() as db:
        ledger.fenced_run(store, db, task_id)
        db.execute(delivery_work.update().where(delivery_work.c.task_id == task_id).values(
            plan=json.dumps(plan, ensure_ascii=False)))


def run(store, task_id, work, report, *, slot=0):
    from webapp.tasks.video.delivery.executor import ready, publish, finish, require_key
    from webapp.subtitle_tracks import empty_caption
    from webapp.worker.session import DownloadSession
    from webapp.download_metrics import meter_for
    from Utils.config import video_directory
    from webapp.local_processing import local_processing
    from webapp.tasks.video.delivery.contracts import LABELS
    plan = json.loads(work['plan'])
    config = dict(plan['config'])
    runtime = store.runtime()
    config.update({key: runtime[key] for key in DISK_FIELDS if key in runtime})
    payload = store.get(task_id, private=True)['payload']
    mode = config.get('storage_mode')
    if mode in CLOUD_MODES:
        config.update({key: value for key, value in payload['config'].items() if key.startswith(mode + '_')})
        from webapp.clash import ClashManager
        from webapp.network_proxy import resolve_proxy

        # 交付进程从当前实例配置取出口，持久化处理计划不保存代理地址或凭据。
        connection = runtime if 'proxy_mode' in runtime else store.effective_download_payload(
            task_id, {**payload, '_execution_settings': False})['config']
        manager = ClashManager(store.directory / 'clash') if connection.get('proxy_mode') == 'clash' else None
        config.update(proxy_mode='manual', proxy=resolve_proxy(connection, manager))
    budget = DiskBudget(store.directory, config)
    lease = budget.adopt(work['disk_lease'], task_id, work['workspace'])
    lease.preserve = True  # Settlement commits before any workspace is deleted.
    # 本地处理空间不足也在原进程等待，继续沿用已登记的工作区和处理断点。
    lease.wait_for_budget = True
    if config.get('storage_mode') != 'test':
        lease.media_directory = video_directory(config, plan['base'])
    progress = DownloadProgress(lambda value: (lease.check(), report(value)))
    # Carry acquisition timings across process boundaries; initializing a new
    # writer must not erase extraction/download durations or reset elapsed time.
    progress.started_at -= max(0, float(plan['progress'].get('elapsed') or 0))
    progress.stage_seconds = dict(plan['progress'].get('stage_seconds') or {})
    progress.current_stage = (plan['progress'].get('download_method'), 'processing')
    progress.stage_started_at = time.time()
    progress.state.update(plan['progress'], stage='processing', speed=None, eta=None,
        cookie_profile_id=None, cookie_profile_name=None, wait_reason=None, retry_at=None, worker_slot=slot)
    if payload.get('_force_test_sample'):
        progress.state['_sample_requested'] = True
    session = DownloadSession(config=config, base=Path(plan['base']),
        payload={'_task_id': task_id, '_disk_workspace': work['workspace'],
                 '_redownload_after_stop': payload.get('_redownload_after_stop', False),
                 '_force_test_sample': payload.get('_force_test_sample', False)}, store=store,
        worker_slot=slot, progress=progress, scheduler=None, meter=meter_for(store.directory, slot),
        youtube=False, test_mode=config.get('storage_mode') == 'test',
        oss_mode=config.get('storage_mode') == 'oss',
        current_video=plan['current_video'], output_files=dict(plan['output_files']),
        billable_bytes=plan['billable_bytes'])
    with lease, local_processing(store.directory, runtime, progress, 'delivery'):
        lease.reserve_processing_space()
        from webapp.control import terminate_own_descendants
        lease.start_monitor(terminate_own_descendants)
        source_probes = {}
        prepared_verified = set()
        from webapp.tasks.video.delivery.batches import units, test_readiness, Dependencies, retain_test_files, reclaim_test_files
        from webapp.tasks.video.delivery.executor import commit_publications
        from webapp.tasks.video.delivery.verify import convert_subtitles
        dependencies = Dependencies(plan['jobs'], lease.path)
        ordered = plan['jobs']
        root = video_directory(config, plan['base'])
        if config.get('shard_downloads'):
            root /= store.get(task_id)['video_id']
        def completed(job):
            committed_jobs.append(job)

        for unit in units(ordered):
            publications, committed_jobs = [], []
            known_ready = test_readiness(session, unit) if session.test_mode else {}
            caption_inputs = []
            caption_jobs = {}
            empty_languages = set()
            for item in unit:
                language = item.get('language', '')
                if item['kind'] != 'subtitle' or known_ready.get(('subtitle', language)):
                    continue
                source = safe_path(item['inputs'][0], lease.path)
                destination = Path(item['destination']) if item.get('destination') else None
                target = source.parent / ('processed-subtitle.' + item['format'])
                if destination and destination.is_file() or item.get('prepared') == str(target) and target.is_file():
                    continue
                if source.is_file() and empty_caption(source):
                    key = require_key(session, 'subtitle', language)
                    ledger.mark(store, task_id, key, 'missing', '来源返回了空字幕，没有可用的时间轴条目。')
                    empty_languages.add(language)
                    completed(item)
                    continue
                if not item.get('destination'):
                    item['destination'] = str(root / (uuid.uuid4().hex + '.' + item['format']))
                if source.suffix == '.' + item['format']:
                    continue
                caption_inputs.append((source, target))
                caption_jobs[str(target)] = item
            # Destination names become durable before any input is moved.
            if unit[0]['kind'] == 'subtitle':
                checkpoint(store, task_id, plan)
            errors = {}
            if caption_inputs:
                from webapp.tasks.video.delivery.space import output_bytes
                extra = sum(output_bytes([source], 'subtitle') for source, target in caption_inputs)
                lease.check_output_space(extra)
                errors = convert_subtitles(caption_inputs)
                for source, target in caption_inputs:
                    if str(target) not in errors:
                        caption_jobs[str(target)]['prepared'] = str(target)
                        prepared_verified.add(str(target))
                checkpoint(store, task_id, plan)
            for job in unit:
                kind, language = job['kind'], job.get('language', '')
                if kind == 'subtitle' and (language in empty_languages or
                        str(Path(job['inputs'][0]).parent / ('processed-subtitle.' + job['format'])) in errors):
                    continue
                progress.state.update(stage='processing', output_kind=kind, output_language=language)
                progress.save(force=kind != 'subtitle')
                if (known_ready.get((kind, language), False) if session.test_mode else ready(session, kind, language)):
                    completed(job)
                    continue
                inputs = [safe_path(path, lease.path) for path in job['inputs']]
                destination = Path(job['destination']) if job.get('destination') else None
                if destination and destination.is_file():
                    # A crash can happen after the atomic move, before the receipt.
                    publish(session, destination, kind, language, retained=True,
                            subtitle_source=job.get('subtitle_source', ''), batch=publications)
                    completed(job)
                    continue
                if not all(path.is_file() for path in inputs):
                    raise LocalDeliveryError('本地处理所需源文件缺失，请清理该来源的待处理内容后重新下载。')
                if kind == 'subtitle':
                    extension = '.' + job['format']
                    direct = inputs[0].suffix == extension
                    media, mp4 = None, False
                    if direct:
                        verify(inputs[0], kind)
                else:
                    mp4 = job['mp4']
                    for path in inputs:
                        if path not in source_probes:
                            source_probes[path] = inspect(path)
                    probes = [source_probes[path] for path in inputs]
                    if job.get('auto'):
                        video = stream_codec(probes[0][1], 'video')
                        audio = stream_codec(probes[-1][1], 'audio')
                        mp4 = video in ('h264', 'hevc', 'av1', 'mpeg4') and audio in ('aac', 'alac', 'mp3')
                    media = media_output(inputs, kind, mp4=mp4, mp3=job['mp3'], probes=probes)
                    extension, direct = media['extension'], media['direct']
                output = inputs[0] if direct else inputs[0].parent / ('processed-' + kind + extension)
                if not direct:
                    from webapp.tasks.video.delivery.space import output_bytes
                    transcode = kind != 'subtitle' and (
                        kind in ('video_only', 'av') and mp4 and media['video_codec'] not in ('h264', 'hevc', 'av1', 'mpeg4') or
                        kind == 'av' and mp4 and media['audio_codec'] not in ('aac', 'alac', 'mp3'))
                    job['output_estimate'] = output_bytes(inputs, kind,
                        probes=media.get('probes') if media else None,
                        mp3=job.get('mp3', False), transcode=transcode)
                    if job.get('prepared') == str(output) and output.is_file():
                        if str(output) not in prepared_verified:
                            verify(output, kind)
                    else:
                        partner = next((j for j in ordered if len(inputs) == 1 and j['inputs'] == job['inputs']
                            and not j.get('done') and {j['kind'], kind} == {'video_only', 'audio_only'}), None)
                        can_copy = (partner and not transcode and not job.get('mp3') and not partner.get('mp3')
                            and (not partner.get('mp4') or media['video_codec'] in ('h264', 'hevc', 'av1', 'mpeg4'))
                            and not partner.get('prepared') and not partner.get('destination'))
                        if can_copy and not ready(session, partner['kind']):
                            from webapp.tasks.video.delivery.verify import split_copy
                            other_media = media_output(inputs, partner['kind'], mp4=partner['mp4'],
                                                       mp3=False, probes=probes)
                            other = inputs[0].parent / ('processed-' + partner['kind'] + other_media['extension'])
                            partner['output_estimate'] = output_bytes(inputs, partner['kind'], probes=probes)
                            lease.check_output_space(job['output_estimate'] + partner['output_estimate'])
                            split_copy(inputs[0], {kind: output, partner['kind']: other},
                                       faststart=not session.test_mode)
                            job['prepared'], partner['prepared'] = str(output), str(other)
                            prepared_verified.update((str(output), str(other)))
                            checkpoint(store, task_id, plan)
                        else:
                            lease.check_output_space(job['output_estimate'])
                            # 测试留样允许稍慢起播，省去 MP4 索引前移的整文件读写。
                            convert(inputs, output, kind, mp4=mp4, mp3=job.get('mp3', False), media=media,
                                    faststart=not session.test_mode)
                print(f'{LABELS[kind]}：' + ('原始文件符合要求，直接交付。' if direct else '格式处理完成，正在交付。'), flush=True)
                if not destination:
                    root = video_directory(config, plan['base'])
                    if config.get('shard_downloads'):
                        root /= store.get(task_id)['video_id']
                    destination = root / (uuid.uuid4().hex + extension)
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    job['destination'] = str(destination)
                    checkpoint(store, task_id, plan)
                progress.state.update(local_operation='原始文件直接交付' if direct else '格式处理完成')
                publish(session, output, kind, language, verified=True, destination=destination,
                        subtitle_source=job.get('subtitle_source', ''), batch=publications)
                completed(job)
            if publications:
                commit_publications(session, publications)
            for job in committed_jobs:
                job['done'] = True
            discard = not plan['resume_network'] and not retain_test_files(session)
            if discard:
                progress.state['_test_files_reclaimed'] = True
            plan.update(output_files=session.output_files, billable_bytes=session.billable_bytes,
                        progress=dict(progress.state))
            checkpoint(store, task_id, plan)
            dependencies.retire(committed_jobs, session.output_files)
            if discard:
                reclaim_test_files(committed_jobs, dependencies)
            from webapp.tasks.video.delivery.space import processing_peak
            lease.checkpoint_space(processing_peak(plan['jobs'], test_mode=session.test_mode))
            if errors:
                raise next(iter(errors.values()))
        result = finish(session)
        if result.get('file_count'):
            budget.record_video_size(max(result['file_bytes'], lease.estimate), merged=False)
        if plan.get('source_failure'):
            result['source_failed'] = True
            result['message'] = '已下载内容已交付；部分下载失败：' + plan['source_failure']['error']
        elif plan['resume_network']:
            result['network_pending'] = True
        result.update(test_mode=session.test_mode, _processing_workspace=work)
        if progress.state.get('_test_files_reclaimed'):
            result['_test_files_reclaimed'] = True
        if payload.get('_force_test_sample'):
            result['_sample_requested'] = True
        # No new network traffic. Keep the acquisition byte counter for logs.
        if session.test_mode and not plan.get('source_failure') and result['delivery_status'] == 'complete':
            result['message'] = '测试下载完成，处理结果已登记。'
        return result


def retains_test_workspace(store, lease):
    """Retire terminal test plans only after every planned output is durable.

    The caller owns the disk lease lock and has verified the writers stopped.
    Unfinished conversions, uploads and queued retries must keep their inputs.
    """
    with store.connect() as db:
        task = db.execute(select(tasks).where(tasks.c.id == lease['task']).with_for_update()).mappings().first()
        work = db.execute(select(delivery_work).where(delivery_work.c.task_id == lease['task'],
            delivery_work.c.disk_lease == lease['id']).with_for_update()).mappings().first()
        if not work:
            return False
        if (lease['category'] != 'test' or not task or task['status'] not in ('succeeded', 'failed')
                or work['workspace'] != lease['path']
                or work['instance_id'] != (store.fleet.id if store.fleet else 'local')):
            return True
        plan = json.loads(work['plan'])
        config = plan['config']
        if config.get('storage_mode') != 'test':
            return True
        for job in plan['jobs']:
            artifact = dict(kind=job['kind'], language=job.get('language', ''),
                variant=ledger.variant(config['_delivery_contract'], job['kind']))
            artifact['id'] = ledger.artifact_identity(task['batch_id'], task['video_id'],
                config['_delivery_contract'], artifact['kind'], artifact['language'], True)
            if not ledger.recorded_test_output(db, task, artifact):
                return True
        db.execute(delivery_work.delete().where(delivery_work.c.task_id == task['id'],
            delivery_work.c.disk_lease == lease['id']))
        return False


def cleanup_completed(store, work):
    """Targeted best-effort cleanup after fenced task settlement; sweep retries."""
    with store.connect() as db:
        if db.execute(select(delivery_work.c.task_id).where(delivery_work.c.task_id == work['task_id'])).first():
            return False
        status = db.execute(select(tasks.c.status).where(tasks.c.id == work['task_id'])).scalar_one_or_none()
        if status not in (None, 'queued', 'succeeded', 'failed', 'removed', 'cancelled'):
            return False
    budget = DiskBudget(store.directory, store.runtime())
    with file_lock(store.directory / 'disk-locks' / (work['disk_lease'] + '.lock')) as owned:
        if not owned:
            return False
        with budget.connect(write=False) as db:
            row = db.execute('SELECT * FROM leases WHERE id=?', (work['disk_lease'],)).fetchone()
        if not row or alive(json.loads(row['owner'])) or any(alive(c) for c in json.loads(row['children'])):
            return False
        # Production leases live on the media bind mount so publication can
        # rename without a cross-device copy.  Use the budget's scoped path
        # validator here; the old state-root-only check rejected valid
        # external workspaces during cleanup after a restart.
        path = budget._safe(row['path'])
        if row['category'] == 'test':
            from webapp.tasks.video.delivery.samples import capture
            capture(store, budget, row, store.get(work['task_id']))
        if path.exists():
            shutil.rmtree(path)
        with budget.connect() as db:
            db.execute('DELETE FROM leases WHERE id=?', (work['disk_lease'],))
            db.execute('DELETE FROM state WHERE key=?', ('completion:' + work['disk_lease'],))
        if row['category'] == 'test':
            try:
                path.parent.rmdir()
            except OSError:
                pass
        return True
