import { gunzipSync } from 'node:zlib';
import { gzipChunk, linkChunk } from './linkChunks';
import { expect, it } from 'vitest';

it('保持 UTF-8、CRLF 和无末尾换行的完整字节', async () => {
  const file = new Blob(['\ufeff甲\n乙\r\n中文\n尾']);
  const parts: Blob[] = [];
  let offset = 0;
  while (offset < file.size) {
    const chunk = await linkChunk(file, offset, 11, parts.length);
    parts.push(chunk);
    offset += chunk.size;
  }
  expect(parts.map((part) => part.size)).toEqual([7, 5, 10]);
  expect(await new Blob(parts).arrayBuffer()).toEqual(await file.arrayBuffer());
});

it('超长单行不会循环读取同一个分块', async () => {
  await expect(linkChunk(new Blob(['long line\n']), 0, 5, 10)).rejects.toThrow('第 11 行');
});

it('gzip 分块可在服务端解压为原始字节', async () => {
  const original = new Blob(['https://example.org/file.bin?x=测试\r\n'.repeat(1000)]);
  const compressed = await gzipChunk(original);
  expect(gunzipSync(Buffer.from(await compressed.arrayBuffer()))).toEqual(
    Buffer.from(await original.arrayBuffer()),
  );
  expect(compressed.size).toBeLessThan(original.size / 5);
});
