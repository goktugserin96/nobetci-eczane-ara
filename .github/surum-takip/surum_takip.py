#!/usr/bin/env python3
"""Keeps an app's force-update config in step with the App Store.

Runs every hour in the app's support-site repo (.github/workflows/surum-takip.yml).
Python 3 standard library only.

  latest  := the version live on the App Store, as soon as it is seen
  minimum := that version once it has been live for grace_hours (24 by default),
             unless it needs a newer iOS than the version minimum holds now:
             people on the older iOS could not install it and would be locked out

No value is ever lowered, and every other byte of the config (other keys, key
order, spacing, final newline) stays as it was. When Apple's lookup fails or
answers with garbage, nothing changes and the exit code is 0 with a ::warning::,
so a bad hour does not become a failed-job e-mail. A broken settings, config or
state file exits 1: that needs a person.

  python3 .github/surum-takip/surum_takip.py [--dry-run]       (from the repo root)
  python3 surum_takip.py --protect LIVE NEW [--settings FILE]
      Guard for publish scripts that copy an app repo's config over the live one:
      raises NEW's minimum/latest to LIVE's wherever LIVE is higher.

Settings (.github/surum-takip/ayarlar.json):
  app_store_id  App Store id, a string of digits
  bundle_id     the app's bundle id; lookup results for anything else are ignored
  storefronts   storefronts to ask, e.g. ["tr", "us"]; the highest version wins
  config_path   the file the app reads, relative to the repo root
  minimum_key   key path exactly as the app reads it, e.g. ["ios", "minimum"]
  latest_key    e.g. ["ios", "latest"]
  state_path    this script's own record: when each version was first seen and
                the iOS it needs
  grace_hours   hours a version must be live before it becomes the minimum (24)
  hold          true: change nothing (for a bad release that must not be forced)
  app           a name for the log
"""

import argparse
import datetime as dt
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.request

LOOKUP = "https://itunes.apple.com/lookup"
TIMEOUT = 10  # seconds per request
RETRY_PAUSE = 3  # seconds before the one retry
USER_AGENT = "surum-takip/1.0"
DEFAULT_SETTINGS = os.path.join(".github", "surum-takip", "ayarlar.json")
DEFAULT_GRACE_HOURS = 24
STORE_VERSION = re.compile(r"\d+(\.\d+){0,3}")
CONFIG_VERSION = re.compile(r"\d+(\.\d+){0,3}(\+\d+)?")  # what the apps accept
OS_VERSION = re.compile(r"\d+(\.\d+){0,3}")
STOREFRONT = re.compile(r"[a-z]{2}")
# Always guarded by --protect, on top of the keys named in the settings.
PROTECTED = (("ios", "minimum"), ("ios", "latest"), ("android", "minimum"), ("android", "latest"))


class Problem(Exception):
    """A local file is wrong and a person has to look (exit 1)."""


# ---------------------------------------------------------------- versions

def vkey(version):
    """Numeric sort key: '1.0.10' -> (1, 0, 10, 0). A '+build' suffix is ignored."""
    parts = [int(p) for p in version.split("+", 1)[0].strip().split(".")]
    return tuple(parts + [0] * (4 - len(parts)))


def is_config_version(value):
    return isinstance(value, str) and CONFIG_VERSION.fullmatch(value.strip()) is not None


def newest(values):
    values = [v for v in values if v]
    return max(values, key=vkey) if values else None


def iso(moment):
    return moment.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(text):
    moment = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("no time zone")
    return moment.astimezone(dt.timezone.utc)


# ---------------------------------------------------------------- GitHub annotations

def _escape(text, prop=False):
    text = str(text).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return text.replace(":", "%3A").replace(",", "%2C") if prop else text


def annotate(level, message, title="Force update"):
    """A ::warning:: or ::error:: line: shown on the run's page in GitHub Actions."""
    print("::%s title=%s::%s" % (level, _escape(title, True), _escape(message)), flush=True)


# ---------------------------------------------------------------- JSON, edited in place

_WS = " \t\n\r"
_SCALAR = re.compile(r"-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?|true|false|null")


def _no_constants(name):
    raise ValueError("%s is not JSON" % name)


def parse_json(text, what):
    try:
        return json.loads(text, parse_constant=_no_constants)
    except ValueError as exc:
        raise Problem("%s is not valid JSON: %s" % (what, exc))


def value_spans(text):
    """Map every key path of a JSON document to the (start, end) spans of its values.

    The text must already be valid JSON. A path is a tuple of keys (array items
    by index); a path with two spans is a duplicate key.
    """
    spans = {}
    size = len(text)

    def skip(i):
        while i < size and text[i] in _WS:
            i += 1
        return i

    def string_end(i):  # text[i] is the opening quote
        i += 1
        while text[i] != '"':
            i += 2 if text[i] == "\\" else 1
        return i + 1

    def value(i, path):
        i = skip(i)
        start, first = i, text[i]
        if first == "{":
            i = skip(i + 1)
            if text[i] == "}":
                i += 1
            else:
                while True:
                    key_end = string_end(i)
                    key = json.loads(text[i:key_end])
                    i = skip(value(skip(key_end) + 1, path + (key,)))
                    if text[i] == "}":
                        i += 1
                        break
                    i = skip(i + 1)
        elif first == "[":
            i = skip(i + 1)
            if text[i] == "]":
                i += 1
            else:
                index = 0
                while True:
                    i = skip(value(i, path + (index,)))
                    index += 1
                    if text[i] == "]":
                        i += 1
                        break
                    i += 1
        elif first == '"':
            i = string_end(i)
        else:
            i = _SCALAR.match(text, i).end()
        spans.setdefault(path, []).append((start, i))
        return i

    value(0, ())
    return spans


def string_at(text, spans, path, what):
    """The string at path, or a Problem saying why there is none."""
    for size in range(1, len(path)):  # a doubled parent key: the app reads only its last copy
        parent = spans.get(tuple(path[:size]), [])
        if len(parent) > 1:
            raise Problem("%s has %s %d times" % (what, ".".join(path[:size]), len(parent)))
    name = ".".join(path)
    hits = spans.get(tuple(path), [])
    if not hits:
        raise Problem("%s has no %s" % (what, name))
    if len(hits) > 1:
        raise Problem("%s has %s %d times" % (what, name, len(hits)))
    token = text[hits[0][0]:hits[0][1]]
    if not token.startswith('"'):
        raise Problem("%s: %s is %s, not a string" % (what, name, token))
    return json.loads(token)


def replace_strings(text, changes, what):
    """Swap the string values at the given paths and touch nothing else."""
    spans = value_spans(text)
    expected = parse_json(text, what)
    edits = []
    for path, new in changes.items():
        (start, end), = spans[tuple(path)]
        edits.append((start, end, json.dumps(new, ensure_ascii=False)))
        node = expected
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = new
    for start, end, token in sorted(edits, reverse=True):
        text = text[:start] + token + text[end:]
    if parse_json(text, what) != expected:  # cannot happen; refuse rather than write a wrong file
        raise Problem("%s: editing in place went wrong; nothing written" % what)
    return text


def read_text(path, what):
    try:
        with open(path, encoding="utf-8", newline="") as handle:
            return handle.read()
    except OSError as exc:
        raise Problem("cannot read %s %s: %s" % (what, path, exc.strerror or exc))


def write_text(path, text):
    folder = os.path.dirname(path)
    if folder:
        os.makedirs(folder, exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    os.replace(temp, path)


# ---------------------------------------------------------------- settings and state

def load_settings(path):
    data = parse_json(read_text(path, "settings"), path)
    if not isinstance(data, dict):
        raise Problem("%s must hold a JSON object" % path)

    def need(key, ok, wanted, default=None):
        value = data.get(key, default)
        if not ok(value):
            raise Problem("%s: %s must be %s" % (path, key, wanted))
        return value

    def relative(value):
        return (isinstance(value, str) and value != "" and not os.path.isabs(value)
                and ".." not in value.replace("\\", "/").split("/"))

    def key_path(value):
        return isinstance(value, list) and value and all(isinstance(k, str) and k for k in value)

    settings = {
        "app_store_id": need("app_store_id", lambda v: isinstance(v, str) and v.isdigit(), "the App Store id as a string of digits"),
        "bundle_id": need("bundle_id", lambda v: isinstance(v, str) and v.strip() != "", "the bundle id"),
        "storefronts": need("storefronts", lambda v: isinstance(v, list) and v and all(isinstance(c, str) and STOREFRONT.fullmatch(c) for c in v) and len(set(v)) == len(v), 'a list of different storefront codes such as ["tr", "us"]'),
        "config_path": need("config_path", relative, "a path inside the repo"),
        "state_path": need("state_path", relative, "a path inside the repo"),
        "minimum_key": need("minimum_key", key_path, 'a key path such as ["ios", "minimum"]'),
        "latest_key": need("latest_key", key_path, 'a key path such as ["ios", "latest"]'),
        "grace_hours": need("grace_hours", lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 24 * 365, "a number of hours", DEFAULT_GRACE_HOURS),
        "hold": need("hold", lambda v: isinstance(v, bool), "true or false", False),
    }
    if settings["minimum_key"] == settings["latest_key"]:  # latest moves at once: minimum would skip the grace
        raise Problem("%s: minimum_key and latest_key must be different keys" % path)
    settings["app"] = data.get("app") if isinstance(data.get("app"), str) else settings["app_store_id"]
    return settings


def load_state(path):
    if not os.path.exists(path):
        return {"versions": {}}
    state = parse_json(read_text(path, "state"), path)
    versions = state.get("versions") if isinstance(state, dict) else None
    if not isinstance(versions, dict):
        raise Problem('%s must hold {"versions": {...}}' % path)
    for version, record in versions.items():
        if not STORE_VERSION.fullmatch(version) or not isinstance(record, dict):
            raise Problem("%s: bad record for %r" % (path, version))
        seen, need_os = record.get("first_seen"), record.get("minimum_os")
        if seen is not None:
            try:
                parse_iso(seen)
            except (TypeError, ValueError):
                raise Problem("%s: %s first_seen %r is not a UTC time" % (path, version, seen))
        if need_os is not None and not (isinstance(need_os, str) and OS_VERSION.fullmatch(need_os)):
            raise Problem("%s: %s minimum_os %r is not an iOS version" % (path, version, need_os))
    return state


def state_text(state):
    versions = state["versions"]
    state["versions"] = {v: versions[v] for v in sorted(versions, key=vkey)}
    return json.dumps(state, indent=2, ensure_ascii=False) + "\n"


def record_for(versions, version):
    """The state key equal to version as a number ('1.0' finds '1.0.0'), or None."""
    for key in versions:
        if vkey(key) == vkey(version):
            return key
    return None


# ---------------------------------------------------------------- Apple's lookup

def http_get(url):
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.status, response.read(2000000)
    except urllib.error.HTTPError as exc:
        return exc.code, b""


def ask_store(app_id, bundle_id, country, fetch=http_get, sleep=time.sleep):
    """Ask one storefront. Returns ("live", info), ("absent", why), ("other", why) or ("error", why).

    "other": Apple answered for an app with a different bundle id (settings mix-up?).

    The random t= parameter gets past Akamai's cache, which otherwise answers
    for up to 24 h with an old copy (seen: "no result" 11 h after a release).
    """
    why = ""
    for attempt in (1, 2):
        if attempt == 2:
            sleep(RETRY_PAUSE)
        url = "%s?id=%s&country=%s&t=%s" % (LOOKUP, app_id, country, secrets.token_hex(6))
        try:
            status, body = fetch(url)
        except Exception as exc:  # DNS, timeout, TLS, reset: try once more
            why = "%s: %s" % (type(exc).__name__, exc)
            continue
        if status != 200:
            why = "HTTP %s" % status
            continue
        try:
            data = json.loads(body.decode("utf-8") if isinstance(body, bytes) else body)
        except (ValueError, RecursionError):  # RecursionError: absurdly nested garbage
            why = "answer is not JSON"
            continue
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            why = "answer has no results list"
            continue
        if not all(isinstance(r, dict) for r in results):
            why = "answer has a results list that is not all objects"
            continue
        mine = [r for r in results if str(r.get("trackId")) == app_id and r.get("bundleId") == bundle_id]
        if not mine:
            others = sorted({str(r.get("bundleId")) for r in results})
            if others:
                return "other", "ignored a result for another app (bundle id %s)" % ", ".join(others)
            return "absent", "not on sale here"
        version = mine[0].get("version")
        if not (isinstance(version, str) and STORE_VERSION.fullmatch(version.strip())):
            why = "odd version %r" % (version,)
            continue
        need_os = mine[0].get("minimumOsVersion")
        if not (isinstance(need_os, str) and OS_VERSION.fullmatch(need_os.strip())):
            need_os = None
        released = mine[0].get("currentVersionReleaseDate")
        return "live", {"version": version.strip(), "minimum_os": need_os and need_os.strip(),
                        "released": released if isinstance(released, str) else None}
    return "error", why


# ---------------------------------------------------------------- the hourly bump

def bump(root, settings_path, dry_run=False, message_file=None, now=None, fetch=http_get, sleep=time.sleep):
    now = now or dt.datetime.now(dt.timezone.utc)
    s = load_settings(settings_path)
    config_path = os.path.join(root, s["config_path"])
    state_path = os.path.join(root, s["state_path"])
    min_key, lat_key = tuple(s["minimum_key"]), tuple(s["latest_key"])
    min_name, lat_name = ".".join(min_key), ".".join(lat_key)

    text = read_text(config_path, "config")
    parse_json(text, config_path)
    spans = value_spans(text)
    current = {}
    for key, name in ((min_key, min_name), (lat_key, lat_name)):
        value = string_at(text, spans, key, s["config_path"])
        if not is_config_version(value):
            raise Problem("%s: %s is %r, which the app does not read as a version" % (s["config_path"], name, value))
        current[key] = value
    state = load_state(state_path)
    before = state_text(json.loads(json.dumps(state)))
    versions = state["versions"]

    print("%s · App Store %s · %s (%s %s, %s %s)" % (
        s["app"], s["app_store_id"], s["config_path"], min_name, current[min_key], lat_name, current[lat_key]))

    live, failed, odd = [], [], []
    for country in s["storefronts"]:
        kind, info = ask_store(s["app_store_id"], s["bundle_id"], country, fetch, sleep)
        if kind == "live":
            live.append(info)
            print("  %s: %s (needs iOS %s, released %s)" % (country, info["version"], info["minimum_os"] or "?", info["released"] or "?"))
        else:
            if kind == "error":
                failed.append("%s (%s)" % (country, info))
            elif kind == "other":
                odd.append(country)
                annotate("warning", "%s: %s: %s, expected %s" % (s["app"], country, info, s["bundle_id"]))
            print("  %s: %s" % (country, "lookup failed: " + info if kind == "error" else info))
    if failed:
        annotate("warning", "%s: App Store lookup failed for %s" % (s["app"], "; ".join(failed)))
    if not live:
        print("  nothing changed: " + ("not on sale in " + ", ".join(s["storefronts"]) if not failed and not odd
                                       else "no usable answer from the App Store"))
        return 0

    notes = []
    seen = newest(i["version"] for i in live)
    seen_os = newest(i["minimum_os"] for i in live if vkey(i["version"]) == vkey(seen))
    key = record_for(versions, seen)
    if key is None:
        versions[seen] = {"first_seen": iso(now), "minimum_os": seen_os}
        notes.append("%s first seen live now (needs iOS %s)" % (seen, seen_os or "?"))
    else:
        record = versions[key]
        if record.get("first_seen") is None:  # a seeded record: the store's word replaces the seed
            record["first_seen"] = iso(now)
            record["minimum_os"] = seen_os or record.get("minimum_os")
            record.pop("note", None)
            notes.append("%s first seen live now (needs iOS %s)" % (key, record["minimum_os"] or "?"))
        elif seen_os and record.get("minimum_os") is None:
            record["minimum_os"] = seen_os
            notes.append("%s needs iOS %s" % (key, seen_os))
        elif seen_os and vkey(seen_os) != vkey(record["minimum_os"]):
            annotate("warning", "%s: the App Store says %s needs iOS %s; recorded %s, kept" % (s["app"], key, seen_os, record["minimum_os"]))

    # The newest version ever seen live: a stale edge of Apple's CDN may answer
    # with an older one, but the store cannot go back to it.
    store = newest([seen] + [v for v, r in versions.items() if r.get("first_seen")])
    store_record = versions[record_for(versions, store)]
    print("  App Store version: %s" % store)

    changes = {}
    if vkey(store) > vkey(current[lat_key]):
        changes[lat_key] = store
        print("  %s: %s -> %s" % (lat_name, current[lat_key], store))
    else:
        print("  %s: %s (unchanged)" % (lat_name, current[lat_key]))

    if vkey(store) <= vkey(current[min_key]):
        print("  %s: %s (unchanged)" % (min_name, current[min_key]))
    else:
        due = parse_iso(store_record["first_seen"]) + dt.timedelta(hours=s["grace_hours"])
        if now < due:
            print("  %s: %s; %s becomes the minimum at %s (%g h after it was first seen)" % (
                min_name, current[min_key], store, iso(due), s["grace_hours"]))
        else:
            base = record_for(versions, current[min_key])
            base_os = versions[base].get("minimum_os") if base else None
            store_os = newest([store_record.get("minimum_os"), seen_os if vkey(seen) == vkey(store) else None])
            if base_os is None or store_os is None:
                held = "the iOS %s needs is %s" % (
                    (current[min_key], "not recorded") if base_os is None else (store, "unknown"))
            elif vkey(store_os) > vkey(base_os):
                held = ("%s needs iOS %s but %s runs on iOS %s: people on the older iOS could not install "
                        "the update and would be locked out" % (store, store_os, current[min_key], base_os))
            else:
                held = None
            if held:
                annotate("warning", "%s: %s stays %s, not raised to %s: %s. Raise it by hand in %s if that is acceptable." % (
                    s["app"], min_name, current[min_key], store, held, s["config_path"]))
                print("  %s: %s (held: %s)" % (min_name, current[min_key], held))
            else:
                changes[min_key] = store
                print("  %s: %s -> %s (live since %s)" % (min_name, current[min_key], store, store_record["first_seen"]))

    new_text = replace_strings(text, changes, s["config_path"]) if changes else text
    new_state = state_text(state)
    for note in notes:
        print("  %s: %s" % (os.path.basename(s["state_path"]), note))
    if new_text == text and new_state == before:
        print("  nothing to write")
        return 0
    if s["hold"]:
        print("  hold is on in the settings: nothing written")
        return 0
    if dry_run:
        print("  dry run: nothing written")
        return 0
    if new_text != text:
        write_text(config_path, new_text)
    if new_state != before:
        write_text(state_path, new_state)
    if message_file:
        done = ["%s %s" % (k[-1], v) for k, v in sorted(changes.items(), key=lambda kv: kv[0] != min_key)]
        subject = "Force update: " + (", ".join(done) if done else "recorded " + ", ".join(n.split(" ")[0] for n in notes))
        body = ["%s: %s -> %s" % (".".join(k), current[k], v) for k, v in changes.items()] + notes
        write_text(message_file, subject + "\n\n" + "\n".join(body) + "\n")
    print("  written")
    return 0


# ---------------------------------------------------------------- publish guard

def protect(live_path, new_path, settings_path=None):
    """Raise NEW's minimum/latest to LIVE's where LIVE is higher (publish scripts)."""
    paths = list(PROTECTED)
    if settings_path and os.path.exists(settings_path):
        s = load_settings(settings_path)
        for key in (tuple(s["minimum_key"]), tuple(s["latest_key"])):
            if key not in paths:
                paths.append(key)
    if not os.path.exists(live_path):
        print("version guard: no live copy, nothing to keep")
        return 0
    live_text = read_text(live_path, "live config")
    try:
        parse_json(live_text, live_path)
    except Problem as exc:
        print("version guard: the live copy is not used: %s" % exc)
        return 0
    live_spans = value_spans(live_text)
    new_text = read_text(new_path, "config")
    parse_json(new_text, new_path)
    new_spans = value_spans(new_text)

    changes = {}
    for path in paths:
        name = ".".join(path)
        try:
            live_value = string_at(live_text, live_spans, path, "live")
        except Problem:
            continue
        if not is_config_version(live_value):
            continue
        try:
            new_value = string_at(new_text, new_spans, path, new_path)
        except Problem as exc:
            raise Problem("%s; the live file has %s %s and publishing would drop it" % (exc, name, live_value))
        if not is_config_version(new_value):
            raise Problem("%s: %s is %r, not a version (the live file has %s)" % (new_path, name, new_value, live_value))
        if vkey(live_value) > vkey(new_value):
            changes[path] = live_value
            print("version guard: %s stays %s (live); the copy being published has %s" % (name, live_value, new_value))
        else:
            print("version guard: %s %s (live %s)" % (name, new_value, live_value))
    if changes:
        write_text(new_path, replace_strings(new_text, changes, new_path))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Keep force-update minimum/latest in step with the App Store.")
    parser.add_argument("--settings", help="settings file (default: ROOT/%s)" % DEFAULT_SETTINGS)
    parser.add_argument("--root", default=".", help="repo root; settings paths are relative to it (default: .)")
    parser.add_argument("--dry-run", action="store_true", help="print the planned change, write nothing")
    parser.add_argument("--message-file", help="write a commit message here when something changed")
    parser.add_argument("--now", help="pretend it is this UTC time (ISO 8601); for tests")
    parser.add_argument("--protect", nargs=2, metavar=("LIVE", "NEW"),
                        help="publish guard: keep LIVE's minimum/latest in NEW wherever they are higher")
    args = parser.parse_args(argv)
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
    try:
        if args.protect:
            return protect(args.protect[0], args.protect[1], args.settings)
        now = parse_iso(args.now) if args.now else None
        return bump(args.root, args.settings or os.path.join(args.root, DEFAULT_SETTINGS),
                    dry_run=args.dry_run, message_file=args.message_file, now=now)
    except Problem as exc:
        annotate("error", str(exc))
        return 1


if __name__ == "__main__":
    sys.exit(main())
