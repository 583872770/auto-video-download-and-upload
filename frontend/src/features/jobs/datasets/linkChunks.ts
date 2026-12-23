// 按行切分，避免破坏 UTF-8 字符和 CRLF。
export async function linkChunk(file: Blob, offset: number, limit: number, line?: number) {
  const part = file.slice(offset, offset + limit, 'application/octet-stream');
  if (offset + part.size === file.size) return part;
  const bytes = new Uint8Array(await part.arrayBuffer());
  let end = bytes.length;
  if (bytes[end - 1] === 13) end--;
  while (end && bytes[end - 1] !== 10 && bytes[end - 1] !== 13) end--;
  if (!end)
    throw new Error(
      (line === undefined ? '单' : '第 ' + (line + 1) + ' ') + '行过长，请检查换行和链接长度。',
    );
  return part.slice(0, end, 'application/octet-stream');
}
export async function gzipChunk(part: Blob) {
  if (!('CompressionStream' in globalThis)) return part;
  const compressed = await new Response(
    part.stream().pipeThrough(new CompressionStream('gzip')),
  ).blob();
  return compressed.size < part.size
    ? compressed.slice(0, compressed.size, 'application/gzip')
    : part;
}
