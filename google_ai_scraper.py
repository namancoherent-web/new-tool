#!/usr/bin/env python3
"""
Google AI Mode Direct Scraper - FIXED HEADLESS MODE
Uses Google's AI Mode page directly for reliable AI responses.

Pipeline:
- Open Google AI Mode
- Ask a question
- Grab HTML of main content area (with fallbacks)
- Clean HTML into plain text
- Heuristically slice out ONLY the AI answer part
- Collapse to a single well-formed paragraph
- Detect tables in the AI HTML and:
    - keep them as markdown internally
    - pretty-print them as ASCII tables using tabulate in the terminal
"""

import threading
import time
import random
import json
import re
from datetime import datetime
from pathlib import Path

from selenium import webdriver
from selenium.webdriver.common.by import By
from selenium.webdriver.common.keys import Keys
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import ElementNotInteractableException, StaleElementReferenceException, TimeoutException
from webdriver_manager.chrome import ChromeDriverManager
from selenium.webdriver.chrome.service import Service

from bs4 import BeautifulSoup
from tabulate import tabulate

# ChromeDriverManager().install() does a filesystem + version-check pass
# (sometimes a network round-trip) every time it's called. With multiple
# discovery attempts launching browsers concurrently, calling this fresh
# per-instance meant every single attempt re-did that check, and
# webdriver-manager's own cache-file locking could serialize otherwise-
# parallel browser launches on it -- confirmed as a real slowdown: attempts
# that should run side-by-side were visibly opening one at a time. Resolved
# once per process and reused for every scraper instance after that.
_driver_path_lock = threading.Lock()
_cached_driver_path: str | None = None


def _detect_chromium_version(binary_path: str) -> str | None:
    """Reads the installed Chromium binary's own file version via Windows'
    PE version resource, using PowerShell (no extra Python dependency).
    Needed because this tool runs a portable Chromium at a custom path, not
    a system-installed Chrome -- ChromeDriverManager() with no arguments has
    no way to detect that binary's version, and silently falls back to
    fetching the single latest chromedriver instead. That drifts out of
    sync the moment Chromium auto-updates itself without a matching
    chromedriver also being fetched, breaking every browser launch until
    someone notices and manually intervenes -- confirmed as a real failure
    mode, not theoretical."""
    # First choice: Chromium keeps its files in a sibling folder named after
    # its exact version (Application\152.0.7977.83\). Reading that needs no
    # subprocess -- PowerShell can be blocked or slow on company laptops,
    # and a failed lookup here meant the newest chromedriver was fetched,
    # which does not start an older Chromium, so every attempt failed.
    try:
        import re as _re

        app_dir = Path(binary_path).parent
        versions = [d.name for d in app_dir.iterdir()
                    if d.is_dir() and _re.fullmatch(r"\d+\.\d+\.\d+\.\d+", d.name)]
        if versions:
            return max(versions, key=lambda v: tuple(int(x) for x in v.split(".")))
    except Exception:
        pass
    try:
        import subprocess

        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"(Get-Item '{binary_path}').VersionInfo.ProductVersion",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        version = result.stdout.strip()
        return version or None
    except Exception:
        return None


def _resolve_driver_path(binary_path: str | None = None) -> str:
    global _cached_driver_path
    if _cached_driver_path is not None:
        return _cached_driver_path
    with _driver_path_lock:
        if _cached_driver_path is None:
            version = _detect_chromium_version(binary_path) if binary_path else None
            _cached_driver_path = ChromeDriverManager(driver_version=version).install()
    return _cached_driver_path


def _mark_profile_exited_cleanly(profile_dir: str) -> None:
    """Chrome decides whether to show the blocking "Restore pages?" popup
    based on exit_type/exit_code in <profile_dir>/Default/Preferences. If a
    previous run of this exact profile was killed abruptly, that file says
    the browser crashed, and every subsequent launch shows the popup until
    a real clean shutdown happens -- which never occurs for throwaway
    per-attempt profiles that get deleted right after use. Patching these
    two fields before launch is more reliable than any command-line flag
    for suppressing this specific popup. Best-effort: a fresh profile has
    no Preferences file yet, and any read/parse error here should never
    block a browser launch over a cosmetic startup dialog."""
    prefs_path = Path(profile_dir) / "Default" / "Preferences"
    if not prefs_path.is_file():
        return
    try:
        data = json.loads(prefs_path.read_text(encoding="utf-8"))
        profile = data.setdefault("profile", {})
        profile["exit_type"] = "Normal"
        profile["exited_cleanly"] = True
        prefs_path.write_text(json.dumps(data), encoding="utf-8")
    except (OSError, ValueError):
        pass


class GoogleAIModeScraper:
    """Direct Google AI Mode scraper using the AI Mode URL"""

    # Google AI Mode URL (goes directly to AI Mode interface)
    AI_MODE_URL = (
        "https://google.com/search?q=&sourceid=chrome&ie=UTF-8&udm=50&aep=48&cud=0&qsubts=1764494340788"
    )

    # Chromium binary (installed via winget: Hibbiki.Chromium) used instead of
    # regular Chrome, per explicit requirement.
    CHROMIUM_BINARY = str(Path.home() / "AppData" / "Local" / "Chromium" / "Application" / "chrome.exe")

    def __init__(self, headless=True, verbose=True, profile_dir=None, binary_location=None):
        self.headless = headless
        self.verbose = verbose
        # Persistent Chrome profile directory -- without this, Selenium
        # launches a fresh throwaway profile every run, so any extension you
        # install (e.g. a CAPTCHA solver) or login session would vanish the
        # next time. Pointing at a real folder on disk makes installed
        # extensions and logins persist across runs, same as your normal
        # browser profile.
        self.profile_dir = profile_dir or str(Path(__file__).resolve().parent / "chrome_profile")
        self.binary_location = binary_location or self.CHROMIUM_BINARY
        self.driver = None
        self.setup_driver()

    def log(self, message, level="INFO"):
        if self.verbose:
            timestamp = datetime.now().strftime("%H:%M:%S")
            print(f"[{timestamp}] {level}: {message}")

    def setup_driver(self):
        """Setup Chromium driver with ENHANCED stealth options for headless"""
        chrome_options = Options()

        if self.binary_location:
            chrome_options.binary_location = self.binary_location

        if self.headless:
            # NEW: Use newer headless mode which is harder to detect
            chrome_options.add_argument("--headless=new")
            # CRITICAL: These make headless look more like a real browser
            chrome_options.add_argument("--disable-gpu")
            chrome_options.add_argument("--disable-software-rasterizer")
            chrome_options.add_argument("--disable-dev-shm-usage")

        # Persistent profile -- lets manually-installed extensions (e.g. a
        # CAPTCHA solver) and any logged-in Google session survive between runs.
        chrome_options.add_argument(f"--user-data-dir={self.profile_dir}")

        # If a previous run was killed abruptly (crashed, force-stopped) the
        # profile's own Preferences file records exit_type != "Normal", which
        # makes Chrome show a blocking "Restore pages?" popup on next launch
        # -- confirmed as a real failure mode: that popup covers the page and
        # an AI Mode query submitted while it's up can return "Something went
        # wrong and an AI response wasn't generated." Patch the flag directly
        # before every launch so this can never trigger, regardless of how
        # the previous session for this exact profile ended.
        _mark_profile_exited_cleanly(self.profile_dir)
        chrome_options.add_argument("--no-first-run")
        chrome_options.add_argument("--no-default-browser-check")
        chrome_options.add_argument("--hide-crash-restore-bubble")

        # CAPTCHA solving is handled by pipeline.recaptcha_solver directly
        # driving this Selenium session -- no browser extension is loaded,
        # so no IT extension policy on any deployment machine can block it.
        # (Previously loaded captcha-raptor via --load-extension; ported to
        # plain pipeline code after that load was found to be blocked by an
        # enterprise Chrome/Chromium extension policy on a user's laptop.)

        # Enhanced stealth options
        chrome_options.add_argument("--disable-blink-features=AutomationControlled")
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--window-size=1920,1080")
        chrome_options.add_argument("--start-maximized")

        # Resource-saving flags for low-spec machines (this tool is
        # distributed to laptops with as little as 8GB RAM and older CPUs,
        # running several of these windows at once) -- none of these affect
        # page functionality, and the CAPTCHA solver still needs images to
        # load to analyze challenge grids, so image loading itself is
        # deliberately left untouched.
        chrome_options.add_argument("--disable-background-timer-throttling")
        chrome_options.add_argument("--disable-backgrounding-occluded-windows")
        chrome_options.add_argument("--disable-renderer-backgrounding")
        chrome_options.add_argument("--js-flags=--max-old-space-size=512")
        chrome_options.add_argument("--disable-background-networking")
        chrome_options.add_argument("--metrics-recording-only")
        chrome_options.add_argument("--disable-sync")
        chrome_options.add_argument("--mute-audio")
        
        # Better user agent
        chrome_options.add_argument(
            "user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        )

        # Language settings (important!)
        chrome_options.add_argument("--lang=en-US")
        chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
        chrome_options.add_experimental_option("useAutomationExtension", False)
        
        chrome_options.add_experimental_option(
            "prefs",
            {
                "profile.default_content_setting_values.notifications": 2,
                "intl.accept_languages": "en-US,en",
                "profile.managed_default_content_settings.images": 1,
            },
        )

        try:
            service = Service(_resolve_driver_path(self.binary_location))
            # Add service args for better headless performance
            service.log_path = "NUL" if self.headless else None
            
            self.driver = webdriver.Chrome(service=service, options=chrome_options)

            # ENHANCED stealth JavaScript - more properties to hide automation
            self.driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {
                    "source": """
                        Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                        Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
                        Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
                        
                        // Fix chrome detection
                        window.chrome = {
                            runtime: {},
                        };
                        
                        // Permissions fix
                        const originalQuery = window.navigator.permissions.query;
                        window.navigator.permissions.query = (parameters) => (
                            parameters.name === 'notifications' ?
                            Promise.resolve({ state: Notification.permission }) :
                            originalQuery(parameters)
                        );
                    """
                },
            )

            self.log("✓ Browser driver initialized successfully")
        except Exception as e:
            self.log(f"✗ Failed to setup driver: {e}", "ERROR")
            raise

    def human_delay(self, min_sec=1, max_sec=3):
        """Random human-like delay"""
        delay = random.uniform(min_sec, max_sec)
        time.sleep(delay)

    # Above this length, typing character-by-character (even at the fast
    # end of the human-like delay range) takes minutes -- confirmed
    # directly: a real ~3000-char verification query took 150-450s just to
    # type before AI Mode even started generating, with no visible
    # progress, which is what "this takes too much time" was reporting.
    # Long queries are already the case where the URL-query fast path just
    # got disabled (see MAX_URL_QUERY_LENGTH) for reliability, so typing
    # needs its own fast path here rather than making the browser wait
    # through a multi-minute keystroke simulation.
    FAST_TYPE_THRESHOLD = 200

    def human_type(self, element, text):
        """Type text with human-like variation for short queries. For long
        queries (see FAST_TYPE_THRESHOLD), set the value directly via JS
        and dispatch an input event instead -- instant, and the framework
        (React/whatever backs the search box) still sees the change since
        the event fires, but there's no realistic way to "look human" while
        typing thousands of characters anyway, so the tradeoff is clearly
        worth it."""
        if len(text) > self.FAST_TYPE_THRESHOLD:
            self.driver.execute_script(
                """
                const el = arguments[0];
                const text = arguments[1];
                el.value = text;
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                """,
                element,
                text,
            )
            return
        for char in text:
            element.send_keys(char)
            time.sleep(random.uniform(0.05, 0.15))

    # Google's search URL silently fails to reach AI Mode once the q=
    # parameter gets too long -- confirmed directly: a real verification
    # query listing 40 companies (~2700+ chars before URL-encoding, ~3500+
    # after) loaded a real page with "It looks like there's no response
    # available for this search," not a JS error or timeout. Below this
    # length the URL approach is reliable; above it, force the
    # type-and-submit flow instead, since that has no such limit.
    MAX_URL_QUERY_LENGTH = 1500

    def ask_ai_mode(self, question, use_url_query=True):
        """Ask question directly in Google AI Mode.

        use_url_query=True (default, faster/more reliable): puts the question
        directly in the URL's q= parameter and navigates there in one shot,
        so the answer starts rendering on page load. This skips finding the
        input box, clicking, clearing, and typing character-by-character --
        the most fragile and slowest part of this flow, and the exact
        sequence that has hung waiting on WebDriverWait in testing.
        Falls back to the type-and-submit flow if the URL approach doesn't
        yield a response, and is forced off entirely for long questions
        (see MAX_URL_QUERY_LENGTH) since Google's own search URL silently
        fails past a certain length instead of erroring clearly.
        """
        if use_url_query and len(question) > self.MAX_URL_QUERY_LENGTH:
            self.log(
                f"Question is {len(question)} chars (over {self.MAX_URL_QUERY_LENGTH}) -- "
                f"using type-and-submit instead of the URL query, which silently fails on long queries",
                "WARNING",
            )
            use_url_query = False

        try:
            self.log(f"🤖 Asking AI Mode: '{question}'")

            if use_url_query:
                import urllib.parse
                url = (
                    "https://www.google.com/search?q="
                    + urllib.parse.quote(question)
                    + "&sourceid=chrome&ie=UTF-8&udm=50"
                )
                self.driver.get(url)
                # Short settle only. The generation wait that follows polls the
                # page anyway, so a long fixed pause here just added dead time
                # to every attempt without making anything more reliable.
                self.human_delay(1.5, 2.5)
                self._handle_cookies()
                self._wait_for_generation_complete()

                # Checked before the others: a CAPTCHA page has none of the
                # normal answer content, so every downstream check would
                # otherwise report a misleading "empty answer".
                if self._hit_captcha():
                    if not self._wait_out_captcha():
                        return {
                            "question": question,
                            "answer": None,
                            "tables": [],
                            "raw_html": None,
                            "success": False,
                            "error": "captcha",
                            "captcha": True,
                            "format": None,
                        }
                    # Passing the check redirects back to the original
                    # search, whose AI answer then has to generate from
                    # scratch -- wait for it like a normal first load.
                    self._handle_cookies()
                    self._wait_for_generation_complete()

                if self._hit_rate_limit():
                    self.log("Google AI Mode rate limit hit -- returning immediately instead of parsing an empty answer", "WARNING")
                    return {
                        "question": question,
                        "answer": None,
                        "tables": [],
                        "raw_html": None,
                        "success": False,
                        "error": "rate_limited",
                        "rate_limited": True,
                        "format": None,
                    }

                if self._generation_failed():
                    self.log(
                        "Google AI Mode reported it could not generate the content -- "
                        "returning so the caller can retry with a clean profile",
                        "WARNING",
                    )
                    return {
                        "question": question,
                        "answer": None,
                        "tables": [],
                        "raw_html": None,
                        "success": False,
                        "error": "generation_failed",
                        "generation_failed": True,
                        "format": None,
                    }

                ai_response_html = self._extract_ai_response()
                if ai_response_html:
                    full_text, answer_only, tables_md = self._clean_html_and_extract_answer(
                        ai_response_html, question
                    )
                    answer_final = answer_only or full_text
                    return {
                        "question": question,
                        "answer": answer_final,
                        "tables": tables_md,
                        "raw_html": ai_response_html,
                        "success": True,
                        "timestamp": datetime.now().isoformat(),
                        "format": "text",
                    }
                self.log("URL-query approach found no response, falling back to type-and-submit flow", "WARNING")

            # Navigate directly to AI Mode page
            self.driver.get(self.AI_MODE_URL)
            # Short settle -- the input-box lookup below already uses an
            # explicit WebDriverWait, so a long fixed pause here was pure
            # dead time on every attempt that takes this path (which is every
            # attempt with a detailed brief, since those exceed the URL limit).
            self.human_delay(1.5, 2.5)

            # Handle cookie consent
            self._handle_cookies()
            self.human_delay(0.5, 1)

            # This path needs its own CAPTCHA check: the extension used to
            # solve one on any page by itself, but the pipeline solver only
            # runs where it is called. Unchecked, the CAPTCHA page's hidden
            # response <textarea> was picked up as the input box and every
            # such attempt failed with "element not interactable".
            if not self._clear_captcha_if_present():
                return self._captcha_failed_result(question)

            # Google can swap the page for a CAPTCHA a moment after it loads
            # -- while the question is being typed -- which left the held
            # input box stale ("stale element reference") and the attempt
            # lost. If the box goes away mid-typing, clear whatever replaced
            # it and start the typing over on the fresh page.
            submitted = False
            for _ in range(3):
                search_input = self._find_input_box()
                if search_input is None:
                    if self._hit_captcha():
                        if not self._clear_captcha_if_present():
                            return self._captcha_failed_result(question)
                        continue
                    with open("ai_mode_page.html", "w", encoding="utf-8") as f:
                        f.write(self.driver.page_source)
                    return {
                        "question": question,
                        "answer": None,
                        "tables": [],
                        "raw_html": None,
                        "success": False,
                        "error": "Could not find AI Mode input box. Page saved to ai_mode_page.html",
                        "format": None,
                    }
                try:
                    self.driver.execute_script("arguments[0].scrollIntoView(true);", search_input)
                    self.human_delay(0.5, 1)
                    search_input.click()
                    self.human_delay(0.3, 0.5)
                    search_input.clear()
                    self.human_delay(0.3, 0.5)
                    self.human_type(search_input, question)
                    self.human_delay(0.5, 1)
                    self.log("Submitting question...")
                    search_input.send_keys(Keys.RETURN)
                    submitted = True
                    break
                except (StaleElementReferenceException, ElementNotInteractableException) as e:
                    self.log(f"Input box changed while typing ({e.__class__.__name__}) -- rechecking the page", "WARNING")
                    if not self._clear_captcha_if_present():
                        return self._captcha_failed_result(question)
                    self.human_delay(1, 2)
            if not submitted:
                return {
                    "question": question,
                    "answer": None,
                    "tables": [],
                    "raw_html": None,
                    "success": False,
                    "error": "Input box kept changing while typing the question",
                    "format": None,
                }

            # Wait for the streamed answer to actually finish generating
            # rather than a fixed guess -- long/complex briefs can take
            # 20-40s+ to fully stream, and a fixed short delay captures a
            # half-finished (or still-echoing-the-prompt) page.
            self.log("Waiting for AI response...")
            self._wait_for_generation_complete()

            # Google can also challenge right after the question is submitted.
            # Passing it redirects to the results for that question, which
            # then have to generate.
            if self._hit_captcha():
                if not self._clear_captcha_if_present():
                    return self._captcha_failed_result(question)
                self._wait_for_generation_complete()

            # Extract the AI response (HTML)
            ai_response_html = self._extract_ai_response()

            if ai_response_html:
                full_text, answer_only, tables_md = self._clean_html_and_extract_answer(
                    ai_response_html, question
                )

                # Base answer: answer-only paragraph or full text fallback
                answer_final = answer_only or full_text

                return {
                    "question": question,
                    "answer": answer_final,
                    "tables": tables_md,  # list of markdown tables
                    "raw_html": ai_response_html,
                    "success": True,
                    "timestamp": datetime.now().isoformat(),
                    "format": "text",
                }
            else:
                # Save page and screenshot for debugging
                if self.headless:
                    self.driver.save_screenshot("ai_mode_no_response.png")
                with open("ai_mode_page.html", "w", encoding="utf-8") as f:
                    f.write(self.driver.page_source)
                return {
                    "question": question,
                    "answer": None,
                    "tables": [],
                    "raw_html": None,
                    "success": False,
                    "error": "No AI response found. Page saved to ai_mode_page.html",
                    "format": None,
                }

        except Exception as e:
            self.log(f"✗ Error asking AI Mode: {e}", "ERROR")
            # The scraper's own log is off in pipeline runs (verbose=False),
            # so without this a failure only showed Selenium's message with
            # no hint of which step raised it.
            import logging
            logging.getLogger(__name__).warning("ask_ai_mode failed", exc_info=True)
            # Take screenshot on error
            try:
                if self.headless:
                    self.driver.save_screenshot("ai_mode_error.png")
            except:
                pass
            return {
                "question": question,
                "answer": None,
                "tables": [],
                "raw_html": None,
                "success": False,
                "error": str(e),
                "format": None,
            }

    def _handle_cookies(self):
        """Handle cookie consent popup.

        One combined lookup with a short wait: trying the four buttons one
        after another at 5s each cost ~20s of dead time on every query when
        (as usual) there was no banner at all -- and on a CAPTCHA page that
        delay came before the checkbox could be clicked."""
        if self._hit_captcha():
            return
        any_consent_button = (
            "//button[contains(., 'Accept all')]"
            " | //button[contains(., 'I agree')]"
            " | //button[@id='L2AGLb']"
            " | //button[contains(text(), 'Reject all')]"
        )
        try:
            button = WebDriverWait(self.driver, 2).until(
                EC.element_to_be_clickable((By.XPATH, any_consent_button))
            )
            button.click()
            self.log("✓ Cookie consent handled")
            self.human_delay(1, 2)
        except Exception:
            pass

    # Google's own rate-limit message when too many AI Mode requests come
    # from the same account/IP/session pattern in a short window -- distinct
    # from a normal empty/short answer. Confirmed to exist by direct manual
    # testing. Detecting this explicitly matters because it needs different
    # handling than a normal "0 mentions" attempt: retrying immediately
    # with a fresh throwaway profile (the usual per-attempt behavior) won't
    # help, since this is Google-side rate limiting, not a stale local
    # cookie/profile issue -- the caller needs to back off for a while
    # instead of burning through the remaining attempt budget instantly.
    # How many consecutive stable polls to require before accepting an answer
    # whose "Thinking" indicator never cleared. At the default 3s poll this is
    # ~45s of the text not changing, matching the observed behaviour where the
    # answer is finished but the spinner stays up.
    STUCK_SPINNER_CHECKS = 15

    RATE_LIMIT_MARKERS = (
        "reached the request limit for ai responses",
        "try again in a little while",
    )

    # Google's own generation-failure message. Unlike a rate limit this is
    # transient and not tied to the account or IP, so the right response is to
    # retry promptly with a clean profile rather than back off. Previously it
    # was not detected at all: the attempt returned an empty answer, counted as
    # "0 companies found", and the slot was wasted.
    GENERATION_FAILED_MARKERS = (
        "something went wrong and the content wasn't generated",
        "something went wrong and an ai response wasn't generated",
        "something went wrong and the content wasn",
    )

    def _generation_failed(self) -> bool:
        """Detect Google's generation-failure page.

        Matching on exact wording proved unreliable -- a real run showed the
        message on screen while this check never fired, because the rendered
        text differs from the phrasing seen in the UI (line breaks, wording
        variants such as "the content"/"an AI response", and surrounding chrome
        all change the string). So the phrase list is matched loosely, on the
        stable part of the sentence only, and the failing page is dumped so
        the real text is available instead of guessed at."""
        try:
            body_text = self.driver.find_element(By.TAG_NAME, "body").text
        except Exception:
            return False

        lowered = " ".join(body_text.lower().split())
        failed = "something went wrong" in lowered and (
            "generated" in lowered or "try again" in lowered
        )
        if failed:
            self._dump_page("generation_failed", body_text)
        return failed

    def _dump_page(self, reason: str, body_text: str) -> None:
        """Save a failing page so the actual rendered text can be inspected.
        Detection that is guessed from a screenshot keeps missing; detection
        built from a real dump does not."""
        try:
            out_dir = Path(__file__).resolve().parent / "logs" / "failure_dumps"
            out_dir.mkdir(parents=True, exist_ok=True)
            path = out_dir / f"{int(time.time())}_{reason}.txt"
            path.write_text(body_text, encoding="utf-8")
            self.log(f"Saved failing page to {path}", "WARNING")
        except Exception:
            pass

    # Google's bot-check wall. A fresh profile with no history is more likely
    # to be challenged than a warmed-up one, so recycling profiles to dodge
    # rate limits makes these more common, not less. pipeline.recaptcha_solver
    # drives the actual solve attempt, so detection waits for that attempt to
    # finish before declaring failure rather than bailing immediately.
    CAPTCHA_MARKERS = (
        "our systems have detected unusual traffic",
        "unusual traffic from your computer network",
        "i'm not a robot",
        "recaptcha",
        "before you continue to google",
        "verify it's you",
        "verify you're not a robot",
    )
    CAPTCHA_SOLVE_WAIT_SECONDS = 120

    def _hit_captcha(self) -> bool:
        try:
            body_text = self.driver.find_element(By.TAG_NAME, "body").text.lower()
        except Exception:
            return False
        return any(marker in body_text for marker in self.CAPTCHA_MARKERS)

    _INPUT_SELECTORS = (
        "//textarea[contains(@placeholder, 'Ask anything')]",
        "//textarea[@name='q']",
        "//textarea[contains(@aria-label, 'Search')]",
        "//input[@name='q']",
        "//div[@role='combobox']//textarea",
        "//textarea",  # Broader fallback
    )

    def _find_input_box(self):
        """The AI Mode "Ask anything" box, or None. An element only counts
        once it is clickable -- a found-but-hidden match (e.g. reCAPTCHA's
        own response textarea on a CAPTCHA page) is not the input box."""
        self.log("Looking for AI Mode input box...")
        for selector in self._INPUT_SELECTORS:
            try:
                WebDriverWait(self.driver, 15).until(EC.presence_of_element_located((By.XPATH, selector)))
                element = WebDriverWait(self.driver, 5).until(EC.element_to_be_clickable((By.XPATH, selector)))
                self.log(f"✓ Found input box with selector: {selector[:50]}...")
                return element
            except TimeoutException:
                continue
        return None

    def _clear_captcha_if_present(self) -> bool:
        """True if the page is clear to use: no CAPTCHA, or one that was
        solved and moved on. False if it is still blocked."""
        if not self._hit_captcha():
            return True
        if not self._wait_out_captcha():
            return False
        self._handle_cookies()
        return True

    @staticmethod
    def _captcha_failed_result(question) -> dict:
        return {
            "question": question,
            "answer": None,
            "tables": [],
            "raw_html": None,
            "success": False,
            "error": "captcha",
            "captcha": True,
            "format": None,
        }

    def _wait_out_captcha(self) -> bool:
        """Runs the ported reCAPTCHA solver against the current challenge.
        Returns True if the page cleared, False if it is still blocked. The
        caller then decides whether to retry -- a challenge that does not
        clear is not something a further reset will fix on its own."""
        from pipeline.recaptcha_solver import RecaptchaBlockedError, RecaptchaSolver

        self.log("CAPTCHA/bot check detected -- running the ported reCAPTCHA solver", "WARNING")
        solver = RecaptchaSolver(self.driver, overall_timeout=self.CAPTCHA_SOLVE_WAIT_SECONDS)
        try:
            if not solver.has_recaptcha():
                # Google's own text-based bot wall (no reCAPTCHA widget at
                # all, e.g. "unusual traffic" interstitial) -- nothing to
                # solve, just report still-blocked so the caller can retry
                # with a fresh profile.
                self.log("CAPTCHA marker text present but no reCAPTCHA widget found", "WARNING")
                return not self._hit_captcha()
            solved = solver.solve()
        except RecaptchaBlockedError:
            self.log("reCAPTCHA showed its own automated-traffic block page", "WARNING")
            return False
        if not solved:
            self.log("CAPTCHA still present after solve attempt", "WARNING")
            return False

        # google.com/sorry submits itself once the checkbox passes and
        # redirects to the original search. Give that time; if it hasn't
        # moved after a few seconds, submit the page's form ourselves.
        wait_until = time.time() + 20
        submitted = False
        while time.time() < wait_until:
            if "/sorry/" not in (self.driver.current_url or "") and not self._hit_captcha():
                self.log("CAPTCHA solved")
                return True
            if not submitted and time.time() > wait_until - 15:
                try:
                    self.driver.switch_to.default_content()
                    self.driver.execute_script(
                        "var f = document.getElementById('captcha-form') || document.querySelector('form');"
                        "if (f) f.submit();"
                    )
                except Exception:
                    pass
                submitted = True
            time.sleep(1)
        self.log("CAPTCHA passed but the page did not move on", "WARNING")
        return False

    # The prompt itself contains a JSON schema example with realistic-looking
    # braces and a "name" key (e.g. the ACME placeholder), and because the
    # question is echoed onto the page before AI Mode has generated anything,
    # a naive "is there a complete {...} block with a name field" check was
    # satisfied by our OWN instructions -- causing the wait to exit instantly
    # on a page that still showed "Transcribing..." with no real answer yet.
    # Confirmed directly from a captured page dump. The schema markers are
    # therefore excluded before checking for a genuine answer.
    _PROMPT_JSON_MARKERS = ("ACME EXAMPLE CO", "exact name as given", "Full Company Name")

    @classmethod
    def _answer_looks_complete(cls, body_text: str) -> bool:
        """True when the page already holds a finished JSON answer -- at least
        one complete {...} object with a "name" field, and a closing bracket
        after it, that is NOT just our own echoed prompt/schema text. Used to
        stop waiting on a spinner that never clears."""
        if '"name"' not in body_text:
            return False
        # Look for real answer content after the last occurrence of any of our
        # own prompt markers, so an answer is only accepted once AI Mode's own
        # generated text -- not the echoed question -- contains it.
        search_from = 0
        for marker in cls._PROMPT_JSON_MARKERS:
            idx = body_text.rfind(marker)
            if idx != -1:
                search_from = max(search_from, idx + len(marker))
        remainder = body_text[search_from:]
        if '"name"' not in remainder:
            return False
        last_obj_end = remainder.rfind("}")
        return last_obj_end != -1 and "]" in remainder[last_obj_end:]

    def _hit_rate_limit(self) -> bool:
        try:
            body_text = self.driver.find_element(By.TAG_NAME, "body").text.lower()
        except Exception:
            return False
        return any(marker in body_text for marker in self.RATE_LIMIT_MARKERS)

    def _wait_for_generation_complete(self, max_wait=150, poll_interval=3, stable_checks=6):
        """Poll the main content area's text length until it stops growing.

        AI Mode streams its answer in; for long/complex prompts (a detailed
        multi-paragraph brief) generation can take 20-40s+, far longer than
        a fixed delay. Snapshotting too early captures a half-streamed or
        even pre-streamed (just the echoed prompt, "Transcribing...") page,
        which then parses as zero company mentions even though the browser
        request "succeeded". This waits until the text length is unchanged
        across `stable_checks` consecutive polls (or max_wait elapses),
        which works regardless of the exact DOM structure Google uses.
        """
        self.log("Waiting for AI Mode response to finish generating...")
        # A CAPTCHA page never "finishes generating", so without this the
        # solver only started after the full stability wait (~20s) had run
        # out on a page with no answer on it.
        if self._hit_captcha():
            return
        last_len = -1
        stable_count = 0
        stuck_stable_count = 0
        elapsed = 0.0
        while elapsed < max_wait:
            time.sleep(poll_interval)
            elapsed += poll_interval
            try:
                body = self.driver.find_element(By.TAG_NAME, "body")
                body_text = body.text
                text_len = len(body_text)
            except Exception:
                continue

            if self._hit_rate_limit():
                self.log("Google AI Mode rate limit hit -- stopping generation wait immediately", "WARNING")
                return

            if self._hit_captcha():
                self.log(f"CAPTCHA page detected after {elapsed:.0f}s -- stopping generation wait to solve it")
                return

            # Bail out the moment Google says it failed, instead of waiting out
            # the full max_wait. The failure message appears within seconds, so
            # continuing to poll for it was costing up to 150s per failed
            # attempt -- the single largest source of wasted time in a run.
            lowered_body = " ".join(body_text.lower().split())
            if "something went wrong" in lowered_body and (
                "generated" in lowered_body or "try again" in lowered_body
            ):
                self.log(
                    f"Google AI Mode reported a generation failure after {elapsed:.0f}s -- "
                    f"stopping the wait so this attempt can be retried",
                    "WARNING",
                )
                return

            # We ask for a JSON array, which has an unambiguous end marker. If
            # the array is closed and the text has stopped growing, the answer
            # is finished -- there is nothing to gain from further stability
            # polling. This is the main time saver: previously every single
            # successful attempt paid 18s of confirmation waiting even though
            # the answer was already complete on screen.
            if text_len == last_len and text_len > 0 and self._answer_looks_complete(body_text):
                self.log(f"Complete JSON answer detected after {elapsed:.0f}s -- not waiting further")
                return

            # "Transcribing..." (mic idle label, always present once the
            # input box has rendered) is NOT itself a signal -- but
            # "Thinking a little longer" is AI Mode's own still-generating
            # indicator, and its presence means the answer captured so far
            # is incomplete even if the visible text length is momentarily
            # stable (streaming can pause between chunks, e.g. during that
            # "thinking" phase before the real answer starts appearing).
            still_generating = "Thinking a little longer" in body_text or "Thinking..." in body_text

            # The "Thinking a little longer" indicator sometimes stays on the
            # page after the answer is fully rendered -- confirmed from a
            # screenshot showing a complete JSON array sitting below a spinner
            # that never cleared. Treating that as "still generating" meant
            # waiting out the full max_wait on every such attempt, adding
            # minutes per run for an answer already on screen. Once the text
            # has stopped growing and a complete JSON array is present, the
            # answer is usable regardless of the spinner.
            if still_generating and text_len == last_len and text_len > 0:
                stuck_stable_count += 1
                if stuck_stable_count >= self.STUCK_SPINNER_CHECKS and self._answer_looks_complete(body_text):
                    self.log(
                        f"Answer is complete ({text_len} chars) but the 'Thinking' indicator is "
                        f"still showing after {elapsed:.0f}s -- accepting the rendered answer",
                        "WARNING",
                    )
                    return
            else:
                stuck_stable_count = 0

            if text_len == last_len and text_len > 0 and not still_generating:
                stable_count += 1
                if stable_count >= stable_checks:
                    self.log(
                        f"Response appears complete (stable at {text_len} chars after {elapsed:.0f}s)"
                    )
                    return
            else:
                stable_count = 0
            last_len = text_len

        self.log(
            f"Generation wait timed out after {max_wait}s (last length: {last_len} chars) -- proceeding anyway",
            "WARNING",
        )

    def _extract_ai_response(self):
        """Extract AI response from the page as HTML (preserve structure)"""
        self.log("Extracting AI response...")

        # Multiple selectors to try for AI responses
        response_selectors = [
            # AI Mode specific (guesses)
            "//div[contains(@class, 'ai-mode-response')]",
            "//div[@data-attrid='AIResponse']",
            "//div[contains(@class, 'generated-content')]",

            # SGE/AI Overview selectors (guesses)
            "//div[@data-attrid='SGEAnswer']",
            "//div[contains(@class, 'VjFXz')]",
            "//div[contains(@class, 'ai-overview')]",
            "//div[contains(@class, 'SPZz6b')]",

            # General content areas
            "//div[@id='rso']//div[contains(@class, 'g')]",
            "//div[contains(@class, 'kp-blk')]",

            # Fallback - main content area
            "//div[@id='search']",
            "//div[@id='main']",
        ]

        for selector in response_selectors:
            try:
                elements = self.driver.find_elements(By.XPATH, selector)
                for element in elements:
                    html = element.get_attribute("innerHTML") or ""
                    html = html.strip()
                    if html and len(html) > 50:  # Reasonable response length
                        self.log(
                            f"✓ AI response HTML found ({len(html)} chars) with selector: {selector}"
                        )
                        return html
            except Exception:
                continue

        # Try getting all visible HTML as last resort
        try:
            body = self.driver.find_element(By.TAG_NAME, "body")
            html = body.get_attribute("innerHTML") or ""
            html = html.strip()
            if html and len(html) > 100:
                self.log(
                    f"⚠️  Using body HTML as fallback ({len(html)} chars)"
                )
                return html
        except Exception:
            pass

        self.log("✗ No AI response found", "WARNING")
        return None

    def _clean_html_and_extract_answer(self, html: str, question: str):
        """
        Convert HTML -> cleaned text, then heuristically extract only
        the AI answer block based on the question and known footer markers.
        Also extracts any tables in the HTML and converts them to Markdown.
        Returns (full_clean_text, answer_only_text or '', [tables_markdown]).
        """
        if not html:
            return "", "", []

        soup = BeautifulSoup(html, "html.parser")

        # Remove noise: scripts, styles, SVGs, noscript, etc.
        for tag in soup(["script", "style", "noscript", "svg"]):
            tag.decompose()

        # Extract tables as Markdown before flattening everything
        tables_md = self._extract_tables_markdown(soup)

        text = soup.get_text(separator="\n")
        # Strip and drop empty lines
        lines = [line.strip() for line in text.splitlines()]
        lines = [line for line in lines if line]

        full_clean = "\n".join(lines)
        full_clean = re.sub(r"\n{3,}", "\n\n", full_clean).strip()

        # Now slice out only the part that looks like the AI answer.
        answer_only = self._extract_answer_from_lines(lines, question)

        return full_clean, answer_only, tables_md

    def _extract_answer_from_lines(self, lines, question: str) -> str:
        """
        Heuristically find the answer block:

        - Find line containing the question text.
        - Start after that, skipping trivial UI lines.
        - Stop at footer markers like 'AI can make mistakes', 'Your feedback helps Google improve', etc.
        - Finally, collapse everything into ONE clean paragraph.
        """
        if not lines:
            return ""

        q = question.strip().lower()
        start_idx = 0

        # Find the first line containing the question
        for i, line in enumerate(lines):
            if q and q in line.lower():
                start_idx = i
                break

        # Move forward a bit to skip UI noise like 'Thinking', 'Searching', etc.
        i = start_idx + 1
        skip_exact = {
            "thinking",
            "searching",  # Added this - it was cutting off your answer!
            "draft",
            "meet ai mode",
            "filters and topics",
            "ai mode",
            "all",
            "images",
            "videos",
            "news",
            "more",
            "shopping",
            "maps",
            "books",
            "flights",
            "finance",
            "start new search",
            "help me pack for my trip to kerala next week",
            "compare leather sofas vs fabric sofas",
            "how to identify if the pashmina shawl i am buying is genuine?",
        }

        # Skip known UI elements
        while i < len(lines) and lines[i].strip().lower() in skip_exact:
            i += 1

        # More comprehensive footer markers
        footer_markers = [
            "ai can make mistakes",
            "ai overview can make mistakes",
            "ai overviews can make mistakes",
            "your feedback helps google improve",
            "thank you for your feedback",
            "thank you",
            "share more feedback",
            "report a problem",
            "report legal issue",
            "10 sites",
            "search results",
            "dismiss",
            "my ad centre",
            "turn on your visual search history",
            "feedback",
            "learn more about these results",
            "about this result",
            "sources",
            "view all",
            "see more",
        ]

        collected = []
        
        # Collect lines until we hit a footer marker
        for j in range(i, len(lines)):
            low = lines[j].lower()
            
            # Stop if we hit a clear footer marker
            if any(marker in low for marker in footer_markers):
                break
            
            # Skip single-word navigation/UI elements
            if len(lines[j].split()) == 1 and lines[j].lower() in skip_exact:
                continue
                
            collected.append(lines[j])

        # Join lines and collapse to a single paragraph
        answer = "\n".join(collected).strip()
        
        # Collapse everything to single paragraph (remove all newlines, keep single spaces)
        answer_single_paragraph = re.sub(r"\s+", " ", answer).strip()
        
        return answer_single_paragraph

    def _clean_cell_text(self, text: str) -> str:
        """
        Clean up table cell text:
        - collapse whitespace
        - strip trailing source junk like 'TechTarget +7', 'IBM +4', 'Quora +4'
        """
        t = re.sub(r"\s+", " ", text).strip()
        # Remove trailing 'SourceName +N' patterns we saw in examples
        t = re.sub(
            r"\s+(IBM|Quora|TechTarget)\s*\+\d+$", "", t, flags=re.IGNORECASE
        )
        return t

    def _extract_tables_markdown(self, soup: BeautifulSoup):
        """
        Find all <table> elements in the soup and convert them to Markdown-style tables.
        Cleans header/cell text for readability.
        Returns a list of strings, each string is one markdown table.
        """
        tables_md = []
        tables = soup.find_all("table")

        for table in tables:
            rows = table.find_all("tr")
            parsed_rows = []

            for row in rows:
                cells = row.find_all(["th", "td"])
                cell_texts = [
                    self._clean_cell_text(c.get_text(" ", strip=True))
                    for c in cells
                ]
                # Skip fully empty rows
                if any(cell_texts):
                    parsed_rows.append(cell_texts)

            if not parsed_rows:
                continue

            # Determine header row
            header = parsed_rows[0]
            data_rows = parsed_rows[1:] if len(parsed_rows) > 1 else []

            # Normalize header: if first cell starts with "feature", make it just "Feature"
            if header and header[0].lower().startswith("feature"):
                header[0] = "Feature"

            # Build markdown
            max_cols = max(len(r) for r in parsed_rows)
            header = header + [""] * (max_cols - len(header))
            norm_data_rows = [
                r + [""] * (max_cols - len(r)) for r in data_rows
            ]

            md_lines = []
            # Header
            md_lines.append("| " + " | ".join(header) + " |")
            # Separator
            md_lines.append("| " + " | ".join(["---"] * max_cols) + " |")
            # Data rows
            for r in norm_data_rows:
                md_lines.append("| " + " | ".join(r) + " |")

            tables_md.append("\n".join(md_lines))

        return tables_md

    def close(self):
        """Close browser driver"""
        if self.driver:
            self.driver.quit()
            self.log("Browser closed")


def print_banner():
    """Print application banner"""
    banner = """
╔═══════════════════════════════════════════════════════════╗
║   Google AI Mode Direct Scraper (Paragraph + Tables)      ║
║                          FIXED                            ║
║  - Paragraph answers                                      ║
║  - Markdown tables rendered as ASCII with tabulate        ║
║  - Headless mode now works properly!                      ║
╚═══════════════════════════════════════════════════════════╝
    """
    print(banner)


def print_markdown_table_as_ascii(md: str):
    """
    Take a markdown table string and print it as a nice ASCII table using tabulate.
    """
    lines = [l.strip() for l in md.splitlines() if l.strip()]
    if len(lines) < 2:
        return

    # First line: header row, second: separator, rest: data
    header_line = lines[0]
    data_lines = lines[2:]  # skip separator row

    headers = [h.strip() for h in header_line.strip("|").split("|")]
    rows = []
    for line in data_lines:
        cells = [c.strip() for c in line.strip("|").split("|")]
        rows.append(cells)

    print(tabulate(rows, headers=headers, tablefmt="grid"))


def print_result(result):
    """Pretty print AI response"""
    print("\n" + "=" * 60)
    print(f"Question: {result['question']}")
    print(f"Success: {'✓' if result['success'] else '✗'}")
    print(f"Format: {result.get('format')}")
    print("-" * 60)

    if result["success"] and result.get("answer"):
        print("\n🤖 AI Response (paragraph):")
        print("-" * 60)
        print(result["answer"])

        tables = result.get("tables") or []
        if tables:
            for idx, md_table in enumerate(tables, start=1):
                print(f"\n📊 Table {idx}:")
                print_markdown_table_as_ascii(md_table)

    elif not result["success"]:
        print(f"\n❌ Error: {result.get('error', 'Unknown error')}")
        print("\n💡 Tips:")
        print("   - Check ai_mode_page.html to see the actual page")
        print("   - Check ai_mode_debug.png screenshot if available")
        print("   - Try running in non-headless mode to debug")
        print("   - Make sure you're signed into Google")

    print("=" * 60 + "\n")


def save_to_file(results, filename="ai_responses.json"):
    """Save results to JSON file"""
    with open(filename, "w", encoding="utf-8") as f:
        json.dump(results, f, indent=2, ensure_ascii=False)
    print(f"✓ Results saved to {filename}")


def main():
    """Main terminal interface"""
    print_banner()

    # Configuration
    print("Configuration:")
    headless_input = input(
        "Run in headless mode? (y/n) [default: n]: "
    ).strip().lower()
    headless = headless_input == "y"

    print("\nInitializing AI Mode scraper...")
    scraper = None
    all_results = []

    try:
        scraper = GoogleAIModeScraper(headless=headless)

        print("\n✓ Scraper ready!")
        print("\n📝 Commands:")
        print("  - Type your question and press Enter")
        print("  - Type 'batch' to ask multiple questions")
        print("  - Type 'save' to save all responses to file")
        print("  - Type 'quit' to exit")
        print("\n💡 Tip: Ask detailed questions for better AI responses!\n")

        while True:
            question = input("❓ Ask AI: ").strip()

            if not question:
                continue

            if question.lower() == "quit":
                print("\n👋 Exiting...")
                break

            elif question.lower() == "save":
                if all_results:
                    filename = (
                        input("Filename [ai_responses.json]: ").strip()
                        or "ai_responses.json"
                    )
                    save_to_file(all_results, filename)
                else:
                    print("❌ No results to save yet!")
                continue

            elif question.lower() == "batch":
                print("\n📋 Batch Mode - Enter questions (empty line to finish):")
                questions = []
                while True:
                    q = input(f"  Question {len(questions)+1}: ").strip()
                    if not q:
                        break
                    questions.append(q)

                if questions:
                    print(f"\n🚀 Processing {len(questions)} questions...")
                    for i, q in enumerate(questions, 1):
                        print(f"\n[{i}/{len(questions)}] Processing: {q}")
                        result = scraper.ask_ai_mode(q)
                        all_results.append(result)
                        print_result(result)

                        if i < len(questions):
                            delay = random.uniform(10, 20)
                            print(
                                f"⏳ Waiting {delay:.1f}s before next question..."
                            )
                            time.sleep(delay)
                continue

            # Single question
            result = scraper.ask_ai_mode(question)
            all_results.append(result)
            print_result(result)

    except KeyboardInterrupt:
        print("\n\n⚠️  Interrupted by user")
    except Exception as e:
        print(f"\n❌ Fatal error: {e}")
    finally:
        if scraper:
            scraper.close()

        if all_results:
            save_choice = (
                input("\n💾 Save results before exiting? (y/n): ")
                .strip()
                .lower()
            )
            if save_choice == "y":
                save_to_file(all_results)


if __name__ == "__main__":
    main()