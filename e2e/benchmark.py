"""单副本压测：逐级加并发，找出延迟达标时的最大并发（C_sla）和每千张图的成本。

用 e2e/run_benchmark.sh 启动（在集群里起一个临时 Job，直连一个副本的 Pod IP，不占用 vLLM 的 CPU）。

- 每个请求带一张内容不同的图片，避免命中图片缓存；输出固定 token 数，各机型之间才能比较
- 每级并发跑「固定请求数」，记录端到端延迟；首 token、KV cache、排队取自 vLLM 自己的指标
- 压测时要先固定副本数，否则会触发扩容；run_benchmark.sh 会处理
"""

import argparse
import base64
import concurrent.futures
import io
import json
import random
import re
import threading
import time
import urllib.request

from PIL import Image, ImageDraw

LEVELS = [1, 2, 4, 8, 12, 16, 24, 32, 48, 64, 96]
PROMPT = "这是一张设备检验照片。逐项描述你看到的编号、文字和缺陷位置，并给出处理建议。"


def picture(rng, megapixels):
    """和真实照片接近的尺寸和体积；每张都不一样。"""
    width = int((megapixels * 1_000_000 * 4 / 3) ** 0.5)
    height = width * 3 // 4
    image = Image.effect_noise((width // 8, height // 8), 40).resize((width, height)).convert("RGB")
    draw = ImageDraw.Draw(image)
    for _ in range(12):
        x, y = rng.randrange(width), rng.randrange(height)
        color = tuple(rng.randrange(256) for _ in range(3))
        draw.rectangle([x, y, x + rng.randrange(20, 200), y + rng.randrange(20, 200)], outline=color, width=6)
        draw.text((x, y), f"SN-{rng.randrange(10**8):08d}", fill="yellow", font_size=28)
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=85)
    return base64.b64encode(buffer.getvalue()).decode()


def body(args, rng):
    content = [
        {
            "type": "image_url",
            "image_url": {"url": f"data:image/jpeg;base64,{picture(rng, args.megapixels)}"},
        },
        {"type": "text", "text": PROMPT},
    ]
    return json.dumps(
        {
            "model": "qwen-vl",
            "messages": [{"role": "user", "content": content}],
            "max_tokens": args.output_tokens,
            "ignore_eos": True,
            "temperature": 0,
            "chat_template_kwargs": {"enable_thinking": False},
        }
    ).encode()


def send(base, payload):
    request = urllib.request.Request(
        f"{base}/v1/chat/completions", data=payload, headers={"Content-Type": "application/json"}
    )
    started = time.monotonic()
    try:
        with urllib.request.urlopen(request, timeout=300) as response:
            usage = json.load(response)["usage"]
    except (OSError, ValueError, KeyError) as exc:
        return None, str(exc)
    return time.monotonic() - started, usage


def scrape(base):
    """指标名（带 le 标签的带上 le）→ 合计值。"""
    totals = {}
    with urllib.request.urlopen(f"{base}/metrics", timeout=10) as response:
        for line in response.read().decode().splitlines():
            match = re.match(r"(vllm:[a-z_]+)(?:\{(.*)\})? ([0-9.e+-]+)$", line)
            if match:
                bound = re.search(r'le="([^"]+)"', match.group(2) or "")
                key = (match.group(1), bound.group(1) if bound else "")
                totals[key] = totals.get(key, 0.0) + float(match.group(3))
    return totals


def histogram_quantile(before, after, name, q):
    buckets = sorted(
        (float(le.replace("+Inf", "inf")), after[(metric, le)] - before.get((metric, le), 0.0))
        for metric, le in after
        if metric == f"{name}_bucket"
    )
    if not buckets or buckets[-1][1] <= 0:
        return None
    rank, low, seen = q * buckets[-1][1], 0.0, 0.0
    for bound, count in buckets:
        if count >= rank:
            return (
                low
                if bound == float("inf")
                else low + (bound - low) * (rank - seen) / max(count - seen, 1e-9)
            )
        low, seen = bound, count
    return None


class Peak(threading.Thread):
    """压测期间每 0.5 秒看一次 KV cache 和排队，记最大值。"""

    def __init__(self, base):
        super().__init__(daemon=True)
        self.base = base
        self.kv = self.waiting = 0.0
        self.done = threading.Event()

    def run(self):
        while not self.done.wait(0.5):
            try:
                now = scrape(self.base)
            except OSError:
                continue
            self.kv = max(self.kv, now.get(("vllm:kv_cache_usage_perc", ""), 0.0))
            self.waiting = max(self.waiting, now.get(("vllm:num_requests_waiting", ""), 0.0))


def quantile(values, q):
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


def run_level(args, concurrency, rng):
    count = max(args.min_requests, 5 * concurrency)
    payloads = [body(args, rng) for _ in range(count)]  # 先生成好，不占压测时间
    before, peak = scrape(args.url), Peak(args.url)
    peak.start()
    started = time.monotonic()
    with concurrent.futures.ThreadPoolExecutor(concurrency) as pool:
        results = list(pool.map(lambda payload: send(args.url, payload), payloads))
    wall = time.monotonic() - started
    peak.done.set()
    after = scrape(args.url)
    good = [(seconds, usage) for seconds, usage in results if seconds is not None]
    errors = [detail for seconds, detail in results if seconds is None]
    if not good:
        return {"concurrency": concurrency, "errors": len(errors), "error": errors[0], "ok": False}
    latencies = [seconds for seconds, _ in good]
    rate = len(good) / wall
    preemptions = ("vllm:num_preemptions_total", "")
    p95 = quantile(latencies, 0.95)
    return {
        "concurrency": concurrency,
        "requests": count,
        "errors": len(errors),
        "p50_s": round(quantile(latencies, 0.5), 2),
        "p95_s": round(p95, 2),
        "ttft_p95_s": histogram_quantile(before, after, "vllm:time_to_first_token_seconds", 0.95),
        "images_per_s": round(rate, 2),
        "output_tokens_per_s": round(sum(usage["completion_tokens"] for _, usage in good) / wall),
        "prompt_tokens": round(sum(usage["prompt_tokens"] for _, usage in good) / len(good)),
        "kv_peak_percent": round(peak.kv * 100, 1),
        "waiting_peak": int(peak.waiting),
        "preemptions": int(after.get(preemptions, 0) - before.get(preemptions, 0)),
        "usd_per_1000_images": round(args.price / 3600 / rate * 1000, 3) if args.price else None,
        "ok": not errors and p95 <= args.sla,
    }


def row(level):
    if "p95_s" not in level:
        return f"| {level['concurrency']} | 全部失败：{level['error'][:80]} |"
    ttft = "-" if level["ttft_p95_s"] is None else f"{level['ttft_p95_s']:.2f}"
    cost = "-" if level["usd_per_1000_images"] is None else f"${level['usd_per_1000_images']:.3f}"
    cells = [level["concurrency"], level["p50_s"], level["p95_s"], ttft, level["images_per_s"]]
    cells += [
        level["output_tokens_per_s"],
        level["kv_peak_percent"],
        level["waiting_peak"],
        level["errors"],
        cost,
    ]
    return "| " + " | ".join(str(c) for c in cells) + f" | {'✅' if level['ok'] else '❌'} |"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--sla", type=float, default=10.0, help="端到端 P95 的目标（秒）")
    parser.add_argument("--megapixels", type=float, default=1.0)
    parser.add_argument("--output-tokens", type=int, default=200)
    parser.add_argument("--min-requests", type=int, default=20)
    parser.add_argument("--price", type=float, default=0.0, help="每个副本每小时的价格（美元），用来算成本")
    parser.add_argument("--levels", type=lambda text: [int(x) for x in text.split(",")], default=LEVELS)
    args = parser.parse_args()
    rng = random.Random(time.time_ns())  # 每次运行的图片都不同，重跑也不会命中缓存
    print(f"图片 {args.megapixels} MP，输出 {args.output_tokens} token，目标 P95 ≤ {args.sla} 秒", flush=True)
    run_level(args, 2, rng)  # 预热，不计入结果
    print(
        "| 并发 | P50 秒 | P95 秒 | 首token P95 | 图/秒 | token/秒 | KV峰值% | 排队峰值 | 失败 | 每千张图 | 达标 |"
    )
    print("|---|---|---|---|---|---|---|---|---|---|---|", flush=True)
    levels = []
    for concurrency in args.levels:
        level = run_level(args, concurrency, rng)
        levels.append(level)
        print(row(level), flush=True)
        if level.get("p95_s", float("inf")) > 1.5 * args.sla:
            break
    # 取第一次不达标之前的最后一级：偶然的抖动不会让结果偏大
    passed = []
    for level in levels:
        if not level["ok"]:
            break
        passed.append(level)
    if passed:
        best = passed[-1]
        print(
            f"\n单副本达标并发 C_sla = {best['concurrency']}（P95 {best['p95_s']} 秒，{best['images_per_s']} 图/秒）"
        )
        if len(passed) == len(levels):
            print("最高一级仍然达标，真实上限可能更高，可以用 --levels 加大并发")
    else:
        print("\n最低并发也没有达标")
    print("RESULT " + json.dumps({"args": vars(args), "levels": levels}, ensure_ascii=False))


if __name__ == "__main__":
    main()
