import type { DirEntry } from 'vuefinder';

interface SavedEntry {
  name: string;
  kind: 'directory' | 'file' | 'link' | 'special';
  size: number | null;
  modified_at: number;
  actionable: boolean;
}

export interface SavedPage {
  root: string;
  items: SavedEntry[];
  next_cursor: string | null;
  directories: number;
  files: number;
  shared: boolean;
}

const storage = 'task';
const prefix = storage + '://';

export function finderPath(relative: string) {
  return prefix + relative.split('/').map(encodeURIComponent).join('/');
}

export function relativePath(path: string) {
  if (!path.startsWith(prefix)) throw new Error('任务文件路径无效。');
  const parts = path.slice(prefix.length).split('/').map(decodeURIComponent);
  if (parts.some((part) => part === '.' || part === '..' || /[/\\]/.test(part))) {
    throw new Error('任务文件路径无效。');
  }
  return parts.join('/');
}

export function toFinderEntry(directory: string, entry: SavedEntry, canWrite: boolean): DirEntry {
  const path = [directory, entry.name].filter(Boolean).join('/');
  const isDirectory = entry.kind === 'directory' && entry.actionable;
  const extension = entry.name.lastIndexOf('.');
  return {
    storage,
    dir: finderPath(directory),
    basename: entry.name,
    path: finderPath(path),
    type: isDirectory ? 'dir' : 'file',
    extension: entry.kind === 'file' && extension > 0 ? entry.name.slice(extension + 1) : '',
    file_size: entry.size,
    last_modified: entry.modified_at,
    mime_type: isDirectory ? 'directory' : null,
    read_only: !canWrite || entry.kind !== 'file' || !entry.actionable,
    visibility: 'public',
  };
}
