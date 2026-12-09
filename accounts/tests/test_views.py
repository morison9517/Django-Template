# =============================================================================
# test_views.py = 登録 → ログイン → ログアウトを、ブラウザと同じ手順で通しで確かめる
#
#   self.client = 偽のブラウザ。Cookie を覚えるので、ログインしたまま次のページを開ける。
#   締め出し・成りすまし対策(CSRF)・管理画面の入口が「つないだ状態で」効いているかを見る。
# =============================================================================

from django.contrib.auth.models import User
from django.test import Client, TestCase

from accounts.loginlimit import ADMIN_MAX_ATTEMPTS, MAX_ATTEMPTS

PASSWORD = "correct-horse-battery"

# 締め出しの知らせ。「しています」= 締め出し中に来た、「しました」= 今の失敗で締め出した。
LOCKED = "ログインの失敗が続いたため、一時的に制限しています。あと約15分お待ちください。"
LOCKED_NOW = "ログインの失敗が続いたため、一時的に制限しました。あと約15分お待ちください。"


class AuthTestCase(TestCase):
    def register(self, username, password, client=None):
        return (client or self.client).post(
            "/auth/register",
            {"username": username, "password": password, "password_confirm": password},
        )

    def login(self, username, password, client=None, ip="127.0.0.1", next_page=""):
        return (client or self.client).post(
            "/auth/login",
            {"username": username, "password": password, "next": next_page},
            REMOTE_ADDR=ip,
        )

    def logged_in(self, client=None) -> bool:
        """ログイン中か。ログイン中にログイン画面を開くとトップへ返される仕様を使う。"""
        return (client or self.client).get("/auth/login").status_code == 302


class RegisterLoginLogoutTests(AuthTestCase):
    def test_full_flow(self):
        res = self.register("alice", PASSWORD)
        self.assertRedirects(res, "/", fetch_redirect_response=False)
        self.assertTrue(self.logged_in(), "登録後はログイン済みのはず")

        self.client.post("/auth/logout")
        self.assertFalse(self.logged_in(), "ログアウトできていません")

        res = self.login("alice", PASSWORD)
        self.assertRedirects(res, "/", fetch_redirect_response=False)
        self.assertTrue(self.logged_in(), "ログインできていません")

    def test_password_is_not_stored_as_is(self):
        self.register("alice", PASSWORD)

        # ★生のまま保存すると、DBが盗まれた時点で全員のパスワードが漏れる。
        self.assertNotIn(PASSWORD, User.objects.get(username="alice").password)

    def test_register_rejects_invalid_input(self):
        cases = {
            "パスワードが短い": ("bob", "short", "short"),
            "よくあるパスワード": ("bob", "password123", "password123"),
            "確認が一致しない": ("bob", PASSWORD, PASSWORD + "x"),
            "ユーザー名が空": ("  ", PASSWORD, PASSWORD),
            "ユーザー名が長すぎ": ("a" * 151, PASSWORD, PASSWORD),
        }
        for name, (username, password, confirm) in cases.items():
            with self.subTest(name):
                res = self.client.post(
                    "/auth/register",
                    {"username": username, "password": password, "password_confirm": confirm},
                )
                self.assertEqual(res.status_code, 200, "入力画面に戻るはず")

        self.assertEqual(User.objects.count(), 0, "間違った入力でユーザーが作られました")

    def test_register_rejects_duplicate_username(self):
        self.register("alice", PASSWORD)

        other = Client()
        self.register("alice", PASSWORD + "2", client=other)

        self.assertEqual(User.objects.count(), 1, "同じ名前で2人目が作られました")
        self.assertFalse(self.logged_in(other))

    def test_wrong_password_does_not_tell_which_is_wrong(self):
        # ★「ユーザー名が違います」と出すと、どの名前が実在するかを教えてしまう。
        User.objects.create_user("alice", password=PASSWORD)
        message = "ユーザー名またはパスワードが正しくありません。"

        self.assertContains(self.login("alice", "wrong", client=Client()), message)
        self.assertContains(self.login("nobody", "wrong", client=Client()), message)

    def test_copied_cookie_does_not_work_after_logout(self):
        # ★ログアウト後も写したクッキーで入れると、共用PCや盗まれたクッキーで成りすまされる。
        User.objects.create_user("alice", password=PASSWORD)
        self.login("alice", PASSWORD)
        stolen = self.client.cookies["sessionid"].value

        self.client.post("/auth/logout")

        attacker = Client()
        attacker.cookies["sessionid"] = stolen
        self.assertFalse(self.logged_in(attacker), "ログアウト後なのに、写したクッキーで入れます")

    def test_logout_requires_post(self):
        # ★GETでログアウトできると、<img src="/auth/logout"> を踏むだけで追い出される。
        User.objects.create_user("alice", password=PASSWORD)
        self.login("alice", PASSWORD)

        self.assertEqual(self.client.get("/auth/logout").status_code, 405)
        self.assertTrue(self.logged_in())

    def test_next_only_allows_own_site(self):
        User.objects.create_user("alice", password=PASSWORD)

        cases = {
            "/mypage": "/mypage",
            "https://evil.example": "/",
            "//evil.example": "/",
            "/\\evil.example": "/",
        }
        for next_page, want in cases.items():
            with self.subTest(next=next_page):
                res = self.login("alice", PASSWORD, client=Client(), next_page=next_page)
                self.assertEqual(res.headers["Location"], want)


class LoginProtectionTests(AuthTestCase):
    def test_locked_out_even_with_correct_password(self):
        User.objects.create_user("alice", password=PASSWORD)
        attacker = Client()
        ip = "198.51.100.7"

        # 何回目に、どの知らせが出るか。★残り回数は2回以下になってから出す。
        wrong = "ユーザー名またはパスワードが正しくありません。"
        steps = [
            (200, wrong + "<"),
            (200, wrong + "<"),
            (200, "(あと2回失敗すると、しばらくログインできなくなります)"),
            (200, "(あと1回失敗すると、しばらくログインできなくなります)"),
            (429, LOCKED_NOW),
        ]
        self.assertEqual(len(steps), MAX_ATTEMPTS)
        for i, (status, want) in enumerate(steps, start=1):
            with self.subTest(f"{i}回目"):
                res = self.login("alice", "wrong", client=attacker, ip=ip)
                self.assertContains(res, want, status_code=status)

        # 同じアクセス元からは、正しいパスワードでも入れない(照合まで進ませない)。
        res = self.login("alice", PASSWORD, client=attacker, ip=ip)
        self.assertContains(res, LOCKED, status_code=429)
        self.assertFalse(self.logged_in(attacker), "締め出し中なのにログインできます")

        # 別のアクセス元(本人)は入れる。
        res = self.login("alice", PASSWORD, client=Client(), ip="198.51.100.8")
        self.assertEqual(res.status_code, 302)

    def test_login_without_csrf_token_is_rejected(self):
        # ★ふだんのテスト用ブラウザは整理券の確認を省くので、確認ありのものを使う。
        User.objects.create_user("alice", password=PASSWORD)
        browser = Client(enforce_csrf_checks=True)

        res = browser.post("/auth/login", {"username": "alice", "password": PASSWORD})

        self.assertEqual(res.status_code, 403)
        self.assertFalse(self.logged_in(browser), "整理券なしでログインできてしまいます")


class AdminLoginTests(TestCase):
    """管理画面(/admin/)の入口。★Django 標準の画面なので、普通のログインの制限を通らない。"""

    def setUp(self):
        User.objects.create_superuser("admin", password=PASSWORD)

    def admin_login(self, password, follow=False):
        return self.client.post(
            "/admin/login/?next=/admin/",
            {"username": "admin", "password": password, "next": "/admin/"},
            REMOTE_ADDR="198.51.100.20",
            follow=follow,
        )

    def test_correct_password_logs_in(self):
        res = self.admin_login(PASSWORD)

        self.assertRedirects(res, "/admin/", fetch_redirect_response=False)
        self.assertEqual(self.client.get("/admin/").status_code, 200)

    def test_locked_out_after_six_failures(self):
        for i in range(1, ADMIN_MAX_ATTEMPTS):
            with self.subTest(f"{i}回目"):
                res = self.admin_login("wrong")
                self.assertEqual(res.status_code, 200)
                self.assertNotContains(res, "一時的に制限")

        res = self.admin_login("wrong")
        self.assertContains(res, LOCKED_NOW, status_code=429)

        # 締め出し中は、正しいパスワードでも入れない。同じログイン画面に戻して知らせる。
        res = self.admin_login(PASSWORD, follow=True)
        self.assertContains(res, LOCKED)
        self.assertNotEqual(
            self.client.get("/admin/").status_code, 200, "締め出し中なのに管理画面に入れます"
        )
