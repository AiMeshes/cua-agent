import json
import uuid
from playwright.sync_api import sync_playwright
import random
import platform
import base64
import json
import re
import os
import time
import sys
import asyncio
import logging

from typing import List, Dict, Any
from urllib.parse import urlparse, parse_qs

from PIL import Image
from io import BytesIO

# ========== Begin Sandbox ==========
# Global sandbox reference
_sandbox_instance = None

def connect_existing_sandbox(cdp_url, access_token):
    """Connect to existing sandbox, set global headers"""
    global _sandbox_instance, _cdp_headers
    _cdp_headers = {"X-Access-Token": access_token}
    print(f"✅ Connected to existing sandbox, CDP: {cdp_url[:60]}...")
    return cdp_url

# Internal headers cache
_cdp_headers = {}

def get_cdp_headers():
    """Get headers needed for CDP connection headers"""
    if _cdp_headers:
        return _cdp_headers
    if _sandbox_instance:
        return {"X-Access-Token": str(_sandbox_instance._envd_access_token)}
    return {}
# ========== End Sandbox ==========

browser_window_size_width = 1280
browser_window_size_height = 720

logger = logging.getLogger(__name__)

def is_page_alive(page):
    """Check whether a Playwright page handle is still usable."""
    if page is None or page.is_closed():
        return False
    # 页面可能正处于导航/JS 重绘中（如实时行情 SPA），执行上下文会短暂不可用。
    # 注意：Playwright >=1.49 的 page.evaluate 不再接受 timeout 参数，传了会直接 TypeError。
    # 使用默认超时（30s）并多试几次，避免把“忙”误判为“死”而触发无谓的页面重建。
    for attempt in range(4):
        try:
            page.evaluate("() => document.readyState")
            return True
        except Exception:
            if attempt < 3:
                time.sleep(3)
    return False

def extract_between_keywords(text, start_key, end_key):
    pattern = re.compile(f'{re.escape(start_key)}(.*?){re.escape(end_key)}', re.DOTALL)
    matches = pattern.findall(text)
    return [match.strip() for match in matches]

def extract_box_coordinate(response, box_name="start_box"):
    """Extract (x, y) coordinate from both formats:
    - New: start_box='<|box_start|>(x,y)<|box_end|>'
    - Old: start_box='(x,y)'
    """
    # New format with <|box_start|>...<|box_end|>
    m = re.search(rf"{box_name}='<\|box_start\|>\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)\s*<\|box_end\|>'", response)
    if m:
        return int(m.group(1)), int(m.group(2))
    # Old format
    m = re.search(rf"{box_name}='\(\s*(\d+)\s*,\s*(\d+)\s*\)'", response)
    if m:
        return int(m.group(1)), int(m.group(2))
    return None

# Initialize Playwright
def init_playwright_context(url):
    last_err = None
    for attempt in range(3):
        p = None
        try:
            p = sync_playwright().start()
            headers = get_cdp_headers()
            # Auto-detect sandbox: extract access_token from URL query param
            if not headers:
                parsed = urlparse(url)
                qs = parse_qs(parsed.query)
                token = qs.get('access_token', [None])[0]
                if token:
                    connect_existing_sandbox(url, token)
                    headers = get_cdp_headers()
                    print("🔑 Auto-detected sandbox token from URL")
            browser = p.chromium.connect_over_cdp(
                url, timeout=20000, **({"headers": headers} if headers else {})
            )
            # Get existing context or create new
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            return p, browser, context
        except Exception as e:
            last_err = e
            print(f"init error (attempt {attempt + 1}/3): {e}")
            if p is not None:
                try:
                    p.stop()
                except Exception:
                    pass
            time.sleep(5)
    print(f"init_playwright_context exhausted retries: {last_err}")
    return None, None, None


def close_task_page(context):
    """Close all pages except the last one to keep the browser context alive."""
    if not context:
        return
    try:
        pages = context.pages
    except Exception as e:
        logger.warning(f"close_task_page could not list pages: {e}")
        return
    if not pages or len(pages) <= 1:
        return
    for old_page in pages[:-1]:
        try:
            try:
                old_page.evaluate("() => { window.stop(); }")
            except Exception:
                pass
            old_page.close(run_before_unload=False)
        except Exception as e:
            logger.warning(f"close_task_page failed to close a page: {e}")


# Open webpage
def open_page(p, browser, context, cdp_url, target_url, max_retries = 3):
    # --- Fix code ---
    # Strip whitespace
    if target_url:
        target_url = target_url.strip()
    # Auto-complete https
    if target_url and not target_url.startswith("http"):
        target_url = "https://" + target_url
    # ----------------

    # print(f"🌐 Opening page: {target_url}", context)
    print(f"🌐 Opening page: {target_url}")
    page = None
    
    retry_count = 0
    while retry_count < max_retries:
        try:
            # Clean up extra pages
            if len(context.pages) >= 5:
                logger.warning(f"Too many pages ({len(context.pages)}), closing old pages via close_task_page...")
                close_task_page(context)

        except Exception as e:
            logger.warning(f"Error cleaning up pages: {e}")

        try:
            # Try creating new page
            if context and len(context.pages) > 0:
                try:
                    page = context.new_page()
                    break
                except Exception as e:
                    print(f"Failed to create page: {e}")
                    context = None
            
            # 如果context不存在或Failed to create page，Reconnect
            if not context or not page:
                print(f"Reconnecting to browser... (attempt {retry_count + 1}/{max_retries})")
                
                # Try disconnecting existing connection first
                try:
                    if browser:
                        browser.close()
                except:
                    pass
                
                # Wait for connection to fully close
                import time
                time.sleep(2)
                
                # Reconnect
                try:
                    cdp_h = get_cdp_headers(); browser = p.chromium.connect_over_cdp(
                        cdp_url, timeout=20000, **({"headers": cdp_h} if cdp_h else {})
                    )
                    # Wait for connection to stabilize
                    time.sleep(1)
                    
                    # Get or create context
                    if browser.contexts:
                        context = browser.contexts[0]
                    else:
                        context = browser.new_context()
                    
                    page = context.new_page()
                    break
                    
                except Exception as e:
                    print(f"Connection failed: {e}")
                    retry_count += 1
                    if retry_count >= max_retries:
                        raise Exception(f"Cannot connect to browser after {max_retries}  times")
                    continue
                    
        except Exception as e:
            print(f"Error creating page: {e}")
            retry_count += 1
            if retry_count >= max_retries:
                raise
    
    if not page:
        raise Exception("Cannot create page")
    
    # Set viewport size
    try:
        # Get browser window size
        browser_window_size = page.evaluate("""
            () => {
                return {
                    availWidth: window.screen.availWidth,
                    availHeight: window.screen.availHeight,
                    width: window.outerWidth || 1920,
                    height: window.outerHeight || 1080
                }
            }
        """)
        
        print(f"Available screen size: {browser_window_size['availWidth']}x{browser_window_size['availHeight']}")
        print(f"browserwindow size: {browser_window_size['width']}x{browser_window_size['height']}")
        
        global browser_window_size_width
        global browser_window_size_height
        
        browser_window_size_width = browser_window_size['width']
        browser_window_size_height = browser_window_size['height']
        
        page.set_viewport_size({"width": browser_window_size_width, "height": browser_window_size_height})
    except Exception as e:
        print(f"Set viewport sizefailed: {e}，使用default值")
        browser_window_size_width = 1920
        browser_window_size_height = 1080
        page.set_viewport_size({"width": 1920, "height": 1080})

    # 统一收紧页面 JS evaluate / 等待超时，避免个别重型页面让整个循环无限卡死
    try:
        page.set_default_timeout(15000)
    except Exception:
        pass
    
    # 注：不再拦截所有请求（尤其不能拦截 WebSocket 升级请求），
    # 否则重度依赖 WebSocket 的页面（如猫眼实时票房）会被卡死，
    # 进而导致整个 CDP 连接假死。
    
    # 导航到目标URL
    try:
        page.goto(target_url, wait_until="domcontentloaded", timeout=150000)
        page.wait_for_timeout(3000)
    except Exception as e:
        print(f"导航到pagefailed: {e}")
        # attempt使用更宽松的wait条件
        try:
            page.goto(target_url, wait_until="commit", timeout=60000)
        except:
            # 如果还是failed，至少确保page存在
            pass
    
    return page

def _create_placeholder_png(path):
    """Create a minimal 1x1 blank PNG so the evaluation loop can continue."""
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        img = Image.new("RGB", (1, 1), color=(255, 255, 255))
        img.save(path, "PNG")
        return True
    except Exception as e:
        logger.error(f"Failed to create placeholder screenshot: {e}")
        return False

# screenshotsave
def save_screenshot(page, savePath, timeout_ms=5000, max_retries=3, client=None):
    """
    savescreenshot，优先使用 CDP 截图（更快，不受 Playwright 字体等待影响），失败时回退到 Playwright
    """
    # 确保directory存在 (只需execute一 times)
    try:
        os.makedirs(os.path.dirname(savePath), exist_ok=True)
    except Exception as e:
        print(f"###创建directoryfailed: {str(e)}")
        return False

    # 方案 A: CDP Page.captureScreenshot
    if client is not None:
        for i in range(max_retries):
            try:
                result = client.send("Page.captureScreenshot", {
                    "format": "png",
                    "fromSurface": True,
                    "captureBeyondViewport": False
                })
                img_bytes = base64.b64decode(result["data"])
                # CDP 截图可能是设备像素（高 DPR），统一缩放到 viewport CSS 尺寸，
                # 保证模型看到的图片坐标和 JS 元素坐标一致。
                try:
                    viewport = page.viewport_size or {}
                    target_w = viewport.get("width")
                    target_h = viewport.get("height")
                    if target_w and target_h:
                        img = Image.open(BytesIO(img_bytes))
                        if img.width != target_w or img.height != target_h:
                            img = img.resize((target_w, target_h), Image.Resampling.LANCZOS)
                        img.save(savePath)
                    else:
                        with open(savePath, "wb") as f:
                            f.write(img_bytes)
                except Exception as resize_e:
                    print(f"###截图缩放失败，使用原始尺寸: {resize_e}")
                    with open(savePath, "wb") as f:
                        f.write(img_bytes)
                print(f"###screenshotsave(CDP)至: {savePath}")
                return True
            except Exception as e:
                print(f"###CDP screenshotsavefailed (attempt {i+1}/{max_retries}): {str(e)}")
                if i < max_retries - 1:
                    time.sleep(0.5)

    # 方案 B: Playwright 原生截图（兜底）
    for i in range(max_retries):
        try:
            page.screenshot(path=savePath, full_page=False, timeout=timeout_ms)
            print(f"###screenshotsave至: {savePath}")
            return True
        except Exception as e:
            print(f"###screenshotsavefailed (attempt {i+1}/{max_retries}): {str(e)}")
            if i < max_retries - 1:
                time.sleep(1)

    logger.warning("All screenshot methods failed; using blank placeholder as final fallback")
    if _create_placeholder_png(savePath):
        return True
    return False

# 获取页面可交互/可见元素及其坐标，辅助模型精确定位
def get_interactive_elements(page, max_elems=50):
    """
    用页面 JS 收集当前视口内可交互/表单元素的**结构化信息**（含类型、placeholder、
    当前值、下拉选项、稳定定位器和中心坐标），返回元素字典列表。
    """
    try:
        elems = page.evaluate("""
            () => {
                const viewportW = window.innerWidth;
                const viewportH = window.innerHeight;
                let results = [];
                const inView = (r) => r.width >= 5 && r.height >= 5
                    && r.bottom > 0 && r.top < viewportH && r.right > 0 && r.left < viewportW;
                const visible = (el) => {
                    const st = window.getComputedStyle(el);
                    return st.display !== 'none' && st.visibility !== 'hidden' && parseFloat(st.opacity) > 0;
                };
                const clean = (s) => (s || '').replace(/\\s+/g, ' ').trim().slice(0, 80);

                // 1) 表单控件（input / select / textarea）
                const formTags = ['input', 'select', 'textarea'];
                const controls = Array.from(document.querySelectorAll('input, select, textarea'))
                    .filter(el => visible(el) && inView(el.getBoundingClientRect()));
                controls.forEach(el => {
                    const rect = el.getBoundingClientRect();
                    const type = (el.getAttribute('type') || (el.tagName === 'textarea' ? 'textarea' : 'text')).toLowerCase();
                    const base = el.tagName.toLowerCase() === 'input'
                        ? (type === 'text' || type === 'search' ? 'input' : `input[type="${type}"]`)
                        : el.tagName.toLowerCase();
                    const nth = Array.from(document.querySelectorAll(base)).indexOf(el);
                    let options = [];
                    if (el.tagName === 'SELECT') {
                        options = Array.from(el.options).map(o => clean(o.text)).filter(Boolean).slice(0, 20);
                    }
                    results.push({
                        tag: el.tagName.toLowerCase(),
                        type: type,
                        name: clean(el.getAttribute('name')),
                        placeholder: clean(el.getAttribute('placeholder')),
                        value: clean(el.value),
                        text: clean(el.getAttribute('aria-label')) || clean(el.getAttribute('title')),
                        options: options,
                        base: base,
                        nth: nth,
                        x: Math.round(rect.left + rect.width / 2),
                        y: Math.round(rect.top + rect.height / 2),
                        w: Math.round(rect.width),
                        h: Math.round(rect.height),
                        clickable: true
                    });
                });

                // 2) 其他可点击元素（链接/按钮/下拉选项/建议项/带 role 或 onclick）
                const clickableSel = 'a, button, [role="button"], [role="link"], [role="option"], [role="menuitem"], [onclick], [class*="btn"], [class*="tab"], [class*="option"], [class*="dropdown"], [class*="suggestion"]';
                const clickables = Array.from(document.querySelectorAll(clickableSel))
                    .filter(el => {
                        if (!visible(el)) return false;
                        const r = el.getBoundingClientRect();
                        if (!inView(r)) return false;
                        if (['input', 'select', 'textarea'].includes(el.tagName.toLowerCase())) return false;
                        return true;
                    });
                const seen = new Set();
                const seenTexts = new Set();
                clickables.forEach(el => {
                    const rect = el.getBoundingClientRect();
                    const text = clean(el.innerText) || clean(el.getAttribute('aria-label')) || clean(el.getAttribute('title'));
                    if (!text) return;
                    seenTexts.add(text);
                    const key = el.tagName + '|' + text + '|' + Math.round(rect.left) + '|' + Math.round(rect.top);
                    if (seen.has(key)) return;
                    seen.add(key);
                    const base = el.tagName.toLowerCase();
                    const nth = Array.from(document.querySelectorAll(base)).indexOf(el);
                    results.push({
                        tag: base,
                        type: '',
                        name: '',
                        placeholder: '',
                        value: '',
                        text: text,
                        options: [],
                        base: base,
                        nth: nth,
                        x: Math.round(rect.left + rect.width / 2),
                        y: Math.round(rect.top + rect.height / 2),
                        w: Math.round(rect.width),
                        h: Math.round(rect.height),
                        clickable: true
                    });
                });

                // 2.5) 自定义下拉框包装器（el-select 等）：把显示选中值的包装整体当作可点击项
                document.querySelectorAll('input[role="combobox"], input[readonly]').forEach(inp => {
                    if (!visible(inp)) return;
                    let t = inp;
                    for (let i = 0; i < 4 && t; i++) {
                        const c = (t.className || '').toString();
                        if (/select|dropdown|picker/i.test(c) || t.getAttribute('role') === 'combobox') break;
                        t = t.parentElement;
                    }
                    if (!t || t === inp) return;
                    const rect = t.getBoundingClientRect();
                    if (!inView(rect)) return;
                    const text = clean(t.innerText) || clean(inp.value) || clean(inp.getAttribute('placeholder'));
                    if (!text) return;
                    const key = 'combobox|' + text + '|' + Math.round(rect.left) + '|' + Math.round(rect.top);
                    if (seen.has(key)) return;
                    seen.add(key);
                    const base = t.tagName.toLowerCase();
                    const nth = Array.from(document.querySelectorAll(base)).indexOf(t);
                    results.push({
                        tag: base,
                        type: 'select',
                        name: '',
                        placeholder: '',
                        value: text,
                        text: text + '（下拉框）',
                        options: [],
                        base: base,
                        nth: nth,
                        x: Math.round(rect.left + rect.width / 2),
                        y: Math.round(rect.top + rect.height / 2),
                        w: Math.round(rect.width),
                        h: Math.round(rect.height),
                        clickable: true
                    });
                });

                // 2.6) 日期文本（如 2026-08-30 / 2026.08.30）：常见于日期选择入口
                document.querySelectorAll('div, span, p, button, a').forEach(el => {
                    if (!visible(el)) return;
                    if (el.childElementCount > 2) return;
                    const t = clean(el.innerText);
                    if (!/^\\d{4}[-.]\\d{1,2}[-.]\\d{1,2}$/.test(t)) return;
                    const rect = el.getBoundingClientRect();
                    if (!inView(rect)) return;
                    const key = 'date|' + t + '|' + Math.round(rect.left) + '|' + Math.round(rect.top);
                    if (seen.has(key)) return;
                    seen.add(key);
                    const base = el.tagName.toLowerCase();
                    const nth = Array.from(document.querySelectorAll(base)).indexOf(el);
                    results.push({
                        tag: base,
                        type: 'date',
                        name: '',
                        placeholder: '',
                        value: t,
                        text: t + '（日期）',
                        options: [],
                        base: base,
                        nth: nth,
                        x: Math.round(rect.left + rect.width / 2),
                        y: Math.round(rect.top + rect.height / 2),
                        w: Math.round(rect.width),
                        h: Math.round(rect.height),
                        clickable: true
                    });
                });

                // 2.7) 国家/经济体筛选链接（含视口外）：全文档收集 ?locations= / ?country= / /country/ 链接，
                // 让模型在元素清单里直接看到目标国家（如 World Bank 国家总表中的 China），无需滚动翻找。
                const locSel = 'a[href*="locations="], a[href*="country="], a[href*="/country/"]';
                const locSeen = new Set();
                document.querySelectorAll(locSel).forEach(el => {
                    const text = clean(el.innerText) || clean(el.getAttribute('aria-label')) || clean(el.getAttribute('title'));
                    // 过滤区域/聚合链接（如 “East Asia & Pacific”）：含 & 或名称过长的一般不是单一国家
                    if (!text || text.length > 25 || text.includes('&')) return;
                    if (seenTexts.has(text)) return;
                    if (locSeen.has(text)) return;
                    locSeen.add(text);
                    seenTexts.add(text);
                    const rect = el.getBoundingClientRect();
                    const base = 'a';
                    const nth = Array.from(document.querySelectorAll(base)).indexOf(el);
                    results.push({
                        tag: 'a',
                        type: 'link',
                        name: '',
                        placeholder: '',
                        value: '',
                        text: text + '（国家/地区链接）',
                        options: [],
                        base: base,
                        nth: nth,
                        x: Math.round(rect.left + rect.width / 2),
                        y: Math.round(rect.top + rect.height / 2),
                        w: Math.max(1, Math.round(rect.width)),
                        h: Math.max(1, Math.round(rect.height)),
                        clickable: true
                    });
                });

                // 3) 排序：表单控件 → 国家/地区链接（保持 DOM 顺序，目标国家一般在前面）→ 其余可点击（按面积）
                const formR = [];
                const locR = [];
                const otherR = [];
                results.forEach(e => {
                    if (['input','select','textarea'].includes(e.tag)) formR.push(e);
                    else if (e.type === 'link') locR.push(e);
                    else otherR.push(e);
                });
                otherR.sort((a, b) => (b.w * b.h) - (a.w * a.h));
                results = formR.concat(locR, otherR);
                return results.slice(0, 60);
            }
        """)
        for i, e in enumerate(elems[:max_elems], 1):
            e["id"] = i
        return elems[:max_elems]
    except Exception as e:
        print(f"[get_interactive_elements] failed: {e}")
        return []


def format_elements(elems):
    """把结构化元素列表格式化成给模型的文本。"""
    if not elems:
        return ""
    lines = ["当前页面可见元素清单（element_id 从 1 开始，优先用它定位，不要猜坐标）："]
    for e in elems:
        if e.get("tag") in ("input", "select", "textarea"):
            extra = f"type={e.get('type')}" if e.get("type") else ""
            if e.get("name"): extra += f" name={e['name']}"
            if e.get("placeholder"): extra += f" placeholder={e['placeholder']!r}"
            if e.get("value"): extra += f" value={e['value']!r}"
            if e.get("options"):
                extra += " 选项: " + "/".join(e["options"][:10])
            lines.append(f'{e["id"]}. [{e["tag"]} {extra}] (x={e["x"]},y={e["y"]})')
        else:
            lines.append(f'{e["id"]}. [{e["tag"]}] "{e.get("text","")}" (x={e["x"]},y={e["y"]})')
    return "\n".join(lines)


def get_table_digest(page, max_tables=2, max_rows=10, max_cols=6):
    """提取当前视口内可见表格的结构化文本（通用能力，供模型直接读数据作答）。"""
    try:
        tables = page.evaluate(
            """(limits) => {
                const {maxTables, maxRows, maxCols} = limits;
                const vis = (el) => el.offsetParent !== null && el.getClientRects().length > 0;
                const tbs = [...document.querySelectorAll('table')].filter(vis).slice(0, maxTables);
                const out = [];
                tbs.forEach((tb, ti) => {
                    const rows = [...tb.querySelectorAll('tr')].slice(0, maxRows + 1);
                    const grid = rows.map(tr => {
                        const cells = [...tr.querySelectorAll('th,td')].slice(0, maxCols);
                        return cells.map(c => (c.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 40));
                    }).filter(r => r.some(c => c !== ''));
                    if (grid.length) out.push({table: ti + 1, rows: grid});
                });
                // 国家/经济体链接列表：全文档扫描（含视口外），存在大量
                // ?locations= / ?country= / /country/ 链接时，把全部名称压成一行紧凑列表
                // （如 World Bank 的 All Countries and Economies，其列表可能不是 <table>），
                // 让模型看到完整名单后直接 click_text 点击目标国家，无需滚动翻找。
                const locSel = 'a[href*="locations="], a[href*="country="], a[href*="/country/"]';
                const locLinks = [...new Map(
                    [...document.querySelectorAll(locSel)]
                        .map(a => [(a.textContent || '').replace(/\\s+/g, ' ').trim(), a])
                ).values()];
                const names = locLinks
                    .map(a => (a.textContent || '').replace(/\\s+/g, ' ').trim())
                    .filter(n => n && n.length <= 60);
                if (names.length > 5) {
                    out.push({table: 'CL', kind: 'list', rows: [['国家/经济体列表(全部可点击):', names.join(', ').slice(0, 3000)]]});
                }
                // 非表格结构化列表（如 World Bank 的 chart-list：年份+数值行）
                const listSel = '[class*="chart-list" i], [class*="data-list" i], [class*="year-list" i], [class*="table-list" i]';
                const lists = [...document.querySelectorAll(listSel)].filter(vis).slice(0, maxTables);
                lists.forEach((ls, li) => {
                    const lines = (ls.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean).slice(0, maxRows * 2);
                    if (lines.length) out.push({table: `L${li + 1}`, rows: lines.map(l => [l.slice(0, 60)])});
                });
                return out;
            }""",
            {"maxTables": max_tables, "maxRows": max_rows, "maxCols": max_cols},
        )
        if not tables:
            return ""
        lines = ["## 页面表格数据（可直接读取用于提取答案）"]
        for t in tables:
            lines.append(f"--- 表格{t['table']} ---")
            for r in t["rows"]:
                lines.append(" | ".join(r))
        return "\n".join(lines)
    except Exception as e:
        logger.warning(f"get_table_digest failed: {e}")
        return ""


def _parse_download_file(path):
    """解析下载的 CSV/TSV/TXT/Excel/PDF 文件为紧凑文本。"""
    import os as _os
    ext = _os.path.splitext(path)[1].lower()
    try:
        if ext == ".zip":
            import zipfile
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
                cands = [n for n in names if n.lower().endswith((".csv", ".xlsx", ".xls", ".txt"))]
                if not cands:
                    return ""
                # 优先取最大的数据文件（API_ 数据而非 Metadata 说明文件）
                inner = max(cands, key=lambda n: zf.getinfo(n).file_size)
                inner_path = _os.path.join(_os.path.dirname(path), _os.path.basename(inner))
                with zf.open(inner) as src, open(inner_path, "wb") as dst:
                    dst.write(src.read())
                return _parse_download_file(inner_path)
        if ext in (".csv", ".tsv", ".txt"):
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                text = f.read()
            try:
                import csv as _csv
                sep = "\t" if ext == ".tsv" else ","
                rows = list(_csv.reader(text.splitlines(), delimiter=sep))
                # 宽表检测：表头含大量 4 位年份列（如 World Bank 的 国家×1960..2024 表）。
                # 按列头年份给每个数值打标签输出，避免模型读取时年份错位。
                hidx = -1
                year_idx = []
                for ri, r in enumerate(rows[:12]):
                    idx = [i for i, c in enumerate(r) if re.fullmatch(r"\s*\d{4}\s*", c or "")]
                    if len(idx) >= 10:
                        hidx, year_idx = ri, idx
                        break
                if hidx >= 0:
                    header = rows[hidx]
                    if len(year_idx) >= 10:
                        lines = []
                        for r in rows[hidx + 1:]:
                            name = (r[0] or "").strip()
                            vals = []
                            for i in year_idx:
                                if i < len(r) and (r[i] or "").strip():
                                    vals.append(f"{header[i].strip()}:{r[i].strip()}")
                            if name and vals:
                                lines.append(f"{name}: {', '.join(vals)}")
                        if lines:
                            return "\n".join(lines)
                # 常规宽表（行数可控）保留全部行；压缩空单元格与超长单元格
                if len(rows) <= 200:
                    return "\n".join(
                        " | ".join((c or "").strip()[:40] for c in r) for r in rows
                    )
                # 长表（每行一个观测）只保留前 80 行，避免截断掉关键行
                return "\n".join(" | ".join(r) for r in rows[:80])
            except Exception:
                return text[:12000]
        elif ext in (".xlsx", ".xls"):
            if ext == ".xls":
                try:
                    import xlrd
                    wb = xlrd.open_workbook(path)
                    sh = wb.sheet_by_index(0)
                    lines = []
                    for i in range(min(sh.nrows, 80)):
                        lines.append(" | ".join("" if c in ("", None) else str(c) for c in sh.row_values(i)))
                    return "\n".join(lines)[:12000]
                except Exception:
                    pass  # 可能是 HTML 伪装成 xls，走文本兜底
            import openpyxl
            wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
            ws = wb.active
            lines = []
            for i, row in enumerate(ws.iter_rows(values_only=True)):
                if i >= 80:
                    break
                lines.append(" | ".join("" if c is None else str(c) for c in row))
            wb.close()
            return "\n".join(lines)[:12000]
        elif ext == ".pdf":
            from pypdf import PdfReader
            reader = PdfReader(path)
            lines = []
            for page in reader.pages[:10]:
                lines.append(page.extract_text() or "")
            return "\n".join(lines)[:12000]
        # 兜底：HTML 伪装或未知文本
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                raw = f.read()
            if not raw.strip():
                return ""
            if "<" in raw and ">" in raw:
                import re as _re
                raw = _re.sub(r"<[^>]+>", " ", raw)
            return _re.sub(r"\s+", " ", raw)[:12000]
        except Exception:
            pass
        return ""
    except Exception as e:
        logger.warning(f"解析下载文件失败 {path}: {e}")
        return ""


def _compact_series_json(data, max_entries=80):
    """把「元信息 + 数值行列表」风格的 JSON（如 World Bank API）压成紧凑年份-数值表。

    形如 [meta, [{"date": "2000", "value": 6.645, "country": {...}, "indicator": {...}}, ...]]
    的数据会输出成：
    ## 指标名 | 国家
    2000: 6.645
    2001: 7.001
    若结构不匹配则返回 None，由调用方回退到原始 JSON 文本。
    """
    if not isinstance(data, (list, tuple)) or len(data) < 2:
        return None
    rows = data[1]
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return None
    if not all(("date" in r and "value" in r) for r in rows[:5]):
        return None

    def _sub(d, key):
        v = d.get(key)
        if isinstance(v, dict):
            return v.get("value") or v.get("id") or ""
        return v or ""

    title_parts = []
    if isinstance(data[0], dict):
        for k in ("indicator", "country", "countryiso3code"):
            v = _sub(data[0], k)
            if v:
                title_parts.append(str(v))
    if not title_parts:
        for k in ("indicator", "country", "countryiso3code"):
            v = _sub(rows[0], k)
            if v:
                title_parts.append(str(v))
    header = " | ".join(title_parts) if title_parts else "数据序列"
    lines = [f"## {header}"]
    for r in rows[:max_entries]:
        val = r.get("value")
        if val is None or val == "":
            val = "无数据"
        lines.append(f"{r.get('date')}: {val}")
    return "\n".join(lines)


def download_link_by_id(page, client, elems, element_id):
    """点击数据文件链接（CSV/Excel/PDF），触发下载并解析内容，存到 page._wr_download_text。"""
    def _invalid_id_note():
        page._wr_download_text = (
            f"element_id={element_id} 无效：当前元素清单只有 {len(elems) if elems else 0} 个元素。"
            "请基于最新截图和元素清单重新选择下载链接，不要沿用旧编号。"
        )

    # 任务级下载护栏：次数上限 + 文件去重
    if not hasattr(page, "_wr_download_count"):
        page._wr_download_count = 0
        page._wr_downloaded = set()
    if page._wr_download_count >= 3:
        page._wr_download_text = "已达到本任务下载次数上限(3次)。请基于已下载内容或页面表格作答，不要再点击下载链接。"
        logger.warning("download_link 已达次数上限，拒绝继续下载")
        return page, client

    if not elems or element_id is None:
        _invalid_id_note()
        return page, client
    idx = int(element_id) - 1
    if idx < 0 or idx >= len(elems):
        _invalid_id_note()
        return page, client
    e = elems[idx]
    loc = _locator(page, e)
    old_pages = set(page.context.pages)

    def do_click():
        for attempt in range(2):
            try:
                if loc is not None:
                    loc.click(timeout=6000)
                else:
                    cdp_mouse_move(client, e.get("x", 0), e.get("y", 0), steps=10)
                    mouse_up_and_down(page, client, e.get("x", 0), e.get("y", 0), 500)
                return
            except Exception:
                if attempt == 0:
                    # 可能被弹窗/遮罩拦截：先按 Escape 关闭再重试
                    try:
                        page.keyboard.press("Escape")
                        page.wait_for_timeout(800)
                    except Exception:
                        pass
                else:
                    raise

    try:
        with page.expect_download(timeout=10000) as dl_info:
            do_click()
        download = dl_info.value
        # 关闭点击可能新开的窗口
        for np in set(page.context.pages) - old_pages:
            try:
                np.close(run_before_unload=False)
            except Exception:
                pass
        fname = download.suggested_filename or ""
        # 去重 key 用「当前页面 URL + 文件名」：同一站点在切换筛选条件（如国家）后，
        # 同名文件实际内容可能不同（如 World Bank 选国家前后都是 API_*.zip），不应误判为重复。
        dedup_key = (getattr(page, "url", "") or "", fname)
        if dedup_key in page._wr_downloaded:
            page._wr_download_text = f"文件 {fname} 在当前页面已下载过，请直接使用之前下载的内容，不要再下载。"
            return page, client
        page._wr_downloaded.add(dedup_key)
        page._wr_download_count += 1
        tmpdir = "/tmp/wr_downloads"
        import os as _os
        _os.makedirs(tmpdir, exist_ok=True)
        path = _os.path.join(tmpdir, fname or "download.bin")
        download.save_as(path)
        text = _parse_download_file(path)
        if text:
            page._wr_download_text = text[:40000]
            logger.info(f"已解析下载文件 {fname} ({len(text)} 字符)，累计 {page._wr_download_count} 次")
        else:
            page._wr_download_text = f"文件 {fname} 下载成功但解析为空。请基于页面内容作答，不要再下载。"
            logger.warning(f"下载文件解析为空: {fname}")
        page.wait_for_timeout(1500)
    except Exception as ex:
        # 未触发下载：可能是普通链接/新开窗口，关闭新开的页面并告知模型
        new_pages = set(page.context.pages) - old_pages
        for np in new_pages:
            try:
                np.close(run_before_unload=False)
            except Exception:
                pass
        page._wr_download_text = "该链接未触发文件下载，可能只是普通网页或需要其他操作。请换用页面上其他数据入口，不要重复点击同一链接。"
        logger.warning(f"download_link 未触发下载: {ex}")
        page.wait_for_timeout(1500)
    return page, client


def reset_task_state(page):
    """每个任务开始时重置下载计数等任务级状态。"""
    try:
        page._wr_download_count = 0
        page._wr_downloaded = set()
        page._wr_download_text = ""
        page._wr_last_download_text = ""
        page._wr_system_note = ""
    except Exception:
        pass


def get_page_data(page, client, max_bytes=30000):
    """读取当前页面自己加载的数据文件（CSV/JSON 等），解析为文本供模型使用。

    通用能力：很多政府/统计页是「抓取数据文件→渲染成表格」，数据文件 URL 出现在
    页面的网络请求中。此工具直接复用页面自身的数据源，不依赖下载事件。
    对 data.worldbank.org 这类「指标页 URL 携带指标代码 + 国家过滤参数」的数据门户，
    还会直接构造并请求对应的数据 API（如 api.worldbank.org/v2/country/CN/indicator/SP.ADO.TFRT），
    把返回的年份-数值序列压缩成紧凑文本，避免下载全量 CSV。
    """
    try:
        # 1) 数据门户 URL 模式：/indicator/<CODE>?locations=XX 或 ?country=XX
        try:
            from urllib.parse import urlparse, parse_qs as _parse_qs
            pu = urlparse(getattr(page, "url", "") or "")
            path_parts = [p for p in pu.path.split("/") if p]
            if len(path_parts) >= 2 and path_parts[-2].lower() in ("indicator", "indicators"):
                code = path_parts[-1]
                q = _parse_qs(pu.query)
                loc = (q.get("locations") or q.get("country") or q.get("countries") or [None])[0]
                if loc:
                    api_url = (
                        f"https://api.worldbank.org/v2/country/{loc}/indicator/{code}"
                        "?format=json&per_page=100&date=1960:2025"
                    )
                    resp = page.request.get(api_url, timeout=20000)
                    if resp.ok:
                        import json as _json
                        data = _json.loads(resp.body().decode("utf-8", errors="replace"))
                        compact = _compact_series_json(data)
                        if compact:
                            page._wr_download_text = compact
                            logger.info(f"get_page_data: 从指标页 URL 构造数据 API {api_url} ({len(compact)} 字符)")
                            return page, client
        except Exception as e:
            logger.warning(f"get_page_data 构造数据 API 失败: {e}")

        # 2) 读取页面自身加载的数据文件（网络请求中的 CSV/JSON）
        urls = page.evaluate(
            """() => {
                const block = /jquery|SheetJS|xlsx\\.full|es6-promise|lz-string|jszip|FileSaver|chatbot|highcharts|bootstrap|\\.css|\\.svg|\\.png|\\.jpg|\\.gif|\\.woff|notification|ops_mapping|mapping_table|sd_lang|_lang\\.json/i;
                const res = performance.getEntriesByType('resource').map(e => e.name);
                return [...new Set(res)].filter(u => !block.test(u)
                    && (
                        (/\\/data\\//i.test(u) && /\\.(csv|json|txt)(\\?|$)/i.test(u))
                        || /api\\.worldbank|\\/indicator\\/|\\/v2\\/|downloadformat|\.json(\\?|$)/i.test(u)
                    )
                    && u.indexOf('/i/api/') === -1);
            }"""
        )
        if not urls:
            page._wr_download_text = "未发现页面加载的数据文件（CSV/JSON）。请改用页面表格或下载链接。"
            return page, client
        for u in urls[:5]:
            try:
                resp = page.request.get(u, timeout=15000)
                if not resp.ok:
                    continue
                body = resp.body()
                text = ""
                if ".json" in u:
                    import json as _json
                    try:
                        data = _json.loads(body.decode("utf-8", errors="replace"))
                        compact = _compact_series_json(data)
                        text = compact if compact else _json.dumps(data, ensure_ascii=False)[:max_bytes]
                    except Exception:
                        text = body.decode("utf-8", errors="replace")[:max_bytes]
                else:
                    text = body.decode("utf-8", errors="replace")[:max_bytes]
                if text.strip():
                    page._wr_download_text = text
                    logger.info(f"get_page_data: 读取 {u} ({len(text)} 字符)")
                    return page, client
            except Exception as ex:
                logger.warning(f"get_page_data 读取失败 {u}: {ex}")
        page._wr_download_text = "数据文件读取失败。请改用页面表格或下载链接。"
    except Exception as e:
        logger.warning(f"get_page_data failed: {e}")
        page._wr_download_text = ""
    return page, client


def close_extra_pages(page, max_keep=2):
    """每个动作后收敛页面数量，避免窗口爆炸（保留当前页 + 最早一页）。"""
    try:
        pages = page.context.pages
        if len(pages) <= max_keep:
            return
        keep_first = pages[0]
        for p in pages:
            if p is page or p is keep_first or p.is_closed():
                continue
            try:
                p.close(run_before_unload=False)
            except Exception:
                pass
    except Exception as e:
        logger.warning(f"close_extra_pages failed: {e}")


def _locator(page, elem):
    try:
        return page.locator(elem["base"]).nth(elem["nth"])
    except Exception:
        return None


def click_element_by_id(page, client, elems, element_id, action="click"):
    """按元素清单 id 点击（优先 Playwright 定位器，坐标兜底）。"""
    if not elems or element_id is None:
        page._wr_system_note = f"element_id={element_id} 无效：当前元素清单为空或未提供。请基于最新截图和元素清单重新选择。"
        return page, client
    idx = int(element_id) - 1
    if idx < 0 or idx >= len(elems):
        page._wr_system_note = (
            f"element_id={element_id} 无效：当前元素清单只有 {len(elems)} 个元素。"
            "请基于最新截图和元素清单重新选择，不要沿用旧编号。"
        )
        return page, client
    e = elems[idx]
    x, y = e.get("x"), e.get("y")
    try:
        loc = _locator(page, e)
        if loc is not None:
            try:
                if action == "double":
                    loc.dblclick(timeout=5000)
                elif action == "right":
                    loc.click(button="right", timeout=5000)
                elif action == "hover":
                    loc.hover(timeout=5000)
                else:
                    loc.click(timeout=5000)
                page.wait_for_timeout(2500)
                return page, client
            except Exception:
                # force 点击，绕过被其他元素遮挡的情况
                try:
                    loc.click(force=True, timeout=3000)
                    page.wait_for_timeout(2500)
                    return page, client
                except Exception:
                    # 点击最近的可交互包装（el-select / dropdown / picker 等）
                    try:
                        clicked = loc.evaluate(
                            """(el) => {
                                let t = el;
                                for (let i = 0; i < 4 && t; i++) {
                                    const c = (t.className || '').toString();
                                    if (/select|dropdown|picker|date|cal/i.test(c) || t.getAttribute('role') === 'combobox') break;
                                    t = t.parentElement;
                                }
                                if (t) {
                                    const r = t.getBoundingClientRect();
                                    if (r.width > 5 && r.height > 5) {
                                        t.click();
                                        return true;
                                    }
                                }
                                return false;
                            }"""
                        )
                        if clicked:
                            page.wait_for_timeout(2500)
                            return page, client
                    except Exception:
                        pass
    except Exception as ex:
        logger.warning(f"locator click failed ({action} id={element_id}): {ex}")
    if x is None or y is None:
        return page, client
    if action == "double":
        page, client = doubleclick(page, client, x, y, 500)
    elif action == "right":
        cdp_mouse_move(client, x, y, steps=20)
        page.mouse.click(x, y, button="right")
        page.wait_for_timeout(2500)
    elif action == "hover":
        cdp_mouse_move(client, x, y, steps=20)
    else:
        page, client = click(page, client, x, y, 500)
    return page, client


def fill_input_by_id(page, client, elems, element_id, text, submit=False):
    """按元素清单 id 填输入框（优先 Playwright fill，坐标兜底）。"""
    if not elems or element_id is None:
        page._wr_system_note = f"element_id={element_id} 无效：当前元素清单为空或未提供。请基于最新截图和元素清单重新选择。"
        return page, client
    idx = int(element_id) - 1
    if idx < 0 or idx >= len(elems):
        page._wr_system_note = (
            f"element_id={element_id} 无效：当前元素清单只有 {len(elems)} 个元素。"
            "请基于最新截图和元素清单重新选择，不要沿用旧编号。"
        )
        return page, client
    e = elems[idx]
    try:
        loc = _locator(page, e)
        if loc is not None and e.get("tag") in ("input", "textarea"):
            loc.fill(str(text), timeout=5000)
            page.wait_for_timeout(800)
            if submit:
                page.keyboard.press("Enter")
            page.wait_for_timeout(2000)
            return page, client
    except Exception as ex:
        logger.warning(f"locator fill failed (id={element_id}): {ex}")
    x, y = e.get("x"), e.get("y")
    if x is None or y is None:
        return page, client
    page, client = click_type(page, client, x, y, str(text), 500)
    if submit:
        page.keyboard.press("Enter")
        page.wait_for_timeout(1500)
    return page, client


def select_option_by_id(page, client, elems, element_id, value):
    """按元素清单 id 选择下拉选项（原生 select 用 select_option，否则点击选项文本）。"""
    if not elems or element_id is None:
        page._wr_system_note = f"element_id={element_id} 无效：当前元素清单为空或未提供。请基于最新截图和元素清单重新选择。"
        return page, client
    idx = int(element_id) - 1
    if idx < 0 or idx >= len(elems):
        page._wr_system_note = (
            f"element_id={element_id} 无效：当前元素清单只有 {len(elems)} 个元素。"
            "请基于最新截图和元素清单重新选择，不要沿用旧编号。"
        )
        return page, client
    e = elems[idx]
    try:
        loc = _locator(page, e)
        if loc is not None and e.get("tag") == "select":
            try:
                loc.select_option(label=str(value), timeout=5000)
                page.wait_for_timeout(1500)
                return page, client
            except Exception:
                loc.select_option(value=str(value), timeout=5000)
                page.wait_for_timeout(1500)
                return page, client
    except Exception as ex:
        logger.warning(f"select_option failed (id={element_id}): {ex}")
    x, y = e.get("x"), e.get("y")
    if x is not None and y is not None:
        page, client = click(page, client, x, y, 500)
    try:
        clicked = page.evaluate(
            """(val) => {
                const opts = [...document.querySelectorAll('option, li, [role="option"]')];
                const t = opts.find(o => (o.textContent || '').trim() === val);
                if (t) { t.click(); return true; }
                return false;
            }""",
            str(value),
        )
        if clicked:
            page.wait_for_timeout(1500)
    except Exception as ex:
        logger.warning(f"option click fallback failed: {ex}")
    return page, client


def press_key(page, client, key):
    """按键盘按键。"""
    try:
        page.keyboard.press(str(key))
        page.wait_for_timeout(1000)
    except Exception as ex:
        logger.warning(f"press_key failed ({key}): {ex}")
    return page, client


def pick_date(page, client, date_str):
    """选择页面日期：优先原生 date input，否则打开日历并按 年→月→日 文本点击。"""
    import re as _re
    m = _re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", str(date_str or "").strip())
    if not m:
        logger.warning(f"pick_date 日期格式无效: {date_str}")
        return page, client
    year, month, day = m.group(1), str(int(m.group(2))), str(int(m.group(3)))

    # 1) 原生 date input 或日期相关输入框
    try:
        native = page.locator('input[type="date"]')
        if native.count() > 0:
            native.first.fill(f"{year}-{month.zfill(2)}-{day.zfill(2)}", timeout=5000)
            page.wait_for_timeout(2000)
            logger.info(f"pick_date: 已填入原生日期输入框 {year}-{month}-{day}")
            return page, client
    except Exception as ex:
        logger.warning(f"pick_date 原生输入失败: {ex}")

    try:
        filled = page.evaluate(
            """(ds) => {
                const vis = (el) => el.offsetParent !== null && el.getClientRects().length > 0;
                const inputs = [...document.querySelectorAll('input')].filter(el => vis(el));
                const hit = inputs.find(el => {
                    const c = ((el.className || '') + ' ' + (el.name || '') + ' ' + (el.placeholder || '') + ' ' + (el.id || '')).toLowerCase();
                    return /date|time|cal/i.test(c);
                }) || inputs.find(el => (el.placeholder || '').toLowerCase().includes('date'));
                if (!hit) return false;
                const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
                setter.call(hit, ds);
                hit.dispatchEvent(new Event('input', {bubbles: true}));
                hit.dispatchEvent(new Event('change', {bubbles: true}));
                return true;
            }""",
            f"{year}-{month.zfill(2)}-{day.zfill(2)}",
        )
        if filled:
            page.wait_for_timeout(2500)
            logger.info(f"pick_date: 已填入日期输入框 {year}-{month}-{day}")
            return page, client
    except Exception as ex:
        logger.warning(f"pick_date 日期输入框失败: {ex}")

    # 2) 打开日历：优先点击可交互日期控件（.cal-current / 日期文本 / 日期输入框）
    try:
        opened = page.evaluate(
            """() => {
                const vis = (el) => { try { const s = getComputedStyle(el); return s.display !== 'none' && s.visibility !== 'hidden' && el.getClientRects().length > 0; } catch { return false; } };
                const clickable = document.querySelector('.cal-current') || [...document.querySelectorAll('[class*="cal-"]')].find(vis);
                if (clickable && vis(clickable)) { clickable.click(); return 'cal-current'; }
                const dateText = [...document.querySelectorAll('div,span,p,button,a')].find(el => vis(el) && /^\\d{4}[-.]\\d{1,2}[-.]\\d{1,2}$/.test((el.textContent||'').trim()));
                if (dateText) { dateText.click(); return 'date-text'; }
                return 'none';
            }"""
        )
        logger.info(f"pick_date 打开日历尝试: {opened}")
        page.wait_for_timeout(1500)
        # 若日历未打开，且页面处于默认视图（无 .cal-current），尝试先切到电影票房/非总览视图
        if opened != "cal-current":
            is_open = page.evaluate(
                """() => {
                    const vis = (el) => { try { const s = getComputedStyle(el); return s.display !== 'none' && s.visibility !== 'hidden' && el.getClientRects().length > 0; } catch { return false; } };
                    return [...document.querySelectorAll('*')].some(e => vis(e) && /calendar-container|picker-panel/i.test((e.className||'').toString()));
                }"""
            )
            if not is_open:
                tab_clicked = page.evaluate(
                    """() => {
                        const vis = (el) => { try { const s = getComputedStyle(el); return s.display !== 'none' && s.visibility !== 'hidden' && el.getClientRects().length > 0; } catch { return false; } };
                        const el = [...document.querySelectorAll('*')].find(e => vis(e) && e.childElementCount === 0 && (e.textContent||'').trim() === '电影票房');
                        if (!el) return false;
                        let t = el;
                        for (let i = 0; i < 4 && t; i++) { if (/tab|switch/i.test(String(t.className||''))) break; t = t.parentElement; }
                        if (t) { t.click(); return true; }
                        return false;
                    }"""
                )
                if tab_clicked:
                    page.wait_for_timeout(1500)
                    page.evaluate(
                        """() => {
                            const vis = (el) => { try { const s = getComputedStyle(el); return s.display !== 'none' && s.visibility !== 'hidden' && el.getClientRects().length > 0; } catch { return false; } };
                            const c = document.querySelector('.cal-current');
                            if (c && vis(c)) c.click();
                        }"""
                    )
                    page.wait_for_timeout(1500)
    except Exception as ex:
        logger.warning(f"pick_date 打开日历失败: {ex}")

    # 2.5) 若仍无日历，尝试点击任意日期输入框/日期文本兜底
    try:
        is_open = page.evaluate(
            """() => {
                const vis = (el) => { try { const s = getComputedStyle(el); return s.display !== 'none' && s.visibility !== 'hidden' && el.getClientRects().length > 0; } catch { return false; } };
                return [...document.querySelectorAll('*')].some(e => vis(e) && /calendar-container|picker-panel/i.test((e.className||'').toString()));
            }"""
        )
        if not is_open:
            page.evaluate(
                """() => {
                    const vis = (el) => { try { const s = getComputedStyle(el); return s.display !== 'none' && s.visibility !== 'hidden' && el.getClientRects().length > 0; } catch { return false; } };
                    const el = [...document.querySelectorAll('div,span,p,button,a')].find(e => vis(e) && /^\\d{4}[-.]\\d{1,2}[-.]\\d{1,2}$/.test((e.textContent||'').trim()));
                    if (el) el.click();
                }"""
            )
            page.wait_for_timeout(1500)
    except Exception:
        pass

    # 3) 在可见日历容器里按 年→月→日 文本点击（最多两轮）
    for attempt in range(2):
        try:
            result = page.evaluate(
                """async (sel) => {
                    const {year, month, day} = sel;
                    const sleep = (ms) => new Promise(r => setTimeout(r, ms));
                    const vis = (el) => { try { const s = getComputedStyle(el); return s.display !== 'none' && s.visibility !== 'hidden' && el.getClientRects().length > 0; } catch { return false; } };
                    const cals = [...document.querySelectorAll('[class*="calendar" i], [class*="picker" i], [class*="date" i], [class*="Calendar"], [class*="Picker"]')]
                        .filter(el => vis(el));
                    const scope = cals.find(el => { const r = el.getBoundingClientRect(); return r.height > 50 && r.height < 700 && r.width > 100; }) || cals[cals.length - 1] || document.body;
                    const all = () => [...scope.querySelectorAll('div,span,td,li,button,a,p')].filter(vis);
                    const findText = (pred) => all().find(pred);
                    const clickEl = (el) => { el.click(); return true; };
                    const CN_NUM = {1:'一',2:'二',3:'三',4:'四',5:'五',6:'六',7:'七',8:'八',9:'九',10:'十',11:'十一',12:'十二'};
                    const mCands = [month, month + '月', '0' + month + '月', CN_NUM[month], CN_NUM[month] + '月'];

                    const y = findText(el => {
                        const t = (el.textContent || '').trim();
                        return /^20\\d{2}年?$/.test(t) && t.length <= 6;
                    });
                    if (y) clickEl(y);
                    await sleep(700);
                    const yy = findText(el => {
                        const t = (el.textContent || '').trim();
                        // 年份下拉可能是合并文本（如 "20252026"），支持前缀匹配
                        return t === year || t === year + '年' || (t.startsWith(year) && t.length <= 12);
                    });
                    if (yy) clickEl(yy);
                    await sleep(700);
                    const mm = findText(el => {
                        const t = (el.textContent || '').trim();
                        return mCands.indexOf(t) !== -1;
                    });
                    if (mm) clickEl(mm);
                    await sleep(700);
                    const dd = findText(el => {
                        const t = (el.textContent || '').trim();
                        return (t === day || t === CN_NUM[Number(day)] || t === '0' + day) && (el.tagName === 'TD' || el.tagName === 'SPAN' || el.tagName === 'DIV');
                    });
                    if (dd) clickEl(dd);
                    await sleep(1500);
                    return {y: !!y, yy: !!yy, mm: !!mm, dd: !!dd};
                }""",
                {"year": year, "month": month, "day": day},
            )
            logger.info(f"pick_date 日历点击结果(第{attempt + 1}轮): {result}")
            if result and result.get("dd"):
                logger.info(f"pick_date: 日历点击完成 {year}-{month}-{day} -> {result}")
                return page, client
        except Exception as ex:
            logger.warning(f"pick_date 日历点击失败(第{attempt + 1}轮): {ex}")
        page.wait_for_timeout(1200)

    logger.warning(f"pick_date: 未能完成日期选择 {year}-{month}-{day}")
    return page, client


def pick_date_real(page, client, date_str):
    """选择页面日期：优先原生 date input，否则打开日历并用真实 CDP 点击 年→月→日。
    注意：部分日历（如猫眼）的年份下拉必须真实鼠标事件才能展开，JS el.click() 无效。"""
    import re as _re
    import json as _json
    m = _re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", str(date_str or "").strip())
    if not m:
        logger.warning(f"pick_date 日期格式无效: {date_str}")
        return page, client
    year, month, day = m.group(1), str(int(m.group(2))), str(int(m.group(3)))

    def find_rect(js):
        try:
            r = page.evaluate(js)
            if r and r.get("rect"):
                return r["rect"]["x"], r["rect"]["y"], r
            return None, None, r or {}
        except Exception as e:
            logger.warning(f"pick_date find_rect: {e}")
            return None, None, {}

    def real_click(x, y, label):
        if x is None:
            return False
        try:
            cdp_mouse_move(client, int(x), int(y), steps=10)
            mouse_up_and_down(page, client, int(x), int(y), 400)
            page.wait_for_timeout(700)
            return True
        except Exception as e:
            logger.warning(f"pick_date real_click {label} ({x},{y}): {e}")
            return False

    VIS_JS = "const vis = (el) => { try { const s = getComputedStyle(el); return s.display !== 'none' && s.visibility !== 'hidden' && el.getClientRects().length > 0; } catch { return false; } };"

    # 1) 原生 date input
    try:
        native = page.locator('input[type="date"]')
        if native.count() > 0:
            native.first.fill(f"{year}-{month.zfill(2)}-{day.zfill(2)}", timeout=5000)
            page.wait_for_timeout(2000)
            logger.info(f"pick_date: 已填入原生日期输入框 {year}-{month}-{day}")
            return page, client
    except Exception:
        pass

    # 2) 打开日历：优先 .cal-current（无则先切电影票房视图），否则点日期文本
    for attempt in range(3):
        x, y, _ = find_rect("""() => {
            """ + VIS_JS + r"""
            let el = document.querySelector('.cal-current');
            if (!el || !vis(el)) el = [...document.querySelectorAll('[class*="cal-"]')].find(vis);
            if (!el || !vis(el)) el = [...document.querySelectorAll('div,span,p,button,a')].find(e => vis(e) && /^\d{4}[-.]\d{1,2}[-.]\d{1,2}$/.test((e.textContent||'').trim()));
            if (!el || !vis(el)) return {rect: null};
            const r = el.getBoundingClientRect();
            return {rect: {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2)}};
        }""")
        if x is not None:
            real_click(x, y, "open-calendar")
        page.wait_for_timeout(1200)
        is_open = page.evaluate("""() => {
            """ + VIS_JS + r"""
            return [...document.querySelectorAll('*')].some(e => vis(e) && /calendar-container|picker-panel/i.test((e.className||'').toString()));
        }""")
        if is_open:
            break
        page.evaluate("""() => {
            """ + VIS_JS + r"""
            const el = [...document.querySelectorAll('*')].find(e => vis(e) && e.childElementCount === 0 && (e.textContent||'').trim() === '电影票房');
            if (!el) return false;
            let t = el;
            for (let i=0;i<4 && t;i++){ if (/tab|switch/i.test(String(t.className||''))) break; t = t.parentElement; }
            if (t) t.click();
        }""")
        page.wait_for_timeout(1200)

    # 3) 年→月→日
    CN_NUM = {1:'一',2:'二',3:'三',4:'四',5:'五',6:'六',7:'七',8:'八',9:'九',10:'十',11:'十一',12:'十二'}
    m_cands = [month, month + '月', '0' + month + '月', CN_NUM[int(month)], CN_NUM[int(month)] + '月']
    stage = {}

    x, y, stage['year_entry'] = find_rect("""() => {
        """ + VIS_JS + r"""
        const el = [...document.querySelectorAll('*')].find(e => vis(e) && /^20\d{2}年?$/.test((e.textContent||'').trim()) && (e.textContent||'').trim().length <= 6);
        if (!el) return {rect: null};
        const r = el.getBoundingClientRect();
        return {rect: {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2)}};
    }""")
    if x is not None:
        real_click(x, y, "year-entry")

    x, y, stage['year_opt'] = find_rect("""() => {
        """ + VIS_JS + r"""
        const el = [...document.querySelectorAll('.y-menu, [class*="year"]')].find(e => vis(e) && (e.textContent||'').trim() === '""" + year + r"""');
        if (!el) return {rect: null};
        const r = el.getBoundingClientRect();
        return {rect: {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2)}};
    }""")
    if x is not None:
        real_click(x, y, "year-option")

    x, y, stage['month'] = find_rect("""() => {
        """ + VIS_JS + r"""
        const cands = """ + _json.dumps(m_cands) + r""";
        const cals = [...document.querySelectorAll('[class*="calendar" i], [class*="picker" i], [class*="date" i]')].filter(vis);
        const scope = cals.find(el => { const r = el.getBoundingClientRect(); return r.height > 50 && r.height < 700 && r.width > 100; }) || cals[cals.length-1] || document.body;
        const el = [...scope.querySelectorAll('div,span,td,li,button')].find(e => vis(e) && e.childElementCount === 0 && cands.indexOf((e.textContent||'').trim()) !== -1);
        if (!el) return {rect: null};
        const r = el.getBoundingClientRect();
        return {rect: {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2)}};
    }""")
    if x is not None:
        real_click(x, y, "month")

    x, y, stage['day'] = find_rect("""() => {
        """ + VIS_JS + r"""
        const cals = [...document.querySelectorAll('[class*="calendar" i], [class*="picker" i], [class*="date" i]')].filter(vis);
        const scope = cals.find(el => { const r = el.getBoundingClientRect(); return r.height > 50 && r.height < 700 && r.width > 100; }) || cals[cals.length-1] || document.body;
        const el = [...scope.querySelectorAll('td,div,span')].find(e => vis(e) && e.childElementCount === 0 && (e.textContent||'').trim() === '""" + day + r"""');
        if (!el) return {rect: null};
        const r = el.getBoundingClientRect();
        return {rect: {x: Math.round(r.left + r.width/2), y: Math.round(r.top + r.height/2)}};
    }""")
    if x is not None:
        real_click(x, y, "day")
    page.wait_for_timeout(2000)

    shown = page.evaluate("""() => { const el = document.querySelector('.cal-current') || document.querySelector('.current-date'); return el ? (el.textContent||'').trim() : ''; }""")
    logger.info(f"pick_date 结果: 目标={year}-{month}-{day} 显示={shown} stage={ {k: bool(v.get('rect')) for k, v in stage.items()} }")
    if shown.startswith(year):
        logger.info(f"pick_date: 成功选择 {year}-{month}-{day}")
        return page, client
    logger.warning(f"pick_date: 未能完成日期选择 {year}-{month}-{day} (显示 {shown})")
    return page, client


def click_text(page, client, text):
    """按可见文本精确点击元素（搜索建议/下拉选项/标签页等）。"""
    if not text:
        return page, client, False
    try:
        clicked = page.evaluate(
            """(t) => {
                const vis = (el) => el.offsetParent !== null && el.getClientRects().length > 0;
                const all = [...document.querySelectorAll('a,button,li,div,span,td,[role="option"],[role="menuitem"],[class*="option"],[class*="item"],[class*="suggestion"]')].filter(vis);
                const txt = (el) => (el.textContent || '').trim();
                // 优先精确匹配带 href 的链接（如国家/地区表行、搜索结果），避免点到无响应的包装 div
                let hit = all.find(el => (el.tagName === 'A' || el.hasAttribute('href')) && txt(el) === t);
                if (!hit) hit = all.find(el => txt(el) === t);
                if (!hit) hit = all.find(el => {
                    const s = txt(el);
                    return s.length >= t.length && s.startsWith(t) && s.length <= t.length + 30;
                });
                if (!hit) return false;
                hit.scrollIntoView({block: 'center'});
                hit.click();
                return true;
            }""",
            str(text),
        )
        page.wait_for_timeout(2000)
        if not clicked:
            logger.warning(f"click_text: 未找到文本 {text!r}")
        return page, client, bool(clicked)
    except Exception as ex:
        logger.warning(f"click_text 失败 ({text}): {ex}")
        return page, client, False


def excute_tool_action(page, client, elems, action):
    """执行模型通过 function calling 输出的 GUI 工具动作。"""
    name = action.get("name", "")
    try:
        if name == "click_element":
            page, client = click_element_by_id(
                page, client, elems, action.get("element_id"), action.get("action", "click")
            )
        elif name == "click_text":
            page, client, _ok = click_text(page, client, action.get("text", ""))
        elif name == "download_link":
            page, client = download_link_by_id(page, client, elems, action.get("element_id"))
        elif name == "get_page_data":
            page, client = get_page_data(page, client)
        elif name == "fill_input":
            page, client = fill_input_by_id(
                page, client, elems, action.get("element_id"),
                action.get("text", ""), action.get("submit", False)
            )
        elif name == "select_option":
            page, client = select_option_by_id(
                page, client, elems, action.get("element_id"), action.get("value", "")
            )
        elif name == "press_key":
            page, client = press_key(page, client, action.get("key", "Enter"))
        elif name == "pick_date":
            page, client = pick_date_real(page, client, action.get("date", ""))
        elif name == "scroll":
            direction = action.get("direction", "down")
            delta_map = {"down": (0, 500), "up": (0, -500), "left": (-500, 0), "right": (500, 0)}
            dx, dy = delta_map.get(direction, (0, 500))
            eid = action.get("element_id")
            if eid is not None and 0 < int(eid) <= len(elems):
                e = elems[int(eid) - 1]
                page, client = scroll_menu(page, client, e.get("x", 0), e.get("y", 0), dx, dy)
            else:
                page, client = scroll(page, client, dx, dy)
        elif name == "go_back":
            try:
                page.go_back(wait_until="domcontentloaded", timeout=30000)
                page.wait_for_timeout(2000)
            except Exception as ex:
                logger.warning(f"go_back failed: {ex}")
        elif name == "wait":
            page.wait_for_timeout(4000)
        return page, client
    except Exception as e:
        logger.error(f"excute_tool_action error for {action}: {e}", exc_info=True)
        return page, client

# CDP移动
def cdp_mouse_move(client, end_x, end_y, steps=20):
    """
    使用CDP协议模拟Playwright的page.mouse.move多步移动功能
    
    params:
    client - CDP会话
    end_x, end_y - 目标坐标
    steps - 移动的步数
    """
    import time
    
    # 首先get鼠标current位置（如果无法get，可以假设一个起始位置）
    try:
        # 注意：CDP没有直接get鼠标位置的方法，这里通过JavaScriptget
        position = client.send("Runtime.evaluate", {
            "expression": "({x: window.mouseX || 0, y: window.mouseY || 0})",
            "returnByValue": True
        })
        start_x = position["result"]["value"]["x"]
        start_y = position["result"]["value"]["y"]
    except:
        # 如果无法get，假设起始位置为(0,0)
        start_x, start_y = 0, 0
    
    # 计算移动增量
    delta_x = (end_x - start_x) / steps
    delta_y = (end_y - start_y) / steps
    
    # execute多步移动
    for step in range(1, steps + 1):
        current_x = start_x + delta_x * step
        current_y = start_y + delta_y * step
        
        # 发送鼠标移动事件
        client.send("Input.dispatchMouseEvent", {
            "type": "mouseMoved", 
            "x": current_x, 
            "y": current_y
        })
        
        # 可选：添加小延迟使移动更自然
        time.sleep(0.01)  # 10毫秒延迟
    
    # 更新全局鼠标位置（可选，方便下 times调用）
    client.send("Runtime.evaluate", {
        "expression": f"window.mouseX = {end_x}; window.mouseY = {end_y};"
    })

# CDP点击
def mouse_up_and_down(page, client, x, y, time_wait=500):
    # client.send("Input.dispatchMouseEvent", {
    #     "type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1
    # })
    # page.wait_for_timeout(time_wait)  # 保持按下
    # client.send("Input.dispatchMouseEvent", {
    #     "type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1
    # })
    page.mouse.click(x, y)

# 点击
def click(page, client, x, y, time_wait=500):
    try:
        cdp_mouse_move(client, x, y, steps=20)
        #page.wait_for_timeout(500)

        # executeCDP点击操作
        mouse_up_and_down(page, client, x, y, time_wait)
        page.wait_for_timeout(3000)
    except Exception as e:
        logger.warning(f"click mouse operation failed at ({x},{y}): {e}")

    return page, client

# 双击
def doubleclick(page, client, x, y, time_wait=500):
    try:
        # execute点击操作
        cdp_mouse_move(client, x, y, steps=20)
     
        time_wait = random.randint(time_wait // 2, time_wait)
        mouse_up_and_down(page, client, x, y, time_wait)
        
        time_wait = random.randint(time_wait // 2, time_wait)
        mouse_up_and_down(page, client, x, y, time_wait)

        page.wait_for_timeout(3000)
    except Exception as e:
        logger.warning(f"doubleclick mouse operation failed at ({x},{y}): {e}")
    
    return page, client

# 按压快捷键
def hotkey(page, client, hot_key_value, time_wait=500):
    # 映射常见键名到 Playwright 格式
    key_map = {
        "ctrl": "Control", "control": "Control",
        "alt": "Alt", "shift": "Shift",
        "meta": "Meta", "cmd": "Meta", "command": "Meta",
        "enter": "Enter", "return": "Enter",
        "tab": "Tab", "escape": "Escape", "esc": "Escape",
        "backspace": "Backspace", "delete": "Delete",
        "space": "Space", "arrowup": "ArrowUp", "arrowdown": "ArrowDown",
        "arrowleft": "ArrowLeft", "arrowright": "ArrowRight",
        "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft", "right": "ArrowRight",
        "home": "Home", "end": "End",
        "pageup": "PageUp", "pagedown": "PageDown",
    }

    # CDP keyCode 映射（用于 CDP Input.dispatchKeyEvent）
    cdp_key_codes = {
        "Enter": 13, "Tab": 9, "Escape": 27, "Backspace": 8, "Delete": 46,
        " ": 32, "ArrowUp": 38, "ArrowDown": 40, "ArrowLeft": 37, "ArrowRight": 39,
        "Home": 36, "End": 35, "PageUp": 33, "PageDown": 34,
    }

    # 支持 "ctrl+a", "ctrl+shift+t", "ctrl a", "enter" 等格式
    if "+" in hot_key_value:
        keys = [k.strip() for k in hot_key_value.split("+")]
    else:
        keys = hot_key_value.strip().split()
    mapped = [key_map.get(k.lower(), k) for k in keys]

    # 单键且有 CDP keyCode → 用 CDP 直接发送（更可靠）
    if len(mapped) == 1 and mapped[0] in cdp_key_codes:
        key_name = mapped[0]
        key_code = cdp_key_codes[key_name]
        client.send("Input.dispatchKeyEvent", {
            "type": "keyDown",
            "windowsVirtualKeyCode": key_code,
            "code": key_name,
            "key": key_name,
        })
        client.send("Input.dispatchKeyEvent", {
            "type": "keyUp",
            "windowsVirtualKeyCode": key_code,
            "code": key_name,
            "key": key_name,
        })
    else:
        # 组合键用 Playwright keyboard.press
        combo = "+".join(mapped)
        page.keyboard.press(combo)

    page.wait_for_timeout(time_wait)
    return page, client

# 键入
def click_type(page, client, x, y, content, time_wait=500):
    # 1. 使用CDPexecute点击
    if x != -1 and y != -1:
        page, client = click(page, client, x, y, time_wait) 
        page.wait_for_timeout(random.randint(100, 200))
    
    system = platform.system()
    
    if system == "Darwin":  # macOS
        # 在 macOS 上使用 Command+A (Meta+A)
        page.keyboard.press("Meta+a")
    else:  # Windows 和 Linux/Ubuntu
        # 在 Windows 和 Linux 上使用 Control+A
        page.keyboard.press("Control+a")
    page.keyboard.press('Backspace')
    page.wait_for_timeout(2500)

    try:
        for char in content:
            page.keyboard.type(char, delay=random.randint(10, 50))
    except Exception as e:
        logger.warning(f"click_type typing failed: {e}")

    # execute完后暂停2秒
    page.wait_for_timeout(2000)

    return page, client

# 滑动
def scroll(page, client, delta_x, delta_y):
    viewport_size = page.viewport_size
    center_x = viewport_size["width"] / 2
    center_y = viewport_size["height"] / 2
    client.send("Input.dispatchMouseEvent", {
        "type": "mouseWheel",
        "x": center_x,
        "y": center_y,
        "deltaX": delta_x, # 正值scroll down，负值scroll up
        "deltaY": delta_y  # 正值scroll down，负值scroll up
    })
    return page, client

# 滑动(固定区域)
def scroll_menu(page, client, x, y, delta_x, delta_y):
    print("x,y,delta_y:", x, y, delta_y)
    cdp_mouse_move(client, x, y, steps=20)
    client.send("Input.dispatchMouseEvent", {
        "type": "mouseWheel",
        "x": x,
        "y": y,
        "deltaX": delta_x,
        "deltaY": delta_y  # 正值scroll down，负值scroll up
    })
    return page, client

# 拉拽
def drag(page, client, x1, y1, x2, y2, steps=20):
    """
    page - Playwrightpage对象
    client - CDP会话
    x1, y1 - 起始坐标
    x2, y2 - 目标坐标
    steps - drag过程的步数
    """
    import time
    
    # 1. move mouse到起始位置
    cdp_mouse_move(client, x1, y1, steps=steps)
    page.wait_for_timeout(100)
    
    # 2. press mouse左键
    client.send("Input.dispatchMouseEvent", {
        "type": "mousePressed",
        "x": x1,
        "y": y1,
        "button": "left",
        "clickCount": 1
    })
    page.wait_for_timeout(100)
    
    # 3. 分步移动到目标位置
    delta_x = (x2 - x1) / steps
    delta_y = (y2 - y1) / steps
    
    for step in range(1, steps + 1):
        current_x = x1 + delta_x * step
        current_y = y1 + delta_y * step
        
        client.send("Input.dispatchMouseEvent", {
            "type": "mouseMoved",
            "x": current_x,
            "y": current_y,
            "button": "left",  # drag时保持按下status
            "buttons": 1       # 表示左键被按下
        })
        
        # 添加小延迟使drag更自然
        time.sleep(0.01)  # 10毫秒延迟
    
    # 4. 在目标位置释放鼠标
    client.send("Input.dispatchMouseEvent", {
        "type": "mouseReleased",
        "x": x2,
        "y": y2,
        "button": "left",
        "clickCount": 1
    })
    
    page.wait_for_timeout(2000)  # waitdrag效果complete
    return page, client

# wait
def wait(page, client, time):
    page.wait_for_timeout(time)  # waitdrag效果complete
    return page, client

# parse动作类型
def parse_action_type(action_str):
    action_str = action_str.strip()
    if action_str.startswith('click('):
        return 'LeftClick'
    elif action_str.startswith('doubleclick(') or action_str.startswith('left_double('):
        return 'DoubleClick'
    elif action_str.startswith('right_single('):
        return 'RightClick'
    elif action_str.startswith('hover('):
        return 'Hover'
    elif action_str.startswith('select('):
        return 'Select'
    elif action_str.startswith('drag('):
        return 'Drag'
    elif action_str.startswith('hotkey(') or action_str.startswith('hotkey '):
        return 'Hotkey'
    elif action_str.startswith('type('):
        return 'Type'
    elif action_str.startswith('stop('):
        return 'Stop'
    elif action_str.startswith('scroll'):
        # 新的动作空间
        if "scroll(" in action_str: 
            if "up" in action_str:
                return 'ScrollUp'
            elif "down" in action_str:
                return 'ScrollDown'
            elif "left" in action_str:
                return 'ScrollLeft'
            elif "right" in action_str:
                return 'ScrollRight'
            else:
                logger.warning("scroll parse error in parse_action_type")
                return 'Unknown'
        else:
            logger.warning("scroll parse error in parse_action_type")
            return 'Unknown'
    elif action_str.startswith('finish(') or action_str.startswith('finished('):
        return 'Finish'
    elif action_str == 'wait()':
        return 'Wait'
    elif action_str == 'call_user()':
        return 'CallUser'
    else:
        return 'Unknown'
           
# parse动作
def parse_action(action_str):
    response = action_str
    # print(response)
    try:
        if "type(content" in response:
            type_value = extract_between_keywords(response,"content='", "')")
            if len(type_value) == 0:
                type_value = extract_between_keywords(response, 'content="', '")')
            if len(type_value) == 0:
                logger.warning("type parse 不出内容，返回 Unknown")
                return {"name": "Unknown"}

            action = {"name": "Type", "value": type_value[0]}

        elif "click(start_box=" in response:
            coord = extract_box_coordinate(response, "start_box")
            if coord:
                cx, cy = coord
                action = {"name": "LeftClick", "coordinate": [cx, cy]}
            else:
                action = {"name": "Unknown"}

        elif "left_double(start_box=" in response or "doubleclick(start_box=" in response:
            coord = extract_box_coordinate(response, "start_box")
            if coord:
                cx, cy = coord
                action = {"name": "DoubleClick", "coordinate": [cx, cy]}
            else:
                action = {"name": "Unknown"}

        elif "right_single(start_box=" in response:
            coord = extract_box_coordinate(response, "start_box")
            if coord:
                cx, cy = coord
                action = {"name": "RightClick", "coordinate": [cx, cy]}
            else:
                action = {"name": "Unknown"}

        elif "hover(start_box=" in response:
            coord = extract_box_coordinate(response, "start_box")
            if coord:
                cx, cy = coord
                action = {"name": "Hover", "coordinate": [cx, cy]}
            else:
                action = {"name": "Unknown"}

        elif "scroll(" in response:
            # 提取 direction
            dir_match = re.search(r"direction='(\w+)'", response)
            direction = dir_match.group(1) if dir_match else None

            # 提取坐标（兼容 <|box_start|> 和 (x,y) 两种格式）
            coord = extract_box_coordinate(response, "start_box")

            if direction:
                direction_map = {"up": "ScrollUp", "down": "ScrollDown", "left": "ScrollLeft", "right": "ScrollRight"}
                action = {"name": direction_map.get(direction, "ScrollDown")}
            elif "up" in response:
                action = {"name": "ScrollUp"}
            elif "down" in response:
                action = {"name": "ScrollDown"}
            elif "left" in response:
                action = {"name": "ScrollLeft"}
            elif "right" in response:
                action = {"name": "ScrollRight"}
            else:
                logger.warning("scroll parse error，返回 Unknown")
                return {"name": "Unknown"}

            if coord:
                action["coordinate"] = [coord[0], coord[1]]

        elif "hotkey" in response:
            # Support both key='...' and key="..."
            hotkey_value = extract_between_keywords(response, "key='", "')")
            if not hotkey_value:
                hotkey_value = extract_between_keywords(response, "key=\"", "\")")
            if not hotkey_value:
                hotkey_value = extract_between_keywords(response, "\"", "\"")
            if hotkey_value:
                hotkey_value = hotkey_value[0].replace(".", "")
            else:
                hotkey_value = ""
            print(f"hotkey_value:{hotkey_value}")
            action = {"name": "HotKey", "value": hotkey_value}

        elif "drag" in response:
            start = extract_box_coordinate(response, "start_box")
            end = extract_box_coordinate(response, "end_box")
            if start and end:
                x1, y1 = start
                x2, y2 = end
                action = {"name": "Drag", "bbox": [x1, y1, x2, y2]}
            else:
                # Fall back to old format
                try:
                    click_point = extract_between_keywords(response, "start_box='(", ")'")[0]
                    c1, c2 = click_point[0].split("),(")
                    x1, y1 = c1.split(",")
                    x2, y2 = c2.split(",")
                    x1, y1, x2, y2 = int(x1), int(y1), int(x2), int(y2)
                    action = {"name": "Drag", "bbox": [x1, y1, x2, y2]}
                except:
                    action = {"name": "Unknown"}

        elif response.startswith("finished(") or response.startswith("finish("):
            action = {"name": "Finish", "value": parse_finish_content(response)}

        elif "call_user()" in response:
            action = {"name": "CallUser"}

        elif "wait()" in response:
            action = {"name": "Wait"}

        else:
            action = {"name": "Unknown"}

    except:
        print("parse error")
        action = {"name": "Unknown"}

    return action


def parse_finish_content(action_str):
    """Extract the answer content from finished(content='...'). Returns '' if none."""
    if not action_str:
        return ""
    content = extract_between_keywords(action_str, "content='", "')")
    if not content:
        content = extract_between_keywords(action_str, 'content="', '")')
    if not content:
        return ""
    text = content[0]
    text = text.replace("\\'", "'").replace('\\"', '"').replace("\\n", "\n")
    return text.strip()

# execute动作
def excute_action(page, client, action):
    try:
        name = action["name"]

        # 记录动作execute前的所有page
        old_pages = set(page.context.pages)

        viewport_size = page.viewport_size
        page_height = viewport_size["height"]
        page_width = viewport_size["width"]

        if name == "Type":
            content = action["value"]
            cx,cy = -1,-1
            page, client = click_type(page, client, cx, cy, content, time_wait=1000)

        elif name == "LeftClick":
            cx,cy = action["coordinate"]
            page, client = click(page, client, cx, cy, time_wait=1000)

        elif name == "DoubleClick":
            cx,cy = action["coordinate"]
            page, client = doubleclick(page, client, cx, cy, time_wait=1000)

        elif name == "Hover":
            cx,cy = action["coordinate"]
            cdp_mouse_move(client, cx, cy, steps=20)

        elif name == "RightClick":
            cx, cy = action["coordinate"]
            cdp_mouse_move(client, cx, cy, steps=20)
            page.mouse.click(cx, cy, button="right")
            page.wait_for_timeout(3000)

        elif name == "HotKey":
            hot_key_value = action["value"]
            try:
                page, client = hotkey(page, client, hot_key_value)
            except Exception as e:
                print(f"⚠️ hotkey 执行失败 (key='{hot_key_value}'): {e}")

        elif "Scroll" in name:
            if name in ["ScrollUp", "ScrollDown", "ScrollLeft", "ScrollRight"]:
                if name == "ScrollUp":
                    delta_x = 0
                    delta_y = -(page_height - 100)
                elif name == "ScrollDown":
                    delta_x = 0
                    delta_y = page_height - 100
                elif name == "ScrollLeft":
                    delta_x = -(page_width - 100)
                    delta_y = 0
                elif name == "ScrollRight":
                    delta_x = page_width - 100
                    delta_y = 0
                
                if "coordinate" in action:
                    x, y = action["coordinate"]
                    page, client = scroll_menu(page, client, x, y, delta_x, delta_y)
                else:
                    page, client = scroll(page, client, delta_x, delta_y)

            else:
                logger.warning(f"Unknown scroll action: {name}; returning page unchanged")
                return page, client

        elif name == "Drag":
            x1, y1, x2, y2 = action["bbox"]
            page, client = drag(page, client, x1, y1, x2, y2, steps=20)

        elif name == "Wait":
            page, client = wait(page, client, time=3000)
       
        # 统一检测page跳转并清理旧page
        # 计算新增的page
        current_pages = set(page.context.pages)
        new_pages = current_pages - old_pages
        print("len new pages:", len(list(new_pages)))

        final_page = page
        final_client = client

        # 如果有new page，返回它；否则返回原page
        if new_pages:
            new_page = list(new_pages)[0]
            new_page.set_viewport_size({"width": browser_window_size_width, "height": browser_window_size_height})
            new_client = page.context.new_cdp_session(new_page)
            print(f"检测到new page，currentlyclose {len(old_pages)} 个旧page...")
            
            # 最后一页保留，防止new page打不开导致browserclose
            closed_pages = list(old_pages)[:-1]
            
            for p in closed_pages: 
                try:
                    # run_before_unload=False 强制close，忽略"是否离开"弹窗
                    p.close(run_before_unload=False)
                except Exception as e:
                    print(f"closing old pagesfailed: {e}")

            final_page = new_page
            final_client = new_client

        wait_for_rendering_complete(final_page)

        return final_page, final_client
    except Exception as e:
        logger.error(f"excute_action error for action {action}: {e}", exc_info=True)
        return page, client


# waitpage渲染
def wait_for_rendering_complete(page):
    try:
        # waitpage load和网络空闲
        page.wait_for_load_state("load", timeout=30000)
        #page.wait_for_load_state("networkidle", timeout=30000)
        page.wait_for_load_state("domcontentloaded", timeout=10000)

        # 简单checkpagestatus，如果这个调用success，page很可能是稳定的
        is_ready = page.evaluate("() => document.readyState")
        if is_ready != "complete":
            print(f"Warning: document.readyState is {is_ready}, not 'complete'")

        # 然后再attemptexecute更复杂的评估
        page.evaluate("""() => {
            return new Promise(resolve => {
                let lastHeight = document.body.scrollHeight;
                let checkCount = 0;
                const interval = setInterval(() => {
                    const currentHeight = document.body.scrollHeight;
                    if (currentHeight === lastHeight || checkCount > 10) {
                        clearInterval(interval);
                        resolve();
                    } else {
                        lastHeight = currentHeight;
                        checkCount++;
                    }
                }, 100);
            });
        }""")

        # 确保有实际内容
        page.wait_for_function("""() => {
            const content = document.body.innerText.trim();
            return content.length > 0;
        }""", timeout=5000)

    except Exception as e:
        print(f"Warning: wait_for_rendering_complete encountered an error: {e}")
        # 如果发生error，再 timesattemptwaitpage load
        try:
            page.wait_for_load_state("load", timeout=5000)
        except Exception:
            pass  # 忽略二 timeswait的error

# getvimcparse元素info
def get_vimc_elements(page):
    # ② 提取 highlight 元素
    print("🛠️ execute highlight_dom_sync 方法...")
    # page.wait_for_timeout(1000)
    # result_handle = page.evaluate_handle("""() => window.__highlight_dom_sync__?.()""")
    # page.wait_for_timeout(10000)
    page.evaluate("""() => {
    window.__highlight_completed__ = false;
    Promise.resolve(window.__highlight_dom_sync__?.())
      .then(result => {
        window.__highlight_result__ = result;
        window.__highlight_completed__ = true;
      });
    }""")
    page.wait_for_timeout(2000)
    try:
        page.wait_for_function("""() => window.__highlight_completed__ === true""", timeout=30000)
        result_handle = page.evaluate_handle("""() => window.__highlight_result__""")
        element_handles = result_handle.get_properties()
        print(f"✨ Highlight 元素数量: {len(element_handles)}")

        highlighted_elements = []
        for idx, handle in element_handles.items():
            try:
                obj = handle.json_value()
                if "attributes" in obj:
                    if "id" in obj["attributes"]:
                        obj["attributes"]["attributes_id"] = obj["attributes"]["id"]
                        del obj["attributes"]["id"]
                highlighted_elements.append(obj)
            except Exception as e:
                print(f"⚠️ 提取第 {idx} 个元素failed：{e}")

        page.evaluate("""() => window.__clear_highlight_dom_sync__?.()""")
        page.wait_for_timeout(1000)
    except Exception as e:
        return []
    return highlighted_elements

def get_url(scribe_path):
    #scribe_path_raw = scribe_path.replace("document_details_parse_", "document_details_").replace("_addthink_fix_aug", "").replace("_addthink_aug", "").replace("_aug_list.json",".json")
    scribe_path_raw = scribe_path.replace("document_details_parse_", "document_details_").replace("_addthink_fix", "").replace("_addthink", "")
    print(scribe_path_raw)
    scribe_items = json.load(open(scribe_path_raw))
    title = scribe_items["title"]
    action_list = scribe_items["actions"]
    #print(action_list[0]["description"])
    if "Navigate to" not in action_list[0]["description"]:
        return None, title
    matchs = extract_between_keywords(action_list[0]["description"], "(", ")")
    if len(matchs) == 0:
        matchs = extract_between_keywords(action_list[0]["description"], "<", ">")
    url = matchs[0].split("?")[0]
    print(url, title)    
    return url, title

def check_url_accessible(cdp_url, url, timeout=5000):
    """check URL 是否可访问（sandbox版）"""
    with sync_playwright() as p:
        headers = get_cdp_headers()
        browser = p.chromium.connect_over_cdp(cdp_url, **({"headers": headers} if headers else {}))
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.new_page()
        
        try:
            # response = page.goto(url, timeout=timeout, wait_until='domcontentloaded')
            response = page.goto(url, timeout=timeout, wait_until='commit')
            # check响应status码
            if response and response.status < 400:
                browser.close()
                return True, response.status
            else:
                browser.close()
                return False, response.status if response else None

        except Exception as e:
            browser.close()
            return False, str(e)

# 监听请求类
class RequestCollector:
    """每个进程独立的请求收集器"""
    def __init__(self):
        self.requests = []
    
    def clear(self):
        """清空请求列表"""
        self.requests = []
    
    def handle_request(self, request):
        """process每个请求"""
        req_data = {
            "timestamp": time.time(),
            "url": request.url,
            "method": request.method,
            "headers": dict(request.headers),
            "resource_type": request.resource_type,
            "post_data": None,
            "post_text": None,
            "json_data": None
        }
        
        if request.resource_type not in ["xhr", "fetch"]:
            return
        
        raw = request.post_data_buffer
        if raw:
            req_data["raw_post_data"] = raw.hex()
            try:
                text = raw.decode("utf-8")
                req_data["post_data"] = text
                try:
                    req_data["json_data"] = json.loads(text)
                except:
                    pass
                if req_data["post_data"] is None:
                    return
            except UnicodeDecodeError:
                pass
        
        self.requests.append(req_data)
    
    def save_results(self, save_result_path="capture.json"):
        """save捕获的result"""
        output = {
            "capture_time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "total_requests": len(self.requests),
            "all_requests": self.requests
        }
        
        with open(save_result_path, "w", encoding="utf-8") as f:
            json.dump(output, f, indent=4, ensure_ascii=False)
        
        print("result已save到 capture.json")
        return len(self.requests)
