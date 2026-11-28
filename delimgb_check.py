#!/usr/bin/env python3
"""Spremlja DELIM GB na številki Moj Telekom in jih po potrebi samodejno podari.

  python delimgb_check.py login   enkratna ročna prijava (z 2FA), shrani session.json
  python delimgb_check.py         preverjanje (cron, vsakih 10 minut)

Nastavitve so v .env (glej .env.example).
"""

import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from getpass import getpass
from html import unescape
from pathlib import Path
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright

BASE = "https://moj.telekom.si"
LOGIN_HOST = "prijava.telekom.si"
HERE = Path(__file__).resolve().parent
SESSION_FILE = HERE / "session.json"   # piškotki prijave
STATE_FILE = HERE / "state.json"       # števci in zastavice
LOCAL_TZ = ZoneInfo("Europe/Ljubljana")
SHARE_SIZES = (5, 10, 20, 50)          # količine, ki jih ponuja Telekom


class SessionExpired(Exception):
    pass


@dataclass
class Amount:
    gb: float
    expires: str | None = None


@dataclass
class Config:
    recipient: str
    donor: str
    threshold: float
    share_gb: int
    share_max_month: float
    fail_alert_after: int
    alert_repeat_hours: float
    session_warn_days: float


# ---------- branje strani ----------

def html_to_text(html: str) -> str:
    text = re.sub(r"<script.*?</script>|<[^>]+>", " ", html, flags=re.S)
    return re.sub(r"\s+", " ", unescape(text)).strip()


def to_gb(number: str, unit: str) -> float:
    value = float(number.replace(".", "").replace(",", "."))   # "1.024,5" -> 1024.5
    return value / 1024 if unit.upper() == "MB" else value


def parse_received(html: str) -> Amount:
    """'Prejeti GB v SLO 12 GB Poteče: 30. 11. 2026' -> Amount(12, '30. 11. 2026')."""
    text = html_to_text(html)
    if "Moje količine" not in text:
        raise ValueError("stran s porabo prejemnika ni prava")
    m = re.search(r"Prejeti GB v SLO\s+([\d.,]+)\s*(GB|MB)(?:\s+Poteče:\s*([\d. ]+\d{4}))?", text)
    return Amount(to_gb(m[1], m[2]), m[3]) if m else Amount(0.0)   # brez vrstice = nič prejetega


def parse_pool(html: str) -> tuple[float, float]:
    """'Na voljo še 91 GB od 500 GB' -> (91, 500)."""
    m = re.search(r"Na voljo še\s+([\d.,]+)\s*(GB|MB)\s+od\s+([\d.,]+)\s*(GB|MB)", html_to_text(html))
    if not m:
        raise ValueError("stanja DELIM GB ni na strani")
    return to_gb(m[1], m[2]), to_gb(m[3], m[4])


# ---------- pomožno ----------

def load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, sep, value = line.strip().partition("=")
        if sep and not key.startswith("#"):
            os.environ.setdefault(key.strip(), value.strip().strip('"'))


def load_config() -> Config:
    env = os.environ
    missing = [k for k in ("RECIPIENT", "DONOR", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID") if not env.get(k)]
    if missing:
        sys.exit(f"V .env manjka: {', '.join(missing)}")
    cfg = Config(
        recipient=env["RECIPIENT"],
        donor=env["DONOR"],
        threshold=float(env.get("THRESHOLD_GB", "5")),
        share_gb=int(env.get("SHARE_GB", "5")),
        share_max_month=float(env.get("SHARE_MAX_GB_MONTH", "50")),
        fail_alert_after=int(env.get("FAIL_ALERT_AFTER", "3")),
        alert_repeat_hours=float(env.get("ALERT_REPEAT_HOURS", "6")),
        session_warn_days=float(env.get("SESSION_WARN_DAYS", "2")),
    )
    if cfg.share_gb not in SHARE_SIZES:
        sys.exit(f"SHARE_GB mora biti ena od: {', '.join(map(str, SHARE_SIZES))}")
    return cfg


def now() -> datetime:
    return datetime.now(LOCAL_TZ)


def stamp(t: datetime | None = None) -> str:
    return (t or now()).isoformat(timespec="minutes")


def nice(iso: str | None) -> str:
    return datetime.fromisoformat(iso).strftime("%d. %m. %Y %H:%M") if iso else "?"


def gb(x: float) -> str:
    return f"{x:.1f}".replace(".", ",").removesuffix(",0") + " GB"


def in_month_rollover(t: datetime) -> bool:
    """Telekom 1. v mesecu ob polnoči ponastavi količine; takrat podatki niso zanesljivi."""
    return t.day == 1 and t.hour == 0 and t.minute < 20


def load_state() -> dict:
    return json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def notify(text: str) -> None:
    """Pošlje obvestilo. Za nov kanal (npr. Discord) dodaj klic tukaj."""
    print(f"[obvestilo] {text}")
    send_telegram(text)


def send_telegram(text: str) -> None:
    token, chat_id = os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"]
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=15)


def session_expiry() -> datetime | None:
    """Kdaj poteče prijava (piškotek KEYCLOAK_SESSION)."""
    if not SESSION_FILE.exists():
        return None
    for c in json.loads(SESSION_FILE.read_text(encoding="utf-8")).get("cookies", []):
        if c["name"] == "KEYCLOAK_SESSION" and c.get("expires", -1) > 0:
            return datetime.fromtimestamp(c["expires"], LOCAL_TZ)
    return None


# ---------- Moj Telekom ----------

def fetch_panel(page, path: str) -> str:
    """Prava navigacija, da brskalnik sledi tihi SSO preusmeritvi in osveži sejo."""
    page.goto(BASE + path, wait_until="networkidle")
    if LOGIN_HOST in page.url:
        raise SessionExpired()
    return page.content()


def js_click(locator) -> None:
    """Klik iz JS: v brskalniku brez okna lepljiva glava prekrije gumbe."""
    locator.evaluate("e => e.click()")


def share(page, cfg: Config) -> None:
    """Podari cfg.share_gb s cfg.donor na cfg.recipient (3 koraki, kot v brskalniku)."""
    option = f"Delim {cfg.share_gb} GB"

    fetch_panel(page, f"/sl/Applications/DataSharing/Index/{cfg.donor}")
    form = page.locator("form[action*='DataSharing/Confirm']")
    item = form.locator("ul.dd-options li", has_text=cfg.recipient)
    if not item.count():
        raise ValueError(f"številke {cfg.recipient} ni na seznamu prejemnikov")
    item.first.dispatch_event("click")
    service_id = form.locator(f"input[name$='.OptionName'][value='{option}']").evaluate(
        "e => e.parentElement.querySelector(\"input[name$='.ServiceId']\").value")
    for box in (form.locator(f"#check-{service_id}"), form.locator("input[type=checkbox][name=agree]")):
        if not box.is_checked():
            js_click(box)
    if not form.locator("input[name=ReceiverMsisdn]").input_value() == cfg.recipient:
        raise ValueError("prejemnik ni izbran")
    js_click(form.locator("button[type=submit]"))
    page.wait_for_load_state("networkidle")

    # potrditev: preveri, da je na strani res to, kar želimo
    form = page.locator("form[action*='DataSharing/Finalize']")
    text = page.locator("body").inner_text()
    number = f"{cfg.recipient[:3]} {cfg.recipient[3:6]} {cfg.recipient[6:]}"
    if not form.count() or option not in text or number not in text or "0 €" not in text:
        raise ValueError("stran za potrditev podarjanja ni taka, kot je pričakovano")
    for box in form.locator("input[type=checkbox]").all():
        if not box.is_checked():
            js_click(box)
    js_click(form.locator("button[type=submit]"))
    page.wait_for_load_state("networkidle")

    if "ZAKLJUČENO" not in page.locator("body").inner_text():
        raise ValueError("Telekom ni potrdil podarjanja")


def login_in_window(page) -> None:
    """Brskalnik z oknom: prijaviš se sam."""
    print("Prijavi se v oknu brskalnika (5 minut) ...")
    page.wait_for_url(lambda url: url.startswith(BASE), timeout=300_000)


def login_in_terminal(page) -> None:
    """Brez okna: e-pošto, geslo in kodo 2FA vpišeš v terminal. Shranijo se le piškotki."""
    page.get_by_label(re.compile("e-?mail|e-pošta", re.I)).fill(input("E-pošta: "))
    page.get_by_label(re.compile("password|geslo", re.I)).fill(getpass("Geslo: "))
    page.get_by_role("button", name=re.compile("log in|prijava", re.I)).click()

    deadline = time.monotonic() + 300
    while LOGIN_HOST in page.url:
        if time.monotonic() > deadline:
            raise TimeoutError("Prijava se ni končala v 5 minutah")
        page.wait_for_load_state("networkidle")
        page.screenshot(path=HERE / "login.png")   # poglej, če korak ni jasen
        code_input = page.locator("input:visible:not([type=hidden]):not([type=password])").first
        if code_input.count():
            print("\n" + page.locator("body").inner_text()[:600])
            code_input.click()
            page.keyboard.type(input("\nKoda (ali Enter za preskok): ").strip())
            page.keyboard.press("Enter")
        else:
            page.wait_for_timeout(3000)   # npr. čaka potrditev v aplikaciji Moj Telekom


def login(in_terminal: bool) -> None:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=in_terminal)
        context = browser.new_context()
        page = context.new_page()
        page.goto(BASE + "/")
        if LOGIN_HOST in page.url:
            (login_in_terminal if in_terminal else login_in_window)(page)
        page.wait_for_load_state("networkidle")
        context.storage_state(path=SESSION_FILE)
        browser.close()
    SESSION_FILE.chmod(0o600)
    expires = session_expiry()
    print(f"Shranjeno v {SESSION_FILE.name}, prijava velja do {nice(stamp(expires)) if expires else '?'}.")
    print("Ob prijavi na drugi napravi kopiraj session.json k skripti na strežniku.")


# ---------- preverjanje ----------

def warn_session(state: dict, cfg: Config) -> None:
    """Enkrat opozori, preden prijava poteče. Nova prijava (drug datum) opozorilo ponastavi."""
    expires = session_expiry()
    if not expires:
        return
    if state.get("session_expires") != stamp(expires):
        state.update(session_expires=stamp(expires), session_warned=False)
    left = expires - now()
    if timedelta(0) < left < timedelta(days=cfg.session_warn_days) and not state.get("session_warned"):
        notify(f"Prijava v Moj Telekom poteče {nice(stamp(expires))}.\n"
               "Prijavi se znova: python delimgb_check.py login")
        state["session_warned"] = True


def record_failure(state: dict, cfg: Config, expired: bool, error: str) -> None:
    """Šteje napake zapored; obvesti po FAIL_ALERT_AFTER, nato vsakih ALERT_REPEAT_HOURS."""
    state["fail_count"] = state.get("fail_count", 0) + 1
    state["last_error"] = error
    last = state.get("last_alert_at")
    due = not last or now() - datetime.fromisoformat(last) >= timedelta(hours=cfg.alert_repeat_hours)
    if state["fail_count"] >= cfg.fail_alert_after and due:
        if expired:
            notify("Prijava v Moj Telekom je potekla, preverjanje DELIM GB stoji.\n"
                   "Prijavi se znova: python delimgb_check.py login\n"
                   f"Zadnje uspešno preverjanje: {nice(state.get('last_ok'))}")
        else:
            notify(f"Preverjanje DELIM GB ne deluje ({state['fail_count']}-krat zapored).\n"
                   f"Zadnja napaka: {error}\n"
                   f"Zadnje uspešno preverjanje: {nice(state.get('last_ok'))}")
        state["last_alert_at"] = stamp()


def top_up(page, state: dict, cfg: Config, received: Amount, pool_left: float) -> None:
    """Pod pragom podari SHARE_GB, dokler ni dosežena mesečna meja."""
    month = now().strftime("%Y-%m")
    shared = state.get("shared", {})
    if shared.get("month") != month:
        shared = {"month": month, "gb": 0}
    if shared["gb"] + cfg.share_gb > cfg.share_max_month:
        if state.get("cap_alerted") != month:
            notify(f"{cfg.recipient} ima le še {gb(received.gb)}, a mesečna meja "
                   f"{gb(cfg.share_max_month)} je dosežena, zato ne podarim več.")
            state["cap_alerted"] = month
        return
    if pool_left < cfg.share_gb:
        raise ValueError(f"na {cfg.donor} je le še {gb(pool_left)}, premalo za {gb(cfg.share_gb)}")

    share(page, cfg)
    shared["gb"] += cfg.share_gb
    state.update(shared=shared, pending_share={"before": received.gb, "at": stamp()})
    notify(f"Podarjenih {gb(cfg.share_gb)} številki {cfg.recipient} (prej {gb(received.gb)}). "
           f"Ta mesec skupaj {gb(shared['gb'])} od {gb(cfg.share_max_month)}.")


def check(cfg: Config) -> int:
    if in_month_rollover(now()):
        print("Preskočeno: mesečna ponastavitev (1., 00.00–00.20)")
        return 0

    state = load_state()
    warn_session(state, cfg)
    try:
        if not SESSION_FILE.exists():
            raise SessionExpired()
        with sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(storage_state=SESSION_FILE, viewport={"width": 1280, "height": 2000})
            page = context.new_page()
            received = parse_received(fetch_panel(page, f"/sl/MobileDashboard/MobileReadonly/PrepaidUsage/{cfg.recipient}"))
            pool_left, pool_total = parse_pool(fetch_panel(page, f"/sl/MobileDashboard/MobileReadonly/DataShare/{cfg.donor}"))

            pending = state.get("pending_share")
            if pending:
                # podarjeni GB morajo biti vidni, sicer je to napaka
                if received.gb <= pending["before"]:
                    raise ValueError(f"podarjeni GB (od {nice(pending['at'])}) še niso vidni na {cfg.recipient}")
                state["pending_share"] = None
            elif received.gb < cfg.threshold:
                top_up(page, state, cfg, received, pool_left)

            context.storage_state(path=SESSION_FILE)   # shrani osvežene piškotke
            browser.close()
    except SessionExpired:
        print("Prijava je potekla", file=sys.stderr)
        record_failure(state, cfg, expired=True, error="prijava je potekla")
        save_state(state)
        return 1
    except Exception as exc:
        print(f"Napaka: {exc}", file=sys.stderr)
        record_failure(state, cfg, expired=False, error=str(exc).splitlines()[0][:300])
        save_state(state)
        return 1

    expires = f", poteče {received.expires}" if received.expires else ""
    summary = f"{cfg.recipient}: {gb(received.gb)}{expires} | {cfg.donor}: {gb(pool_left)} od {gb(pool_total)}"
    print(summary)
    state.update(fail_count=0, last_error=None, last_alert_at=None, last_ok=stamp(), last=summary)
    save_state(state)
    return 0


if __name__ == "__main__":
    load_dotenv(HERE / ".env")
    if sys.argv[1:2] == ["login"]:
        # brez zaslona (SSH) -> prijava v terminalu; --window/--cli izsilita način
        has_screen = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) or os.name == "nt"
        login(in_terminal="--cli" in sys.argv or (not has_screen and "--window" not in sys.argv))
    else:
        sys.exit(check(load_config()))
