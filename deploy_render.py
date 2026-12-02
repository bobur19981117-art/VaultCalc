"""Render.com API orqali Userbot Agent 2 servisini yaratish va deploy qilish skripti."""

import argparse
import json
import os
import sys
import time

import requests

from config_utils import load_config, load_dotenv_file, upsert_env_var

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(BASE_DIR, ".env")
CONFIG_FILE = os.path.join(BASE_DIR, "allowed_contacts.json")
SESSION_SECRET_FILE = os.path.join(BASE_DIR, "session_secret.txt")
RENDER_API_BASE = "https://api.render.com/v1"


def _render_headers(api_key: str) -> dict:
    return {
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


def _get_owner_id(headers: dict) -> str:
    resp = requests.get(f"{RENDER_API_BASE}/owners", headers=headers, timeout=20)
    resp.raise_for_status()
    owners = resp.json()
    if not owners:
        raise RuntimeError("Render hisobida workspace/owner topilmadi.")
    first = owners[0]
    owner = first.get("owner", first)
    return owner["id"]


def _find_service(headers: dict, name: str):
    resp = requests.get(f"{RENDER_API_BASE}/services?limit=50", headers=headers, timeout=20)
    resp.raise_for_status()
    for item in resp.json():
        srv = item.get("service", item)
        if srv.get("name") == name:
            return srv
    return None


def _merge_remote_allowed_config(headers: dict, service_id: str, album_target: str) -> None:
    """Render'dagi mavjud ALLOWED_CONTACTS_JSON ni lokal fayl bilan birlashtirib yo'qotilishining oldini oladi."""
    r = requests.get(f"{RENDER_API_BASE}/services/{service_id}/env-vars", headers=headers, timeout=15)
    if r.status_code != 200:
        return
    remote_raw = None
    for item in r.json():
        ev = item.get("envVar", item)
        if ev.get("key") == "ALLOWED_CONTACTS_JSON":
            remote_raw = ev.get("value")
            break
    if not remote_raw:
        return
    try:
        remote_cfg = json.loads(remote_raw)
    except Exception:
        return
    if not isinstance(remote_cfg, dict):
        return

    from config_utils import find_allowed_entry, save_config

    local_cfg = load_config(CONFIG_FILE, album_target)
    remote_users = (remote_cfg.get("album_settings") or {}).get("allowed_users") or []
    local_users = local_cfg["album_settings"].setdefault("allowed_users", [])
    for entry in remote_users:
        if not find_allowed_entry(local_users, user_id=entry.get("id"), username=entry.get("username")):
            local_users.append(entry)
    if isinstance(remote_cfg.get("stats"), dict):
        local_cfg["stats"] = remote_cfg["stats"]
    save_config(CONFIG_FILE, local_cfg)


def _build_env_vars(external_url: str = "", service_id: str = "") -> list:
    api_id = os.environ.get("TELEGRAM_API_ID", "").strip()
    api_hash = os.environ.get("TELEGRAM_API_HASH", "").strip()
    render_key = os.environ.get("RENDER_API_KEY", "").strip()
    session_str = os.environ.get("TELEGRAM_STRING_SESSION", "").strip()
    if not session_str and os.path.exists(SESSION_SECRET_FILE):
        with open(SESSION_SECRET_FILE, "r", encoding="utf-8") as f:
            session_str = f.read().strip()

    if not api_id or not api_hash:
        raise RuntimeError("TELEGRAM_API_ID va TELEGRAM_API_HASH .env da bo'lishi kerak.")
    if not session_str:
        raise RuntimeError(
            "TELEGRAM_STRING_SESSION bo'sh! Avval 'python3 generate_session.py' ni ishga tushiring."
        )

    album_target = (
        os.environ.get("ALBUM_CHANNEL_ID", "").strip()
        or os.environ.get("ALBUM_TARGET", "").strip()
    )
    if not album_target:
        raise RuntimeError("ALBUM_TARGET yoki ALBUM_CHANNEL_ID .env da ko'rsatilmagan.")

    env_vars = [
        {"key": "PYTHON_VERSION", "value": "3.11.11"},
        {"key": "TELEGRAM_API_ID", "value": api_id},
        {"key": "TELEGRAM_API_HASH", "value": api_hash},
        {"key": "TELEGRAM_STRING_SESSION", "value": session_str},
        {"key": "ALBUM_TARGET", "value": album_target},
    ]

    if render_key:
        env_vars.append({"key": "RENDER_API_KEY", "value": render_key})
    if service_id:
        env_vars.append({"key": "RENDER_SERVICE_ID", "value": service_id})

    if os.path.exists(CONFIG_FILE):
        cfg = load_config(CONFIG_FILE, album_target)
        env_vars.append(
            {
                "key": "ALLOWED_CONTACTS_JSON",
                "value": json.dumps(cfg, ensure_ascii=False),
            }
        )

    if external_url:
        env_vars.append({"key": "RENDER_EXTERNAL_URL", "value": external_url})

    return env_vars


def _extract_service_url(service_obj: dict) -> str:
    details = service_obj.get("serviceDetails") or {}
    return details.get("url") or ""


def deploy_to_render(service_name: str, repo_url: str, branch: str, region: str, wait_deploy: bool) -> int:
    load_dotenv_file(ENV_FILE)
    render_key = os.environ.get("RENDER_API_KEY", "").strip()
    if not render_key:
        raise RuntimeError("RENDER_API_KEY .env da ko'rsatilmagan.")

    headers = _render_headers(render_key)
    owner_id = _get_owner_id(headers)
    existing = _find_service(headers, service_name)

    if existing is None:
        env_vars = _build_env_vars()
        payload = {
            "type": "web_service",
            "name": service_name,
            "ownerId": owner_id,
            "repo": repo_url,
            "branch": branch,
            "autoDeploy": "yes",
            "envVars": env_vars,
            "serviceDetails": {
                "runtime": "python",
                "plan": "free",
                "region": region,
                "healthCheckPath": "/health",
                "envSpecificDetails": {
                    "buildCommand": "pip install -r requirements.txt",
                    "startCommand": "python main.py",
                },
            },
        }
        print(f"🚀 Render'da yangi servis yaratilmoqda: {service_name} ({branch})...")
        resp = requests.post(f"{RENDER_API_BASE}/services", headers=headers, json=payload, timeout=30)
        if resp.status_code not in (200, 201):
            print(f"❌ Servis yaratish xatosi ({resp.status_code}): {resp.text}", file=sys.stderr)
            return 1
        data = resp.json()
        srv = data.get("service", data)
        deploy_info = data.get("deploy") or {}
        service_id = srv["id"]
        service_url = _extract_service_url(srv)
        print(f"✅ Servis yaratildi: {service_id} -> {service_url}")

        if service_url:
            upsert_env_var(ENV_FILE, "RENDER_EXTERNAL_URL", service_url)
            env_vars = _build_env_vars(external_url=service_url, service_id=service_id)
            requests.put(
                f"{RENDER_API_BASE}/services/{service_id}/env-vars",
                headers=headers,
                json=env_vars,
                timeout=20,
            )
    else:
        service_id = existing["id"]
        service_url = _extract_service_url(existing)
        print(f"♻️ Mavjud servis yangilanmoqda: {service_name} ({service_id})...")
        # StringSession ikki konteynerda bir vaqtda ulanmasligi uchun avval to'xtatamiz
        print("⏸️ Eski konteyner xavfsiz to'xtatilmoqda (AuthKeyDuplicated oldini olish)...")
        requests.post(f"{RENDER_API_BASE}/services/{service_id}/suspend", headers=headers, timeout=20)
        time.sleep(5)

        album_target = os.environ.get("ALBUM_CHANNEL_ID", "").strip() or os.environ.get("ALBUM_TARGET", "").strip()
        _merge_remote_allowed_config(headers, service_id, album_target)
        env_vars = _build_env_vars(external_url=service_url, service_id=service_id)
        r_env = requests.put(
            f"{RENDER_API_BASE}/services/{service_id}/env-vars",
            headers=headers,
            json=env_vars,
            timeout=20,
        )
        if r_env.status_code not in (200, 201):
            print(f"❌ Env vars yangilash xatosi ({r_env.status_code}): {r_env.text}", file=sys.stderr)
            return 1

        requests.post(f"{RENDER_API_BASE}/services/{service_id}/resume", headers=headers, timeout=20)
        time.sleep(2)
        r_dep = requests.post(
            f"{RENDER_API_BASE}/services/{service_id}/deploys",
            headers=headers,
            json={"clearCache": "do_not_clear"},
            timeout=20,
        )
        if r_dep.status_code not in (200, 201):
            print(f"❌ Deploy boshlash xatosi ({r_dep.status_code}): {r_dep.text}", file=sys.stderr)
            return 1
        deploy_info = r_dep.json()

    upsert_env_var(ENV_FILE, "RENDER_SERVICE_ID", service_id)
    deploy_id = deploy_info.get("id") or (data.get("deployId") if existing is None else None)
    if not deploy_id:
        r_list = requests.get(f"{RENDER_API_BASE}/services/{service_id}/deploys?limit=1", headers=headers, timeout=15)
        if r_list.status_code == 200 and r_list.json():
            d0 = r_list.json()[0]
            deploy_id = d0.get("deploy", d0).get("id")
    print(f"📦 Deploy ID: {deploy_id or 'kutilmoqda'}")

    if wait_deploy and deploy_id:
        for _ in range(45):
            r_status = requests.get(
                f"{RENDER_API_BASE}/services/{service_id}/deploys/{deploy_id}",
                headers=headers,
                timeout=15,
            )
            if r_status.status_code == 200:
                status = r_status.json().get("status", "")
                print(f"⏳ Deploy holati: {status}")
                if status == "live":
                    print(f"🎉 Deploy yakunlandi! Manzil: {service_url}/health")
                    return 0
                if status in ("build_failed", "update_failed", "canceled", "deactivated"):
                    print(f"❌ Deploy muvaffaqiyatsiz tugadi: {status}", file=sys.stderr)
                    return 1
            time.sleep(10)

    return 0


def main():
    load_dotenv_file(ENV_FILE)
    parser = argparse.ArgumentParser(description="Render.com ga Userbot Agent 2 deploy skripti")
    parser.add_argument("--name", default=os.environ.get("RENDER_SERVICE_NAME", "userbot-agent-2"))
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPO", "https://github.com/bobur19981117-art/VaultCalc"),
    )
    parser.add_argument("--branch", default=os.environ.get("GITHUB_BRANCH", "userbot-agent-2"))
    parser.add_argument("--region", default="frankfurt")
    parser.add_argument("--no-wait", action="store_true")
    args = parser.parse_args()

    raise SystemExit(
        deploy_to_render(
            service_name=args.name,
            repo_url=args.repo,
            branch=args.branch,
            region=args.region,
            wait_deploy=not args.no_wait,
        )
    )


if __name__ == "__main__":
    main()
