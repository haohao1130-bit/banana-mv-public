"""Isolated PrismML Bonsai 2.5 27B (PTQ1_0) runtime adapter for RTX 5070 12GB."""
import json
import os
import secrets
import socket
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

BRIDGE_VERSION = 2
ENGINE = 'bonsai-27b'
ROOT = Path(r'F:\AI\BANANABONSAI')
RELEASE = 'prism-b12220-41c86f7'
MODEL = 'Ternary-Bonsai-2.5-27B-PTQ1_0-mtp.gguf'
MM = 'Ternary-Bonsai-2.5-27B-mmproj-Q8_0.gguf'
PORT = 8297
BASE = f'http://127.0.0.1:{PORT}'
TOKEN = secrets.token_urlsafe(24)
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def ready(root=None):
    base = Path(root) if root is not None else ROOT
    try:
        exe = executable(base)
    except RuntimeError:
        return False
    models = base / 'models'
    return exe.is_file() and (models / MODEL).is_file() and (models / MM).is_file()


def executable(root=None):
    base = Path(root) if root is not None else ROOT
    prism = base / 'bin' / 'llama-prism'
    for cuda in ('13.3', '12.4'):
        candidate = prism / f'{RELEASE}-cuda-{cuda}' / 'llama-server.exe'
        if candidate.is_file():
            return candidate
    if prism.is_dir():
        found = sorted(prism.glob('*/llama-server.exe'), reverse=True)
        if found:
            return found[0]
    raise RuntimeError(f'找不到 PrismML llama-server.exe（預期路徑：{prism}）。請先執行 Install_Bonsai27B.cmd。')


def check_gguf(path):
    path = Path(path)
    if not path.is_file():
        raise RuntimeError('找不到 Bonsai 27B 模型檔：' + str(path))
    with path.open('rb') as f:
        if f.read(4) != b'GGUF':
            raise RuntimeError('無效的 GGUF 模型檔：' + str(path))


class BonsaiLab:
    """Per-session adapter matching banana35's transport interface on port 8297."""

    def __init__(self, root=None):
        self.ROOT = Path(root) if root is not None else ROOT
        self.MODEL = MODEL
        self.MM = MM
        self.PORT = PORT
        self.BASE = BASE
        self.OPENER = OPENER
        self.STOP = threading.Event()
        self.PROC = None
        self._lock = threading.Lock()

    def executable(self):
        return executable(self.ROOT)

    def check_gguf(self, path):
        return check_gguf(path)

    def runtime_env(self, server_path):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith('LLAMA_ARG_') and not k.startswith('CUDA_VISIBLE_DEVICES')}
        sys32 = str(Path(os.environ.get('SystemRoot', r'C:\Windows')) / 'System32')
        env['PATH'] = os.pathsep.join([str(Path(server_path).parent), sys32, env.get('PATH', '')])
        return env

    def args_for(self, opts, server_path):
        model_path = self.ROOT / 'models' / self.MODEL
        self.check_gguf(model_path)
        ctx = int(opts.get('ctx', 32768))
        kv = str(opts.get('kv', 'q8_0'))
        thinking = opts.get('thinking', True)
        budget = int(opts.get('reasoning_budget', 3072))
        argv = [
            str(server_path),
            '-m', str(model_path),
            '--host', '127.0.0.1',
            '--port', str(self.PORT),
            '-ngl', '999',
            '-fa', 'on',
            '-c', str(ctx),
            '-np', '1',
            '--cache-type-k', kv,
            '--cache-type-v', kv,
            '--jinja',
            '--reasoning', 'on' if thinking else 'off',
        ]
        if thinking and budget > 0:
            argv += ['--reasoning-budget', str(budget)]
        if opts.get('vision'):
            projector = self.ROOT / 'models' / self.MM
            self.check_gguf(projector)
            argv += ['--mmproj', str(projector)]
        else:
            argv += ['--no-mmproj']
        if opts.get('mtp', True):
            argv += ['--spec-type', 'draft-mtp', '--spec-draft-n-max', '1', '--spec-draft-p-min', '0.1']
        return argv

    def gpu(self):
        cmd = ['nvidia-smi', '--query-gpu=name,memory.total,memory.used,memory.free,driver_version',
               '--format=csv,noheader,nounits']
        out = subprocess.check_output(cmd, encoding='utf-8', errors='replace', timeout=10)
        rows = [x.strip().split(', ') for x in out.strip().splitlines() if x.strip()]
        row = next((r for r in rows if '5070' in r[0]), rows[0] if rows else None)
        if not row or len(row) < 5:
            raise RuntimeError('無法從 nvidia-smi 讀取 RTX 5070 顯存狀態。')
        return {'name': row[0], 'total_mib': int(row[1]), 'used_mib': int(row[2]),
                'free_mib': int(row[3]), 'driver': row[4]}

    def port_in_use(self, port):
        with socket.socket() as s:
            s.settimeout(0.3)
            return s.connect_ex(('127.0.0.1', int(port))) == 0

    def local_json(self, path, payload=None, timeout=30):
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')
        req = urllib.request.Request(self.BASE + path, data=body,
                                     headers={'Content-Type': 'application/json'})
        with self.OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode('utf-8'))

    def save(self, path, obj):
        Path(path).write_text(json.dumps(obj, ensure_ascii=False, indent=2, default=str), encoding='utf-8')

    def stop_process(self):
        with self._lock:
            proc = self.PROC
            self.PROC = None
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=15)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=5)
                except Exception:
                    pass
