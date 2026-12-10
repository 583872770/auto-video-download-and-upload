"""CSV formatting and the task center file ledger export."""
import csv
from io import StringIO

from flask import Response, abort, request, stream_with_context
from sqlalchemy import select

from webapp.database import batches


def csv_cell(value):
    text = str('' if value is None else value)
    return "'" + text if text.lstrip().startswith(('=', '+', '-', '@')) else text


def register_job_file_export(app, store):
    @app.get('/api/statistics/lists/<identity>/files/export')
    def list_file_export(identity):
        with store.connect() as db:
            if not db.execute(select(batches.c.id).where(batches.c.id == identity)).first():
                abort(404, description='清单不存在。')
        test = request.args.get('kind') == 'test'

        @stream_with_context
        def generate():
            yield '\ufeff'
            buffer = StringIO(newline='')
            writer = csv.writer(buffer)
            writer.writerow(['清单ID', '视频ID', '标题', '精确字节', '登记时间', '任务ID', '文件路径', '是否计费'])
            yield buffer.getvalue()
            cursor = None
            while True:
                rows = store.lists.files(identity, test=test, cursor=cursor)
                for row in rows:
                    buffer.seek(0)
                    buffer.truncate()
                    writer.writerow([csv_cell(value) for value in (identity, row['video_id'], row['title'], row['size'],
                        row['created_at'], row['task_id'], row['path'], '否（测试文件已删除）' if test else '是')])
                    yield buffer.getvalue()
                if len(rows) < 1000:
                    break
                cursor = rows[-1]['seq']

        return Response(generate(), mimetype='text/csv', headers={
            'Content-Disposition': f'attachment; filename="list-{identity[:12]}-files.csv"', 'Cache-Control': 'no-store'})
