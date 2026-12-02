#!/usr/bin/env python3
"""Steam Workshop downloader Telegram bot (runs on GitHub Actions).
Flow: workshop link -> steamcmd download -> zip -> GitHub Release (permanent link)
      -> sendDocument to Telegram (via local Bot API server: 2000MB vs 50MB).
"""
import json, os, re, sys, time, shutil, traceback, zipfile, subprocess
import requests

TOKEN  = os.environ.get("BOT_TOKEN", "").strip()
API    = os.environ.get("TG_API", "https://api.telegram.org").rstrip("/")
REPO   = os.environ.get("TG_REPO", "").strip()
GHT    = os.environ.get("GITHUB_TOKEN", "").strip()
MODE   = os.environ.get("MODE", "poll")
ITEM   = os.environ.get("ITEM_ID", "105982362").strip()
STATE  = "state.json"
WORK   = "/tmp/wk"
UA     = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
PART   = 49 * 1024 * 1024          # <50MB: fits plain bot API
MAXDIR = 1950 * 1024 * 1024        # local server cap ~2000MB

def log(*a):
    print(*a, flush=True)

# ---------------- telegram ----------------
def tg(method, **payload):
    r = requests.post(f"{API}/bot{TOKEN}/{method}", json=payload, timeout=75)
    d = r.json()
    if not d.get("ok"):
        raise RuntimeError(f"tg {method}: {d.get('error_code')} {d.get('description')}")
    return d["result"]

def _post_doc(base, chat_id, path, caption, timeout):
    name = os.path.basename(path)
    with open(path, "rb") as f:
        r = requests.post(f"{base}/bot{TOKEN}/sendDocument",
                          data={"chat_id": str(chat_id), "caption": caption[:1024]},
                          files={"document": (name, f, "application/zip")},
                          timeout=timeout)
    try:
        return r.json()
    except Exception:
        return {"ok": False, "description": f"HTTP {r.status_code}"}

def send_file(chat_id, path, caption):
    size = os.path.getsize(path)
    if size <= MAXDIR:
        bases = [API] if not API.startswith("http://localhost") else [API, "https://api.telegram.org"]
        for base in bases:
            try:
                d = _post_doc(base, chat_id, path, caption, timeout=1800)
                if d.get("ok"):
                    return True
                desc = str(d.get("description", ""))
                log("send failed via", base, "->", desc[:160])
                if "too large" in desc.lower() or "entity too large" in desc.lower():
                    break
            except Exception as e:
                log("send error via", base, str(e)[:160])
    # fallback: split into <50MB parts (works on ANY api base)
    log("splitting into parts")
    n, total = 0, os.path.getsize(path)
    with open(path, "rb") as f:
        while True:
            chunk = f.read(PART)
            if not chunk:
                break
            n += 1
            part = f"{path}.part{n:03d}"
            with open(part, "wb") as pf:
                pf.write(chunk)
            cap = caption if n == 1 else f"part {n}/{ '?'} "
            try:
                with open(part, "rb") as pf:
                    requests.post(f"{API}/bot{TOKEN}/sendDocument",
                                  data={"chat_id": str(chat_id), "caption": cap[:1024]},
                                  files={"document": (os.path.basename(part), pf, "application/octet-stream")},
                                  timeout=600)
            except Exception as e:
                log("part send failed", n, str(e)[:120])
            os.remove(part)
    base = os.path.basename(path)
    try:
        tg("sendMessage", chat_id=chat_id,
           text=f"🧩 {n} parts ({total/1048576:.0f} MB). Reassemble:\ncat {base}.part* > {base}")
    except Exception:
        pass
    return True

# ---------------- steam workshop ----------------
def fetch(url):
    r = requests.get(url, headers={"User-Agent": UA}, timeout=45)
    r.raise_for_status()
    return r.text

def workshop_info(item_id):
    #1) Steam Web API (keyless) - community HTML rate-limits datacenter IPs with429
    try:
        r = requests.post(
            "https://api.steampowered.com/ISteamRemoteStorage/GetPublishedFileDetails/v1",
            data={"itemcount": 1, f"publishedfileids[0]": item_id},
            headers={"User-Agent": UA}, timeout=30)
        det = ((r.json().get("response") or {}).get("publishedfiledetails") or [])
        if det and det[0].get("result") == 1 and det[0].get("consumer_app_id"):
            log(f"webapi: app={det[0]['consumer_app_id']} title={det[0].get('title')!r}")
            return int(det[0]["consumer_app_id"]), det[0].get("title") or item_id
        log("webapi: no usable details:", str(det)[:200])
    except Exception as e:
        log("webapi failed:", str(e)[:150])
    #2) community HTML with backoff
    last = None
    for i in range(4):
        try:
            html = fetch(f"https://steamcommunity.com/sharedfiles/filedetails/?id={item_id}")
            appid = None
            m = re.search(r'data-appid="(\d+)"', html) or re.search(r"steamcommunity\.com/app/(\d+)", html)
            if m:
                appid = int(m.group(1))
            title = None
            m = re.search(r'class="workshopItemTitle[^"]*"[^>]*>(.*?)</', html, re.S)
            if m:
                title = m.group(1).strip()
            if not title:
                m = re.search(r"<title>\s*Steam Workshop::\s*(.*?)\s*</title>", html, re.S)
                if m:
                    title = m.group(1).strip()
            if appid:
                return appid, (title or item_id)
            last = RuntimeError("no appid in page")
        except Exception as e:
            last = e
            log(f"community attempt {i+1}: {str(e)[:130]}")
            time.sleep(12 * (i + 1))
    raise RuntimeError(f"could not resolve workshop item {item_id}: {last}")

def steamcmd_download(appid, item_id):
    sc = os.path.expanduser("~/steamcmd/steamcmd.sh")
    if not os.path.exists(sc):
        raise RuntimeError("steamcmd missing on runner")
    os.makedirs(WORK, exist_ok=True)
    p = subprocess.run([sc, "+login", "anonymous",
                        "+workshop_download_item", str(appid), str(item_id), "+quit"],
                       capture_output=True, text=True, timeout=1500,
                       cwd=os.path.dirname(sc))
    out = ((p.stdout or "") + (p.stderr or ""))
    log("steamcmd exit", p.returncode, "| tail:", out[-400:].replace("\n", " | "))
    for root in [os.path.expanduser("~/steamcmd"), os.path.expanduser("~/.steam"),
                 os.path.expanduser("~/Steam"), os.path.expanduser("~/steamapps"), WORK]:
        if not os.path.isdir(root):
            continue
        for dp, dns, fns in os.walk(root):
            if os.path.basename(dp) == str(item_id) and fns:
                return dp
    low = out.lower()
    hint = ""
    if "no subscription" in low or "requires" in low and "login" in low:
        hint = " (game requires a logged-in Steam account, anonymous refused)"
    raise RuntimeError(f"download produced no files{hint}\n{out[-500:]}")

def zip_folder(folder, item_id, title):
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", title)[:60].strip("._-") or "item"
    zpath = os.path.join(WORK, f"{item_id}_{safe}.zip")
    if os.path.exists(zpath):
        os.remove(zpath)
    base = os.path.basename(folder.rstrip("/\\"))
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for dp, dns, fns in os.walk(folder):
            for fn in fns:
                fp = os.path.join(dp, fn)
                z.write(fp, os.path.join(base, os.path.relpath(fp, folder)))
    return zpath

# ---------------- github release = permanent download link ----------------
def gh(method, path, payload=None, base="https://api.github.com", raw=None, ctype=None, params=None):
    url = base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = raw if raw is not None else (json.dumps(payload).encode() if payload is not None else None)
    req = urllib.request.Request(url, data=data, method=method,
        headers={"Authorization": f"Bearer {GHT}",
                 "Accept": "application/vnd.github+json", "User-Agent": "wdbot",
                 **({"Content-Type": ctype} if ctype else {})})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            b = r.read()
            return r.status, (json.loads(b) if b else {})
    except urllib.error.HTTPError as e:
        b = e.read()
        try:
            return e.code, json.loads(b)
        except Exception:
            return e.code, {"raw": b[:300].decode("utf-8", "replace")}

import urllib.parse

def release_upload(item_id, title, zpath):
    tag = f"item-{item_id}"
    st, rel = gh("POST", f"/repos/{REPO}/releases",
                 {"tag_name": tag, "name": f"{title} ({item_id})"})
    if st == 409 or (st == 422 and "already_exists" in str(rel)):
        st, rel = gh("GET", f"/repos/{REPO}/releases/tags/{tag}")
    if st != 201 and st != 200:
        raise RuntimeError(f"release create failed: {st} {str(rel)[:200]}")
    rid = rel["id"]
    name = os.path.basename(zpath)
    for a in rel.get("assets", []):
        if a["name"] == name:
            gh("DELETE", f"/repos/{REPO}/releases/assets/{a['id']}")
    size = os.path.getsize(zpath)
    if size > 2 * 1024 * 1024 * 1024:
        raise RuntimeError("zip >2GB - exceeds GitHub release asset limit")
    size = os.path.getsize(zpath)
    if size > 1500 * 1024 * 1024:
        raise RuntimeError("zip too big for a single-shot upload (>1.5GB)")
    with open(zpath, "rb") as f:
        blob = f.read()
    st, asset = gh("POST", f"/repos/{REPO}/releases/{rid}/assets",
                   raw=blob, ctype="application/zip", params={"name": name},
                   base="https://uploads.github.com")
    if st != 201:
        raise RuntimeError(f"asset upload failed: {st} {str(asset)[:200]}")
    return asset["browser_download_url"]

# ---------------- state ----------------
def load_state():
    try:
        with open(STATE) as f:
            return json.load(f)
    except Exception:
        return {"offset": 0, "chat_id": None}

def save_state(s):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE)

def git_push_state():
    try:
        subprocess.run(["git", "config", "user.name", "workshop-bot"],
                       capture_output=True, check=False)
        subprocess.run(["git", "config", "user.email", "bot@users.noreply.github.com"],
                       capture_output=True, check=False)
        try:
            last = float(subprocess.check_output(["git", "log", "-1", "--format=%ct"],
                                                 text=True).strip())
            if time.time() - last > 6 * 3600:
                with open("heartbeat.txt", "w") as f:
                    f.write(str(int(time.time())))
        except Exception:
            with open("heartbeat.txt", "w") as f:
                f.write(str(int(time.time())))
        subprocess.run(["git", "add", "-A"], capture_output=True, check=False)
        st = subprocess.run(["git", "status", "--porcelain"],
                            capture_output=True, text=True)
        if not st.stdout.strip():
            return
        subprocess.run(["git", "commit", "-m", "state update"],
                       capture_output=True, check=True, timeout=60)
        subprocess.run(["git", "push"], capture_output=True, check=True, timeout=180)
        log("state pushed")
    except Exception as e:
        log("push skipped:", str(e)[:200])

# ---------------- message handling ----------------
def handle(msg, state):
    chat_id = msg["chat"]["id"]
    if state.get("chat_id") != chat_id:
        state["chat_id"] = chat_id
    text = (msg.get("text") or "").strip()
    if not text:
        return
    if text.startswith("/start") or text.startswith("/help"):
        tg("sendMessage", chat_id=chat_id,
           text=("Steam Workshop downloader \U0001f3ae\n\n"
                 "Send a workshop link or file ID, e.g.\n"
                 "https://steamcommunity.com/sharedfiles/filedetails/?id=105982362\n\n"
                 "I reply with the zip + a permanent download link."))
        return
    m = re.search(r"\b(\d{8,12})\b", text)
    if not m:
        tg("sendMessage", chat_id=chat_id,
           text="Send a Steam Workshop link or its numeric file ID.")
        return
    process(m.group(1), chat_id)

def process(item_id, chat_id):
    folder = zpath = None
    try:
        appid, title = workshop_info(item_id)
        log(f"item {item_id}: {title!r} app={appid}")
        tg("sendMessage", chat_id=chat_id,
           text=f"⬇️ Downloading {title} (app {appid}, id {item_id})")
        folder = steamcmd_download(appid, item_id)
        zpath = zip_folder(folder, item_id, title)
        size = os.path.getsize(zpath)
        log(f"zip ok: {zpath} {size/1048576:.1f} MB")
        tg("sendMessage", chat_id=chat_id,
           text=f"📦 Zipped {size/1048576:.1f} MB - uploading for the link ...")
        link = release_upload(item_id, title, zpath)
        log("link:", link)
        caption = f"\U0001f4e6 {title}\nid {item_id} - app {appid} - {size/1048576:.1f} MB\n{link}"
        send_file(chat_id, zpath, caption)
        log("DELIVERED", item_id)
    except Exception:
        log("PROCESS ERROR:\n" + traceback.format_exc())
        try:
            tg("sendMessage", chat_id=chat_id,
               text="❌ " + traceback.format_exc()[-700:])
        except Exception:
            pass
    finally:
        if folder:
            shutil.rmtree(folder, ignore_errors=True)
        if zpath and os.path.exists(zpath):
            try:
                os.remove(zpath)
            except Exception:
                pass

# ---------------- smoke: full pipeline, no inbound needed ----------------
def smoke():
    log(f"=== SMOKE item={ITEM} api={API} repo={REPO or '-'} ===")
    if API.startswith("http://localhost"):
        try:
            requests.get(API + "/", timeout=8)
            log("local Bot API server: REACHABLE")
        except Exception as e:
            log("local Bot API server: DOWN ->", str(e)[:120])
    appid, title = workshop_info(ITEM)
    log(f"item: {title!r} app={appid}")
    folder = steamcmd_download(appid, ITEM)
    log("folder:", folder, "| files:", len(os.listdir(folder)))
    zpath = zip_folder(folder, ITEM, title)
    size = os.path.getsize(zpath)
    log(f"zip: {size/1048576:.1f} MB")
    link = release_upload(ITEM, title, zpath)
    log("LINK:", link)
    state = load_state()
    if TOKEN and state.get("chat_id"):
        log("also sending to chat", state["chat_id"])
        send_file(state["chat_id"], zpath,
                  f"\U0001f4e6 {title} (smoke)\n{link}")
    else:
        log("telegram send skipped (no token/chat yet)")
    shutil.rmtree(folder, ignore_errors=True)
    os.remove(zpath)
    log("SMOKE OK")

def main():
    log(f"mode={MODE} api={API} repo={REPO or '-'} token={'yes' if TOKEN else 'no'}")
    if MODE == "smoke":
        smoke()
        return
    if not TOKEN:
        log("BOT_TOKEN not set yet - idle exit")
        return
    me = tg("getMe")
    log(f"bot alive: @{me.get('username')}")
    state = load_state()
    while True:
        try:
            ups = tg("getUpdates", offset=state.get("offset", 0), timeout=50,
                     allowed_updates=["message"])
        except Exception as e:
            log("poll error:", str(e)[:200])
            time.sleep(5)
            continue
        dirty = False
        for u in ups:
            state["offset"] = u["update_id"] + 1
            dirty = True
            if "message" in u:
                try:
                    handle(u["message"], state)
                except Exception:
                    log(traceback.format_exc())
        save_state(state)
        if dirty:
            git_push_state()

if __name__ == "__main__":
    try:
        main()
    finally:
        try:
            save_state(load_state())
        except Exception:
            pass
