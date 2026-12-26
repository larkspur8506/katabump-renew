#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
katabump 自动登录续期（GitHub Actions）

Turnstile 过盾策略对齐佬王 eooce/Auto-Renew-Bothosting 2026-12-24 版
(2026-12-24-swiftshader-tz-v2)：
  - Linux/Xvfb 下启用 SwiftShader WebGL（无 GPU 的 WebGL=none 是强机器人信号）
  - 浏览器时区对齐出口 IP（按 ipinfo 动态确定，避免时区与 IP 不一致）
  - 以 Turnstile token（window.turnstile.getResponse / 隐藏域）判定是否通过
  - 四种点击方式轮换（uc_gui_click_captcha → cdp.solve_captcha → xdotool → cdp.click_captcha），
    每轮只点一次、间隔 10~13 秒，组件未渲染时只等不点
  - 代理场景禁用非代理 UDP（WebRTC 防泄漏）
"""

import os
import time
import random
import shutil
import subprocess
import requests
from seleniumbase import SB

SCRIPT_VERSION = "2026-12-26-swiftshader-tz"

# 从环境变量获取账号密码和 TG 配置
EMAIL        = os.environ.get("KATABUMP_EMAIL") or ""    # 登录邮箱
PASSWORD     = os.environ.get("KATABUMP_PASSWORD") or "" # 账号密码
TG_CHAT_ID   = os.environ.get("TG_CHAT_ID") or ""        # tg通知 chat id(可选)
TG_BOT_TOKEN = os.environ.get("TG_BOT_TOKEN") or ""      # tg通知bot token(可选)

BASE_URL = "https://dashboard.katabump.com"  # 网站链接

# 时区：优先按出口 IP 动态查；兜底可用 TURNSTILE_TZ 覆盖
FALLBACK_TZ = os.environ.get("TURNSTILE_TZ") or "America/Los_Angeles"

# ---- Turnstile 轮询参数（同 eooce 默认值）----
FIRST_WAIT   = 8.0    # 首次点击前的等待秒数
CLICK_RETRY  = 10.0   # 两次点击的基础间隔
CLICK_JITTER = 3.0    # 随机抖动，避免点击节奏过于规律
XPAD         = 30     # 组件左缘到复选框中心的像素偏移


#  Telegram 推送模块
def send_tg_message(status_icon, status_text, time_left=""):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        print("ℹ️ 未配置 TG_BOT_TOKEN 或 TG_CHAT_ID，跳过 Telegram 推送。")
        return

    # 获取北京时间 (UTC+8)
    local_time = time.gmtime(time.time() + 8 * 3600)
    current_time_str = time.strftime("%Y-%m-%d %H:%M:%S", local_time)

    # 邮箱脱敏：保留用户名前2位和后2位，中间用****代替
    if '@' in EMAIL:
        name, domain = EMAIL.split('@', 1)
        if len(name) > 4:
            masked_email = f"{name[:2]}****{name[-2:]}@{domain}"
        else:
            masked_email = f"{name}@{domain}"
    else:
        masked_email = EMAIL[:2] + '****'

    text = (
        f"🇫🇷 katabump 续期通知\n\n"
        f"{status_icon} {status_text}\n"
        f"👤 续期账户: {masked_email}\n"
        f"⏱️ 续期时间: {current_time_str}"
    )

    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TG_CHAT_ID,
        "text": text
    }

    try:
        r = requests.post(url, json=payload, timeout=10)
        if r.status_code == 200:
            print("📩 Telegram 通知发送成功！")
        else:
            print(f"⚠️ Telegram 通知发送失败: {r.text}")
    except Exception as e:
        print(f"⚠️ Telegram 通知发送异常: {e}")


# ---------- 基础工具 ----------
def js(sb, script, default=None, errors=None):
    """执行注入 JS；execute_script 失败时退回 sb.cdp.evaluate。"""
    try:
        result = sb.execute_script(script)
        return default if result is None else result
    except Exception as e:
        if errors is not None:
            errors.append(f"execute_script: {type(e).__name__}: {e}")
        try:
            result = sb.cdp.evaluate("(function(){ " + script + " })()")
            return default if result is None else result
        except Exception as e2:
            if errors is not None:
                errors.append(f"cdp.evaluate: {type(e2).__name__}: {e2}")
            return default


LOGIN_FORM_JS = """
return document.querySelector('input[type="email"], input[name="email"]') !== null;
"""

# Turnstile token（官方 JS 接口 或 表单隐藏域），未通过时为空串
TURNSTILE_TOKEN_JS = """
try { if (window.turnstile && window.turnstile.getResponse) {
        var t = window.turnstile.getResponse(); if (t) return t; } } catch (e) {}
var el = document.querySelector('input[name="cf-turnstile-response"]');
return el ? (el.value || '') : '';
"""

TURNSTILE_EXISTS_JS = """
return document.querySelector(
    'input[name="cf-turnstile-response"], iframe[src*="challenges.cloudflare.com"], .cf-turnstile'
) !== null;
"""

# 定位复选框组件，返回其左缘 + 复选框中心处的视口坐标
TS_COORDS_JS = """
function findWidget(root) {
    var els = root.querySelectorAll(
        'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]');
    for (var i = 0; i < els.length; i++) {
        var r = els[i].getBoundingClientRect();
        if (r.width > 50 && r.height > 20) return els[i];
    }
    var all = root.querySelectorAll('*');
    for (var j = 0; j < all.length; j++) {
        if (all[j].shadowRoot) {
            var f = findWidget(all[j].shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
function boxFromTokenInput() {
    var el = document.querySelector('input[name="cf-turnstile-response"]');
    var cur = el ? el.parentElement : null;
    for (var k = 0; k < 6 && cur; k++) {
        var r = cur.getBoundingClientRect();
        if (r.width > 100 && r.width < 600 && r.height > 30 && r.height < 140) return cur;
        cur = cur.parentElement;
    }
    return null;
}
var hit = findWidget(document) || boxFromTokenInput();
if (!hit) return null;
var hr = hit.getBoundingClientRect();
if (hr.y < 0 || hr.y + hr.height > window.innerHeight) {
    try { hit.scrollIntoView({block: "center"}); } catch (e) {}
    hr = hit.getBoundingClientRect();
}
return {cx: Math.round(hr.x + %d), cy: Math.round(hr.y + hr.height / 2)};
"""

# 现场状态快照：iframe 是否可见/位置、容器尺寸、token 长度、窗口几何与环境指纹
TURNSTILE_STATE_JS = """
function findWidget(root) {
    var els = root.querySelectorAll(
        'iframe[src*="challenges.cloudflare.com"], .cf-turnstile, [id*="cf-chl"]');
    for (var i = 0; i < els.length; i++) {
        var r = els[i].getBoundingClientRect();
        if (r.width > 50 && r.height > 20) return els[i];
    }
    var all = root.querySelectorAll('*');
    for (var j = 0; j < all.length; j++) {
        if (all[j].shadowRoot) {
            var f = findWidget(all[j].shadowRoot);
            if (f) return f;
        }
    }
    return null;
}
var w = findWidget(document);
var ifr = null, ifrSrc = '';
if (w && w.tagName === 'IFRAME') {
    var wr = w.getBoundingClientRect();
    ifr = {x: Math.round(wr.x), y: Math.round(wr.y), w: Math.round(wr.width), h: Math.round(wr.height)};
    ifrSrc = (w.src || '').slice(0, 90);
}
var inp = document.querySelector('input[name="cf-turnstile-response"]');
var box = inp && inp.parentElement ? inp.parentElement.firstElementChild : null;
var allIfr = document.querySelectorAll('iframe').length;
var tok = '';
try { if (window.turnstile && window.turnstile.getResponse) tok = window.turnstile.getResponse() || ''; } catch (e) {}
if (!tok && inp) tok = inp.value || '';
var wrapRect = null;
if (inp && inp.parentElement) {
    var wr2 = inp.parentElement.getBoundingClientRect();
    wrapRect = {x: Math.round(wr2.x), y: Math.round(wr2.y), w: Math.round(wr2.width), h: Math.round(wr2.height)};
}
var env = {};
try {
    env.tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
    env.wd = navigator.webdriver;
    env.lang = navigator.language;
    env.focus = document.hasFocus();
    env.vis = document.visibilityState;
    var c = document.createElement('canvas');
    var g = c.getContext('webgl') || c.getContext('experimental-webgl');
    if (g) {
        var d = g.getExtension('WEBGL_debug_renderer_info');
        env.gl = d ? g.getParameter(d.UNMASKED_RENDERER_WEBGL) : 'webgl';
    } else { env.gl = 'none'; }
} catch (e) { env.err = String(e); }
return {iframe: ifr, iframeSrc: ifrSrc, iframes: allIfr,
        box: box ? [box.offsetWidth, box.offsetHeight, box.innerHTML.length] : null,
        present: !!inp, wrapRect: wrapRect,
        token: tok.length, ts: typeof window.turnstile,
        env: env,
        win: [window.screenX, window.screenY, window.outerHeight, window.innerHeight, window.devicePixelRatio]};
"""


def diag_turnstile_dom(sb, errors=None):
    """Turnstile 定位失败时的现场诊断快照"""
    snap = js(sb, """
        var out = [];
        var ifr = document.querySelectorAll('iframe');
        out.push('top-doc iframes: ' + ifr.length);
        for (var i = 0; i < ifr.length; i++) {
            var r = ifr[i].getBoundingClientRect();
            out.push('iframe w=' + Math.round(r.width) + ' h=' + Math.round(r.height) + ' src=' + (ifr[i].src || '').slice(0, 90));
        }
        var ts = document.querySelectorAll('[class*="turnstile"], [id*="turnstile"], input[name="cf-turnstile-response"]');
        out.push('turnstile-ish elements: ' + ts.length);
        out.push('title=' + document.title + ' url=' + location.href);
        out.push('window.turnstile=' + (typeof window.turnstile) + ' readyState=' + document.readyState);
        return out.join('\\n');
    """, "")
    for line in str(snap).splitlines():
        print("   [diag] " + line)
    if errors:
        for err in errors:
            print("   [diag][exec-error] " + str(err)[:200])


def _cdp_turnstile_iframes(sb):
    """用 CDP 穿透 closed shadow root 找 Turnstile iframe（JS 看不到 closed shadow）"""
    try:
        doc = sb.driver.execute_cdp_cmd("DOM.getDocument", {"depth": -1, "pierce": True})
    except Exception:
        return None
    out = []

    def walk(n):
        if n.get("nodeName") == "IFRAME":
            attrs = n.get("attributes") or []
            src = ""
            for i in range(0, len(attrs) - 1, 2):
                if attrs[i] == "src":
                    src = attrs[i + 1]
            if "cloudflare" in src or "challenge" in src:
                box = None
                try:
                    m = sb.driver.execute_cdp_cmd(
                        "DOM.getBoxModel", {"nodeId": n.get("nodeId")})["model"]["border"]
                    box = [round(m[0]), round(m[1]), round(m[2] - m[0]), round(m[5] - m[1])]
                except Exception:
                    pass
                out.append({"src": src[:110], "box": box,
                            "hasDoc": bool(n.get("contentDocument"))})
        for c in (n.get("children") or []):
            walk(c)
        for c in (n.get("shadowRoots") or []):
            walk(c)

    walk(doc.get("root", {}))
    return out


def apply_timezone(sb, tz):
    """把浏览器时区对齐出口 IP，避免 Turnstile 时区不一致判定。"""
    if not tz:
        return
    try:
        sb.driver.execute_cdp_cmd("Emulation.setTimezoneOverride", {"timezoneId": tz})
    except Exception:
        pass


def wait_turnstile_present(sb, timeout=12, interval=1.0):
    """Turnstile 脚本异步渲染，轮询等待组件出现。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if js(sb, TURNSTILE_EXISTS_JS, False):
            return True
        time.sleep(interval)
    return False


def turnstile_token(sb):
    token = js(sb, TURNSTILE_TOKEN_JS, "")
    return token if isinstance(token, str) else ""


def _activate_window():
    """聚焦浏览器窗口，保证合成点击落在页面里（仅 X11 需要）。"""
    if os.name == "nt" or not shutil.which("xdotool"):
        return
    for cls in ["chrome", "chromium", "Chromium", "Chrome", "google-chrome"]:
        try:
            r = subprocess.run(["xdotool", "search", "--onlyvisible", "--class", cls],
                               capture_output=True, text=True, timeout=3)
            wids = [w for w in r.stdout.strip().split("\n") if w.strip()]
            if wids:
                subprocess.run(["xdotool", "windowactivate", "--sync", wids[0]],
                               timeout=3, stderr=subprocess.DEVNULL)
                time.sleep(0.2)
                return
        except Exception:
            pass
    try:
        subprocess.run(["xdotool", "getactivewindow", "windowactivate"],
                       timeout=3, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def _os_click(x, y):
    """OS 级真实鼠标点击（xdotool），返回是否真的发出点击。"""
    if not shutil.which("xdotool"):
        return False
    _activate_window()
    try:
        subprocess.run(["xdotool", "mousemove", "--sync", str(int(x)), str(int(y))],
                       timeout=3, stderr=subprocess.DEVNULL)
        time.sleep(0.15)
        r = subprocess.run(["xdotool", "click", "1"], timeout=2, stderr=subprocess.DEVNULL)
        return r.returncode == 0
    except Exception:
        try:
            return os.system(f"xdotool mousemove {int(x)} {int(y)} click 1 2>/dev/null") == 0
        except Exception:
            return False


def _click_turnstile(sb, locate_timeout=10, xpad=XPAD):
    """Tier 2: 视口坐标换算成屏幕坐标后 OS 级点击（含 DPI 缩放校正）。"""
    coords = None
    errors = []
    deadline = time.time() + locate_timeout
    while time.time() < deadline:
        coords = js(sb, TS_COORDS_JS % xpad, None, errors)
        if coords:
            break
        time.sleep(1)
    if not coords:
        print("⚠️ 无法定位 Turnstile 坐标, 打印现场诊断:")
        diag_turnstile_dom(sb, errors)
        return False

    try:
        wi = js(sb, "return '' + (window.screenX || 0) + '|' + (window.screenY || 0) + '|' +"
                    " window.outerHeight + '|' + window.innerHeight + '|' +"
                    " (window.devicePixelRatio || 1);", "")
        parts = str(wi).split("|")
        sx, sy = int(parts[0] or 0), int(parts[1] or 0)
        bar = int(parts[2] or 800) - int(parts[3] or 768)   # 浏览器边框高度
        dpr = float(parts[4] or 1) or 1.0
        ax = int(coords["cx"]) + sx
        ay = int(coords["cy"]) + sy + bar
        print(f"🖱️ 底层点击 Turnstile ({ax}, {ay}) [dpr={dpr}]")
        _os_click(ax, ay)
        time.sleep(3)
        return True
    except Exception as e:
        print(f"⚠️ 底层点击失败: {e}")
        return False


def click_turnstile(sb, tier=0, locate_timeout=10, xpad=XPAD):
    """单次点击尝试，按 tier 轮换方式（每轮只点一次，不连点，避免打断验证）：
    0: driver.uc_gui_click_captcha() —— SeleniumBase 官方 UC 方案（pyautogui 真实点击）
    1: sb.cdp.solve_captcha()        —— CDP 可信点击
    2: OS 级坐标点击（xdotool，含 dpr 校正）
    3: sb.cdp.click_captcha()        —— 兜底
    返回是否真的发出了点击（token 是否出现由外层轮询判断）。
    """
    drv = getattr(sb, "driver", None)
    cdp = getattr(sb, "cdp", None)

    if tier == 0:
        if drv is not None and hasattr(drv, "uc_gui_click_captcha"):
            try:
                print("🖱️ 调用 driver.uc_gui_click_captcha() ...")
                drv.uc_gui_click_captcha()
                return True
            except Exception as e:
                print(f"⚠️ uc_gui_click_captcha 出错: {e}")
        return False

    if tier == 1:
        if cdp is not None and hasattr(cdp, "solve_captcha"):
            try:
                print("🖱️ 调用 sb.cdp.solve_captcha() ...")
                cdp.solve_captcha()
                return True
            except Exception as e:
                print(f"⚠️ solve_captcha 出错: {e}")
        return False

    if tier == 2:
        if _click_turnstile(sb, locate_timeout=locate_timeout, xpad=xpad):
            return True
        return False

    if tier == 3:
        if cdp is not None and hasattr(cdp, "click_captcha"):
            try:
                print("🖱️ 调用 sb.cdp.click_captcha() ...")
                cdp.click_captcha()
                return True
            except Exception as e:
                print(f"⚠️ click_captcha 出错: {e}")
        return False
    return False


def solve_turnstile(sb, timeout=120, tag="Turnstile", first_wait=FIRST_WAIT,
                    click_retry=CLICK_RETRY, click_jitter=CLICK_JITTER, xpad=XPAD):
    """轮询 token；每轮最多点一次，轮换 4 种点击方式；点击后等满一轮看 token。
    组件不可见（invisible/managed 模式）时不点击，只等 token 自动出现。
    """
    if turnstile_token(sb):
        return True

    deadline = time.time() + timeout
    next_click = time.time() + first_wait
    clicks = 0
    attempts = 0
    while time.time() < deadline:
        if turnstile_token(sb):
            print(f"✅ {tag}已通过(已获取 token)")
            return True
        if time.time() >= next_click:
            clicks += 1
            apply_timezone(sb, CURRENT_TZ)  # 时区覆盖可能在点击/重连后丢失, 每轮重设
            st = js(sb, TURNSTILE_STATE_JS, {}) or {}
            print(f"🔎 第 {clicks} 轮状态: present={st.get('present')} iframe={st.get('iframe')} "
                  f"wrap={st.get('wrapRect')} box={st.get('box')} token={st.get('token')} "
                  f"ts={st.get('ts')} win={st.get('win')} env={st.get('env')}")
            cdp_ifr = _cdp_turnstile_iframes(sb)
            if cdp_ifr is not None:
                print(f"🔎 CDP 穿透 iframe: {cdp_ifr}")
            if st.get("present") or st.get("iframe"):
                tier = attempts % 4
                attempts += 1
                print(f"🖱️ 第 {clicks} 次点击 Turnstile 验证框 (方式 {tier + 1}/4)...")
                click_turnstile(sb, tier=tier, xpad=xpad)
                try:
                    sb.save_screenshot("turnstile_debug.png")
                    time.sleep(1.5)
                    sb.save_screenshot("turnstile_after.png")
                except Exception:
                    pass
            else:
                print(f"⏳ {tag}组件尚未渲染, 不点击, 等待 token...")
            next_click = time.time() + click_retry + random.uniform(0, click_jitter)
        time.sleep(2)
    ok = bool(turnstile_token(sb))
    print(f"{'✅' if ok else '❌'} {tag}{'已通过' if ok else '未通过'}")
    return ok


def handle_turnstile(sb, timeout=120, tag="Turnstile"):
    print("🛡️ 处理 Turnstile 验证...")
    return solve_turnstile(sb, timeout=timeout, tag=tag, first_wait=FIRST_WAIT)


def js_fill_input(sb, selector, text):
    safe_text = text.replace('\\', '\\\\').replace('"', '\\"')
    sb.execute_script(f"""
    (function(){{
        var el = document.querySelector('{selector}');
        if (!el) return;
        var nativeInputValueSetter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, "value").set;
        if (nativeInputValueSetter) {{
            nativeInputValueSetter.call(el, "{safe_text}");
        }} else {{
            el.value = "{safe_text}";
        }}
        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
    }})()
    """)


def _has_login_form(sb) -> bool:
    try:
        return bool(js(sb, LOGIN_FORM_JS, False))
    except Exception:
        return False


def _dump_singbox_log(tag=""):
    try:
        with open("sing-box.log", "r", errors="ignore") as f:
            lines = f.read().splitlines()[-12:]
        print(f"🧾 sing-box.log[{tag}]: " + " | ".join(lines[-12:]))
    except Exception as e:
        print(f"🧾 读取 sing-box.log 失败: {e}")


def _proxy_preflight(proxy_str):
    for url in ("https://api.ipify.org", "https://api.ip.sb/ip", BASE_URL + "/auth/login"):
        try:
            r = subprocess.run(["curl", "-sS", "-m", "20", "-x", proxy_str, "-o", "/dev/null",
                                "-w", "%{http_code} %{remote_ip} err=%{errormsg}", url],
                               capture_output=True, text=True, timeout=30)
            print(f"🔎 代理自检 {url} -> rc={r.returncode} {r.stdout.strip()} | {r.stderr.strip()[:200]}")
        except Exception as e:
            print(f"🔎 代理自检 {url} -> 异常 {e}")


def detect_exit_info(proxy_str=""):
    """通过代理查出口 IP 与时区（ipinfo），失败则回退取 IP + 默认时区。"""
    proxies = None
    if proxy_str:
        proxies = {"http": proxy_str, "https": proxy_str}
    ip, tz = "", ""
    try:
        r = requests.get("https://ipinfo.io/json", proxies=proxies, timeout=15)
        if r.status_code == 200:
            data = r.json()
            ip = data.get("ip") or ""
            tz = data.get("timezone") or ""
    except Exception as e:
        print(f"⚠️ ipinfo 查询失败: {e}")
    if not ip:
        try:
            r = requests.get("https://api.ip.sb/ip", proxies=proxies, timeout=15)
            ip = r.text.strip()
        except Exception:
            pass
    return ip, (tz or FALLBACK_TZ)


CURRENT_TZ = FALLBACK_TZ


#  账户登录
def login(sb) -> bool:
    print(f"🌐 打开登录页面: {BASE_URL}/auth/login")
    sb.uc_open_with_reconnect(BASE_URL + "/auth/login", reconnect_time=8)
    try:
        sb.wait_for_ready_state_complete()
    except Exception:
        pass
    apply_timezone(sb, CURRENT_TZ)
    time.sleep(4)

    # 阶段一：先过 Cloudflare 整页挑战（"Performing security verification" 页含 Turnstile），
    # 或页面本身就是登录表单（无需挑战）。
    deadline = time.time() + 100
    last_solve = 0
    while time.time() < deadline:
        if _has_login_form(sb):
            print("✅ 已进入登录表单页")
            break
        cur_url = sb.get_current_url() or ""
        if cur_url.startswith("chrome-error://"):
            print(f"❌ 浏览器无法加载页面（代理链路异常）: {cur_url}")
            _dump_singbox_log("加载失败")
            return False
        if js(sb, TURNSTILE_EXISTS_JS, False):
            if time.time() - last_solve > 30:
                print("🛡️ 检测到 Cloudflare 验证页，处理 Turnstile...")
                last_solve = time.time()
                if handle_turnstile(sb, timeout=90, tag="CF挑战"):
                    print("✅ CF 挑战已通过，等待登录表单...")
                    time.sleep(3)
                    continue
                else:
                    print("⚠️ 本轮 CF 挑战未通过，继续等待...")
        time.sleep(2)

    if not _has_login_form(sb):
        print("❌ 页面未加载出登录表单")
        print(f"  当前 URL: {sb.get_current_url()}")
        print(f"  当前标题: {sb.get_title() or ''}")
        try:
            sb.save_screenshot("login_load_fail.png")
        except Exception:
            pass
        _dump_singbox_log("登录页失败")
        return False

    apply_timezone(sb, CURRENT_TZ)

    print("🍪 关闭可能的 Cookie 弹窗...")
    try:
        for btn in sb.find_elements("button"):
            if "Accept" in (btn.text or ""):
                btn.click()
                time.sleep(0.5)
                break
    except Exception:
        pass

    print("📧 填写邮箱...")
    js_fill_input(sb, 'input[type="email"]', EMAIL)
    time.sleep(0.5)

    print("🔑 填写密码...")
    js_fill_input(sb, 'input[type="password"]', PASSWORD)
    time.sleep(1)

    # 阶段二：登录表单上的人机验证
    if wait_turnstile_present(sb, timeout=10):
        if not handle_turnstile(sb, timeout=90, tag="登录表单"):
            print("❌ 登录界面的 Turnstile 验证失败")
            try:
                sb.save_screenshot("login_turnstile_fail.png")
            except Exception:
                pass
            return False
    else:
        print("ℹ️ 登录表单未检测到 Turnstile")

    print("🖱️ 回车提交登录...")
    try:
        sb.press_keys('input[type="password"]', '\n')
    except Exception:
        sb.click('button[type="submit"]')

    print("⏳ 等待登录跳转...")
    for _ in range(15):
        time.sleep(1)
        cur_url = sb.get_current_url().split('?')[0].lower()
        if cur_url.startswith(f"{BASE_URL}/dashboard") or "dashboard | katabump" in (sb.get_title() or "").lower():
            break

    cur_url = sb.get_current_url().split('?')[0].lower()
    page_title = sb.get_title() or ""
    if cur_url.startswith(f"{BASE_URL}/dashboard") or "dashboard | katabump" in page_title.lower():
        print(f"✅ 登录成功！(URL: {sb.get_current_url()}, Title: {page_title})")
        return True

    print(f"❌ 登录失败，页面未跳转到账户页。(URL: {sb.get_current_url()}, Title: {page_title})")
    try:
        sb.save_screenshot("login_failed.png")
    except Exception:
        pass
    return False


# ===== 自动续期流程 =====

def _read_alert(sb):
    """读取页面第一个 Bootstrap alert 的文本，找不到返回空串"""
    try:
        el = sb.find_element("div.alert", timeout=4)
        return (el.text or "").strip()
    except Exception:
        return ""


def _goto_server_detail(sb) -> bool:
    """在 Dashboard 首页查找并点击 See 进入服务器详情页"""
    print("\n🖥️  正在进入服务器续期页...")
    time.sleep(5)

    # 检查页面顶部是否已有"还无法续期"全局提示
    alert_text = _read_alert(sb)
    if alert_text and "can't renew" in alert_text.lower():
        print(f"ℹ️  页面顶部提示: {alert_text}")
        send_tg_message("ℹ️", "⚠️ 未到续期时间", alert_text)
        return False

    # 多种选择器尝试查找 See 链接
    selectors = [
        'a[href*="/servers/edit?id="]',
        'td a[href*="/servers/edit"]',
        'table a[href*="/servers/edit"]',
        'table td a',
    ]

    see_link = None
    for sel in selectors:
        try:
            see_link = sb.find_element(sel, timeout=8)
            print(f"✅ 通过选择器找到链接: {sel}")
            break
        except Exception:
            continue

    # 选择器全部失败，尝试通过文本内容查找
    if see_link is None:
        print("⚠️ 选择器未命中，尝试文本匹配...")
        try:
            for a in sb.find_elements("a"):
                if (a.text or "").strip().lower() == "see":
                    see_link = a
                    print("✅ 通过文本 'See' 找到链接")
                    break
        except Exception:
            pass

    if see_link is None:
        # 打印调试信息帮助排查
        cur_url = sb.get_current_url()
        title = sb.get_title() or ""
        print("❌ 未找到 'See' 链接")
        print(f"当前 URL: {cur_url}")
        print(f"页面标题: {title}")
        try:
            links = sb.find_elements("a")
            print(f"     页面共 {len(links)} 个链接:")
            for a in links[:20]:
                href = a.get_attribute("href") or ""
                txt  = (a.text or "").strip()[:30]
                if href:
                    print(f"       - [{txt}] -> {href}")
        except Exception:
            pass
        try:
            sb.save_screenshot("servers_page_fail.png")
        except Exception:
            pass
        return False

    print("🖱️  点击 'See' 进入服务器详情页...")
    see_link.click()
    time.sleep(5)
    print(f"📄 当前页面: {sb.get_current_url()}")
    return True


def _open_renew_modal(sb) -> bool:
    """滚动到 Renew 按钮并点击，打开模态框"""
    print("\n🔄 查找 Renew 按钮...")
    try:
        renew_btn = sb.find_element('button[data-bs-target="#renew-modal"]', timeout=10)
    except Exception:
        try:
            renew_btn = sb.find_element('button.btn.btn-outline-primary', timeout=5)
        except Exception:
            print("  ❌ 未找到 Renew 按钮")
            return False

    sb.execute_script("""
        (function(){
            var btn = document.querySelector('button[data-bs-target="#renew-modal"]')
                     || document.querySelector('button.btn.btn-outline-primary');
            if (btn) btn.scrollIntoView({behavior:'smooth',block:'center'});
        })()
    """)
    time.sleep(0.8)
    renew_btn.click()
    print("🖱️ 已点击 Renew 按钮，等待确认框...")
    time.sleep(3)

    try:
        sb.find_element('div.modal.show', timeout=5)
        print("✅ Renew 模态框已弹出")
        return True
    except Exception:
        print("⚠️ 模态框未弹出")
        return False


def _submit_renew(sb):
    """点击模态框内的 Renew 提交按钮"""
    print("🖱️  点击模态框中的 Renew 按钮...")
    try:
        submit = sb.find_element('div.modal-footer button.btn.btn-primary', timeout=10)
        submit.click()
    except Exception:
        sb.execute_script("""
            (function(){
                var m = document.querySelector('button.btn.btn-primary');
                if (!m) return;
                var bs = m.querySelectorAll('button');
                for (var i = 0; i < bs.length; i++)
                    if (/renew/i.test(bs[i].textContent)) bs[i].click();
            })()
        """)
    time.sleep(8)


def _check_renew_result(sb):
    """读取页面 alert 提示，判断续期结果并推送 TG 通知"""
    print("\n📋 检查续期结果...")
    alert_text = _read_alert(sb)
    if not alert_text:
        time.sleep(3)
        alert_text = _read_alert(sb)

    if alert_text:
        print(f"📩 页面提示: {alert_text}")
        low = alert_text.lower()
        if "can't renew" in low or "unable" in low:
            send_tg_message("⏳", "未到续期时间", alert_text)
        elif any(kw in low for kw in ("renewed", "success", "extended")):
            send_tg_message("✅", "续期成功", alert_text)
        else:
            send_tg_message("ℹ️", "续期操作已执行", alert_text)
    else:
        print("ℹ️ 未检测到明确的提示框，可能续期操作未生效")
        send_tg_message("ℹ️", "续期操作已执行", "未检测到明确提示")


def renew_server(sb):
    """登录成功后调用：自动进入详情页 -> Renew -> 提交"""
    print("\n" + "#" * 25)
    print("  开始自动续期流程")
    print("#" * 25)

    if not _goto_server_detail(sb):
        return

    if not _open_renew_modal(sb):
        return

    _submit_renew(sb)
    _check_renew_result(sb)


def main():
    global CURRENT_TZ

    print("#" * 25)
    print("   katabump 自动登录续期")
    print(f"   version: {SCRIPT_VERSION}")
    print("#" * 25)

    is_proxy = os.environ.get("IS_PROXY", "false").lower() == "true"
    proxy_str = ""

    sb_kwargs = {"uc": True, "headless": False, "locale_code": "en-US"}
    chrome_args = []

    if is_proxy:
        proxy_str = os.environ.get("PROXY_SERVER", "socks5://127.0.0.1:1080")
        print(f"🔗 挂载代理: {proxy_str}")
        sb_kwargs["proxy"] = proxy_str
        # 代理场景下禁止 WebRTC 走直连 UDP，避免真实 IP 泄露与出口 IP 不一致
        chrome_args.append("--force-webrtc-ip-handling-policy=disable_non_proxied_udp")
        _proxy_preflight(proxy_str)
        _dump_singbox_log("开头")
    else:
        print("🌐 未使用代理，直连访问")

    if os.name != "nt":
        # Linux/Xvfb 无 GPU: 默认 WebGL 为 none，是 Turnstile 判定机器人的强信号。
        # 用 SwiftShader 软件渲染提供 WebGL（Chrome 132+ 还需 --enable-unsafe-swiftshader）
        sb_kwargs["swiftshader"] = True
        chrome_args.append("--enable-unsafe-swiftshader")

    if chrome_args:
        sb_kwargs["chromium_arg"] = chrome_args

    ip, tz = detect_exit_info(proxy_str)
    CURRENT_TZ = tz
    print(f"📍 当前出口IP: {ip or 'unknown'}，浏览器时区: {CURRENT_TZ}")

    with SB(**sb_kwargs) as sb:
        print("✅ 浏览器已启动")
        try:
            sb.open("https://api.ipify.org")
            print(f"🌐 当前出口真实 IP: {sb.get_text('body')[:120]}")
        except Exception as e:
            print(f"⚠️ 出口 IP 检查异常: {e}")

        if login(sb):
            renew_server(sb)   # 登录成功后自动续期
        else:
            print("\n❌ 登录失败，终止后续续期操作。")
            send_tg_message("❌", "登录失败", "未知")


if __name__ == "__main__":
    main()
