"""应用版本的唯一读取入口。"""
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
VERSION_FILE = ROOT / 'VERSION'
SEMVER = re.compile(r'^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$')


def read_version(path=VERSION_FILE):
    """只接受稳定的三段式版本，避免候选镜像携带无法比较的自由文本。"""
    version = Path(path).read_text(encoding='utf-8').strip()
    if not SEMVER.fullmatch(version):
        raise RuntimeError(f'应用版本必须使用 major.minor.patch 格式：{version!r}')
    return version


VERSION = read_version()
