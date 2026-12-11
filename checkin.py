import os
import re
import json
import traceback
import requests
from playwright.sync_api import sync_playwright

EMAIL = os.environ.get('MINIMAX_EMAIL')
PASSWORD = os.environ.get('MINIMAX_PASSWORD')
TG_BOT_TOKEN = os.environ.get('TG_BOT_TOKEN')
TG_CHAT_ID = os.environ.get('TG_CHAT_ID')
PROXY_SERVER = os.environ.get('PROXY_SERVER', '').strip()
# 可选：浏览器里复制的 Cookie（优先使用，避免账号密码登录被风控拦截）
COOKIE_RAW = os.environ.get('MINIMAX_COOKIE', '').strip()

MAX_ROUNDS = 3
POLL_INTERVAL_MS = 5000
POLLS_PER_ROUND = 4  # 4 * 5s = 20s 每轮


def send_telegram_msg(text):
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return
    url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
    payload = {"chat_id": TG_CHAT_ID, "text": text, "parse_mode": "HTML"}
    try:
        requests.post(url, json=payload, timeout=10)
    except:
        pass


def extract_points(text):
    """从按钮文案中提取积分数字，支持带千分位逗号，如 '1,000' -> '1000'"""
    match = re.search(r'[\d,]+', text)
    if not match:
        return "未知"
    return match.group().replace(',', '')


def nuke_ad_modal_only(page):
    """精准清除 'Try it now' 那种带明确按钮的广告弹窗。"""
    page.evaluate('''() => {
        const btns = Array.from(document.querySelectorAll('button'));
        const tryBtn = btns.find(b => b.innerText && b.innerText.includes('Try it now'));
        if (tryBtn) {
            const modal = tryBtn.closest('div[class*="modal"], div[class*="dialog"], div[role="dialog"]');
            if (modal) modal.remove();
        }
    }''')


def nuke_generic_overlays_safe(page):
    """清除通用遮罩，但跳过包含签到相关关键词的元素，避免误删签到面板。"""
    page.evaluate('''() => {
        const protectedKeywords = ['check-in', 'check in', 'daily check', 'streak'];
        const badElements = [
            '[class*="mask"]',
            '[class*="overlay"]',
            '[class*="blanket"]',
            '[data-connect-mobile-hint-dismiss-boundary]',
            'div[style*="z-index: 9999"]'
        ];
        document.querySelectorAll(badElements.join(', ')).forEach(el => {
            const text = (el.innerText || '').toLowerCase();
            const isProtected = protectedKeywords.some(k => text.includes(k));
            if (!isProtected) {
                el.remove();
            }
        });
    }''')


def dismiss_blocking_dialogs(page):
    """
    通用清除任何 role="dialog" 的弹窗/遮罩（包括看不见的全屏透明公告层）。
    这类弹窗即使没有明显按钮、内容不可见，也会用 fixed inset-0 + 高 z-index
    拦截整个页面的点击事件，必须在点击签到按钮前彻底清掉。
    仍然保留白名单保护，避免误删签到面板本身。
    """
    page.evaluate('''() => {
        const protectedKeywords = ['check-in', 'check in', 'daily check', 'streak'];
        document.querySelectorAll('div[role="dialog"], div[aria-modal="true"]').forEach(el => {
            const label = (el.getAttribute('aria-label') || '').toLowerCase();
            const text = (el.innerText || '').toLowerCase();
            const combined = label + ' ' + text;
            const isProtected = protectedKeywords.some(k => combined.includes(k));
            if (!isProtected) {
                el.remove();
            }
        });
    }''')


def clear_all_blockers(page):
    """一次性把三类清理都跑一遍，点击前调用最保险。"""
    nuke_ad_modal_only(page)
    nuke_generic_overlays_safe(page)
    dismiss_blocking_dialogs(page)


PWD_SELECTOR = 'input[type="password"], input[placeholder="Enter your password"]'
CHECK_SELECTOR = '[role="checkbox"], [role="radio"], input[type="checkbox"], input[type="radio"]'


def get_agree_state(page):
    """读取协议勾选框状态。返回 True / False / None(无法判断)"""
    return page.evaluate('''(sel) => {
        const el = document.querySelector(sel);
        if (!el) return null;
        if (el.tagName === 'INPUT' && typeof el.checked === 'boolean') return el.checked;
        const a = el.getAttribute('aria-checked');
        if (a !== null) return a === 'true';
        const d = el.getAttribute('data-state');
        if (d !== null) return d === 'checked';
        return null;
    }''', CHECK_SELECTOR)


def tick_agreement(page):
    """勾选协议：只在未勾选时才点，避免重复点击把勾取消。"""
    state = get_agree_state(page)
    if state is True:
        print("✅ 协议已是勾选状态")
        return

    # 方案 1：真实点击勾选控件
    try:
        page.locator(CHECK_SELECTOR).first.click(force=True, timeout=3000)
        page.wait_for_timeout(500)
        if get_agree_state(page) is not False:
            print("✅ 已点击协议勾选框")
            return
    except Exception:
        pass

    # 方案 2：点击文案左侧圆圈位置
    try:
        txt = page.get_by_text("I have read and agree", exact=False).first
        box = txt.bounding_box()
        if box:
            page.mouse.click(box["x"] - 14, box["y"] + box["height"] / 2)
            page.wait_for_timeout(500)
            if get_agree_state(page) is not False:
                print("✅ 已点击协议圆圈位置")
                return
    except Exception:
        pass

    # 方案 3：状态无法判断时，用原来的兜底脚本（之前验证过能勾上）
    if get_agree_state(page) is None:
        print("⚠️ 无法判断勾选状态，使用兜底脚本勾选...")
        page.evaluate('''() => {
            document.querySelectorAll('[role="checkbox"], [role="radio"]').forEach(el => el.click());
            const all = document.querySelectorAll('*');
            for (let el of all) {
                if (el.textContent && el.textContent.includes('I have read and agree')) {
                    let childMatch = Array.from(el.children).some(c => c.textContent && c.textContent.includes('I have read and agree'));
                    if (!childMatch) {
                        el.click();
                        if (el.parentElement) el.parentElement.click();
                        if (el.previousElementSibling) el.previousElementSibling.click();
                    }
                }
            }
        }''')
        page.wait_for_timeout(500)


def visible_continue(page):
    """返回当前页面上可见的 Continue 按钮"""
    btns = page.get_by_role("button", name="Continue", exact=True)
    for i in range(btns.count()):
        if btns.nth(i).is_visible():
            return btns.nth(i)
    return page.locator('button:has-text("Continue")').first


def password_visible(page, timeout):
    try:
        page.wait_for_selector(PWD_SELECTOR, state="visible", timeout=timeout)
        return True
    except Exception:
        return False


def attach_network_logger(page):
    """记录点击 Continue 后的接口请求/响应，用于判断是没点到还是被服务端拒绝。"""
    def on_response(resp):
        try:
            req = resp.request
            if req.resource_type not in ("xhr", "fetch"):
                return
            if "minimax" not in resp.url and "recaptcha" not in resp.url:
                return
            body = ""
            try:
                body = resp.text()[:300].replace("\n", " ")
            except Exception:
                pass
            print(f"🌐 [网络] {req.method} {resp.status} {resp.url[:150]} -> {body}")
        except Exception:
            pass

    def on_console(msg):
        if msg.type in ("error", "warning"):
            print(f"🧾 [控制台 {msg.type}] {msg.text[:200]}")

    page.on("response", on_response)
    page.on("console", on_console)


def submit_email_until_password(page, email_input):
    """点 Continue 提交邮箱，直到密码框出现。多种方式依次尝试。"""
    attach_network_logger(page)
    # 方式 1：真实点击
    print("🖱️ [方式1] 真实点击 Continue...")
    try:
        btn = visible_continue(page)
        btn.scroll_into_view_if_needed(timeout=3000)
        btn.hover(timeout=3000)
        page.wait_for_timeout(300)
        btn.click(timeout=5000)
    except Exception as e:
        print(f"⚠️ 方式1点击异常: {str(e)[:120]}")
    if password_visible(page, 12000):
        return True
    page.screenshot(path="login_after_continue_try1.png")

    # 方式 2：在邮箱框里回车
    print("🖱️ [方式2] 在邮箱输入框按 Enter...")
    try:
        email_input.click()
        page.keyboard.press("Enter")
    except Exception as e:
        print(f"⚠️ 方式2异常: {str(e)[:120]}")
    if password_visible(page, 12000):
        return True
    page.screenshot(path="login_after_continue_try2.png")

    # 方式 3：JS 直接点击 + 补发 submit
    print("🖱️ [方式3] JS 强制点击 Continue...")
    page.evaluate('''() => {
        const b = Array.from(document.querySelectorAll('button')).find(x => x.innerText.trim() === 'Continue');
        if (b) b.click();
        const f = document.querySelector('form');
        if (f && f.requestSubmit) f.requestSubmit();
    }''')
    if password_visible(page, 12000):
        return True
    page.screenshot(path="login_after_continue_try3.png")
    return False


def parse_cookie_secret(raw):
    """
    解析 MINIMAX_COOKIE，兼容三种格式：
      1. 浏览器 F12 -> Network -> 请求头里复制的 Cookie 字符串：  a=1; b=2; c=3
      2. Cookie-Editor 等插件导出的 JSON 数组：  [{"name": "...", "value": "...", "domain": "..."}]
      3. Playwright 的 storage_state JSON：  {"cookies": [...], "origins": [...]}
    返回 Playwright add_cookies 能用的列表。
    """
    raw = (raw or "").strip()
    if not raw:
        return []

    if raw.startswith("[") or raw.startswith("{"):
        data = json.loads(raw)
        items = data.get("cookies", []) if isinstance(data, dict) else data
        cookies = []
        for c in items:
            if not c.get("name"):
                continue
            ck = {
                "name": c["name"],
                "value": str(c.get("value", "")),
                "domain": c.get("domain") or ".minimax.io",
                "path": c.get("path") or "/",
                "secure": bool(c.get("secure", True)),
                "httpOnly": bool(c.get("httpOnly", False)),
            }
            same_site = str(c.get("sameSite", "")).lower()
            ck["sameSite"] = {"strict": "Strict", "lax": "Lax", "none": "None",
                              "no_restriction": "None"}.get(same_site, "Lax")
            if ck["sameSite"] == "None":
                ck["secure"] = True
            cookies.append(fix_host_prefix(ck))
        return cookies

    # 格式 1：Cookie 请求头字符串
    if raw.lower().startswith("cookie:"):
        raw = raw[7:].strip()
    cookies = []
    for part in raw.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        cookies.append({
            "name": name.strip(),
            "value": value.strip(),
            "domain": ".minimax.io",  # 覆盖 agent.minimax.io / account.minimax.io
            "path": "/",
            "secure": True,
            "sameSite": "Lax",
        })
    return [fix_host_prefix(c) for c in cookies]


def fix_host_prefix(c):
    """__Host- 前缀的 cookie 不允许带 domain，改成绑定 agent.minimax.io 的 url"""
    if c["name"].startswith("__Host-"):
        c = dict(c)
        c.pop("domain", None)
        c.pop("path", None)
        c["url"] = "https://agent.minimax.io/"
        c["secure"] = True
    return c


def is_logged_in(page):
    """未登录时页面会出现 Sign in 按钮或邮箱输入框"""
    if page.locator('input[placeholder="Enter your email"]').first.is_visible():
        return False
    if "unified-login" in page.url or "account.minimax.io" in page.url:
        return False
    for sel in ['text="Sign in"', 'text="Log in"', 'button:has-text("Sign up")']:
        try:
            if page.locator(sel).first.is_visible():
                return False
        except Exception:
            pass
    return True


def cookie_login(page):
    """
    用 MINIMAX_COOKIE 登录。返回 True 表示登录成功。
    """
    cookies = parse_cookie_secret(COOKIE_RAW)
    if not cookies:
        print("⚠️ MINIMAX_COOKIE 解析后为空，跳过 cookie 登录")
        return False

    print(f"🍪 正在注入 {len(cookies)} 个 cookie...")
    page.context.add_cookies(cookies)

    print("🌐 正在访问主页 https://agent.minimax.io/ ...")
    page.goto("https://agent.minimax.io/")
    page.wait_for_timeout(8000)
    clear_all_blockers(page)
    page.wait_for_timeout(1000)
    page.screenshot(path="after_cookie_login.png")

    if is_logged_in(page):
        print(f"✅ Cookie 登录成功！当前 URL: {page.url}")
        return True

    print("❌ Cookie 已失效（页面仍显示未登录状态）")
    return False


def do_login(page):
    """登录入口：优先 cookie，失败再尝试账号密码。"""
    if COOKIE_RAW:
        if cookie_login(page):
            return
        send_telegram_msg(
            "⚠️ <b>Minimax Cookie 已失效</b>\n\n"
            "请在浏览器重新登录 agent.minimax.io，F12 → Network → 复制任意请求的 Cookie，"
            "更新到 GitHub Secrets 的 <code>MINIMAX_COOKIE</code>。"
        )
        if not (EMAIL and PASSWORD):
            raise Exception("Cookie 已失效，且未配置账号密码，无法登录。请更新 MINIMAX_COOKIE")
        print("➡️ 尝试改用账号密码登录（可能被网站风控拦截）...")
    elif not (EMAIL and PASSWORD):
        raise Exception("未配置 MINIMAX_COOKIE，也未配置 MINIMAX_EMAIL / MINIMAX_PASSWORD")

    do_password_login(page)


def do_password_login(page):
    """执行一次完整的登录流程（只在第 1 轮调用一次）
    流程：输邮箱 -> 勾协议 -> Continue -> 出现密码框 -> 输密码 -> Continue
    """
    print("🌐 正在访问主页 https://agent.minimax.io/ ...")
    page.goto("https://agent.minimax.io/")
    page.wait_for_timeout(6000)

    print("🛡️ 正在清理广告弹窗 / 公告遮罩...")
    clear_all_blockers(page)
    page.wait_for_timeout(1000)

    email_input = page.locator('input[placeholder="Enter your email"]')
    if not email_input.is_visible():
        sign_in_btn = page.locator('text="Sign in"').first
        if sign_in_btn.is_visible():
            print("👀 发现 [Sign in] 按钮，正在强制点击...")
            sign_in_btn.click(force=True)
            print("⏳ 等待跳转至登录页...")
            try:
                email_input.wait_for(state="visible", timeout=15000)
            except Exception:
                pass

    if not email_input.is_visible():
        print("✅ 未检测到邮箱输入框，假设当前已是登录状态...")
        return

    # ---------- 第 1 步：邮箱 + 协议 ----------
    print("🔑 确认进入登录流程，正在输入邮箱...")
    email_input.click()
    email_input.fill("")
    email_input.press_sequentially(EMAIL, delay=60)  # 模拟真人逐字输入
    page.wait_for_timeout(800)

    print("✅ 正在勾选协议条款...")
    tick_agreement(page)
    page.wait_for_timeout(500)
    page.screenshot(path="debug_checkbox.png")

    # ---------- 第 2 步：点 Continue，等密码框出现 ----------
    if not submit_email_until_password(page, email_input):
        page.screenshot(path="login_no_password_box.png")
        try:
            body = page.inner_text("body")[:500].replace("\n", " | ")
        except Exception:
            body = "(读取失败)"
        print(f"📄 当前页面文字: {body}")
        print(f"🌍 当前 URL: {page.url}")
        raise Exception("点击 Continue 后始终没有出现密码框（可能被风控/人机验证拦截，请看 login_no_password_box.png）")

    # ---------- 第 3 步：输密码 + 登录 ----------
    print("🔑 密码框已出现，正在输入密码...")
    pwd = page.locator(PWD_SELECTOR).first
    pwd.click()
    pwd.press_sequentially(PASSWORD, delay=50)
    page.wait_for_timeout(500)

    print("🖱️ 点击 Continue (登录)...")
    try:
        visible_continue(page).click(timeout=5000)
    except Exception:
        print("⚠️ 点击失败，改按 Enter 提交密码...")
        pwd.press("Enter")

    print("⏳ 等待登录完成（密码框消失）...")
    try:
        page.wait_for_selector(PWD_SELECTOR, state="hidden", timeout=30000)
    except Exception:
        pwd.press("Enter")  # 可能点击没生效，再按一次
        page.wait_for_selector(PWD_SELECTOR, state="hidden", timeout=20000)

    page.wait_for_timeout(5000)
    if "agent.minimax.io" not in page.url or "login" in page.url.lower():
        page.goto("https://agent.minimax.io/")
        page.wait_for_timeout(6000)
    clear_all_blockers(page)
    page.screenshot(path="after_login.png")
    print(f"✅ 登录成功！当前 URL: {page.url}")


def check_panel_loaded(page):
    """判断 Daily check-in 面板本身是否已经加载出来（不代表按钮存在）"""
    try:
        panel = page.locator('text="Daily check-in"').first
        return panel.is_visible()
    except:
        return False


def poll_for_checkin_button(page, round_no):
    """
    在当前页面轮询检测签到按钮。
    返回 (status, checkin_btn)
    status: "found" / "already_done" / "not_loaded"
    """
    checkin_btn = None
    panel_seen = False

    for i in range(POLLS_PER_ROUND):
        page.wait_for_timeout(POLL_INTERVAL_MS)

        nuke_ad_modal_only(page)

        btn = page.locator('button:has-text("Check in for")').first
        if btn.is_visible():
            checkin_btn = btn
            print(f"✅ [第 {round_no} 轮] 第 {i+1} 次检测到签到按钮")
            break

        if check_panel_loaded(page):
            panel_seen = True

        print(f"⌛ [第 {round_no} 轮] 第 {i+1}/{POLLS_PER_ROUND} 次未检测到签到按钮，继续等待...")

        if not panel_seen:
            nuke_generic_overlays_safe(page)

    page.screenshot(path=f"dashboard_round{round_no}.png")

    if checkin_btn is not None:
        return "found", checkin_btn

    if not panel_seen:
        panel_seen = check_panel_loaded(page)

    if panel_seen:
        return "already_done", None

    return "not_loaded", None


def click_checkin_and_verify(page, checkin_btn, round_no):
    """
    点击签到按钮，并在点击后验证是否真正生效。
    点击前先彻底清除所有可能拦截点击事件的弹窗/遮罩（包括不可见的全屏公告层）。
    返回 (success: bool, points_val: str)
    """
    btn_text_before = checkin_btn.inner_text().strip()
    points_val = extract_points(btn_text_before)

    print(f"👆 [第 {round_no} 轮] 找到签到按钮 [{btn_text_before}]，准备点击...")

    # 点击前先彻底清理一遍拦截层，尤其是不可见的全屏 role=dialog 公告弹窗
    print("🧹 点击前先清除所有可能拦截点击的弹窗/遮罩...")
    clear_all_blockers(page)
    page.wait_for_timeout(500)

    clicked_normally = False
    try:
        checkin_btn.scroll_into_view_if_needed(timeout=5000)
        checkin_btn.hover(timeout=5000)
        page.wait_for_timeout(300)
        checkin_btn.click(timeout=5000)
        clicked_normally = True
    except Exception as e:
        print(f"⚠️ 正常点击失败 ({str(e)[:200]})，再清理一次遮罩后改用 force 点击兜底...")
        # 再清一次，防止点击过程中弹窗又刷新出现
        clear_all_blockers(page)
        page.wait_for_timeout(500)

    if not clicked_normally:
        try:
            checkin_btn.click(force=True, timeout=5000)
        except Exception as e:
            print(f"❌ force 点击也失败: {str(e)[:200]}")

    # 等待页面响应，再次清理，然后截图确认
    page.wait_for_timeout(3000)
    clear_all_blockers(page)
    page.wait_for_timeout(2000)
    page.screenshot(path=f"after_click_round{round_no}.png")

    # 验证：重新查找按钮，如果文案和点击前完全一样，说明点击大概率没生效
    btn_after = page.locator('button:has-text("Check in for")').first
    still_same = False
    if btn_after.is_visible():
        try:
            btn_text_after = btn_after.inner_text().strip()
            if btn_text_after == btn_text_before:
                still_same = True
        except:
            pass

    success = not still_same
    if not success:
        print(f"⚠️ [第 {round_no} 轮] 点击后按钮文案未发生变化，判定点击未真正生效。")
    else:
        print(f"✅ [第 {round_no} 轮] 点击后按钮状态已变化，判定签到成功。")

    return success, points_val


def main():
    with sync_playwright() as p:
        launch_kwargs = {
            "headless": True,
            "args": ['--disable-blink-features=AutomationControlled'],
        }
        if PROXY_SERVER:
            # 由工作流 Setup optional VLESS node 步骤写入，例如 socks5://127.0.0.1:1080
            launch_kwargs["proxy"] = {"server": PROXY_SERVER}
            print(f"🧦 浏览器将通过本地代理访问: {PROXY_SERVER}")
        else:
            print("🌐 未配置代理，浏览器直接连接")
        browser = p.chromium.launch(**launch_kwargs)
        context = browser.new_context(
            viewport={'width': 1920, 'height': 1080},
            locale='en-US',
            user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/116.0.0.0 Safari/537.36'
        )
        context.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
        page = context.new_page()

        click_attempted_but_failed = False

        try:
            for round_no in range(1, MAX_ROUNDS + 1):
                print(f"🚀 ===== 第 {round_no} 轮开始 =====")

                if round_no == 1:
                    do_login(page)
                else:
                    print("🔄 不重新登录，直接刷新签到页面...")
                    page.reload()
                    page.wait_for_timeout(6000)
                    clear_all_blockers(page)
                    page.wait_for_timeout(1000)

                status, checkin_btn = poll_for_checkin_button(page, round_no)

                if status == "found":
                    success, points_val = click_checkin_and_verify(page, checkin_btn, round_no)

                    if success:
                        msg = (
                            f"🎉 <b>Minimax 签到成功</b>\n\n"
                            f"💰 <b>获得积分:</b> {points_val}\n"
                            f"🔁 <b>轮次:</b> 第 {round_no} 轮\n"
                            f"⏰ <b>状态:</b> 今日已完成领取"
                        )
                        print(msg)
                        send_telegram_msg(msg)
                        return
                    else:
                        click_attempted_but_failed = True
                        if round_no < MAX_ROUNDS:
                            print("➡️ 点击未生效，进入下一轮刷新重试...")
                        continue

                elif status == "already_done":
                    print(f"ℹ️ [第 {round_no} 轮] 签到面板已加载但未找到签到按钮，判定为今日已签到。")
                    page.screenshot(path=f"already_done_round{round_no}.png")

                    msg = (
                        f"✅ <b>Minimax 今日已签到</b>\n\n"
                        f"🔁 <b>确认轮次:</b> 第 {round_no} 轮\n"
                        f"ℹ️ <b>说明:</b> 签到面板已正常加载，但未找到可点击的签到按钮，"
                        f"大概率今天的积分已经领取过了。"
                    )
                    print(msg)
                    send_telegram_msg(msg)
                    return

                else:  # not_loaded
                    print(f"⚠️ [第 {round_no} 轮] 签到面板未能加载出来。")
                    if round_no < MAX_ROUNDS:
                        print("➡️ 准备进入下一轮，刷新页面重试...")
                    continue

            print("❌ 已重试 3 轮，均未能确认签到成功。")
            if click_attempted_but_failed:
                msg = (
                    f"⚠️ <b>Minimax 签到异常</b>\n\n"
                    f"已连续尝试 {MAX_ROUNDS} 轮，虽然找到了签到按钮并尝试点击，"
                    f"但点击后按钮状态始终没有变化，判定签到未真正生效。\n"
                    f"请去 Actions 下载 after_click_roundN.png 截图查看详情，"
                    f"也可以手动登录网站确认积分是否已到账。"
                )
            else:
                msg = (
                    f"⚠️ <b>Minimax 签到异常</b>\n\n"
                    f"已连续尝试 {MAX_ROUNDS} 轮，签到面板始终未能加载出来。\n"
                    f"可能原因:\n"
                    f"1. 网站页面结构发生变化\n"
                    f"2. 登录状态异常\n"
                    f"3. 网络异常\n"
                    f"请去 Actions 下载各轮次截图查看详情。"
                )
            send_telegram_msg(msg)

        except Exception as e:
            print(f"❌ 运行发生错误: {str(e)}")
            print(traceback.format_exc())
            try:
                page.screenshot(path="error.png")
            except:
                pass
            send_telegram_msg(f"❌ <b>Minimax 签到脚本崩溃</b>\n\n错误信息:\n<code>{str(e)}</code>")
            raise e
        finally:
            browser.close()


if __name__ == "__main__":
    main()
