"""BOSS scraper — Playwright native input + main-page JS extraction."""
import asyncio, logging, os, tempfile
from urllib.parse import quote

log = logging.getLogger("boss-scraper")
SCREENSHOT_DIR = os.path.join(tempfile.gettempdir(), "boss-recruiter-screenshots")
os.makedirs(SCREENSHOT_DIR, exist_ok=True)

CITY = {"北京":"101010100","上海":"101020100","广州":"101280100","深圳":"101280600",
        "杭州":"101210100","成都":"101270100","南京":"101190100","武汉":"101200100",
        "西安":"101110100"}
BOSS = "https://www.zhipin.com"
CS = "li.geek-info-card,.geek-card,.candidate-card,[data-geek-id],[data-expect],[data-uid],.geek-item,.candidate-recommend,.card-item,[class*='list-card']"


class BossScraper:
    def __init__(self, browser):
        self.browser = browser

    def _cc(self, city): return CITY.get(city, city) if city else ""

    async def _ensure_page(self):
        p = self.browser.page
        try: url = p.url
        except Exception: url = ""
        if url.startswith("chrome:") or url.startswith("about:") or not url:
            try:
                await p.goto(f"{BOSS}/web/chat", wait_until="networkidle", timeout=60000)
            except Exception:
                await p.goto(f"{BOSS}/web/chat", wait_until="domcontentloaded", timeout=60000)
            await asyncio.sleep(4)
        return p

    async def _cleanup_dialogs(self):
        try:
            await self.browser.page.evaluate(
                "document.querySelectorAll('.dialog-wrap,.boss-layer__wrapper,.boss-popup__wrapper').forEach(d=>d.remove())")
        except: pass
        await asyncio.sleep(0.3)

    # ═══════════════════════════════════════════════════════════════════════
    #  search
    # ═══════════════════════════════════════════════════════════════════════

    async def search_candidates(self, keyword, city="", experience="", salary="", count=30):
        p = await self._ensure_page()
        code = self._cc(city)
        log.info(f"search: '{keyword}' city={city} count={count}")

        # 1) navigate & wait for iframe to load
        try:
            await p.goto(f"{BOSS}/web/chat", wait_until="networkidle", timeout=60000)
        except Exception:
            await p.goto(f"{BOSS}/web/chat", wait_until="domcontentloaded", timeout=60000)
        log.info("waiting for iframe to load...")
        for _ in range(25):
            if await self._iframe_ready(p):
                break
            await asyncio.sleep(1)

        # 2) type keyword with Playwright native .fill() (triggers React)
        ok = await self._playwright_fill_input(p, keyword)
        if not ok:
            log.info("Playwright fill failed; falling back to page JS input")
            await self._iframe_input_via_main(p, keyword)
        await asyncio.sleep(6)

        # 3) extract via page JS (reliable, no Frame detach)
        for attempt in range(6):
            cards = await self._extract_iframe_cards(p, count)
            if cards is not None:
                log.info(f"extracted {len(cards)} cards (attempt {attempt+1})")
                return cards
            await asyncio.sleep(1.5)

        diag = await self._diagnose_iframe(p)
        return [{"error": f"extraction failed — diag={diag}"}]

    # ═══════════════════════════════════════════════════════════════════════
    #  click sidebar tab (deep search, search, etc.)
    # ═══════════════════════════════════════════════════════════════════════

    async def _click_tab(self, p, tab_text):
        """Click a sidebar tab by exact text (e.g. '深度搜索', '搜索').
        Uses Playwright native locator which generates real pointer events.
        """
        for attempt in range(3):
            try:
                el = p.get_by_text(tab_text, exact=True).first
                if el:
                    await el.click(timeout=3000)
                    log.info(f"clicked tab '{tab_text}' via get_by_text")
                    return True
            except Exception:
                pass
            try:
                el = p.locator(f"text={tab_text}").first
                if el:
                    await el.click(timeout=3000)
                    log.info(f"clicked tab '{tab_text}' via text locator")
                    return True
            except Exception:
                pass
            try:
                # fallback: JS find + mouse click at coordinates
                coords = await p.evaluate(f"""(text) => {{
                    const all = document.querySelectorAll('*');
                    for (const el of all) {{
                        if ((el.textContent||'').trim() === text && el.offsetHeight>0 && el.tagName!=='BODY'&&el.tagName!=='HTML') {{
                            const r = el.getBoundingClientRect();
                            return {{x:r.x+r.width/2, y:r.y+r.height/2}};
                        }}
                    }}
                    return null;
                }}""", tab_text)
                if coords:
                    await p.mouse.click(coords['x'], coords['y'])
                    log.info(f"clicked tab '{tab_text}' via mouse at ({coords['x']:.0f},{coords['y']:.0f})")
                    return True
            except Exception:
                pass
            await asyncio.sleep(1)
        return False

    # ═══════════════════════════════════════════════════════════════════════
    #  Playwright native input on iframe (grab-use-release)
    # ═══════════════════════════════════════════════════════════════════════

    async def _playwright_fill_input(self, p, keyword):
        """Grab iframe frame → .fill() → .press('Enter') → release.

        Uses tight try/retry — frame is re-acquired from page.frames each attempt.
        """
        for attempt in range(5):
            frame = await self._get_iframe_frame(p)
            if not frame:
                await asyncio.sleep(0.5)
                continue
            try:
                # Phase 1: find and fill the visible text input
                inp = None
                for sel in [
                    "input:not([type='hidden']):not([type='submit'])",
                    "input[type='text']",
                    "input.search-input",
                    ".search-form input",
                ]:
                    try:
                        inp = await frame.query_selector(sel)
                        if inp is not None:
                            break
                    except Exception:
                        continue
                if not inp:
                    log.warning(f"attempt {attempt+1}: no input in frame")
                    continue

                # Phase 2: fill + press — do NOT hold frame ref after this
                await inp.click()
                await asyncio.sleep(0.1)
                await inp.fill("")
                await inp.fill(keyword)
                await asyncio.sleep(0.1)
                await inp.press("Enter")
                log.info(f"Playwright fill+Enter OK (attempt {attempt+1}, sel={sel})")
                return True

            except Exception as e:
                log.warning(f"fill attempt {attempt+1}: {type(e).__name__}: {e}")
                await asyncio.sleep(0.3)
                continue

        return False

    async def _get_iframe_frame(self, p):
        """Get the zhipin iframe frame from page.frames (no DOM query)."""
        main_url = ""
        try:
            main_url = p.main_frame.url or ""
        except Exception:
            pass
        try:
            for f in p.frames:
                url = f.url or ""
                if url == main_url or "about:blank" in url:
                    continue
                if "zhipin.com" in url:
                    return f
        except Exception:
            pass
        return None

    # ═══════════════════════════════════════════════════════════════════════
    #  page-JS helpers (reliable, no Frame API)
    # ═══════════════════════════════════════════════════════════════════════

    async def _iframe_ready(self, p):
        js = """() => {
            const iframes = document.querySelectorAll('iframe');
            for (const ifr of iframes) {
                try {
                    const doc = ifr.contentDocument || ifr.contentWindow.document;
                    if (!doc) continue;
                    const loading = doc.querySelector('.page-loading,.loading,.load-mask,[class*="loading"]');
                    const total = doc.querySelectorAll('*').length;
                    return total > 500 && !loading;
                } catch(e) { return false; }
            }
            return false;
        }"""
        try:
            return await p.evaluate(js)
        except Exception:
            return False

    async def _diagnose_iframe(self, p):
        js = """() => {
            const ifr = document.querySelector('iframe');
            if (!ifr) return 'no_iframe';
            try {
                const doc = ifr.contentDocument || ifr.contentWindow.document;
                if (!doc) return 'no_doc';
                const text = (doc.body ? doc.body.innerText : '').slice(0,200).replace(/\\n/g,'|');
                const tags = doc.querySelectorAll('*').length;
                const cardEls = doc.querySelectorAll('.candidate-recommend,.card-item,[class*="list-card"]').length;
                return 'tags='+tags+'|cardEls='+cardEls+'|body='+text;
            } catch(e) { return 'err:'+e.message; }
        }"""
        try:
            return await p.evaluate(js)
        except Exception as e:
            return f"eval_err:{e}"

    async def _iframe_input_via_main(self, p, keyword):
        """Fallback: type keyword via page JS (if Playwright frame fails)."""
        js = f"""(kw) => {{
            const ifr = document.querySelector('iframe');
            if (!ifr) return 'no_iframe';
            let doc;
            try {{ doc = ifr.contentDocument || ifr.contentWindow.document; }} catch(e) {{ return 'cross_origin'; }}
            if (!doc) return 'no_doc';
            const inputs = doc.querySelectorAll('input:not([type="hidden"]):not([type="submit"])');
            for (const inp of inputs) {{
                if (!inp.offsetParent) continue;
                inp.focus();
                Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(inp, kw);
                inp.dispatchEvent(new Event('input',{{bubbles:true}}));
                inp.dispatchEvent(new Event('change',{{bubbles:true}}));
                inp.dispatchEvent(new KeyboardEvent('keydown',{{key:'Enter',code:'Enter',keyCode:13,bubbles:true}}));
                return 'typed:'+(inp.placeholder||inp.className);
            }}
            return 'no_input';
        }}"""
        try:
            r = await p.evaluate(js, keyword)
            log.info(f"page-JS input: {r}")
            return r and "no_" not in r
        except Exception as e:
            log.warning(f"page-JS input error: {e}")
            return False

    async def _extract_iframe_cards(self, p, count):
        """Extract candidate cards via page JS (contentDocument)."""
        count_js = f"""(css) => {{
            const ifr = document.querySelector('iframe');
            if (!ifr) return 0;
            let doc;
            try {{ doc = ifr.contentDocument || ifr.contentWindow.document; }} catch(e) {{ return 0; }}
            if (!doc) return 0;
            const cs = doc.querySelectorAll(css);
            if (cs.length > 0) {{
                doc.defaultView.scrollTo(0, doc.body.scrollHeight);
                return cs.length;
            }}
            return 0;
        }}"""
        try:
            n = await p.evaluate(count_js, CS)
        except Exception:
            return None
        if n == 0:
            return None

        extract_js = f"""(css) => {{
            const ifr = document.querySelector('iframe');
            let doc;
            try {{ doc = ifr.contentDocument || ifr.contentWindow.document; }} catch(e) {{ return null; }}
            if (!doc) return null;
            const cs = doc.querySelectorAll(css);
            let r=[];
            cs.forEach((c,i)=>{{
                const t=(c.innerText||'').split('\\n').map(l=>l.trim()).filter(Boolean);
                const bad=new Set(['热搜','刚刚活跃','今日活跃','本周活跃','2周内活跃','在线','新牛人','回复率']);
                const nm=s=>/^[\\u4e00-\\u9fa5\u00b7]{{2,6}}$/.test(s)&&!bad.has(s);
                const na=t.find(nm)||'?';
                let a='',ex='',ed='',st='',sa='';
                for(const l of t){{
                  if(l.includes('岁'))a=l;else if(/\\d+年/.test(l))ex=l;
                  else if(/本科|硕士|博士|大专/.test(l))ed=l;
                  else if(/在职|离职|到岗|应届/.test(l))st=l;
                  else if(/\\d+K|面议/.test(l))sa=l;
                }}
                const tg=[...c.querySelectorAll('span,[class*=tag]')].map(e=>e.innerText.trim()).filter(x=>x&&x.length<20).slice(0,8);
                const lk=c.querySelector('a[href]');
                let eid=lk?.dataset?.expect||c.dataset?.expect||c.dataset?.geekId||'';
                if(!eid&&lk){{const h=lk.getAttribute('href')||'';const m=h.match(/expectId=(\\d+)/)||h.match(/(\\d{6,})/);if(m)eid=m[1];}}
                if(!eid){{c.querySelectorAll('[data-expect],[data-geek-id]').forEach(el=>{{if(!eid)eid=el.dataset.expect||el.dataset.geekId||'';}});}}
                // Generate fallback ID from index + timestamp so data flows through
                if(!eid){{eid='idx_'+i+'_'+Date.now();}}
                const resumeUrl = lk ? lk.href : '';
                r.push({{index:i,name:na,age:a,experience:ex,education:ed,jobStatus:st,salary:sa,skills:tg,
                  expectId:eid,
                  expectCity:'',company:'',school:'',fullText:t.join(' ').slice(0,500),resumeUrl:resumeUrl}});
            }});
            return r;
        }}"""
        try:
            data = await p.evaluate(extract_js, CS)
            return data if data else None
        except Exception as e:
            log.warning(f"extract error: {e}")
            return None

    # ═══════════════════════════════════════════════════════════════════════
    #  view candidate
    # ═══════════════════════════════════════════════════════════════════════

    async def view_candidate_by_index(self, index):
        p = self.browser.page
        await self._cleanup_dialogs()
        js = f"""(idx) => {{
            const ifr = document.querySelector('iframe');
            if (!ifr) return false;
            let doc;
            try {{ doc = ifr.contentDocument || ifr.contentWindow.document; }} catch(e) {{ return false; }}
            if (!doc) return false;
            const cs = doc.querySelectorAll('{CS}');
            if (idx >= cs.length) return false;
            cs[idx].click();
            return true;
        }}"""
        ok = await p.evaluate(js, index)
        if not ok:
            return {"error": f"idx {index} out of range"}
        await asyncio.sleep(3)
        dlg = await p.query_selector("div.boss-dialog__body,.dialog-wrap.active,.resume-dialog")
        if not dlg:
            return {"error": "no dialog"}
        sp = os.path.join(SCREENSHOT_DIR, f"resume_{index}.png")
        with open(sp, "wb") as fh:
            fh.write(await dlg.screenshot())
        return {"status": "ok", "screenshot": sp, "index": index}
