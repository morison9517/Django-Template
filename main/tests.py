# =============================================================================
# tests.py = 画面・エラーページ・設定の安全装置を確かめる
#
#   動かし方:  docker compose exec web python manage.py test
#
#   ★test_ で始まるメソッドが1つのテスト。self.assertXxx が外れると「失敗」になる。
# =============================================================================

import os
import subprocess
import sys

from django.conf import settings
from django.test import SimpleTestCase, TestCase


class PageTests(TestCase):
    def test_health(self):
        res = self.client.get("/health")

        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"status": "ok"})

    def test_pages_render(self):
        # ★型紙の書き間違いはここで見つかる(起動はしても、開いた瞬間に500になる)。
        for path in ("/auth/login", "/auth/register", "/admin/login/"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)

    def test_robots_txt(self):
        res = self.client.get("/robots.txt")

        self.assertEqual(res.status_code, 200)
        self.assertTrue(res["Content-Type"].startswith("text/plain"))

    def test_not_found_is_html_for_pages(self):
        # テスト中は本番と同じ DEBUG=False なので、自作のエラー画面(main/errors.py)が出る。
        res = self.client.get("/no-such-page")

        self.assertContains(res, "Not Found", status_code=404)

    def test_not_found_is_json_for_api(self):
        # ★JavaScript向けのURLにHTMLを返すと、main.js が「JSONとして読めない」と別のエラーになる。
        res = self.client.get("/api/no-such-api")

        self.assertEqual(res.status_code, 404)
        self.assertIn("error", res.json())

    def test_unknown_host_is_400(self):
        # ★ALLOWED_HOSTS 以外の名前で来た依頼は断る(偽のドメインでのなりすまし対策)。
        res = self.client.get("/health", HTTP_HOST="evil.example")

        self.assertEqual(res.status_code, 400)


def _load_settings(**env):
    """設定(config/settings.py)を別のプロセスで読み込む。

    ★設定は起動時に1回だけ読まれるので、「本番ならこうなる」は別のプロセスで確かめる。
    """
    code = (
        "import config.settings as s;"
        "print(s.SESSION_COOKIE_SECURE, s.CSRF_COOKIE_SECURE, s.SESSION_COOKIE_HTTPONLY)"
    )
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=settings.BASE_DIR,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )


def _env_example_secret_key() -> str:
    lines = (settings.BASE_DIR / ".env.example").read_text(encoding="utf-8").splitlines()
    values = [
        line.split("=", 1)[1].strip() for line in lines if line.startswith("DJANGO_SECRET_KEY=")
    ]
    assert len(values) == 1, ".env.example に DJANGO_SECRET_KEY の行がありません"
    return values[0]


class ProductionSettingsTests(SimpleTestCase):
    def test_refuses_to_start_with_default_secret_key(self):
        # ★初期値はGitHubで誰でも読めるので、そのまま本番に出すとログイン状態を偽造される。
        # .env.example の見本も含める(見本だけ書き換えて、こちらを直し忘れる事故を防ぐ)。
        for key in ("dev-secret-key-change-me", _env_example_secret_key()):
            with self.subTest(key=key):
                result = _load_settings(DJANGO_DEBUG="False", DJANGO_SECRET_KEY=key)
                self.assertNotEqual(result.returncode, 0, "初期値の鍵のまま本番で起動できます")
                self.assertIn("ImproperlyConfigured", result.stderr)

    def test_production_cookies_follow_secure_setting(self):
        # 並びは SESSION_COOKIE_SECURE / CSRF_COOKIE_SECURE / SESSION_COOKIE_HTTPONLY。
        # ★CSRF のクッキーも同じ設定に従うこと(片方だけ Secure だと HTTP で漏れる)。
        cases = {"True": ["True", "True", "True"], "False": ["False", "False", "True"]}
        for value, want in cases.items():
            with self.subTest(DJANGO_SECURE_COOKIES=value):
                result = _load_settings(
                    DJANGO_DEBUG="False",
                    DJANGO_SECRET_KEY="x9Qm2-long-random-value",
                    DJANGO_SECURE_COOKIES=value,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.split(), want)
