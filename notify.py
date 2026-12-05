# -*- coding: utf-8 -*-
"""
推送模块：send(title, content)
支持 PushPlus、Server酱、Bark、钉钉机器人、飞书机器人、Telegram、SMTP 邮件。
只读环境变量，未配置的渠道自动跳过；任何渠道失败都不影响主流程。
"""
import base64
import hashlib
import hmac
import os
import smtplib
import time
import urllib.parse
from email.header import Header
from email.mime.text import MIMEText

import requests

TIMEOUT = 10


def _env(key, default=""):
    return str(os.environ.get(key, default) or "").strip()


def _post_json(url, payload, label, check_code=False):
    """POST JSON。

    check_code=True 时按 PushPlus 的约定解析 JSON 返回体：
    HTTP 200 只代表请求被接收，必须 code == 200 才是真正受理成功；
    把 msg / data（流水号）一起打出来，方便排查 token、限流、实名等问题。
    """
    try:
        r = requests.post(url, json=payload, timeout=TIMEOUT)
        if check_code:
            try:
                body = r.json()
            except Exception:
                body = None
            if isinstance(body, dict):
                code = body.get("code")
                msg = body.get("msg", "")
                data = body.get("data", "")
                ok = r.status_code == 200 and code == 200
                print(f"[notify] {label}: {'成功' if ok else '失败'} "
                      f"code={code} msg={msg} data={data}", flush=True)
                return ok
            print(f"[notify] {label} 异常: HTTP {r.status_code}, 响应 {r.text[:200]}", flush=True)
            return False
        ok = r.status_code == 200
        print(f"[notify] {label}: {'成功' if ok else '失败 ' + str(r.status_code)}", flush=True)
        return ok
    except Exception as e:
        print(f"[notify] {label} 异常: {e}", flush=True)
        return False


def _to_html(text):
    """纯文本转简单 HTML，保留换行（避免 markdown 模板把单换行吞掉）。"""
    from html import escape
    return ('<pre style="white-space:pre-wrap;font-family:inherit;'
            'font-size:13px;line-height:1.8;margin:0;">' + escape(text) + "</pre>")


def push_plus(title, content, html=None):
    token = _env("PUSH_PLUS_TOKEN")
    if not token:
        return
    # 传 html 时用 html 模板渲染卡片；否则把纯文本转成保留换行的 HTML
    data = {"token": token, "title": title,
            "content": html or _to_html(content), "template": "html"}
    topic = _env("PUSH_PLUS_USER")
    if topic:
        data["topic"] = topic
    return _post_json("https://www.pushplus.plus/send", data, "PushPlus", check_code=True)


def server_chan(title, content):
    key = _env("PUSH_KEY")
    if not key:
        return
    _post_json(f"https://sctapi.ftqq.com/{key}.send",
               {"title": title, "desp": content}, "Server酱")


def bark(title, content):
    target = _env("BARK_PUSH")
    if not target:
        return
    if target.startswith("http"):
        url = target.rstrip("/")
    else:
        url = f"https://api.day.app/{target}"
    q = urllib.parse.urlencode({"title": title, "body": content})
    try:
        r = requests.get(f"{url}/?{q}", timeout=TIMEOUT)
        print(f"[notify] Bark: {'成功' if r.status_code == 200 else '失败 ' + str(r.status_code)}", flush=True)
    except Exception as e:
        print(f"[notify] Bark 异常: {e}", flush=True)


def dingtalk(title, content):
    token = _env("DD_BOT_TOKEN")
    if not token:
        return
    if token.startswith("http"):
        url = token
    else:
        url = f"https://oapi.dingtalk.com/robot/send?access_token={token}"
    secret = _env("DD_BOT_SECRET")
    if secret:
        ts = str(round(time.time() * 1000))
        sign = base64.b64encode(hmac.new(secret.encode(), f"{ts}\n{secret}".encode(),
                                         hashlib.sha256).digest())
        sign = urllib.parse.quote_plus(sign)
        url = f"{url}&timestamp={ts}&sign={sign}"
    _post_json(url, {"msgtype": "text", "text": {"content": f"{title}\n{content}"}}, "钉钉")


def feishu(title, content):
    key = _env("FSKEY")
    if not key:
        return
    url = key if key.startswith("http") else f"https://open.feishu.cn/open-apis/bot/v2/hook/{key}"
    _post_json(url, {"msg_type": "text", "content": {"text": f"{title}\n{content}"}}, "飞书")


def telegram(title, content):
    token = _env("TG_BOT_TOKEN")
    user_id = _env("TG_USER_ID")
    if not (token and user_id):
        return
    for chat in [x.strip() for x in user_id.split(",") if x.strip()]:
        _post_json(f"https://api.telegram.org/bot{token}/sendMessage",
                   {"chat_id": chat, "text": f"{title}\n{content}"}, "Telegram")


def smtp_mail(title, content):
    server = _env("SMTP_SERVER")
    mail = _env("SMTP_EMAIL")
    pwd = _env("SMTP_PASSWORD")
    if not (server and mail and pwd):
        return
    ssl_on = _env("SMTP_SSL", "true").lower() in ("1", "true", "yes", "on")
    port = 465 if ssl_on else 587
    sender_name = _env("SMTP_NAME", "雨云签到")
    msg = MIMEText(content, "plain", "utf-8")
    msg["Subject"] = Header(title, "utf-8")
    msg["From"] = f"{sender_name} <{mail}>"
    msg["To"] = mail
    try:
        if ssl_on:
            s = smtplib.SMTP_SSL(server, port, timeout=20)
        else:
            s = smtplib.SMTP(server, port, timeout=20)
            s.starttls()
        s.login(mail, pwd)
        s.sendmail(mail, [mail], msg.as_string())
        s.quit()
        print("[notify] SMTP: 成功", flush=True)
    except Exception as e:
        print(f"[notify] SMTP 异常: {e}", flush=True)


def send(title, content, html=None):
    """html 可选：目前只有 PushPlus 支持卡片渲染，其它渠道用纯文本。"""
    title = str(title)
    content = str(content)
    for fn in (push_plus, server_chan, bark, dingtalk, feishu, telegram, smtp_mail):
        try:
            if fn is push_plus:
                fn(title, content, html)
            else:
                fn(title, content)
        except Exception as e:
            print(f"[notify] {fn.__name__} 异常: {e}", flush=True)


if __name__ == "__main__":
    send("测试标题", "测试内容")
