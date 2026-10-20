"""Optional real-browser regression: python tests/check_webui_browser.py.

Requires Playwright + Chromium; runs only against a local mock, never AstrBot.
"""

from __future__ import annotations

import functools
import re
import tempfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


class QuietHandler(SimpleHTTPRequestHandler):
    extensions_map: ClassVar[dict[str, str]] = {
        **SimpleHTTPRequestHandler.extensions_map,
        ".js": "text/javascript",
        ".mjs": "text/javascript",
    }

    def log_message(self, _format: str, *args: object) -> None:
        pass


def run() -> None:
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(ROOT))
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_port}/tests/visual_harness.html?fixture=group-boundary"
    output = Path(tempfile.mkdtemp(prefix="worldtree-webui-"))
    errors: list[str] = []
    checks = 0
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            context = browser.new_context(viewport={"width": 1440, "height": 1000})
            page = context.new_page()
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.goto(url)
            expect(page.locator("#connectionState")).to_have_text("已同步")
            expect(page.locator("#sortSelect")).to_have_value("template")
            assert page.locator(".branch:not(.collapsed)").count() == 0
            assert page.locator(".entry-card").count() == 29
            assert page.locator('[data-key="tpl:group"]').count() == 0
            page.screenshot(path=str(output / "default-collapsed.png"))
            checks += 1

            page.locator('#pagination [aria-label="第 2 页"]').click()
            group = page.locator('.branch[data-key="tpl:group"]')
            expect(group.locator(".branch-count")).to_have_text("2")
            assert group.locator(".entry-card").count() == 2
            page.screenshot(path=str(output / "group-page-2.png"))
            group.locator(".branch-head").click()
            expect(group).not_to_have_class("branch collapsed")
            page.reload()
            expect(page.locator("#connectionState")).to_have_text("已同步")
            page.locator('#pagination [aria-label="第 2 页"]').click()
            expect(group.locator(".branch-head")).to_have_attribute("aria-expanded", "true")
            checks += 1

            page.locator("#collapseAllButton").click()
            assert page.locator(".branch:not(.collapsed)").count() == 0
            page.locator("#collapseAllButton").click()
            page.locator('#pagination [aria-label="第 1 页"]').click()
            assert page.locator(".branch.collapsed").count() == 0
            page.reload()
            expect(page.locator("#connectionState")).to_have_text("已同步")
            assert page.locator(".branch.collapsed").count() == 0
            page.locator("#sortSelect").select_option("name")
            page.reload()
            expect(page.locator("#sortSelect")).to_have_value("name")
            page.locator("#sortSelect").select_option("template")
            checks += 1

            page.locator("#newEntryButton").click()
            controls = {
                "keywords": "#keywordsInput", "keyword_mode": "#keywordModeInput",
                "probability": "#probabilityInput", "cron": "#cronInput",
                "duration": "#durationInput", "times": "#timesInput",
            }
            expected = {
                "character": {"keywords", "keyword_mode", "duration", "times"},
                "common": {"keywords", "keyword_mode", "duration", "times"},
                "resident": set(), "chance": {"probability", "duration", "times"},
                "schedule": {"cron", "duration", "times"}, "group": set(), "user": set(),
            }
            for template, visible in expected.items():
                page.locator("#templateInput").select_option(template)
                for key, selector in controls.items():
                    assert page.locator(selector).is_visible() == (key in visible), (template, key)
                assert page.locator("#scopeInput").is_visible()
                assert page.locator("#providerInput").is_visible() == (template == "character")
                checks += 1

            page.locator("#templateInput").select_option("common")
            page.locator("#keywordsInput").press_sequentially("focus-test")
            expect(page.locator("#keywordsInput")).to_have_value("focus-test")
            expect(page.locator("#keywordsInput")).to_be_focused()
            page.locator("#advancedSummary").click()
            page.locator("#probabilityInput").fill("0.37")
            page.locator("#cronInput").fill("0 9 * * *")
            expect(page.locator("#advancedSummary")).to_contain_text("2 项非默认配置")
            page.locator("#nameInput").fill("保存测试")
            page.locator("#contentInput").fill("测试正文")
            page.locator("#saveEntryButton").click()
            expect(page.locator("#editorDrawer")).to_have_attribute("aria-hidden", "true")
            page.get_by_role("button", name="保存测试", exact=True).click()
            expect(page.locator("#advancedSummary")).to_contain_text("2 项非默认配置")
            assert not page.locator("#probabilityInput").is_visible()
            page.locator("#advancedSummary").click()
            expect(page.locator("#probabilityInput")).to_have_value("0.37")
            expect(page.locator("#cronInput")).to_have_value("0 9 * * *")
            page.locator(".form-body").evaluate("element => element.scrollTop = 0")
            page.screenshot(path=str(output / "common-custom.png"))
            page.locator("#cancelEditorButton").click()
            checks += 1

            page.locator("#newEntryButton").click()
            page.locator("#templateInput").select_option("group")
            page.locator("#nameInput").fill("范围校验")
            page.locator("#contentInput").fill("测试正文")
            page.locator("#saveEntryButton").click()
            expect(page.locator("#formError")).to_contain_text("group:")
            expect(page.locator("#scopeInput")).to_be_focused()
            page.locator("#scopeInput").fill("group:123")
            expect(page.locator("#scopeWarning")).to_be_hidden()
            page.locator("#templateInput").select_option("resident")
            expect(page.locator("#formError")).to_be_hidden()
            page.locator(".form-body").evaluate("element => element.scrollTop = 0")
            page.screenshot(path=str(output / "resident.png"))
            page.locator("#cancelEditorButton").click()
            checks += 1

            # Every theme and a narrow screen must retain a usable main form.
            page.set_viewport_size({"width": 390, "height": 844})
            for theme in ("light", "dark", "nightglow"):
                page.locator(f'.theme-option[data-theme-mode="{theme}"]').click()
                page.locator("#newEntryButton").click()
                page.locator("#templateInput").select_option("schedule")
                expect(page.locator("#cronInput")).to_be_visible()
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.locator(".form-body").evaluate("element => element.scrollTop = 0")
                page.wait_for_timeout(200)
                page.screenshot(path=str(output / f"mobile-{theme}.png"))
                page.locator("#cancelEditorButton").click()
                checks += 1

            large_context = browser.new_context(viewport={"width": 390, "height": 844})
            large = large_context.new_page()
            large.on("pageerror", lambda error: errors.append(str(error)))
            large.goto(url.split("?")[0] + "?bulk=210")
            expect(large.locator("#connectionState")).to_have_text("已同步")
            count = large.locator('.branch[data-key="tpl:common"] .branch-count')
            expect(count).to_have_text(re.compile(r"本页 30 / 共 \d+"))
            large.locator('.branch[data-key="tpl:common"] .branch-head').click()
            large.locator('#pagination [aria-label="第 2 页"]').click()
            expect(large.locator('.branch[data-key="tpl:common"] .branch-head')).to_have_attribute("aria-expanded", "true")
            assert large.evaluate("document.documentElement.scrollWidth <= innerWidth")
            checks += 1
            large_context.close()

            # Storage denial must never stop rendering or interactive folding.
            restricted = browser.new_context()
            restricted.add_init_script("Storage.prototype.getItem = Storage.prototype.setItem = () => { throw new Error('blocked'); };")
            other = restricted.new_page()
            other.on("pageerror", lambda error: errors.append(str(error)))
            other.goto(url)
            expect(other.locator("#connectionState")).to_have_text("已同步")
            expect(other.locator("#sortSelect")).to_have_value("template")
            other.locator("#collapseAllButton").click()
            assert other.locator(".branch.collapsed").count() == 0
            checks += 1
            restricted.close()
            browser.close()
        assert not errors, errors
        print(f"Browser QA: {checks} scenarios passed; no page errors.")
        print(f"Screenshots: {output}")
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    run()
