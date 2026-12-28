"""更新 FrameFlow 的唯一应用版本。"""
import argparse
from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
VERSION_FILE = ROOT / 'VERSION'
SEMVER = re.compile(r'^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$')


def parsed(value):
    match = SEMVER.fullmatch(value)
    if not match:
        raise ValueError('版本必须使用 major.minor.patch 格式。')
    return tuple(map(int, match.groups()))


def next_version(current, target):
    major, minor, patch = parsed(current)
    if target == 'major':
        return f'{major + 1}.0.0'
    if target == 'minor':
        return f'{major}.{minor + 1}.0'
    if target == 'patch':
        return f'{major}.{minor}.{patch + 1}'
    parsed(target)
    if tuple(map(int, target.split('.'))) <= (major, minor, patch):
        raise ValueError('新版本必须高于当前版本。')
    return target


def main(argv=None):
    parser = argparse.ArgumentParser(description='升级应用版本；默认只允许向前递增。')
    parser.add_argument('target', help='major、minor、patch 或明确的新版本号')
    options = parser.parse_args(argv)
    current = VERSION_FILE.read_text(encoding='utf-8').strip()
    version = next_version(current, options.target)
    VERSION_FILE.write_text(version + '\n', encoding='utf-8')
    print(f'FrameFlow {current} -> {version}')


if __name__ == '__main__':
    main()
