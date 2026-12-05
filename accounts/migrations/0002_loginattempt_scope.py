# 普通のログインと管理画面のログインを別々に数えるため、scope を足す。
# ★既にある記録はすべて "login"(普通のログイン)として残る。

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='loginattempt',
            name='scope',
            field=models.CharField(default='login', max_length=16),
        ),
        migrations.AlterField(
            model_name='loginattempt',
            name='ip',
            field=models.GenericIPAddressField(),
        ),
        migrations.AddConstraint(
            model_name='loginattempt',
            constraint=models.UniqueConstraint(fields=('scope', 'ip'), name='login_attempts_scope_ip_uniq'),
        ),
    ]
