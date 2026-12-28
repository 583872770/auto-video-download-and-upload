"""Resolve locally built frontend assets; no external scripts in production."""
import json
from pathlib import Path


def assets(static_folder):
    root = Path(static_folder) / 'frontend'
    manifest_path = root / '.vite' / 'manifest.json'
    if not manifest_path.is_file():
        from werkzeug.exceptions import ServiceUnavailable
        raise ServiceUnavailable('前端资源尚未构建，请在 frontend 目录执行 npm ci 和 npm run build。')
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    entry = manifest['src/main.ts']
    styles, preload, seen = [], [], set()

    def visit(chunk):
        for dependency in chunk.get('imports', []):
            if dependency not in seen:
                seen.add(dependency)
                visit(manifest[dependency])
                preload.append('frontend/' + manifest[dependency]['file'])
        for path in chunk.get('css', []):
            if 'frontend/' + path not in styles:
                styles.append('frontend/' + path)

    visit(entry)
    return dict(script='frontend/' + entry['file'], styles=styles, preload=preload)


def render_workspace(app):
    """Share the authenticated Vue shell without exposing runtime configuration."""
    from flask import g, render_template, session
    from webapp.tasks.datasets.sources import source_capabilities
    from webapp.tasks.storage.configuration import default_root
    from webapp.version import VERSION
    bundle = assets(app.static_folder)
    return render_template('frontend.html', assets=bundle, bootstrap={
        'csrf': session['csrf'], 'fleetEnabled': app.extensions.get('fleet') is not None,
        'role': g.console_user['role'] if getattr(g, 'console_user', None) else 'admin',
        'version': VERSION,
        'taskStorageRoot': default_root(),
        'datasetSources': source_capabilities(),
    })
