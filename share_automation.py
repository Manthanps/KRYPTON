import os
import re
import time
import subprocess
from urllib.parse import quote

import aios_unified as unified
import gmail_client
import whatsapp_client

try:
    import pyautogui
except Exception:
    pyautogui = None

try:
    import pytesseract
    from pytesseract import Output
except Exception:
    pytesseract = None
    Output = None

try:
    from playwright.sync_api import sync_playwright
except Exception:
    sync_playwright = None


ASSET_DIR = os.path.join(os.path.dirname(__file__), "assets", "whatsapp")


def _asset(name: str) -> str:
    return os.path.join(ASSET_DIR, name)


def _img_exists(path: str) -> bool:
    return os.path.exists(path)


def _locate_click(path: str, confidence: float = 0.85, timeout: float = 5.0) -> bool:
    if pyautogui is None:
        return False
    end = time.time() + timeout
    while time.time() < end:
        try:
            box = pyautogui.locateOnScreen(path, confidence=confidence)
        except Exception:
            box = pyautogui.locateOnScreen(path)
        if box:
            pyautogui.click(pyautogui.center(box))
            return True
        time.sleep(0.2)
    return False


def _focus_whatsapp():
    subprocess.run(["open", "-a", "WhatsApp"], check=False)
    time.sleep(3)
    subprocess.run(["osascript", "-e", 'tell application "WhatsApp" to activate'], check=False)
    time.sleep(0.5)


def _ocr_find_search_box():
    if pytesseract is None or Output is None or pyautogui is None:
        return None
    shot = pyautogui.screenshot()
    width, height = shot.size
    data = pytesseract.image_to_data(shot, output_type=Output.DICT)
    for i in range(len(data["text"])):
        text = (data["text"][i] or "").strip().lower()
        if text == "search":
            x = data["left"][i]
            y = data["top"][i]
            w = data["width"][i]
            h = data["height"][i]
            if x + w / 2 < width * 0.55 and y < height * 0.35:
                return (x, y, w, h)
    return None


def _select_first_chat_below_search():
    if pyautogui is None:
        return False
    search = _ocr_find_search_box()
    if not search:
        return False
    x, y, w, h = search
    pyautogui.click(x + w * 0.5, y + h * 2.5)
    time.sleep(0.5)
    return True


def share_whatsapp(file_path: str, chat: str | None = None) -> dict:
    """Send a file over WhatsApp: WhatsApp.app first, WhatsApp Web fallback."""
    if not os.path.exists(file_path):
        return {"status": "error", "message": "File not found."}
    if not chat:
        chat = input("WhatsApp chat (contact or group name): ").strip()
    if not chat:
        return {"status": "error", "message": "Chat name required."}
    return whatsapp_client.send_file(chat, file_path)


def share_whatsapp_desktop(file_path: str, chat: str | None = None) -> dict:
    if not os.path.exists(file_path):
        return {"status": "error", "message": "File not found."}
    if pyautogui is None:
        return {"status": "error", "message": "pyautogui not installed."}

    if not chat:
        chat = input("WhatsApp chat name: ").strip()
    if not chat:
        return {"status": "error", "message": "Chat name required."}

    _focus_whatsapp()

    # Focus search
    search_img = _asset("search_box.png")
    if _img_exists(search_img):
        _locate_click(search_img, confidence=0.85, timeout=5.0)
    else:
        pyautogui.hotkey("command", "f")
        time.sleep(0.3)

    pyautogui.hotkey("command", "a")
    time.sleep(0.1)
    pyautogui.write(chat, interval=0.04)
    time.sleep(1.0)

    # Select first result
    chat_img = _asset("chat_row.png")
    if _img_exists(chat_img):
        if not _locate_click(chat_img, confidence=0.8, timeout=3.0):
            _select_first_chat_below_search()
    else:
        _select_first_chat_below_search()

    # Click attach
    attach_img = _asset("attach.png")
    if _img_exists(attach_img):
        if not _locate_click(attach_img, confidence=0.85, timeout=5.0):
            return {"status": "error", "message": "Attach button not found."}
    else:
        return {
            "status": "error",
            "message": "Attach icon asset missing. Add assets/whatsapp/attach.png.",
        }

    time.sleep(0.5)
    pyautogui.write(file_path, interval=0.02)
    time.sleep(0.2)
    pyautogui.press("enter")
    time.sleep(1.5)
    pyautogui.press("enter")
    return {"status": "ok", "message": "File sent via WhatsApp Desktop."}


def share_gmail(file_path: str, to: str | None = None) -> dict:
    if not os.path.exists(file_path):
        return {"status": "error", "message": "File not found."}

    if not to:
        to = input("Gmail To: ").strip()
    if not to or "@" not in to:
        return {"status": "error", "message": "A receiver email address is required."}
    name = os.path.basename(file_path)
    subject = input(f"Subject (Enter for 'File: {name}'): ").strip() or f"File: {name}"
    body = input("Message (Enter to skip): ").strip() or f"Sharing {name}."

    # Direct SMTP send when gmail.env/google.env is configured — fast, no browser.
    if gmail_client.is_configured():
        return gmail_client.send_email(to, subject, body, attachments=[file_path])

    # Fallback: drive Gmail web through Playwright.
    if sync_playwright is None:
        return {
            "status": "error",
            "message": "Gmail not configured (gmail.env) and Playwright not available.",
        }

    with sync_playwright() as p:
        user_data_dir = os.path.join(os.path.dirname(__file__), "playwright_profile")
        context = p.chromium.launch_persistent_context(user_data_dir=user_data_dir, headless=False)
        page = context.new_page()
        page.goto("https://mail.google.com", wait_until="domcontentloaded")
        page.wait_for_timeout(3000)

        compose = page.locator("text=Compose").first
        if compose.count() == 0:
            return {"status": "error", "message": "Gmail not ready. Please log in."}
        compose.click()
        page.wait_for_timeout(1000)

        page.keyboard.type(to)
        page.keyboard.press("Tab")
        page.keyboard.type(subject)
        page.keyboard.press("Tab")
        page.keyboard.type(body)

        file_input = page.locator("input[type='file']").first
        if file_input.count() == 0:
            return {"status": "error", "message": "File input not found."}
        file_input.set_input_files(file_path)
        page.wait_for_timeout(2000)

        send_btn = page.locator("div[role='button'][data-tooltip^='Send']").first
        if send_btn.count() == 0:
            send_btn = page.locator("text=Send").first
        if send_btn.count() == 0:
            return {"status": "error", "message": "Send button not found."}
        send_btn.click()
        page.wait_for_timeout(1500)
        return {"status": "ok", "message": "Email sent."}


def share_drive(file_path: str) -> dict:
    if not os.path.exists(file_path):
        return {"status": "error", "message": "File not found."}
    if sync_playwright is None:
        return {"status": "error", "message": "Playwright not available."}

    with sync_playwright() as p:
        context = _launch_browser_context(p)
        page = context.new_page()
        try:
            page.goto("https://drive.google.com/drive/my-drive",
                      wait_until="domcontentloaded")
            page.wait_for_timeout(3500)
            if "accounts.google.com" in page.url:
                return {"status": "error",
                        "message": "Not logged into Google Drive — run "
                                   "'drive login' first."}

            new_btn = page.locator("text=New").first
            if new_btn.count() == 0:
                return {"status": "error",
                        "message": "Drive UI not ready — run 'drive login' first."}
            new_btn.click()
            page.wait_for_timeout(700)

            upload_item = page.get_by_role(
                "menuitem", name=re.compile(r"file upload", re.I)).first
            if upload_item.count() == 0:
                return {"status": "error",
                        "message": "'File upload' menu item not found."}
            with page.expect_file_chooser(timeout=15000) as fc_info:
                upload_item.click()
            fc_info.value.set_files(file_path)

            # Wait for Drive's own confirmation instead of a fixed sleep.
            name = os.path.basename(file_path)
            done = page.get_by_text(re.compile(r"upload complete", re.I)).first
            end = time.time() + 120
            while time.time() < end:
                try:
                    if done.count() > 0:
                        return {"status": "ok",
                                "message": f"Uploaded {name} to Google Drive."}
                    page.wait_for_timeout(1000)
                except Exception:
                    # window closed while uploading — the transfer was handed
                    # to Drive already
                    break
            return {"status": "ok",
                    "message": f"Upload of {name} started (verify in Drive)."}
        except Exception as exc:
            return {"status": "error", "message": f"Drive upload failed: {exc}"}
        finally:
            try:
                context.close()
            except Exception:
                pass


def _launch_browser_context(p, accept_downloads=True):
    """Persistent profile with automation flags hidden.

    Google sign-in refuses obviously-automated Chromium; these args make the
    headed window look like a normal browser so the one-time login works.
    """
    user_data_dir = os.path.join(os.path.dirname(__file__), "playwright_profile")
    return p.chromium.launch_persistent_context(
        user_data_dir=user_data_dir,
        headless=False,
        accept_downloads=accept_downloads,
        args=["--disable-blink-features=AutomationControlled"],
        ignore_default_args=["--enable-automation"],
    )


def _drive_ready(page) -> bool:
    if "accounts.google.com" in page.url:
        return False
    try:
        return page.locator("[aria-label='Search in Drive'], [data-id]").first.count() > 0
    except Exception:
        return False


def drive_login(timeout_s: int = 300) -> dict:
    """Open Google Drive and wait for the user to sign in once.

    The session is stored in the persistent profile, so uploads/downloads
    work without login afterwards."""
    if sync_playwright is None:
        return {"status": "error", "message": "Playwright not available."}
    with sync_playwright() as p:
        context = _launch_browser_context(p)
        page = context.new_page()
        try:
            page.goto("https://drive.google.com/drive/my-drive",
                      wait_until="domcontentloaded")
            page.wait_for_timeout(3000)
            if _drive_ready(page):
                return {"status": "ok",
                        "message": "Already logged into Google Drive."}
            print("A browser window is open — sign in to Google Drive there. "
                  f"Waiting up to {timeout_s // 60} minutes ...")
            end = time.time() + timeout_s
            while time.time() < end:
                if _drive_ready(page):
                    page.wait_for_timeout(1500)
                    return {"status": "ok",
                            "message": "Logged in — Drive session saved. "
                                       "Uploads and downloads will work now."}
                page.wait_for_timeout(2000)
            return {"status": "error",
                    "message": "Login not completed in time. Run 'drive login' "
                               "again and finish signing in."}
        except Exception as exc:
            return {"status": "error", "message": f"Drive login failed: {exc}"}
        finally:
            try:
                context.close()
            except Exception:
                pass


def download_from_drive(name: str) -> dict:
    """Search Google Drive for `name` and download the first match to ~/Downloads.

    Uses the logged-in Playwright profile (log into Drive once in the window
    that opens if prompted).
    """
    if sync_playwright is None:
        return {"status": "error", "message": "Playwright not available."}

    with sync_playwright() as p:
        context = _launch_browser_context(p)
        page = context.new_page()
        try:
            page.goto(f"https://drive.google.com/drive/search?q={quote(name)}",
                      wait_until="domcontentloaded")
            page.wait_for_timeout(4500)
            if "accounts.google.com" in page.url:
                return {"status": "error",
                        "message": "Not logged into Google Drive — run "
                                   "'drive login' first."}
            if page.locator("text=/no results found/i").first.count():
                return {"status": "error",
                        "message": f"No Drive file matching '{name}'."}
            row = None
            for sel in ("div[role='main'] div[data-id]:visible",
                        "div[data-id]:visible",
                        "div[role='row']:visible"):
                loc = page.locator(sel).first
                if loc.count():
                    row = loc
                    break
            if row is None:
                return {"status": "error",
                        "message": f"No Drive file matching '{name}'."}
            row.click(button="right")
            page.wait_for_timeout(1000)
            item = page.get_by_role(
                "menuitem", name=re.compile(r"download", re.I)).first
            if item.count() == 0:
                return {"status": "error",
                        "message": "Download option not found in the Drive menu."}
            with page.expect_download(timeout=120000) as dl_info:
                item.click()
            download = dl_info.value
            dest_dir = os.path.expanduser("~/Downloads")
            base, ext = os.path.splitext(download.suggested_filename or name)
            dest = os.path.join(dest_dir, f"{base}{ext}")
            n = 1
            while os.path.exists(dest):
                dest = os.path.join(dest_dir, f"{base} ({n}){ext}")
                n += 1
            download.save_as(dest)
            return {"status": "ok", "path": dest, "message": f"Saved to {dest}"}
        except Exception as exc:
            return {"status": "error", "message": f"Drive download failed: {exc}"}
        finally:
            try:
                context.close()
            except Exception:
                pass


def share_file(file_path: str, channel: str, to: str | None = None) -> dict:
    c = channel.lower().strip()
    if c in {"gmail", "email", "mail"}:
        return share_gmail(file_path, to=to)
    if c in {"drive", "google drive", "gdrive"}:
        return share_drive(file_path)
    if c in {"whatsapp", "whatsapp desktop", "whatsapp app", "whatsapp web"}:
        return share_whatsapp(file_path, chat=to)
    return {"status": "error", "message": f"Unknown share channel: {channel}"}
