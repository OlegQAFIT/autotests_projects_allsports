import logging
import os
import re
import shutil
import subprocess
from pathlib import Path
from urllib.parse import urlparse, urlunparse

import pytest
import requests
from dotenv import load_dotenv
from selenium import webdriver
from selenium.common.exceptions import SessionNotCreatedException, TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.chrome.options import Options as ChromeOption
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.edge.options import Options as EdgeOption
from selenium.webdriver.edge.service import Service as EdgeService
from selenium.webdriver.firefox.options import Options as FirefoxOption
from selenium.webdriver.firefox.service import Service as FirefoxService
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

logging.getLogger('dotenv.main').setLevel(logging.ERROR)

from webdriver_manager.chrome import ChromeDriverManager
from webdriver_manager.firefox import GeckoDriverManager
from webdriver_manager.microsoft import EdgeChromiumDriverManager

from helpers.base import BasePage

load_dotenv()
load_dotenv(Path.home() / ".allsports_test_env")


def pytest_addoption(parser):
    parser.addoption(
        '--headless',
        action='store_true',
        default=False,
        help='run browsers in headless mode',
    )
    parser.addoption(
        '--b',
        default='chrome',
        help='browser: chrome | ff | edge',
    )
    parser.addoption(
        '--base-url',
        default=os.getenv('BASE_URL', 'https://www.allsports.by/ru-by'),
        help='base URL for UI tests, e.g. https://staging.example.com/ru-by',
    )
    parser.addoption(
        '--live-api',
        action='store_true',
        default=False,
        help='enable real API POST checks',
    )
    parser.addoption(
        '--no-live-api',
        action='store_true',
        default=False,
        help='disable real API POST checks even for suites with auto-enabled live API',
    )


def _should_enable_live_api_by_default(config) -> bool:
    raw_args = tuple(getattr(config.invocation_params, "args", ()) or ())
    if not raw_args:
        return False

    auto_live_targets = (
        'test_supplier_panel',
        'helpers/add_visit.py',
        'test_journal_main_flow/test_create_visit_holder_api.py',
        'test_journal_main_flow/test_create_visit.py',
        'test_journal_main_flow/test_create_visit_cy.py',
    )

    for arg in raw_args:
        normalized_arg = str(arg).replace('\\', '/')
        if any(target in normalized_arg for target in auto_live_targets):
            return True
    return False


def _resolve_live_api(config) -> bool:
    if config.getoption('--no-live-api'):
        return False
    if config.getoption('--live-api'):
        return True
    return _should_enable_live_api_by_default(config)


def _rewrite_url(url: str, base_url: str) -> str:
    parsed_target = urlparse(url)
    parsed_base = urlparse(base_url)
    rewrite_allowed_hosts = {"www.allsports.by", "allsports.by"}

    if parsed_target.scheme and parsed_target.netloc:
        # Не переписываем внешние домены (supplier panel, journal и т.д.).
        if parsed_target.netloc not in rewrite_allowed_hosts:
            return url
        return urlunparse(
            (
                parsed_base.scheme,
                parsed_base.netloc,
                parsed_target.path,
                parsed_target.params,
                parsed_target.query,
                parsed_target.fragment,
            )
        )
    if url.startswith('/'):
        return f"{base_url}{url}"
    return url


def _patch_driver_get(web_driver, base_url: str):
    original_get = web_driver.get

    def _wrapped_get(url):
        return original_get(_rewrite_url(url, base_url))

    web_driver.get = _wrapped_get


def _patch_http_requests(base_url: str, live_api: bool):
    original_get = requests.get
    original_post = requests.post

    def _wrapped_get(url, *args, **kwargs):
        return original_get(_rewrite_url(url, base_url), *args, **kwargs)

    def _wrapped_post(url, *args, **kwargs):
        if not live_api:
            pytest.skip('Live API checks are disabled. Use --live-api to enable real POST checks.')
        return original_post(_rewrite_url(url, base_url), *args, **kwargs)

    requests.get = _wrapped_get
    requests.post = _wrapped_post
    return original_get, original_post


def _patch_base_assertions():
    def _strict_assert_element_not_present(self, locator, timeout=3):
        if isinstance(locator, tuple):
            by, value = locator
        else:
            by, value = By.XPATH, locator

        try:
            WebDriverWait(self.driver, timeout).until(
                EC.presence_of_element_located((by, value))
            )
        except TimeoutException:
            return

        raise AssertionError(f'Элемент {locator} присутствует на странице')

    BasePage.assert_element_not_present = _strict_assert_element_not_present


def _parse_version_tuple(version: str):
    parts = []
    for token in version.split('.'):
        try:
            parts.append(int(token))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def _find_cached_chromedriver() -> str | None:
    cache_root = Path.home() / '.wdm' / 'drivers' / 'chromedriver' / 'mac64'
    if not cache_root.exists():
        return None

    candidates: list[tuple[tuple[int, ...], str]] = []
    for version_dir in cache_root.iterdir():
        if not version_dir.is_dir():
            continue

        version_key = _parse_version_tuple(version_dir.name)
        for relative in (
            'chromedriver-mac-arm64/chromedriver',
            'chromedriver-mac-x64/chromedriver',
            'chromedriver/chromedriver',
        ):
            path = version_dir / relative
            if path.exists() and os.access(path, os.X_OK):
                candidates.append((version_key, str(path)))
                break

    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _find_chrome_binary() -> str | None:
    candidates = (
        os.getenv('CHROME_BINARY'),
        '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome',
        '/Applications/Chromium.app/Contents/MacOS/Chromium',
    )
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


def _extract_major_version(version: str | None) -> int | None:
    if not version:
        return None
    match = re.search(r'(\d+)', version)
    if not match:
        return None
    return int(match.group(1))


def _get_chrome_browser_major_version(binary_path: str | None) -> int | None:
    if not binary_path:
        return None
    try:
        output = subprocess.check_output([binary_path, '--version'], text=True).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return _extract_major_version(output)


def _get_chromedriver_major_version(driver_path: str | None) -> int | None:
    if not driver_path:
        return None
    try:
        output = subprocess.check_output([driver_path, '--version'], text=True).strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return _extract_major_version(output)


def _find_matching_cached_chromedriver(browser_major: int | None) -> str | None:
    if browser_major is None:
        return _find_cached_chromedriver()

    cache_root = Path.home() / '.wdm' / 'drivers' / 'chromedriver' / 'mac64'
    if not cache_root.exists():
        return None

    candidates: list[tuple[tuple[int, ...], str]] = []
    for version_dir in cache_root.iterdir():
        if not version_dir.is_dir():
            continue
        if _extract_major_version(version_dir.name) != browser_major:
            continue

        version_key = _parse_version_tuple(version_dir.name)
        for relative in (
            'chromedriver-mac-arm64/chromedriver',
            'chromedriver-mac-x64/chromedriver',
            'chromedriver/chromedriver',
        ):
            path = version_dir / relative
            if path.exists() and os.access(path, os.X_OK):
                candidates.append((version_key, str(path)))
                break

    if not candidates:
        return None

    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def create_chrome(headless: bool = False, *, software_webgl: bool = False):
    chrome_options = ChromeOption()
    if headless:
        chrome_options.add_argument('--headless=new')
        chrome_options.add_argument('window-size=1900x1600')
        if software_webgl:
            # CI runners may have no GPU and Chrome no longer falls back to
            # software WebGL automatically. Limit the opt-in to this caller.
            chrome_options.add_argument('--use-gl=angle')
            chrome_options.add_argument('--use-angle=swiftshader-webgl')
            chrome_options.add_argument('--enable-unsafe-swiftshader')

    chrome_options.add_argument('--disable-notifications')
    chrome_options.add_argument('--disable-dev-shm-usage')
    chrome_options.add_argument('--no-sandbox')
    chrome_options.add_argument('--disable-extensions')
    chrome_options.set_capability(
        'goog:loggingPrefs', {'browser': 'ALL', 'performance': 'ALL'}
    )
    chrome_binary = _find_chrome_binary()
    if chrome_binary:
        chrome_options.binary_location = chrome_binary

    browser_major = _get_chrome_browser_major_version(chrome_binary)

    local_driver = (
        os.getenv('CHROMEDRIVER_PATH')
        or shutil.which('chromedriver')
        or _find_matching_cached_chromedriver(browser_major)
    )

    if local_driver and browser_major:
        driver_major = _get_chromedriver_major_version(local_driver)
        if driver_major != browser_major:
            local_driver = None

    if local_driver:
        try:
            service = ChromeService(local_driver)
            return webdriver.Chrome(service=service, options=chrome_options)
        except SessionNotCreatedException:
            pass

    try:
        return webdriver.Chrome(options=chrome_options)
    except Exception:
        service = ChromeService(ChromeDriverManager().install())
        return webdriver.Chrome(service=service, options=chrome_options)


def create_firefox(headless: bool = False):
    firefox_options = FirefoxOption()
    if headless:
        firefox_options.add_argument('--headless')
        firefox_options.add_argument('--width=1900')
        firefox_options.add_argument('--height=1600')

    service = FirefoxService(GeckoDriverManager().install())
    return webdriver.Firefox(service=service, options=firefox_options)


def create_edge(headless: bool = False):
    edge_option = EdgeOption()
    if headless:
        edge_option.add_argument('--headless')
        edge_option.add_argument('window-size=1900x1600')

    return webdriver.Edge(
        service=EdgeService(EdgeChromiumDriverManager().install()),
        options=edge_option,
    )


@pytest.fixture(autouse=True)
def driver(request):
    browser = request.config.getoption('--b')
    headless = request.config.getoption('--headless')
    base_url = request.config.getoption('--base-url').rstrip('/')
    live_api = _resolve_live_api(request.config)

    if browser == 'chrome':
        web_driver = create_chrome(headless)
    elif browser == 'ff':
        web_driver = create_firefox(headless)
    elif browser == 'edge':
        web_driver = create_edge(headless)
    else:
        raise ValueError(f'Unsupported browser: {browser}')

    web_driver.base_url = base_url
    web_driver.live_api = live_api
    _patch_driver_get(web_driver, base_url)
    _patch_base_assertions()
    original_get, original_post = _patch_http_requests(base_url, live_api)

    try:
        web_driver.implicitly_wait(5)
        web_driver.maximize_window()
        yield web_driver
    finally:
        requests.get = original_get
        requests.post = original_post
        web_driver.quit()
