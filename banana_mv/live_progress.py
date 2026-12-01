"""Read-only ComfyUI progress for the local MV worker."""
import asyncio
import json
import threading
import time
from urllib.parse import urlencode, urlsplit


class LiveProgress:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._connection = "connecting"
        self._task = {}
        self._rewrite_progress = None
        self._job_id = None
        self._nodes = {}

    def start(self, comfy_url, client_id):
        threading.Thread(target=self._run, args=(comfy_url, client_id), daemon=True).start()

    def queued(self, job_id, prompt_id, graph):
        with self._lock:
            self._job_id = job_id
            self._nodes = {str(key): node.get("class_type", "") for key, node in graph.items()}
            self._task = {"prompt_id": prompt_id, "state": "queued"}
            self._rewrite_progress = None

    def snapshot(self, job_id):
        with self._lock:
            if self._job_id != job_id or self._connection != "connected":
                return None
            if self._task.get("state") != "running" or "max" not in self._task:
                return None
            info = {key: self._task[key] for key in ("node", "value", "max")}
            # 速度：從這個節點第一次回報進度起算，前端換算成 H3 秒/步、9B tokens/秒。
            done = self._task["value"] - self._task.get("first_value", self._task["value"])
            if done > 0:
                info.update(done=done, elapsed=round(self._task["last_time"] - self._task["first_time"], 3))
            return info

    def rewrite_snapshot(self, prompt_id, *, completed=False):
        """Progress only for this exact 9B call, never H3 or another job."""
        with self._lock:
            task = self._task
            if completed:
                if task.get('prompt_id') == prompt_id and self._rewrite_progress is not None:
                    return dict(self._rewrite_progress)
                return None
            if (self._connection != 'connected' or task.get('prompt_id') != prompt_id
                    or task.get('state') != 'running' or task.get('node') != 'TextGenerate'
                    or 'max' not in task):
                return None
            info = {key: task[key] for key in ('value', 'max')}
            done = task['value'] - task.get('first_value', task['value'])
            if done > 0:
                info.update(done=done, elapsed=task['last_time'] - task['first_time'])
            return info

    def sampling_state(self):
        """Read-only current sampler identity and last confirmed progress time."""
        with self._lock:
            task = self._task
            if (self._connection != "connected" or task.get("state") != "running"
                    or task.get("node") not in ("SamplerCustomAdvanced", "KSampler", "KSamplerAdvanced")
                    or "last_time" not in task or task.get("value", 0) >= task.get("max", 0)):
                return None
            node = task.get("node_id")
            phase = "精煉｜退果凍" if node == "tlu_sample" else "母丹｜H3 採樣"
            return ((task.get("prompt_id"), node, task["value"]), task["last_time"], phase)

    def clear(self, job_id):
        with self._lock:
            if self._job_id == job_id:
                self._job_id = None
                self._task = {}
                self._rewrite_progress = None
                self._nodes = {}

    def _set_connection(self, state):
        with self._lock:
            self._connection = state
            if state != "connected":
                self._task.pop("max", None)

    def receive(self, message):
        event, data = message.get("type"), message.get("data")
        if not isinstance(data, dict) or not data.get("prompt_id"):
            return
        with self._lock:
            task = self._task
            if data["prompt_id"] != task.get("prompt_id"):
                return
            if event == "execution_start":
                task["state"] = "running"
            elif event == "executing":
                if data.get("node") is None:
                    if task["state"] not in ("failed", "interrupted"):
                        task["state"] = "finished"
                else:
                    self._set_node(str(data["node"]))
            elif event == "progress":
                node_id = str(data.get("node"))
                value, maximum = data.get("value"), data.get("max")
                if type(value) is not int or type(maximum) is not int or not 0 <= value <= maximum or maximum == 0:
                    return
                if node_id != task.get("node_id"):
                    self._set_node(node_id)
                    task = self._task
                now = self._clock()
                if "first_value" not in task:
                    task.update(first_value=value, first_time=now)
                task.update(value=value, max=maximum, last_time=now)
                if task.get("node") == "TextGenerate":
                    self._rewrite_progress = {
                        'value': value, 'max': maximum,
                        'done': value - task['first_value'],
                        'elapsed': now - task['first_time'],
                    }
            elif event == "execution_success":
                task["state"] = "finished"
            elif event in ("execution_error", "execution_interrupted"):
                task["state"] = "failed" if event == "execution_error" else "interrupted"

    def _set_node(self, node_id):
        self._task = {
            "prompt_id": self._task["prompt_id"], "state": "running",
            "node_id": node_id, "node": self._nodes.get(node_id, ""),
        }

    def _run(self, comfy_url, client_id):
        try:
            import aiohttp
        except ImportError:
            self._set_connection("unavailable")
            return
        asyncio.run(self._listen(aiohttp, comfy_url, client_id))

    async def _listen(self, aiohttp, comfy_url, client_id):
        base = urlsplit(comfy_url)
        url = base._replace(scheme="wss" if base.scheme == "https" else "ws",
                            path=base.path.rstrip("/") + "/ws",
                            query=urlencode({"clientId": client_id}), fragment="").geturl()
        timeout = aiohttp.ClientTimeout(total=None, connect=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            while True:
                try:
                    async with session.ws_connect(url, heartbeat=15) as socket:
                        self._set_connection("connected")
                        async for frame in socket:
                            if frame.type == aiohttp.WSMsgType.TEXT:
                                try:
                                    message = json.loads(frame.data)
                                except ValueError:
                                    continue
                                if isinstance(message, dict):
                                    self.receive(message)
                except (aiohttp.ClientError, TimeoutError, OSError):
                    pass
                self._set_connection("connecting")
                await asyncio.sleep(2)
