import asyncio
import argparse
import json
import logging
import os
import sys
import tempfile
import time
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Optional, List, Dict, Any
from urllib.parse import urlparse


def load_env_file(env_file: Optional[str] = None):
    try:
        from dotenv import load_dotenv
        if env_file:
            load_dotenv(env_file, override=True)
        else:
            load_dotenv(override=True)
    except ImportError:
        pass


pre_parser = argparse.ArgumentParser(add_help=False)
pre_parser.add_argument("--env-file", type=str, help="Path to .env file")
pre_args, _ = pre_parser.parse_known_args()
load_env_file(pre_args.env_file)


try:
    from browser_use import Agent, Browser, Tools
    from browser_use.llm import ChatOpenAI
except ImportError as e:
    print(f"Error importing browser-use: {e}")
    print("Install with: pip install browser-use==1.0.6")
    sys.exit(1)

try:
    from playwright.async_api import async_playwright
except ImportError as e:
    print(f"Error importing playwright: {e}")
    print("Install with: pip install playwright && playwright install chromium")
    sys.exit(1)


@dataclass
class Result:
    url: str
    normalized_url: str
    platform: str = "unknown"
    cloudflare: bool = False
    cloudflare_marker: str = ""
    status: str = "pending"
    agent_success: bool = False
    error: str = ""
    final_result: str = ""
    cart: Dict[str, Any] = field(default_factory=dict)
    screenshot: str = ""
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        return d


def normalize_url(url: str) -> str:
    url = url.strip()
    if not url:
        return url
    if "://" not in url:
        return "https://" + url
    return url


def read_urls_file(path: str) -> List[str]:
    urls = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                urls.append(normalize_url(line))
    return urls


async def detect_platform(page) -> str:
    try:

        shopify = await page.evaluate("""() => {
            return !!window.Shopify ||
                   document.querySelector('script[src*="shopify"]') ||
                   document.querySelector('link[href*="shopify"]') ||
                   document.body.innerHTML.includes('shopify') ||
                   localStorage.getItem('shopify') !== null;
        }""")
        if shopify:
            return "shopify"


        woocommerce = await page.evaluate("""() => {
            return document.body.innerHTML.includes('woocommerce') ||
                   document.body.innerHTML.includes('/wp-content/') ||
                   document.body.innerHTML.includes('/wp-json/') ||
                   document.querySelector('meta[name="generator"][content*="WooCommerce"]');
        }""")
        if woocommerce:
            return "woocommerce"


        shopware = await page.evaluate("""() => {
            return !!window.shopware ||
                   document.body.innerHTML.includes('shopware') ||
                   document.querySelector('meta[name="generator"][content*="Shopware"]');
        }""")
        if shopware:
            return "shopware"


        jtl = await page.evaluate("""() => {
            return document.body.innerHTML.includes('jtl-') ||
                   document.body.innerHTML.includes('JTL-Shop');
        }""")
        if jtl:
            return "jtl"


        magento = await page.evaluate("""() => {
            return document.body.innerHTML.includes('mage-') ||
                   document.body.innerHTML.includes('Magento') ||
                   localStorage.getItem('mage-cache-storage') !== null ||
                   document.querySelector('script[src*="mage"]');
        }""")
        if magento:
            return "magento"

    except Exception:
        pass

    return "unknown"


async def detect_cloudflare(page) -> tuple[bool, str]:
    try:

        title = await page.title()
        if "just a moment" in title.lower() or "attention required" in title.lower():
            return True, f"title: {title}"


        challenge = await page.evaluate("""() => {
            return !!document.querySelector('#challenge-form') ||
                   !!document.querySelector('#challenge-running') ||
                   !!document.querySelector('[data-ray]') ||
                   !!document.querySelector('.cf-browser-verification');
        }""")
        if challenge:
            return True, "challenge_form"


        cookies = await page.context.cookies()
        for cookie in cookies:
            if cookie.get("name", "").startswith("__cf_bm") or cookie.get("name") == "cf_clearance":
                return True, f"cookie: {cookie['name']}"


        html = await page.content()
        if "cloudflare" in html.lower() and ("ray id" in html.lower() or "cf-ray" in html.lower()):
            return True, "html_marker"

    except Exception:
        pass

    return False, ""


_current_host: str = ""

tools = Tools()


@tools.action(
    "Verify the Magento shopping cart. Reads the 'mage-cache-storage' key "
    "from the page's localStorage and reports whether an item is actually "
    "in the cart. Call this after clicking 'Add to Cart' to confirm the "
    "item landed in the cart. Returns JSON with 'in_cart', "
    "'summary_count' and 'items_count'."
)
async def verify_magento_cart() -> str:
    global _current_host

    if not _current_host:
        return json.dumps({
            "in_cart": False,
            "summary_count": 0,
            "items_count": 0,
            "error": "No current host set"
        })

    cdp_url = os.environ.get("MAGENTO_CDP_URL")
    if not cdp_url:
        return json.dumps({
            "in_cart": False,
            "summary_count": 0,
            "items_count": 0,
            "error": "CDP URL not set in environment"
        })

    try:
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(cdp_url)

            try:
                for context in browser.contexts:
                    for page in context.pages:
                        try:
                            page_host = urlparse(page.url).netloc.lower()
                            current_host = _current_host.lower()

                            if not (
                                page_host == current_host or
                                page_host.endswith("." + current_host) or
                                current_host.endswith("." + page_host)
                            ):
                                continue

                            result = await page.evaluate("""() => {
                                const raw = localStorage.getItem('mage-cache-storage');

                                if (raw == null) {
                                    return { found: false };
                                }

                                try {
                                    const data = JSON.parse(raw);

                                    return {
                                        found: true,
                                        cart: data && data.cart ? data.cart : null
                                    };
                                } catch {
                                    return {
                                        found: false,
                                        error: "parse_failed"
                                    };
                                }
                            }""")

                            if result.get("found") and result.get("cart"):
                                cart = result["cart"]

                                summary_count = cart.get("summary_count", 0)
                                items = cart.get("items", [])

                                items_count = (
                                    len(items) if isinstance(items, list) else 0
                                )

                                in_cart = summary_count > 0 or items_count > 0

                                return json.dumps({
                                    "in_cart": in_cart,
                                    "summary_count": summary_count,
                                    "items_count": items_count
                                })

                        except Exception:
                            continue

                return json.dumps({
                    "in_cart": False,
                    "summary_count": 0,
                    "items_count": 0,
                    "note": "No mage-cache-storage found for current host"
                })

            finally:
                await browser.close()

    except Exception as e:
        return json.dumps({
            "in_cart": False,
            "summary_count": 0,
            "items_count": 0,
            "error": f"CDP connection failed: {str(e)}"
        })


AGENT_TASK_PROMPT = """
You are an AI browser agent tasked with adding a product to cart and reaching the checkout delivery form.

Follow these steps EXACTLY:

1. DETECT & INSPECT
   - First determine the shop platform (Magento vs Shopify / WooCommerce / Shopware / JTL / other)
   - Check for Cloudflare protection ("Just a moment…" / CAPTCHA / __cf_bm cookie / HTTP 403)
   - Determine what kind of page you landed on (homepage, category grid, product page, search/CMS/cart/error page)
   - LOOK, don't assume. If Cloudflare blocks you, report "blocked by Cloudflare" and finish — do not retry endlessly.

2. OVERLAYS
   - Dismiss cookie banners, consent managers (Usercentrics / CookieFirst / eRecht24), newsletter popups, age/region gates, chat widgets
   - Prefer "Accept all" / "Alle akzeptieren" / "Alles akzeptieren"; any dismissal method is fine
   - Re-check after every navigation. A hard CAPTCHA / login wall is a reported blocker.

3. ADD TO CART
   - From a product page: click "Add to Cart" / "In den Warenkorb" / "Zum Warenkorb hinzufügen"
   - From a listing/homepage: open a product first (click a product link/image)
   - Select required options (size, color, etc.) if prompted

4. VERIFY
   - Call verify_magento_cart AS A TOOL / FUNCTION CALL, not as Python code
   - Only finish after it returns in_cart: true
   - If the platform is not Magento, verify_magento_cart will legitimately return in_cart: false (no mage-cache-storage) — report the platform and finish instead of fabricating a Magento cart

5. CHECKOUT
   - Open the cart (click cart icon / "Warenkorb" / "Cart")
   - Click "Proceed to Checkout" / "Zur Kasse" / "Checkout" / "Kasse"
   - Reach the delivery/shipping address form (email, name, street, ZIP, city, country, phone)
   - Do NOT fill the form
   - Scroll it into view, leave the browser on that page, then finish

IMPORTANT: Call verify_magento_cart as a TOOL / FUNCTION CALL, not as Python code (verify_magento_cart() → NameError).
"""


async def capture_checkout_screenshot(cdp_url: str, current_url: str, screenshot_dir: Path, url_index: int) -> str:
    try:
        domain = urlparse(current_url).netloc.replace(":", "_").replace(".", "_")
        screenshot_path = screenshot_dir / f"{url_index:02d}_{domain}.png"

        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(cdp_url)
            try:

                checkout_page = None
                for context in browser.contexts:
                    for page in context.pages:
                        page_url = page.url.lower()
                        if any(keyword in page_url for keyword in
                               ["checkout", "onepage", "kasse", "cassa", "warenkorb", "cart"]):

                            page_host = urlparse(page.url).netloc.lower()
                            current_host = urlparse(current_url).netloc.lower()
                            if page_host == current_host or page_host.endswith("." + current_host):
                                checkout_page = page
                                break
                    if checkout_page:
                        break

                if not checkout_page:

                    for context in browser.contexts:
                        for page in context.pages:
                            page_host = urlparse(page.url).netloc.lower()
                            current_host = urlparse(current_url).netloc.lower()
                            if page_host == current_host or page_host.endswith("." + current_host):
                                checkout_page = page
                                break
                        if checkout_page:
                            break

                if checkout_page:
                    await checkout_page.screenshot(path=str(screenshot_path), full_page=True)
                    return str(screenshot_path)
                else:
                    return ""
            finally:
                await browser.close()
    except Exception as e:
        logging.warning(f"Screenshot failed: {e}")
        return ""


async def reread_cart_ground_truth(cdp_url: str, current_url: str) -> Dict[str, Any]:
    global _current_host
    _current_host = urlparse(current_url).netloc.lower()

    try:
        async with async_playwright() as p:
            browser = await p.chromium.connect_over_cdp(cdp_url)

            try:
                for context in browser.contexts:
                    for page in context.pages:
                        try:
                            page_host = urlparse(page.url).netloc.lower()
                            current_host = _current_host

                            if not page_host or not current_host:
                                continue

                            if not (
                                page_host == current_host or
                                page_host.endswith("." + current_host) or
                                current_host.endswith("." + page_host)
                            ):
                                continue

                            result = await page.evaluate("""() => {
                                const raw = localStorage.getItem('mage-cache-storage');

                                if (raw == null) {
                                    return { found: false };
                                }

                                try {
                                    const data = JSON.parse(raw);

                                    return {
                                        found: true,
                                        cart: data && data.cart ? data.cart : null
                                    };
                                } catch {
                                    return { found: false };
                                }
                            }""")

                            if result.get("found") and result.get("cart"):
                                cart = result["cart"]

                                summary_count = cart.get("summary_count", 0)
                                items = cart.get("items", [])

                                items_count = (
                                    len(items) if isinstance(items, list) else 0
                                )

                                in_cart = summary_count > 0 or items_count > 0

                                return {
                                    "in_cart": in_cart,
                                    "summary_count": summary_count,
                                    "items_count": items_count
                                }

                        except Exception:
                            continue

                return {
                    "in_cart": False,
                    "summary_count": 0,
                    "items_count": 0
                }

            finally:
                await browser.close()

    except Exception as e:
        return {
            "in_cart": False,
            "summary_count": 0,
            "items_count": 0,
            "error": str(e)
        }


async def process_url(
    url: str,
    url_index: int,
    args: argparse.Namespace,
    screenshot_dir: Path,
    results: List[Result]
) -> Result:
    global _current_host

    normalized = normalize_url(url)
    result = Result(url=url, normalized_url=normalized)
    results.append(result)

    logging.info(f"[{url_index}] Processing: {normalized}")


    user_data_dir = args.profile_dir or tempfile.mkdtemp(prefix="magento_agent_")
    cdp_port = args.cdp_port or 9222
    cdp_url = f"http://127.0.0.1:{cdp_port}"


    os.environ["MAGENTO_CDP_URL"] = cdp_url
    _current_host = urlparse(normalized).netloc.lower()

    playwright = None
    browser_context = None
    browser_use_browser = None
    agent = None

    try:

        playwright = await async_playwright().start()

        launch_args = [
            f"--remote-debugging-port={cdp_port}",
            "--remote-allow-origins=*",
            "--no-first-run",
            "--no-default-browser-check",
        ]

        if args.proxy:
            launch_args.append(f"--proxy-server={args.proxy}")

        if args.user_agent:
            launch_args.append(f"--user-agent={args.user_agent}")


        stealth_script = """
        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
        window.chrome = {runtime: {}};
        Object.defineProperty(navigator, 'languages', {get: () => ['de-DE', 'de', 'en-US', 'en']});
        Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
        """


        channel = args.channel
        executable_path = args.executable_path

        if channel:
            browser_context = await playwright.chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                channel=channel,
                headless=args.headless,
                args=launch_args,
                viewport={"width": 1280, "height": 720},
            )
        elif executable_path:
            browser_context = await playwright.chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                executable_path=executable_path,
                headless=args.headless,
                args=launch_args,
                viewport={"width": 1280, "height": 720},
            )
        else:
            browser_context = await playwright.chromium.launch_persistent_context(
                user_data_dir=user_data_dir,
                headless=args.headless,
                args=launch_args,
                viewport={"width": 1280, "height": 720},
            )

        if args.stealth_js:
            await browser_context.add_init_script(stealth_script)


        if args.cookies and Path(args.cookies).exists():
            with open(args.cookies, "r") as f:
                cookies = json.load(f)
            await browser_context.add_cookies(cookies)


        for _ in range(30):
            try:
                req_context = await playwright.request.new_context()
                resp = await req_context.get(f"{cdp_url}/json/version", timeout=1000)
                await req_context.dispose()
                if resp.ok:
                    break
            except Exception:
                pass
            await asyncio.sleep(0.5)
        else:
            raise RuntimeError("CDP endpoint not ready")


        page = browser_context.pages[0] if browser_context.pages else await browser_context.new_page()

        try:
            response = await page.goto(
                normalized,
                wait_until="domcontentloaded",
                timeout=60000
            )

            await page.wait_for_timeout(1500)
        except Exception as e:
            result.status = "navigation_error"
            result.error = f"Could not open target URL before agent startup: {e}"
            return result


        result.platform = await detect_platform(page)
        cf_blocked, cf_marker = await detect_cloudflare(page)

        if response and response.status == 403:
            try:
                headers = await response.all_headers()
                if "cloudflare" in headers.get("server", "").lower():
                    cf_blocked = True
                    cf_marker = "HTTP 403 from Cloudflare"
            except Exception:
                pass

        result.cloudflare = cf_blocked
        result.cloudflare_marker = cf_marker

        if cf_blocked:
            result.status = "blocked_cloudflare"
            logging.info(f"[{url_index}] Cloudflare detected: {cf_marker}")
            return result

        if result.platform != "magento":
            result.status = "platform_mismatch"
            logging.info(f"[{url_index}] Platform: {result.platform} (not Magento)")
            return result

        logging.info(
            f"[{url_index}] Opened target page: {page.url} "
            f"(platform: {result.platform})"
        )


        browser_use_browser = Browser(cdp_url=cdp_url, keep_alive=True)


        api_key = os.environ.get("DEEPSEEK_API_KEY")
        if not api_key:
            raise RuntimeError("DEEPSEEK_API_KEY not set")

        model_name = args.model or os.environ.get(
            "DEEPSEEK_MODEL",
            "deepseek-flash"
        )

        llm = ChatOpenAI(
            model=model_name,
            api_key=args.api_key or api_key,
            base_url="https://api.deepseek.com/"
        )


        agent = Agent(
            task=AGENT_TASK_PROMPT,
            llm=llm,
            browser=browser_use_browser,
            tools=tools,
        )


        try:
            agent_result = await asyncio.wait_for(
                agent.run(max_steps=args.max_steps),
                timeout=args.timeout
            )
            result.final_result = agent_result.final_result() if agent_result else ""
            result.agent_success = agent_result.success if agent_result else False
            result.error = agent_result.error if agent_result and agent_result.error else ""
        except asyncio.TimeoutError:
            result.error = "Agent timeout"
            result.status = "timeout"
            return result
        except Exception as e:
            result.error = f"Agent error: {e}"
            result.status = "error"
            return result


        ground_truth_cart = await reread_cart_ground_truth(cdp_url, normalized)
        result.cart = ground_truth_cart

        if ground_truth_cart.get("in_cart"):
            screenshot_path = await capture_checkout_screenshot(
                cdp_url, normalized, screenshot_dir, url_index
            )
            result.screenshot = screenshot_path

            if screenshot_path:
                result.status = "success"
            else:
                result.status = "checkout_not_verified"
        else:
            result.status = "cart_empty"
            logging.info(f"[{url_index}] Cart verification failed (empty)")

    except Exception as e:
        result.error = f"Processing error: {e}"
        result.status = "error"
        logging.error(f"[{url_index}] Error: {e}")

    finally:

        if browser_use_browser:
            try:
                await browser_use_browser.stop()
            except Exception:
                pass
        if browser_context:
            try:
                await browser_context.close()
            except Exception:
                pass
        if playwright:
            try:
                await playwright.stop()
            except Exception:
                pass


        if not args.profile_dir and Path(user_data_dir).exists():
            import shutil
            shutil.rmtree(user_data_dir, ignore_errors=True)

    return result


async def main_async(args: argparse.Namespace):

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[logging.StreamHandler(sys.stdout)]
    )


    urls = read_urls_file(args.urls)
    if not urls:
        logging.error("No URLs found in input file")
        return 1

    logging.info(f"Found {len(urls)} URLs to process")


    screenshot_dir = Path(args.screenshot_dir)
    screenshot_dir.mkdir(parents=True, exist_ok=True)


    results: List[Result] = []

    for i, url in enumerate(urls):
        await process_url(url, i + 1, args, screenshot_dir, results)


        if args.stop_on_success and results[-1].status == "success":
            logging.info("Stop-on-success: stopping after first successful cart")
            break


        if i < len(urls) - 1:
            await asyncio.sleep(1)


    output_path = Path(args.output)
    output_data = [r.to_dict() for r in results]
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(output_data, f, indent=2, ensure_ascii=False)

    logging.info(f"Results written to {output_path}")


    success_count = sum(1 for r in results if r.status == "success")
    blocked_count = sum(1 for r in results if r.status == "blocked_cloudflare")
    platform_mismatch = sum(1 for r in results if r.status == "platform_mismatch")

    logging.info(f"Summary: {success_count} success, {blocked_count} Cloudflare blocked, "
                 f"{platform_mismatch} non-Magento, {len(results)} total")

    return 0


def main():
    parser = argparse.ArgumentParser(
        description="Magento Cart Agent - AI browser agent for add-to-cart and checkout capture",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python magento_cart_agent.py --urls urls.txt
  python magento_cart_agent.py --urls urls.txt --headless --channel chrome
  python magento_cart_agent.py --urls urls.txt --stop-on-success --max-steps 30
  python magento_cart_agent.py --urls urls.txt --env-file ../.env --proxy http://user:pass@host:8080
"""
    )


    parser.add_argument("--urls", required=True, help="Path to URLs file (one per line)")

    parser.add_argument("--model", help="Model name (default: deepseek-flash for DeepSeek)")
    parser.add_argument("--api-key", help="API key (default: from DEEPSEEK_API_KEY env)")


    parser.add_argument("--cdp-port", type=int, default=9222, help="CDP remote debugging port")
    parser.add_argument("--profile-dir", help="Persistent profile directory (default: temp)")
    parser.add_argument("--channel", choices=["chrome", "msedge"], help="Browser channel (uses installed Chrome/Edge)")
    parser.add_argument("--executable-path", help="Full path to browser executable")
    parser.add_argument("--headless", action="store_true", help="Run headless")
    parser.add_argument("--proxy", help="Proxy URL (scheme://[user:pass@]host[:port])")
    parser.add_argument("--user-agent", help="Custom user agent")
    parser.add_argument("--cookies", help="Path to JSON cookies file")
    parser.add_argument("--stealth-js", action="store_true", default=True, help="Enable stealth scripts (default: on)")
    parser.add_argument("--no-stealth-js", dest="stealth_js", action="store_false", help="Disable stealth scripts")


    parser.add_argument("--max-steps", type=int, default=50, help="Max agent steps per URL")
    parser.add_argument("--timeout", type=int, default=300, help="Timeout per URL (seconds)")
    parser.add_argument("--stop-on-success", action="store_true", help="Stop after first verified cart")


    parser.add_argument("--screenshot-dir", default="checkout_screenshots", help="Screenshot output directory")
    parser.add_argument("--output", default="results.json", help="Results JSON output file")
    parser.add_argument("--env-file", help="Path to .env file (also loads root .env if not specified)")

    args = parser.parse_args()


    if not Path(args.urls).exists():
        parser.error(f"URLs file not found: {args.urls}")


    try:
        return asyncio.run(main_async(args))
    except KeyboardInterrupt:
        logging.info("Interrupted by user")
        return 130
    except Exception as e:
        logging.error(f"Fatal error: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
