"""Cloudflare Workers Cron (har 10 daqiqa) orqali Render keep-alive ping sozlash skripti."""

import json
import os
import sys

import requests

from config_utils import load_dotenv_file

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")
CLOUDFLARE_ENV_FILE = os.path.expanduser("~/.cloudflare_env")
CF_API_BASE = "https://api.cloudflare.com/client/v4"


def _build_worker_js(target_health_url: str) -> str:
    return f"""
const TARGET_URL = {json.dumps(target_health_url)};

async function pingTarget() {{
  const res = await fetch(TARGET_URL, {{
    method: "GET",
    headers: {{ "User-Agent": "Cloudflare-KeepAlive/1.0" }}
  }});
  return {{ status: res.status, ok: res.ok }};
}}

export default {{
  async fetch(request) {{
    const url = new URL(request.url);
    if (url.searchParams.get("ping") === "1") {{
      const result = await pingTarget();
      return new Response(JSON.stringify({{ worker: "ok", target: TARGET_URL, ...result }}), {{
        status: result.ok ? 200 : 502,
        headers: {{ "Content-Type": "application/json" }}
      }});
    }}
    return new Response(JSON.stringify({{ status: "active", cron: "*/10 * * * *", target: TARGET_URL }}), {{
      status: 200,
      headers: {{ "Content-Type": "application/json" }}
    }});
  }},
  async scheduled(event, env, ctx) {{
    ctx.waitUntil(
      pingTarget()
        .then((res) => console.log("Keep-alive ping:", res.status))
        .catch((err) => console.error("Keep-alive error:", err.message))
    );
  }}
}};
""".strip() + "\n"


def setup_cloudflare_keepalive(script_name: str = "userbot-agent-2-keepalive", cron: str = "*/10 * * * *") -> int:
    load_dotenv_file(ENV_FILE)
    load_dotenv_file(CLOUDFLARE_ENV_FILE)

    account_id = os.environ.get("CLOUDFLARE_ACCOUNT_ID", "").strip()
    api_token = os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()
    subdomain = os.environ.get("CLOUDFLARE_SUBDOMAIN", "").strip()
    external_url = os.environ.get("RENDER_EXTERNAL_URL", "").strip()

    if not account_id or not api_token:
        print("❌ CLOUDFLARE_ACCOUNT_ID yoki CLOUDFLARE_API_TOKEN topilmadi.", file=sys.stderr)
        return 1
    if not external_url:
        print("❌ RENDER_EXTERNAL_URL topilmadi.", file=sys.stderr)
        return 1

    target_health_url = external_url.rstrip("/") + "/health"
    headers = {"Authorization": f"Bearer {api_token}"}

    worker_js = _build_worker_js(target_health_url)
    metadata = {
        "main_module": "worker.js",
        "compatibility_date": "2024-11-01",
    }
    files = {
        "metadata": (None, json.dumps(metadata), "application/json"),
        "worker.js": ("worker.js", worker_js, "application/javascript+module"),
    }

    upload_url = f"{CF_API_BASE}/accounts/{account_id}/workers/scripts/{script_name}"
    r_up = requests.put(upload_url, headers=headers, files=files, timeout=25)
    if r_up.status_code not in (200, 201) or not r_up.json().get("success"):
        print(f"❌ Worker yuklash xatosi ({r_up.status_code}): {r_up.text}", file=sys.stderr)
        return 1
    print(f"✅ Cloudflare Worker yuklandi: {script_name}")

    sub_url = f"{CF_API_BASE}/accounts/{account_id}/workers/scripts/{script_name}/subdomain"
    r_sub = requests.post(
        sub_url,
        headers={**headers, "Content-Type": "application/json"},
        json={"enabled": True},
        timeout=20,
    )
    if r_sub.status_code not in (200, 201) or not r_sub.json().get("success"):
        print(f"⚠️ Subdomain yoqish ogohlantirishi ({r_sub.status_code}): {r_sub.text}")
    else:
        print("🌐 Worker subdomain yoqildi.")

    sched_url = f"{CF_API_BASE}/accounts/{account_id}/workers/scripts/{script_name}/schedules"
    r_sched = requests.put(
        sched_url,
        headers={**headers, "Content-Type": "application/json"},
        json=[{"cron": cron}],
        timeout=20,
    )
    if r_sched.status_code not in (200, 201) or not r_sched.json().get("success"):
        print(f"❌ Cron jadval o'rnatish xatosi ({r_sched.status_code}): {r_sched.text}", file=sys.stderr)
        return 1
    print(f"⏰ Cron o'rnatildi: {cron} -> {target_health_url}")

    if subdomain:
        worker_url = f"https://{script_name}.{subdomain}.workers.dev"
        print(f"🔗 Worker manzili: {worker_url}")
        r_test = requests.get(f"{worker_url}?ping=1", timeout=25)
        print(f"🩺 Jonli ping testi ({r_test.status_code}): {r_test.text}")
        if r_test.status_code != 200:
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(setup_cloudflare_keepalive())
