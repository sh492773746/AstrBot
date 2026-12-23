"""Inspect only integrated public controls through a synthetic local bridge."""

import asyncio
import os
import tempfile
from pathlib import Path

from PIL import Image, ImageStat
from playwright.async_api import async_playwright, expect

from scripts.check_wsl_policy_page import FIXTURE, ROOT

PUBLIC = r"""
const publicState = {
  mode:"integrated",
  settings:{version:1,paused:0},
  allocated_count:1,operating_count:1,group_limit:20,queue_health:[],
  accounts:[{account:"99",nickname:"测试机器人",state:"online",instance_id:"open",enabled_groups:1}],
  groups:[
    {account:"99",group_id:"5",name:"开放群甲",present:1,active:1,paused:0,version:2,managers:["1"],admission:"verified",native_role:"GROUP_ROLE_ADMIN",native_capability:{state:"available"},rules:{advertising:true,flood:true,keywords:[]}},
    {account:"99",group_id:"6",name:"待开通群",present:1,active:0,paused:0,version:1,managers:[],admission:"verified",rules:{advertising:true,flood:true,keywords:[]}}
  ],
  audit:[],admins:[]
};
const originalGet = window.AstrBotPluginPage.apiGet;
window.AstrBotPluginPage.apiGet = async (endpoint, ...args) => {
  const result = await originalGet(endpoint,...args);
  return endpoint === "settings" ? {...result,open_mode:"integrated"} : result;
};
const originalPost = window.AstrBotPluginPage.apiPost;
window.AstrBotPluginPage.apiPost = async (endpoint, body) => {
  if (endpoint !== "open-service") return originalPost(endpoint, body);
  window.policyRequests.push({endpoint,body:structuredClone(body)});
  if (body.action === "status") return structuredClone(publicState);
  if (body.action === "tenant_members") return {
    members:[{id:"1",name:"管理员甲"},{id:"2",name:"成员乙"}],
    native_capability:{state:"available"}
  };
  if (body.action === "activation_code") return {code:"fixture-only",expires_in:600};
  if (body.action === "tenant_preview") return {confirmation:"preview-test",expires_in:600};
  if (body.action === "tenant") {
    Object.assign(publicState.groups[0], body.payload, {version:publicState.groups[0].version+1});
    return {saved:true};
  }
  throw new Error("Unexpected integrated action");
};
"""


async def main():
    """Test responsive saves and confirmations without any production requests."""
    output = Path(
        os.environ.get("WSL_OPEN_PAGE_OUTPUT")
        or tempfile.mkdtemp(prefix="wsl-integrated-page-")
    )
    output.mkdir(parents=True, exist_ok=True)
    asset = Path(
        os.environ.get("WSL_OPEN_PAGE_STATIC")
        or ROOT
        / "astrbot/builtin_stars/wangshangliao_moderation/pages/management/index.html"
    )
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(
            executable_path=os.environ.get("PLAYWRIGHT_CHROMIUM_EXECUTABLE"),
            args=["--no-sandbox"],
        )
        try:
            for width in (320, 390, 768, 1440):
                page = await browser.new_page(viewport={"width": width, "height": 900})
                errors = []
                page.on("pageerror", lambda e: errors.append(str(e)))
                await page.add_init_script(FIXTURE + PUBLIC)
                await page.goto(asset.resolve().as_uri())
                section = page.locator(".open-service")
                await section.get_by_label("群聊", exact=True).select_option("99/5")
                await section.get_by_label("防刷屏", exact=True).uncheck()
                await section.get_by_role("button", name="保存本群", exact=True).click()
                await page.get_by_text("本群配置已保存", exact=True).wait_for()
                await (
                    section.locator("label")
                    .filter(has_text="成员乙")
                    .get_by_role("checkbox")
                    .check()
                )
                await section.get_by_role("button", name="保存本群", exact=True).click()
                await section.get_by_role(
                    "alertdialog", name="确认管理员变更"
                ).wait_for()
                requests = await page.evaluate("window.policyRequests")
                assert sum(r["body"].get("action") == "tenant" for r in requests) == 1
                await section.get_by_role("button", name="确认变更", exact=True).click()
                await section.get_by_text("群管理员变更已确认", exact=True).wait_for()
                requests = await page.evaluate("window.policyRequests")
                saved = [
                    r["body"]["payload"]
                    for r in requests
                    if r["body"].get("action") == "tenant"
                ][-1]
                assert saved["managers"] == ["1", "2"]
                assert saved["confirmation"] == "preview-test"
                assert not saved["rules"]["flood"]
                assert await page.evaluate(
                    "document.documentElement.scrollWidth <= innerWidth"
                )
                for button in await section.locator("button").all():
                    assert await button.evaluate(
                        "e => e.scrollWidth <= e.clientWidth + 1"
                    )
                shot = output / f"integrated-{width}.png"
                await page.screenshot(path=str(shot), full_page=True)
                with Image.open(shot) as image:
                    assert max(ImageStat.Stat(image.convert("RGB")).stddev) > 10
                assert not errors, errors
                await page.close()
            retired = await browser.new_page()
            await retired.add_init_script(
                FIXTURE + PUBLIC + 'publicState.mode = "isolated";'
            )
            await retired.goto(asset.resolve().as_uri())
            await expect(retired.get_by_role("alert")).to_contain_text("已停用")
            await retired.close()
        finally:
            await browser.close()
    print("PASS integrated controls at 320/390/768/1440px; evidence:", output)


if __name__ == "__main__":
    asyncio.run(main())
