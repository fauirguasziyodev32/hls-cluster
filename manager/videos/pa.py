"""PythonAnywhere API bilan ishlash (https://help.pythonanywhere.com/pages/API)."""
import time

import requests
from django.conf import settings
from django.utils import timezone


class PAError(Exception):
    pass


def _clean_token(value):
    return "".join(ch for ch in (value or "").strip() if ch.isascii() and not ch.isspace())


def _request(account, method, path, ok=(200, 201, 204), **kwargs):
    url = f"https://{account.api_host}/api/v0/user/{account.username.strip()}{path}"
    headers = {"Authorization": f"Token {_clean_token(account.api_token)}"}
    for attempt in range(8):
        try:
            resp = requests.request(method, url, headers=headers, timeout=180, **kwargs)
        except requests.RequestException as exc:
            if attempt == 7:
                raise PAError(f"{account.username}: {exc}") from exc
            time.sleep(5)
            continue
        if resp.status_code == 429:  # API rate limit: kutib, qayta urinamiz
            time.sleep(int(resp.headers.get("Retry-After", 20)))
            # Fayl obyekti bo'lsa, boshiga qaytaramiz
            for _, f in (kwargs.get("files") or {}).items():
                if hasattr(f, "seek"):
                    f.seek(0)
            continue
        if resp.status_code not in ok:
            raise PAError(f"{account.username}: {method} {path} -> {resp.status_code} {resp.text[:200]}")
        return resp
    raise PAError(f"{account.username}: rate limit, {path} yuklanmadi")


def upload_file(account, remote_path, content):
    """content: bytes yoki ochiq fayl obyekti."""
    _request(account, "POST", f"/files/path{remote_path}", files={"content": content})


def delete_file(account, remote_path):
    _request(account, "DELETE", f"/files/path{remote_path}", ok=(200, 204, 404))


WSGI_TEMPLATE = """import os
import shutil
import subprocess
import sys

REPO = {repo!r}
URL = {url!r}


def _origin():
    r = subprocess.run(["git", "-C", REPO, "remote", "get-url", "origin"], capture_output=True, text=True)
    return r.stdout.strip()


# Kod yo'q yoki boshqa repodan olingan bo'lsa (masalan, NODE_REPO_URL o'zgargan), qaytadan clone qiladi.
if not os.path.isfile(REPO + "/flask_app.py") or _origin() != URL:
    shutil.rmtree(REPO, ignore_errors=True)
    subprocess.run(["git", "clone", URL, REPO], check=True)

os.environ["NODE_SECRET"] = {secret!r}
sys.path.insert(0, REPO)
from flask_app import app as application
"""


def reload_node(account):
    _request(account, "POST", f"/webapps/{account.domain}/reload/")
    account.last_reload_at = timezone.now()
    account.save(update_fields=["last_reload_at"])


def deploy_node(account):
    """Web app yaratadi (bo'lmasa), WSGI faylni yozadi va reload qiladi.

    Kodning o'zi API orqali yuklanmaydi: WSGI fayl birinchi ishga tushishda repodan git clone qiladi.
    """
    domain = account.domain
    existing = [w["domain_name"] for w in _request(account, "GET", "/webapps/").json()]
    if domain not in existing:
        _request(
            account,
            "POST",
            "/webapps/",
            data={"domain_name": domain, "python_version": settings.NODE_PYTHON_VERSION},
        )
    wsgi = WSGI_TEMPLATE.format(repo=account.repo_dir, url=settings.NODE_REPO_URL, secret=account.node_secret)
    upload_file(account, f"/var/www/{domain.replace('.', '_')}_wsgi.py", wsgi.encode())
    reload_node(account)


def update_node(account):
    """Nodeda git pull qildiradi, keyin reload. Yangi versiyani qaytaradi."""
    resp = requests.post(
        f"{account.base_url}/admin/update", headers={"X-Node-Secret": account.node_secret}, timeout=180
    )
    if resp.status_code != 200:
        raise PAError(f"{account.username}: update -> {resp.status_code} {resp.text[:200]}")
    reload_node(account)
    return resp.json().get("output", "").strip()


def check_node(account):
    resp = requests.get(f"{account.base_url}/health", timeout=30)
    resp.raise_for_status()
    return resp.json()
