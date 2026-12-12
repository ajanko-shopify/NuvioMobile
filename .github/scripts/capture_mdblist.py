#!/usr/bin/env python3
"""Capture the MDBList settings page of the Nuvio debug app on a running emulator.

The script walks the real UI (first-run gates, Settings, Integrations, MDBList Ratings) by reading
`uiautomator dump` and tapping the centre of the matching node. The provider order it reports is read
back from the UI hierarchy after every change, so each screenshot is backed by the on-screen state.

  --variant before  base app: page and provider list (no reorder controls exist)
  --variant after   PR build: also move providers with the arrows and check the order survives a restart
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import traceback
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

# Row order of the provider list on the settings page.
BASE_ORDER = [
    "IMDb",
    "TMDB",
    "Rotten Tomatoes",
    "Metacritic",
    "Trakt",
    "Letterboxd",
    "Audience Score",
    "MyAnimeList",
]
DEFAULT_ORDER = [
    "IMDb",
    "TMDB",
    "Trakt",
    "Letterboxd",
    "MyAnimeList",
    "Rotten Tomatoes",
    "Audience Score",
    "Metacritic",
]
PROVIDERS = BASE_ORDER
PROFILE_NAME = "Reviewer"
DUMP_PATH = "/sdcard/window_dump.xml"
BOUNDS_RE = re.compile(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
DISMISS_LABELS = ["Not now", "Maybe later", "No thanks", "Later", "Skip", "Dismiss", "Got it", "OK", "Close"]
SETTINGS_ROOT_MARKERS = ["Appearance", "Playback", "Advanced", "About"]
EXACT, PREFIX, CONTAINS = 0, 1, 2


def log(message):
    print(f"[capture {time.strftime('%H:%M:%S')}] {message}", flush=True)


@dataclass
class Node:
    cls: str
    text: str
    desc: str
    enabled: bool
    clickable: bool
    checkable: bool
    checked: bool
    selected: bool
    x1: int
    y1: int
    x2: int
    y2: int

    @property
    def cx(self):
        return (self.x1 + self.x2) // 2

    @property
    def cy(self):
        return (self.y1 + self.y2) // 2

    @property
    def area(self):
        return max(0, self.x2 - self.x1) * max(0, self.y2 - self.y1)

    def labels(self):
        return [label for label in (self.text, self.desc) if label]

    def describe(self):
        return (
            f"{self.cls.split('.')[-1]:<16} text={self.text!r} desc={self.desc!r} "
            f"[{self.x1},{self.y1}][{self.x2},{self.y2}] clickable={int(self.clickable)} "
            f"enabled={int(self.enabled)} checked={int(self.checked)} selected={int(self.selected)}"
        )


def parse_nodes(xml_text):
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    nodes = []
    for el in root.iter("node"):
        match = BOUNDS_RE.match(el.get("bounds", ""))
        if not match:
            continue
        x1, y1, x2, y2 = (int(v) for v in match.groups())
        nodes.append(
            Node(
                cls=el.get("class", ""),
                text=el.get("text", ""),
                desc=el.get("content-desc", ""),
                enabled=el.get("enabled") == "true",
                clickable=el.get("clickable") == "true",
                checkable=el.get("checkable") == "true",
                checked=el.get("checked") == "true",
                selected=el.get("selected") == "true",
                x1=x1,
                y1=y1,
                x2=x2,
                y2=y2,
            )
        )
    return nodes


def match_level(node, needle):
    """EXACT, PREFIX or CONTAINS for the best label of `node`; None if nothing matches.

    Compose merges the texts of a row into one node ("Title,Description"), hence the prefix match.
    """
    best = None
    for label in node.labels():
        if label == needle:
            level = EXACT
        elif label.startswith(needle):
            level = PREFIX
        elif needle in label:
            level = CONTAINS
        else:
            continue
        best = level if best is None else min(best, level)
    return best


def find(nodes, needle, level=CONTAINS):
    """Most specific visible node whose text or content description matches `needle`."""
    hits = []
    for node in nodes:
        if node.area == 0:
            continue
        found = match_level(node, needle)
        if found is not None and found <= level:
            hits.append((found, node.area, node.y1, node))
    hits.sort(key=lambda hit: hit[:3])
    return hits[0][3] if hits else None


def signature(nodes):
    return hash(tuple((n.cls, n.text, n.desc, n.x1, n.y1, n.x2, n.y2, n.checked, n.enabled) for n in nodes))


def provider_order(nodes):
    """Provider rows visible on screen, top to bottom."""
    found = []
    for provider in PROVIDERS:
        node = find(nodes, provider, PREFIX)
        if node is not None:
            found.append((node.y1, provider))
    return [provider for _, provider in sorted(found)]


def moved(order, provider, offset):
    items = list(order)
    index = items.index(provider)
    items[index], items[index + offset] = items[index + offset], items[index]
    return items


def visible_subset(expected, seen):
    return [provider for provider in expected if provider in seen]


def arrow_for(nodes, provider, description):
    row = find(nodes, provider, PREFIX)
    if row is None:
        raise RuntimeError(f"row {provider!r} is not visible")
    half = max((row.y2 - row.y1) // 2, 60)
    arrows = [n for n in nodes if n.desc == description and abs(n.cy - row.cy) <= half and n.x1 >= row.x1]
    if not arrows:
        raise RuntimeError(f"no {description!r} control next to {provider!r}")
    return min(arrows, key=lambda n: abs(n.cy - row.cy))


class Device:
    def __init__(self, out):
        self.out = out
        self.debug = out / "debug"
        self.debug.mkdir(parents=True, exist_ok=True)
        self.package = None
        self.width = 1080
        self.height = 2400
        self.relaunches = 0

    def adb(self, *args, check=True, timeout=120):
        cmd = ["adb", *args]
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
        if check and proc.returncode != 0:
            stderr = proc.stderr.decode("utf-8", "replace")[:500]
            raise RuntimeError(f"{' '.join(cmd)} failed ({proc.returncode}): {stderr}")
        return proc

    def shell(self, *args, check=True, timeout=120):
        return self.adb("shell", *args, check=check, timeout=timeout)

    def shell_text(self, *args, timeout=120):
        return self.shell(*args, check=False, timeout=timeout).stdout.decode("utf-8", "replace")

    def safe_zone(self):
        """Vertical band that is clear of the header and the floating bottom navigation."""
        return self.height * 0.14, self.height * 0.82

    def prepare(self):
        match = re.search(r"(\d+)x(\d+)", self.shell_text("wm", "size"))
        if match:
            self.width, self.height = int(match.group(1)), int(match.group(2))
        log(f"screen {self.width}x{self.height}")
        for prop in ("ro.build.version.sdk", "ro.product.model", "ro.product.cpu.abilist"):
            log(f"{prop} = {self.shell_text('getprop', prop).strip()}")
        for cmd in (
            ("settings", "put", "global", "hide_error_dialogs", "1"),
            ("svc", "power", "stayon", "true"),
            ("input", "keyevent", "82"),
            ("settings", "put", "system", "accelerometer_rotation", "0"),
            ("settings", "put", "system", "user_rotation", "0"),
            ("settings", "put", "global", "sysui_demo_allowed", "1"),
        ):
            self.shell(*cmd, check=False)
        demo = "com.android.systemui.demo"
        for extra in (
            ["-e", "command", "enter"],
            ["-e", "command", "clock", "-e", "hhmm", "0941"],
            ["-e", "command", "battery", "-e", "level", "100", "-e", "plugged", "false"],
            ["-e", "command", "notifications", "-e", "visible", "false"],
        ):
            self.shell("am", "broadcast", "-a", demo, *extra, check=False)
        self.adb("logcat", "-c", check=False)

    def third_party_packages(self):
        out = self.shell_text("pm", "list", "packages", "-3")
        return {line.split(":", 1)[1].strip() for line in out.splitlines() if line.startswith("package:")}

    def install(self, apk):
        before = self.third_party_packages()
        proc = self.adb("install", "-r", "-g", apk, timeout=900)
        log(f"install: {proc.stdout.decode('utf-8', 'replace').strip()}")
        after = self.third_party_packages()
        candidates = sorted(after - before) or sorted(after)
        if not candidates:
            raise RuntimeError("no third-party package found after install")
        self.package = candidates[0]
        log(f"package under test: {self.package}")

    def launch(self):
        self.shell("monkey", "-p", self.package, "-c", "android.intent.category.LAUNCHER", "1", check=False)
        time.sleep(3)

    def app_running(self):
        return bool(self.shell_text("pidof", self.package).strip())

    def force_stop(self):
        self.shell("am", "force-stop", self.package, check=False)
        time.sleep(2)

    def snap(self, path):
        for _ in range(3):
            data = self.adb("exec-out", "screencap", "-p", timeout=60).stdout
            if data.startswith(PNG_SIGNATURE):
                path.write_bytes(data)
                return
            time.sleep(1)
        raise RuntimeError(f"screencap did not return a PNG for {path.name}")

    def dump(self, tag):
        xml_text = ""
        for _ in range(6):
            # A failed dump leaves the previous file behind, which would be read back as if it were fresh.
            self.shell("rm", "-f", DUMP_PATH, check=False)
            self.shell("uiautomator", "dump", DUMP_PATH, check=False, timeout=90)
            xml_text = self.adb("exec-out", "cat", DUMP_PATH, check=False).stdout.decode("utf-8", "replace")
            if "<hierarchy" in xml_text:
                break
            time.sleep(2)
        nodes = parse_nodes(xml_text)
        (self.debug / f"{tag}.xml").write_text(xml_text)
        (self.debug / f"{tag}.txt").write_text("\n".join(node.describe() for node in nodes))
        labels = [label for node in nodes for label in node.labels()]
        log(f"dump {tag}: {len(nodes)} nodes; labels: {labels[:24]}")
        return nodes

    def tap(self, node, why):
        log(f"tap {why!r} at ({node.cx}, {node.cy})")
        self.shell("input", "tap", str(node.cx), str(node.cy))
        time.sleep(1.5)

    def key(self, code):
        self.shell("input", "keyevent", str(code))
        time.sleep(1)

    def swipe(self, start, end):
        x = self.width // 2
        self.shell("input", "swipe", str(x), str(int(self.height * start)), str(x), str(int(self.height * end)), "600")
        time.sleep(1.2)

    def swipe_up(self):
        self.swipe(0.72, 0.34)

    def swipe_down(self):
        self.swipe(0.34, 0.72)

    def type_text(self, text):
        self.shell("input", "text", text)
        time.sleep(1)

    def hide_keyboard(self):
        if "mInputShown=true" in self.shell_text("dumpsys", "input_method"):
            log("hiding soft keyboard")
            self.key(4)

    def save_logcat(self):
        proc = self.adb("logcat", "-d", "-v", "threadtime", check=False, timeout=120)
        text = proc.stdout.decode("utf-8", "replace")
        (self.out / "logcat.txt").write_text(text)
        crashes = [line for line in text.splitlines() if "FATAL EXCEPTION" in line]
        (self.out / "logcat_crashes.txt").write_text("\n".join(crashes))
        return len(crashes)


class Walker:
    """Drives the app from first launch to the MDBList settings page."""

    def __init__(self, dev, trace):
        self.dev = dev
        self.trace = trace
        self.name_attempts = 0
        self.profile_created = False

    def to_mdblist(self, tag, max_steps=70, budget_seconds=720):
        dev = self.dev
        deadline = time.time() + budget_seconds
        seen = {}
        for step in range(max_steps):
            if time.time() > deadline:
                break
            name = f"{tag}_{step:02d}"
            nodes = dev.dump(name)
            try:
                dev.snap(dev.debug / f"{name}.png")
            except RuntimeError as err:
                log(str(err))
            if find(nodes, "Enable MDBList Ratings"):
                self.trace.append(f"{tag}: reached the MDBList page after {step} steps")
                return nodes
            if not dev.app_running():
                if dev.relaunches >= 2:
                    raise RuntimeError("the app process is gone and the relaunch limit is reached")
                dev.relaunches += 1
                log("app process is gone; relaunching")
                self.trace.append(f"{tag}: step {step}: app process gone, relaunched")
                dev.launch()
                continue

            rule, action = self.decide(nodes)
            key = (rule, signature(nodes))
            seen[key] = seen.get(key, 0) + 1
            count = seen[key]
            if count >= 10:
                raise RuntimeError(f"stuck on {rule!r}: the UI did not change after {count} attempts")
            if rule == "wait" and count in (3, 6):
                log("still waiting; scrolling in case the target is below the fold")
                (dev.swipe_up if count == 3 else dev.swipe_down)()
                continue
            if rule != "wait" and count in (4, 7):
                log("no progress; pressing BACK")
                dev.key(4)
                continue
            self.trace.append(f"{tag}: step {step}: {rule}")
            log(f"step {step}: {rule}")
            action()
        raise RuntimeError(f"did not reach the MDBList page within {max_steps} steps / {budget_seconds}s")

    def decide(self, nodes):
        dev = self.dev
        top, bottom = dev.safe_zone()

        def go(node, why):
            """Tap `node`, or scroll first when it sits under the header or the navigation bar."""
            if node.cy > bottom:
                return f"{why} (scroll down)", dev.swipe_up
            if node.cy < top:
                return f"{why} (scroll up)", dev.swipe_down
            return why, lambda: dev.tap(node, why)

        node = find(nodes, "External ratings providers")
        if node:
            return go(node, "open MDBList Ratings on Integrations")

        if find(nodes, "Create Profile"):
            field = next((n for n in nodes if n.cls.endswith("EditText")), None)
            if field is not None and PROFILE_NAME not in field.text and self.name_attempts < 3:
                return "type the profile name", lambda: self.type_name(field)
            self.profile_created = True
            return "tap Create Profile", lambda: dev.tap(find(nodes, "Create Profile"), "Create Profile")

        if find(nodes, "watching?"):
            done = find(nodes, "Done", EXACT)
            if done and self.profile_created:
                return "leave profile edit mode", lambda: dev.tap(done, "Done")
            card = find(nodes, PROFILE_NAME)
            if card and self.profile_created:
                return "select the profile", lambda: dev.tap(card, PROFILE_NAME)
            add = find(nodes, "Add Profile")
            if add:
                return "tap the Add Profile card", lambda: dev.tap(add, "Add Profile")
            manage = find(nodes, "Manage Profiles")
            if manage:
                return "tap Manage Profiles", lambda: dev.tap(manage, "Manage Profiles")
            return "wait", lambda: time.sleep(4)

        node = find(nodes, "Continue Without Account")
        if node:
            return go(node, "continue without an account")

        tabs = {label: find(nodes, label, EXACT) for label in ("Home", "Search", "Library", "Profile")}
        if all(tabs.values()):
            node = find(nodes, "Integrations", PREFIX)
            if node:
                return go(node, "open Integrations on Settings")
            on_settings = tabs["Profile"].selected or any(
                find(nodes, marker, PREFIX) for marker in SETTINGS_ROOT_MARKERS
            )
            if on_settings:
                return "scroll Settings to find Integrations", dev.swipe_up
            return "open the Profile tab (Settings)", lambda: dev.tap(tabs["Profile"], "Profile tab")

        for label in DISMISS_LABELS:
            node = find(nodes, label, EXACT)
            if node:
                return f"dismiss a prompt via {label!r}", lambda n=node, l=label: dev.tap(n, l)

        return "wait", lambda: time.sleep(4)

    def type_name(self, field):
        dev = self.dev
        self.name_attempts += 1
        dev.tap(field, "profile name field")
        dev.type_text(PROFILE_NAME)
        dev.hide_keyboard()


def reveal(dev, tag, needle, attempts=10):
    """Scroll until a node matching `needle` is clear of the header and the navigation bar."""
    top, bottom = dev.safe_zone()
    for i in range(attempts):
        nodes = dev.dump(f"{tag}_{i}")
        node = find(nodes, needle, PREFIX)
        if node is not None and top < node.cy < bottom:
            return nodes
        if node is not None and node.cy <= top:
            dev.swipe_down()
        else:
            dev.swipe_up()
    raise RuntimeError(f"could not bring {needle!r} into view")


def scroll_to_end(dev, tag, attempts=12):
    previous = None
    nodes = []
    for i in range(attempts):
        nodes = dev.dump(f"{tag}_{i}")
        current = signature(nodes)
        if current == previous:
            return nodes
        previous = current
        dev.swipe_up()
    return nodes


def write_step_summary(result):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [f"### MDBList capture: {result['variant']}", ""]
    if result.get("error"):
        lines += ["**The run failed:**", "", "```", result["error"].strip(), "```", ""]
    if result["checks"]:
        lines += ["| Check | Result | Detail |", "|---|---|---|"]
        for item in result["checks"]:
            detail = str(item["detail"]).replace("|", "\\|")
            lines.append(f"| {item['name']} | {'pass' if item['ok'] else '**FAIL**'} | {detail} |")
        lines.append("")
    for name, order in result["orders"].items():
        lines.append(f"- `{name}`: {' > '.join(order) if order else '(none visible)'}")
    lines.append("")
    lines.append("Screenshots: " + ", ".join(f"`{name}`" for name in result["screenshots"]))
    with open(path, "a", encoding="utf-8") as handle:
        handle.write("\n".join(lines) + "\n")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--apk", required=True)
    parser.add_argument("--variant", choices=["before", "after"], required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    dev = Device(out)
    trace = []
    result = {
        "variant": args.variant,
        "trace": trace,
        "orders": {},
        "checks": [],
        "screenshots": [],
        "error": None,
    }

    def check(name, ok, detail=""):
        result["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        log(f"check {'PASS' if ok else 'FAIL'}: {name} {detail}")

    def shot(name):
        path = out / f"{args.variant}_{name}.png"
        dev.snap(path)
        result["screenshots"].append(path.name)
        log(f"screenshot {path.name}")

    def record_order(name, nodes):
        order = provider_order(nodes)
        result["orders"][name] = order
        log(f"order[{name}] = {order}")
        return order

    try:
        dev.prepare()
        dev.install(args.apk)
        result["package"] = dev.package
        dev.launch()
        walker = Walker(dev, trace)

        nodes = walker.to_mdblist("nav")
        shot("1_mdblist_page")

        master = find(nodes, "Enable MDBList Ratings")
        result["master_switch_initially_on"] = master.checked
        if not master.checked:
            dev.tap(master, "Enable MDBList Ratings")
            master = find(dev.dump("after_enable"), "Enable MDBList Ratings")
        if master is not None and master.checkable:
            check("MDBList ratings are switched on", master.checked)

        nodes = scroll_to_end(dev, "providers")
        order = record_order("default", nodes)
        base = DEFAULT_ORDER if args.variant == "after" else BASE_ORDER
        check("all eight provider rows are visible", len(order) == len(PROVIDERS), str(order))
        check("rows follow the expected default order", order == visible_subset(base, order), str(order))
        arrows = [n for n in nodes if n.desc in ("Move up", "Move down")]
        if args.variant == "after":
            check("each provider row has Move up and Move down controls", len(arrows) == 2 * len(order), f"{len(arrows)} controls")
        else:
            check("the base build has no reorder controls", not arrows, f"{len(arrows)} controls")
        shot("2_providers_default")

        if args.variant == "after":
            up = arrow_for(nodes, "Metacritic", "Move up")
            check("Move up is enabled on Metacritic", up.enabled)
            dev.tap(up, "Move up on Metacritic")
            nodes = dev.dump("after_move_up")
            order = record_order("after_move_up", nodes)
            expected_up = moved(DEFAULT_ORDER, "Metacritic", -1)
            check("Metacritic moved above Audience Score", order == visible_subset(expected_up, order), str(order))
            shot("3_after_move_up")

            nodes = reveal(dev, "reveal_imdb", "IMDb")
            down = arrow_for(nodes, "IMDb", "Move down")
            check("Move down is enabled on IMDb", down.enabled)
            dev.tap(down, "Move down on IMDb")
            nodes = dev.dump("after_move_down")
            order = record_order("after_move_down", nodes)
            expected_down = moved(expected_up, "IMDb", 1)
            check("IMDb moved below TMDB", order == visible_subset(expected_down, order), str(order))
            shot("4_after_move_down")

            dev.force_stop()
            dev.launch()
            walker.to_mdblist("restart")
            nodes = scroll_to_end(dev, "providers_restart")
            restored = record_order("after_restart", nodes)
            check("the order survives an app restart", restored == visible_subset(expected_down, restored), str(restored))
            shot("5_after_restart")
    except Exception:
        result["error"] = traceback.format_exc()
        log(result["error"])
        try:
            dev.snap(out / f"{args.variant}_error.png")
        except Exception:
            pass
    finally:
        try:
            result["crash_lines_in_logcat"] = dev.save_logcat()
        except Exception as err:
            log(f"logcat failed: {err}")
        (out / "result.json").write_text(json.dumps(result, indent=2))
        write_step_summary(result)

    failed = [c for c in result["checks"] if not c["ok"]]
    log(f"done: error={bool(result['error'])} failed_checks={len(failed)}")
    return 1 if result["error"] or failed else 0


if __name__ == "__main__":
    sys.exit(main())
