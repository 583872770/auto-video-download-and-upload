"""任务中心页面、跨来源目录和 YouTube 任务接口。"""
import csv
from io import StringIO
from pathlib import Path
import re
import uuid

from flask import Response, abort, g, jsonify, request, stream_with_context
from sqlalchemy import func, or_, select
from werkzeug.exceptions import Conflict

from webapp.database import counters, download_lists, imports, job_events, job_imports, job_profiles, tasks
from webapp.fleet import POLICY_FIELDS
from webapp.tasks.video.jobs import Jobs, event, video_urls


def register_jobs(app, store, settings, preflight):
    jobs = Jobs(store)

    def get(identity):
        value = jobs.detail(identity)
        if value is None or value['deleted']:
            abort(404, description='任务不存在或已删除。')
        return value

    def body():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            raise ValueError('请提交 JSON 对象。')
        return data

    @app.get('/jobs')
    def jobs_page():
        from webapp.frontend import render_workspace
        return render_workspace(app)

    @app.get('/jobs/<identity>')
    def job_detail_page(identity):
        if not re.fullmatch(r'[a-f0-9]{32}', identity):
            abort(404)
        from webapp.frontend import render_workspace
        return render_workspace(app)

    @app.get('/api/jobs')
    def job_page():
        lifecycle = request.args.get('lifecycle', 'active')
        if lifecycle not in ('active','archived'):
            raise ValueError('不支持的任务筛选。')
        return jsonify(jobs.page(request.args.get('q','')[:200],request.args.get('cursor'),lifecycle))

    @app.get('/api/jobs/catalog')
    def job_catalog():
        from webapp.tasks.catalog import catalog
        lifecycle = request.args.get('lifecycle', 'active')
        if lifecycle not in ('active', 'archived'):
            raise ValueError('不支持的任务筛选。')
        cursor = request.args.get('cursor')
        result = catalog(jobs, request.args.get('q', '')[:200].strip(),
                         store.statistics.cursor(cursor) if cursor else None, lifecycle)
        if (g.get('console_user') or {}).get('role', 'admin') == 'admin':
            from webapp.tasks.datasets.cleanup import cleanup_progress
            with store.connect() as db:
                result['cleanup'] = cleanup_progress(db, store)
        return jsonify(result)

    @app.post('/api/jobs')
    def job_create():
        config, base = settings()
        return jsonify(jobs.create(body(),config,base)), 201

    @app.get('/api/jobs/summary')
    def job_summary():
        with store.connect() as db:
            active = ~select(job_profiles.c.id).where(job_profiles.c.id==download_lists.c.id,
                or_(job_profiles.c.deleted==1,job_profiles.c.archived==1)).exists()
            from webapp.billing import BillingService
            billing = BillingService(store).summary(db)
            total=db.execute(select(func.count()).select_from(download_lists).where(active)).scalar_one()
            running=db.execute(select(func.count()).select_from(counters.join(download_lists,
                counters.c.scope=='batch:'+download_lists.c.id)).where(counters.c.status=='running',counters.c.value>0,active)).scalar_one()
            return jsonify(total=total, running=running, **billing, global_paused=store.downloads_paused(db))

    @app.get('/api/jobs/system/status')
    def job_system_status():
        return jsonify(app.extensions['execution_control'].status())

    @app.get('/api/jobs/<identity>')
    def job_detail(identity):
        from webapp.tasks.catalog import detail
        if not re.fullmatch(r'[a-f0-9]{32}', identity):
            abort(404)
        result = detail(jobs, identity)
        if result is None:
            abort(404)
        return jsonify(result)

    @app.put('/api/jobs/<identity>')
    def job_update(identity):
        data=body()
        config,_=settings()
        jobs.update(identity, data, config)
        return jsonify(get(identity))

    @app.get('/api/jobs/videos')
    @app.get('/api/jobs/<identity>/videos')
    def job_videos(identity=None):
        from webapp.tasks.video.videos import page
        return jsonify(page(store, identity, query=request.args.get('q', ''),
            search=request.args.get('search', 'video_id'), status=request.args.get('status'),
            delivery_status=request.args.get('delivery_status'), cursor=request.args.get('cursor'),
            samples_only=request.args.get('samples_only') == '1'))

    @app.post('/api/jobs/<identity>/videos')
    def job_append(identity):
        get(identity)
        config,base=settings()
        with store.connect() as db:
            jobs.ensure(db,identity,config)
        return jsonify(jobs.append(identity,video_urls(body().get('urls')),base)),202

    @app.post('/api/jobs/<identity>/videos/remove')
    def job_remove(identity):
        get(identity)
        config,_=settings()
        with store.connect() as db:
            jobs.ensure(db,identity,config)
        return jsonify(removed=jobs.remove(identity,body()))

    @app.post('/api/jobs/<identity>/control')
    def job_control(identity):
        current=get(identity)
        data=body()
        config,base=settings()
        resume = data.get('resume_system', False)
        if type(resume) is not bool or (resume and data.get('action') != 'start'):
            raise ValueError('随任务启动系统的标记必须为布尔值，且仅用于开始下载。')
        warnings = []
        if resume:
            if current['archived'] or not (current['queued'] or current['running'] or current['importing']):
                raise ValueError('请选择未归档且有待处理视频的任务。')
            queue = store.download_queue()
            if queue['paused'] and queue['running']:
                raise Conflict('当前下载进程尚未停止，请稍后开始下载。')
            # 开始领取前由执行实例检查自己的策略，随后确认检查期间策略没有变化。
            warnings = preflight(config, base) or []
            latest, _ = settings()
            if any(config.get(k) != latest.get(k) for k in POLICY_FIELDS):
                raise Conflict('检查期间实例下载策略发生变化，请重新开始。')
        jobs.control(identity, data.get('action'), config, data)
        if data.get('action') == 'start' and not resume:
            from webapp.execution import isolate_download_failure
            from webapp.environment import DownloadEnvironmentRequired
            from webapp.youtube_auth import YouTubeAuthRequired
            try:
                warnings = preflight(config, base) or []
            except (ValueError, DownloadEnvironmentRequired, YouTubeAuthRequired) as error:
                isolate_download_failure(store, error)
                warnings = [f'本机已暂停领取，任务运行意愿保留：{error}']
        return jsonify(message='任务操作已保存。', job=jobs.detail(identity), warnings=warnings)

    @app.post('/api/jobs/<identity>/imports')
    def job_import(identity):
        get(identity)
        config,base=settings()
        request.max_content_length=int(config.get('disk_upload_limit_mb',256))*1024**2+1024**2
        source=request.files.get('file')
        if not source or not source.filename or Path(source.filename).suffix.lower() not in ('.txt','.csv'):
            raise ValueError('请选择 UTF-8 的 TXT / CSV 文件。')
        config,base=settings()
        import_id=uuid.uuid4().hex
        path=store.directory/'imports'/(import_id+Path(source.filename).suffix.lower())
        path.parent.mkdir(parents=True,exist_ok=True)
        try:
            from webapp.disk_uploads import save_import
            save_import(source,path,store,config)
            with store.connect() as db:
                jobs.require(db,identity)
                value=jobs.ensure(db,identity,config)
                db.execute(job_imports.insert().values(id=import_id,job_id=identity,revision=value['revision']))
                db.execute(imports.insert().values(id=import_id,path=str(path),name=Path(source.filename).name[:200],
                    kind=path.suffix[1:],offset=0,column_index=0,processed=0,added=0,duplicates=0,invalid=0,samples='[]',finished=0))
                task_id=store._create(db,'import',{'base':str(base),'scope':'download',
                    'import_id':import_id,'_job_id':identity,'_job_revision':value['revision']},store.db.sequence(db,'task'))
                db.execute(job_imports.update().where(job_imports.c.id==import_id).values(task_id=task_id))
                event(store,db,identity,'导入文件：'+Path(source.filename).name[:200])
        except Exception:
            path.unlink(missing_ok=True)
            raise
        return jsonify(id=task_id,import_id=import_id),202

    @app.get('/api/jobs/<identity>/statistics')
    def job_statistics(identity):
        current=get(identity)
        with store.connect() as db:
            events=[dict(row) for row in db.execute(select(job_events).where(job_events.c.job_id==identity)
                .order_by(job_events.c.seq.desc()).limit(50)).mappings()]
        return jsonify(job=current,events=events,files=store.lists.files(identity,limit=50),
            test_files=store.lists.files(identity,test=True,limit=50))

    @app.get('/api/jobs/<identity>/export')
    def job_export(identity):
        current=get(identity)
        kind=request.args.get('kind','ids')
        if kind not in ('ids','failed','bill'):
            raise ValueError('请选择有效导出类型。')
        from webapp.routes.video_exports import csv_cell
        @stream_with_context
        def generate():
            yield '\ufeff'
            buf=StringIO(newline='')
            writer=csv.writer(buf)
            def line(values):
                buf.seek(0);buf.truncate()
                writer.writerow([csv_cell(x) for x in values])
                return buf.getvalue()
            if kind=='bill':
                yield line(['任务编号','客户','清单名称','计费字节','测试字节','单价','单位','预计费用'])
                yield line([identity,current['customer'],current['name'],current['file_bytes_exact'],
                    current['test_file_bytes_exact'],current['price'] if current['price_set'] else '',current['unit'],current['amount']])
                return
            yield line(['视频ID','状态','错误原因'])
            cursor=0
            while True:
                statement=select(tasks.c.seq,tasks.c.video_id,tasks.c.status,tasks.c.error).where(
                    tasks.c.batch_id==identity,tasks.c.action=='download',tasks.c.seq>cursor,tasks.c.status!='removed')
                if kind=='failed':
                    statement=statement.where(tasks.c.status.in_(('failed','interrupted')))
                with store.connect() as db:
                    rows=db.execute(statement.order_by(tasks.c.seq).limit(1000)).all()
                for row in rows:
                    yield line([row.video_id,row.status,row.error])
                    cursor=row.seq
                if len(rows)<1000:
                    break
        return Response(generate(),mimetype='text/csv',headers={'Content-Disposition':f'attachment; filename="job-{identity}-{kind}.csv"'})
