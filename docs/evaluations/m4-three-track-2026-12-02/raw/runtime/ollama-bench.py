import json
import time
import urllib.request
from pathlib import Path

body = {
    "model": "qwen2.5-coder:7b",
    "prompt": "Return JSON only: {\"ok\":true}. Do not add keys or prose.",
    "format": "json",
    "stream": False,
    "keep_alive": "5m",
    "options": {"temperature": 0, "seed": 42, "num_ctx": 4096, "num_predict": 16},
}
req = urllib.request.Request("http://ollama:11434/api/generate", data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
t0 = time.monotonic()
with urllib.request.urlopen(req, timeout=240) as response:
    payload = json.load(response)
elapsed_ms = round((time.monotonic() - t0) * 1000)
phase = __import__("sys").argv[1]
base = Path("/app/workspace")
(base / f"ollama-bench-{phase}.json").write_text(json.dumps(payload, indent=2))
metrics = {k: payload.get(k) for k in ("model", "created_at", "done", "total_duration", "load_duration", "prompt_eval_count", "prompt_eval_duration", "eval_count", "eval_duration")}
metrics["http_elapsed_ms"] = elapsed_ms
try:
    decoded = json.loads(payload.get("response", ""))
    metrics["decoded_object"] = decoded
    metrics["decoded_values_correct"] = decoded == {"ok": True}
except Exception as exc:
    metrics["decode_error"] = str(exc)
(base / f"ollama-bench-{phase}-metrics.json").write_text(json.dumps(metrics, indent=2))
print(json.dumps(metrics))
