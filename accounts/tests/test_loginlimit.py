# =============================================================================
# test_loginlimit.py = ログインの締め出し(accounts/loginlimit.py)を確かめる
#
#   ★TestCase は、テストごとに書き込みを全部取り消してくれる(DBが毎回まっさらに戻る)。
# =============================================================================

import threading
from datetime import timedelta

from django.db import connection
from django.test import RequestFactory, SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import override_settings
from django.utils import timezone

from accounts.loginlimit import (
    ADMIN,
    ADMIN_MAX_ATTEMPTS,
    ATTEMPT_WINDOW,
    LOCK_DURATION,
    MAX_ATTEMPTS,
    cancel_attempt,
    client_ip,
    lock_remaining,
    minutes_to_wait,
    record_failure,
    remaining_attempts,
    start_attempt,
)
from accounts.models import LoginAttempt


def fail_login(test, ip, scope="login"):
    """「照合の前に数える → 照合に失敗」の1回分。accounts/views.py と同じ順番。"""
    test.assertIsNone(start_attempt(ip, scope), "締め出し中なので照合まで進めません")
    record_failure(ip, scope)


class LoginLimitTests(TestCase):
    def test_locks_on_fifth_failure(self):
        ip = "203.0.113.10"

        for i in range(1, MAX_ATTEMPTS):
            fail_login(self, ip)
            self.assertIsNone(lock_remaining(ip), f"{i}回目でもう締め出されています")
            self.assertEqual(remaining_attempts(ip), MAX_ATTEMPTS - i)

        fail_login(self, ip)

        remaining = lock_remaining(ip)
        self.assertIsNotNone(remaining, f"{MAX_ATTEMPTS}回目で締め出されるはず")
        self.assertLessEqual(remaining, LOCK_DURATION)
        self.assertIsNotNone(start_attempt(ip), "締め出し中なのに、照合に進めてしまいます")

    def test_is_per_ip(self):
        for _ in range(MAX_ATTEMPTS):
            fail_login(self, "203.0.113.1")

        self.assertIsNone(lock_remaining("203.0.113.2"), "別のIPまで締め出されています")

    def test_success_does_not_clear_failures(self):
        # ★成功で失敗の回数を消すと、「他人のパスワードを4回試す → 自分のアカウントで
        #   1回成功」を繰り返すだけで、何回でも試せてしまう。
        ip = "203.0.113.20"
        for _ in range(MAX_ATTEMPTS - 1):
            fail_login(self, ip)

        self.assertIsNone(start_attempt(ip))
        cancel_attempt(ip)  # 自分のアカウントで成功(数えた1回分だけが返される)

        fail_login(self, ip)

        self.assertIsNotNone(lock_remaining(ip), "途中で1回成功しただけで、回数が消えています")

    def test_admin_is_counted_separately_and_allows_six(self):
        ip = "203.0.113.30"
        for _ in range(MAX_ATTEMPTS):
            fail_login(self, ip)

        # 普通のログインで締め出されても、管理画面の回数は別に数える。
        self.assertIsNone(lock_remaining(ip, ADMIN))

        for i in range(1, ADMIN_MAX_ATTEMPTS):
            fail_login(self, ip, ADMIN)
            self.assertIsNone(lock_remaining(ip, ADMIN), f"管理画面が{i}回目で締め出されました")
        fail_login(self, ip, ADMIN)
        self.assertIsNotNone(lock_remaining(ip, ADMIN), f"{ADMIN_MAX_ATTEMPTS}回目で締め出すはず")

    def test_expired_lock_is_cleared(self):
        ip = "203.0.113.40"
        LoginAttempt.objects.create(
            ip=ip,
            count=MAX_ATTEMPTS,
            last_failure_at=timezone.now() - timedelta(hours=1),
            locked_until=timezone.now() - timedelta(seconds=1),
        )

        self.assertIsNone(lock_remaining(ip), "期限の切れた締め出しが残っています")
        self.assertEqual(remaining_attempts(ip), MAX_ATTEMPTS, "明けたら数え直しのはず")

    def test_sweep_drops_old_but_keeps_locked(self):
        # ★掃除しないと、IPを変えながら試された分だけ表が大きくなり続ける。
        old = timezone.now() - 2 * ATTEMPT_WINDOW
        LoginAttempt.objects.create(ip="203.0.113.50", count=1, last_failure_at=old)
        LoginAttempt.objects.create(
            ip="203.0.113.51",
            count=MAX_ATTEMPTS,
            last_failure_at=old,
            locked_until=timezone.now() + timedelta(minutes=1),
        )

        fail_login(self, "203.0.113.52")  # 失敗を記録するときに掃除が走る

        self.assertFalse(LoginAttempt.objects.filter(ip="203.0.113.50").exists())
        self.assertIsNotNone(lock_remaining("203.0.113.51"), "締め出し中の記録まで消えています")


class ConcurrentLoginLimitTests(TransactionTestCase):
    """同時に送られたときの確認。

    ★TestCase は1つの取引(トランザクション)の中で動くので、別の回線から書き込みが見えない。
      同時に何本も繋ぐテストは TransactionTestCase を使う(少し遅い)。
    """

    def test_concurrent_attempts_cannot_exceed_limit(self):
        # ★照合の後で数えると、同時にまとめて送られた分が全部「まだ0回」と判定されて通る。
        ip = "203.0.113.60"
        allowed = []
        errors = []

        def attempt():
            # 本番の gunicorn と同じく、1つずつが別々にDBへ繋ぐ。
            try:
                if start_attempt(ip) is None:
                    allowed.append(1)
            except Exception as exc:  # 別スレッドの失敗は、ここで拾わないと本体に伝わらない
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=attempt) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [], "同時に送ると、数える途中でエラーになりました")
        # ★「ちょうど5回」ではなく「5回を超えない」を確かめる。数えた直後に他の分が割り込むと、
        #   5回目以内の分まで締め出されることがある(通す回数が減る向きなので安全側)。
        self.assertLessEqual(
            len(allowed), MAX_ATTEMPTS, "同時に送ると上限を超えて照合まで進みました"
        )
        self.assertIsNotNone(lock_remaining(ip))


class ClientIpTests(SimpleTestCase):
    """アクセス元IPの判定。★ここが詐称できると「IPごとの締め出し」を外せてしまう。"""

    def setUp(self):
        self.factory = RequestFactory()

    @override_settings(DEBUG=False)
    def test_production_trusts_only_x_real_ip(self):
        # 本番は Nginx が X-Real-IP を毎回上書きする(docker/nginx/app.inc)。
        request = self.factory.get(
            "/",
            REMOTE_ADDR="172.18.0.5",
            HTTP_X_REAL_IP="203.0.113.99",
            HTTP_X_FORWARDED_FOR="1.1.1.1",
        )
        self.assertEqual(client_ip(request), "203.0.113.99")

    @override_settings(DEBUG=False)
    def test_broken_x_real_ip_falls_back(self):
        # ★IPの形でない値をそのままDBに入れようとすると500になる。
        request = self.factory.get("/", REMOTE_ADDR="172.18.0.5", HTTP_X_REAL_IP="not-an-ip")
        self.assertEqual(client_ip(request), "172.18.0.5")

    @override_settings(DEBUG=True)
    def test_development_ignores_headers(self):
        # 開発中は Nginx がいないので、ヘッダーは利用者が好きに書ける。信じない。
        request = self.factory.get("/", REMOTE_ADDR="172.18.0.5", HTTP_X_REAL_IP="1.1.1.1")
        self.assertEqual(client_ip(request), "172.18.0.5")


class MinutesToWaitTests(SimpleTestCase):
    def test_rounds_up_and_never_zero(self):
        # ★切り捨てると残り30秒で「あと約0分」と出て、壊れているように見える。
        cases = {
            timedelta(0): 1,
            timedelta(seconds=30): 1,
            timedelta(minutes=1): 1,
            timedelta(minutes=1, seconds=1): 2,
            timedelta(minutes=14, seconds=59): 15,
        }
        for remaining, want in cases.items():
            with self.subTest(remaining=remaining):
                self.assertEqual(minutes_to_wait(remaining), want)
