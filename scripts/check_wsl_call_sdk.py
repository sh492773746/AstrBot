"""Verify the two desktop RTC SDK versions against a server-rendered test tab.

Pass neroom-web-sdk@1.31.5 dist/index.umd.js and nertc-web-sdk NERTC.js paths.
The desktop 2.8.5 manifests list @xkit-yx/meeting-core-kit 0.14.2, NERoom 1.31.5
and NERTC 5.8.35. The published RoomKit UMD also embeds NERTC 5.6.30.
The default checks local WebRTC only. --join-existing requires a server-provisioned
NERoom grant for the active test call, never a chat login or a group number.
The authorized application must resolve the live test group to roomUuid, role,
appKey, userUuid and roomToken. The local grant adds account, group, canShare,
issuedAtMs and expiresAtMs. Never supply secrets on the command line.
"""

import argparse
import hashlib
import json
import os
import stat
import time
from pathlib import Path

from playwright.sync_api import Route, sync_playwright

SOURCE = Path(__file__).with_name("wsl_test_call_screen.html")
ORIGIN = "https://wsl-test.invalid"
CAPTURE_TITLE = "WSL-ShareProof-1459282"
GRANT = Path("/run/astrbot-wsl-call/1459282.json")
ROOM_SHA256 = "d87cfabf6c269c203916277439f1cabccb8771e8cd04c5c8f15abae6fcccc7d0"
RTC_HASHES = {
    "ef30f976c8f45db6bcac5b1110d10a5e2af05fb15830a1cf34c2bda11b73298e",
    "42c2411bb2aa047577a941f5b5084623064a24d77db807487e95247c60bebf35",
}


def read_grant() -> dict:
    """Read a short-lived test scope provisioned locally by a trusted issuer."""
    try:
        directory = GRANT.parent.lstat()
        if (
            directory.st_uid != 0
            or not stat.S_ISDIR(directory.st_mode)
            or directory.st_mode & 0o022
        ):
            raise ValueError
        with os.fdopen(
            os.open(GRANT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        ) as f:
            info = os.fstat(f.fileno())
            if (
                info.st_uid not in {0, os.geteuid()}
                or not stat.S_ISREG(info.st_mode)
                or info.st_mode & 0o077
                or info.st_size > 16384
            ):
                raise ValueError
            grant = json.load(f)
        now = time.time_ns() // 1_000_000
        if (
            not isinstance(grant, dict)
            or grant.get("account") != "43506527"
            or grant.get("group") != "1459282"
            or grant.get("canShare") is not True
            or not (now - 60_000 <= grant["issuedAtMs"] <= now)
            or not (
                now + 30_000 < grant["expiresAtMs"] <= grant["issuedAtMs"] + 300_000
            )
        ):
            raise ValueError
        return grant
    except (OSError, KeyError, ValueError, TypeError):
        raise SystemExit(
            "No valid test-call grant. No login or join attempted."
        ) from None


def local_page(route: Route) -> None:
    """Serve only two local pages, without a listening server."""
    if route.request.url == f"{ORIGIN}/source":
        route.fulfill(path=SOURCE, content_type="text/html; charset=utf-8")
    elif route.request.url == f"{ORIGIN}/receiver":
        route.fulfill(
            body="<title>RTC check</title>",
            content_type="text/html",
            headers={"Permissions-Policy": "camera=(), microphone=()"},
        )
    else:
        route.abort()


def main() -> None:
    """Check SDK initialization and verify decoded, moving screen frames."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("room_sdk", type=Path)
    parser.add_argument("rtc_sdk", type=Path, nargs="*")
    parser.add_argument("--join-existing", action="store_true")
    args = parser.parse_args()
    if bool(args.rtc_sdk) == args.join_existing:
        parser.error("Choose offline RTC files or --join-existing, not both.")
    grant = read_grant() if args.join_existing else None
    room_sdk = args.room_sdk.read_bytes()
    if hashlib.sha256(room_sdk).hexdigest() != ROOM_SHA256:
        raise SystemExit("Expected the official neroom-web-sdk 1.31.5 UMD build.")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            channel="chromium",
            args=[
                f"--auto-select-tab-capture-source-by-title={CAPTURE_TITLE}",
                "--disable-background-timer-throttling",
                "--disable-renderer-backgrounding",
                "--disable-backgrounding-occluded-windows",
                "--autoplay-policy=no-user-gesture-required",
            ],
        )
        try:
            ctx = browser.new_context(
                viewport={"width": 1280, "height": 720},
                offline=not args.join_existing,
                service_workers="block",
            )
            ctx.route(f"{ORIGIN}/**" if args.join_existing else "**/*", local_page)
            if not args.join_existing:
                ctx.route_web_socket("**/*", lambda socket: socket.close())
            source = ctx.new_page()
            source.goto(f"{ORIGIN}/source")
            source.evaluate("title => { document.title = title; }", CAPTURE_TITLE)
            room = ctx.new_page()
            room.goto(f"{ORIGIN}/receiver")
            room.add_script_tag(content=room_sdk.decode())
            if grant:
                if read_grant() != grant:
                    raise SystemExit("Call scope changed. No login attempted.")
                try:
                    result = room.evaluate(
                        Path(__file__)
                        .with_name("wsl_join_test_room.js")
                        .read_text(encoding="utf-8"),
                        grant,
                    )
                except Exception:
                    raise SystemExit("Call result unknown. No retry.") from None
                print(json.dumps(result))
                if result["status"] != "share_accepted" or not result["clean"]:
                    raise SystemExit(1)
                return
            report = room.evaluate("""async () => {
                const Room = Neroom.default || Neroom;
                const kit = new Room({debug:false, eventTracking:false});
                try {
                    const init = await kit.initialize({
                        appKey:'offline-check-not-for-login', debug:false, eventTracking:false
                    });
                    if (init.code !== 0 || kit.sdkVersions.roomKitVersion !== "1.31.5" ||
                        typeof kit.authService.login !== "function" ||
                        typeof kit.roomService.joinRoom !== "function") throw Error("SDK mismatch");
                    return {room:kit.sdkVersions.roomKitVersion, rtc:kit.sdkVersions.rtcVersion,
                            loggedIn:kit.authService.isLoggedIn === true, joined:false};
                } finally { kit.release(); }
            }""")
            print(json.dumps(report), flush=True)
            room.close()
            # Chromium's offline emulation also blocks host-to-host ICE. Keep
            # all URL and WebSocket routes intercepted for the local peer pair.
            ctx.set_offline(False)
            for sdk in args.rtc_sdk:
                source_code = sdk.read_bytes()
                if hashlib.sha256(source_code).hexdigest() not in RTC_HASHES:
                    raise SystemExit(
                        "Expected the official NERTC 5.6.30 or 5.8.35 build."
                    )
                page = ctx.new_page()
                page.goto(f"{ORIGIN}/receiver")
                page.add_script_tag(content=source_code.decode())
                try:
                    result = page.evaluate(
                        Path(__file__)
                        .with_name("wsl_check_screen_track.js")
                        .read_text(encoding="utf-8")
                    )
                    print(json.dumps(result), flush=True)
                finally:
                    page.close()
        finally:
            browser.close()


if __name__ == "__main__":
    main()
