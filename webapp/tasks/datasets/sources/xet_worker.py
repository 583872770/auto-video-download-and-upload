"""在独立进程使用 Xet 原生客户端的代理环境。"""
import json
import subprocess
import sys
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread

from webapp.network_proxy import subprocess_environment
from webapp.tasks.datasets.errors import TransferError
from webapp.tasks.datasets.external_log import record_failure, record_request


def download_with_proxy(job, item, token, path, proxy, received, guard):
    # Xet 在原生会话中读取环境变量。每个下载的环境独立，凭据通过标准输入传递。
    payload = dict(job={'source': job['source']}, item={key: item[key] for key in ('size', 'path', 'content_hash')},
                   token=token, path=str(path.absolute()))
    command = [sys.executable, '-m', 'webapp.tasks.datasets.sources.xet_worker']
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          text=True, encoding='utf-8', env=subprocess_environment(proxy)) as process:
        reader = None
        try:
            with process.stdin as input_stream:
                input_stream.write(json.dumps(payload))
            messages = SimpleQueue()

            def read_output():
                try:
                    for line in process.stdout:
                        messages.put(line)
                finally:
                    messages.put(None)

            # 上游无响应时仍检查停止信号和租约，退出时先终止子进程再回收工作区。
            reader = Thread(target=read_output, daemon=True)
            reader.start()
            while True:
                if guard is not None:
                    guard()
                try:
                    line = messages.get(timeout=1)
                except Empty:
                    continue
                if line is None:
                    break
                message = json.loads(line)
                if 'received' in message and received is not None:
                    received(message['received'])
                elif 'request_url' in message:
                    record_request('Hugging Face SDK 查询文件信息', url=message['request_url'], method='HEAD')
                elif 'error' in message:
                    error = RuntimeError(message['error'])
                    record_failure('Hugging Face Xet 下载失败', error, include_message=True)
            if process.wait():
                raise TransferError('Hugging Face Xet 下载失败，详情见文件日志。')
        finally:
            if process.poll() is None:
                process.kill()
            if reader is not None:
                reader.join()


def main():
    import os
    from urllib.parse import quote

    import httpx2
    from huggingface_hub import set_client_factory
    from huggingface_hub.utils._http import hf_request_event_hook
    from webapp.tasks.datasets.sources.huggingface import HF, download_xet

    payload = json.load(sys.stdin)
    # SDK 的元数据请求也使用同一个出口。直连时禁用系统代理，避免与原生 Xet 路由不同。
    set_client_factory(lambda: httpx2.Client(proxy=os.environ.get('HTTPS_PROXY'), trust_env=False,
        event_hooks={'request': [hf_request_event_hook]}, follow_redirects=True, timeout=35))
    url = f'{HF}/buckets/{payload["job"]["source"]}/resolve/{quote(payload["item"]["path"], safe="")}'
    print(json.dumps({'request_url': url}), flush=True)
    try:
        download_xet(payload['job'], payload['item'], payload['token'], Path(payload['path']),
                     received=lambda amount: print(json.dumps({'received': amount}), flush=True))
    except Exception as error:
        print(json.dumps({'error': str(error)[:1000]}), flush=True)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
