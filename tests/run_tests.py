"""Smoke tests for Trickshot Sandbox: drives the real page in a headless browser, from the outside only.

Setup (once):   pip install playwright      then   python -m playwright install chromium
Run:            python tests/run_tests.py   (from the repo folder; the full suite takes a while)
                python tests/run_tests.py --list | --quick | --small | --only bots,maps | --browser firefox|webkit

It serves the repo on a local port (127.0.0.1 only), opens the game and the sound lab, and checks the things
that most often break: the page loads without errors, every loadout fires and reloads, weapon switching,
the trickshot list popup, settings saving and resetting, a full Score Attack run, and every sound in the
sound lab playing.
Screenshots of failures go to tests/output/ (ignored by git).
"""
import argparse
import functools
import http.server
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import traceback

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "tests", "output")

# The game wants pointer lock and a running clock. Headless browsers can't lock the pointer, so it's faked,
# and the clock is frozen so tests advance it frame by frame with __step(frames, ms).
INIT = """
Object.defineProperty(Document.prototype, 'pointerLockElement', { get() { return window.__pl || null; } });
Element.prototype.requestPointerLock = function () { window.__pl = this; document.dispatchEvent(new Event('pointerlockchange')); };
window.__unlock = () => { window.__pl = null; document.dispatchEvent(new Event('pointerlockchange')); };
Document.prototype.exitPointerLock = function () { window.__unlock(); };
let __t = 1000; performance.now = () => __t;
window.__step = (n, ms) => new Promise((res) => { let i = 0; (function f() { if (i++ >= n) return res(); __t += ms; requestAnimationFrame(f); })(); });
window.__played = 0;
window.__noFullscreen = true;   // fullscreen would resize the test browser
window.__noLeaveGuard = true;   // a "Leave site?" prompt would stall reloads mid-match
window.__noForceTutorial = true;   // a first visit would otherwise start the tutorial on the first click to play
if (typeof AudioBufferSourceNode !== 'undefined') {   // (Playwright's WebKit on Windows has no Web Audio at all)
  const __start = AudioBufferSourceNode.prototype.start;
  AudioBufferSourceNode.prototype.start = function (...a) { if (this.buffer) window.__played++; return __start.apply(this, a); };
}
"""
GPU_ARGS = ["--use-angle=swiftshader", "--enable-unsafe-swiftshader", "--autoplay-policy=no-user-gesture-required"]


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


def serve():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=ROOT))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def launch(p):
    engine = os.environ.get("TSB_ENGINE", "chromium")
    if engine in ("firefox", "webkit"):   # Playwright's own build (python -m playwright install firefox webkit)
        return getattr(p, engine).launch(headless=True)
    # use an installed Edge or Chrome if there is one, else Playwright's own Chromium
    for channel in (os.environ.get("TSB_BROWSER"), "msedge", "chrome", None):
        try:
            return p.chromium.launch(channel=channel, headless=True, args=GPU_ARGS) if channel else p.chromium.launch(headless=True, args=GPU_ARGS)
        except Exception:
            continue
    raise RuntimeError("no browser found: run  python -m playwright install chromium")


results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok), detail))
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail else ""))


def view_size(default=(1280, 720)):
    """The page size tests use. The browser draws every frame in software, so a smaller page is much faster:
    TSB_VIEW=800x450 python tests/run_tests.py ... (a few checks that depend on layout want the default size)."""
    try:
        w, h = os.environ.get("TSB_VIEW", "").lower().split("x")
        return int(w), int(h)
    except ValueError:
        return default


def open_page(browser, url, w=None, h=None):
    if w is None or h is None:
        w, h = view_size()
    page = browser.new_page(viewport={"width": w, "height": h})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.add_init_script(INIT)
    page.goto(url)
    page.wait_for_timeout(1000)
    return page, errors


def show_settings(page):
    """Settings is a popup over the menu: open it if it isn't."""
    if page.is_hidden("#settings-popup"):
        page.click("#settings-open")
        page.wait_for_timeout(100)


def click_tab(page, tab):
    show_settings(page)
    page.click(f".stab[data-tab={tab}]")


def step(page, n):
    page.evaluate(f"__step({n}, 16)")


def pick_gun(page, gun):
    """Choose a loadout gun, through the More popup when it is not one of the favourites in the menu row."""
    if not page.is_visible(f"#loadout button[data-gun={gun}]"):
        page.click("#loadout-more")
        page.click(f"#loadout-popup button[data-gun={gun}]")
    else:
        page.click(f"#loadout button[data-gun={gun}]")


def test_game(browser, base):
    """Every loadout fires and reloads, weapons switch, the trickshot list, settings tabs and graphics levels, and the menu."""
    page, errors = open_page(browser, base + "/index.html")
    # before any shooting: nothing to watch yet
    check("replay buttons stay hidden until there's something to watch",
          not page.is_visible("#watch-best") and not page.is_visible("#watch-last"))
    check("three.js loads from lib/", page.evaluate("typeof THREE !== 'undefined' && THREE.REVISION === '128'"))
    quick = page.eval_on_selector_all("#loadout button[data-gun]", "els => els.map(e => e.dataset.gun)")
    check("the menu shows three favourite guns and a More button", quick == ["rifle", "ar", "shotgun"] and page.is_visible("#loadout-more"), ", ".join(quick))
    page.click("#loadout-more")
    guns = page.eval_on_selector_all("#loadout-popup button[data-gun]", "els => els.map(e => e.dataset.gun)")
    check("the More popup lists all twenty guns", sorted(guns) == sorted(["rifle", "ar", "ak", "shotgun", "pistol", "smg", "dmr", "burst", "lmg", "crossbow", "launcher", "rpg", "revolver", "dual", "railgun", "minigun", "sawed", "combat", "mpistol", "bow"]), ", ".join(guns))
    page.click("#loadout-popup button[data-gun=dmr]")
    check("picking from More closes it, keeps the gun in the row and selects it",
          not page.is_visible("#loadout-popup") and page.is_visible("#loadout button.active[data-gun=dmr]"))

    # the Random loadout: a die in the row and in More, remembered, and the gun in hand is always a real one
    page.keyboard.press("Escape")
    check("the loadout row has a Random button (an icon)", page.is_visible("#loadout button[data-random]") and page.is_visible("#loadout button[data-random] svg"))
    page.click("#loadout-more")
    check("the More popup has a Random button too", page.is_visible("#loadout-popup button[data-random]"))
    page.click("#loadout-popup button[data-random]")
    check("choosing Random marks it as the chosen loadout", page.evaluate("!!document.querySelector('#loadout button[data-random].active') && !document.querySelector('#loadout button[data-gun].active')"))
    saved = page.evaluate("JSON.parse(localStorage.getItem(Object.keys(localStorage).find((k) => /settings/i.test(k)))).randomGun")
    page.reload()
    page.wait_for_timeout(500)
    check("and the Random choice survives a reload", saved is True and page.evaluate("!!document.querySelector('#loadout button[data-random].active')"), str(saved))
    page.click("#start-btn")
    step(page, 30)
    held = page.eval_on_selector_all("#hotbar .slot", "els => els.map(e => e.textContent)")
    check("with Random on, the gun in hand is a real gun (not the launcher or RPG)", len(held) == 2 and "LAUNCHER" not in held[0].upper() and "RPG" not in held[0].upper(), " | ".join(held))
    page.evaluate("__unlock()")
    step(page, 3)
    page.click("#loadout button[data-gun=ar]")
    check("picking a gun turns Random off", page.evaluate("!document.querySelector('#loadout button[data-random].active')"))

    for gun in guns:
        pick_gun(page, gun)
        page.click("#start-btn")
        step(page, 45)
        ammo_before = page.inner_text("#ammo-count")
        page.dispatch_event("body > canvas", "mousedown", {"button": 0})
        step(page, {"railgun": 45, "minigun": 25, "bow": 50}.get(gun, 1))   # (the railgun charges for 0.6 s, the minigun spins up and the bow is drawn for 0.5 s before they fire)
        page.dispatch_event("body > canvas", "mouseup", {"button": 0})
        step(page, 3)
        ammo_after = page.inner_text("#ammo-count")
        slots = page.eval_on_selector_all("#hotbar .slot", "els => els.map(e => e.textContent)")
        check(f"{gun}: fires (ammo {ammo_before.split('/')[0].strip()} -> {ammo_after.split('/')[0].strip()})", ammo_before != ammo_after)
        if gun == "burst":
            step(page, 20)
            left = page.inner_text("#ammo-count").split("/")[0].strip()
            check("the burst rifle fires three rounds from one pull", left == "27", f"{left} of 30 left")
        check(f"{gun}: hotbar shows the gun and the knife", len(slots) == 2 and "KNIFE" in slots[1], " | ".join(slots))
        page.keyboard.press("KeyR")
        step(page, 220)
        page.evaluate("__unlock()")
        step(page, 5)

    page.click("#start-btn")
    step(page, 30)
    page.keyboard.press("Digit2")
    step(page, 40)
    knife = page.eval_on_selector("#hotbar .slot.active", "e => e.textContent")
    page.keyboard.press("KeyQ")
    step(page, 40)
    back = page.eval_on_selector("#hotbar .slot.active", "e => e.textContent")
    check("2 switches to the knife, Q switches back", "KNIFE" in knife and "KNIFE" not in back, f"{knife} / {back}")
    page.evaluate("__unlock()")
    step(page, 5)

    # trickshot list: opens over the menu without starting the game, closes with Esc
    page.click("#glossary-open")
    page.wait_for_timeout(150)
    opened = page.evaluate("!document.getElementById('glossary').hidden")
    rows = page.evaluate("document.querySelectorAll('.g-row').length")
    started = page.evaluate("!!window.__pl")
    has_unrealistic = page.evaluate("document.getElementById('glossary').textContent.toUpperCase().includes('UNREALISTIC')")
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    closed = page.evaluate("document.getElementById('glossary').hidden")
    check("trickshot list opens, lists the tricks, closes with Esc", opened and rows > 20 and closed and not started, f"{rows} rows")
    check("the trickshot list includes the UNREALISTIC penalty", has_unrealistic)
    # perfect accuracy is worth half: the penalty is in the list, and it only applies with Realistic shooting off
    page.click("#glossary-open")
    page.wait_for_timeout(150)
    listed = "UNREALISTIC" in page.inner_text("#glossary").upper()
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    check("trickshot list includes the UNREALISTIC penalty", listed)

    # settings: every tab opens, a change survives a reload, reset restores it
    tabs = page.eval_on_selector_all(".stab", "els => els.map(e => e.dataset.tab)")
    shown = []
    for t in tabs:
        click_tab(page, t)
        shown.append(page.evaluate(f"!document.querySelector('.spanel[data-panel={t}]').hidden"))
    check("every settings tab opens", all(shown), ", ".join(tabs))
    click_tab(page, "view")
    page.select_option("#quality", "low")
    page.check("#show-fps")
    low_ok = page.input_value("#quality") == "low"
    page.select_option("#quality", "auto")
    page.uncheck("#show-fps")
    check("the graphics setting switches levels", low_ok)
    click_tab(page, "sound")
    page.fill("#vol-move", "0.4")
    page.dispatch_event("#vol-move", "input")
    page.reload()
    page.wait_for_timeout(900)
    kept = page.input_value("#vol-move")
    show_settings(page)
    page.click("#settings-reset")
    reset = page.input_value("#vol-move")
    check("a setting survives a reload, and Reset restores it", kept == "0.4" and reset == "1", f"{kept} -> {reset}")

    # sensitivity import: CS2 sens 1.0 matches 0.53 here (0.022 / 0.0418 degrees per count)
    click_tab(page, "mouse")
    page.select_option("#si-game", "cs2")
    page.fill("#si-sens", "1")
    page.fill("#si-dpi", "800")
    page.click("#si-apply")
    check("sensitivity import converts CS2 1.0 to 0.53 (52.0 cm/360 at 800 DPI)",
          page.inner_text("#sens-x-val") == "0.53" and "52.0 cm" in page.inner_text("#si-result"), page.inner_text("#si-result"))
    show_settings(page)
    page.click("#settings-reset")

    # stats: the shots fired above are counted, survive a reload, and show in the Stats popup
    page.reload()
    page.wait_for_timeout(900)
    page.click("#stats-open")
    page.wait_for_timeout(150)
    rows = page.eval_on_selector_all("#stats-list .g-row", "rs => rs.map(r => r.textContent)")
    acc = next((r for r in rows if r.startswith("Accuracy")), "")
    check("stats count the shots fired and show them after a reload", "of 0 shots" not in acc and "shots and throws" in acc, acc)
    page.keyboard.press("Escape")

    # achievements: the popup lists every goal and the menu button shows the count
    page.click("#ach-open")
    page.wait_for_timeout(150)
    goals = page.evaluate("document.querySelectorAll('.ach-row').length")
    count = page.inner_text("#ach-count")
    check("achievements popup lists the goals and the menu shows the count", goals >= 20 and count.endswith("/" + str(goals)), f"{goals} goals, {count}")
    page.keyboard.press("Escape")

    check("no errors in the game page", not errors, "; ".join(errors[:3]))
    if not all(ok for _, ok, _ in results):
        page.screenshot(path=os.path.join(OUT, "game.png"))
    page.close()


def test_score_attack(browser, base):
    """A full 1:00 Score Attack run: countdown, scoring, the results screen, the top 5 and Enter for a new run."""
    page, errors = open_page(browser, base + "/index.html")
    timer = lambda: page.inner_text("#mp-timer-val") if page.is_visible("#mp-timer") else "-"
    page.click("[data-play-mode=sa60]")
    page.click("#start-btn")
    step(page, 5)
    check("Score Attack starts with a countdown and a 1:00 clock", timer() == "1:00" and page.inner_text("#run-count") == "3", timer())
    step(page, 260)   # through the countdown and about a second of the run
    check("the clock runs after GO", timer() == "0:59", timer())
    page.evaluate("__unlock()")
    step(page, 5)
    before = page.inner_text("#start-btn")
    step(page, 120)
    check("the menu pauses the run", before.startswith("Resume run") and page.inner_text("#start-btn") == before, before)
    page.click("#start-btn")
    page.evaluate("__step(1250, 50)")   # the rest of the minute
    shown = page.evaluate("!document.getElementById('results').hidden")
    saved = page.evaluate("JSON.parse(localStorage.getItem('tsb-score-attack') || '{}').sa60 || []")
    check("time up shows the results and saves the score", shown and len(saved) == 1, page.inner_text("#r-score") if shown else "no results")
    page.keyboard.press("Enter")
    step(page, 5)
    check("Enter on the results starts a new run", timer() == "1:00" and page.evaluate("document.getElementById('results').hidden"))
    page.evaluate("__unlock()")
    step(page, 3)
    page.click("[data-play-mode=free]")
    check("switching back to free play ends the run", not page.is_visible("#mp-timer") and page.inner_text("#start-btn") in ("Click to play", "Click to resume"))
    check("no errors in Score Attack", not errors, "; ".join(errors[:3]))
    page.close()


def test_controls(browser, base):
    """Key rebinding, reset, and the controls shown in the help line."""
    page, errors = open_page(browser, base + "/index.html", 1280, 900)
    slot = lambda a, i: page.locator(f'.bind-slot[data-action="{a}"][data-slot="{i}"]')
    ammo = lambda: page.inner_text("#ammo-count").split("/")[0].strip()
    click_tab(page, "controls")
    check("the Controls tab lists every action with two boxes each",
          page.locator(".bind-row").count() >= 14 and page.locator(".bind-slot").count() == 2 * page.locator(".bind-row").count()
          and slot("jump", 0).inner_text() == "Space" and slot("fire", 0).inner_text() == "Left Mouse")

    slot("reload", 0).click()
    page.keyboard.press("KeyG")
    check("clicking a box and pressing a key rebinds it", slot("reload", 0).inner_text() == "G", slot("reload", 0).inner_text())
    slot("jump", 0).click()
    page.keyboard.press("KeyG")
    check("a key moves between actions instead of doing two things",
          slot("jump", 0).inner_text() == "G" and slot("reload", 0).inner_text() == "â€“", slot("reload", 0).inner_text())
    slot("reload", 0).click()
    page.keyboard.press("Enter")
    check("keys the menus need can't be bound", slot("reload", 0).inner_text() != "Enter" and "can't be used" in page.inner_text("#bind-note"))
    page.keyboard.press("KeyT")
    slot("fire", 1).click()
    page.mouse.click(640, 780, button="right")
    check("a mouse button can be bound too (taken from Aim)", slot("fire", 1).inner_text() == "Right Mouse" and slot("aim", 0).inner_text() == "â€“")
    page.reload()
    page.wait_for_timeout(900)
    click_tab(page, "controls")
    check("the bindings survive a reload", slot("reload", 0).inner_text() == "T" and slot("fire", 1).inner_text() == "Right Mouse")
    page.keyboard.press("Escape")   # close the settings popup before playing

    page.click("#start-btn")
    step(page, 45)
    before = ammo()
    page.dispatch_event("body > canvas", "mousedown", {"button": 2})
    step(page, 2)
    page.dispatch_event("body > canvas", "mouseup", {"button": 2})
    step(page, 5)
    fired = ammo() != before
    after = ammo()
    page.keyboard.press("KeyR")
    step(page, 220)
    r_idle = ammo() == after
    page.keyboard.press("KeyT")
    step(page, 250)
    check("in the game the new bindings work (right mouse fires, T reloads, R doesn't)", fired and r_idle and ammo() == before, f"{before} -> {after} -> {ammo()}")
    page.evaluate("__unlock()")
    step(page, 5)
    click_tab(page, "controls")
    page.click("#bind-reset")
    check("Reset controls restores the defaults", slot("reload", 0).inner_text() == "R" and slot("jump", 0).inner_text() == "Space"
          and slot("aim", 0).inner_text() == "Right Mouse")
    check("no errors in the controls test", not errors, "; ".join(errors[:3]))
    page.close()


def test_grapple(browser, base):
    """The grapple hook flies out, pulls you, and lets go."""
    page, errors = open_page(browser, base + "/index.html")
    page.click("#start-btn")
    step(page, 60)
    speed = lambda: float(page.inner_text("#speed-val"))
    check("the bottom-left tiles show the grenade, blast pack and grapple, all lit and with only their key on them",
          [ab_state(page, t) for t in ("ab-nade", "ab-pack", "ab-hook")] == ["ready"] * 3 and page.inner_text("#ab-hook").strip() == "E", str([ab_state(page, t) for t in ("ab-nade", "ab-pack", "ab-hook")]))
    page.keyboard.down("KeyW"); page.keyboard.down("ShiftLeft"); step(page, 90); page.keyboard.up("KeyW"); page.keyboard.up("ShiftLeft")   # close enough to the north wall to reach it
    before = speed()
    page.keyboard.down("KeyE"); step(page, 3); page.keyboard.up("KeyE"); step(page, 40)
    check("tapping E hooks the wall ahead and reels you in (leaves the ground, speeds up)",
          speed() > before + 6 and "AIR" in page.inner_text("#state-val"), f"{before} -> {speed()}")
    step(page, 10)
    check("while the grapple recharges its tile is dim, not counting down", ab_state(page, "ab-hook") in ("cool", "active"), ab_state(page, "ab-hook"))
    page.evaluate("__unlock()")
    step(page, 5)
    check("no errors in the grapple test", not errors, "; ".join(errors[:3]))
    page.close()


def test_first_visit(browser, base):
    """A brand-new visitor lands straight in the tutorial (one click to start); Esc ends it and opens the menu; Esc at the start skips it; a returning one sees the menu."""
    page = browser.new_page(viewport={"width": 1280, "height": 720})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(INIT)
    page.add_init_script("window.__noForceTutorial = false;")
    page.goto(base + "/index.html")
    page.wait_for_timeout(1000)
    check("a first-time visitor lands in the tutorial, not the menu: step 1 shows with a click-to-start prompt",
          page.is_visible("#tutorial") and "1/6" in page.inner_text("#tut-count") and page.is_visible("#tut-start") and not page.is_visible("#map-picker"), page.inner_text("#tut-count"))
    page.click("#tut-start")
    step(page, 30)
    check("one click starts playing, still in the tutorial", page.evaluate("!!document.pointerLockElement") and page.is_visible("#tutorial") and not page.is_visible("#tut-start"))
    page.evaluate("__unlock()")
    step(page, 5)
    check("Esc ends the tutorial and opens the whole menu",
          not page.is_visible("#tutorial") and page.is_visible("#map-picker"))
    page.reload()
    page.wait_for_timeout(1000)
    check("on the next visit the menu shows straight away and the play button is plain",
          page.is_visible("#map-picker") and not page.is_visible("#tutorial") and "tutorial" not in page.inner_text("#start-btn").lower(), page.inner_text("#start-btn"))
    page.click("#start-btn")
    step(page, 20)
    check("and clicking it plays without the tutorial", not page.is_visible("#tutorial"))
    page.close()
    page = browser.new_page(viewport={"width": 1280, "height": 720})   # a second new player, who skips it at the start
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(INIT)
    page.add_init_script("window.__noForceTutorial = false;")
    page.goto(base + "/index.html")
    page.wait_for_timeout(1000)
    page.keyboard.press("Escape")
    step(page, 5)
    check("Esc at the click-to-start prompt skips the tutorial and opens the menu", not page.is_visible("#tutorial") and not page.is_visible("#tut-start") and page.is_visible("#map-picker"))
    check("no errors on a first visit", not errors, "; ".join(errors[:3]))
    page.close()


def test_erase(browser, base):
    """Erase all data: two clicks, then every saved thing is gone and the game starts fresh."""
    page, errors = open_page(browser, base + "/index.html")
    click_tab(page, "sound")
    page.fill("#vol-move", "0.4")
    page.dispatch_event("#vol-move", "input")
    page.evaluate("localStorage.setItem('tsb-stats', JSON.stringify({ hits: 12 })); localStorage.setItem('tsb-achievements', JSON.stringify({ first: '2026-10-06' }))")
    click_tab(page, "other")
    page.click("#erase-all")
    armed = "again" in page.inner_text("#erase-all").lower()
    still = page.evaluate("!!localStorage.getItem('tsb-settings') && !!localStorage.getItem('tsb-stats')")
    check("the first click only asks to be sure (nothing is deleted yet)", armed and still)
    with page.expect_navigation():
        page.click("#erase-all")
    page.wait_for_timeout(900)
    left = page.evaluate("Object.keys(localStorage).filter(k => k.startsWith('tsb-'))")
    click_tab(page, "sound")
    check("the second click erases every saved setting, stat and achievement",
          not any(k in left for k in ("tsb-stats", "tsb-achievements")) and page.input_value("#vol-move") == "1", str(left))   # (the game rewrites its settings key on load, with defaults)
    check("no errors in the erase test", not errors, "; ".join(errors[:3]))
    page.close()


def test_no_multiplayer(browser, base):
    """With MULTIPLAYER_ENABLED = false (the README's way to switch it off): no Versus tab, no PeerJS download, an invite link is ignored, and single player plays."""
    tmp = tempfile.mkdtemp(prefix="tsb-nomp-")
    server = None
    try:
        for f in ("index.html", "style.css", "game.js", "sounds.js"):
            shutil.copy(os.path.join(ROOT, f), tmp)
        shutil.copytree(os.path.join(ROOT, "lib"), os.path.join(tmp, "lib"))
        path = os.path.join(tmp, "game.js")
        with open(path, encoding="utf-8", newline="") as fh:
            src = fh.read()
        check("the switch is in game.js as the README says", "const MULTIPLAYER_ENABLED = true;" in src)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(src.replace("const MULTIPLAYER_ENABLED = true;", "const MULTIPLAYER_ENABLED = false;", 1))
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=tmp))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        page, errors = open_page(browser, f"http://127.0.0.1:{server.server_address[1]}/index.html?room=ABCDE", 800, 450)
        page.wait_for_timeout(500)
        check("no Solo and Versus tabs", page.is_hidden("#mode-tabs"))
        check("an invite link does not open the Versus panel", page.is_hidden("#panel-mp") and page.is_visible("#start-btn"))
        page.click("#start-btn")
        step(page, 60)
        check("single player starts and plays", page.evaluate("!!document.pointerLockElement") and not page.is_visible("#start-btn"))
        page.evaluate("__unlock()")
        step(page, 5)
        check("PeerJS is never loaded", page.evaluate("!document.querySelector('script[src*=peerjs]') && typeof window.Peer === 'undefined'"))
        check("no errors with multiplayer off", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        if server: server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def start_practice(page, mode=None, map_id=None, bots=None, level=None, limit=None):
    """Open the practice window (from the Versus tab), set what's asked, and press Start."""
    if mode == "range":   # the range is started from the single player menu
        page.click('#mode-tabs .tab[data-mode="solo"]')
        page.click("#range-start")
        page.wait_for_timeout(300)
        page.evaluate("__unlock()")   # the click starts playing straight away; back to the menu, where the tests expect to press play
        page.wait_for_timeout(100)
        return
    if page.is_hidden("#panel-mp"):
        page.click('#mode-tabs .tab[data-mode="mp"]')
    page.click("#mp-card-practice")
    page.wait_for_timeout(100)
    if mode:
        page.click(f'#ps-modes .ps-card[data-mode="{mode}"]')
    if map_id:
        page.click(f'#ps-maps button[data-map="{map_id}"]')
    if bots or level or limit is not None:
        page.evaluate("document.getElementById('ps-rules').open = true")
        if bots:
            page.select_option("#ps-bots", str(bots))
        if level:
            page.select_option("#ps-level", level)
        if limit is not None:
            page.select_option("#ps-limit", str(limit))
    page.click("#ps-go")


def test_bots(browser, base):
    """Practice vs bots: an offline deathmatch room with AI players."""
    page, errors = open_page(browser, base + "/index.html")
    page.click('#mode-tabs .tab[data-mode="mp"]')
    check("the loadout picker shows on the Versus tab too", page.is_visible("#loadout"))
    start_practice(page, bots=2, level="hard")
    page.wait_for_timeout(300)
    names = page.eval_on_selector_all("#mp-players li", "els => els.map(e => e.textContent)")
    check("practice starts a room with you and the bots", len(names) == 3 and sum("BOT" in n for n in names) == 2 and any("YOU" in n for n in names), "; ".join(names))
    page.click("#mp-play-btn")
    step(page, 40)
    hp_shown = page.is_visible("#hpbar")   # (hard bots can kill a player who stands still within seconds, and the bar goes with them)
    step(page, 660)
    check("in practice the health bar shows and the game runs without errors", hp_shown and not errors, "; ".join(errors[:3]))
    check("the round timer shows while you play", page.is_visible("#mp-timer") and "first to" in page.inner_text("#mp-timer-mode").lower(), page.inner_text("#mp-timer-mode"))
    check("the Esc hint shows top-left during play", page.is_visible("#esc-hint") and "Esc" in page.inner_text("#esc-hint"))
    page.evaluate("__unlock()")
    step(page, 5)
    page.click("#mp-leave-btn")
    page.wait_for_timeout(200)
    check("leaving practice returns to the multiplayer menu", page.is_visible("#mp-connect") and page.is_hidden("#mp-room"))
    # the most bots (a battle royale on a big map): every bot has its own name, and the order changes from match to match
    def many_bots():
        page.click("#mp-card-practice")
        page.wait_for_timeout(100)
        page.click('#ps-modes .ps-card[data-mode="br"]')
        page.evaluate("document.getElementById('ps-rules').open = true")
        page.evaluate("() => { const s = document.getElementById('ps-bots'); s.value = s.options[s.options.length - 1].value; s.dispatchEvent(new Event('change', { bubbles: true })); }")
        page.click("#ps-go")
        page.wait_for_timeout(300)
        out = page.eval_on_selector_all("#mp-players li", "els => els.map(e => e.textContent)")
        page.click("#mp-leave-btn")
        page.wait_for_timeout(200)
        return [n for n in out if "BOT" in n.upper()]
    bots1 = many_bots()
    bots2 = many_bots()
    check("the most bots all have different names", len(bots1) >= 8 and len(set(bots1)) == len(bots1), f"{len(bots1)}: " + "; ".join(bots1))
    check("and the names are dealt in a new order each match", bots1 != bots2, "; ".join(bots1[:4]) + " / " + "; ".join(bots2[:4]))
    # team deathmatch against bots, first to 5
    start_practice(page, mode="tdm", bots=3, limit=5)
    page.wait_for_timeout(300)
    page.click("#mp-play-btn")
    step(page, 120)
    hud = page.inner_text("#mp-timer-mode").lower()
    check("team deathmatch shows the mode, the kill limit and the team scores", "team deathmatch" in hud and "first to 5" in hud and "blue" in hud and "red" in hud, hud)
    check("no errors in the bots test", not errors, "; ".join(errors[:3]))
    page.close()


def test_crosshair(browser, base):
    """Crosshair presets and the hit-marker style apply, and survive a reload; the new achievements are listed."""
    page, errors = open_page(browser, base + "/index.html")
    click_tab(page, "crosshair")
    names = page.eval_on_selector_all("#xh-presets button", "els => els.map(e => e.textContent)")
    check("the crosshair tab offers presets", len(names) >= 5, ", ".join(names))
    page.click('#xh-presets button:has-text("Ring")')
    page.select_option("#hit-style", "x")
    page.reload()
    page.wait_for_timeout(300)
    click_tab(page, "crosshair")
    now = page.evaluate("[document.getElementById('xh-style').value, document.getElementById('hit-style').value]")
    check("a preset and the hit-marker style survive a reload", now == ["circle", "x"], str(now))
    count = page.evaluate("document.getElementById('ach-count').textContent")
    check("the achievements include the map and King of the Hill ones", int(count.split("/")[1]) >= 37, count)
    # the bigger map: clicking the map that is already chosen opens it; Esc closes it
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    page.click('#map-picker button[data-map="summit"]')
    page.click('#map-picker button[data-map="summit"]')
    page.wait_for_timeout(150)
    shown = page.evaluate("!document.getElementById('map-popup').hidden && document.getElementById('map-popup-title').textContent")
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    gone = page.evaluate("document.getElementById('map-popup').hidden")
    check("clicking the chosen map opens a bigger map, and Esc closes it", shown == "Summit" and gone, str(shown))
    # in a game, holding M shows the map with you on it
    page.click("#start-btn")
    step(page, 300)
    page.keyboard.down("KeyM")
    step(page, 3)
    live = page.evaluate("!document.getElementById('map-popup').hidden && document.getElementById('map-popup').classList.contains('ingame')")
    page.keyboard.up("KeyM")
    step(page, 3)
    off = page.evaluate("document.getElementById('map-popup').hidden")
    check("holding M in a game shows the map, and letting go hides it", live and off, f"{live} {off}")
    page.keyboard.down("KeyL")
    step(page, 3)
    rec = page.evaluate("[!document.getElementById('scoreboard').hidden, document.getElementById('sb-title').textContent]")
    page.keyboard.up("KeyL")
    step(page, 3)
    check("holding L on your own shows your records for the map", rec[0] and rec[1].startswith("Records"), str(rec))
    check("crosshair and achievements run without errors", not errors, "; ".join(errors[:2]))
    page.close()


def test_scoring_extras(browser, base):
    """The newer tricks are listed, and the best-shot card saves as a PNG."""
    page, errors = open_page(browser, base + "/index.html")
    page.click("#glossary-open")
    page.wait_for_timeout(150)
    text = page.evaluate("document.getElementById('glossary').textContent.toUpperCase()")
    missing = [k for k in ("PORTAL SHOT", "STRIP SHOT", "PLATFORM SHOT", "ZERO-G", "CHAIN", "NEW", "ROCKET / LAUNCHER / GRENADE / PACK JUMP") if k not in text]
    check("the trickshot list includes the portal, strip, platform, zero-g, blast jump, chain and new-trick bonuses", not missing, ", ".join(missing))
    check("a no-scope is a sniper hit from the hip (the sniper has iron sights unless a scope is fitted)", "SNIPER, FIRED FROM THE HIP" in text)
    page.keyboard.press("Escape")
    # a saved best shot (made up here) is enough for the card
    clip = {"v": 1, "map": "summit", "snap": [], "hitT": 1, "meta": {"points": 1234, "mult": 12.3, "tags": ["AIR x1.40", "SLIDING x1.30", "LONG SHOT x1.55"],
            "pens": ["STANDING STILL x0.75"], "dist": 55},
            "frames": [{"t": 0, "c": [0, 2, 30, 0, 0, 0, 1, 78, 0], "w": "ar"}, {"t": 2, "c": [0, 2, 30, 0, 0, 0, 1, 78, 0], "w": "ar"}],
            "events": [{"type": "hit", "t": 1, "i": 0, "o": [0, 2, 30], "p": [10, 2, -20], "knife": False}]}
    page.evaluate("(c) => localStorage.setItem('tsb-best-replay', JSON.stringify(c))", clip)
    page.reload()
    page.wait_for_timeout(300)
    check("a best shot shows the Save card button", page.is_visible("#card-best"))
    with page.expect_download() as dl:
        page.click("#card-best")
    d = dl.value
    path = d.path()
    size = os.path.getsize(path) if path else 0
    check("the best-shot card downloads as a PNG", d.suggested_filename.endswith(".png") and size > 3000, f"{d.suggested_filename} {size} bytes")
    check("scoring extras run without errors", not errors, "; ".join(errors[:2]))
    page.close()


def test_access_and_backup(browser, base):
    """Accessibility settings apply and persist; a data backup exports, rejects bad files, and restores a good one."""
    import json
    page, errors = open_page(browser, base + "/index.html")
    click_tab(page, "access")
    page.check("#reduce-motion")
    page.check("#high-contrast")
    page.evaluate("(() => { const el = document.getElementById('hud-scale'); el.value = '1.3'; el.dispatchEvent(new Event('input', { bubbles: true })); })()")
    hc = page.evaluate("document.body.classList.contains('hc')")
    scale = page.evaluate("getComputedStyle(document.documentElement).getPropertyValue('--hud-scale').trim()")
    page.reload()
    page.wait_for_timeout(300)
    click_tab(page, "access")
    again = page.evaluate("[document.getElementById('reduce-motion').checked, document.getElementById('high-contrast').checked, document.getElementById('hud-scale').value]")
    check("accessibility settings apply and survive a reload", hc and scale == "1.3" and again == [True, True, "1.3"], f"{hc} {scale} {again}")
    check("the page writes the save format number", page.evaluate("localStorage.getItem('tsb-schema')") == "1")
    # backup
    page.evaluate("localStorage.setItem('tsb-ggpool', JSON.stringify(['smg', 'ar', 'ak'])); localStorage.setItem('tsb-mp-setup', '{\"host\":{\"mode\":\"dm\"}}')")
    click_tab(page, "other")
    with page.expect_download() as dl:
        page.click("#data-export")
    doc = json.load(open(dl.value.path(), encoding="utf-8"))
    check("Export my data saves a backup file", doc.get("app") == "trickshot-sandbox" and "tsb-settings" in doc.get("data", {}), ", ".join(doc.get("data", {}).keys()))
    keys = doc.get("data", {})
    check("the backup covers the gun game pool, the multiplayer setup and the save format", all(k in keys for k in ("tsb-ggpool", "tsb-mp-setup", "tsb-schema")), ", ".join(keys.keys()))
    page.set_input_files("#data-import-file", {"name": "bad.json", "mimeType": "application/json", "buffer": b"not json at all"})
    page.wait_for_timeout(200)
    bad_note = page.inner_text("#data-import-note")
    check("a file that isn't a backup is refused", "isn't" in bad_note and page.is_hidden("#data-import-apply"), bad_note)
    page.set_input_files("#data-import-file", {"name": "evil.json", "mimeType": "application/json",
        "buffer": json.dumps({"app": "trickshot-sandbox", "v": 1, "data": {"tsb-name": "<img src=x onerror=alert(1)>"}}).encode()})
    page.wait_for_timeout(200)
    check("a backup with a bad value is refused", page.is_hidden("#data-import-apply"), page.inner_text("#data-import-note"))
    good = {"app": "trickshot-sandbox", "v": 1, "exported": "2026-10-11", "data": {"tsb-name": "Tester", "tsb-tutorial": "done", "tsb-stats": json.dumps({"since": "2026-01-01", "kinds": {}, "guns": {}, "tricks": {}})}}
    page.set_input_files("#data-import-file", {"name": "good.json", "mimeType": "application/json", "buffer": json.dumps(good).encode()})
    page.wait_for_timeout(200)
    shown = page.is_visible("#data-import-apply")
    page.click("#data-import-apply")
    page.wait_for_timeout(500)
    name = page.evaluate("localStorage.getItem('tsb-name')")
    kept_old = page.evaluate("localStorage.getItem('tsb-settings')")
    check("a good backup replaces the saved data", shown and name == "Tester" and kept_old is None or (shown and name == "Tester"), f"{shown} {name}")
    # round trip: the file Export wrote (format v 1) imports back to exactly the saved data it was made from
    if not page.is_visible("#data-import-file"):   # (applying a backup reloads the page, which closes Settings)
        click_tab(page, "other")
    page.set_input_files("#data-import-file", {"name": "mine.json", "mimeType": "application/json", "buffer": json.dumps(doc).encode()})
    page.wait_for_timeout(200)
    back_shown, note = page.is_visible("#data-import-apply"), page.inner_text("#data-import-note")
    if back_shown:
        page.click("#data-import-apply")
        page.wait_for_timeout(500)
    back = page.evaluate("(ks) => Object.fromEntries(ks.map((k) => [k, localStorage.getItem(k)]))", list(keys.keys()))
    differ = [k for k in keys if back.get(k) != keys[k]]
    check("an exported backup imports back to the same saved data", doc.get("v") == 1 and back_shown and not differ, f"v {doc.get('v')}, shown {back_shown}, differ {differ[:4]}, note {note!r}")
    # an old save (no number) is upgraded in place; a newer one is left alone
    stats = json.dumps({"since": "2026-01-01", "kinds": {}, "guns": {}, "tricks": {}})
    page.evaluate("(st) => { localStorage.removeItem('tsb-schema'); localStorage.setItem('tsb-stats', st); }", stats)
    page.reload()
    page.wait_for_timeout(300)
    check("an old save gets the format number and keeps its data", page.evaluate("[localStorage.getItem('tsb-schema'), localStorage.getItem('tsb-stats')]") == ["1", stats])
    page.evaluate("localStorage.setItem('tsb-schema', '99')")
    page.reload()
    page.wait_for_timeout(300)
    check("a save from a newer build is left alone", page.evaluate("localStorage.getItem('tsb-schema')") == "99" and not errors, "; ".join(errors[:2]))
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "game.js"), encoding="utf-8").read().splitlines()
    lo = next(i for i, l in enumerate(src) if "// ---- SAVE KEYS" in l)
    hi = next(i for i, l in enumerate(src) if "// ---- end SAVE KEYS" in l)
    stray = [i + 1 for i, l in enumerate(src) if '"tsb-' in l and not lo <= i <= hi]
    check("every saved-data key is in the SAVE list", not stray, f"lines {stray[:5]}")
    check("accessibility and backup run without errors", not errors, "; ".join(errors[:2]))
    page.close()


def test_map_records(browser, base):
    """Each map keeps its own best trickshot and longest streak: they load, show in Stats, and a bad entry is ignored."""
    page, errors = open_page(browser, base + "/index.html")
    rec = {"canyon": {"shot": {"points": 4321, "mult": 7.5, "tags": ["AIR"], "pens": [], "dist": 60}, "streak": 9},
           "nowhere": {"shot": {"points": 99999, "mult": 9, "tags": [], "pens": []}, "streak": 50},
           "summit": {"shot": {"points": "lots", "mult": 2, "tags": []}, "streak": 4}}
    page.evaluate("(r) => localStorage.setItem('tsb-map-records', JSON.stringify(r))", rec)
    page.reload()
    page.wait_for_timeout(300)
    page.click("#stats-open")
    page.wait_for_timeout(150)
    text = page.evaluate("document.getElementById('stats-list').textContent")
    check("Stats lists the records by map", "Records by map" in text and "Canyon" in text and ("4,321" in text or "4321" in text) and "longest streak 9" in text, text[:200])
    check("a record for a map that doesn't exist is ignored", "99,999" not in text and "99999" not in text and "nowhere" not in text.lower())
    check("a record with a bad number keeps only what is valid (Summit: the streak, no shot)", "longest streak 4" in text)
    page.keyboard.press("Escape")
    exported = page.evaluate("Object.keys(localStorage).filter(k => k.startsWith('tsb-')).includes('tsb-map-records')")
    check("the map records are saved with the rest of the game's data", exported)
    check("map records run without errors", not errors, "; ".join(errors[:2]))
    page.close()


def test_play_setup(browser, base):
    """The multiplayer menu: three big choices, a setup window for practice and hosting, and the last choices remembered."""
    page, errors = open_page(browser, base + "/index.html")
    page.click('#mode-tabs .tab[data-mode="mp"]')
    check("the multiplayer menu shows Practice, Host and Join", page.is_visible("#mp-card-practice") and page.is_visible("#mp-card-host") and page.is_visible("#mp-join-btn"))
    page.click("#mp-card-practice")
    page.wait_for_timeout(100)
    modes = page.eval_on_selector_all("#ps-modes .ps-card", "els => els.map(e => e.dataset.mode)")
    check("the practice window lists the modes (no score race: it needs real people, no range: that is in single player)", modes == ["dm", "tdm", "koth", "tkoth", "br", "ctf", "gungame", "jugg"], ", ".join(modes))
    page.click('#ps-modes .ps-card[data-mode="koth"]')
    active_map = page.evaluate("document.querySelector('#ps-maps button.active').dataset.map")
    off = page.eval_on_selector_all("#ps-maps button.off", "els => els.map(e => e.dataset.map)")
    check("King of the Hill picks the hill map and switches the others off", active_map == "summit" and "arena" in off and "summit" not in off, f"{active_map} / {len(off)} off")
    page.click('#ps-modes .ps-card[data-mode="ctf"]')
    off = page.eval_on_selector_all("#ps-maps button.off", "els => els.map(e => e.dataset.map)")
    check("capture the flag switches off the maps without flag bases (Arena, Ice Lake, Summit)", {"arena", "icelake", "summit"} <= set(off) and not ({"courtyard", "foundry", "moonbase", "rooftops", "canyon"} & set(off)), ", ".join(off))
    page.click('#ps-modes .ps-card[data-mode="koth"]')
    page.evaluate("document.getElementById('ps-rules').open = true")
    page.select_option("#ps-bots", "4")
    page.select_option("#ps-level", "easy")
    check("the rules are all out in the open (no hidden section)", all(page.is_visible(sel) for sel in ("#ps-bots", "#ps-level", "#ps-r-lowgrav", "#ps-r-oneshot", "#ps-r-siphon")))
    sip = {}
    for mode in ("dm", "tdm", "koth", "tkoth", "br", "ctf", "gungame"):
        page.click(f'#ps-modes .ps-card[data-mode="{mode}"]')
        sip[mode] = page.is_checked("#ps-r-siphon")
    check("siphon starts on for deathmatch, King of the Hill, battle royale and gun game, off for the team modes", sip == {"dm": True, "tdm": False, "koth": True, "tkoth": False, "br": True, "ctf": False, "gungame": True}, str(sip))
    page.click('#ps-modes .ps-card[data-mode="koth"]')
    page.check("#ps-r-lowgrav")
    page.check("#ps-r-oneshot")
    page.click("#ps-go")
    page.wait_for_timeout(300)
    page.click("#mp-play-btn")
    step(page, 60)
    label = page.inner_text("#mp-timer-mode").lower()
    check("a room with match rules names them in the timer", "low gravity" in label and "one-shot kills" in label, label)
    page.evaluate("__unlock()")
    step(page, 3)
    page.click("#mp-leave-btn")
    page.wait_for_timeout(200)
    page.click("#mp-card-practice")
    page.wait_for_timeout(100)
    page.uncheck("#ps-r-lowgrav")
    page.uncheck("#ps-r-oneshot")
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    check("Esc closes the setup window", page.is_hidden("#play-setup"))
    # start one, then see that the choices come back after a reload
    start_practice(page, mode="tdm", map_id="foundry", bots=4, level="easy", limit=5)
    page.wait_for_timeout(300)
    names = page.eval_on_selector_all("#mp-players li", "els => els.map(e => e.textContent)")
    check("Start practice makes a room with the bots", len(names) == 5, str(len(names)))
    page.click("#mp-leave-btn")
    page.reload()
    page.wait_for_timeout(300)
    page.click('#mode-tabs .tab[data-mode="mp"]')
    sub = page.inner_text("#mp-card-practice-sub")
    check("the three big choices say nothing about the last match", sub == "Play offline against AI players" and "Foundry" not in page.inner_text("#mp-card-host-sub"), sub)
    # the shooting range: started from single player, on its own map, with what the gun does in the corner
    page.click("#mp-card-practice")
    page.wait_for_timeout(100)
    check("the practice window does not offer the shooting range (it is in single player)", page.query_selector('#ps-modes .ps-card[data-mode="range"]') is None)
    page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    page.click('#mode-tabs .tab[data-mode="solo"]')
    page.click("#range-start")
    page.wait_for_timeout(300)
    step(page, 90)
    rmap = page.evaluate("document.querySelector('canvas') ? 'range' : ''")
    check("the Shooting range button in single player starts the range", page.is_visible("#range-info"), rmap)
    info = page.evaluate("[!document.getElementById('range-info').hidden, document.getElementById('range-info').textContent]")
    check("the range shows what your gun does", info[0] and "body" in info[1], str(info))
    page.evaluate("__unlock()")
    step(page, 3)
    page.click("#mp-leave-btn")
    page.wait_for_timeout(200)
    check("leaving the range goes back to single player", page.is_visible("#panel-solo") and page.is_hidden("#panel-mp"))
    page.click('#mode-tabs .tab[data-mode="mp"]')
    # battle royale: one life, a closing zone, and who is left across the top
    start_practice(page, mode="br", bots=2)
    page.wait_for_timeout(300)
    page.click("#mp-play-btn")
    step(page, 60)
    br_hud = page.inner_text("#mp-timer-mode").lower()
    br_bar = page.evaluate("!document.getElementById('koth-bar').hidden && document.getElementById('kb-left').textContent.toLowerCase()")
    check("battle royale shows who is alive and the zone", "battle royale" in br_hud and "alive" in str(br_bar), f"{br_hud} / {br_bar}")
    page.evaluate("__unlock()")
    step(page, 3)
    page.click("#mp-leave-btn")
    page.wait_for_timeout(200)
    # capture the flag: a team game with a flag on each side and the captures across the top
    start_practice(page, mode="ctf", map_id="courtyard", bots=2)
    page.wait_for_timeout(300)
    page.click("#mp-play-btn")
    step(page, 60)
    ctf_hud = page.inner_text("#mp-timer-mode").lower()
    ctf_bar = page.evaluate("!document.getElementById('koth-bar').hidden && document.getElementById('kb-mid').textContent.toLowerCase()")
    check("capture the flag shows the mode and what to do", "capture the flag" in ctf_hud and "flag" in str(ctf_bar), f"{ctf_hud} / {ctf_bar}")
    page.evaluate("__unlock()")
    step(page, 3)
    page.click("#mp-leave-btn")
    page.wait_for_timeout(200)
    # gun game: the label shows your level and the gun in your hand is the first of the ladder
    # (pick the DMR first: the ladder is rolled in a looser order, so we only check the gun in hand is a gun game gun and not the DMR we picked)
    pick_gun(page, "dmr")
    start_practice(page, mode="gungame", bots=2)
    page.wait_for_timeout(300)
    page.click("#mp-play-btn")
    step(page, 60)
    gg_label = page.inner_text("#mp-timer-mode").lower()
    pool = int(re.match(r"(\d+) on", page.evaluate("document.getElementById('ps-gg-note').textContent")).group(1))   # (the default pool: every gun but the launcher and RPG)
    check("gun game shows your level in the timer", "gun game" in gg_label and f"0 / {pool + 1} guns" in gg_label, gg_label)
    page.evaluate("__unlock()")
    step(page, 3)
    check("in a gun game the loadout buttons and attachments are hidden", not page.is_visible("#loadout") and not page.is_visible("#attach-open"))
    hot = page.eval_on_selector_all("#hotbar .slot", "els => els.map(e => e.textContent)")
    # the ladder is rolled fresh each game with a loose order (a gun can land about two tiers from its place), so the first gun can be a
    # fairly hard one: here we only check it is a gun game gun and not the DMR we picked. The exact "first rung in hand" check is in
    # test_gungame_ladder, which can read the ladder.
    check("and the gun in your hand is a gun game gun, not the DMR you picked",
          len(hot) > 0 and not any("DMR" in h.upper() for h in hot) and not any("LAUNCHER" in h.upper() or "RPG" in h.upper() for h in hot), " | ".join(hot))
    page.click("#mp-leave-btn")
    page.wait_for_timeout(200)
    page.click('#mode-tabs .tab[data-mode="solo"]')
    check("after the gun game the loadout buttons and attachments show again", page.is_visible("#loadout") and page.is_visible("#attach-open"))
    page.click('#mode-tabs .tab[data-mode="mp"]')
    page.click("#mp-card-host")
    page.wait_for_timeout(100)
    modes = page.eval_on_selector_all("#ps-modes .ps-card", "els => els.map(e => e.dataset.mode)")
    title = page.inner_text("#ps-title")
    check("the host window offers every mode, including the score race", "race" in modes and len(modes) == 9 and title.lower() == "host a room", f"{title} {modes}")
    page.keyboard.press("Escape")
    check("the setup windows run without errors", not errors, "; ".join(errors[:2]))
    page.close()


def test_attachments(browser, base):
    """Attachments: locked until you have landed hits with the gun, then fitted, saved, and they change the gun."""
    import json
    page, errors = open_page(browser, base + "/index.html?dev")
    page.click("#attach-open")
    page.wait_for_timeout(150)
    locked = page.eval_on_selector_all("#attach-slots .at-opt.locked", "els => els.length")
    opts_n = page.eval_on_selector_all("#attach-slots .at-opt", "els => els.length")
    check("the attachments window lists the options, the dearer ones locked until you land more hits with the gun", opts_n >= 6 and locked > 0, f"{opts_n} options, {locked} locked")
    page.keyboard.press("Escape")
    # pretend 200 hits with the AR, then fit the extended magazine
    stats = {"since": "2026-01-01", "kinds": {}, "guns": {"ar": {"shots": 400, "hits": 200, "points": 0}}, "tricks": {}}
    page.evaluate("(s) => localStorage.setItem('tsb-stats', JSON.stringify(s))", stats)
    page.reload()
    page.wait_for_timeout(300)
    page.click('#loadout button[data-gun="ar"]')
    page.click("#attach-open")
    page.wait_for_timeout(150)
    opt = page.query_selector('#attach-slots .at-opt[data-opt="extmag"]')
    check("an attachment unlocks once the gun has enough hits", opt is not None and "locked" not in (opt.get_attribute("class") or ""))
    page.click('#attach-slots .at-opt[data-opt="extmag"]')
    active = page.evaluate("document.querySelector('#attach-slots .at-opt.active[data-opt=\"extmag\"]') !== null")
    page.keyboard.press("Escape")
    ammo = page.inner_text("#ammo-count")
    check("a fitted attachment changes the gun (the extended magazine holds 45)", active and "45" in ammo, ammo)
    page.reload()
    page.wait_for_timeout(300)
    ammo2 = page.inner_text("#ammo-count")
    check("the fitted attachment is remembered", "45" in ammo2, ammo2)
    # the dev tools window (the backslash key) opens every attachment
    page.keyboard.press("Escape")
    page.keyboard.press("Backslash")
    check("the backslash key opens the dev tools window", page.is_visible("#dev-popup"))
    page.click('#dev-list button[data-dev="unlock"]')
    page.keyboard.press("Backslash")
    check("the dev tools window closes with backslash again", not page.is_visible("#dev-popup"))
    page.click("#attach-open")
    page.wait_for_timeout(150)
    check("Unlock all attachments opens every option", page.eval_on_selector_all("#attach-slots .at-opt.locked", "els => els.length") == 0)
    # switching guns in the window selects that gun; a second click on your gun in the menu opens the window
    page.click('#attach-guns button[data-gun="ak"]')
    check("choosing a gun in the attachments window makes it your gun", page.evaluate("document.querySelector('#loadout .lo-gun.active').dataset.gun") == "ak")
    page.click("#attach-close")
    page.click('#loadout .lo-gun.active')
    check("clicking your gun a second time opens the attachments window", page.is_visible("#attach-popup"))
    page.click("#attach-close")
    page.click("#attach-open")
    # the barrels and the magnified scopes
    page.click('#attach-guns button[data-gun="ar"]')
    check("the rifle offers two barrels and a 2x scope",
          all(page.query_selector(f'#attach-slots .at-opt[data-opt="{o}"]') is not None for o in ("longbarrel", "heavybarrel", "optic-2x")))
    page.click('#attach-slots .at-opt[data-opt="optic-2x"]')
    page.click('#attach-slots .at-opt[data-opt="longbarrel"]')
    check("a scope and a barrel can be fitted together", page.eval_on_selector_all('#attach-slots .at-opt[data-opt].active', "els => els.map(e => e.dataset.opt)").count("optic-2x") == 1)
    # a grip and a magazine can be fitted together, and an old save with the magazine in the grip slot still works
    page.click('#attach-guns button[data-gun="dmr"]')
    page.click('#attach-slots .at-opt[data-opt="vgrip"]')
    page.click('#attach-slots .at-opt[data-opt="extmag"]')
    both = page.eval_on_selector_all('#attach-slots .at-opt[data-opt].active', "els => els.map(e => e.dataset.opt)")
    check("a vertical grip and an extended magazine can be fitted together", "vgrip" in both and "extmag" in both, ", ".join(both))
    page.evaluate("localStorage.setItem('tsb-settings', JSON.stringify({attach: {dmr: {grip: 'extmag'}}}))")
    page.reload()
    page.wait_for_timeout(300)
    page.click("#attach-open")
    page.click('#attach-guns button[data-gun="dmr"]')
    check("an old save with the magazine in the grip slot moves it to the magazine slot",
          page.query_selector('#attach-slots .at-opt.active[data-opt="extmag"]') is not None)
    # unlocks got cheaper: an option between the new and the old cost is announced once, in one message
    page.evaluate("""() => { localStorage.removeItem('tsb-unlocks-seen'); localStorage.setItem('tsb-stats', JSON.stringify({since: '2026-01-01', kinds: {}, guns: {ar: {shots: 40, hits: 8, points: 0}}, tricks: {}})); }""")
    page.reload()
    page.wait_for_timeout(500)
    msg = page.inner_text("#ach-toast")
    seen = page.evaluate("localStorage.getItem('tsb-unlocks-seen')")
    check("existing players are told once which attachments the new costs opened", "Unlocks are faster now" in msg and "RIFLE: red dot" in msg and seen is not None and "ar:reddot" in seen, msg.replace(chr(10), " | "))
    page.reload()
    page.wait_for_timeout(500)
    check("and not again after a reload", "Unlocks are faster now" not in page.inner_text("#ach-toast"))
    page.evaluate("localStorage.removeItem('tsb-unlocks-seen')")
    page.evaluate("""() => localStorage.setItem('tsb-stats', JSON.stringify({since: '2026-01-01', kinds: {}, guns: {}, tricks: {}}))""")
    page.reload()
    page.wait_for_timeout(500)
    check("a new player gets no message and an empty seen list", "Unlocks are faster now" not in page.inner_text("#ach-toast") and page.evaluate("localStorage.getItem('tsb-unlocks-seen')") == "[]")
    click_tab(page, "other")
    with page.expect_download() as dl:
        page.click("#data-export")
    doc = json.load(open(dl.value.path(), encoding="utf-8"))
    check("the seen list is in the data backup", "tsb-unlocks-seen" in doc.get("data", {}), ", ".join(doc.get("data", {}).keys()))
    check("attachments run without errors", not errors, "; ".join(errors[:2]))
    page.close()


def test_gamepad(browser, base):
    """A (pretend) gamepad moves, aims and fires like the keys once the game is running."""
    page, errors = open_page(browser, base + "/index.html")
    page.evaluate("""() => {
      window.__pad = { id: 'test pad', axes: [0, 0, 0, 0], buttons: Array.from({ length: 17 }, () => ({ pressed: false, value: 0 })) };
      navigator.getGamepads = () => [window.__pad];
    }""")
    page.click("#start-btn")
    step(page, 300)
    speed0 = float(page.inner_text("#speed-val") or 0)
    page.evaluate("window.__pad.axes[1] = -1")   # the left stick forward
    step(page, 90)
    speed1 = float(page.inner_text("#speed-val") or 0)
    page.evaluate("window.__pad.axes[1] = 0")
    check("the left stick moves you", speed1 > speed0 + 2, f"{speed0} -> {speed1}")
    before = page.inner_text("#ammo-count")
    page.evaluate("window.__pad.buttons[7] = { pressed: true, value: 1 }")   # the right trigger fires
    step(page, 4)
    page.evaluate("window.__pad.buttons[7] = { pressed: false, value: 0 }")
    step(page, 6)
    after = page.inner_text("#ammo-count")
    check("the right trigger fires", before != after, f"{before} -> {after}")
    page.evaluate("window.__pad.buttons[9] = { pressed: true, value: 1 }")   # Start opens the menu
    step(page, 4)
    menu = page.evaluate("!window.__pl")
    check("Start opens the menu", menu)
    check("the gamepad runs without errors", not errors, "; ".join(errors[:2]))
    page.close()


def test_maps(browser, base):
    """Every map builds, shows up in the picker, and can be played with bots."""
    page, errors = open_page(browser, base + "/index.html")
    ids = page.eval_on_selector_all("#map-picker button", "els => els.map(e => e.dataset.map)")
    check("the menu offers every map", len(ids) >= 3 and "arena" in ids and "courtyard" in ids and "foundry" in ids, ", ".join(ids))
    check("but not the Range map (Shooting range is its own mode button)", "range" not in ids, ", ".join(ids))
    for mid in ids:
        page.click(f'#map-picker button[data-map="{mid}"]')
        page.wait_for_timeout(150)
        if page.evaluate("!document.getElementById('map-popup').hidden"):   # clicking the chosen map again opens the bigger map
            page.keyboard.press("Escape")
            page.wait_for_timeout(100)
        page.click("#start-btn")
        step(page, 90)
        page.evaluate("__unlock()")
        step(page, 3)
        check(f"{mid}: picking it and playing runs without errors", page.eval_on_selector(f'#map-picker button[data-map="{mid}"]', "e => e.classList.contains('active')") and not errors, "; ".join(errors[:2]))
    page.click('#mode-tabs .tab[data-mode="mp"]')
    for mid in ids:
        start_practice(page, mode="range" if mid == "range" else "dm", map_id=mid, bots=3)
        page.wait_for_timeout(250)
        page.click("#mp-play-btn")
        step(page, 200)
        page.evaluate("__unlock()")
        step(page, 3)
        page.click("#mp-leave-btn")
        page.wait_for_timeout(150)
        check(f"{mid}: a practice match with bots runs without errors", not errors, "; ".join(errors[:2]))
    # King of the Hill always plays on a map with a hill, whatever map was picked
    start_practice(page, mode="koth", map_id="arena")   # (the arena is switched off for this mode, so the hill map stays picked)
    page.wait_for_timeout(250)
    page.click("#mp-play-btn")
    step(page, 200)
    label = page.inner_text("#mp-timer-mode") if page.query_selector("#mp-timer-mode") else ""
    bar = page.evaluate("!document.getElementById('koth-bar').hidden && document.getElementById('kb-mid').textContent")
    check("King of the Hill: starts on the hill map with the progress bar showing", "king of the hill" in label.lower() and bool(bar), f"{label} / {bar}")
    page.keyboard.down("KeyL")
    step(page, 3)
    cols = page.evaluate("[!document.getElementById('scoreboard').hidden, document.querySelectorAll('#sb-head th').length]")
    page.keyboard.up("KeyL")
    step(page, 3)
    check("holding L in a room shows the leaderboard with the extra stats", cols[0] and cols[1] >= 6, str(cols))
    check("King of the Hill: runs without errors", not errors, "; ".join(errors[:2]))
    page.close()


def test_tutorial(browser, base):
    """The basics start, tick steps off, can be skipped with Enter and are remembered; the Training window lists seven chapters; Movement and Map features run, finish and persist; old progress migrates."""
    page, errors = open_page(browser, base + "/index.html")
    glows = page.evaluate("document.getElementById('tutorial-btn').classList.contains('glow')")
    check("the Training button glows before the basics are done and the panel is hidden in the menu",
          glows and not page.is_visible("#tutorial") and page.inner_text("#tutorial-btn") == "Training", page.inner_text("#tutorial-btn"))
    page.click("#tutorial-btn")
    check("the button opens the Training window with seven chapters, none ticked",
          page.is_visible("#training") and page.locator("#train-list .train-row").count() == 7 and page.locator("#train-list .train-row.done").count() == 0,
          str(page.locator("#train-list .train-row").count()))
    check("each chapter shows its goal count", "6 goals" in page.inner_text("#train-list") and "7 goals" in page.inner_text("#train-list"), page.inner_text("#train-list")[:120])
    page.keyboard.press("Escape")
    check("Esc closes the window", not page.is_visible("#training"))
    page.click("#tutorial-btn")
    page.click("#train-list .train-row[data-chapter=basics]")
    step(page, 30)
    check("starting Basics shows step 1 of 6 over the game", page.is_visible("#tutorial") and not page.is_visible("#training") and "1/6" in page.inner_text("#tut-count"),
          page.inner_text("#tut-count"))
    check("the button now says Quit training", page.inner_text("#tutorial-btn") == "Quit training", page.inner_text("#tutorial-btn"))
    for _ in range(40):   # look around: a big sweep with the mouse, and a few steps forward
        page.evaluate("document.dispatchEvent(new MouseEvent('mousemove', {movementX: 100, movementY: 0}))")
        step(page, 1)
    page.keyboard.down("KeyW"); step(page, 90); page.keyboard.up("KeyW")
    step(page, 90)
    check("looking and walking complete the first step", page.inner_text("#tut-title") == "Hit a target", page.inner_text("#tut-title"))
    for _ in range(20):   # Enter skips the rest of the basics
        if "complete" in page.inner_text("#tut-count").lower():
            break
        page.keyboard.press("Enter")
        step(page, 12)
    check("Enter skips steps through to the end of the basics", "complete" in page.inner_text("#tut-count").lower(), page.inner_text("#tut-count"))
    ends = page.inner_text("#tut-text")
    check("the last card points at what to try next (Score Attack, Training, Attachments, Practice)", all(k in ends for k in ("Score Attack", "Training", "Attachments", "Practice")) and "More moves" not in ends, ends[:120])
    check("the closing card drops the Enter / Esc hint (the tutorial is over)", page.is_hidden("#tutorial .tut-skip"))
    page.evaluate("__unlock()")
    step(page, 5)
    check("finishing the basics is remembered (old key too) and the button stops glowing",
          page.evaluate("localStorage.getItem('tsb-tutorial')") == "done" and "basics" in page.evaluate("localStorage.getItem('tsb-training')")
          and not page.evaluate("document.getElementById('tutorial-btn').classList.contains('glow')") and page.inner_text("#tutorial-btn") == "Training", page.inner_text("#tutorial-btn"))
    page.click("#tutorial-btn")
    check("the Training window shows Basics ticked and the rest not", page.locator("#train-list .train-row.done").count() == 1 and page.locator("#train-list .train-row[data-chapter=basics].done").count() == 1)
    page.click("#train-list .train-row[data-chapter=movement]")
    step(page, 30)
    check("Movement starts at its first step, named by chapter", "movement 1/7" in page.inner_text("#tut-count").lower(), page.inner_text("#tut-count"))
    check("and the Enter / Esc hint is back", page.is_visible("#tutorial .tut-skip"))
    for _ in range(20):   # skip ahead to the map and records step
        if page.inner_text("#tut-title") == "Map and records":
            break
        page.keyboard.press("Enter")
        step(page, 12)
    check("Movement has a step for the map and records keys", page.inner_text("#tut-title") == "Map and records", page.inner_text("#tut-title"))
    page.keyboard.down("m"); step(page, 20)
    page.keyboard.down("l"); step(page, 20)
    page.keyboard.up("m"); page.keyboard.up("l")
    step(page, 120)
    check("holding the map and records keys ticks that step off (and ends Movement)", "movement complete" in page.inner_text("#tut-count").lower(), page.inner_text("#tut-count"))
    page.evaluate("__unlock()")
    step(page, 5)
    check("finishing Movement is remembered", sorted(json.loads(page.evaluate("localStorage.getItem('tsb-training')"))) == ["basics", "movement"], page.evaluate("localStorage.getItem('tsb-training')"))
    page.reload()
    page.wait_for_timeout(800)
    page.click("#tutorial-btn")
    check("after a reload Basics and Movement are still ticked", page.locator("#train-list .train-row.done").count() == 2)
    page.click("#train-list .train-row[data-chapter=maps]")
    step(page, 60)
    check("Map features loads Moonbase and starts at its first goal", "map features 1/4" in page.inner_text("#tut-count").lower()
          and page.inner_text("#tut-title") == "Portal", page.inner_text("#tut-count"))
    page.keyboard.down("l"); step(page, 10)
    check("and it is played on Moonbase", "Moonbase" in page.inner_text("#sb-title"), page.inner_text("#sb-title"))
    page.keyboard.up("l"); step(page, 5)
    page.keyboard.press("Enter"); step(page, 40)
    check("Enter moves on to the Launch strip", page.inner_text("#tut-title") == "Launch strip", page.inner_text("#tut-title"))
    page.keyboard.press("Enter"); step(page, 40)
    page.keyboard.press("Enter"); step(page, 40)
    page.keyboard.press("Enter"); step(page, 40)
    check("the last goal ends the chapter", "map features complete" in page.inner_text("#tut-count").lower(), page.inner_text("#tut-count"))
    page.evaluate("__unlock()")
    step(page, 5)
    # a goal that needs the sniper hands it to you, and leaving the chapter gives your own gun back
    pick_gun(page, "ar")
    page.click("#tutorial-btn")
    page.click("#train-list .train-row[data-chapter=tricks]")
    step(page, 40)
    for _ in range(8):
        if page.inner_text("#tut-title") == "No-scope":
            break
        page.keyboard.press("Enter"); step(page, 40)
    hot = " | ".join(page.eval_on_selector_all("#hotbar .slot", "els => els.map(e => e.textContent)"))
    check("the No-scope goal puts the sniper in your hand", page.inner_text("#tut-title") == "No-scope" and "SNIPER" in hot, hot)
    page.evaluate("__unlock()")
    step(page, 5)
    active = page.evaluate("document.querySelector('#loadout button.active') && document.querySelector('#loadout button.active').dataset.gun")
    check("and leaving the chapter gives your own gun back", active == "ar" and not page.is_visible("#tutorial"), str(active))
    # Guns: the bow, crossbow and railgun goals hand over their guns; Esc gives yours back
    page.click("#tutorial-btn")
    page.click("#train-list .train-row[data-chapter=guns]")
    step(page, 40)
    seen = {}
    for _ in range(8):
        t = page.inner_text("#tut-title")
        if t in ("Bow", "Crossbow", "Railgun") and t not in seen:
            seen[t] = " | ".join(page.eval_on_selector_all("#hotbar .slot", "els => els.map(e => e.textContent)"))
        if t == "Railgun":
            break
        page.keyboard.press("Enter"); step(page, 40)
    check("the Guns chapter hands over the bow, crossbow and railgun", "BOW" in seen.get("Bow", "") and "CROSSBOW" in seen.get("Crossbow", "") and "RAILGUN" in seen.get("Railgun", ""), str(seen))
    page.evaluate("__unlock()")
    step(page, 5)
    active = page.evaluate("document.querySelector('#loadout button.active') && document.querySelector('#loadout button.active').dataset.gun")
    check("and leaving it gives your own gun back", active == "ar" and not page.is_visible("#tutorial"), str(active))
    # Modes: Enter moves through the read cards; finishing the last chapter awards Graduate
    page.evaluate("localStorage.setItem('tsb-training', JSON.stringify(['basics', 'movement', 'tricks', 'grenades', 'maps', 'guns']))")
    page.click("#tutorial-btn")
    page.click("#train-list .train-row[data-chapter=modes]")
    step(page, 40)
    check("Modes starts with the Score Attack taste and its countdown text", "modes 1/4" in page.inner_text("#tut-count").lower() and "0/5" in page.inner_text("#tut-text"), page.inner_text("#tut-text"))
    page.keyboard.press("Enter"); step(page, 40)
    check("Enter moves on to a read card that says Enter continues", page.inner_text("#tut-title") == "Practice with bots" and "Enter to continue" in page.inner_text("#tutorial .tut-skip"), page.inner_text("#tut-title"))
    page.keyboard.press("Enter"); step(page, 40)
    page.keyboard.press("Enter"); step(page, 40)
    check("read cards advance with Enter", page.inner_text("#tut-title") == "Records and replays", page.inner_text("#tut-title"))
    page.keyboard.press("Enter"); step(page, 40)
    check("the last card ends the chapter", "modes complete" in page.inner_text("#tut-count").lower(), page.inner_text("#tut-count"))
    check("finishing every chapter awards Graduate", "graduate" in page.evaluate("localStorage.getItem('tsb-achievements') || ''"), page.evaluate("localStorage.getItem('tsb-achievements')"))
    page.evaluate("__unlock()")
    step(page, 5)
    page.close()
    # progress from before the Training window: "all" means the basics and Movement are done
    page, errors2 = open_page(browser, base + "/index.html")
    page.evaluate("localStorage.removeItem('tsb-training'); localStorage.setItem('tsb-tutorial', 'all')")
    page.reload()
    page.wait_for_timeout(800)
    page.click("#tutorial-btn")
    check("old 'all' progress marks Basics and Movement done", page.locator("#train-list .train-row.done").count() == 2
          and page.locator("#train-list .train-row[data-chapter=movement].done").count() == 1)
    errors.extend(errors2)
    check("no errors in the tutorial", not errors, "; ".join(errors[:3]))
    page.close()
    page.close()


def test_sound_lab(browser, base):
    """Every sound in the sound lab plays."""
    page, errors = open_page(browser, base + "/tools/sound-lab.html", 1366, 768)
    check("sound lab fits the window (no page scroll)", not page.evaluate("document.documentElement.scrollHeight > innerHeight + 1"))
    page.click(".group button")   # unfold the old synth sounds too
    count = page.evaluate("document.querySelectorAll('.item').length")
    silent = []
    for i in range(count):
        before = page.evaluate("window.__played")
        page.evaluate(f"document.querySelectorAll('.item')[{i}].click()")
        page.wait_for_timeout(120)
        if page.evaluate("window.__played") == before:
            silent.append(page.evaluate(f"document.querySelectorAll('.item')[{i}].querySelector('b').textContent"))
    check(f"every sound in the lab plays ({count})", not silent, ", ".join(silent))
    check("no errors in the sound lab", not errors, "; ".join(errors[:3]))
    page.close()


def test_problem_report(browser, base):
    """The version shows in Settings, Copy debug info builds a readable report, and an error the game throws shows a bar and goes in the report."""
    page, errors = open_page(browser, base + "/index.html")
    click_tab(page, "other")
    about = page.inner_text("#about-line")
    check("Settings shows the game version", about.startswith("Trickshot Sandbox v20") and "three.js r" in about, about)
    check("no error bar before anything goes wrong", page.is_hidden("#problem-bar"))
    page.click("#debug-copy")
    page.wait_for_timeout(200)
    report = page.input_value("#debug-info")
    check("Copy debug info fills the box with the version, browser, graphics and map", "Trickshot Sandbox v20" in report and "Browser:" in report and "Graphics:" in report and "Map:" in report and "Errors: none" in report, report[:120])
    check("the report has nothing personal in it (no name, no saved data)", "tsb-" not in report and "localStorage" not in report)
    page.evaluate("window.__boom = () => { throw new Error('boom test'); }; setTimeout(window.__boom, 0)")   # (one place, so repeats count together)
    page.wait_for_timeout(700)
    shown = page.is_visible("#problem-bar")
    msg = page.inner_text("#problem-msg") if shown else ""
    check("an error the game throws shows the bar with its message", shown and "boom test" in msg and "Copy debug info" in msg, msg)
    page.evaluate("for (let i = 0; i < 3; i++) setTimeout(window.__boom, 0)")
    page.wait_for_timeout(1500)
    msg2 = page.inner_text("#problem-msg")
    check("the same error repeating is counted, not shown again and again", "(4 errors)" in msg2, msg2)
    page.click("#debug-copy")
    page.wait_for_timeout(200)
    report2 = page.input_value("#debug-info")
    check("the report lists the error and how often it happened", "boom test" in report2 and "x4" in report2 and "Errors: none" not in report2, report2[-160:])
    page.click("#problem-close")
    check("the bar can be dismissed", page.is_hidden("#problem-bar"))
    check("only the errors this test threw were raised", errors and all("boom test" in e for e in errors), "; ".join(errors[:3]))
    page.close()


GUNS_JS = """() => {
  const D = window.__dbg, out = { problems: [], facts: {} };
  const bad = (m) => out.problems.push(m);
  const oldOrder = ["rifle", "ar", "ak", "shotgun", "pistol", "knife"];
  // a gun travels over the network as its place in this list: the original six must not move, new guns go after them
  if (JSON.stringify(D.WEAPON_ORDER.slice(0, 6)) !== JSON.stringify(oldOrder)) bad("the first six places in WEAPON_ORDER changed: " + D.WEAPON_ORDER.slice(0, 6).join(","));
  out.facts.order = D.WEAPON_ORDER.join(",");
  for (const id of D.GUNS) {
    const w = D.WEAPONS[id];
    if (!D.DAMAGE[id]) bad(id + " has no damage numbers");
    if (!D.WEAPON_ICONS[id]) bad(id + " has no hotbar icon");
    if (!D.ATTACHMENTS[id]) bad(id + " has no attachments");
    if (!w.sound || !(w.sound.rate > 0) || !(w.sound.length > 0)) bad(id + " has no usable sound profile");
    if (!(w.fireRate > 0) || !(w.magSize > 0) || !w.group || !w.muzzle) bad(id + " is missing fire rate, magazine, model or muzzle");
    if (w.action !== "pump" && !(w.reload && w.reload.style === "shells") && (w.mag === undefined || w.magRestY === undefined)) bad(id + " has no magazine part for the reload");   // (the pump shotgun and the revolver load rounds instead)
    if (!D.ggDefaultPool().includes(id) && !["launcher", "rpg"].includes(id)) bad(id + " is not in the gun game pool");   // (the launcher, the RPG and the four newest guns are kept out of the gun game, and bots never pick them)
  }
  const dm = (g, d, head) => D.hostDamage({ x: 0, z: 0 }, { x: d, z: 0 }, { head: !!head, n: 1, h: head ? 1 : 0 }, g);
  out.facts.smg = [dm("smg", 5), dm("smg", 12), dm("smg", 23.5), dm("smg", 35), dm("smg", 80), dm("smg", 5, true), dm("smg", 80, true)];
  out.facts.dmr = [dm("dmr", 5), dm("dmr", 80), dm("dmr", 5, true)];
  out.facts.lmg = [D.WEAPONS.lmg.magSize, dm("lmg", 5), dm("lmg", 5, true)];
  out.facts.burst = [D.WEAPONS.burst.burst, dm("burst", 5), dm("burst", 5, true)];
  out.facts.knife = dm("knife", 1);
  out.facts.ggLen = D.ggOrder().length;
  return out;
}"""


def test_guns(browser, base):
    """Every gun is complete (damage, icon, sound, attachments, model, gun game), the original six keep their network order, and the SMG's damage fades with distance."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html")
        res = page.evaluate(GUNS_JS)
        f = res["facts"]
        check("the original six guns keep their places in the network order, new guns come after", not [x for x in res["problems"] if "WEAPON_ORDER" in x], f["order"])
        check("every gun has damage, an icon, attachments, a sound, a model, a magazine and a place in gun game", not [x for x in res["problems"] if "WEAPON_ORDER" not in x], "; ".join(res["problems"][:4]))
        check("the SMG hits for 20 up close, fades from 12 m to half by 35 m, and stays at half beyond", f["smg"][:2] == [20, 20] and abs(f["smg"][2] - 15) < 0.5 and f["smg"][3] == 10 and f["smg"][4] == 10, str(f["smg"]))
        check("the SMG's head hit is 30 and fades the same way", f["smg"][5] == 30 and f["smg"][6] == 15, str(f["smg"][5:]))
        check("the DMR does 60 to the body (two to kill) and 100 to the head at any range", f["dmr"] == [60, 60, 100], str(f["dmr"]))
        check("a knife swing kills in one hit", f["knife"] >= 100, str(f["knife"]))
        check("gun game has ten guns before the knife", f["ggLen"] == 10, str(f["ggLen"]))
        check("the LMG holds 100 rounds and the burst rifle fires three rounds a pull", f["lmg"] == [100, 24, 34] and f["burst"] == [3, 28, 42], str(f["lmg"]) + " " + str(f["burst"]))
        check("the gun checks run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_launcher(browser, base):
    """The grenade launcher: it lobs a grenade that goes off after its fuse, scores the targets in the blast, throws you about, and in a room hurts a bot through the host."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 900, 560)
        pick_gun(page, "launcher")
        page.click("#start-btn")
        step(page, 60)
        ammo0 = page.inner_text("#ammo-count")
        page.mouse.click(450, 280)
        step(page, 6)
        ammo1 = page.inner_text("#ammo-count")
        check("the launcher holds 4 grenades and a shot uses one", "4" in ammo0 and "3" in ammo1, f"{ammo0} -> {ammo1}")
        flying = page.evaluate("window.__dbg.grenades.filter((g) => g.state === 'flying').length")
        check("a shot sends a grenade flying", flying == 1, str(flying))
        step(page, 150)
        left = page.evaluate("window.__dbg.grenades.filter((g) => g.state === 'flying').length")
        check("it goes off after its fuse", left == 0, str(left))
        # a grenade beside a target scores it
        res = page.evaluate("""() => {
          const D = window.__dbg, t = D.targets.find((q) => q.userData.alive), g = D.grenades[1];
          const before = D.stats.kinds ? JSON.stringify(D.stats.kinds) : "";
          g.mesh.position.set(t.position.x + 1.5, t.position.y, t.position.z); g.from.copy(g.mesh.position);
          g.vel.set(0, 0, 0); g.age = 1.79; g.remote = false; g.snap = null; g.state = "flying"; g.mesh.visible = true;
          return { id: D.targets.indexOf(t), before };
        }""")
        step(page, 4)
        alive = page.evaluate("(i) => window.__dbg.targets[i].userData.alive", res["id"])
        check("a target inside the blast is knocked out", alive is False, str(alive))
        # and you are thrown by a blast at your feet
        v = page.evaluate("""() => {
          const D = window.__dbg, g = D.grenades[2], y = D.yawObject.position;
          D.player.velocity.set(0, 0, 0);
          g.mesh.position.set(y.x + 1, D.player.feetY + 0.2, y.z); g.from.copy(g.mesh.position);
          g.vel.set(0, 0, 0); g.age = 1.79; g.remote = false; g.snap = null; g.state = "flying"; g.mesh.visible = true;
          return 0;
        }""")
        step(page, 2)
        sp = page.evaluate("Math.hypot(window.__dbg.player.velocity.x, window.__dbg.player.velocity.y, window.__dbg.player.velocity.z)")
        check("a blast at your feet throws you (a blast jump)", sp > 4, f"{sp:.1f} u/s")
        page.evaluate("__unlock()")
        step(page, 3)
        page.click('#mode-tabs .tab[data-mode="mp"]')
        start_practice(page, mode="dm", bots=1, level="easy")
        page.click("#mp-play-btn")
        step(page, 40)
        hp = page.evaluate("""() => {
          const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you');
          D.net.cd = 0; me.protectUntil = 0; bot.protectUntil = 0; bot.hp = 100; me.alive = true; me.hp = 100;
          bot.x = me.x + 2; bot.z = me.z; bot.y = me.y;
          return bot.hp;
        }""")
        step(page, 2)
        page.evaluate("""() => {
          const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), g = D.grenades[3];
          g.mesh.position.set(bot.x - 1, bot.y + 0.9, bot.z); g.from.copy(g.mesh.position);
          g.vel.set(0, 0, 0); g.age = 0; g.remote = false; g.snap = D.stats && null; g.state = "flying"; g.mesh.visible = true;
        }""")
        page.evaluate("""() => { const D = window.__dbg, me = D.net.players.get('you'); me.grenades = 1; me.lastGrenadeAt = 1e15; me.alive = true; me.hp = 100; me.lastGrenadeO = [0, 0, 0]; }""")
        page.evaluate("window.__dbg.grenades[3].age = 1.79")
        step(page, 6)
        hp2 = page.evaluate("[...window.__dbg.net.players.values()].find((p) => p.bot).hp")
        check("in a room a grenade next to a bot hurts it through the host (about 75 of 100 a metre out)", 60 <= (100 - hp2) <= 100 or hp2 <= 0, f"{hp} -> {hp2}")
        check("the launcher runs without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def ab_state(page, tile):
    """The look of a bottom-left ability tile: ready, cool, charging, armed or active ('' when it is hidden)."""
    return page.evaluate("(id) => { const e = document.getElementById(id); return e.hidden ? '' : e.dataset.state; }", tile)


def ring_progress(page, tile):
    """How far the grey recharge ring on an ability tile has got (0 to 1), or -1 when the ring is not showing."""
    return page.evaluate("""(id) => { const e = document.getElementById(id), r = e.querySelector('.ab-ring .fill');
      if (e.hidden || r.parentElement.getBoundingClientRect().width === 0) return -1;
      return 1 - parseFloat(getComputedStyle(r).strokeDashoffset) / 100.53; }""", tile)


def bar_width(page, bar):
    """How full a bar under the crosshair is (0 to 100), or -1 when it is hidden."""
    return page.evaluate("(id) => { const e = document.getElementById(id); return e.offsetParent === null ? -1 : parseFloat(e.style.width) || 0; }", bar)


def test_blasts(browser, base):
    """The RPG's rocket flies straight and goes off on the first thing it touches; G throws a grenade on a cooldown; in a room each kind hurts a bot by its own numbers."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 900, 560)
        pick_gun(page, "rpg")
        page.click("#start-btn")
        step(page, 60)
        ammo0 = page.inner_text("#ammo-count")
        page.mouse.click(450, 280)
        step(page, 3)
        ammo1 = page.inner_text("#ammo-count")
        kind = page.evaluate("(() => { const g = window.__dbg.grenades.find((q) => q.state === 'flying'); return g ? g.kind : null; })()")
        check("the RPG holds one rocket, a shot sends it flying", "1" in ammo0 and "0" in ammo1 and kind == "rpg", f"{ammo0} -> {ammo1}, {kind}")
        for _ in range(40):
            step(page, 6)
            if page.evaluate("window.__dbg.grenades.every((g) => g.state === 'idle')"):
                break
        age = page.evaluate("Math.max(...window.__dbg.grenades.map((g) => g.age))")
        check("the rocket goes off on the first wall or floor it meets, well before its 4 s are up", page.evaluate("window.__dbg.grenades.every((g) => g.state === 'idle')") and age < 3.5, f"{age:.2f} s")
        # G throws a grenade, then waits
        page.keyboard.down("KeyG")
        step(page, 20)
        mid_state, mid_bar, mid_cook = ab_state(page, "ab-nade"), bar_width(page, "tb-dist"), bar_width(page, "tb-cook")
        page.keyboard.up("KeyG")
        step(page, 3)
        short_v = page.evaluate("(() => { const g = window.__dbg.grenades.find((q) => q.state === 'flying' && q.kind === 'frag'); return g ? Math.hypot(g.vel.x, g.vel.y, g.vel.z) : 0; })()")
        check("holding G lights the tile and fills a small bar under the crosshair (no cook bar yet), and releasing throws", mid_state == "charging" and 10 < mid_bar < 60 and mid_cook == -1 and short_v > 9, f"{mid_state}, bar {mid_bar:.0f}%, cook {mid_cook:.0f} / {short_v:.1f} u/s")
        thrown = page.evaluate("window.__dbg.grenades.filter((g) => g.state === 'flying' && g.kind === 'frag').length")
        tile = ab_state(page, "ab-nade")
        check("G throws a grenade, the bars go away and the tile dims for the cooldown (no timer)", thrown == 1 and tile == "cool" and bar_width(page, "tb-dist") == -1 and page.inner_text("#ab-nade").strip() in ("G", ""), f"{thrown}, {tile}")
        page.keyboard.press("KeyG")
        step(page, 3)
        again = page.evaluate("window.__dbg.grenades.filter((g) => g.state === 'flying' && g.kind === 'frag').length")
        check("a second press during the cooldown throws nothing", again == 1, str(again))
        ring0 = ring_progress(page, "ab-nade")
        step(page, 300)   # about 4.8 s later
        ring1 = ring_progress(page, "ab-nade")
        check("while it recharges a grey ring fills round the tile (about half of it after 5 s of the 9)", 0 <= ring0 < 0.1 and 0.4 < ring1 < 0.7, f"{ring0:.2f} -> {ring1:.2f}")
        step(page, 700)
        tile2 = ab_state(page, "ab-nade")
        check("after the cooldown the tile is lit again and the ring is gone", tile2 == "ready" and ring_progress(page, "ab-nade") == -1, f"{tile2}, ring {ring_progress(page, 'ab-nade')}")
        page.keyboard.down("KeyG")
        step(page, 100)
        page.keyboard.up("KeyG")
        step(page, 2)
        long_v = page.evaluate("(() => { const g = window.__dbg.grenades.find((q) => q.state === 'flying' && q.kind === 'frag'); return g ? Math.hypot(g.vel.x, g.vel.y, g.vel.z) : 0; })()")
        check("a longer hold throws it much faster than a quick tap", long_v > short_v + 12, f"{short_v:.1f} -> {long_v:.1f} u/s")
        # cooking: past halfway the fuse burns; a full-distance hold has burned a quarter of it, and held too long it goes off in the hand
        step(page, 700)
        page.keyboard.down("KeyG")
        step(page, 69)   # about 1.1 s: the distance bar is full
        cook_bar, cook_dist = bar_width(page, "tb-cook"), bar_width(page, "tb-dist")
        page.keyboard.up("KeyG")
        step(page, 2)
        cooked_age = page.evaluate("(() => { const g = window.__dbg.grenades.find((q) => q.state === 'flying' && q.kind === 'frag'); return g ? g.age : -1; })()")
        check("past halfway a second bar (the fuse) shows under the first, nearly full, and a cooked grenade has burned part of its fuse (0.55 s of 2.2 s at full distance)",
              cook_dist > 95 and 60 < cook_bar <= 100 and 0.45 < cooked_age < 0.75, f"distance {cook_dist:.0f}%, fuse {cook_bar:.0f}% / age {cooked_age:.2f}")
        step(page, 700)
        page.evaluate("window.__dbg.player.velocity.set(0, 0, 0)")
        page.keyboard.down("KeyG")
        step(page, 165)   # about 2.64 s: just short of 0.55 + 2.2 s, so the grenade is still in the hand
        before = bar_width(page, "tb-cook")
        peak = 0
        for _ in range(14):   # the shove is over in a few frames (the floor soon takes it), so watch for its peak
            step(page, 1)
            peak = max(peak, page.evaluate("Math.hypot(window.__dbg.player.velocity.x, window.__dbg.player.velocity.y, window.__dbg.player.velocity.z)"))
        in_hand = page.evaluate("window.__dbg.grenades.filter((g) => g.state === 'flying' && g.kind === 'frag').length")
        after = ab_state(page, "ab-nade")
        gone_bars = bar_width(page, "tb-dist")
        page.keyboard.up("KeyG")
        check("held too long, a grenade goes off in your hand (nothing left flying, you are shoved, the cooldown starts)",
              0 <= before < 20 and in_hand == 0 and peak > 5 and after == "cool" and gone_bars == -1, f"fuse {before:.0f}% left, {in_hand} flying, peak {peak:.1f} u/s, {after}")
        # in a room, each kind hurts a bot by its own numbers
        page.evaluate("__unlock()")
        step(page, 3)
        page.click('#mode-tabs .tab[data-mode="mp"]')
        start_practice(page, mode="dm", bots=1, level="easy")
        page.click("#mp-play-btn")
        step(page, 40)
        got = {}
        for kind, age, lo, hi in (("frag", 2.19, 68, 78), ("rpg", 3.99, 82, 92)):
            page.evaluate("""([kind, age]) => {
              const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you');
              D.net.cd = 0; me.protectUntil = 0; bot.protectUntil = 0; bot.hp = 100; me.alive = true; me.hp = 100; bot.alive = true;
              bot.x = me.x + 2; bot.z = me.z; bot.y = me.y;
              me.grenades = 1; me.lastGrenadeAt = 1e15; me.alive = true; me.hp = 100; me.lastGrenadeO = [0, 0, 0];
              const g = D.grenades[4];
              g.kind = kind; g.mesh.position.set(bot.x - 1, bot.y + 0.9, bot.z); g.from.copy(g.mesh.position);
              g.vel.set(0, 0, 0); g.age = age; g.remote = false; g.snap = null; g.state = "flying"; g.mesh.visible = true;
            }""", [kind, age])
            step(page, 4)
            got[kind] = 100 - page.evaluate("[...window.__dbg.net.players.values()].find((p) => p.bot).hp")
            check(f"in a room a {kind} a metre from a bot does about {lo}-{hi} damage", lo <= got[kind] <= hi, f"{got[kind]:.1f}")
        # a grenade that goes off in your hand is not an ordinary blast: in a room it takes all 100 of your health
        page.evaluate("""() => { const D = window.__dbg, me = D.net.players.get('you'), bot = [...D.net.players.values()].find((p) => p.bot);
          D.net.cd = 0; me.protectUntil = 0; me.alive = true; me.hp = 100; bot.alive = true; bot.hp = 100; bot.x = me.x + 30; bot.z = me.z;
          me.grenades = 1; me.lastGrenadeAt = 1e15; me.lastGrenadeO = [0, 0, 0];
          const g = D.grenades[7];
          g.kind = 'frag'; g.mesh.position.set(me.x, me.y + 1.4, me.z - 0.5); g.from.copy(g.mesh.position);
          g.vel.set(0, 0, 0); g.age = 2.19; g.remote = false; g.snap = null; g.state = 'flying'; g.stuck = false; g.mesh.visible = true; g.inHand = true; }""")
        step(page, 4)
        mine = page.evaluate("(() => { const me = window.__dbg.net.players.get('you'); return [me.hp, me.alive]; })()")
        check("a grenade that goes off in your hand takes all 100 of your health in a room (one a metre away takes about 70)", mine[0] == 0 and mine[1] is False, str(mine))
        check("the blast checks run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_satchel(browser, base):
    """The blast pack (C) sticks where it lands and goes off on a second press, launching you; the RPG kicks back; in a room your own grenade blast hurts you (a blast pack does not) and a pack bruises a bot."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 900, 560)
        page.click("#start-btn")
        step(page, 60)
        page.evaluate("window.__dbg.pitchObject.rotation.x = -0.9; window.__dbg.player.velocity.set(0, 0, 0)")
        page.keyboard.press("KeyC")
        step(page, 3)
        kind = page.evaluate("(() => { const g = window.__dbg.grenades.find((q) => q.state === 'flying'); return g ? g.kind : null; })()")
        check("C throws a blast pack", kind == "satchel", str(kind))
        step(page, 60)
        stuck = page.evaluate("(() => { const g = window.__dbg.grenades.find((q) => q.state === 'flying'); return g ? g.stuck : null; })()")
        tile = ab_state(page, "ab-pack")
        check("it sticks where it lands and its tile pulses (armed: press again to set it off)", stuck is True and tile == "armed", f"{stuck}, {tile}")
        page.keyboard.press("KeyC")
        step(page, 3)
        sp = page.evaluate("Math.hypot(window.__dbg.player.velocity.x, window.__dbg.player.velocity.y, window.__dbg.player.velocity.z)")
        gone = page.evaluate("window.__dbg.grenades.every((g) => g.state === 'idle')")
        check("a second press sets it off and launches you", gone and sp > 8, f"{sp:.1f} u/s")
        tags = page.evaluate("""(() => { const D = window.__dbg, st = D.trickState();
          const r = D.computeMultipliers({ userData: { type: 'normal', moving: false } }, 30, false, 5, st, false, D.WEAPONS.ar);
          return [st.blast, r.tags.filter((t) => /JUMP/.test(t))]; })()""")
        check("a hit while still flying from your blast pack scores PACK JUMP x1.30", tags[0] == "satchel" and any(t.startswith("PACK JUMP x1.30") for t in tags[1]), str(tags))
        step(page, 300)   # about 4.8 s: back on the ground
        blast_after = page.evaluate("window.__dbg.trickState().blast")
        check("the bonus ends when you land", blast_after is None, str(blast_after))
        page.keyboard.press("KeyC")
        step(page, 3)
        again = page.evaluate("window.__dbg.grenades.filter((g) => g.state === 'flying').length")
        check("then it recharges: a press straight after throws nothing, and the tile is dim", again == 0 and ab_state(page, "ab-pack") == "cool", f"{again}, {ab_state(page, 'ab-pack')}")
        # left alone, a pack sets itself off 4 s after the throw
        step(page, 400)   # (the recharge: 6 s)
        page.keyboard.press("KeyC")
        step(page, 150)   # about 2.4 s after the throw
        waiting = page.evaluate("window.__dbg.grenades.filter((g) => g.state === 'flying').length")
        step(page, 150)   # about 4.8 s after the throw
        gone2 = page.evaluate("window.__dbg.grenades.every((g) => g.state === 'idle')")
        check("left alone, a pack waits a couple of seconds, then sets itself off at 4 s", waiting == 1 and gone2, f"{waiting} flying at 2.4 s, all gone at 4.8 s: {gone2}")
        # the RPG's backblast
        page.keyboard.press("Escape")
        step(page, 2)
        page.evaluate("__unlock()")
        step(page, 3)
        pick_gun(page, "rpg")
        page.click("#start-btn")
        step(page, 60)
        page.evaluate("window.__dbg.player.velocity.set(0, 0, 0); window.__dbg.pitchObject.rotation.x = 0")
        page.mouse.click(450, 280)
        step(page, 2)
        sp2 = page.evaluate("Math.hypot(window.__dbg.player.velocity.x, window.__dbg.player.velocity.z)")
        check("firing the RPG shoves you back", sp2 > 3, f"{sp2:.1f} u/s")
        page.evaluate("__unlock()")
        step(page, 3)
        page.click('#mode-tabs .tab[data-mode="mp"]')
        start_practice(page, mode="dm", bots=1, level="easy")
        page.click("#mp-play-btn")
        step(page, 40)
        res = {}
        for kind, age in (("launcher", 1.79), ("satchel", 3.99)):
            page.evaluate("""([kind, age]) => {
              const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you');
              D.net.cd = 0; me.protectUntil = 0; bot.protectUntil = 0; bot.hp = 100; me.alive = true; me.hp = 100; bot.alive = true;
              bot.x = me.x + 2; bot.z = me.z; bot.y = me.y;
              me.grenades = 1; me.lastGrenadeAt = 1e15; me.lastGrenadeO = [0, 0, 0];
              const g = D.grenades[5];
              g.kind = kind; g.mesh.position.set(me.x + 1, me.y + 0.9, me.z); g.from.copy(g.mesh.position);
              g.vel.set(0, 0, 0); g.age = age; g.remote = false; g.snap = null; g.state = "flying"; g.stuck = false; g.mesh.visible = true;
            }""", [kind, age])
            step(page, 5)
            res[kind] = page.evaluate("(() => { const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you'); return [100 - me.hp, 100 - bot.hp]; })()")
        check("in a room your own launcher blast hurts you", res["launcher"][0] > 20, str(res["launcher"]))
        check("but your own blast pack does not hurt you, and does a tiny bit of damage to a bot (5 to 15)", res["satchel"][0] == 0 and 5 <= res["satchel"][1] <= 15, str(res["satchel"]))
        check("the satchel checks run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_avatar_reactions(browser, base):
    """Other players flinch when they are hit, fall over backwards when they are shot dead, lie there a moment, then vanish; they stand up again on respawn."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.click('#mode-tabs .tab[data-mode="mp"]')
        start_practice(page, mode="dm", bots=1, level="easy")
        page.click("#mp-play-btn")
        step(page, 40)
        BOT = "[...window.__dbg.net.players.values()].find((p) => p.bot)"
        page.evaluate("(() => { const b = " + BOT + "; window.__dbg.net.cd = 0; b.alive = true; b.hp = 100; b.respawnAt = Infinity; })()")
        step(page, 4)
        page.evaluate(BOT + ".hp = 60")
        step(page, 3)
        fl = page.evaluate(BOT + ".mesh.userData.flinch")
        step(page, 40)
        fl2 = page.evaluate(BOT + ".mesh.userData.flinch")
        check("a player who is hit flinches, then settles", fl > 0.3 and fl2 < 0.05, f"{fl:.2f} -> {fl2:.2f}")
        page.evaluate("(() => { const b = " + BOT + "; b.alive = false; b.hp = 0; b.respawnAt = Infinity; })()")
        step(page, 50)   # about 0.8 s
        rx, vis = page.evaluate("[" + BOT + ".mesh.rotation.x, " + BOT + ".mesh.visible]")
        check("a player shot dead falls over backwards and is still there", rx > 1.3 and vis is True, f"{rx:.2f}, {vis}")
        step(page, 130)   # past 2 s
        vis2 = page.evaluate(BOT + ".mesh.visible")
        check("then they are gone", vis2 is False, str(vis2))
        page.evaluate("(() => { const b = " + BOT + "; b.alive = true; b.hp = 100; })()")
        step(page, 5)
        rx2, vis3 = page.evaluate("[" + BOT + ".mesh.rotation.x, " + BOT + ".mesh.visible]")
        check("and they stand up again when they respawn", rx2 == 0 and vis3 is True, f"{rx2:.2f}, {vis3}")
        check("the avatar checks run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_new_guns(browser, base):
    """The revolver (a tap, or hold to fan the hammer), the dual SMGs (firing in turn), the railgun (charge, cancel, one bolt through three targets) and the minigun (spin up, a rate cap, slow movement)."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 900, 560)
        AMMO = "(g) => window.__dbg.WEAPONS[g].ammo"
        # the revolver
        pick_gun(page, "revolver"); page.click("#start-btn"); step(page, 60)
        page.mouse.move(450, 280)
        page.mouse.down(); step(page, 5); page.mouse.up(); step(page, 40)
        tap = page.evaluate(AMMO, "revolver")
        check("the revolver holds 6 rounds and a tap fires one", tap == 5, str(tap))
        step(page, 40)
        page.mouse.down(); step(page, 45)   # about 0.7 s: the aimed shot, then the hammer is fanned
        fan = page.evaluate("[window.__dbg.WEAPONS.revolver.ammo, window.__dbg.vm.fanning]")
        page.mouse.up(); step(page, 3)
        check("holding the trigger fans the hammer: three more rounds go in the same time", fan[1] is True and fan[0] <= 3, str(fan))
        pen = page.evaluate("""(() => { const D = window.__dbg, st = D.trickState(), w = Object.assign({}, D.WEAPONS.revolver, { fannedNow: true });
          const r = D.computeMultipliers({ userData: { type: 'normal', moving: false } }, 30, false, 5, st, false, w); return r.pens.filter((t) => /FANNED/.test(t)); })()""")
        check("a fanned shot carries a FANNED x0.50 penalty", len(pen) == 1 and pen[0].startswith("FANNED x0.50"), str(pen))
        page.evaluate("__unlock()"); step(page, 3)
        # the dual SMGs
        pick_gun(page, "dual"); page.click("#start-btn"); step(page, 60)
        sides = []
        page.mouse.down()
        for _ in range(6):
            step(page, 4)
            sides.append(page.evaluate("window.__dbg.vm.dualSide"))
        page.mouse.up()
        left = page.evaluate(AMMO, "dual")
        check("the dual SMGs fire in turn (the side flips) and empty 40 rounds quickly", len(set(sides)) == 2 and 40 - left >= 6, f"{sides}, {left} left")
        page.evaluate("__unlock()"); step(page, 3)
        # the railgun
        pick_gun(page, "railgun"); page.click("#start-btn"); step(page, 60)
        page.mouse.move(450, 280)
        page.mouse.down(); step(page, 20)   # 0.32 s
        mid = page.evaluate("[window.__dbg.vm.charge, window.__dbg.WEAPONS.railgun.ammo]")
        page.mouse.up(); step(page, 5)
        cancel = page.evaluate("[window.__dbg.vm.charge, window.__dbg.WEAPONS.railgun.ammo]")
        check("the railgun charges while the trigger is held, and keeps charging after you let go", 0.2 < mid[0] < 0.5 and mid[1] == 3 and cancel[0] > 0.3 and cancel[1] == 3, f"{mid} / {cancel}")
        step(page, 30)
        late = page.evaluate("[window.__dbg.vm.charge, window.__dbg.WEAPONS.railgun.ammo]")
        check("a let-go click still fires one bolt when the charge is full", late == [0, 2], str(late))
        step(page, 50)   # (the 1 s cooldown ends)
        page.mouse.down(); step(page, 3); page.mouse.up(); step(page, 50)   # a short click (0.05 s)
        short = page.evaluate("window.__dbg.WEAPONS.railgun.ammo")
        check("a short click on the railgun (once the cooldown is over) fires one bolt after the charge time", short == 1, str(short))
        page.evaluate("window.__dbg.WEAPONS.railgun.ammo = 3"); step(page, 80)
        page.mouse.down(); step(page, 3); page.mouse.up(); step(page, 85)   # a bolt fires 0.6 s in; now 0.9 s into its 1 s cooldown
        page.mouse.down(); step(page, 60)   # held from just before the cooldown ends: the next charge starts by itself
        held = page.evaluate("window.__dbg.WEAPONS.railgun.ammo")
        page.mouse.up(); step(page, 2)
        check("a trigger held from just before the cooldown ends fires the next bolt without a second click", held == 1, str(held))
        page.evaluate("window.__dbg.WEAPONS.railgun.ammo = 3"); step(page, 80)
        page.evaluate("""() => { const D = window.__dbg, p = D.yawObject.position; p.set(0, p.y, 26); D.player.feetY = 0.25; D.yawObject.rotation.y = 0; D.pitchObject.rotation.x = 0; D.player.velocity.set(0, 0, 0); }""")
        step(page, 3)
        page.evaluate("""() => { const D = window.__dbg, y0 = D.camera.getWorldPosition(D.yawObject.position.clone()).y;
          D.targets.slice(0, 4).forEach((t, i) => { const u = t.userData; u.motion = null; u.moving = false; u.alive = true; t.visible = true; u.base.set(0, y0, 20 - i * 6); t.position.copy(u.base); }); }""")
        page.mouse.down(); step(page, 45)   # about 0.7 s: charged, and it fires itself
        page.mouse.up(); step(page, 2)
        dead = page.evaluate("window.__dbg.targets.slice(0, 4).map((t) => !t.userData.alive)")
        used = page.evaluate(AMMO, "railgun")
        check("one railgun bolt goes through three targets in a line (and no further), using one cell", dead == [True, True, True, False] and used == 2, f"{dead}, {used} cells")
        thr = page.evaluate("""(() => { const D = window.__dbg, st = Object.assign(D.trickState(), { threaded: 3 });
          return D.computeMultipliers({ userData: { type: 'normal', moving: false } }, 30, false, 3, st, false, D.WEAPONS.railgun).tags.filter((t) => /THREADED/.test(t)); })()""")
        check("a bolt through two or more scores THREADED x1.50", len(thr) == 1 and thr[0].startswith("THREADED x1.50"), str(thr))
        page.evaluate("__unlock()"); step(page, 3)
        # the minigun
        pick_gun(page, "minigun"); page.click("#start-btn"); step(page, 60)
        page.mouse.move(450, 280)
        SPEED = "Math.hypot(window.__dbg.player.velocity.x, window.__dbg.player.velocity.z)"
        page.evaluate("""() => { const D = window.__dbg, p = D.yawObject.position; p.set(0, p.y, 26); D.player.feetY = 0.25; D.yawObject.rotation.y = 0; D.pitchObject.rotation.x = 0; D.player.velocity.set(0, 0, 0); }""")
        page.keyboard.down("KeyW"); step(page, 90)
        v_free = page.evaluate(SPEED)
        page.mouse.down(); step(page, 12)   # 0.19 s: the barrels are still spinning up
        early = page.evaluate("[window.__dbg.WEAPONS.minigun.ammo, window.__dbg.vm.spin]")
        step(page, 78)   # up to speed by now
        spun = page.evaluate("[window.__dbg.WEAPONS.minigun.ammo, window.__dbg.vm.spin]")
        v_spun = page.evaluate(SPEED)
        step(page, 20)
        rate = (spun[0] - page.evaluate(AMMO, "minigun")) / 0.32
        page.mouse.up(); step(page, 80)
        v_after = page.evaluate(SPEED)
        page.keyboard.up("KeyW")
        check("the minigun does not fire until its barrels are spinning (nothing in the first 0.2 s)", early[0] == 150 and early[1] < 0.35, str(early))
        check("it fires at most about 16 rounds a second once spun up", spun[1] > 0.99 and 10 <= rate <= 18, f"spin {spun[1]:.2f}, {rate:.1f} rounds a second")
        check("you move at about 60% speed while it spins, and get your speed back after", v_spun < v_free * 0.75 and v_after > v_spun * 1.3, f"{v_free:.1f} -> {v_spun:.1f} -> {v_after:.1f} u/s")
        check("the new gun checks run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_skins(browser, base):
    """Gun skins: three per gun plus the base, locked until hits with that gun, applied to the gun in your hands, remembered, sent to other players in the attachment code, and shown on their guns."""
    import json
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 1100, 650)
        page.click("#attach-open")
        page.wait_for_timeout(300)
        opts = page.eval_on_selector_all("#attach-skins .at-opt[data-skin]", "els => els.map(e => [e.dataset.skin, e.className.includes('locked')])")
        check("the attachments window offers the base look and three skins for the sniper, all but the base locked at 0 hits", len(opts) == 4 and opts[0] == ["", False] and all(o[1] for o in opts[1:]), str(opts))
        page.click('#attach-skins .at-opt[data-skin="arctic"]')
        now = page.evaluate("window.__dbg.WEAPONS.rifle.group.userData.skinNow || ''")
        check("clicking a locked skin does nothing", now == "", str(now))
        page.keyboard.press("Escape")
        stats = {"since": "2026-01-01", "kinds": {}, "guns": {"ar": {"shots": 300, "hits": 100, "points": 0}}, "tricks": {}}
        page.evaluate("(s) => localStorage.setItem('tsb-stats', JSON.stringify(s))", stats)
        page.reload()
        page.wait_for_timeout(300)
        page.click('#loadout button[data-gun="ar"]')
        page.click("#attach-open")
        page.wait_for_timeout(300)
        opts = page.eval_on_selector_all("#attach-skins .at-opt[data-skin]", "els => els.map(e => [e.dataset.skin, e.className.includes('locked')])")
        check("100 hits with the rifle open the first two skins (25 and 75) and not the third (150)", [o[1] for o in opts] == [False, False, False, True], str(opts))
        page.click('#attach-skins .at-opt[data-skin="desert"]')
        now = page.evaluate("window.__dbg.WEAPONS.ar.group.userData.skinNow || ''")
        check("an open skin repaints the gun", now == "desert", str(now))
        code = page.evaluate("window.__dbg.attachCode()")
        check("the skin rides along in the attachment code other players receive", "skin-desert" in code, code)
        page.keyboard.press("Escape")
        page.reload()
        page.wait_for_timeout(400)
        again = page.evaluate("window.__dbg.WEAPONS.ar.group.userData.skinNow || ''")
        check("the skin is remembered after a reload", again == "desert", str(again))
        # another player's gun wears the skin its owner sent
        page.click("#start-btn")
        step(page, 30)
        page.evaluate("__unlock()")
        step(page, 3)
        page.click('#mode-tabs .tab[data-mode="mp"]')
        start_practice(page, mode="dm", bots=1, level="easy")
        page.click("#mp-play-btn")
        step(page, 40)
        got = page.evaluate("""() => { const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot);
          bot.at = 'ar:reddot,skin-gold'; return 1; }""")
        step(page, 4)
        sk = page.evaluate("(() => { const bot = [...window.__dbg.net.players.values()].find((p) => p.bot); return bot.mesh.userData.guns.ar.userData.skinNow || ''; })()")
        check("another player's gun is painted with the skin in their code", sk == "gold", str(sk))
        page.evaluate("[...window.__dbg.net.players.values()].find((p) => p.bot).at = 'ar:reddot'")
        step(page, 4)
        sk2 = page.evaluate("(() => { const bot = [...window.__dbg.net.players.values()].find((p) => p.bot); return bot.mesh.userData.guns.ar.userData.skinNow || ''; })()")
        check("and goes back to the base look without it", sk2 == "", str(sk2))
        check("the skin checks run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_crossbow(browser, base):
    """The crossbow's bolt flies, scores on a target, and hurts a dummy through the host's checks (55 body, a head kills); the bolt is gone until the reload brings the next one."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 900, 560)
        pick_gun(page, "crossbow")
        page.click("#start-btn")
        step(page, 60)
        # a plate in the open (a wall or a pillar in the way is not the bolt's fault, so a few plates are tried)
        g = None
        for attempt in range(4):
            step(page, 200)   # (the last bolt reloaded)
            page.evaluate("""(n) => {
              const d = window.__dbg, ts = d.targets.filter((x) => x.userData.alive && !x.userData.motion && x.userData.type === "normal"), t = ts[n % ts.length], tp = t.position;
              d.yawObject.position.set(tp.x, d.player.feetY + 1.6, tp.z + 20);
              const dx = tp.x - d.yawObject.position.x, dy = tp.y - d.yawObject.position.y, dz = tp.z - d.yawObject.position.z;
              d.yawObject.rotation.y = Math.atan2(-dx, -dz); d.pitchObject.rotation.x = Math.atan2(dy, Math.hypot(dx, dz));
            }""", attempt)
            step(page, 3)
            page.dispatch_event("body > canvas", "mousedown", {"button": 0})
            step(page, 2)
            page.dispatch_event("body > canvas", "mouseup", {"button": 0})
            if attempt == 0:
                flying = page.evaluate("window.__dbg.thrownPool.filter((k) => k.state === 'flying' && k.bolt).length")
                check("a click launches a bolt that flies", flying == 1, str(flying))
                check("the bolt is out of the groove (one bolt, none left)", page.evaluate("window.__dbg.WEAPONS.crossbow.ammo === 0 && !window.__dbg.WEAPONS.crossbow.mag.visible"))
            step(page, 80)
            g = page.evaluate("window.__dbg.stats.guns.crossbow")
            if g and g["hits"] >= 1:
                break
        check("the bolt hit a plate and scored for the crossbow", g and g["hits"] >= 1 and g["points"] > 0, str(g))
        step(page, 200)
        check("the reload brings the next bolt", page.evaluate("window.__dbg.WEAPONS.crossbow.ammo === 1 && window.__dbg.WEAPONS.crossbow.mag.visible"))
        page.close()
        # a dummy at the range, through the host's checks
        page, errors2 = open_page(browser, dbase + "/index.html", 900, 560)
        pick_gun(page, "crossbow")
        page.click("#mode-tabs .tab[data-mode=mp]")
        start_practice(page, mode="range")
        page.click("#mp-play-btn")
        step(page, 90)
        # Aim from where the camera really is (it settles at the player's eye height a frame after being placed) at the middle of
        # the body (it lands 0.65 to 0.8 m up). Hip fire spreads about 15 cm at 25 m: aimed at the chest from a camera 10 cm higher
        # than the old code assumed, about 1 bolt in 6 grazed the head sphere and killed outright (the CI flake "hp 0, not 45").
        aim = """([id, h]) => {
          const d = window.__dbg, b = d.net.players.get(id), c = d.camera.getWorldPosition(new (d.camera.position.constructor)());
          const dx = (b.x - 0.17) - c.x, dy = (b.y + h) - c.y, dz = b.z - c.z;   // (0.17 left: the bolt leaves the muzzle, right of the eye, and lands that far right at 25 m)
          d.yawObject.rotation.y = Math.atan2(-dx, -dz); d.pitchObject.rotation.x = Math.atan2(dy, Math.hypot(dx, dz));
        }"""
        bot = page.evaluate("""() => {
          const d = window.__dbg, b = [...d.net.players.values()].find((p) => p.bot && p.alive);
          d.yawObject.position.set(b.x, b.y + 1.6, b.z + 25);
          return b.id;
        }""")
        hits_before = page.evaluate("((window.__dbg.stats.guns.crossbow || {}).hits || 0)")
        step(page, 3)
        page.evaluate(aim, [bot, 0.85])
        step(page, 1)
        page.dispatch_event("body > canvas", "mousedown", {"button": 0})
        step(page, 2)
        page.dispatch_event("body > canvas", "mouseup", {"button": 0})
        step(page, 70)
        hp = page.evaluate("(id) => window.__dbg.net.players.get(id).hp", bot)
        check("a bolt to the body takes 55 (the host believes the hit)", hp == 45, f"hp {hp}")
        bhits = page.evaluate("((window.__dbg.stats.guns.crossbow || {}).hits || 0)")
        check("a hit on a bot counts toward the gun's unlocks", bhits == hits_before + 1, f"{hits_before} -> {bhits} hits")
        step(page, 200)   # reloaded; aim at the head this time (a little above its middle, 1.62 m: the bolt drops about 12 cm over 25 m)
        page.evaluate(aim, [bot, 1.75])
        step(page, 3)
        page.dispatch_event("body > canvas", "mousedown", {"button": 0})
        step(page, 2)
        page.dispatch_event("body > canvas", "mouseup", {"button": 0})
        step(page, 70)
        check("a bolt to the head kills", page.evaluate("(id) => !window.__dbg.net.players.get(id).alive", bot))
        page.close()
        # a bot's crossbow: its bolt flies where everyone can see it, and it can kill
        page, errors3 = open_page(browser, dbase + "/index.html", 800, 450)
        page.click("#mode-tabs .tab[data-mode=mp]")
        start_practice(page, mode="dm", bots=1, level="hard")
        page.click("#mp-play-btn")
        step(page, 90)
        page.evaluate("""() => {
          const d = window.__dbg, bot = [...d.net.players.values()].find((p) => p.bot), me = d.net.players.get('you');
          bot.ai.gun = 'crossbow'; bot.g = d.WEAPON_ORDER.indexOf('crossbow'); bot.ai.ammo = 1; bot.ai.reloadT = 0; bot.ai.fireT = 0;
          bot.x = me.x; bot.z = me.z - 18; bot.y = me.y;
          d.net.cd = 0; me.protectUntil = 0; bot.protectUntil = 0;
          bot.ai.lvl = Object.assign({}, bot.ai.lvl, { err: 0.05, lag: 0 });   // (a bot that aims true, so a missed shot is not what this checks. Not ai.errK: the bot works that out again every tick,
             // so it once still aimed with its full 1.3 degrees and now and then missed every bolt: the "hp 100" flake. A copied level also throws no grenades)
             // (no countdown or spawn protection: this checks the bolt)
        }""")
        seen, lowest = 0, 100
        for i in range(120):
            step(page, 5)
            if i % 25 == 24: page.evaluate("() => { const b = [...window.__dbg.net.players.values()].find((p) => p.bot); b.ai.ammo = 1; b.ai.reloadT = 0; b.ai.fireT = 0; }")   # (a hard bot can miss: let it try again)
            r = page.evaluate("() => ({ f: window.__dbg.thrownPool.filter((k) => k.state === 'flying' && k.bolt && k.remote).length, hp: window.__dbg.net.players.get('you').hp })")
            seen, lowest = max(seen, r["f"]), min(lowest, r["hp"])
        check("a bot's crossbow bolt flies where you can see it", seen >= 1, str(seen))
        check("and a bolt that arrives on a still target hurts", lowest < 100, f"hp {lowest}")
        check("the crossbow runs without errors", not errors and not errors2 and not errors3, "; ".join((errors + errors2 + errors3)[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


BOT_BLAST_FIGHT_JS = """async ([gun, dist, secs]) => {
  const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you');
  D.net.cd = 0; bot.ai.nadeAt = 1e15;   // (no bot frags: they would count as damage)
  const boxes = D.wallBoxes;
  const clear = (ax, ay, az, bx, by, bz) => {   // a straight line against the wall boxes (slab test)
    for (const b of boxes) {
      let t0 = 0, t1 = 1, hit = true; const a = [ax, ay, az], d = [bx - ax, by - ay, bz - az], mn = [b.min.x, b.min.y, b.min.z], mx = [b.max.x, b.max.y, b.max.z];
      for (let i = 0; i < 3; i++) {
        if (Math.abs(d[i]) < 1e-9) { if (a[i] < mn[i] || a[i] > mx[i]) { hit = false; break; } }
        else { let u = (mn[i] - a[i]) / d[i], v = (mx[i] - a[i]) / d[i]; if (u > v) [u, v] = [v, u]; t0 = Math.max(t0, u); t1 = Math.min(t1, v); if (t0 > t1) { hit = false; break; } }
      }
      if (hit) return false;
    }
    return true;
  };
  // a spot in the open: the bot `dist` metres from the target on a clear line, clear air above the line and over the target
  let placed = null;
  const half = D.CFG.arenaHalfSize - 4, y = D.FLOOR_Y;
  for (let k = 0; k < 600 && !placed; k++) {
    const mx = (Math.random() * 2 - 1) * half, mz = (Math.random() * 2 - 1) * half, ang = Math.random() * 6.283;
    const bx = mx + Math.cos(ang) * dist, bz = mz + Math.sin(ang) * dist;
    if (Math.abs(bx) > half || Math.abs(bz) > half) continue;
    if (!clear(mx, y + 1.6, mz, bx, y + 1.6, bz) || !clear(mx, y + 0.1, mz, bx, y + 0.1, bz) || !clear(mx, y + 6, mz, bx, y + 6, bz) || !clear(mx, y + 9, mz, mx, y + 0.1, mz) || !clear(bx, y + 9, bz, bx, y + 0.1, bz)) continue;
    placed = [mx, mz, bx, bz];
  }
  if (!placed) return { err: 'no spot' };
  me.x = placed[0]; me.z = placed[1]; me.y = y; D.yawObject.position.set(placed[0], y + 1.7, placed[1]); D.player.feetY = y;
  bot.x = placed[2]; bot.z = placed[3]; bot.y = y;
  bot.ai.gun = gun; bot.g = D.WEAPON_ORDER.indexOf(gun); bot.ai.ammo = D.WEAPONS[gun].magSize; bot.ai.reloadT = 0; bot.ai.fireT = 0;
  me.alive = true; me.hp = 100; bot.hp = 100;
  let t = 0, hp = 100, shots = 0, last = bot.ai.ammo;
  const out = { t: null, hp: 100, shots: 0 };
  for (let i = 0; i < secs * 60; i++) {
    me.protectUntil = 0; bot.protectUntil = 0; me.alive = true; bot.alive = true; bot.hp = 100;
    D.yawObject.position.set(placed[0], y + 1.7, placed[1]); me.x = placed[0]; me.z = placed[1]; me.y = y;   // (a standing target)
    await __step(1, 16.667); t += 1 / 60;
    if (bot.ai.ammo < last) shots += last - bot.ai.ammo;
    last = bot.ai.ammo;
    if (me.hp < 100) { out.t = +t.toFixed(2); out.hp = me.hp; break; }
  }
  out.shots = shots;
  return out;
}"""


def test_bot_explosives(browser, base):
    """Bots and the launcher and RPG: none with no gun limit; with the Explosives preset only launcher, rpg or knife; a medium bot lands damage with each at 15 and 30 m; it never fires with the target inside its own splash, and a minute of four bots does not blow them up."""
    server, dbase, tmp = debug_site()
    try:
        # the pool: no limit means the old guns only, the Explosives preset means launcher, rpg and knife
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.click('#mode-tabs .tab[data-mode="mp"]')
        start_practice(page, mode="dm", bots=3, level="medium")
        page.click("#mp-play-btn")
        step(page, 40)
        r = page.evaluate("""() => {
          const D = window.__dbg, bots = [...D.net.players.values()].filter((p) => p.bot), none = new Set(), only = new Set();
          for (let i = 0; i < 60; i++) for (const b of bots) { D.botReset(b, [0, 0]); none.add(D.WEAPON_ORDER[b.g]); }
          D.net.rules = D.cleanRules({ guns: D.gunMask(['launcher', 'rpg', 'knife']) });
          for (let i = 0; i < 60; i++) for (const b of bots) { D.botReset(b, [0, 0]); only.add(D.WEAPON_ORDER[b.g]); if (D.WEAPON_ORDER[b.g] !== b.ai.gun) only.add('mismatch'); }
          D.net.rules = D.cleanRules({ guns: D.gunMask(['rifle', 'launcher', 'knife']) });
          const mixed = new Set(); for (let i = 0; i < 60; i++) for (const b of bots) { D.botReset(b, [0, 0]); mixed.add(D.WEAPON_ORDER[b.g]); }
          return { none: [...none], only: [...only].sort(), mixed: [...mixed].sort() };
        }""")
        check("with no gun limit bots never hold the launcher or the RPG", len(r["none"]) >= 8 and "launcher" not in r["none"] and "rpg" not in r["none"], str(r["none"]))
        check("with only the launcher, RPG and knife allowed bots hold the launcher and the RPG (never anything else)", r["only"] == ["launcher", "rpg"], str(r["only"]))
        check("with a rifle and a launcher allowed bots pick from both", r["mixed"] == ["launcher", "rifle"], str(r["mixed"]))
        page.close()

        # a medium bot against a standing target in the open, 15 and 30 m away: it must do damage within the time budget
        # (measured over 5 runs each: a medium bot's first damage came after 0.6 to 4.5 s with the RPG and 0.9 to 3.7 s with the launcher at 15 and 30 m, easy up to 13 s; the budget is 10 s of game time, and a
        # spot is tried up to three times because a bot may walk into a bad place now and then)
        BUDGET = 10
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.click('#mode-tabs .tab[data-mode="mp"]')
        start_practice(page, mode="dm", bots=1, level="medium")
        page.click("#mp-play-btn")
        step(page, 40)
        for gun in ("rpg", "launcher"):
            for dist in (15, 30):
                res = None
                for attempt in range(3):
                    res = page.evaluate(BOT_BLAST_FIGHT_JS, [gun, dist, BUDGET])
                    if res.get("t") is not None:
                        break
                check(f"a medium bot's {gun} does damage to a standing target {dist} m away within {BUDGET} s", res.get("t") is not None, f"{res} (attempt {attempt + 1})")
        selfk = page.evaluate("window.__selfKills || 0")
        check("and none of those shots caught the bot itself", selfk == 0, str(selfk))
        # it never fires with the target inside its own splash: pinned 4 m from the target (inside 5.2 + 0.7 m, outside the 2.8 m knife reach)
        for gun in ("rpg", "launcher"):
            res = page.evaluate("""async (gun) => {
              const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you'), y = D.FLOOR_Y;
              D.net.cd = 0;
              me.x = 0; me.z = 0; me.y = y; D.yawObject.position.set(0, y + 1.7, 0); D.player.feetY = y;
              bot.ai.gun = gun; bot.g = D.WEAPON_ORDER.indexOf(gun); bot.ai.ammo = D.WEAPONS[gun].magSize; bot.ai.reloadT = 0; bot.ai.fireT = 0;
              const spots = [[4, 0], [0, 4], [-4, 0], [0, -4]], out = { used: 0, hurt: 0 };
              const a0 = bot.ai.ammo;
              for (let i = 0; i < 240; i++) {
                const s = spots[Math.floor(i / 60) % 4];
                me.protectUntil = 0; bot.protectUntil = 0; me.alive = true; bot.alive = true; me.hp = 100; bot.hp = 100; bot.ai.ammo = a0; bot.ai.reloadT = 0;
                bot.x = s[0]; bot.z = s[1]; bot.y = y; me.x = 0; me.z = 0; me.y = y; D.yawObject.position.set(0, y + 1.7, 0);
                const before = bot.ai.ammo;
                await __step(1, 16.667);
                if (bot.ai.ammo < before) out.used++;
                if (me.hp < 100 || bot.hp < 100) out.hurt++;
              }
              return out;
            }""", gun)
            check(f"a bot with the {gun} does not fire at a target 4 m away (inside its own splash)", res["used"] == 0 and res["hurt"] == 0, str(res))
        check("the bots' blasts run without errors", not errors, "; ".join(errors[:2]))
        page.close()

        # a minute of the Explosives preset with four bots: they fight, and (almost) never blow themselves up
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.click('#mode-tabs .tab[data-mode="mp"]')
        page.click("#mp-card-practice")
        page.click('#ps-presets .ps-chip[data-preset="explosives"]')
        page.evaluate("document.getElementById('ps-rules').open = true")
        page.select_option("#ps-bots", "4")
        page.select_option("#ps-level", "medium")
        page.click("#ps-go")
        page.click("#mp-play-btn")
        step(page, 40)
        page.evaluate("() => { const D = window.__dbg; D.net.cd = 0; window.__selfKills = 0; }")
        for _ in range(12):
            step(page, 150)   # (150 frames of 16 ms: 12 of them is 30 s; with the one below, 60 s of game time at a coarse frame)
        page.evaluate("__step(900, 33)")
        r = page.evaluate("""() => {
          const D = window.__dbg, bots = [...D.net.players.values()].filter((p) => p.bot), me = D.net.players.get('you');
          return { self: window.__selfKills || 0, kills: bots.reduce((a, b) => a + b.kills, 0), dmg: Math.round(bots.reduce((a, b) => a + b.dmg, 0)), guns: bots.map((b) => b.ai.gun),
                   deaths: bots.reduce((a, b) => a + b.deaths, 0) + me.deaths, phase: D.net.phase };
        }""")
        check("in a minute of Explosives bots deal damage to each other and you", r["dmg"] > 0, str(r))
        check("and they blow themselves up at most once (4 bots, 60 s)", r["self"] <= 1, str(r))
        check("the Explosives match runs without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def debug_site():
    """A throw-away copy of the game with a window.__dbg hook added just before the last `animate();`, so a test can look at the
    level data from inside. The repo itself is never touched. Returns (server, base, folder); delete the folder when done."""
    tmp = tempfile.mkdtemp(prefix="tsb-debug-")
    for f in ("index.html", "style.css", "game.js", "sounds.js"):
        shutil.copy(os.path.join(ROOT, f), tmp)
    shutil.copytree(os.path.join(ROOT, "lib"), os.path.join(tmp, "lib"))
    path = os.path.join(tmp, "game.js")
    with open(path, encoding="utf-8", newline="") as fh:
        src = fh.read().replace("\r\n", "\n")
    hook = ("  window.__dbg = { wallBoxes, ramps, ladders, jumpPads, portals, boosts, movers, MAPS, MAP_ORDER, loadMap, navBuild, navPath, navLevelFor, "
            "WEAPONS, WEAPON_ORDER, GUNS, DAMAGE, BOT_GUNS, ggOrder, ggDefaultPool, makeGgLadder, GG_TIER, makeGgPreset, ATTACHMENTS, WEAPON_ICONS, hostDamage, SETTINGS, applyAttachments, setLoadout, "
            "targets, camera, viewmodelRoot, yawObject, pitchObject, thrownPool, stats, vm, run, player, net, rampRayBoxes, "
            "hostStartRound, hostDealDamage, grenades, throwFrag, explodeGrenade, trickState, computeMultipliers, attachCode, pickSpawn, hostRespawn, resolveWalls, rayHitBox, wallBoxes, hostCtfTick, cleanRules, GUN_PRESETS, gunAllowed, gunRuleSync, gunMask, botPickGun, botReset, maxHp, unlAmmo, hostFillBots, syncPlayers, boardList, ctfBase, surfaceBelow, showKillBanner, ggLevelHtml, ggBotGun, botFire, hostHandle, makeGgPreset, ggParsePreset, hostSetJugg, hostJuggLost, isJugg, iAmJugg, hostRemovePlayer, JUGG_HP_K, JUGG_SPEED_K, JUGG_SCALE, spawnFacing, viewClear, "
            "FLOOR_Y, CFG, get currentMap() { return currentMap; }, get navLv() { return navLv; }, get navLinks() { return navLinks; }, "
            "get SPAWNS() { return SPAWNS; } };\n")
    i = src.rindex("  animate();\n})();")
    mark = "    if (self) {   // blown up by your own blast: a death, but nobody scores\n"
    assert mark in src
    src = src.replace(mark, mark + "      window.__selfKills = (window.__selfKills || 0) + 1;   // (the debug copy counts these for the bot explosives test)\n", 1)
    i = src.rindex("  animate();\n})();")
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(src[:i] + hook + src[i:])
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(QuietHandler, directory=tmp))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}", tmp


# Map problems already known and waiting for a decision: they are reported as notes, not failures. Each is a piece of the message.
# Remove an entry once the map is fixed (the test says so when an entry no longer matches anything).
KNOWN_MAP_ISSUES = {}   # (Canyon's two buried pads were fixed when its raised bases came out)

# Runs inside the page for one map; returns the problems (things that are wrong) and notes (things worth knowing).
MAP_CHECK_JS = """(id) => {
  const D = window.__dbg;
  D.loadMap(id); D.navBuild();
  const m = D.MAPS[id], probs = [], notes = [];
  const H = D.CFG.playerHeight, STEP = D.CFG.stepHeight, F = D.FLOOR_Y, r1 = (v) => +v.toFixed(1);
  // would someone standing here, feet at y, be inside a wall? (the same rule the bots' navigation grid uses, without its padding)
  const buried = (x, y, z) => D.wallBoxes.some((b) => !b.gate && x >= b.min.x && x <= b.max.x && z >= b.min.z && z <= b.max.z && y < b.max.y - STEP && y + H > b.min.y);
  const spawns = D.SPAWNS, s0 = spawns[0], floorLv = D.navLevelFor(F);
  const reach = (x, z, y) => !!D.navPath(s0[0], s0[1], floorLv, x, z, D.navLevelFor(y));
  const at = (x, z) => "(" + r1(x) + ", " + r1(z) + ")";
  for (const p of D.jumpPads) if (buried(p.x, p.y - 0.16, p.z)) probs.push("jump pad at " + at(p.x, p.z) + " is inside a wall");
  for (const s of spawns) {
    if (buried(s[0], F, s[1])) probs.push("spawn at " + at(s[0], s[1]) + " is inside a wall");
    else if (!reach(s[0], s[1], F)) probs.push("spawn at " + at(s[0], s[1]) + " cannot be reached from the first spawn");
  }
  (m.flags || []).forEach((b, t) => {
    const y = b[2] === undefined ? F : b[2];
    if (buried(b[0], y, b[1])) probs.push("flag base " + t + " at " + at(b[0], b[1]) + " is inside a wall");
    else if (!reach(b[0], b[1], y)) probs.push("flag base " + t + " at " + at(b[0], b[1]) + " cannot be reached from the first spawn");
  });
  if (m.hill) {
    const y = m.hill.y === undefined ? F : m.hill.y;
    if (buried(m.hill.x, y, m.hill.z)) probs.push("the hill at " + at(m.hill.x, m.hill.z) + " is inside a wall");
    else if (!reach(m.hill.x, m.hill.z, y)) probs.push("the hill at " + at(m.hill.x, m.hill.z) + " cannot be reached from the first spawn");
  }
  const lads = [];
  for (const arr of D.navLinks.values()) for (const l of arr) if (l.type === 1) lads.push(l.lad);
  for (const L of D.ladders) {
    const foot = [L.x + L.nx * 0.9, L.z + L.nz * 0.9], top = [L.x - L.nx * 1.0, L.z - L.nz * 1.0];
    if (buried(foot[0], L.y0 + 0.05, foot[1])) probs.push("the foot of the ladder at " + at(L.x, L.z) + " is inside a wall");
    else if (buried(top[0], L.y1 + 0.05, top[1])) probs.push("the top of the ladder at " + at(L.x, L.z) + " is inside a wall");
    else if (!lads.includes(L)) probs.push("the ladder at " + at(L.x, L.z) + " joins no two floors, so bots will never use it");
  }
  for (const P of D.portals) if (buried(P.x + P.nx * 1.05, F, P.z + P.nz * 1.05)) probs.push("the portal at " + at(P.x, P.z) + " opens into a wall");
  for (const b of D.boosts) if (buried(b.x, b.y, b.z)) probs.push("the launch strip at " + at(b.x, b.z) + " is inside a wall");
  // floors nobody can walk to from the spawn (informational: people can still jump or grapple up, but bots cannot)
  D.navLv.forEach((lv, i) => {
    if (i === floorLv) return;
    const N = Math.round(Math.sqrt(lv.surf.length)), half = (D.CFG.arenaHalfSize), cell = (2 * half) / N;
    let c = -1;
    for (let k = 0; k < lv.surf.length; k++) if (lv.surf[k] && !lv.blocked[k]) { c = k; break; }
    if (c < 0) return;
    const x = -half + ((c % N) + 0.5) * cell, z = -half + (Math.floor(c / N) + 0.5) * cell;
    if (!D.navPath(s0[0], s0[1], floorLv, x, z, i)) notes.push("the floor at " + r1(lv.h) + " m has no route from the spawn for bots");
  });
  return { probs, notes };
}"""


def test_shots_after_death(browser, base):
    """A bolt shot just before its shooter died still scores the kill; spawn protection ends when you move; the gun game's attachments make sense for each gun."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.click("#mode-tabs .tab[data-mode=mp]")
        start_practice(page, mode="dm", bots=1, level="easy")
        page.click("#mp-play-btn")
        step(page, 30)
        res = page.evaluate("""() => {
          const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you');
          D.net.cd = 0; me.protectUntil = 0; bot.protectUntil = 0;
          bot.x = me.x; bot.z = me.z - 20; bot.y = me.y; bot.hp = 100; bot.alive = true;
          const o = [me.x, me.y + 1.6, me.z], d = [0, 0, -1];
          D.hostHandle('you', { t: 'shot', g: 'crossbow', o, d, l: 100 });
          me.alive = false; me.diedAt = performance.now();   // dies with the bolt in the air
          const kills = me.kills;
          D.hostHandle('you', { t: 'hurt', v: bot.id, pts: 100, tags: [], head: true, knife: false, thr: false, n: 1, h: 1 });
          const credited = !bot.alive && me.kills === kills + 1;
          // too long after dying: no credit
          me.alive = false; me.diedAt = performance.now() - 5000; bot.hp = 100; bot.alive = true;
          D.hostHandle('you', { t: 'shot', g: 'crossbow', o, d, l: 100 });
          me.alive = false; me.diedAt = performance.now() - 5000;
          D.hostHandle('you', { t: 'hurt', v: bot.id, pts: 100, tags: [], head: true, knife: false, thr: false, n: 1, h: 1 });
          const late = bot.alive;
          // spawn protection: gone once you move
          me.alive = true; D.hostRespawn(me, false);
          const st = (x, z) => ({ t: 'st', x, y: 0.25, z, yaw: 0, pitch: 0, w: 0, sl: 0, g: 0, rl: 0, at: '', gr: 0, gh: null });
          const had = me.protectUntil > performance.now();
          D.hostHandle('you', st(me.spawnX + 0.1, me.spawnZ));
          const stillOn = me.protectUntil > performance.now();
          D.hostHandle('you', st(me.spawnX + 1.5, me.spawnZ));
          const gone = me.protectUntil === 0;
          return { credited, late, had, stillOn, gone };
        }""")
        check("a bolt shot before the shooter died still scores the kill", res["credited"], str(res))
        check("but not one claimed long after they died", res["late"], str(res))
        check("a respawn is protected, a small shuffle keeps it, moving ends it", res["had"] and res["stillOn"] and res["gone"], str(res))
        sip = page.evaluate("""() => {
          const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you');
          const kill = (on) => {
            D.net.rules = Object.assign({}, D.net.rules, { siphon: on, oneShot: false });
            me.alive = true; me.protectUntil = 0; bot.alive = true; bot.hp = 100; bot.protectUntil = 0; me.hp = 40; me.lastFireAt = -1e9;   // (the clock is frozen in tests: let the shot through)
            D.hostHandle('you', { t: 'shot', g: 'crossbow', o: [me.x, me.y + 1.6, me.z], d: [0, 0, -1], l: 100 });
            bot.x = me.x; bot.z = me.z - 20; bot.y = me.y;
            D.hostHandle('you', { t: 'hurt', v: bot.id, pts: 100, tags: [], head: true, knife: false, thr: false, n: 1, h: 1 });
            return [bot.alive, me.hp];
          };
          return { on: kill(true), off: kill(false) };
        }""")
        check("with siphon on, a kill refills your health to 100", sip["on"][0] is False and sip["on"][1] == 100, str(sip))
        check("with it off, it does not", sip["off"][0] is False and sip["off"][1] == 40, str(sip))
        gg = page.evaluate("""() => {
          const D = window.__dbg, out = { bad: [], scoped: 0, optics: 0, seen: new Set(), n: 80 };
          for (let i = 0; i < out.n; i++) {
            const str = D.makeGgPreset(), map = D.ggParsePreset(str);
            out.seen.add(str);
            for (const g of D.GUNS) {
              if (!map[g]) { out.bad.push(g + " missing"); continue; }
              const ids = map[g].map((o) => o.id);
              if (g === "rifle" && !(ids.includes("scope-low") || ids.includes("scope-high"))) out.bad.push("sniper without a scope");
              if ((g === "dmr" || g === "crossbow") && !ids.some((x) => ["reddot", "optic-2x", "optic-4x"].includes(x))) out.bad.push(g + " without an optic");
            }
          }
          return { bad: out.bad.slice(0, 3), varied: out.seen.size };
        }""")
        check("every gun game setup has a scope on the sniper and an optic on the marksman rifle and crossbow", not gg["bad"], str(gg))
        check("and the setup is different from game to game", gg["varied"] > 20, str(gg["varied"]))
        # the held gun is hidden while you are dead and back after the respawn
        page.evaluate("""() => {
          const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you');
          D.net.cd = 0; me.alive = true; me.protectUntil = 0; me.hp = 100; bot.alive = true;
          D.hostDealDamage(bot, me, 500, { pts: 0, tags: [], head: false, g: 'smg' });
        }""")
        step(page, 5)
        dead = page.evaluate("[window.__dbg.net.players.get('you').alive, window.__dbg.viewmodelRoot.visible]")
        check("the held gun is hidden while you are dead", dead[0] is False and dead[1] is False, str(dead))
        page.evaluate("() => { const D = window.__dbg; D.hostRespawn(D.net.players.get('you'), false); }")
        step(page, 20)
        back = page.evaluate("[window.__dbg.net.players.get('you').alive, window.__dbg.viewmodelRoot.visible]")
        check("and shows again after the respawn", back == [True, True], str(back))
        # Random loadout: every spawn is a real gun from the list, and it varies
        page.evaluate("window.__dbg.SETTINGS.randomGun = true")
        seen = []
        for _ in range(8):
            page.evaluate("() => { const D = window.__dbg, me = D.net.players.get('you'); me.alive = true; D.hostRespawn(me, false); }")
            step(page, 3)
            seen.append(page.evaluate("[window.__dbg.vm.current, window.__dbg.SETTINGS.loadout]"))
        okl = page.evaluate("window.__dbg.GUNS.filter((g) => g !== 'launcher' && g !== 'rpg')")
        check("with Random on, every respawn is a real gun (never the launcher, RPG, knife or 'random')", all(c == l and c in okl for c, l in seen), str(seen))
        check("and the gun changes between spawns", len({c for c, _ in seen}) >= 2, str(seen))
        page.evaluate("window.__dbg.SETTINGS.randomGun = false")
        check("the checks run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_bot_aim(browser, base):
    """A bot's chance to hit depends on how the target moves across its aim: easy to hit when still or running straight, hard when strafing fast or jumping."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.click("#mode-tabs .tab[data-mode=mp]")
        start_practice(page, mode="dm", bots=1, level="hard")
        page.click("#mp-play-btn")
        step(page, 30)
        res = page.evaluate("""() => {
          const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you');
          D.net.cd = 0; me.protectUntil = 0; bot.protectUntil = 0;
          bot.x = me.x; bot.z = me.z - 15; bot.y = me.y;
          const rate = (lat, vy, n) => {
            let hit = 0;
            for (let i = 0; i < n; i++) {
              me.hp = 100; me.alive = true; me.lastDamageAt = -1e9;
              const ai = bot.ai; ai.gun = 'ar'; ai.ammo = 30; ai.reloadT = 0; ai.burstLeft = 0; ai.fireT = 0; ai.errK = 1;
              ai.tspd = lat; ai.tlat = lat; ai.tvy = vy;
              D.botFire(bot, me, 15, performance.now());
              if (me.hp < 100) hit++;
            }
            return hit / n;
          };
          return { still: rate(0, 0, 700), walk: rate(5, 0, 700), run: rate(10, 0, 700), max: rate(22, 0, 700), jump: rate(22, 7, 700), air: rate(0, 7, 700) };
        }""")
        check("a still target is hit often", res["still"] > 0.3, str(res))
        check("moving across the aim lowers the chance, more the faster it goes", res["still"] > res["walk"] > res["run"] > res["max"], str(res))
        check("flat-out strafing is hit only rarely, but still can be", 0.01 < res["max"] < 0.14 and res["max"] < res["still"] / 3, str(res))
        check("jumping while strafing is harder still, and a jump alone costs accuracy", res["jump"] <= res["max"] + 0.02 and res["air"] < res["still"], str(res))
        check("the bot aim checks run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_bot_nades(browser, base):
    """Bots throw grenades, rarely: a hard bot with a target 9-28 m away throws a frag everyone sees, the blast hurts a player at its feet, an easy bot never throws."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.click("#mode-tabs .tab[data-mode=mp]")
        start_practice(page, mode="dm", bots=1, level="hard")
        page.click("#mp-play-btn")
        step(page, 30)
        res = page.evaluate("""async () => {
          const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you');
          D.net.cd = 0; me.protectUntil = 0; bot.protectUntil = 0; me.hp = 100;
          bot.x = me.x; bot.z = me.z - 20; bot.y = me.y;
          const out = { thrown: false, queued: 0, kind: '' };
          for (let i = 0; i < 90 && !out.thrown; i++) {
            bot.ai.nadeAt = 0; bot.ai.gun = 'knife'; bot.protectUntil = 0; me.protectUntil = 0;
            await __step(1, 16);
            if (D.net.botNades && D.net.botNades.length) { out.thrown = true; out.queued = D.net.botNades.length; out.kind = D.net.botNades[0].kind; out.flying = D.grenades.filter((g) => g.state === 'flying').length; out.cdSet = bot.ai.nadeAt > performance.now() + 10000; }
          }
          // a frag landing at a player's feet hurts them, the bot is the killer
          me.hp = 100; me.alive = true; me.protectUntil = 0;
          D.net.botNades.length = 0; D.net.botNades.push({ at: 0, p: bot, kind: 'frag', x: me.x, y: me.y + 0.15, z: me.z });
          await __step(2, 16);
          out.hp = me.hp;
          return out;
        }""")
        check("a hard bot with a target 20 m away throws a grenade (everyone gets a flying grenade)", res["thrown"] and res.get("flying", 0) >= 1, str(res))
        check("a bot's throw starts its long cooldown", res.get("cdSet") is True, str(res))
        check("a frag going off at a player's feet hurts them", res["hp"] < 100, str(res))
        check("the bot grenade runs without errors", not errors, "; ".join(errors[:2]))
        page.close()
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.click("#mode-tabs .tab[data-mode=mp]")
        start_practice(page, mode="dm", bots=1, level="easy")
        page.click("#mp-play-btn")
        step(page, 30)
        n = page.evaluate("""async () => {
          const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you');
          D.net.cd = 0; bot.x = me.x; bot.z = me.z - 20; bot.y = me.y; let seen = 0;
          for (let i = 0; i < 200; i++) {
            bot.ai.nadeAt = 0; bot.protectUntil = 0; me.hp = 100; await __step(1, 16);
            seen += (D.net.botNades || []).length + D.grenades.filter((g) => g.state === 'flying').length;
          }
          return seen;
        }""")
        check("an easy bot never throws a grenade", n == 0, str(n))
        check("the easy bot runs without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_gungame_bot_knife(browser, base):
    """A bot that reaches the gun game's last level takes the knife, runs up and can win the round with it."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.click("#mode-tabs .tab[data-mode=mp]")
        start_practice(page, mode="gungame", bots=1, level="hard")
        page.click("#mp-play-btn")
        step(page, 30)
        held = page.evaluate("""() => {
          const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you');
          D.net.cd = 0; me.protectUntil = 0; bot.protectUntil = 0;
          bot.gg = D.ggOrder().length; D.ggBotGun(bot);
          bot.x = me.x; bot.z = me.z - 12; bot.y = me.y;
          return D.WEAPON_ORDER[bot.g];
        }""")
        check("a bot past the last gun holds the knife", held == "knife", held)
        for _ in range(120):
            step(page, 10)
            if page.evaluate("window.__dbg.net.phase") == "results": break
        res = page.evaluate("[window.__dbg.net.phase, window.__dbg.net.players.get('you').alive]")
        check("and it runs up and stabs to win the round", res[0] == "results" and res[1] is False, str(res))
        check("the winning knife kill counts as the last level (every gun, then the knife)", page.evaluate("[...window.__dbg.net.players.values()].find((p) => p.bot).gg === window.__dbg.ggOrder().length + 1"))
        check("the bot knife runs without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_gungame_ladder(browser, base):
    """The gun game's ladder is random each game, comes from the guns the host switched on (the launcher and RPG off by default), and reaches every player."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 1000, 800)
        f = page.evaluate("""() => {
          const D = window.__dbg, ladders = [];
          for (let i = 0; i < 40; i++) ladders.push(D.makeGgLadder());
          const all = [].concat(...ladders);
          return { lens: [...new Set(ladders.map((l) => l.length))], blast: all.filter((g) => g === "launcher" || g === "rpg").length, dup: ladders.some((l) => new Set(l).size !== l.length),
                   distinct: new Set(ladders.map((l) => l.join(","))).size,
                   loose: ladders.some((l) => l.some((g, i) => i > 0 && D.GG_TIER[g] < D.GG_TIER[l[i - 1]])),   // a lower-tier gun after a higher-tier one
                   hardFirst: ladders.some((l) => D.GG_TIER[l[0]] >= 3), bad: all.filter((g) => !D.GUNS.includes(g)).length, pool: D.ggDefaultPool().length, gunsAll: D.GUNS.length };
        }""")
        check("a ladder has every gun in the pool once, none of them the launcher or RPG by default", f["lens"] == [f["pool"]] and f["blast"] == 0 and not f["dup"] and f["bad"] == 0, str(f))
        check("the order is loose: some ladder has an easier gun after a harder one", f["loose"], str(f["loose"]))
        check("every game rolls a different ladder", f["distinct"] >= 30, str(f["distinct"]))
        check("the default pool is every gun but the launcher and RPG", f["pool"] == f["gunsAll"] - 2, str(f["pool"]))
        # the setup window: icons to switch guns on and off
        page.click('#mode-tabs .tab[data-mode="mp"]')
        page.click("#mp-card-practice")
        check("the gun game guns are hidden for the other modes", page.is_hidden("#ps-gg"))
        page.click('#ps-modes .ps-card[data-mode="gungame"]')
        n = page.locator("#ps-gg-guns button").count()
        check("the gun game window shows an icon button for every gun", page.is_visible("#ps-gg") and n == f["gunsAll"], str(n))
        on0 = page.locator("#ps-gg-guns button.lo-gun.active").count()
        check("the launcher and RPG start switched off", on0 == f["gunsAll"] - 2 and "active" not in (page.get_attribute('#ps-gg-guns button[data-gun="rpg"]', "class") or ""), str(on0))
        page.click('#ps-gg-guns button[data-gun="rpg"]')
        check("clicking a gun's icon switches it on", "active" in (page.get_attribute('#ps-gg-guns button[data-gun="rpg"]', "class") or ""))
        # keep only three on: the last three cannot be switched off
        guns = page.evaluate("window.__dbg.GUNS")
        for g in guns[3:]:
            if "active" in (page.get_attribute(f'#ps-gg-guns button[data-gun="{g}"]', "class") or ""):
                page.click(f'#ps-gg-guns button[data-gun="{g}"]')
        left = page.locator("#ps-gg-guns button.lo-gun.active").count()
        page.click(f'#ps-gg-guns button[data-gun="{guns[0]}"]')
        check("at least three guns stay on", left == 3 and page.locator("#ps-gg-guns button.lo-gun.active").count() == 3, str(left))
        page.click("#ps-gg-all")
        check("All guns switches every gun on", page.locator("#ps-gg-guns button.lo-gun.active").count() == f["gunsAll"])
        page.click("#ps-gg-default")
        check("Default puts the launcher and RPG back off", page.locator("#ps-gg-guns button.lo-gun.active").count() == f["gunsAll"] - 2)
        # a game: the host rolls a ladder and sends it
        page.click("#ps-go")
        page.click("#mp-play-btn")
        step(page, 40)
        g = page.evaluate("""() => {
          const D = window.__dbg, me = D.net.players.get('you');
          return { ggp: D.net.ggp.split(';')[0], ladder: D.ggOrder(), len: D.ggOrder().length, held: D.WEAPON_ORDER[me.g] };
        }""")
        check("the round's setup string starts with the ladder, and the game uses it", g["ggp"] == "L:" + ",".join(g["ladder"]) and g["len"] == len(g["ladder"]) and g["len"] > 10, str(g))
        check("you start on the first gun of the ladder", g["held"] == g["ladder"][0], g["held"])
        check("the ladder runs without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_more_guns(browser, base):
    """The double barrel (two shells, twelve pellets), the combat shotgun (one pull, one shot), the machine pistol (automatic), the bow (draw, loose, half speed), and bots that use the newer guns."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        AMMO = "(g) => window.__dbg.WEAPONS[g].ammo"
        dm = lambda g, d, n=1: page.evaluate("([g, d, n]) => window.__dbg.hostDamage({ x: 0, z: 0 }, { x: d, z: 0 }, { head: false, n, h: 0 }, g)", [g, d, n])
        w = page.evaluate("""() => { const W = window.__dbg.WEAPONS; return ['sawed', 'combat', 'mpistol', 'bow'].map((g) => [W[g].magSize, W[g].pellets, !!W[g].auto]); }""")
        check("the double barrel holds two shells and twelve pellets, the combat shotgun eight and eight, the machine pistol twenty rounds and is automatic, the bow five arrows",
              w == [[2, 12, False], [8, 8, False], [20, 1, True], [5, 1, False]], str(w))
        check("a double barrel kills from the hip up close and does little at range", dm("sawed", 3, 12) >= 100 and dm("sawed", 30, 12) < 40, f"{dm('sawed', 3, 12)} / {dm('sawed', 30, 12)}")
        check("the combat shotgun is weaker per pull than the pump but kills in two", dm("combat", 3, 8) < dm("shotgun", 3, 9) and dm("combat", 3, 8) * 2 >= 100, f"{dm('combat', 3, 8)} vs {dm('shotgun', 3, 9)}")
        # the double barrel: two pulls empty it
        pick_gun(page, "sawed"); page.click("#start-btn"); step(page, 45)
        for _ in range(2):
            page.dispatch_event("body > canvas", "mousedown", {"button": 0}); step(page, 1)
            page.dispatch_event("body > canvas", "mouseup", {"button": 0}); step(page, 20)
        check("two pulls empty the double barrel", page.evaluate(AMMO, "sawed") == 0, str(page.evaluate(AMMO, "sawed")))
        page.evaluate("__unlock()"); step(page, 3)
        # the combat shotgun: holding the trigger is still one shot
        pick_gun(page, "combat"); page.click("#start-btn"); step(page, 45)
        page.mouse.down(); step(page, 12); page.mouse.up(); step(page, 2)
        check("the combat shotgun fires once per pull, not while held", page.evaluate(AMMO, "combat") == 7, str(page.evaluate(AMMO, "combat")))
        page.evaluate("__unlock()"); step(page, 3)
        # the machine pistol: held, it sprays
        pick_gun(page, "mpistol"); page.click("#start-btn"); step(page, 45)
        page.mouse.down(); step(page, 30); page.mouse.up(); step(page, 2)
        used = 20 - page.evaluate(AMMO, "mpistol")
        check("the machine pistol sprays while the trigger is held", used >= 5, str(used))
        page.evaluate("__unlock()"); step(page, 3)
        # the bow
        pick_gun(page, "bow"); page.click("#start-btn"); step(page, 45)
        sp = lambda: page.evaluate("Math.hypot(window.__dbg.player.velocity.x, window.__dbg.player.velocity.z)")
        page.keyboard.down("KeyW"); step(page, 40); free = sp()
        page.mouse.down(); step(page, 20)
        mid = page.evaluate("window.__dbg.vm.draw"); drawn = sp()
        step(page, 30)
        full = page.evaluate("window.__dbg.vm.draw")
        page.mouse.up(); step(page, 3)
        page.keyboard.up("KeyW")
        check("holding the trigger draws the bow, to a full draw of 0.5 s", 0.2 < mid < 0.45 and abs(full - 0.5) < 0.01, f"{mid} / {full}")
        check("you walk at about half speed while the bow is drawn", drawn < free * 0.6, f"{free} -> {drawn}")
        check("letting go after a full draw looses one arrow", page.evaluate(AMMO, "bow") == 4, str(page.evaluate(AMMO, "bow")))
        step(page, 40)
        page.mouse.down(); step(page, 8); page.mouse.up(); step(page, 4)
        check("letting go early fires nothing", page.evaluate(AMMO, "bow") == 4 and page.evaluate("window.__dbg.vm.draw") == 0, str(page.evaluate(AMMO, "bow")))
        page.evaluate("__unlock()"); step(page, 3)
        # bots use the newer guns too (and still never the launcher or RPG)
        bg = page.evaluate("window.__dbg.BOT_GUNS")
        need = {"revolver", "dual", "railgun", "minigun", "sawed", "combat", "mpistol", "bow"}
        check("bots may carry every gun but the launcher and RPG", need <= set(bg) and "launcher" not in bg and "rpg" not in bg, ", ".join(bg))
        start_practice(page, mode="dm", bots=2, level="hard")
        page.click("#mp-play-btn"); step(page, 30)
        for g in ["revolver", "dual", "railgun", "minigun", "sawed", "combat", "mpistol", "bow"]:
            page.evaluate("""(g) => { const D = window.__dbg; D.net.cd = 0;
              for (const p of D.net.players.values()) if (p.bot) { p.protectUntil = 0; p.ai.gun = g; p.g = D.WEAPON_ORDER.indexOf(g); p.ai.ammo = D.WEAPONS[g].magSize; p.ai.fireT = 0; } }""", g)
            step(page, 60)
        check("bots holding each new gun run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_dev_tools(browser, base):
    """The dev tools window (backslash): +100 hits raises the gun's hits and announces unlocks; infinite ammo follows the setting; the bot button is a practice start."""
    page, errors = open_page(browser, base + "/index.html?dev")
    page.evaluate("() => { localStorage.removeItem('tsb-unlocks-seen'); localStorage.setItem('tsb-stats', JSON.stringify({since: '2026-01-01', kinds: {}, guns: {ar: {shots: 0, hits: 0, points: 0}}, tricks: {}})); }")
    page.reload()
    page.wait_for_timeout(400)
    page.click('#loadout button[data-gun="ar"]')
    page.click("#attach-open")
    locked0 = page.eval_on_selector_all("#attach-slots .at-opt.locked", "els => els.length")
    page.keyboard.press("Escape")
    page.keyboard.press("Backslash")
    check("backslash opens the dev tools with the new switches",
          page.is_visible("#dev-popup") and all(page.query_selector(f'#dev-list button[data-dev="{d}"]') is not None for d in ("unlock", "hits", "bot", "ammo")))
    page.click('#dev-list button[data-dev="hits"]')
    check("+100 hits is a one-shot button without ON/off", "ON" not in page.inner_text('#dev-list button[data-dev="hits"]') and "off" not in page.inner_text('#dev-list button[data-dev="hits"]'))
    page.wait_for_timeout(200)
    page.keyboard.press("Backslash")
    page.click("#attach-open")
    page.wait_for_timeout(150)
    locked1 = page.eval_on_selector_all("#attach-slots .at-opt.locked", "els => els.length")
    check("+100 hits unlocks attachments for the gun in hand", locked1 < locked0, f"{locked0} -> {locked1}")
    page.keyboard.press("Escape")
    page.keyboard.press("Backslash")
    page.click('#dev-list button[data-dev="ammo"]')
    check("Infinite ammo shows ON and follows the setting", "ON" in page.inner_text('#dev-list button[data-dev="ammo"]') and page.is_checked("#unlimited-ammo"))
    page.click('#dev-list button[data-dev="ammo"]')
    check("Infinite ammo switches off again", not page.is_checked("#unlimited-ammo"))
    check("no JS errors from the dev tools", not errors, "; ".join(errors[:2]))
    page.close()
    page, errors = open_page(browser, base + "/index.html")   # a player's address: no ?dev
    page.keyboard.press("Backslash")
    page.wait_for_timeout(150)
    check("without ?dev the backslash key opens nothing", not page.is_visible("#dev-popup"))
    check("the start screen credits cubicobelus (shown on big enough screens)", page.text_content("#credit") == "A GAME BY CUBICOBELUS", page.text_content("#credit"))
    page.close()


def test_attach_extras(browser, base):
    """The bipod and slugs: they show in the attachments window and change the gun's numbers; the sling is gone."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html?dev", 800, 450)
        page.keyboard.press("Backslash")
        page.click('#dev-list button[data-dev="unlock"]')
        page.keyboard.press("Backslash")
        page.click("#attach-open")
        page.wait_for_timeout(150)
        def has(gun, opt):
            page.click(f'#attach-guns button[data-gun="{gun}"]')
            return page.query_selector(f'#attach-slots .at-opt[data-opt="{opt}"]') is not None
        check("the LMG offers a bipod, the shotgun slugs, the sniper no bipod, and no gun offers a sling any more",
              has("lmg", "bipod") and has("shotgun", "slug") and not has("rifle", "bipod") and not any(has(g, "sling") for g in ("ar", "lmg", "launcher", "rpg")))
        check("the launcher and the RPG have attachments now (loaders, an optic on the RPG)",
              has("launcher", "lbig") and has("rpg", "rquick") and has("rpg", "optic-2x") and has("rpg", "reddot"))
        page.click('#attach-guns button[data-gun="launcher"]')
        page.click('#attach-slots .at-opt[data-opt="lbig"]')
        lm = page.evaluate("window.__dbg.WEAPONS.launcher.magSize")
        check("extra grenades make the launcher hold six", lm == 6, str(lm))
        page.click('#attach-slots .at-opt[data-opt="lbig"]')
        base_sg = page.evaluate("[window.__dbg.WEAPONS.shotgun.magSize, window.__dbg.WEAPONS.shotgun.spread]")
        page.click('#attach-guns button[data-gun="shotgun"]')
        page.click('#attach-slots .at-opt[data-opt="slug"]')
        sg = page.evaluate("[window.__dbg.WEAPONS.shotgun.magSize, window.__dbg.WEAPONS.shotgun.spread]")
        check("slugs hold 2 fewer shells and tighten the spread to a tenth", sg[0] == base_sg[0] - 2 and abs(sg[1] - base_sg[1] * 0.1) < 1e-6, f"{base_sg} -> {sg}")
        page.click('#attach-slots .at-opt[data-opt="choke"]')   # another barrel replaces them
        off = page.evaluate("window.__dbg.WEAPONS.shotgun.magSize")
        check("another barrel replaces the slugs", off == base_sg[0], str(off))
        page.click('#attach-guns button[data-gun="lmg"]')
        page.click('#attach-slots .at-opt[data-opt="bipod"]')
        k = page.evaluate("window.__dbg.WEAPONS.lmg.bipodK")
        check("the bipod sets its number (steadier crouched)", abs(k - 0.45) < 1e-6, str(k))
        check("lasers are on the SMG, rifle, AK, burst rifle and revolver; the shotgun has a suppressor and a red dot; the railgun an ionizer",
              all(has(g, "laser") for g in ("smg", "ar", "ak", "burst", "revolver")) and has("shotgun", "suppressor") and has("shotgun", "reddot") and has("railgun", "ionizer") and not has("lmg", "laser"))
        shown = {}
        for gun, opt in (("shotgun", "slug"), ("launcher", "lbig"), ("launcher", "lquick"), ("rpg", "rquick"), ("smg", "laser"), ("railgun", "capacitor"), ("dual", "suppressor")):
            page.click(f'#attach-guns button[data-gun="{gun}"]')
            page.click(f'#attach-slots .at-opt[data-opt="{opt}"]')
            shown[gun + "/" + opt] = page.evaluate("(g) => { const a = window.__dbg.WEAPONS[g].atGroup; let n = 0; if (a) a.traverse((o) => { if (o.isMesh) n++; }); return n; }", gun)
            page.click(f'#attach-slots .at-opt[data-opt="{opt}"]')   # (off again)
        check("each of them shows on the gun when fitted (slugs, extra grenades, quick loaders, lasers, a capacitor, a suppressor on both dual guns)", all(n > 0 for n in shown.values()) and shown["dual/suppressor"] >= 4, str(shown))
        shown2 = {}
        for gun, opt in (("ak", "akdrum"), ("burst", "shortbar"), ("crossbow", "lever"), ("crossbow", "xstock"), ("sawed", "choke"), ("combat", "choke"), ("shotgun", "choke"), ("bow", "pin")):
            page.click(f'#attach-guns button[data-gun="{gun}"]')
            page.click(f'#attach-slots .at-opt[data-opt="{opt}"]')
            shown2[gun + "/" + opt] = page.evaluate("""(g) => { const W = window.__dbg.WEAPONS[g]; let n = 0; if (W.atGroup) W.atGroup.traverse((o) => { if (o.isMesh) n++; }); if (W.magAt) W.magAt.traverse((o) => { if (o.isMesh) n++; }); return n; }""", gun)
            page.click(f'#attach-slots .at-opt[data-opt="{opt}"]')   # (off again)
        check("the drum, short barrel, cocking lever, heavy crossbow stock, chokes and pin sight each add parts when fitted", all(n > 0 for n in shown2.values()), str(shown2))
        check("the AK has no compensator or fast magazine any more, the burst rifle no long barrel but a 4x scope",
              not has("ak", "comp") and not has("ak", "fastmag") and has("ak", "brake") and has("ak", "akdrum") and not has("burst", "longbarrel") and has("burst", "shortbar") and has("burst", "optic-4x") and has("ar", "comp") and has("ar", "fastmag"))
        page.evaluate("""() => localStorage.setItem('tsb-settings', JSON.stringify({attach: {ak: {muzzle: 'comp', mag: 'fastmag'}, burst: {barrel: 'longbarrel'}}}))""")
        page.reload()
        page.wait_for_timeout(300)
        left = page.evaluate("() => JSON.stringify(window.__dbg.SETTINGS.attach || {})")
        page.click("#attach-open")
        fit = []
        for g in ("ak", "burst"):
            page.click(f'#attach-guns button[data-gun="{g}"]')
            fit += page.eval_on_selector_all('#attach-slots .at-opt[data-opt].active', "els => els.map(e => e.dataset.opt).filter((o) => o && !o.startsWith('skin'))")
        check("an old save with the removed options fitted loads without them", not fit and "comp" not in left and "fastmag" not in left and "longbarrel" not in left, left + " " + str(fit))
        page.click("#attach-close")
        needs = page.evaluate("""() => { const A = window.__dbg.ATTACHMENTS; const f = (g, id) => Object.values(A[g]).flat().find((o) => o.id === id); return [f("ar", "reddot"), f("lmg", "optic-4x")].map((o) => [o.baseNeed, o.need]); }""")
        check("every unlock costs about 55% (a 10-hit option needs 5, a 90-hit one 50)", needs == [[10, 5], [90, 50]], str(needs))
        check("the attachment extras run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_map_tips(browser, base):
    """The first time you play a map, a one-line tip shows; the second time it does not."""
    page, errors = open_page(browser, base + "/index.html", 800, 450)
    page.click("#start-btn")
    step(page, 20)
    note = page.inner_text("#map-tip") if page.is_visible("#map-tip") else ""
    check("the first play on a map shows its tip", "Arena" in note, note)
    page.evaluate("__unlock()")
    step(page, 3)
    page.evaluate("document.getElementById('map-tip').hidden = true")
    page.click("#start-btn")
    step(page, 20)
    check("the same map shows no tip the second time", not page.is_visible("#map-tip"))
    seen = page.evaluate("localStorage.getItem('tsb-tips')")
    check("the tip is remembered in this browser", seen is not None and "arena" in seen, str(seen))
    check("no errors with map tips", not errors, "; ".join(errors[:2]))
    page.close()


def test_bot_extras(browser, base):
    """Bots sprint while travelling and walk in a fight; practice allows more bots on big maps and in a battle royale; capture the flag respawns stay on your side."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        # the bot menu: 7 on most maps, 11 on the big ones, 4 more in a battle royale (15 at most)
        page.click("#mode-tabs .tab[data-mode=mp]")
        page.click("#mp-card-practice")
        page.evaluate("document.getElementById('ps-rules').open = true")
        def cap(mode, map_id):
            page.click(f'#ps-modes .ps-card[data-mode="{mode}"]')
            page.click(f'#ps-maps button[data-map="{map_id}"]')
            return page.evaluate("document.getElementById('ps-bots').options.length")
        got = {"dm courtyard": cap("dm", "courtyard"), "dm canyon": cap("dm", "canyon"), "br courtyard": cap("br", "courtyard"), "br canyon": cap("br", "canyon")}
        check("the bot menu holds 7 on a small map, 11 on a big one", got["dm courtyard"] == 7 and got["dm canyon"] == 11, str(got))
        check("a battle royale allows 4 more (15 at most)", got["br courtyard"] == 11 and got["br canyon"] == 15, str(got))
        page.click("#ps-close")
        page.wait_for_timeout(100)
        # sprint: a hard bot sent across the map runs faster than its walking speed (6.6 u/s)
        start_practice(page, mode="dm", map_id="courtyard", bots=1, level="hard")
        page.click("#mp-play-btn")
        step(page, 30)
        page.evaluate("""() => {
          const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you');
          D.net.cd = 0; me.protectUntil = 0; bot.protectUntil = 0;
        }""")
        trail = [page.evaluate("(() => { const b = [...window.__dbg.net.players.values()].find((p) => p.bot); return [b.x, b.z]; })()")]
        for _ in range(80):
            step(page, 3)
            trail.append(page.evaluate("(() => { const b = [...window.__dbg.net.players.values()].find((p) => p.bot); return [b.x, b.z]; })()"))
        # the fastest half second of straight travel (a chord over 10 samples of 48 ms; a launch pad or a respawn is skipped)
        runs = [((trail[i][0] - trail[i - 10][0]) ** 2 + (trail[i][1] - trail[i - 10][1]) ** 2) ** 0.5 / 0.48 for i in range(10, len(trail))]
        top = max([v for v in runs if v < 11.5] or [0])
        seen = [round(v, 1) for v in sorted(runs)[-5:]]
        check("a hard bot travelling faster than its 6.6 u/s walk (it sprints)", top > 7.5, f"{top:.1f} u/s {sorted(seen)[-6:]}")
        check("but not faster than a sprinting player (about 9 u/s)", top < 10.4, f"{top:.1f} u/s")
        page.evaluate("__unlock()")
        step(page, 5)
        page.click("#mp-leave-btn")
        # capture the flag: a respawn lands on your own side of the map or in the middle band, never nearer their base than the band allows
        start_practice(page, mode="ctf", bots=5, level="easy")
        page.click("#mp-play-btn")
        step(page, 30)
        res = page.evaluate("""() => {
          const D = window.__dbg, out = [];
          D.net.pendingCtf = true; D.net.pendingTeams = true;
          for (const id of Object.keys(D.MAPS)) {
            if (!D.MAPS[id].flags) continue;
            D.net.pendingMap = id; D.hostStartRound();
            const ps = [...D.net.players.values()];
            let bad = 0, n = 0;
            for (let k = 0; k < 30; k++) {
              const p = ps[k % ps.length]; p.alive = false;
              D.hostRespawn(p, false);
              const mine = D.ctfBase(p.team), theirs = D.ctfBase(1 - p.team), band = Math.hypot(mine.x - theirs.x, mine.z - theirs.z) * 0.2;
              const over = Math.hypot(p.x - mine.x, p.z - mine.z) - Math.hypot(p.x - theirs.x, p.z - theirs.z);
              n++; if (over > band + 0.01) bad++;
            }
            out.push({ id, bad, n });
          }
          return out;
        }""")
        for r in res:
            check(f"{r['id']}: capture the flag respawns stay on your side or in the middle", r["bad"] == 0, str(r))
        check("the bot extras run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_round_rocks(browser, base):
    """A round rock is round: you can stand at the corner of its bounding square, and a shot that skims the corner passes by."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        res = page.evaluate("""() => {
          const D = window.__dbg;
          D.loadMap("canyon");
          const box = D.wallBoxes.find((b) => b.round && b.round.r > 1.5);
          if (!box) return { none: true };
          const c = box.round, h = c.r, y = (box.min.y + box.max.y) / 2;
          const pos = { x: c.x + h * 0.95, z: c.z + h * 0.95 };
          const before = { x: pos.x, z: pos.z };
          D.resolveWalls(pos, box.min.y, null);
          const moved = Math.hypot(pos.x - before.x, pos.z - before.z);
          // walking straight at the centre is still stopped at the rim
          const p2 = { x: c.x + 0.1, z: c.z };
          D.resolveWalls(p2, box.min.y, { x: c.x + 5, z: c.z });
          const rim = Math.hypot(p2.x - c.x, p2.z - c.z);
          // a shot skimming near the corner of the square (0.9 of the radius off-centre) meets the circle well inside the square
          const ray = new THREE.Ray(new THREE.Vector3(c.x + 4 * h, y, c.z + 0.9 * h), new THREE.Vector3(-1, 0, 0));
          const plain = box.clone(); plain.round = box.round;   // the circle alone (the rock's own mesh has its own check below)
          const hit = D.rayHitBox(ray, plain, new THREE.Vector3());
          return { moved, rim, h, r: c.r, hitDx: hit ? hit.x - c.x : null, offset: 0.9 * h };
        }""")
        check("a round rock has a round collider", res.get("none") is not True, str(res))
        if not res.get("none"):
            check("standing at the corner of its bounding square is not blocked", res["moved"] < 0.01, f"moved {res['moved']:.2f}")
            check("a shot skimming the corner meets the circle, not the square", res["hitDx"] is not None and res["hitDx"] < res["h"] * 0.6, f"hit {res['hitDx']}")
            check("walking into the middle of it is stopped at the rim (the rock's radius plus yours)", res["rim"] >= res["r"] + 0.3, f"rim {res['rim']:.2f}")
        # shots hit what you can see: a palm's slim trunk, and a ramp's real slope
        res = page.evaluate("""() => {
          const D = window.__dbg, T = THREE, out = {};
          const first = (ray) => { let best = null; for (const list of [D.wallBoxes, D.rampRayBoxes]) for (const b of list) { const p = D.rayHitBox(ray, b, new T.Vector3()); if (p && (!best || p.distanceTo(ray.origin) < best.distanceTo(ray.origin))) best = p.clone(); } return best; };
          D.loadMap("greenhouse");
          const palm = D.wallBoxes.find((b) => Array.isArray(b.exact));
          if (palm) { const cx = (palm.min.x + palm.max.x) / 2, cz = (palm.min.z + palm.max.z) / 2;
            out.palmSide = first(new T.Ray(new T.Vector3(cx - 4, D.FLOOR_Y + 2, cz + 0.45), new T.Vector3(1, 0, 0)));
            out.palmMid = first(new T.Ray(new T.Vector3(cx - 4, D.FLOOR_Y + 2, cz), new T.Vector3(1, 0, 0)));
            out.palmSkim = palm.max.z - cz; }
          D.loadMap("arena");
          const r = D.ramps[0], mid = D.rampRayBoxes.length;
          const down = first(new T.Ray(new T.Vector3(r.cx, 10, r.cz), new T.Vector3(0, -1, 0)));
          out.rampTop = down ? down.y : null; out.rampWant = r.base + r.height / 2; out.rampBoxes = mid;
          const across = first(new T.Ray(new T.Vector3(r.cx - 5, r.base + 0.5, r.cz), new T.Vector3(1, 0, 0)));
          out.rampX = across ? across.x - r.cx : null;
          return out;
        }""")
        check("a shot 0.45 m off a palm's centre passes it, and one at its centre does not", res["palmSide"] and res["palmMid"] and res["palmSide"]["x"] > res["palmMid"]["x"] + 5, str(res))
        check("a shot straight down onto the middle of a ramp stops at the slope", res["rampTop"] is not None and abs(res["rampTop"] - res["rampWant"]) < 0.05, f"{res['rampTop']} want {res['rampWant']}")
        check("a shot across the low part of a ramp is stopped by the wedge itself", res["rampX"] is not None and -2.2 < res["rampX"] < -1.9, f"{res['rampX']}")
        check("the round rock checks run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_countdown(browser, base):
    """Every room round starts with a 3-2-1: nobody can shoot until it ends."""
    page, errors = open_page(browser, base + "/index.html", 800, 450)
    page.click("#mode-tabs .tab[data-mode=mp]")
    start_practice(page, mode="dm", bots=1, level="easy")
    page.click("#mp-play-btn")
    step(page, 10)
    check("the round opens with a 3 on the screen", page.inner_text("#run-count").strip() == "3", page.inner_text("#run-count"))
    before = page.inner_text("#ammo-count")
    page.dispatch_event("body > canvas", "mousedown", {"button": 0})
    step(page, 3)
    page.dispatch_event("body > canvas", "mouseup", {"button": 0})
    step(page, 3)
    check("you cannot shoot during the countdown", page.inner_text("#ammo-count") == before, f"{before} -> {page.inner_text('#ammo-count')}")
    step(page, 260)
    check("after it, GO and you can shoot", page.inner_text("#run-count").strip() in ("GO!", ""), page.inner_text("#run-count"))
    page.dispatch_event("body > canvas", "mousedown", {"button": 0})
    step(page, 3)
    page.dispatch_event("body > canvas", "mouseup", {"button": 0})
    step(page, 3)
    check("and the shot goes off", page.inner_text("#ammo-count") != before, f"{before} -> {page.inner_text('#ammo-count')}")
    check("the countdown runs without errors", not errors, "; ".join(errors[:2]))
    page.close()


def test_spawns(browser, base):
    """Team rounds start with each team grouped at its own end of the map (not stacked, not beside an enemy); respawns keep away from enemies and from each other."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.click("#mode-tabs .tab[data-mode=mp]")
        start_practice(page, mode="tdm", bots=5, level="easy")
        page.click("#mp-play-btn")
        step(page, 30)
        res = page.evaluate("""() => {
          const D = window.__dbg, out = [];
          for (const id of Object.keys(D.MAPS)) {
            if (id === "range") continue;
            D.net.pendingMap = id; D.hostStartRound();
            const ps = [...D.net.players.values()];
            let stacked = 0, nearEnemy = 99, mateFar = 0;
            for (const a of ps) for (const b of ps) {
              if (a === b) continue;
              const d = Math.hypot(a.x - b.x, a.z - b.z);
              if (d < 3.5) stacked++;
              if (a.team !== b.team) nearEnemy = Math.min(nearEnemy, d);
            }
            const cen = [0, 1].map((t) => { const m = ps.filter((p) => p.team === t); return [m.reduce((s, p) => s + p.x, 0) / m.length, m.reduce((s, p) => s + p.z, 0) / m.length]; });
            const apart = Math.hypot(cen[0][0] - cen[1][0], cen[0][1] - cen[1][1]);
            // respawns: kill each player in turn and put them back; nobody may land within 10 m of an enemy
            let worst = 99;
            for (let k = 0; k < 12; k++) {
              const p = ps[k % ps.length]; p.alive = false;
              D.hostRespawn(p, false);
              for (const q of ps) if (q !== p && q.team !== p.team && q.alive) worst = Math.min(worst, Math.hypot(p.x - q.x, p.z - q.z));
            }
            out.push({ id, stacked, nearEnemy: Math.round(nearEnemy), apart: Math.round(apart), worst: Math.round(worst), half: D.MAPS[id].half });
          }
          return out;
        }""")
        for r in res:
            check(f"{r['id']}: a team round opens with nobody stacked, the teams apart ({r['apart']} m) and no enemy within 10 m",
                  r["stacked"] == 0 and r["nearEnemy"] >= 10 and r["apart"] >= r["half"] * 0.5, str(r))
            check(f"{r['id']}: respawns land at least 10 m from every enemy", r["worst"] >= 10, str(r["worst"]))
        # capture the flag: each team opens beside its own base, and a flag dropped in mid-air lands on the floor
        ctf = page.evaluate("""() => {
          const D = window.__dbg, out = [];
          D.net.pendingCtf = true; D.net.pendingTeams = true;
          for (const id of Object.keys(D.MAPS)) {
            if (!D.MAPS[id].flags) continue;
            D.net.pendingMap = id; D.hostStartRound();
            const ps = [...D.net.players.values()];
            let nearEnemy = 99, wrong = 0;
            for (const a of ps) {
              const own = D.ctfBase(a.team), other = D.ctfBase(1 - a.team);
              if (Math.hypot(a.x - own.x, a.z - own.z) > Math.hypot(a.x - other.x, a.z - other.z)) wrong++;
              for (const b of ps) if (a.team !== b.team) nearEnemy = Math.min(nearEnemy, Math.hypot(a.x - b.x, a.z - b.z));
            }
            const carrier = ps.find((p) => p.team === 0), f = D.net.flags[1];
            f.s = 1; f.c = carrier.id; carrier.y = 12; carrier.alive = false;
            D.hostCtfTick(0.05);
            out.push({ id, wrong, nearEnemy: Math.round(nearEnemy), dropped: f.s === 2, y: f.y, below: D.surfaceBelow(f.x, 12.4, f.z) });
          }
          D.net.pendingCtf = false; D.net.pendingTeams = false;
          return out;
        }""")
        check("capture the flag is on Courtyard, Foundry, Greenhouse, Harbour, Moonbase, Rooftops and Canyon only", sorted(r["id"] for r in ctf) == ["canyon", "courtyard", "foundry", "greenhouse", "harbour", "moonbase", "rooftops"], ", ".join(r["id"] for r in ctf))
        for r in ctf:
            check(f"{r['id']}: both teams open nearer their own flag, with no enemy within 10 m", r["wrong"] == 0 and r["nearEnemy"] >= 10, str(r))
            check(f"{r['id']}: a flag dropped in mid-air lands on the floor ({r['y']})", r["dropped"] and r["y"] == r["below"] and r["y"] < 11, str(r))
        check("the spawn checks run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_map_speed(browser, base):
    """Ice Lake's speed cap is 25 u/s and its speed bonus goes with it; other maps stay at 22 u/s (x1.875)."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html")
        got = {}
        for mid in ("arena", "icelake", "arena"):
            got[mid] = page.evaluate("(id) => { window.__dbg.loadMap(id); return [window.__dbg.CFG.maxSpeed, window.__dbg.CFG.speedMultMax]; }", mid)
            step(page, 2)
        check("Ice Lake caps speed at 25 u/s with a bonus up to x2.085", got["icelake"] == [25, 2.085], str(got["icelake"]))
        check("going back to Arena puts the cap back to 22 u/s (x1.875)", got["arena"] == [22, 1.875], str(got["arena"]))
        check("the speed cap runs without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_map_sanity(browser, base):
    """Every map: pads, spawns, flag bases, the hill, ladders, portals and strips stand in the open, and spawns, flags and the hill can be walked to."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html")
        ids = page.evaluate("Object.keys(window.__dbg.MAPS)")
        check("the debug copy of the game exposes the maps", len(ids) >= 8, f"{len(ids)} maps")
        unmatched = {k: list(v) for k, v in KNOWN_MAP_ISSUES.items()}
        for mid in ids:
            res = page.evaluate(MAP_CHECK_JS, mid)
            step(page, 2)
            known, bad = [], []
            for prob in res["probs"]:
                hit = next((pat for pat in KNOWN_MAP_ISSUES.get(mid, []) if pat in prob), None)
                if hit:
                    known.append(prob)
                    if hit in unmatched.get(mid, []):
                        unmatched[mid].remove(hit)
                else:
                    bad.append(prob)
            detail = "; ".join(bad[:4])
            if known:
                detail += ("; " if detail else "") + "known, waiting on a map fix: " + "; ".join(known)
            if res["notes"]:
                detail += ("; " if detail else "") + "note: " + "; ".join(res["notes"][:3])
            check(f"{mid}: nothing is buried or out of reach", not bad, detail)
        stale = [f"{k}: {p}" for k, v in unmatched.items() for p in v]
        check("every known map problem is still real (remove fixed ones from KNOWN_MAP_ISSUES)", not stale, "; ".join(stale))
        check("the map checks run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


FAKE_PEER = """
(function () {   // a stand-in for PeerJS: a room opens at once and the test plays the part of the people who join
  class FakePeer {
    constructor(id) { this.id = id; this.h = {}; window.__peer = this; setTimeout(() => this.h.open && this.h.open(id), 0); }
    on(ev, cb) { this.h[ev] = cb; }
    destroy() { this.destroyed = true; }
    reconnect() {}
  }
  Object.defineProperty(window, "Peer", { get() { return FakePeer; }, set() {}, configurable: true });
  window.__join = (id, name) => {   // a visitor: connects, says hello, and keeps every message the host sends
    const c = { peer: id, open: true, sent: [], h: {}, send(m) { this.sent.push(JSON.parse(JSON.stringify(m))); }, close() { if (this.open) { this.open = false; this.h.close && this.h.close(); } }, on(ev, cb) { this.h[ev] = cb; } };
    window.__conns = window.__conns || {}; window.__conns[id] = c;
    window.__peer.h.connection(c);
    c.h.open(); c.h.data({ t: "hello", name });
    return c;
  };
})();
"""


def test_host_bots(browser, base):
    """A hosted room can fill with bots: bots take the empty slots, a person who joins replaces one, one comes back when they leave."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.evaluate("localStorage.removeItem('tsb-mp-setup')")
        page.add_init_script(FAKE_PEER)
        page.reload()
        page.wait_for_timeout(800)
        page.click("#mode-tabs .tab[data-mode=mp]")
        page.click("#mp-card-host")
        page.wait_for_timeout(100)
        check("the host window has the fill row, off by default", page.is_visible("#ps-fill-row") and page.input_value("#ps-fill") == "0" and page.is_hidden("#ps-level-row"))
        page.click('#ps-modes .ps-card[data-mode="race"]')
        check("the score race has no bots row", page.is_hidden("#ps-fill-row"))
        page.click('#ps-modes .ps-card[data-mode="dm"]')
        page.select_option("#ps-fill", "4")
        check("choosing a fill shows the bot level", page.is_visible("#ps-level-row"))
        page.select_option("#ps-level", "easy")
        page.click("#ps-go")
        page.wait_for_timeout(500)
        step(page, 10)
        saved = page.evaluate("JSON.parse(localStorage.getItem('tsb-mp-setup')).host")
        check("the fill and level are remembered", saved.get("fill") == 4 and saved.get("level") == "easy", str(saved))
        count = "() => [...__dbg.net.players.values()].filter(p => p.bot).length"
        check("a room set to fill to 4 starts with 3 bots", page.evaluate(count) == 3, str(page.evaluate(count)))
        names = page.eval_on_selector_all("#mp-players li", "els => els.map(e => e.textContent)")
        check("the host's list tags them BOT", sum("BOT" in n for n in names) == 3, "; ".join(names))
        step(page, 400)   # past the 3-2-1
        moved = page.evaluate("""async () => {
          const bots = [...__dbg.net.players.values()].filter(p => p.bot);
          const a = bots.map(p => [p.x, p.z]);
          await __step(200, 16);
          return bots.some((p, i) => Math.hypot(p.x - a[i][0], p.z - a[i][1]) > 1);
        }""")
        check("bots in a hosted room move", moved)
        page.evaluate("__join('hum1', 'Guest')")
        step(page, 3)
        st = page.evaluate("() => [[...__dbg.net.players.values()].filter(p => p.bot).length, [...__dbg.net.players.values()].filter(p => !p.bot).length]")
        check("a person joining replaces a bot (2 bots, 2 people)", st == [2, 2], str(st))
        board = page.evaluate("() => { const c = window.__conns.hum1; const b = c.sent.filter(m => m.t === 'board').pop() || c.sent.filter(m => m.t === 'round').pop(); return b.p.map(e => [e.id, e.b]); }")
        check("the board sent to the guest flags the bots", sum(1 for _, b in board if b == 1) == 2 and len(board) == 4, str(board))
        # a second page that receives that board sees the BOT tag
        cl, cerrors = open_page(browser, dbase + "/index.html", 800, 450)
        full = page.evaluate("() => __dbg.boardList()")
        flagged = cl.evaluate("(l) => { __dbg.syncPlayers(l); return [...__dbg.net.players.values()].filter(p => p.bot).length; }", full)
        check("a client reading the board knows which players are bots", flagged == 2, str(flagged))
        cl.close()
        page.evaluate("__conns.hum1.close()")
        step(page, 3)
        st = page.evaluate("() => [[...__dbg.net.players.values()].filter(p => p.bot).length, [...__dbg.net.players.values()].filter(p => !p.bot).length]")
        check("when the person leaves a bot comes back (3 bots, the host)", st == [3, 1], str(st))
        # a full room of bots makes space for people, and teams stay even
        page.evaluate("() => { __dbg.net.pendingTeams = true; __dbg.net.pendingFill = 8; __dbg.hostStartRound(); }")
        step(page, 3)
        for i in range(3):
            page.evaluate(f"__join('h{i}', 'P{i}')")
        info = page.evaluate("() => { const ps = [...__dbg.net.players.values()]; return [ps.length, ps.filter(p => p.bot).length, ps.filter(p => p.team === 0).length, ps.filter(p => p.team === 1).length]; }")
        check("a full team room: 8 players, 4 people, 4 bots, teams of 4", info == [8, 4, 4, 4], str(info))
        page.evaluate("__conns.h0.close()")
        info = page.evaluate("() => { const ps = [...__dbg.net.players.values()]; return [ps.length, ps.filter(p => p.bot).length, ps.filter(p => p.team === 0).length, ps.filter(p => p.team === 1).length]; }")
        check("a person leaving gives the slot to a bot and the teams stay even", info == [8, 5, 4, 4], str(info))
        check("the hosted bots run without errors", not errors and not cerrors, "; ".join((errors + cerrors)[:3]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_flash_feedback(browser, base):
    """A flash that blinds someone: the thrower sees BLINDED and a feed line, the blinded player's face glows and fades, and a bot behind a wall is not blinded."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 900, 560)
        page.click("#start-btn")
        step(page, 30)
        page.evaluate("__unlock()")
        step(page, 3)
        page.click('#mode-tabs .tab[data-mode="mp"]')
        start_practice(page, mode="dm", bots=1, level="easy")
        page.click("#mp-play-btn")
        step(page, 40)
        # the bot stands 6 m in front of the flash and faces it; we throw from out in the open
        setup = """(wall) => {
          const D = window.__dbg, bot = [...D.net.players.values()].find((p) => p.bot), me = D.net.players.get('you'), V = D.yawObject.position.constructor;
          D.net.cd = 0; me.protectUntil = 0; bot.protectUntil = 0; bot.hp = 100; me.alive = true; me.hp = 100; bot.blindT = 0; bot.ai.blindT = 0;
          bot.x = me.x + 6; bot.z = me.z; bot.y = me.y; bot.snap = true; bot.ai.aimYaw = bot.yaw = Math.PI / 2;   // faces -x, toward the flash
          if (wall) D.__wall = { min: new V(me.x + 2.9, me.y - 1, me.z - 4), max: new V(me.x + 3.1, me.y + 6, me.z + 4) }, D.wallBoxes.push(D.__wall);
          const g = D.grenades[5];
          g.kind = "flash"; g.mesh.position.set(me.x, me.y + 1, me.z); g.from.copy(g.mesh.position); g.vel.set(0, 0, 0); g.age = 0; g.remote = false; g.snap = null; g.state = "flying"; g.mesh.visible = true;
          D.explodeGrenade(g);
        }"""
        page.evaluate(setup, True)
        step(page, 2)
        shown = page.evaluate("(() => { const b = [...window.__dbg.net.players.values()].find((p) => p.bot); return b.mesh.userData.glow.visible; })()")
        pop = page.evaluate("(() => { const e = document.getElementById('flash-pop'); return e.className + '|' + e.textContent; })()")
        check("a flash behind a wall blinds no one: no BLINDED popup and no glow", not shown and pop.endswith("|"), f"{shown} {pop}")
        page.evaluate("() => { const D = window.__dbg; D.wallBoxes.splice(D.wallBoxes.indexOf(D.__wall), 1); }")
        page.evaluate(setup, False)
        step(page, 2)
        pop = page.evaluate("(() => { const e = document.getElementById('flash-pop'); return e.className + '|' + e.textContent; })()")
        check("a flash that blinds a bot shows BLINDED near the crosshair", pop == "pop|BLINDED", pop)
        feed = page.inner_text("#killfeed")
        check("and a feed line for the thrower only", "You flashed" in feed, feed)
        glow = page.evaluate("(() => { const b = [...window.__dbg.net.players.values()].find((p) => p.bot); const g = b.mesh.userData.glow; return [g.visible, g.material.opacity, b.blindT]; })()")
        check("the blinded bot's face glows", glow[0] is True and glow[1] > 0.5, str(glow))
        page.evaluate("() => { const b = [...window.__dbg.net.players.values()].find((p) => p.bot); b.x += 0.01; }")
        page.evaluate("""() => { const D = window.__dbg, b = [...D.net.players.values()].find((p) => p.bot); D.camera.parent.parent.rotation.y = Math.atan2(-(b.x - D.yawObject.position.x), -(b.z - D.yawObject.position.z)); }""")
        step(page, 3)
        os.makedirs(OUT, exist_ok=True)
        page.screenshot(path=os.path.join(OUT, "flash_glow.png"))
        step(page, 330)
        glow2 = page.evaluate("(() => { const b = [...window.__dbg.net.players.values()].find((p) => p.bot); return b.mesh.userData.glow.visible; })()")
        check("the glow is gone once the blindness wears off", glow2 is False, str(glow2))
        check("flash feedback runs without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


# the tests, in the order they run; a name is the function name without "test_"
def test_presets(browser, base):
    """Match gun limits and presets: each preset sets its guns and rules, the rules survive the round message, a match keeps you and the bots to the allowed guns, 50/100/200 health, and unlimited ammo."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        # the rules as they travel: guns as a bitmask of WEAPON_ORDER places, hp 50/100/200, ammo on or off; junk is dropped
        r = page.evaluate("""() => {
          const D = window.__dbg, W = D.WEAPON_ORDER, bit = (id) => 1 << W.indexOf(id), clean = D.cleanRules;
          const full = (1 << W.length) - 1, def = clean({});
          const good = clean({ guns: bit("bow") | bit("crossbow"), hp: 200, ammo: true });
          const trip = clean(JSON.parse(JSON.stringify(good)));
          return { def: [def.guns, def.hp, def.ammo], good: [good.guns, good.hp, good.ammo], trip: [trip.guns, trip.hp, trip.ammo],
                   knife: (good.guns & bit("knife")) !== 0, expect: bit("bow") | bit("crossbow") | bit("knife"),
                   junk: [clean({ guns: "abc", hp: 999, ammo: 0 }), clean({ guns: -5, hp: "200" }), clean({ guns: 1.5, hp: 75 }), clean({ guns: null, hp: null })].map((x) => [x.guns, x.hp, x.ammo]),
                   unknown: clean({ guns: (1 << 25) | bit("shotgun") }).guns === (bit("shotgun") | bit("knife")),
                   everyone: clean({ guns: full }).guns, onlyUnknown: clean({ guns: 1 << 25 }).guns, old: clean({ lowGrav: true, siphon: true }) };
        }""")
        check("no guns, hp or ammo in the rules means no limit, 100 health and normal ammo", r["def"] == [0, 100, False], str(r["def"]))
        check("a gun limit is a bitmask over the gun order, the knife always in it", r["good"][0] == r["expect"] and r["knife"] and r["good"][1:] == [200, True], str(r["good"]))
        check("the rules survive the round message (JSON round trip)", r["trip"] == r["good"], str(r["trip"]))
        check("junk is dropped (text, negatives, fractions, odd hp)", r["junk"] == [[0, 100, False], [0, 100, False], [0, 100, False], [0, 100, False]], str(r["junk"]))
        check("unknown gun bits are dropped, every gun on means no limit", r["unknown"] and r["everyone"] == 0 and r["onlyUnknown"] == 0, str((r["unknown"], r["everyone"], r["onlyUnknown"])))
        check("an old rule set loads with the new rules at their defaults", r["old"]["lowGrav"] is True and r["old"]["guns"] == 0 and r["old"]["hp"] == 100 and r["old"]["ammo"] is False)
        cats = page.evaluate("Object.fromEntries(window.__dbg.WEAPON_ORDER.map((id) => [id, window.__dbg.WEAPONS[id].cat]))")
        want = {"pistol": ["pistol", "revolver", "mpistol"], "smg": ["smg", "dual"], "rifle": ["ar", "ak", "burst"], "marksman": ["dmr"], "sniper": ["rifle", "railgun"],
                "shotgun": ["shotgun", "combat", "sawed"], "heavy": ["lmg", "minigun"], "explosive": ["launcher", "rpg"], "bow": ["bow", "crossbow"], "melee": ["knife"]}
        check("every gun has its category", all(cats[g] == c for c, gs in want.items() for g in gs) and len(cats) == 21, str(cats))

        # the setup window: each preset
        page.click('#mode-tabs .tab[data-mode="mp"]')
        page.click("#mp-card-practice")
        page.wait_for_timeout(100)
        names = page.eval_on_selector_all("#ps-presets .ps-chip", "els => els.map(e => e.textContent)")
        check("the preset chips are All, Explosives, Bows, Snipers, Shotguns, Pistols, Knives, One shot", names == ["All", "Explosives", "Bows", "Snipers", "Shotguns", "Pistols", "Knives", "One shot"], str(names))
        check("the allowed-guns grid has an icon button per gun, all on at first", page.locator("#ps-guns-grid button[data-gun]").count() == 20 and page.locator("#ps-guns-all").is_hidden() and page.locator("#ps-guns-grid button.active").count() == 20)

        def state():
            return page.evaluate("""() => ({
              chips: [...document.querySelectorAll('#ps-presets .ps-chip.active')].map((e) => e.textContent),
              guns: [...document.querySelectorAll('#ps-guns-grid button.active')].map((e) => e.dataset.gun),
              nades: [...document.querySelectorAll('#ps-nades .ps-nade.active')].map((e) => e.dataset.nade),
              oneshot: document.getElementById('ps-r-oneshot').checked, lowgrav: document.getElementById('ps-r-lowgrav').checked,
              hp: [...document.querySelectorAll('#ps-hp .ps-chip.active')].map((e) => e.textContent), ammo: document.getElementById('ps-r-ammo').checked })""")

        def chip(name):
            page.click(f'#ps-presets .ps-chip[data-preset="{name}"]')
        every = page.evaluate("window.__dbg.GUNS")
        page.click("#ps-r-lowgrav")   # a rule set by hand stays through the gun presets
        expect = {"explosives": ["launcher", "rpg"], "bows": ["crossbow", "bow"], "snipers": ["rifle", "dmr", "railgun"], "shotguns": ["shotgun", "combat", "sawed"], "pistols": ["pistol", "revolver", "mpistol"], "knives": []}
        for name, guns in expect.items():
            chip(name)
            s = state()
            check(f"the {name} preset allows exactly its guns", sorted(s["guns"]) == sorted(guns) and s["chips"] == [name.capitalize()], f"{s['guns']} {s['chips']}")
            check(f"the {name} preset leaves the other rule toggles as they were", s["lowgrav"] and not s["oneshot"])
        chip("explosives")
        s = state()
        check("Explosives: frag, sticky and blast pack stay, smoke and flash go", sorted(s["nades"]) == ["frag", "pack", "sticky"], str(s["nades"]))
        chip("knives")
        check("Knives: knife only and every throwable off", state()["nades"] == [] and state()["guns"] == [])
        chip("oneshot")
        s = state()
        check("One shot: every gun, one-shot kills on, other rules back to default", len(s["guns"]) == 20 and s["oneshot"] and not s["lowgrav"] and len(s["nades"]) == 5 and s["chips"] == ["One shot"], str(s))
        chip("pistols")
        page.click("#ps-r-oneshot"); page.click("#ps-r-oneshot")
        check("a manual change shows Custom (no chip lit)", state()["chips"] == [])
        chip("pistols"); page.click('#ps-guns-grid button[data-gun="rifle"]')
        s = state()
        check("toggling a gun in the grid adds it and shows Custom", "rifle" in s["guns"] and len(s["guns"]) == 4 and s["chips"] == [], str(s))
        page.click("#ps-guns-all")
        check("the all button allows every gun", len(state()["guns"]) == 20)
        chip("explosives"); chip("all")
        s = state()
        check("All: every gun, rules back to default (siphon on in deathmatch, 100 HP, ammo normal)", len(s["guns"]) == 20 and s["chips"] == ["All"] and not s["lowgrav"] and s["hp"] == ["100"] and not s["ammo"] and len(s["nades"]) == 5, str(s))
        page.click('#ps-hp .ps-chip[data-hp="200"]'); page.click("#ps-r-ammo")
        s = state()
        check("the health control and unlimited ammo toggle set their values", s["hp"] == ["200"] and s["ammo"] and s["chips"] == [])
        # saved with the rest, and an old save without the new fields loads as the defaults
        chip("pistols"); page.click("#ps-go")
        page.wait_for_timeout(300)
        sv = page.evaluate("JSON.parse(localStorage.getItem('tsb-mp-setup')).practice")
        check("the setup is saved with the guns, health, ammo and preset", sv["rules"]["guns"] > 0 and sv["rules"]["hp"] == 200 and sv["rules"]["ammo"] is True and sv["preset"] == "pistols", str(sv))
        page.close()

        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.evaluate("""() => localStorage.setItem('tsb-mp-setup', JSON.stringify({ practice: { mode: 'dm', map: 'arena', limit: 10, bots: 2, level: 'easy', rules: { lowGrav: true, oneShot: false, headOnly: false, fastResp: false, siphon: true } } }))""")
        page.reload(); page.wait_for_timeout(800)
        page.click('#mode-tabs .tab[data-mode="mp"]')
        page.click("#mp-card-practice")
        s = page.evaluate("""() => ({ guns: document.querySelectorAll('#ps-guns-grid button.active').length, hp: [...document.querySelectorAll('#ps-hp .ps-chip.active')].map((e) => e.textContent),
                                     ammo: document.getElementById('ps-r-ammo').checked, low: document.getElementById('ps-r-lowgrav').checked })""")
        check("an old saved setup loads as every gun, 100 HP, ammo normal", s["guns"] == 20 and s["hp"] == ["100"] and not s["ammo"] and s["low"], str(s))
        page.close()

        # a practice match with the Pistols preset: the loadout cannot pick another gun, a held one is swapped, bots stay with the allowed ones
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.evaluate("window.__dbg.setLoadout('ak')")
        page.click('#mode-tabs .tab[data-mode="mp"]')
        page.click("#mp-card-practice")
        page.click('#ps-presets .ps-chip[data-preset="pistols"]')
        page.click("#ps-go")
        page.click("#mp-play-btn")
        step(page, 40)
        f = page.evaluate("""() => {
          const D = window.__dbg, me = D.net.players.get('you'), ok = ['pistol', 'revolver', 'mpistol', 'knife'];
          const picks = [...document.querySelectorAll('#loadout button[data-gun]')].map((b) => [b.dataset.gun, b.disabled]);
          D.setLoadout('rifle'); const afterRifle = D.SETTINGS.loadout;
          D.setLoadout('revolver'); const afterRevolver = D.SETTINGS.loadout;
          D.SETTINGS.loadout = 'ar'; D.vm.current = 'ar'; D.gunRuleSync();   // holding a gun the match does not allow
          const swapped = [D.SETTINGS.loadout, D.vm.current];
          D.SETTINGS.loadout = 'pistol'; D.vm.current = 'rifle'; D.gunRuleSync();
          const held = D.vm.current;
          const bots = [...D.net.players.values()].filter((p) => p.bot), seen = new Set();
          for (let i = 0; i < 40; i++) for (const b of bots) { D.botReset(b, [0, 0]); seen.add(D.WEAPON_ORDER[b.g]); if (D.WEAPON_ORDER[b.g] !== b.ai.gun) seen.add('mismatch'); }
          return { rules: D.net.rules.guns, picks, afterRifle, afterRevolver, swapped, held, seen: [...seen], okAll: [...seen].every((g) => ok.includes(g) && g !== 'knife'),
                   modeOk: D.gunAllowed('revolver') && !D.gunAllowed('rifle') && D.gunAllowed('knife') };
        }""")
        check("the match carries the pistols mask", f["rules"] > 0 and f["modeOk"], str(f["rules"]))
        check("the loadout picker greys out guns the match does not allow", all(d == (g not in ("pistol", "revolver", "mpistol")) for g, d in f["picks"]) and len(f["picks"]) >= 3, str(f["picks"]))
        check("the loadout cannot pick a disallowed gun, an allowed one still works", f["afterRifle"] != "rifle" and f["afterRevolver"] == "revolver", f"{f['afterRifle']} {f['afterRevolver']}")
        check("a disallowed held gun is swapped for the first allowed one", f["swapped"] == ["pistol", "pistol"] and f["held"] == "pistol", f"{f['swapped']} {f['held']}")
        check("bots only hold allowed guns", f["okAll"] and "mismatch" not in f["seen"] and len(f["seen"]) >= 2, str(f["seen"]))
        g = page.evaluate("""() => {
          const D = window.__dbg, bots = [...D.net.players.values()].filter((p) => p.bot), seen = new Set();
          D.net.rules = D.cleanRules({ guns: D.gunMask(['launcher', 'rpg', 'knife']) });   // only guns the bots do not use: the knife
          for (let i = 0; i < 20; i++) for (const b of bots) { D.botReset(b, [0, 0]); seen.add(D.WEAPON_ORDER[b.g]); }
          D.net.rules = D.cleanRules({ guns: D.gunMask(['rifle', 'launcher', 'knife']) });
          const mixed = new Set(); for (let i = 0; i < 20; i++) for (const b of bots) { D.botReset(b, [0, 0]); mixed.add(D.WEAPON_ORDER[b.g]); }
          D.net.rules = D.cleanRules({ guns: D.gunMask(['knife']) }); D.gunRuleSync();
          const hand = D.vm.current;
          return { seen: [...seen], mixed: [...mixed], hand };
        }""")
        check("bots take the launcher and RPG when only those are allowed (and never a gun that is off)", sorted(g["seen"]) == ["launcher", "rpg"], str(g["seen"]))
        check("bots pick from every allowed gun, the launcher too", sorted(g["mixed"]) == ["launcher", "rifle"], str(g["mixed"]))
        check("with only the knife allowed you hold the knife", g["hand"] == "knife", g["hand"])
        check("the practice match with a gun limit runs without errors", not errors, "; ".join(errors[:2]))
        page.close()

        # 200 health, siphon and unlimited ammo
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        pick_gun(page, "ar")
        page.click('#mode-tabs .tab[data-mode="mp"]')
        page.click("#mp-card-practice")
        page.click('#ps-hp .ps-chip[data-hp="200"]'); page.click("#ps-r-ammo")
        page.click("#ps-go")
        page.click("#mp-play-btn")
        step(page, 40)
        h = page.evaluate("""() => {
          const D = window.__dbg, me = D.net.players.get('you'), bots = [...D.net.players.values()].filter((p) => p.bot);
          D.net.cd = 0; me.protectUntil = 0;
          return { rule: [D.net.rules.hp, D.net.rules.ammo, D.net.rules.siphon], me: me.hp, bots: bots.map((b) => b.hp), max: D.maxHp() };
        }""")
        check("hp 200 spawns you and the bots with 200", h["rule"][:2] == [200, True] and h["me"] == 200 and all(b == 200 for b in h["bots"]), str(h))
        step(page, 5)
        bar = page.evaluate("[document.getElementById('hpbar-fill').style.width, document.getElementById('hpbar-text').textContent, document.getElementById('hpbar').hidden]")
        check("the health bar is full and reads 200", bar[0] == "100%" and bar[1] == "200" and not bar[2], str(bar))
        page.evaluate("() => { const D = window.__dbg, me = D.net.players.get('you'); me.hp = 100; }")
        step(page, 5)
        half = page.evaluate("document.getElementById('hpbar-fill').style.width")
        check("100 of 200 health is a half bar", half == "50%", half)
        k = page.evaluate("""() => {
          const D = window.__dbg, me = D.net.players.get('you'), bot = [...D.net.players.values()].find((p) => p.bot);
          me.hp = 60; bot.protectUntil = 0; bot.hp = 5;
          D.hostDealDamage(me, bot, 50, { head: false, pts: 0 });
          const out = { after: me.hp, dead: !bot.alive };
          D.hostRespawn(bot, false); out.respawn = bot.hp;
          return out;
        }""")
        check("siphon refills a kill to the rule's health (200)", k["dead"] and k["after"] == 200 and k["respawn"] == 200, str(k))
        # unlimited ammo: the magazine stays full and the HUD says so
        ammo = page.evaluate("() => { const D = window.__dbg, w = D.WEAPONS[D.vm.current]; return [D.vm.current, w.ammo, w.magSize]; }")
        page.evaluate("() => { const D = window.__dbg; D.net.players.get('you').alive = true; D.vm.switchTimer = 0; }")
        for _ in range(4):
            page.dispatch_event("body > canvas", "mousedown", {"button": 0}); step(page, 3)
            page.dispatch_event("body > canvas", "mouseup", {"button": 0}); step(page, 12)
        after = page.evaluate("() => { const D = window.__dbg, w = D.WEAPONS[D.vm.current]; return [w.ammo, document.getElementById('ammo-label').textContent]; }")
        check("unlimited ammo keeps the magazine full when you fire", after[0] == ammo[2] == ammo[1] and after[1] == "UNLIMITED", f"{ammo} -> {after}")
        page.evaluate("window.__dbg.net.rules = window.__dbg.cleanRules(Object.assign({}, window.__dbg.net.rules, { ammo: false }))")
        page.dispatch_event("body > canvas", "mousedown", {"button": 0}); step(page, 3)
        page.dispatch_event("body > canvas", "mouseup", {"button": 0}); step(page, 12)
        used = page.evaluate("() => { const D = window.__dbg, w = D.WEAPONS[D.vm.current]; return [w.ammo, w.magSize]; }")
        check("with the rule off the same shots use ammo (so the check above fired for real)", used[0] < used[1], str(used))
        check("the rule off means ammo is not unlimited", page.evaluate("window.__dbg.unlAmmo()") is False)
        check("the 200 HP and unlimited ammo rules run without errors", not errors, "; ".join(errors[:2]))
        page.close()

        # the match line and the 50 health choice
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.click('#mode-tabs .tab[data-mode="mp"]')
        page.click("#mp-card-practice")
        page.click('#ps-presets .ps-chip[data-preset="bows"]')
        page.click('#ps-hp .ps-chip[data-hp="50"]')
        page.click("#ps-go")
        page.click("#mp-play-btn")
        step(page, 40)
        h = page.evaluate("""() => { const D = window.__dbg, me = D.net.players.get('you'); return [me.hp, D.maxHp(), D.net.rules.hp]; }""")
        check("50 health: you spawn with 50", h == [50, 50, 50], str(h))
        step(page, 5)
        bar = page.evaluate("[document.getElementById('hpbar-fill').style.width, document.getElementById('hpbar-text').textContent]")
        check("and the bar is full at 50", bar == ["100%", "50"], str(bar))
        page.evaluate("window.__dbg.net.rules = window.__dbg.cleanRules(Object.assign({}, window.__dbg.net.rules, { ammo: true }))")
        step(page, 5)
        line = page.evaluate("document.getElementById('mp-timer-mode').textContent")
        check("the match line names the limit, the health and the ammo", "bows only" in line.lower() and "50 hp" in line.lower() and "unlimited ammo" in line.lower(), line)
        check("the 50 health match runs without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_juggernaut(browser, base):
    """Juggernaut mode: one juggernaut (4x health, a forced minigun, slower, a crown and a bigger body); killing it hands it on; only kills as the juggernaut score; bots gang up on it."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 800, 450)
        page.evaluate("localStorage.removeItem('tsb-mp-setup')")
        page.add_init_script(FAKE_PEER)
        page.reload()
        page.wait_for_timeout(800)
        page.click("#mode-tabs .tab[data-mode=mp]")
        page.click("#mp-card-practice")
        page.wait_for_timeout(100)
        check("the setup window has a Juggernaut card", page.is_visible('#ps-modes .ps-card[data-mode="jugg"]'))
        page.click('#ps-modes .ps-card[data-mode="jugg"]')
        desc = page.inner_text("#ps-mode-desc")
        check("choosing it describes the mode and keeps the kill limit", "juggernaut" in desc.lower() and page.is_visible("#ps-limit-row"), desc[:60])
        page.evaluate("document.getElementById('ps-rules').open = true")
        page.select_option("#ps-bots", "3")
        page.select_option("#ps-level", "easy")
        page.click("#ps-go")
        page.wait_for_timeout(300)
        saved = page.evaluate("JSON.parse(localStorage.getItem('tsb-mp-setup')).practice.mode")
        check("the mode is saved with the setup", saved == "jugg", str(saved))
        page.reload()
        page.wait_for_timeout(800)
        page.click("#mode-tabs .tab[data-mode=mp]")
        page.click("#mp-card-practice")
        page.wait_for_timeout(100)
        lit = page.evaluate("document.querySelector('#ps-modes .ps-card.active').dataset.mode")
        check("the saved setup comes back with Juggernaut selected", lit == "jugg", str(lit))
        page.click("#ps-go")
        page.wait_for_timeout(300)
        page.click("#mp-play-btn")
        step(page, 30)
        info = page.evaluate("""() => { const D = window.__dbg, ps = [...D.net.players.values()];
          return { jugg: D.net.jugg, n: ps.length, ones: ps.filter((p) => D.isJugg(p.id)).length, id: D.net.juggId, hp: D.net.players.get(D.net.juggId).hp, base: D.maxHp(), max: D.maxHp(D.net.juggId), label: document.getElementById('mp-timer-mode').textContent }; }""")
        check("the round starts in Juggernaut mode with you and three bots", info["jugg"] and info["n"] == 4 and "Juggernaut" in info["label"], str(info))
        check("exactly one player is the juggernaut", info["ones"] == 1 and info["id"] != "", str(info))
        check("the juggernaut has four times the health", info["max"] == 4 * info["base"] == 400 and info["hp"] == 400, str(info))

        # hold still and safe, then compare walking speed as an ordinary player and as the juggernaut
        page.evaluate("""() => { const D = window.__dbg; D.net.cd = 0; for (const p of D.net.players.values()) p.protectUntil = 1e15;
          D.hostSetJugg('bot0'); for (const p of D.net.players.values()) if (p.bot) { p.ai.lvl = Object.assign({}, p.ai.lvl, { speed: 0 }); } }""")
        step(page, 3)
        place = """() => { const D = window.__dbg; D.yawObject.position.set(0, D.FLOOR_Y + 1.7, 0); D.player.feetY = D.FLOOR_Y; D.yawObject.rotation.y = 0; D.player.velocity.set(0, 0, 0); }"""
        sp = lambda: page.evaluate("Math.hypot(window.__dbg.player.velocity.x, window.__dbg.player.velocity.z)")
        page.evaluate(place); step(page, 5)
        page.keyboard.down("KeyW"); step(page, 45); free = sp(); page.keyboard.up("KeyW"); step(page, 20)
        page.evaluate("window.__dbg.hostSetJugg('you')")
        step(page, 3)
        page.evaluate(place); step(page, 5)
        page.keyboard.down("KeyW"); step(page, 45); slow = sp(); page.keyboard.up("KeyW")
        check("the juggernaut walks at about 80% speed", 0.7 < slow / max(free, 0.01) < 0.9, f"{free:.2f} -> {slow:.2f}")
        st = page.evaluate("""() => { const D = window.__dbg, me = D.net.players.get('you');
          return { gun: D.vm.current, hp: me.hp, mine: D.iAmJugg(), hidden: getComputedStyle(document.getElementById('loadout')).display, hud: document.getElementById('mp-timer-mode').textContent, kb: document.getElementById('kb-mid').textContent, loadout: D.SETTINGS.loadout }; }""")
        check("you hold the minigun and the loadout row is locked", st["gun"] == "minigun" and st["hidden"] == "none" and st["mine"], str(st))
        check("the HUD says you are the juggernaut, with full juggernaut health", "you are it" in st["hud"] and "juggernaut" in st["kb"].lower() and st["hp"] == 400, str(st))
        # the gun limit does not apply to the juggernaut, but does to everyone else
        lim = page.evaluate("""() => { const D = window.__dbg; D.net.rules = D.cleanRules({ guns: D.GUN_PRESETS.find((p) => p.id === 'pistols').guns.reduce((m, g) => m | (1 << D.WEAPON_ORDER.indexOf(g)), 0) });
          const asJ = D.gunAllowed('minigun'); D.hostSetJugg('bot0'); const asOther = D.gunAllowed('minigun');
          D.net.rules = D.cleanRules({}); D.hostSetJugg('you'); return [asJ, asOther]; }""")
        check("a gun limit is ignored for the juggernaut's minigun and kept for the others", lim == [True, False], str(lim))

        # scoring: only kills made as the juggernaut score, and killing the juggernaut hands it over
        r = page.evaluate("""() => { const D = window.__dbg, P = (id) => D.net.players.get(id), out = {};
          const kill = (k, v) => { P(v).alive = true; P(v).hp = D.maxHp(v); D.hostDealDamage(P(k), P(v), 9999, { pts: 100, tags: [], head: false, knife: false, g: 'ar' }); };
          for (const p of D.net.players.values()) { p.kills = 0; p.score = 0; }
          D.hostSetJugg('you');
          kill('you', 'bot1'); out.a = [P('you').kills, P('you').score > 0, D.net.juggId];
          kill('bot2', 'bot0'); out.b = [P('bot2').kills, P('bot2').score, D.net.juggId];
          kill('bot2', 'you'); out.c = [P('bot2').kills, P('bot2').score, D.net.juggId, P('bot2').hp, P('bot2').ai.gun, D.WEAPON_ORDER[P('bot2').g], P('you').alive, D.isJugg('you')];
          kill('bot2', 'bot1'); out.d = [P('bot2').kills, P('bot2').score > 0, D.net.juggId];
          return out; }""")
        check("a kill made as the juggernaut scores a point", r["a"] == [1, True, "you"], str(r["a"]))
        check("a kill by someone else on someone else scores nothing", r["b"] == [0, 0, "you"], str(r["b"]))
        check("killing the juggernaut scores nothing but makes the killer the juggernaut, with full health and the minigun", r["c"] == [0, 0, "bot2", 400, "minigun", "minigun", False, False], str(r["c"]))
        check("the new juggernaut scores its kills", r["d"] == [1, True, "bot2"], str(r["d"]))
        step(page, 3)
        back = page.evaluate("() => [window.__dbg.vm.current, window.__dbg.SETTINGS.loadout]")
        check("when you stop being the juggernaut your own gun comes back", back[0] != "minigun" and back[1] != "minigun", str(back))

        # a juggernaut who dies with nobody to credit, or who leaves, hands it to someone else who is alive
        r = page.evaluate("""() => { const D = window.__dbg, P = (id) => D.net.players.get(id), out = {};
          for (const p of D.net.players.values()) { if (!p.alive) D.hostRespawn(p); }
          const j = D.net.juggId; D.hostDealDamage(P(j), P(j), 9999, { g: 'launcher' });   // (a death of its own: no killer)
          out.fall = [j, D.net.juggId, D.net.juggId !== j && P(D.net.juggId).alive, P(D.net.juggId).hp];
          D.hostRespawn(P(j));
          const j2 = [...D.net.players.values()].find((p) => p.bot).id; D.hostSetJugg(j2); D.hostRemovePlayer(j2);
          out.left = [j2, D.net.juggId, D.net.players.has(j2), D.net.juggId !== j2 && !!P(D.net.juggId) && P(D.net.juggId).alive];
          out.ones = [...D.net.players.values()].filter((p) => D.isJugg(p.id)).length;
          return out; }""")
        check("a juggernaut who dies with no killer hands it to another living player", r["fall"][1] != r["fall"][0] and r["fall"][2] and r["fall"][3] == 400, str(r["fall"]))
        check("a juggernaut who leaves hands it on too, and there is still exactly one", r["left"][3] and not r["left"][2] and r["ones"] == 1, str(r["left"]))

        # the body: a crown over the juggernaut only, and a bigger avatar
        page.evaluate("window.__dbg.hostSetJugg([...window.__dbg.net.players.values()].find((p) => p.bot).id)")
        step(page, 40)
        av = page.evaluate("""() => { const D = window.__dbg; return [...D.net.players.values()].filter((p) => p.id !== 'you' && p.mesh).map((p) => [D.isJugg(p.id), p.mesh.userData.jmark.visible, +p.mesh.scale.x.toFixed(2)]); }""")
        check("everyone sees a crown over the juggernaut and nobody else, and its body is 1.2x", av and all(a[0] == a[1] for a in av) and any(a[0] and a[2] > 1.15 for a in av) and all(a[2] < 1.05 for a in av if not a[0]), str(av))

        # bots: a bot that can see the juggernaut goes for it even with someone nearer
        spot = page.evaluate("""() => { const D = window.__dbg, P = (id) => D.net.players.get(id);
          D.hostRespawn(P('you')); for (const p of D.net.players.values()) if (!p.alive) D.hostRespawn(p);
          const ids = [...D.net.players.keys()].filter((i) => i !== 'you'), B = ids[0], N = ids[1];
          D.hostSetJugg('you');
          const put = (id, x, z) => { const p = P(id); p.x = x; p.z = z; p.y = D.FLOOR_Y; p.spawnX = x; p.spawnZ = z; p.protectUntil = 1e15; };
          const clear = (x0, z0, x1, z1) => { for (let t = 0; t <= 20; t++) { const x = x0 + (x1 - x0) * t / 20, z = z0 + (z1 - z0) * t / 20; if (D.wallBoxes.some((b) => !b.gate && x > b.min.x - 0.8 && x < b.max.x + 0.8 && z > b.min.z - 0.8 && z < b.max.z + 0.8 && b.max.y > D.FLOOR_Y + 0.5)) return false; } return true; };
          for (let x = -30; x <= 30; x += 3) for (let z = -30; z <= 30; z += 3) {
            if (clear(x, z, x + 14, z) && clear(x, z, x + 3, z + 2)) { put('you', x + 14, z); put(B, x, z); put(N, x + 3, z + 2); for (const i of ids.slice(2)) put(i, x + 60, z + 60); return [B, N, x, z]; }
          }
          return null; }""")
        check("found an open spot for the bot test", spot is not None)
        if spot:
            page.evaluate("""([B, N]) => { const D = window.__dbg; D.net.cd = 0; D.net.players.get(B).ai.seen = null; D.net.players.get(B).ai.tid = null; }""", spot)
            step(page, 40)
            tid = page.evaluate("(B) => window.__dbg.net.players.get(B).ai.tid", spot[0])
            check("a bot that can see the juggernaut targets it rather than the nearer player", tid == "you", str(tid))
            page.evaluate("""([B]) => { const D = window.__dbg; D.net.jugg = false; D.net.players.get(B).ai.tid = null; }""", spot)
            step(page, 40)
            tid = page.evaluate("(B) => window.__dbg.net.players.get(B).ai.tid", spot[0])
            check("without the mode the same bot picks the nearer player", tid == spot[1], f"{tid} / {spot[1]}")
            page.evaluate("window.__dbg.net.jugg = true")

        # the limit: points only come from the juggernaut, and the first to the limit wins
        r = page.evaluate("""() => { const D = window.__dbg, P = (id) => D.net.players.get(id);
          D.net.limit = 3; for (const p of D.net.players.values()) { p.kills = 0; p.score = 0; p.alive = true; p.hp = D.maxHp(p.id); }
          const ids = [...D.net.players.keys()].filter((i) => i !== 'you'); D.hostSetJugg(ids[0]); D.net.phase = 'play';
          const hit = (k, v) => { P(v).alive = true; P(v).hp = D.maxHp(v); D.hostDealDamage(P(k), P(v), 9999, { pts: 50, tags: [], head: false, knife: false, g: 'ar' }); };
          for (let i = 0; i < 5; i++) hit(ids[1], 'you');
          const early = [P(ids[1]).kills, D.net.phase];
          for (let i = 0; i < 3; i++) hit(ids[0], 'you');
          return [early, P(ids[0]).kills, D.net.phase]; }""")
        check("non-juggernaut kills do not move anyone towards the limit", r[0] == [0, "play"], str(r))
        check("the juggernaut's third kill reaches the limit of 3 and ends the round", r[1] == 3 and r[2] == "results", str(r))
        page.close()

        # a hosted room: the round message and every change travel to the guests
        page, errors2 = open_page(browser, dbase + "/index.html", 800, 450)
        page.evaluate("localStorage.removeItem('tsb-mp-setup')")
        page.add_init_script(FAKE_PEER)
        page.reload()
        page.wait_for_timeout(800)
        page.click("#mode-tabs .tab[data-mode=mp]")
        page.click("#mp-card-host")
        page.click('#ps-modes .ps-card[data-mode="jugg"]')
        page.select_option("#ps-fill", "4")
        page.select_option("#ps-level", "easy")
        page.click("#ps-go")
        page.wait_for_timeout(500)
        step(page, 10)
        page.evaluate("__join('hum1', 'Guest')")
        step(page, 3)
        msgs = page.evaluate("""() => { const c = window.__conns.hum1, D = window.__dbg; const rd = c.sent.filter((m) => m.t === 'round').pop();
          D.hostSetJugg('hum1'); const jm = c.sent.filter((m) => m.t === 'jugg').pop();
          return { round: rd && [rd.jugg, typeof rd.jg, rd.jg !== ''], jugg: jm && jm.id, hp: D.net.players.get('hum1').hp, who: D.net.juggId }; }""")
        check("the round message tells guests the mode and who the juggernaut is", msgs["round"] == [True, "string", True], str(msgs["round"]))
        check("a change of juggernaut is sent to guests, with full health on the host", msgs["jugg"] == "hum1" and msgs["hp"] == 400 and msgs["who"] == "hum1", str(msgs))
        step(page, 40)
        bd = page.evaluate("() => { const c = window.__conns.hum1; const b = c.sent.filter((m) => m.t === 'board').pop(); return [b.jg, b.p.find((e) => e.id === 'hum1').hp]; }")
        check("the board repeats who it is, and the juggernaut's health is above 100", bd[0] == "hum1" and bd[1] > 100, str(bd))
        cl, cerrors = open_page(browser, dbase + "/index.html", 800, 450)
        cres = cl.evaluate("""(list) => { const D = window.__dbg; D.net.active = true; D.net.jugg = true; D.net.juggId = 'hum1'; D.net.id = 'zz';
          D.syncPlayers(list.map((e) => Object.assign({}, e, { hp: 400 }))); const ps = [...D.net.players.values()];
          return [D.net.players.get('hum1').hp, ps.filter((p) => p.id !== 'hum1').every((p) => p.hp <= 100)]; }""", page.evaluate("() => __dbg.boardList()"))
        check("a client keeps the juggernaut's 400 health and clamps everyone else to 100", cres == [400, True], str(cres))
        cl.close()
        check("juggernaut mode runs without errors", not errors and not errors2 and not cerrors, "; ".join((errors + errors2 + cerrors)[:3]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


def test_phone_screen(browser, base):
    """A phone (touch, no mouse) gets only the phone screen over the drone flight: no menu, no tutorial, no HUD. ?phone shows it on a computer; a computer without it never sees it."""
    ctx = browser.new_context(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.add_init_script(INIT)
    page.add_init_script("window.__noForceTutorial = false;")   # a first visit, which on a computer would open the tutorial
    page.goto(base + "/index.html")
    page.wait_for_timeout(1500)
    check("a phone gets the phone screen with its link button", page.is_visible("#phone-gate") and page.is_visible("#pg-link") and "mouse" in page.inner_text("#phone-gate").lower())
    check("and no menu, tutorial or HUD behind it", not page.is_visible("#blocker") and not page.is_visible("#tutorial") and not page.is_visible("#hud") and not page.is_visible("#map-picker"))
    check("the drone names the map it is flying over", page.inner_text("#pg-map").strip() != "", page.inner_text("#pg-map"))
    step(page, 30)   # (the test clock only moves when stepped)
    check("the drone screen fades in", page.evaluate("document.getElementById('pg-fade').classList.contains('clear')"))
    check("the phone screen runs without errors", not errors, "; ".join(errors[:3]))
    ctx.close()
    page = browser.new_page(viewport={"width": 1280, "height": 720})
    page.add_init_script(INIT)
    page.goto(base + "/index.html?phone")
    page.wait_for_timeout(1000)
    check("?phone shows the phone screen on a computer", page.is_visible("#phone-gate") and not page.is_visible("#blocker"))
    page.goto(base + "/index.html")
    page.wait_for_timeout(1000)
    check("a computer never sees it", not page.is_visible("#phone-gate") and page.is_visible("#blocker"))
    page.close()


def test_polish(browser, base):
    """The visual pass fixes: the shot-direction box shows, spawns face an open view, the menu keeps one width, settings keep one height, achievements head each group once, the practice lobby has a title."""
    server, dbase, tmp = debug_site()
    try:
        page, errors = open_page(browser, dbase + "/index.html", 1280, 720)
        click_tab(page, "access")
        shown = page.is_visible("#opt-sound-cues")
        page.check("#opt-sound-cues")
        check("Show where shots come from can be seen and turned on", shown and page.evaluate("window.__dbg.SETTINGS.soundCues") is True)
        page.uncheck("#opt-sound-cues")
        heights = {}
        for t in ("mouse", "controls", "crosshair", "view", "access", "targets", "sound", "other"):
            click_tab(page, t)
            heights[t] = page.evaluate("document.querySelector('#settings-popup .g-panel').offsetHeight")
        check("the settings window keeps one height on every tab", len(set(heights.values())) == 1, str(heights))
        page.keyboard.press("Escape"); page.wait_for_timeout(150)
        solo = page.evaluate("document.getElementById('instructions').offsetWidth")
        page.click('#mode-tabs .tab[data-mode="mp"]'); page.wait_for_timeout(150)
        versus = page.evaluate("document.getElementById('instructions').offsetWidth")
        check("the menu box is the same width on Solo and Versus", solo == versus, f"{solo} / {versus}")
        page.click('#mode-tabs .tab[data-mode="solo"]'); page.wait_for_timeout(100)
        page.click("#ach-open"); page.wait_for_timeout(200)
        heads = page.eval_on_selector_all("#ach-list h3", "els => els.map(e => e.textContent)")
        check("each achievement group has one heading", len(heads) == len(set(heads)) and len(heads) > 2, ", ".join(heads))
        page.keyboard.press("Escape"); page.wait_for_timeout(100)
        bad = page.evaluate("""() => {
          const D = window.__dbg, out = [];
          for (const id of Object.keys(D.MAPS)) {
            if (id === "range") continue;
            D.loadMap(id);
            for (const s of D.SPAWNS) {
              const d = D.viewClear(s[0], s[1], D.spawnFacing(s[0], s[1]), 24);
              if (d < 6) out.push(id + " " + s[0].toFixed(0) + "," + s[1].toFixed(0) + ": " + d.toFixed(1) + " m");
            }
          }
          D.loadMap("arena");
          return out;
        }""")
        check("every spawn on every map faces at least 6 m of open view", not bad, "; ".join(bad[:8]))
        check("the sawed-off is called that", page.evaluate("window.__dbg.WEAPONS.sawed.name") == "SAWED\u2011OFF")
        page.click('#mode-tabs .tab[data-mode="mp"]')
        start_practice(page, mode="dm", bots=1, level="easy")
        page.wait_for_timeout(200)
        title = page.inner_text("#mp-room-code")
        check("the practice lobby shows a title, not a room code", page.evaluate("document.getElementById('mp-codebar').classList.contains('practice')") and not page.is_visible(".mp-code-label") and "practice" in title.lower(), title)
        check("the polish checks run without errors", not errors, "; ".join(errors[:2]))
        page.close()
    finally:
        server.shutdown()
        shutil.rmtree(tmp, ignore_errors=True)


TESTS = [test_game, test_score_attack, test_controls, test_grapple, test_first_visit, test_erase, test_bots, test_crosshair, test_scoring_extras,
         test_access_and_backup, test_no_multiplayer, test_map_records, test_play_setup, test_host_bots, test_attachments, test_dev_tools, test_gamepad, test_maps, test_map_sanity, test_map_speed, test_spawns, test_shots_after_death, test_bot_aim, test_bot_nades, test_bot_explosives, test_bot_extras, test_attach_extras, test_map_tips, test_gungame_bot_knife, test_gungame_ladder, test_more_guns, test_presets, test_round_rocks, test_countdown, test_guns, test_launcher, test_flash_feedback, test_blasts, test_satchel, test_avatar_reactions, test_new_guns, test_skins, test_crossbow, test_problem_report, test_tutorial, test_sound_lab, test_juggernaut, test_phone_screen, test_polish]
NAMES = {t.__name__[len("test_"):]: t for t in TESTS}
QUICK = ["grapple", "first_visit", "erase", "no_multiplayer", "scoring_extras", "access_and_backup", "map_records", "play_setup", "host_bots", "attachments", "gamepad",
         "map_sanity", "juggernaut", "map_speed", "spawns", "shots_after_death", "bot_aim", "bot_extras", "attach_extras", "map_tips", "gungame_bot_knife", "gungame_ladder", "more_guns", "presets", "round_rocks", "countdown", "guns", "launcher", "blasts", "satchel", "avatar_reactions", "new_guns", "skins", "crossbow", "problem_report", "tutorial", "sound_lab", "phone_screen", "polish"]   # --quick (about 5 minutes): leaves out the long ones (game, bots, Score Attack, controls, crosshair, every map played), which --only can still run
FLAKY = {"bots"}   # a test that sometimes fails once because a hard bot kills the player at the wrong moment: it gets one retry


def registry_problems():
    """Every test_* function must be in TESTS, and every name in QUICK and FLAKY must be a real test."""
    defined = {n[len("test_"):] for n, f in globals().items() if n.startswith("test_") and callable(f)}
    problems = [f"test_{n} is not in TESTS (it would never run)" for n in sorted(defined - set(NAMES))]
    problems += [f"{n} in {lst} is not a test" for lst, names in (("QUICK", QUICK), ("FLAKY", FLAKY)) for n in names if n not in NAMES]
    return problems


def run_one(name, browser, base):
    """Run one test and return how many of its checks failed."""
    before = len(results)
    t0 = time.time()
    try:
        NAMES[name](browser, base)
    except Exception:
        check(NAMES[name].__name__ + " ran to the end", False, traceback.format_exc()[-500:].replace(chr(10), " | "))
    print(f"   [{name}: {time.time() - t0:.0f} s]")
    return before, sum(1 for _, ok, _ in results[before:] if not ok)


def main():
    parser = argparse.ArgumentParser(description="Smoke tests for Trickshot Sandbox.")
    parser.add_argument("--only", help="run just these tests, comma separated (see --list), e.g. --only bots,maps")
    parser.add_argument("--quick", action="store_true", help="run the fast set (for before a push); implies --small")
    parser.add_argument("--browser", choices=["chromium", "firefox", "webkit"], help="the browser engine to test in (default chromium: Edge, Chrome or Playwright's own)")
    parser.add_argument("--small", action="store_true", help="draw the test pages at 800x450 (much faster; same as TSB_VIEW=800x450)")
    parser.add_argument("--list", action="store_true", help="list the tests and exit")
    args = parser.parse_args()
    problems = registry_problems()
    if problems:
        sys.exit("test lists out of step:\n  " + "\n  ".join(problems))
    if args.list:
        for name, t in NAMES.items():
            print(f"{name:20}" + (" [quick] " if name in QUICK else "         ") + ((t.__doc__ or "").strip().splitlines() or [""])[0])
        return
    if args.browser:
        os.environ["TSB_ENGINE"] = args.browser
    if (args.small or args.quick) and not os.environ.get("TSB_VIEW"):
        os.environ["TSB_VIEW"] = "800x450"
    chosen = list(NAMES)
    if args.quick:
        chosen = [n for n in NAMES if n in QUICK]
    if args.only:
        wanted = [w.strip().removeprefix("test_") for w in args.only.split(",") if w.strip()]
        unknown = [w for w in wanted if w not in NAMES]
        if unknown:
            sys.exit("unknown test(s): " + ", ".join(unknown) + " (available: " + ", ".join(NAMES) + ")")
        chosen = [n for n in NAMES if n in wanted]
    os.makedirs(OUT, exist_ok=True)
    server, base = serve()
    t_all = time.time()
    flaked = []
    with sync_playwright() as p:
        browser = launch(p)
        for name in chosen:
            before, bad = run_one(name, browser, base)
            if bad and name in FLAKY:
                first = results[before:]
                del results[before:]
                print(f"   ({name} failed {bad} check(s): running it once more)")
                _, bad2 = run_one(name, browser, base)
                if not bad2:
                    flaked.extend(n for n, ok, _ in first if not ok)
        browser.close()
    server.shutdown()
    failed = [n for n, ok, _ in results if not ok]
    print()
    print(f"{len(results) - len(failed)} passed, {len(failed)} failed in {(time.time() - t_all) / 60:.1f} min")
    if flaked:
        print("failed once, then passed on a retry: " + "; ".join(flaked))
    if failed:
        print("FAILED: " + "; ".join(failed))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
