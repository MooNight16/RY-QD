#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# name: 雨云自动签到
# cron: 44 8,21 * * *
"""
雨云（Rainyun）每日签到 / 积分管理脚本（新版）

2026-12 改版说明（第二版）：
  雨云 11-27 把腾讯点选验证码换成 Cap（cap.rainyun.cn，PoW 工作量证明），
  12-01 又从「隐形自动验证」改成「点击触发」：必须点一下 <cap-widget> 的
  验证按钮才开始计算，约 13~14 秒。Cap 会检测浏览器环境：无头模式和
  stealth/指纹注入都会被识别，反而过不了；干净的有头浏览器实测可通过。
  因此本脚本改为 DrissionPage 驱动 **Xvfb 有头 Chromium**，
  使用浏览器原生 UA，不做任何伪装；签到/登录后主动点击 Cap 按钮并等待。
  多账号时每个账号独立启动一个浏览器实例和临时 profile，互不共享状态。
  Linux 无显示器时用 xvfb-run 启动（见 yml）。

依赖：
  pip install DrissionPage
  系统需要 Chromium / Chrome（青龙请参考文件末尾的部署说明）

环境变量：
  RAINYUN=账号1#密码1@账号2#密码2      多账号用 @ 分隔，账号密码用 # 分隔
  RAINYUN_USER / RAINYUN_PASS         单账号方式
  CHECKIN_REWARD=point|ticket         签到领「积分(point, 500分)」或「抽奖券(ticket)」，默认 point
  HEADLESS=0                          0=有头（默认，Cap 要求），1=无头（仅本地调试用）
  CHROME_PATH=/usr/bin/chromium       浏览器路径，留空自动查找
  ACCOUNT_DELAY=10                    账号之间的等待秒数（默认 10 秒，带随机抖动）
  WITHDRAW_ENABLE=0                   是否顺带提现，默认关闭
  WITHDRAW_POINTS=60000               提现积分数
  WITHDRAW_MIN_POINTS=60000           积分余额达到多少才提现
  WITHDRAW_TARGET=alipay              提现方式（alipay / wechat ...）
"""

import os
import random
import shutil
import sys
import tempfile
import time
import traceback
from html import escape as _esc

try:
    from DrissionPage import ChromiumPage, ChromiumOptions
except ImportError:
    print("[FATAL] 缺少依赖，请先执行：pip install DrissionPage")
    sys.exit(1)

try:
    from notify import send as push_send      # 可选：仓库里的 notify.py
except Exception:
    push_send = None

# ----------------------------------------------------------------------------
# 常量
# ----------------------------------------------------------------------------
LOGIN_URL = "https://app.rainyun.com/auth/login"
EARN_URL = "https://app.rainyun.com/account/reward/earn"
DASHBOARD_URL = "https://app.rainyun.com/dashboard"
API_BASE = "https://api.v2.rainyun.com"
CAP_ENDPOINT = "https://cap.rainyun.cn/d70bd4ba88/"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36")

# 注入页面的钩子：记录 reward 相关请求（方法/状态/响应体）到 window.__ryFetchLog
# 页面可能用 fetch 也可能用 XHR，两种都要勾住，否则会误判成"没发请求"
FETCH_HOOK_JS = r"""
(() => {
  if (window.__ryFetchHookInstalled) return;
  window.__ryFetchHookInstalled = true;
  window.__ryFetchLog = [];
  const push = (entry) => {
    try {
      window.__ryFetchLog.push(entry);
      if (window.__ryFetchLog.length > 40) window.__ryFetchLog.shift();
    } catch (e) {}
  };
  const isReward = (url) => String(url || '').indexOf('reward') >= 0;

  const orig = window.fetch;
  if (orig) {
    window.fetch = async function (...args) {
      const r = await orig.apply(this, args);
      try {
        const req = args[0];
        const url = (typeof req === 'string') ? req : ((req && req.url) || '');
        const method = ((args[1] && args[1].method) || (req && req.method) || 'GET').toUpperCase();
        if (isReward(url)) {
          const clone = r.clone();
          clone.text().then((t) => push({
            src: 'fetch', url: url, method: method, status: r.status,
            body: String(t).slice(0, 500)
          })).catch(() => {});
        }
      } catch (e) {}
      return r;
    };
  }

  const XHR = window.XMLHttpRequest;
  if (XHR && XHR.prototype && !XHR.prototype.__ryHooked) {
    const open = XHR.prototype.open;
    const send = XHR.prototype.send;
    XHR.prototype.open = function (method, url, ...rest) {
      try { this.__ryMethod = method; this.__ryUrl = url; } catch (e) {}
      return open.apply(this, [method, url].concat(rest));
    };
    XHR.prototype.send = function (...args) {
      try {
        if (isReward(this.__ryUrl)) {
          this.addEventListener('loadend', () => {
            let body = '';
            try { body = this.responseText || ''; } catch (e) {}
            push({
              src: 'xhr', url: this.__ryUrl,
              method: String(this.__ryMethod || '').toUpperCase(),
              status: this.status, body: String(body).slice(0, 500)
            });
          });
        }
      } catch (e) {}
      return send.apply(this, args);
    };
    XHR.prototype.__ryHooked = true;
  }
})();
"""

ERR_CAPTCHA = 10004          # 需要人机验证
ERR_LOGIN_FAIL = 30012       # 账号密码错误
ERR_NOT_LOGIN = 30002        # 未登录

REWARD_POINTS = 500


def env_int(key, default):
    try:
        return int(str(os.environ.get(key, default)).strip())
    except Exception:
        return default


def env_bool(key, default=False):
    v = str(os.environ.get(key, "1" if default else "0")).strip().lower()
    return v in ("1", "true", "yes", "on")


CHECKIN_REWARD = (os.environ.get("CHECKIN_REWARD", "point") or "point").strip().lower()
if CHECKIN_REWARD in ("券", "抽奖券", "coupon"):
    CHECKIN_REWARD = "ticket"
elif CHECKIN_REWARD in ("积分", "score", "points"):
    CHECKIN_REWARD = "point"
if CHECKIN_REWARD not in ("point", "ticket"):
    CHECKIN_REWARD = "point"

HEADLESS = env_bool("HEADLESS", False)   # Cap 检测无头，默认必须有头（Xvfb）
DEBUG = env_bool("DEBUG", False)
CHROME_PATH = (os.environ.get("CHROME_PATH", "") or "").strip()
ACCOUNT_DELAY = env_int("ACCOUNT_DELAY", 10)
WITHDRAW_ENABLE = env_bool("WITHDRAW_ENABLE", False)
WITHDRAW_POINTS = env_int("WITHDRAW_POINTS", 60000)
WITHDRAW_MIN_POINTS = env_int("WITHDRAW_MIN_POINTS", 60000)
WITHDRAW_TARGET = (os.environ.get("WITHDRAW_TARGET", "alipay") or "alipay").strip()

LOG_PREFIX = "[雨云]"


def log(msg, level="INFO"):
    print(f"{LOG_PREFIX} [{level}] {msg}", flush=True)


def find_chrome():
    if CHROME_PATH and os.path.exists(CHROME_PATH):
        return CHROME_PATH
    candidates = [
        "/usr/bin/chromium", "/usr/bin/chromium-browser", "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable", "/opt/chrome/chrome", "/opt/google/chrome/chrome",
        "/snap/bin/chromium",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    ]
    for p in candidates:
        if os.path.exists(p):
            return p
    return ""


# ----------------------------------------------------------------------------
# 浏览器封装
# ----------------------------------------------------------------------------
class RainyunBrowser:
    """每个账号一个独立浏览器实例（独立 user-data 目录），互不共享状态。"""

    def __init__(self):
        path = find_chrome()
        if not path:
            raise RuntimeError("未找到 Chromium/Chrome，请设置环境变量 CHROME_PATH")
        co = ChromiumOptions().set_browser_path(path)
        co.headless(HEADLESS)
        co.set_argument("--no-first-run")
        co.set_argument("--no-default-browser-check")
        co.set_argument("--lang=zh-CN")
        co.set_argument("--window-size=1280,900")
        co.set_argument("--no-sandbox")             # docker / CI 必须
        co.set_argument("--disable-dev-shm-usage")  # CI 内存小、/dev/shm 有限
        co.set_argument("--disable-gpu")
        co.set_argument("--disable-software-rasterizer")
        # Cap 会检测自动化环境，刻意保持浏览器原生特征：
        # 不注入 stealth / 指纹脚本，不改 User-Agent，也不加 AutomationControlled 伪装。
        # 实测干净的有头浏览器（Xvfb）才能通过 Cap 校验。
        # 每个实例用独立临时目录：cookie / localStorage / IndexedDB / Cap 验证缓存
        # 以及浏览器指纹都互不共享，避免上一个账号的状态污染下一个账号。
        user_dir = os.environ.get("BROWSER_DATA_DIR", "").strip()
        if not user_dir:
            user_dir = os.path.join(
                tempfile.gettempdir(),
                f"ry_{os.getpid()}_{int(time.time() * 1000)}")
        co.set_user_data_path(user_dir)
        self.user_dir = user_dir
        self.page = ChromiumPage(co)
        # 注入 fetch 钩子，记录签到接口的真实返回，方便排查"验证未通过"具体原因
        try:
            self.page.run_cdp(
                "Page.addScriptToEvaluateOnNewDocument", source=FETCH_HOOK_JS)
        except Exception as e:
            if DEBUG:
                log(f"注入 fetch 钩子失败：{e}", "WARN")

    # ---------------- 基础 ----------------
    def quit(self):
        try:
            self.page.quit()
        except Exception:
            pass
        try:
            shutil.rmtree(self.user_dir, ignore_errors=True)
        except Exception:
            pass

    def clear_cookies(self):
        try:
            self.page.run_cdp("Network.clearBrowserCookies")
        except Exception:
            pass

    def js(self, script, timeout=None):
        return self.page.run_js(script, timeout=timeout) if timeout else self.page.run_js(script)

    def _safe_click(self, ele):
        """点击元素；元素存在但无尺寸（NoRectError）时退化为 JS 点击。"""
        try:
            ele.click()
            return True
        except Exception as e:
            if DEBUG:
                log(f"常规点击失败（{e}），改用 JS 点击", "WARN")
            try:
                ele.click(by_js=True)
                return True
            except Exception as e2:
                log(f"点击元素失败：{e2}", "WARN")
                return False

    def _log_checkin_posts(self):
        """把签到相关的 POST 请求真实返回打进日志，便于诊断被拒原因。"""
        try:
            logs = self.js("return window.__ryFetchLog || [];") or []
        except Exception:
            return
        seen = 0
        for e in logs:
            if str(e.get("method", "")).upper() != "POST":
                continue
            seen += 1
            body = str(e.get("body", ""))[:300]
            log(f"签到接口返回（{e.get('src', 'fetch')}）：{e.get('url')} -> HTTP {e.get('status')} {body}", "WARN")
        if not seen:
            log("未捕获到签到 POST 响应（页面点击可能没触发请求）", "WARN")
        elif DEBUG:
            for e in logs:
                log(f"[诊断] {e.get('method')} {e.get('url')} -> HTTP {e.get('status')} {str(e.get('body', ''))[:200]}", "WARN")

    def api_get(self, path):
        """在页面上下文里调用接口，cookie / CSRF 天然正确。"""
        return self.js(f"""
            return (async () => {{
                try {{
                    const r = await fetch('{API_BASE}{path}', {{credentials:'include'}});
                    const t = await r.text();
                    try {{ return {{status: r.status, body: JSON.parse(t)}}; }}
                    catch(e) {{ return {{status: r.status, body: t}}; }}
                }} catch(e) {{ return {{status: -1, body: String(e)}}; }}
            }})();
        """)

    def api_post(self, path, payload):
        payload_js = "JSON.stringify(" + _py_to_js(payload) + ")"
        return self.js(f"""
            return (async () => {{
                try {{
                    const csrf = (document.cookie.match(/X-CSRF-Token=([^;]+)/)||[])[1] || '';
                    const r = await fetch('{API_BASE}{path}', {{
                        method:'POST', credentials:'include',
                        headers: {{'content-type':'application/json','X-CSRF-Token':csrf}},
                        body: {payload_js}
                    }});
                    const t = await r.text();
                    try {{ return {{status: r.status, body: JSON.parse(t)}}; }}
                    catch(e) {{ return {{status: r.status, body: t}}; }}
                }} catch(e) {{ return {{status: -1, body: String(e)}}; }}
            }})();
        """)

    # ---------------- 人机验证（Cap） ----------------
    def _widget_exists(self):
        try:
            return bool(self.page.run_js(
                "return document.querySelector('cap-widget') ? '1' : '';"))
        except Exception:
            return False

    def _click_widget(self, retries=3):
        """
        点击 Cap 验证控件，并等待 PoW 计算完成。
        2026-12-01 起雨云改成点击触发模式：控件按钮加载完成前带 disabled，
        必须等它可点再点；点完浏览器本地 WASM 计算约 13~14 秒才出 token。
        坐标用「页面坐标」，需要加 scrollY，否则会点到控件上方。
        """
        for attempt in range(retries):
            t = None
            # 等按钮就绪（disabled 消失）再点，最多 10 秒
            for _ in range(20):
                t = self.js("""
                    const w = document.querySelector('cap-widget');
                    const sr = w && w.shadowRoot;
                    if (!sr) return null;
                    const cb = sr.querySelector('.captcha-trigger')
                            || sr.querySelector('.checkbox')
                            || sr.querySelector('button');
                    if (!cb || cb.disabled) return null;
                    const r = cb.getBoundingClientRect();
                    if (!r.width || !r.height) return null;
                    return [Math.round(r.x + r.width / 2),
                            Math.round(r.y + r.height / 2), scrollY];
                """)
                if t:
                    break
                time.sleep(0.5)
            if not t:
                if DEBUG:
                    log("Cap 按钮未就绪（可能仍是隐形模式或组件未加载）", "WARN")
                return True                          # 没按钮时按老流程继续，不误判失败

            x, y, sy = t
            try:
                self.page.actions.move_to((x, y + sy)).click()
            except Exception as e:
                log(f"点击验证控件异常：{e}", "WARN")
                time.sleep(0.5)
                continue

            # 点击后等 PoW：至少 14 秒，最多 22 秒。以控件状态 / 是否消失为准。
            for _ in range(30):
                time.sleep(0.8)
                if not self._widget_exists():
                    return True                      # 控件关闭 = 验证已出结果
                state = (self.js("""
                    const w = document.querySelector('cap-widget');
                    return w ? (w.getAttribute('data-state') || '') : 'gone';
                """) or "").lower()
                if state in ("success", "passed", "solved", "verified", "done"):
                    return True
                if state in ("error", "blocked", "failed"):
                    log(f"验证控件返回 {state}，重试", "WARN")
                    break
            if not self._widget_exists():
                return True
            if DEBUG:
                log("Cap 按钮点了但控件仍在，尝试再来一次", "WARN")
        return not self._widget_exists()

    def _solve_captcha_if_any(self, wait_seconds=12, label="验证"):
        """等控件出现 -> 点它。没有控件直接返回 True（说明没触发风控）。"""
        for _ in range(wait_seconds):
            time.sleep(0.8)
            if self._widget_exists():
                log(f"触发人机验证，正在自动通过（{label}）")
                return self._click_widget()
        return True

    # ---------------- 业务 ----------------
    def get_user(self):
        r = self.api_get("/user/")
        body = r.get("body") if isinstance(r, dict) else None
        if isinstance(body, dict) and body.get("code") == 200:
            return body.get("data") or {}
        return None

    def login(self, user, pwd):
        self.clear_cookies()
        self.page.get(LOGIN_URL)
        time.sleep(1.0)
        try:
            self.page.ele('css:input[name="login-field"]', timeout=8).input(user)
            self.page.ele('css:input[name="login-password"]', timeout=8).input(pwd)
        except Exception:
            return False, "登录表单未加载出来"
        time.sleep(0.3)
        btn = self.page.ele("xpath://button[contains(normalize-space(.),'登')]", timeout=5)
        if not btn:
            return False, "找不到登录按钮"
        btn.click()

        # 登录会先不带 cap_token 提交一次，返回 10004 才弹验证；这里两边都等：
        # 一旦出现验证控件就点，一旦已经登录成功就立刻返回（不用干等）
        solved = False
        deadline = time.time() + 15
        while time.time() < deadline:
            if self._widget_exists():
                log("触发人机验证，正在自动通过（登录）")
                solved = self._click_widget()
                break
            if self.get_user():
                solved = True
                break
            time.sleep(0.8)

        for _ in range(6):
            if self.get_user():
                break
            time.sleep(0.8)

        data = self.get_user()
        if not data:
            return False, "登录失败（账号密码错误或触发风控）"

        # 雨云的 Name 是站内用户名/昵称，不等于登录用的邮箱或手机号。
        # 每个账号处理前都会 clear_cookies，因此能读到用户数据即说明本次凭据通过。
        actual = str(data.get("Name", "") or "")
        if actual and actual.lower() != str(user).lower():
            log(f"登录显示名 {actual}（与输入 {user} 不同，属正常：站内昵称≠登录账号）", "INFO")
        return True, f"登录成功（账号 {actual}，积分 {data.get('Points')}）"

    def task_status(self):
        """返回 (是否已签到, 任务信息)"""
        r = self.api_get("/user/reward/tasks")
        body = r.get("body") if isinstance(r, dict) else None
        if not isinstance(body, dict) or body.get("code") != 200:
            return None, None
        for t in (body.get("data") or []):
            if (t.get("Name") or "").strip() == "每日签到":
                return (t.get("Status") == 2), t
        return None, None

    def _find_reward_btn(self, reward, timeout=6):
        """重新定位签到奖励按钮。验证/重渲染后旧元素会失效，必须每次重新查找。"""
        icon_cls = "daily-check-in__icon--point" if reward == "point" else "daily-check-in__icon--ticket"
        btn = self.page.ele(
            f'xpath://button[contains(@class,"daily-check-in__reward")]'
            f'[.//span[contains(@class,"{icon_cls}")]]', timeout=timeout)
        if not btn:
            # 只有一种奖励时直接点第一个
            btn = self.page.ele('xpath://button[contains(@class,"daily-check-in__reward")]', timeout=3)
        return btn

    def _wait_captcha_and_solve(self, label="签到"):
        """等 Cap 控件出现并完成验证。返回是否出现过控件。"""
        for _ in range(14):
            time.sleep(0.7)
            if self._widget_exists():
                log(f"触发人机验证，正在自动通过（{label}）")
                if not self._click_widget():
                    log("人机验证未通过", "WARN")
                return True
        return False

    def checkin(self, reward="point"):
        done, task = self.task_status()
        if done is None:
            return False, "读不到签到任务状态", None
        if done:
            return True, "今日已签到", None

        self.page.get(EARN_URL)
        time.sleep(2.0)
        badge = self.page.ele("css:button.daily-check-in-task", timeout=8)
        if not badge:
            # 页面没渲染出来时，退化为直接调接口（带 token 的情况很少见）
            return False, "签到入口未出现", None
        self._safe_click(badge)
        time.sleep(1.2)

        # Cap 验证通过后前端未必会自动重新提交。点一次没成功就重新定位按钮再点，
        # 最多 2 轮；每轮都会处理可能再次出现的验证控件。
        for attempt in range(1, 3):
            btn = self._find_reward_btn(reward, timeout=8 if attempt == 1 else 3)
            if not btn:
                return False, "找不到奖励选择按钮", None
            self._safe_click(btn)
            self._wait_captcha_and_solve("签到")

            # 以接口状态为准，最多等 ~8 秒确认
            done2 = False
            for _ in range(10):
                done2, _ = self.task_status()
                if done2:
                    break
                time.sleep(0.8)
            if done2:
                data = self.get_user() or {}
                return True, f"签到成功（{'积分' if reward == 'point' else '抽奖券'}），当前积分 {data.get('Points')}", data

            if attempt == 1:
                # 页面重渲染可能把签到面板关掉，第二轮前确认面板还在
                if not self._find_reward_btn(reward, timeout=1):
                    badge = self.page.ele("css:button.daily-check-in-task", timeout=5)
                    if badge:
                        self._safe_click(badge)
                        time.sleep(1.2)
                log("首次点击未完成签到，重新定位按钮再点一次", "WARN")

        self._log_checkin_posts()
        return False, "签到请求未成功（可能验证未通过）", None

    def withdraw(self, points, target):
        data = self.get_user() or {}
        cur = data.get("Points") or 0
        if cur < WITHDRAW_MIN_POINTS:
            return None, f"积分不足（{cur} < {WITHDRAW_MIN_POINTS}），跳过提现"
        r = self.api_post("/user/reward/withdraw", {"points": points, "target": target})
        body = r.get("body") if isinstance(r, dict) else None
        if isinstance(body, dict) and body.get("code") == 200:
            return True, f"提现申请已提交（{points} 积分 → {target}）"
        msg = body.get("message") if isinstance(body, dict) else body
        return False, f"提现失败：{msg}"


def _py_to_js(obj):
    """把 dict 转成 JS 字面量（避免 json.dumps 的转义问题）"""
    import json
    return json.dumps(obj, ensure_ascii=False)


# ----------------------------------------------------------------------------
# 账号解析
# ----------------------------------------------------------------------------
def parse_accounts():
    raw = (os.environ.get("RAINYUN", "") or "").strip()
    if raw:
        accounts = []
        for item in raw.split("@"):
            item = item.strip()
            if not item:
                continue
            if "#" in item:
                user, _, pwd = item.partition("#")
            elif ":" in item:
                user, _, pwd = item.partition(":")
            else:
                log(f"账号格式不对，已跳过：{item}", "WARN")
                continue
            accounts.append((user.strip(), pwd.strip()))
        return accounts
    if os.environ.get("RAINYUN_USER") and os.environ.get("RAINYUN_PASS"):
        return [(os.environ["RAINYUN_USER"].strip(), os.environ["RAINYUN_PASS"].strip())]
    return []


# ----------------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------------
def main():
    accounts = parse_accounts()
    if not accounts:
        log("没有读到账号，请设置环境变量 RAINYUN=账号#密码@账号#密码", "ERROR")
        return 1

    log(f"共 {len(accounts)} 个账号，签到奖励：{'积分' if CHECKIN_REWARD == 'point' else '抽奖券'}")
    log(f"浏览器模式：{'headless' if HEADLESS else '有窗口'}")

    if not find_chrome():
        log("浏览器启动失败：未找到 Chromium/Chrome，请设置环境变量 CHROME_PATH", "ERROR")
        return 1

    ok_count = 0
    fail_count = 0
    results = []
    for idx, (user, pwd) in enumerate(accounts, 1):
        log(f"—— [{idx}/{len(accounts)}] {user} ——")
        item = {"user": user, "ok": False, "msg": ""}
        browser = None
        try:
            # 每个账号用全新浏览器实例 + 全新临时 profile：
            # 上一个账号的 cookie / localStorage / Cap 缓存 / 指纹都不带入下一个。
            browser = RainyunBrowser()

            # 登录：失败自动重试一次（验证偶发失败、网络抖动都靠这个兜底）
            ok, msg = browser.login(user, pwd)
            if not ok:
                log(f"{msg}，5 秒后重试一次", "WARN")
                time.sleep(5)
                ok, msg = browser.login(user, pwd)
            if not ok:
                log(msg, "ERROR")
                item["msg"] = msg
                fail_count += 1
                results.append(item)
                continue
            log(msg)

            ok2, msg2, data = browser.checkin(CHECKIN_REWARD)
            if not ok2:
                log(f"{msg2}，重试一次", "WARN")
                time.sleep(3)
                ok2, msg2, data = browser.checkin(CHECKIN_REWARD)
            if ok2:
                log(msg2, "SUCCESS")
                item["ok"] = True
                item["msg"] = msg2
                ok_count += 1
            else:
                log(msg2, "ERROR")
                item["msg"] = msg2
                fail_count += 1

            if WITHDRAW_ENABLE and item["ok"]:
                w_ok, w_msg = browser.withdraw(WITHDRAW_POINTS, WITHDRAW_TARGET)
                if w_ok is not None:
                    log(w_msg, "SUCCESS" if w_ok else "WARN")
        except Exception:
            log("处理异常：\n" + traceback.format_exc(), "ERROR")
            item["msg"] = "运行异常"
            fail_count += 1
        finally:
            if browser is not None:
                browser.quit()
        results.append(item)

        if idx < len(accounts):
            delay = ACCOUNT_DELAY + random.randint(0, 5)
            log(f"等待 {delay} 秒后处理下一个账号")
            time.sleep(delay)

    log("=" * 46)
    for r in results:
        flag = "✅" if r["ok"] else "❌"
        log(f"{flag} {r['user']}：{r['msg']}")
    log(f"合计：成功 {ok_count}，失败 {fail_count}")

    write_step_summary(results, ok_count, fail_count)
    maybe_notify(results, ok_count, fail_count)
    return 0 if fail_count == 0 else 1


PUSH_MAX_DETAILS = 20          # PushPlus 单条上限 2 万字，明细只列失败账号并截断


def _push_details(results):
    """推送里只列失败账号，最多 PUSH_MAX_DETAILS 条；全部成功时返回空列表。"""
    failed = [r for r in results if not r["ok"]]
    return failed[:PUSH_MAX_DETAILS], max(0, len(failed) - PUSH_MAX_DETAILS)


def build_push_html(results, ok_count, fail_count):
    """PushPlus 卡片版内容。全部用行内样式，微信/QQ 内置浏览器都能正常渲染。"""
    t = time.strftime("%Y-%m-%d %H:%M:%S")
    reward = "500 积分" if CHECKIN_REWARD == "point" else "1 张抽奖券"
    headline = "全部签到成功" if fail_count == 0 else f"有 {fail_count} 个账号失败"
    shown, omitted = _push_details(results)

    parts = [
        '<div style="max-width:520px;width:100%;box-sizing:border-box;margin:0 auto;'
        'padding:16px 13px 18px;background:#f4f6fb;border-radius:12px;'
        'font-family:-apple-system,BlinkMacSystemFont,\'PingFang SC\',\'Microsoft YaHei\',sans-serif;">',

        # 顶部渐变条
        '<div style="border-radius:14px;padding:17px 18px;color:#fff;'
        'background:linear-gradient(135deg,#4263eb 0%,#7048e8 100%);">'
        '<div style="font-size:11px;letter-spacing:2px;opacity:.78;">RAINYUN · 每日签到</div>'
        '<div style="font-size:21px;font-weight:700;margin-top:8px;letter-spacing:1px;">'
        + headline +
        '</div>'
        '<div style="font-size:12px;margin-top:8px;opacity:.85;">' + t + '</div>'
        '</div>',

        # 三格统计（flex 自适应，窄屏也不会被切掉）
        '<div style="display:flex;margin-top:11px;">'
        '<div style="flex:1;min-width:0;background:#ffffff;border-radius:12px;'
        'padding:12px 4px;text-align:center;margin-right:6px;">'
        '<div style="font-size:11px;color:#98a2b3;">成功</div>'
        '<div style="font-size:22px;font-weight:700;color:#12b76a;line-height:1.35;">'
        + str(ok_count) + '</div></div>'
        '<div style="flex:1;min-width:0;background:#ffffff;border-radius:12px;'
        'padding:12px 4px;text-align:center;margin-right:6px;">'
        '<div style="font-size:11px;color:#98a2b3;">失败</div>'
        '<div style="font-size:22px;font-weight:700;color:#f04438;line-height:1.35;">'
        + str(fail_count) + '</div></div>'
        '<div style="flex:1;min-width:0;background:#ffffff;border-radius:12px;'
        'padding:12px 4px;text-align:center;">'
        '<div style="font-size:11px;color:#98a2b3;">本次奖励</div>'
        '<div style="font-size:14px;font-weight:700;color:#364fc7;line-height:1.9;'
        'white-space:nowrap;">' + reward + '</div></div>'
        '</div>',

        # 分隔标签
        '<div style="font-size:12px;color:#98a2b3;margin:15px 0 0 2px;">'
        + ("失败明细" if shown else "签到明细") + '</div>',
    ]

    for r in shown:
        parts.append(
            '<div style="background:#fff5f5;border-left:3px solid #f04438;'
            'border-radius:10px;padding:11px 13px;margin-top:8px;">'
            '<div style="font-size:14px;font-weight:600;color:#1f2937;">'
            + "❌ " + _esc(str(r["user"])) + '</div>'
            '<div style="font-size:12px;color:#667085;line-height:1.7;margin-top:3px;">'
            + _esc(str(r["msg"])) + '</div></div>'
        )
    if not shown:
        parts.append(
            '<div style="background:#e7f8ef;border-left:3px solid #12b76a;'
            'border-radius:10px;padding:11px 13px;margin-top:8px;font-size:13px;'
            'color:#1f2937;">全部账号签到成功</div>'
        )
    if omitted:
        parts.append(
            '<div style="font-size:12px;color:#98a2b3;margin-top:10px;text-align:center;">'
            f'另有 {omitted} 个失败账号未列出，详见 Actions 日志</div>'
        )

    parts.append(
        '<div style="text-align:center;font-size:11px;color:#b0b8c4;'
        'margin-top:14px;padding-top:10px;border-top:1px solid #e6e9f0;">'
        '由 GitHub Actions 自动执行</div></div>'
    )
    return "".join(parts)


def maybe_notify(results, ok_count, fail_count):
    """有配置推送渠道时，把结果推一份（PushPlus / Server酱 / Bark / 钉钉 / 飞书 / TG / SMTP）。"""
    if push_send is None:
        log("未找到 notify.py，跳过推送", "WARN")
        return
    title = f"雨云签到：成功 {ok_count} / 失败 {fail_count}"
    lines = [f"时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
             f"奖励：{'积分(500)' if CHECKIN_REWARD == 'point' else '抽奖券'}"]
    shown, omitted = _push_details(results)
    for r in shown:
        lines.append(f"❌ {r['user']}：{r['msg']}")
    if not shown:
        lines.append("全部账号签到成功")
    if omitted:
        lines.append(f"另有 {omitted} 个失败账号未列出，详见 Actions 日志")
    html = build_push_html(results, ok_count, fail_count)
    try:
        push_send(title, "\n".join(lines), html)
    except TypeError:
        # 兼容旧版 notify.py（只接受两个参数）
        push_send(title, "\n".join(lines))
    except Exception as e:
        log(f"推送异常：{e}", "WARN")


def write_step_summary(results, ok_count, fail_count):
    """GitHub Actions 运行结果写进 Job Summary，方便手机上看。"""
    path = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
    if not path:
        return
    try:
        lines = [
            "## 雨云每日签到",
            "",
            f"- 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"- 奖励：{'积分(500)' if CHECKIN_REWARD == 'point' else '抽奖券'}",
            f"- 结果：成功 **{ok_count}** / 失败 **{fail_count}**",
            "",
            "| 账号 | 结果 | 说明 |",
            "| --- | --- | --- |",
        ]
        for r in results:
            lines.append(f"| {r['user']} | {'✅' if r['ok'] else '❌'} | {r['msg']} |")
        with open(path, "a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
    except Exception as e:
        log(f"写 Job Summary 失败：{e}", "WARN")


if __name__ == "__main__":
    sys.exit(main())

# ============================================================================
# GitHub Actions 部署（推荐：不需要本地算力，跑在 GitHub 机器上）
# ----------------------------------------------------------------------------
# 仓库结构：
#   rainyun.py                       本脚本
#   .github/workflows/rainyun.yml    定时任务（另附）
#
# 1) 仓库 Settings → Secrets and variables → Actions → New repository secret
#      名称：RAINYUN
#      值  ：账号1#密码1@账号2#密码2      （多账号用 @ 分隔）
#      密码里如果含 # 或 @，改用 "账号:密码" 这种分隔写法
#
# 2) 可选：在 Variables（不是 Secrets）里加 CHECKIN_REWARD=ticket 领抽奖券
#
# 3) Actions 页签点 “Rainyun Checkin” → Run workflow 手动跑一次验证
#
# 4) 说明：
#   · 定时用 UTC，实际 cron 见 yml 文件里的注释
#   · Cap 验证码检测无头环境，CI 里必须用 Xvfb 有头模式（yml 已用 xvfb-run 启动）
#   · 不要注入 stealth / 指纹脚本、不要改 UA：干净浏览器通过率最高
#   · 全部逻辑在真实浏览器页面里完成，无需任何打码 / OCR / AI 接口
#   · 每个账号约 15~25 秒（含验证等待），76 个账号约 20~35 分钟，低于 6 小时上限
# ============================================================================
