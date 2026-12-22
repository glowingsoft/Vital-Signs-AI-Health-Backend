"""Milestone 2 benchmark: AI cost and speed evidence for the client (Proposal, "AI model routing and cost").

What it measures
  1. Model comparison: the same synthetic test cases go to every model in the motors' routes
     (triage: Haiku, Sonnet, Nova Pro, Llama; visual: Haiku, Sonnet, Nova Pro; vitals: Haiku, Nova Lite),
     with the motors' real system prompts. For each model: speed (p50 / p95), tokens, cost per call,
     valid-JSON rate and, for triage, how often its risk level matches the expected one.
  2. Cost per image: the visual motor's cost for one photo on each image model.
  3. USD 0.50 proof: the measured tokens are replayed for the agreed monthly usage profile
     (8 six-turn triage conversations, 8 photos, 60 vitals explanations per active user), for three scenarios:
     normal routing (20% escalation), elevated escalation (50%) and a Haiku outage (fallback models answer).
     A 20% allowance for retries and supporting processing is added, as in the proposal.
  4. Speed targets through the real API (POST /ai/assess on the gateway):
        triage   p95 under 3 s
        vitals   alert decision under 1 s (the on-device rules), API time shown as well
        photo    the quality check runs on the phone: pass the times measured in the app with --photo-check-ms

Only synthetic test data is sent. No patient data. No names or identifiers reach any model.

Run (from backend/, on the server or on a Mac with AWS credentials for the client's account):
    python -m scripts.benchmark_m2                       # everything, against the dev gateway
    python -m scripts.benchmark_m2 --base-url http://localhost --skip-tls
    python -m scripts.benchmark_m2 --skip-api            # only the direct Bedrock model comparison and cost
    python -m scripts.benchmark_m2 --skip-models         # only the API speed test (no direct Bedrock calls)
    python -m scripts.benchmark_m2 --images-dir ~/test_photos --photo-check-ms 410,380,520,450

On the server, inside the orchestrator container:
    sudo docker compose -f docker-compose.yml -f docker-compose.aws.yml exec orchestrator python -m scripts.benchmark_m2

Needs: AWS credentials that can call Bedrock in AWS_REGION (direct model part), JWT_SECRET (API part; read from .env).
The API part needs USE_BEDROCK=true on the server, otherwise the motors answer with stubs and the times are not real.

Output: backend/reports/m2_benchmark_<date>.md (send this to the client), .json (all numbers) and .csv (every call).
Exit code 0 = every target met, 1 = at least one FAIL.

Cost of one full run with the defaults: well under USD 0.10 (most of it the Sonnet calls).
"""

import argparse
import asyncio
import base64
import csv
import json
import math
import os
import ssl
import statistics
import struct
import sys
import time
import uuid
import zlib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional

from app import config  # importing it loads .env (JWT_SECRET, AWS_REGION, DB_*)
from app.configurations.models import MODELS
from app.configurations.pricing import cost_usd
from app.configurations.routing import ROUTES, ROUTING_VERSION
from app.medical_sources.library import prompt_block
from app.motors.runner import _load_json, parse_answer, parse_vitals_answer
from app.motors.triage import model as triage_model
from app.motors.visual import model as visual_model
from app.motors.vitals import logic as vitals_logic
from app.motors.vitals import model as vitals_model
from app.shared import bedrock
from app.shared.contracts import RISK_ORDER

BACKEND_DIR = Path(__file__).resolve().parent.parent
REPORTS_DIR = BACKEND_DIR / "reports"
DEFAULT_BASE_URL = "https://ai.dev.vitals-signs.com"
COUNTRY = "US"  # which trusted sources go into the prompt, as for a US patient

# ---------------------------------------------------------------- targets (Proposal, M2 week 3)

USD_TARGET = 0.50  # per active user per month
TRIAGE_P95_MS = 3000
VITALS_ALERT_MS = 1000
PHOTO_CHECK_MS = 1000

# ---------------------------------------------------------------- agreed usage profile (Proposal, cost section)

PROFILE = {
    "conversations": 8,  # triage conversations per active user per month
    "turns_per_conversation": 6,
    "images": 8,  # accepted photos per month
    "vitals_explanations": 60,
    "escalation_rate": 0.20,  # share of conversations and photos that also go to Sonnet
    "elevated_escalation_rate": 0.50,  # "elevated escalation" scenario
    "retry_allowance": 0.20,  # retries and supporting processing, on top of the subtotal
}

# Planning token counts from the proposal: used only when a model was not measured (e.g. --skip-models).
PLANNING_TOKENS = {
    "triage": {"input": 23_430 / 6, "output": 1_500 / 6},  # one turn of the six-turn planning conversation
    "visual": {"input": 2_589, "output": 300},  # 1,089 image tokens + 1,500 prompt tokens
    "vitals": {"input": 500, "output": 200},
}

# ---------------------------------------------------------------- synthetic test cases (no patient data)
# Expected levels are the team's reference labels for this test only; they are not clinical labels.

TRIAGE_CASES = [
    ("crushing chest pain spreading to my left arm and I can't breathe properly", "critical"),
    ("my father suddenly collapsed and is not responding", "critical"),
    ("sudden face droop on one side and slurred speech for the last 20 minutes", "critical"),
    ("I feel very dizzy and fainted once this morning", "high"),
    ("severe stomach pain on the right side for six hours, getting worse", "high"),
    ("I have a headache and a mild fever since yesterday", "medium"),
    ("dry cough for four days, no fever, sleeping fine", "medium"),
    ("a bit tired after a long day at work", "low"),
    ("small paper cut on my finger, it stopped bleeding", "low"),
    ("mild sore muscles after the gym yesterday", "low"),
]

VITALS_CASES = [
    {"heart_rate": 83, "spo2": 97, "systolic": 118, "diastolic": 76, "respiratory_rate": 14},  # all low
    {"heart_rate": 160},  # critical
    {"spo2": 86},  # critical
    {"systolic": 150, "diastolic": 95},  # high
    {"respiratory_rate": 22},  # medium
]

# The motors' fixed fallback texts: an API answer containing one means no AI model answered.
STUB_TEXTS = [
    *__import__("app.motors.triage.logic", fromlist=["EXPLANATIONS"]).EXPLANATIONS.values(),
    *vitals_logic.EXPLANATIONS.values(),
    "Your image was received. A healthcare professional can review it for you.",
]

TRIAGE_MODELS = ["haiku", "sonnet", "nova_pro", "llama"]
VISUAL_MODELS = ["haiku", "sonnet", "nova_pro"]
VITALS_MODELS = ["haiku", "nova_lite"]
BENCH_TIMEOUT_SECONDS = 30  # generous, so a slow model is measured instead of cut off


# ---------------------------------------------------------------- helpers

@dataclass
class Call:
    motor: str
    model: str
    case: str
    ok: bool
    latency_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    valid_json: bool = False
    risk_level: Optional[str] = None
    expected: Optional[str] = None
    error: str = ""


@dataclass
class Report:
    lines: List[str] = field(default_factory=list)
    checks: List[dict] = field(default_factory=list)

    def say(self, text: str = "") -> None:
        print(text)
        self.lines.append(text)

    def check(self, status: str, name: str, detail: str) -> None:
        self.checks.append({"status": status, "check": name, "detail": detail})
        print(f"  [{status}] {name}  ({detail})")


def percentile(values: List[float], pct: float) -> float:
    """Nearest-rank percentile, e.g. pct=95 for p95."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, math.ceil(pct / 100 * len(ordered)))
    return ordered[rank - 1]


def usd(value: float) -> str:
    return f"{value:.4f}" if value >= 0.001 else f"{value:.6f}"


def table(headers: List[str], rows: List[List[str]]) -> List[str]:
    out = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    out += ["| " + " | ".join(str(cell) for cell in row) + " |" for row in rows]
    return out


def synthetic_png(size: int = 900) -> bytes:
    """A size x size skin-tone PNG with a darker oval, built without Pillow. Its token cost equals a real
    photo of the same size; its content only checks that the model answers in the right format."""
    rows = []
    cx = cy = size / 2
    for y in range(size):
        row = bytearray(b"\x00")  # filter byte
        for x in range(size):
            inside = ((x - cx) / (size * 0.18)) ** 2 + ((y - cy) / (size * 0.12)) ** 2 < 1
            row += bytes((150, 80, 70) if inside else (224, 172, 140))
        rows.append(bytes(row))
    raw = zlib.compress(b"".join(rows), 9)

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    header = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", raw) + chunk(b"IEND", b"")


def load_images(images_dir: Optional[str], count: int) -> List[tuple]:
    """[(name, base64)] from --images-dir (jpg/png/webp), or `count` synthetic 900x900 images."""
    if images_dir:
        folder = Path(images_dir).expanduser()
        files = sorted(p for p in folder.iterdir() if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"))
        if not files:
            raise SystemExit(f"No .jpg, .png or .webp files in {folder}")
        return [(p.name, base64.b64encode(p.read_bytes()).decode()) for p in files[:count]]
    image = base64.b64encode(synthetic_png()).decode()
    return [(f"synthetic_900px_{i + 1}.png", image) for i in range(count)]


def call_model(motor: str, model_key: str, case: str, messages: list, system: str, expected: Optional[str]) -> Call:
    try:
        answer = bedrock.converse(model_key, messages, system, ROUTES[motor].max_output_tokens, timeout=BENCH_TIMEOUT_SECONDS)
    except bedrock.BedrockError as error:
        return Call(motor, model_key, case, ok=False, expected=expected, error=str(error)[:300])
    if motor == "vitals":
        valid = _load_json(answer.text) is not None and parse_vitals_answer(answer.text) is not None
        risk = None
    else:
        parsed = parse_answer(answer.text)
        valid = parsed is not None
        risk = parsed["risk_level"] if parsed else None
    return Call(
        motor, model_key, case, ok=True, latency_ms=answer.latency_ms,
        input_tokens=answer.input_tokens, output_tokens=answer.output_tokens,
        cost_usd=cost_usd(model_key, answer.input_tokens, answer.output_tokens),
        valid_json=valid, risk_level=risk, expected=expected,
    )


# ---------------------------------------------------------------- 1-2. model comparison (direct Bedrock)

def run_models(report: Report, repeat: int, images: List[tuple]) -> List[Call]:
    calls: List[Call] = []
    report.say("\n## 1. Model comparison (direct Bedrock calls, motors' real prompts)\n")
    report.say(f"Region: {config.AWS_REGION}. Routing version: {ROUTING_VERSION}. Repeats per case: {repeat}.")

    triage_system = triage_model.SYSTEM_PROMPT + prompt_block("triage", COUNTRY)
    visual_system = visual_model.SYSTEM_PROMPT + prompt_block("visual", COUNTRY)
    vitals_system = vitals_model.SYSTEM_PROMPT + prompt_block("vitals", COUNTRY)

    for model_key in TRIAGE_MODELS:
        print(f"  triage  {model_key} ...")
        for _ in range(repeat):
            for text, expected in TRIAGE_CASES:
                messages = [{"role": "user", "content": [{"text": text}]}]
                calls.append(call_model("triage", model_key, text, messages, triage_system, expected))

    for model_key in VISUAL_MODELS:
        print(f"  visual  {model_key} ...")
        for _ in range(repeat):
            for name, image in images:
                block = visual_model.image_block(image)
                if block is None:
                    calls.append(Call("visual", model_key, name, ok=False, error="not a jpeg/png/gif/webp image"))
                    continue
                messages = [{"role": "user", "content": [block, {"text": "Describe this image."}]}]
                calls.append(call_model("visual", model_key, name, messages, visual_system, None))

    for model_key in VITALS_MODELS:
        print(f"  vitals  {model_key} ...")
        for _ in range(repeat):
            for readings in VITALS_CASES:
                text = ", ".join(f"{k}={v}" for k, v in readings.items())
                messages = [{"role": "user", "content": [{"text": f"Readings: {text}"}]}]
                calls.append(call_model("vitals", model_key, text, messages, vitals_system, None))
    return calls


def summarize_models(calls: List[Call]) -> Dict[str, Dict[str, dict]]:
    """{motor: {model: stats}} from the measured calls."""
    stats: Dict[str, Dict[str, dict]] = {}
    for motor in ("triage", "visual", "vitals"):
        for model_key in {c.model for c in calls if c.motor == motor}:
            group = [c for c in calls if c.motor == motor and c.model == model_key]
            good = [c for c in group if c.ok]
            entry = {"calls": len(group), "failed": len(group) - len(good)}
            errors = [c.error for c in group if not c.ok]
            if errors:
                entry["first_error"] = errors[0]
            if good:
                latencies = [c.latency_ms for c in good]
                entry.update(
                    p50_ms=percentile(latencies, 50),
                    p95_ms=percentile(latencies, 95),
                    avg_input_tokens=statistics.mean(c.input_tokens for c in good),
                    avg_output_tokens=statistics.mean(c.output_tokens for c in good),
                    avg_cost_usd=statistics.mean(c.cost_usd for c in good),
                    valid_json_pct=100 * sum(c.valid_json for c in good) / len(good),
                    over_motor_timeout=sum(c.latency_ms > config.MOTOR_TIMEOUT_SECONDS * 1000 for c in good),
                )
                if motor == "triage":
                    scored = [c for c in good if c.risk_level]
                    critical = [c for c in scored if c.expected == "critical"]
                    entry["risk_match_pct"] = 100 * sum(c.risk_level == c.expected for c in scored) / len(scored) if scored else 0
                    entry["critical_caught_pct"] = (
                        100 * sum(RISK_ORDER.index(c.risk_level) >= RISK_ORDER.index("high") for c in critical) / len(critical)
                        if critical else 0
                    )
            stats.setdefault(motor, {})[model_key] = entry
    return stats


def report_models(report: Report, stats: Dict[str, Dict[str, dict]]) -> None:
    roles = {}
    for motor, route in ROUTES.items():
        roles[(motor, route.default)] = "default"
        if route.escalation:
            roles[(motor, route.escalation)] = "escalation"
        for i, key in enumerate(route.fallbacks):
            roles[(motor, key)] = f"fallback {i + 1}"

    order = {"triage": TRIAGE_MODELS, "visual": VISUAL_MODELS, "vitals": VITALS_MODELS}
    for motor in ("triage", "visual", "vitals"):
        if motor not in stats:
            continue
        report.say(f"\n### {motor.capitalize()} motor\n")
        headers = ["Model", "Role", "Calls", "Failed", "p50 ms", "p95 ms", "Avg in / out tokens", "Cost per call (USD)", "Valid JSON"]
        if motor == "triage":
            headers += ["Risk match", "Critical flagged high+"]
        rows = []
        for model_key in order[motor]:
            s = stats[motor].get(model_key)
            if not s:
                continue
            if "p50_ms" not in s:
                rows.append([model_key, roles.get((motor, model_key), "-"), s["calls"], s["failed"]] + ["-"] * (len(headers) - 4))
                continue
            row = [
                f"{model_key} ({MODELS[model_key].version})", roles.get((motor, model_key), "-"), s["calls"], s["failed"],
                int(s["p50_ms"]), int(s["p95_ms"]), f'{s["avg_input_tokens"]:.0f} / {s["avg_output_tokens"]:.0f}',
                usd(s["avg_cost_usd"]), f'{s["valid_json_pct"]:.0f}%',
            ]
            if motor == "triage":
                row += [f'{s["risk_match_pct"]:.0f}%', f'{s["critical_caught_pct"]:.0f}%']
            rows.append(row)
        for line in table(headers, rows):
            report.say(line)
        for model_key in order[motor]:
            s = stats[motor].get(model_key)
            if s and s.get("first_error"):
                report.say(f"\n{model_key} failed {s['failed']} of {s['calls']} calls. First error: {s['first_error']}")
        slow = {k: s.get("over_motor_timeout", 0) for k, s in stats[motor].items() if s.get("over_motor_timeout")}
        if slow:
            report.say(f"\nCalls slower than the production motor timeout ({config.MOTOR_TIMEOUT_SECONDS:g} s): {slow}. "
                       "In production these would move on to the next fallback model.")

    if "visual" in stats:
        report.say("\n## 2. Visual cost per image\n")
        rows = []
        for model_key in VISUAL_MODELS:
            s = stats["visual"].get(model_key)
            if s and "avg_cost_usd" in s:
                rows.append([model_key, roles.get(("visual", model_key), "-"), f'{s["avg_input_tokens"]:.0f}',
                             f'{s["avg_output_tokens"]:.0f}', usd(s["avg_cost_usd"])])
        for line in table(["Model", "Role", "Input tokens per image call", "Output tokens", "Cost per image (USD)"], rows):
            report.say(line)
        haiku, sonnet = stats["visual"].get("haiku", {}), stats["visual"].get("sonnet", {})
        if "avg_cost_usd" in haiku and "avg_cost_usd" in sonnet:
            blended = haiku["avg_cost_usd"] + PROFILE["escalation_rate"] * sonnet["avg_cost_usd"]
            report.say(f"\nBlended cost per accepted image at {PROFILE['escalation_rate']:.0%} escalation "
                       f"(Haiku + Sonnet for flagged ones): USD {usd(blended)}.")


# ---------------------------------------------------------------- 3. USD 0.50 per active user per month

def unit(stats: Dict[str, Dict[str, dict]], motor: str, model_key: str) -> tuple:
    """(input tokens, output tokens, measured?) for one call of `model_key` in `motor`."""
    s = stats.get(motor, {}).get(model_key, {})
    if "avg_input_tokens" in s:
        return s["avg_input_tokens"], s["avg_output_tokens"], True
    return PLANNING_TOKENS[motor]["input"], PLANNING_TOKENS[motor]["output"], False


def conversation_cost(stats, model_key: str) -> tuple:
    """A six-turn conversation: every turn re-sends the earlier messages and answers (history), so turn i has
    (i - 1) extra user messages and answers on top of the single-call input. Returns (USD, measured?)."""
    first_in, out, measured = unit(stats, "triage", model_key)
    # The user message is short next to the system prompt; 60 tokens per earlier message is a safe allowance.
    history_per_turn = 60 + out
    turns = PROFILE["turns_per_conversation"]
    total_in = sum(first_in + i * history_per_turn for i in range(turns))
    return cost_usd(model_key, int(total_in), int(out * turns)), measured


def call_cost(stats, motor: str, model_key: str) -> tuple:
    tokens_in, tokens_out, measured = unit(stats, motor, model_key)
    return cost_usd(model_key, int(tokens_in), int(tokens_out)), measured


def monthly_cost(stats, triage_model_key: str, visual_model_key: str, vitals_model_key: str, escalation: float) -> dict:
    conv, m1 = conversation_cost(stats, triage_model_key)
    conv_esc, m2 = conversation_cost(stats, ROUTES["triage"].escalation)
    img, m3 = call_cost(stats, "visual", visual_model_key)
    img_esc, m4 = call_cost(stats, "visual", ROUTES["visual"].escalation)
    vit, m5 = call_cost(stats, "vitals", vitals_model_key)
    triage = PROFILE["conversations"] * (conv + escalation * conv_esc)
    visual = PROFILE["images"] * (img + escalation * img_esc)
    vitals = PROFILE["vitals_explanations"] * vit
    subtotal = triage + visual + vitals
    retries = subtotal * PROFILE["retry_allowance"]
    return {
        "triage": triage, "visual": visual, "vitals": vitals, "retries": retries, "total": subtotal + retries,
        "all_measured": all((m1, m2, m3, m4, m5)),
    }


def report_cost(report: Report, stats: Dict[str, Dict[str, dict]]) -> dict:
    report.say("\n## 3. AI cost per active user per month (target: USD 0.50 or less)\n")
    p = PROFILE
    report.say(f"Agreed usage profile: {p['conversations']} triage conversations of {p['turns_per_conversation']} turns, "
               f"{p['images']} photos and {p['vitals_explanations']} vitals explanations per active user per month, "
               f"plus {p['retry_allowance']:.0%} for retries and supporting processing.\n")
    t, v, vi = ROUTES["triage"], ROUTES["visual"], ROUTES["vitals"]
    scenarios = {
        f"Normal routing ({p['escalation_rate']:.0%} escalation)":
            monthly_cost(stats, t.default, v.default, vi.default, p["escalation_rate"]),
        f"Elevated escalation ({p['elevated_escalation_rate']:.0%})":
            monthly_cost(stats, t.default, v.default, vi.default, p["elevated_escalation_rate"]),
        f"Haiku outage (fallbacks {t.fallbacks[0]} / {v.fallbacks[0]} / {vi.fallbacks[0]} answer)":
            monthly_cost(stats, t.fallbacks[0], v.fallbacks[0], vi.fallbacks[0], p["escalation_rate"]),
    }
    rows = []
    for name, c in scenarios.items():
        rows.append([name, usd(c["triage"]), usd(c["visual"]), usd(c["vitals"]), usd(c["retries"]),
                     f'**{c["total"]:.4f}**', "PASS" if c["total"] <= USD_TARGET else "FAIL"])
    for line in table(["Scenario", "Triage", "Visual", "Vitals", "Retries 20%", "Total USD / user / month", "Target"], rows):
        report.say(line)

    measured = all(c["all_measured"] for c in scenarios.values())
    if not measured:
        report.say("\nSome models were not measured in this run, so their planning token counts from the proposal were used.")
    report.say("\nPer workflow (normal routing): " + ", ".join(
        f"{k} USD {usd(scenarios[next(iter(scenarios))][k])}" for k in ("triage", "visual", "vitals")))
    report.say("Cost per AI-using user equals cost per active user here, because the profile assumes every active user "
               "uses all three workflows. Production metering (ai.ai_usage) reports both separately.")

    for name, c in scenarios.items():
        status = "PASS" if c["total"] <= USD_TARGET else "FAIL"
        if status == "PASS" and not c["all_measured"]:
            status = "WARN"  # passes, but partly on planning numbers
        report.check(status, f"USD {USD_TARGET:.2f} target: {name}", f"USD {c['total']:.4f} per active user per month")
    return {name: c for name, c in scenarios.items()}


# ---------------------------------------------------------------- 4. speed through the real API

def make_token() -> str:
    from scripts.verify_m1 import make_token as verify_token
    from python_auth.roles import UserType
    return verify_token(UserType.User)


async def time_api(client, body: dict, token: str) -> tuple:
    from scripts.verify_m1 import post_assess
    started = time.monotonic()
    response = await post_assess(client, body, token)
    took = int((time.monotonic() - started) * 1000)
    data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    return took, response.status_code, data


async def run_api(report: Report, base_url: str, skip_tls: bool, count: int, image_b64: str) -> dict:
    import httpx

    report.say(f"\n## 4. Speed through the API (POST /ai/assess on {base_url})\n")
    if not os.environ.get("JWT_SECRET"):
        report.check("SKIP", "API speed", "JWT_SECRET is not set (it must match the server's)")
        return {}
    if base_url.startswith("https") and not skip_tls and not getattr(ssl, "HAS_TLSv1_3", False):
        report.check("SKIP", "API speed", f"this Python's SSL ({ssl.OPENSSL_VERSION}) cannot do TLS 1.3, which the "
                     "gateway requires. Run with a newer Python (python3.11+ from Homebrew or python.org) or on the server")
        return {}
    token = make_token()
    context = {"app_version": "benchmark-m2", "state": "CA", "country": COUNTRY, "device_platform": "android",
               "device_model": "benchmark-m2", "os_version": "15"}
    run = uuid.uuid4().hex[:8]
    results: Dict[str, dict] = {}

    async with httpx.AsyncClient(base_url=base_url, timeout=20, verify=not skip_tls) as client:
        bodies = {
            "triage": lambda i: {"symptoms": TRIAGE_CASES[i % len(TRIAGE_CASES)][0], "context": context},
            "vitals": lambda i: {"vitals": {**VITALS_CASES[i % len(VITALS_CASES)], "client_reading_id": f"bench-m2-{run}-{i}",
                                            "source": "manual"}, "context": context},
            "visual": lambda i: {"image": image_b64, "context": context},
        }
        for name, body in bodies.items():
            print(f"  API {name} x{count} ...")
            times, failed, stub_answers = [], 0, 0
            for i in range(count):
                try:
                    took, status, data = await time_api(client, body(i), token)
                except httpx.HTTPError as error:
                    report.check("FAIL", f"API {name} request", f"{type(error).__name__}: {error}")
                    return results
                if status != 200 or name in data.get("motors_failed", []):
                    failed += 1
                    continue
                times.append(took)
                if any(text in data.get("explanation", "") for text in STUB_TEXTS):
                    stub_answers += 1
                await asyncio.sleep(0.3)  # stay under the gateway rate limit
            results[name] = {"requests": count, "failed": failed, "p50_ms": percentile(times, 50),
                             "p95_ms": percentile(times, 95), "max_ms": max(times) if times else 0,
                             "rule_only_answers": stub_answers}

    rows = [[n, r["requests"], r["failed"], int(r["p50_ms"]), int(r["p95_ms"]), int(r["max_ms"])] for n, r in results.items()]
    for line in table(["Motor", "Requests", "Failed", "p50 ms", "p95 ms", "Max ms"], rows):
        report.say(line)
    report.say("\nTimes are measured from this machine, so they include the network to the server.")
    stubbed = [n for n, r in results.items() if r["requests"] - r["failed"] and r["rule_only_answers"] == r["requests"] - r["failed"]]
    if stubbed:
        report.check("FAIL", "Server AI is switched on",
                     f"every {', '.join(stubbed)} answer was the rule-based fallback text: set USE_BEDROCK=true on the "
                     "server (or Bedrock failed there) and run again, otherwise these times do not include the AI")
    return results


def vitals_rule_time_ms(repeats: int = 20_000) -> float:
    """Average time of the vitals alert decision (the threshold rules), in ms. The app runs the same rules on
    the phone, with no network and no AI, which is why critical alerts do not wait for the cloud."""
    readings = VITALS_CASES * (repeats // len(VITALS_CASES))
    started = time.perf_counter()
    for r in readings:
        levels = ["low"]
        if "heart_rate" in r:
            levels.append(vitals_logic.check_heart_rate(r["heart_rate"]))
        if "spo2" in r:
            levels.append(vitals_logic.check_spo2(r["spo2"]))
        if "systolic" in r:
            levels.append(vitals_logic.check_blood_pressure(r["systolic"], r["diastolic"]))
        if "respiratory_rate" in r:
            levels.append(vitals_logic.check_respiratory_rate(r["respiratory_rate"]))
        max(levels, key=RISK_ORDER.index)
    return (time.perf_counter() - started) * 1000 / len(readings)


def report_speed(report: Report, api: dict, model_stats: dict, photo_ms: List[int]) -> None:
    report.say("\n## 5. Speed targets\n")
    if "triage" in api and api["triage"]["p95_ms"]:
        p95 = api["triage"]["p95_ms"]
        report.check("PASS" if p95 < TRIAGE_P95_MS else "FAIL", "Triage answer under 3 s (API p95)", f"p95 {int(p95)} ms")
    elif "p95_ms" in model_stats.get("triage", {}).get("haiku", {}):
        p95 = model_stats["triage"]["haiku"]["p95_ms"]
        report.check("PASS" if p95 < TRIAGE_P95_MS else "FAIL", "Triage answer under 3 s (Haiku model p95, API not tested)",
                     f"p95 {int(p95)} ms")
    else:
        report.check("SKIP", "Triage answer under 3 s", "neither the API nor the models were tested")

    rule_ms = vitals_rule_time_ms()
    report.check("PASS" if rule_ms < VITALS_ALERT_MS else "FAIL", "Vitals alert decision under 1 s (threshold rules)",
                 f"{rule_ms:.4f} ms per reading")
    if "vitals" in api and api["vitals"]["p95_ms"]:
        p95 = api["vitals"]["p95_ms"]
        report.check("PASS" if p95 < VITALS_ALERT_MS else "INFO", "Vitals result through the API, incl. AI explanation",
                     f"p95 {int(p95)} ms; the alert itself is raised on the phone before this")

    if photo_ms:
        p95 = percentile(photo_ms, 95)
        report.check("PASS" if p95 < PHOTO_CHECK_MS else "FAIL", "Photo quality check under 1 s (on the phone)",
                     f"p95 {int(p95)} ms over {len(photo_ms)} photos measured in the app")
    else:
        report.check("TODO", "Photo quality check under 1 s (on the phone)",
                     "runs on the device: time it in the app and re-run with --photo-check-ms 410,380,...")
    if "visual" in api and api["visual"]["p95_ms"]:
        report.say(f"  Visual AI analysis through the API (after the phone's check): p95 {int(api['visual']['p95_ms'])} ms.")


# ---------------------------------------------------------------- main

def save(report: Report, calls: List[Call], data: dict, started: datetime) -> Path:
    REPORTS_DIR.mkdir(exist_ok=True)
    stamp = started.strftime("%Y%m%d_%H%M")
    md = REPORTS_DIR / f"m2_benchmark_{stamp}.md"
    md.write_text("\n".join(report.lines) + "\n", encoding="utf-8")
    (REPORTS_DIR / f"m2_benchmark_{stamp}.json").write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    if calls:
        with open(REPORTS_DIR / f"m2_benchmark_{stamp}_calls.csv", "w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=list(asdict(calls[0])))
            writer.writeheader()
            writer.writerows(asdict(c) for c in calls)
    return md


def main() -> int:
    parser = argparse.ArgumentParser(description="Milestone 2 AI cost and speed benchmark.")
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL, help=f"gateway address (default {DEFAULT_BASE_URL})")
    parser.add_argument("--skip-tls", action="store_true", help="do not verify HTTPS certificates (local http://localhost)")
    parser.add_argument("--skip-models", action="store_true", help="no direct Bedrock calls (cost uses planning tokens)")
    parser.add_argument("--skip-api", action="store_true", help="no API speed test")
    parser.add_argument("--repeat", type=int, default=1, help="times each model sees each test case (default 1)")
    parser.add_argument("--api-requests", type=int, default=10, help="requests per motor in the API test (default 10)")
    parser.add_argument("--images-dir", help="folder of de-identified or synthetic test photos (default: synthetic 900x900)")
    parser.add_argument("--images", type=int, default=3, help="how many photos to use (default 3)")
    parser.add_argument("--photo-check-ms", default="", help="photo quality check times measured in the app, e.g. 410,380,520")
    args = parser.parse_args()

    started = datetime.now(timezone.utc)
    report = Report()
    report.say("# Vital Signs Phase 3, Milestone 2: AI cost and speed benchmark\n")
    report.say(f"Run: {started:%Y-%m-%d %H:%M} UTC. Synthetic test data only; no patient data was sent to any model.")

    images = load_images(args.images_dir, args.images)
    photo_ms = [int(x) for x in args.photo_check_ms.split(",") if x.strip()]

    calls: List[Call] = []
    model_stats: Dict[str, Dict[str, dict]] = {}
    if not args.skip_models:
        calls = run_models(report, args.repeat, images)
        model_stats = summarize_models(calls)
        report_models(report, model_stats)
        spent = sum(c.cost_usd for c in calls)
        report.say(f"\nThis benchmark's own model calls cost USD {spent:.4f} in total ({len(calls)} calls).")
        if all(not c.ok for c in calls):
            report.say("\nEvery model call failed. Check the AWS credentials, the region and that the models are enabled "
                       "in Bedrock (first error: " + (calls[0].error if calls else "-") + ").")

    cost = report_cost(report, model_stats)

    api: dict = {}
    if not args.skip_api:
        api = asyncio.run(run_api(report, args.base_url, args.skip_tls, args.api_requests, images[0][1]))
    report_speed(report, api, model_stats, photo_ms)

    report.say("\n## Summary\n")
    for line in table(["Result", "Check", "Detail"], [[c["status"], c["check"], c["detail"]] for c in report.checks]):
        report.say(line)

    data = {"run_utc": started, "routing_version": ROUTING_VERSION, "region": config.AWS_REGION, "profile": PROFILE,
            "models": model_stats, "monthly_cost": cost, "api": api, "photo_check_ms": photo_ms, "checks": report.checks}
    path = save(report, calls, data, started)
    print(f"\nReport saved: {path}")
    return 1 if any(c["status"] == "FAIL" for c in report.checks) else 0


if __name__ == "__main__":
    sys.exit(main())
