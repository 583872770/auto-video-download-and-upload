"""构建低频运行时镜像或带版本标签的日常应用镜像。"""
import argparse
import json
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[1]
RUNTIME_FILE = ROOT / 'docker/runtime-image.txt'
sys.path.insert(0, str(ROOT))
from webapp.version import VERSION  # noqa: E402


def command(arguments):
    subprocess.run(arguments, cwd=ROOT, check=True)


def connection_arguments(options):
    arguments = []
    if options.network:
        arguments.extend(['--network', options.network])
    for key in ('HTTP_PROXY', 'HTTPS_PROXY'):
        value = getattr(options, key.lower())
        if value:
            arguments.extend(['--build-arg', f'{key}={value}'])
    return arguments


def image_version(image):
    result = subprocess.run(
        ['docker', 'image', 'inspect', image, '--format',
         '{{ index .Config.Labels "org.opencontainers.image.version" }}'],
        cwd=ROOT, capture_output=True, text=True, encoding='utf-8')
    return result.stdout.strip() if result.returncode == 0 else None


def require_image(image):
    result = subprocess.run(['docker', 'image', 'inspect', image], cwd=ROOT,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode:
        raise SystemExit(f'缺少运行时镜像 {image}；先运行 python scripts/build_images.py runtime')


def build_runtime(image, options):
    arguments = ['docker', 'build', '-f', 'docker/Dockerfile.runtime', '-t', image]
    arguments.extend(connection_arguments(options))
    # 正式运行时始终包含账号登录桌面；显式参数同时保持旧镜像的缓存键可复用。
    arguments.extend(['--build-arg', 'WITH_LOGIN_BROWSER=1'])
    for key in ('DEBIAN_MIRROR', 'PIP_INDEX_URL', 'MIHOMO_DOWNLOAD_BASE_URL'):
        value = getattr(options, key.lower())
        if value:
            arguments.extend(['--build-arg', f'{key}={value}'])
    arguments.append('.')
    command(arguments)


def build_application(runtime, name, allow_same, options):
    require_image(runtime)
    latest = f'{name}:latest'
    if image_version(latest) == VERSION and not allow_same:
        raise SystemExit(
            f'{latest} 已是版本 {VERSION}；发布代码更新前请运行 python scripts/bump_version.py patch')
    versioned = f'{name}:{VERSION}'
    if image_version(versioned) is not None and not allow_same:
        raise SystemExit(f'版本镜像 {versioned} 已存在；版本号不可覆盖。')
    arguments = [
        'docker', 'build', '--build-arg', f'FRAMEFLOW_RUNTIME_IMAGE={runtime}',
        '--label', f'org.opencontainers.image.version={VERSION}',
        '--label', f'org.opencontainers.image.base.name={runtime}',
        '-t', versioned, '-t', latest,
    ]
    arguments.extend(connection_arguments(options))
    arguments.append('.')
    command(arguments)
    print(json.dumps({'version': VERSION, 'image': versioned, 'runtime': runtime}, ensure_ascii=False))


def main(argv=None):
    parser = argparse.ArgumentParser(description='构建 FrameFlow 分层镜像。')
    parser.add_argument('target', choices=('runtime', 'app'))
    parser.add_argument('--runtime-image', default=RUNTIME_FILE.read_text(encoding='utf-8').strip())
    parser.add_argument('--app-image', default='frameflow-app')
    parser.add_argument('--allow-same-version', action='store_true',
                        help='仅用于复现同一版本，不用于日常发布。')
    parser.add_argument('--debian-mirror')
    parser.add_argument('--pip-index-url')
    parser.add_argument('--mihomo-download-base-url')
    parser.add_argument('--network', help='Docker 构建网络，例如服务器代理需要 host。')
    parser.add_argument('--http-proxy')
    parser.add_argument('--https-proxy')
    options = parser.parse_args(argv)
    if options.target == 'runtime':
        build_runtime(options.runtime_image, options)
    else:
        build_application(options.runtime_image, options.app_image, options.allow_same_version, options)


if __name__ == '__main__':
    main()
