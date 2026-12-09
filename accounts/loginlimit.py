# =============================================================================
# loginlimit.py = ログインを何度も失敗した相手を、しばらく締め出す仕掛け
#
#   パスワードは試し放題だといつか当たる(総当たり)。1回ずつは正しい手順なので、
#   パスワードの中身では防げない。「短い時間に何度も失敗している」回数で止める。
#
#   ★公開するサイトのログイン画面は必ず機械に試される。
#     公開した翌日のログに、知らないIPからの試行が並ぶ。
#
#   ▼ 決めごと(下の定数で変えられる)
#
#     15分のうちに5回失敗すると、そのアクセス元は15分間ログインできない。
#     管理画面(/admin/)のログインは別に数え、6回で締め出す。
#     最後の失敗から15分経つと記録も消える。
#
#   ▼ ★成功しても失敗の回数は消さない
#
#     消すと、攻撃者は自分で作ったアカウントを用意し、
#     「他人のパスワードを4回試す → 自分のアカウントで1回成功」を繰り返すだけで、
#     締め出されずに何回でも試せてしまう。
#
#   ▼ ★照合の前に1回分を先に数える(start_attempt)
#
#     パスワードの照合には少し時間がかかる。照合の後で数えると、
#     同時にまとめて送られた分は全部「まだ0回」と判定されて通ってしまう。
#     先に数えておき、成功したらその1回分だけ返す(cancel_attempt)。
#
#   ▼ 記録の置き場所は accounts/models.py の LoginAttempt(DBの表)
#
#     ★アプリの中の変数ではなくDBに置いてある。理由はそちらに書いてある。
#
#   ▼ 消したいとき
#
#     このファイルと accounts/models.py を消し、accounts/views.py の
#     login_view() / admin_login_view() と config/urls.py の admin/login/ の行から
#     呼び出しを外す(表を消すには migrate も要る)。
# =============================================================================

import ipaddress
import logging
import math
from datetime import timedelta

from django.conf import settings
from django.db.models import F, Q
from django.utils import timezone

from accounts.models import LoginAttempt

logger = logging.getLogger(__name__)

# ★ここを変えれば厳しさが変わる。
#
# MAX_ATTEMPTS   … 3回まで下げると、打ち間違いで普通の利用者が締め出される。
# LOCK_DURATION  … 長くしすぎないこと。総当たりは「1分間に何回試せるか」で
#                  成否が決まるので15分でも十分に割に合わなくなる。
# ATTEMPT_WINDOW … これが無いと、何日も前の1回の失敗が残り続け、
#                  久しぶりに来て4回間違えただけで締め出される。
MAX_ATTEMPTS = 5
LOCK_DURATION = timedelta(minutes=15)
ATTEMPT_WINDOW = timedelta(minutes=15)

# ▼ 数える場所(scope)
#
#   ★普通のログインと管理画面のログインは別々に数える。
#     一緒に数えると、普通のログイン画面で4回間違えた人は、
#     管理画面では1回しか試せなくなり、どちらの上限なのか分からなくなる。
#
#   ADMIN_MAX_ATTEMPTS … 管理画面は持ち主だけが使うので、普通のログインより
#                        1回だけ多くした。打ち間違いで自分を締め出さないため。
LOGIN = "login"
ADMIN = "admin"
ADMIN_MAX_ATTEMPTS = 6

_LIMITS = {LOGIN: MAX_ATTEMPTS, ADMIN: ADMIN_MAX_ATTEMPTS}


def client_ip(request) -> str:
    """アクセス元のIPを取る。

    ★本番は Nginx が書き込む X-Real-IP を使う(docker/nginx/app.inc)。
      X-Forwarded-For は利用者が自分で書いて送れるので、先頭を信じると
      好きなIPを名乗るだけで締め出しを避けられ、他人のIPを締め出すこともできる。
      X-Real-IP は Nginx が毎回上書きするので、利用者が書いても残らない。
    ★開発中は Nginx を通らないので REMOTE_ADDR(直接つないできた相手)を使う。
    """
    remote_addr = request.META.get("REMOTE_ADDR", "0.0.0.0")
    if settings.DEBUG:
        return remote_addr

    real_ip = request.META.get("HTTP_X_REAL_IP", "").strip()
    try:
        # ★IPの形か確かめる。形が違う値をDBに入れようとすると500になる。
        return str(ipaddress.ip_address(real_ip))
    except ValueError:
        return remote_addr


def lock_remaining(ip: str, scope: str = LOGIN) -> timedelta | None:
    """あと何分締め出されているか。None なら締め出されていない。"""
    attempt = _find(ip, scope)
    if attempt is None:
        return None

    # ★まだ締め出していない(失敗を数えている途中)。
    #   ここを飛ばすと、数えている途中の記録まで下で消してしまい、
    #   回数が上限に届かず締め出しが一度も働かなくなる。
    if attempt.locked_until is None:
        return None

    remaining = attempt.locked_until - timezone.now()
    if remaining.total_seconds() <= 0:
        attempt.delete()
        return None

    return remaining


def start_attempt(ip: str, scope: str = LOGIN) -> timedelta | None:
    """照合の前に1回分を数える。締め出し中なら残り時間を返す(照合してはいけない)。"""
    remaining = lock_remaining(ip, scope)
    if remaining is not None:
        return remaining

    now = timezone.now()

    # get_or_create = あれば取る、無ければ作る。
    # ★自分で「探して、無ければ作る」と書くと、同じ瞬間に2回来たときに
    #   二重に作ってしまう。
    attempt, created = LoginAttempt.objects.get_or_create(
        scope=scope,
        ip=ip,
        defaults={"count": 1, "last_failure_at": now},
    )

    if not created:
        # ★F("count") + 1 = 「今DBにある値に1を足す」をDBにやらせる書き方。
        #   attempt.count += 1 と書くと、同時に来た2回が両方「今は2回」と読み、
        #   両方が3と書いて1回分が消える。
        LoginAttempt.objects.filter(pk=attempt.pk).update(
            count=F("count") + 1, last_failure_at=now
        )
        attempt.refresh_from_db()

    # ★同時にまとめて送られて上限を超えた分は、照合させずにここで締め出す。
    if attempt.count > _LIMITS[scope]:
        return _lock(attempt)

    return None


def record_failure(ip: str, scope: str = LOGIN) -> None:
    """照合に失敗したときに呼ぶ。回数は start_attempt で数え済み。上限に達したら締め出す。"""
    _sweep_old()

    attempt = _find(ip, scope)
    if attempt is not None and attempt.count >= _LIMITS[scope]:
        _lock(attempt)


def cancel_attempt(ip: str, scope: str = LOGIN) -> None:
    """ログイン成功時に呼ぶ。start_attempt で数えた1回分だけを返す。

    ★記録ごと消してはいけない(理由はこのファイルの先頭)。
    """
    LoginAttempt.objects.filter(scope=scope, ip=ip, count__gt=0).update(
        count=F("count") - 1
    )


def remaining_attempts(ip: str, scope: str = LOGIN) -> int:
    """あと何回間違えたら締め出されるか。画面表示用。

    ★回数を教えてよい。機械は表示されなくても総当たりを続けるので隠しても
      効果が無く、普通の利用者には「次で締め出される」と分かるほうが親切。
    """
    attempt = _find(ip, scope)
    if attempt is None:
        return _LIMITS[scope]

    return max(_LIMITS[scope] - attempt.count, 0)


def _lock(attempt: LoginAttempt) -> timedelta:
    """締め出す。もう締め出し中なら、その時刻は変えない。"""
    # ★秒未満を捨てる。DBの時刻の列は秒までしか持てず、秒未満は
    #   四捨五入される。切り上がると残り時間が15分を超え、
    #   画面に「あと約16分」と出る。
    until = (timezone.now() + LOCK_DURATION).replace(microsecond=0)

    locked = LoginAttempt.objects.filter(
        pk=attempt.pk, locked_until__isnull=True
    ).update(locked_until=until)

    if locked:
        # ★締め出したことはログに残す。これが無いと「ログインできない」と
        #   言われたときに、締め出したのか設定が壊れたのか切り分けられない。
        logger.warning(
            "[%s] %s を %s 締め出しました(%d回失敗)",
            attempt.scope,
            attempt.ip,
            LOCK_DURATION,
            attempt.count,
        )

    return lock_remaining(attempt.ip, attempt.scope) or LOCK_DURATION


def minutes_to_wait(remaining: timedelta) -> int:
    """残り時間を「あと約◯分」に直す。

    ★切り上げること。切り捨てると残り30秒で「あと約0分」と出て、
      待っても入れないので壊れているように見える。必ず1分以上を返す。
    """
    return max(1, math.ceil(remaining.total_seconds() / 60))


# ★締め出しの知らせは、普通のログインと管理画面の両方で使うので、ここに1か所だけ書く。
#   文言を変えるときは、この2つを直すだけでよい。
def lockout_message(remaining: timedelta) -> str:
    """締め出し中に来た人へ出す知らせ。"""
    return (
        "ログインの失敗が続いたため、一時的に制限しています。"
        f"あと約{minutes_to_wait(remaining)}分お待ちください。"
    )


def locked_now_message(remaining: timedelta) -> str:
    """今の失敗でちょうど締め出しに達した人へ出す知らせ。

    ★これが無いと、5回目は普通の「違います」だけが出て、次にもう一度押したときに
      初めて締め出しを知ることになる。利用者からは「急に入れなくなった」としか見えない。
    """
    return (
        "ログインの失敗が続いたため、一時的に制限しました。"
        f"あと約{minutes_to_wait(remaining)}分お待ちください。"
    )


def _find(ip: str, scope: str) -> LoginAttempt | None:
    return LoginAttempt.objects.filter(scope=scope, ip=ip).first()


def _sweep_old() -> None:
    """古くなった記録を捨てる。

    ★捨てないと、IPを変えながら試された分だけ表が際限なく大きくなる。
      締め出し中のものは明けるまで残す。
    """
    now = timezone.now()

    LoginAttempt.objects.filter(
        Q(locked_until__isnull=True) | Q(locked_until__lt=now),
        last_failure_at__lt=now - ATTEMPT_WINDOW,
    ).delete()
