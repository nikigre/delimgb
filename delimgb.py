#!/usr/bin/env python3
"""DELIM GB na Moj Telekom: preverjanje, samodejno in ročno podarjanje.

  delimgb.py login [--window | --cli]               enkratna ročna prijava (z 2FA)
  delimgb.py status 041000000 [...]                 izpiše stanje, nič ne podari
  delimgb.py check 041000000 [...] [--topup 10]     preverjanje za cron
  delimgb.py share 041000000 50                     podari takoj

Privzete nastavitve so v .env (glej .env.example).
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request
from contextlib import contextmanager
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
LOCK_FILE = HERE / "delimgb.lock"      # en zagon naenkrat
LOCAL_TZ = ZoneInfo("Europe/Ljubljana")
SHARE_SIZES = (5, 10, 20, 50)          # količine, ki jih ponuja Telekom


class SessionExpired(Exception):
    pass


@dataclass
class Amount:
    gb: float
    expires: str | None = None


@dataclass
class Settings:
    donor: str
    below: float
    cap: float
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


def load_settings(args) -> Settings:
    env = os.environ
    donor = getattr(args, "donor", None) or env.get("DONOR")
    if not donor:
        sys.exit("Manjka številka darovalca: DONOR v .env ali --from")
    try:
        donor = phone(donor)
    except argparse.ArgumentTypeError as exc:
        sys.exit(f"DONOR: {exc}")
    s = Settings(
        donor=donor,
        below=float(env.get("THRESHOLD_GB", "5")),
        cap=float(env.get("SHARE_MAX_GB_MONTH", "100")),
        fail_alert_after=int(env.get("FAIL_ALERT_AFTER", "3")),
        alert_repeat_hours=float(env.get("ALERT_REPEAT_HOURS", "6")),
        session_warn_days=float(env.get("SESSION_WARN_DAYS", "2")),
    )
    if getattr(args, "below", None) is not None:
        s.below = args.below
    if getattr(args, "cap", None) is not None:
        s.cap = args.cap
    return s


def phone(value: str) -> str:
    """'041 000 000' -> '041000000'; za argparse in .env."""
    number = re.sub(r"[\s/-]", "", value)
    if not re.fullmatch(r"0\d{8}", number):
        raise argparse.ArgumentTypeError(f"{value!r} ni slovenska mobilna številka (npr. 041000000)")
    return number


def share_size(value: str) -> int:
    if not value.isdigit() or int(value) not in SHARE_SIZES:
        raise argparse.ArgumentTypeError(f"količina mora biti ena od: {', '.join(map(str, SHARE_SIZES))}")
    return int(value)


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
    state = json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}
    state.setdefault("numbers", {})
    return state


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")


def number_state(state: dict, number: str) -> dict:
    """Stanje ene številke; podarjeni GB se štejejo po mesecih."""
    st = state["numbers"].setdefault(number, {})
    month = now().strftime("%Y-%m")
    if st.get("shared", {}).get("month") != month:
        st["shared"] = {"month": month, "gb": 0}
    return st


@contextmanager
def locked():
    """Počaka, da konča drug zagon (cron ali ročni). OS zaklep sprosti tudi ob sesutju."""
    with open(LOCK_FILE, "a+") as f:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            while True:
                try:
                    msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
                    break
                except OSError:
                    pass   # LK_LOCK obupa po 10 s, poskusi znova
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
        yield


def notify(text: str) -> None:
    """Pošlje obvestilo. Za nov kanal (npr. Discord) dodaj klic tukaj."""
    print(f"[obvestilo] {text}")
    send_telegram(text)


def send_telegram(text: str) -> None:
    token, chat_id = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        print("TELEGRAM_BOT_TOKEN ali TELEGRAM_CHAT_ID ni nastavljen, obvestilo ni poslano", file=sys.stderr)
        return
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

@contextmanager
def telekom():
    """Brskalnik brez okna s shranjeno prijavo; ob uspehu shrani osvežene piškotke."""
    if not SESSION_FILE.exists():
        raise SessionExpired()
    with sync_playwright() as p:
        browser = p.chromium.launch()
        try:
            # visoko okno: v brskalniku brez okna lepljiva glava prekrije gumbe
            context = browser.new_context(storage_state=SESSION_FILE, viewport={"width": 1280, "height": 2000})
            yield context.new_page()
            context.storage_state(path=SESSION_FILE)
        finally:
            browser.close()


def fetch_panel(page, path: str) -> str:
    """Prava navigacija, da brskalnik sledi tihi SSO preusmeritvi in osveži sejo."""
    page.goto(BASE + path, wait_until="networkidle")
    if LOGIN_HOST in page.url:
        raise SessionExpired()
    return page.content()


def read_received(page, number: str) -> Amount:
    return parse_received(fetch_panel(page, f"/sl/MobileDashboard/MobileReadonly/PrepaidUsage/{number}"))


def read_pool(page, donor: str) -> tuple[float, float]:
    return parse_pool(fetch_panel(page, f"/sl/MobileDashboard/MobileReadonly/DataShare/{donor}"))


def js_click(locator) -> None:
    """Klik iz JS: v brskalniku brez okna lepljiva glava prekrije gumbe."""
    locator.evaluate("e => e.click()")


def share(page, donor: str, recipient: str, size: int) -> None:
    """Podari size GB z donor na recipient (3 koraki, kot v brskalniku)."""
    option = f"Delim {size} GB"

    fetch_panel(page, f"/sl/Applications/DataSharing/Index/{donor}")
    form = page.locator("form[action*='DataSharing/Confirm']")
    item = form.locator("ul.dd-options li", has_text=recipient)
    if not item.count():
        raise ValueError(f"številke {recipient} ni na seznamu prejemnikov za {donor}")
    item.first.dispatch_event("click")
    service_id = form.locator(f"input[name$='.OptionName'][value='{option}']").evaluate(
        "e => e.parentElement.querySelector(\"input[name$='.ServiceId']\").value")
    for box in (form.locator(f"#check-{service_id}"), form.locator("input[type=checkbox][name=agree]")):
        if not box.is_checked():
            js_click(box)
    if not form.locator("input[name=ReceiverMsisdn]").input_value() == recipient:
        raise ValueError("prejemnik ni izbran")
    js_click(form.locator("button[type=submit]"))
    page.wait_for_load_state("networkidle")

    # potrditev: preveri, da je na strani res to, kar želimo
    form = page.locator("form[action*='DataSharing/Finalize']")
    text = page.locator("body").inner_text()
    spaced = f"{recipient[:3]} {recipient[3:6]} {recipient[6:]}"
    if not form.count() or option not in text or spaced not in text or "0 €" not in text:
        raise ValueError("stran za potrditev podarjanja ni taka, kot je pričakovano")
    for box in form.locator("input[type=checkbox]").all():
        if not box.is_checked():
            js_click(box)
    js_click(form.locator("button[type=submit]"))
    page.wait_for_load_state("networkidle")

    if "ZAKLJUČENO" not in page.locator("body").inner_text():
        raise ValueError("Telekom ni potrdil podarjanja")


def record_share(st: dict, size: int, before: float) -> None:
    """Prišteje k mesečnemu števcu; naslednji check preveri, da so GB res prispeli."""
    st["shared"]["gb"] += size
    st["pending_share"] = {"before": before, "at": stamp()}


# ---------- prijava ----------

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


def cmd_login(args) -> int:
    # brez zaslona (SSH) -> prijava v terminalu; --window/--cli izsilita način
    has_screen = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")) or os.name == "nt"
    in_terminal = args.cli or (not has_screen and not args.window)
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
    return 0


# ---------- status in share ----------

def cmd_status(args) -> int:
    s = load_settings(args)
    try:
        with telekom() as page:
            left, total = read_pool(page, s.donor)
            print(f"{s.donor}: {gb(left)} od {gb(total)}")
            for number in args.numbers:
                r = read_received(page, number)
                print(f"{number}: {gb(r.gb)}" + (f", poteče {r.expires}" if r.expires else ""))
    except SessionExpired:
        sys.exit("Prijava je potekla: python delimgb.py login")
    return 0


def cmd_share(args) -> int:
    s = load_settings(args)
    number, size = args.number, args.gb
    state = load_state()
    st = number_state(state, number)
    if not args.force and st["shared"]["gb"] + size > s.cap:
        sys.exit(f"Ta mesec je {number} dobila že {gb(st['shared']['gb'])}, meja je {gb(s.cap)}. "
                 "Za izjemo dodaj --force.")
    try:
        with telekom() as page:
            left, _ = read_pool(page, s.donor)
            if left < size:
                sys.exit(f"Na {s.donor} je le še {gb(left)}, premalo za {gb(size)}.")
            before = read_received(page, number)
            share(page, s.donor, number, size)
    except SessionExpired:
        sys.exit("Prijava je potekla: python delimgb.py login")
    except ValueError as exc:
        sys.exit(f"Napaka: {exc}")
    record_share(st, size, before.gb)
    save_state(state)
    print(f"Podarjenih {gb(size)} številki {number} (prej {gb(before.gb)}). "
          f"Ta mesec skupaj {gb(st['shared']['gb'])} od {gb(s.cap)}.")
    return 0


# ---------- check (cron) ----------

def warn_session(state: dict, s: Settings) -> None:
    """Enkrat opozori, preden prijava poteče. Nova prijava (drug datum) opozorilo ponastavi."""
    expires = session_expiry()
    if not expires:
        return
    if state.get("session_expires") != stamp(expires):
        state.update(session_expires=stamp(expires), session_warned=False)
    left = expires - now()
    if timedelta(0) < left < timedelta(days=s.session_warn_days) and not state.get("session_warned"):
        notify(f"Prijava v Moj Telekom poteče {nice(stamp(expires))}.\n"
               "Prijavi se znova: python delimgb.py login")
        state["session_warned"] = True


def record_failure(state: dict, s: Settings, expired: bool, error: str) -> None:
    """Šteje napake zapored; obvesti po FAIL_ALERT_AFTER, nato vsakih ALERT_REPEAT_HOURS."""
    state["fail_count"] = state.get("fail_count", 0) + 1
    state["last_error"] = error
    last = state.get("last_alert_at")
    due = not last or now() - datetime.fromisoformat(last) >= timedelta(hours=s.alert_repeat_hours)
    if state["fail_count"] >= s.fail_alert_after and due:
        if expired:
            notify("Prijava v Moj Telekom je potekla, preverjanje DELIM GB stoji.\n"
                   "Prijavi se znova: python delimgb.py login\n"
                   f"Zadnje uspešno preverjanje: {nice(state.get('last_ok'))}")
        else:
            notify(f"Preverjanje DELIM GB ne deluje ({state['fail_count']}-krat zapored).\n"
                   f"Zadnja napaka: {error}\n"
                   f"Zadnje uspešno preverjanje: {nice(state.get('last_ok'))}")
        state["last_alert_at"] = stamp()


def handle_low(page, st: dict, s: Settings, number: str, received: Amount, pool_left: float, topup: int | None) -> float:
    """Pod pragom: brez --topup le obvesti (enkrat na padec), sicer podari. Vrne podarjene GB."""
    if not topup:
        if not st.get("low_alerted"):
            notify(f"{number} ima le še {gb(received.gb)} (prag {gb(s.below)}).")
            st["low_alerted"] = True
        return 0
    month = st["shared"]["month"]
    if st["shared"]["gb"] + topup > s.cap:
        if st.get("cap_alerted") != month:
            notify(f"{number} ima le še {gb(received.gb)}, a mesečna meja "
                   f"{gb(s.cap)} je dosežena, zato ne podarim več.")
            st["cap_alerted"] = month
        return 0
    if pool_left < topup:
        raise ValueError(f"na {s.donor} je le še {gb(pool_left)}, premalo za {gb(topup)}")

    share(page, s.donor, number, topup)
    record_share(st, topup, received.gb)
    notify(f"Podarjenih {gb(topup)} številki {number} (prej {gb(received.gb)}). "
           f"Ta mesec skupaj {gb(st['shared']['gb'])} od {gb(s.cap)}.")
    return topup


def cmd_check(args) -> int:
    s = load_settings(args)
    if in_month_rollover(now()):
        print("Preskočeno: mesečna ponastavitev (1., 00.00–00.20)")
        return 0

    state = load_state()
    warn_session(state, s)
    try:
        with telekom() as page:
            pool_left, pool_total = read_pool(page, s.donor)
            lines = []
            for number in args.numbers:
                st = number_state(state, number)
                received = read_received(page, number)
                pending = st.get("pending_share")
                if pending:
                    # podarjeni GB morajo biti vidni, sicer je to napaka
                    if received.gb <= pending["before"]:
                        raise ValueError(f"podarjeni GB (od {nice(pending['at'])}) še niso vidni na {number}")
                    st["pending_share"] = None
                elif received.gb < s.below:
                    pool_left -= handle_low(page, st, s, number, received, pool_left, args.topup)
                else:
                    st["low_alerted"] = False
                expires = f", poteče {received.expires}" if received.expires else ""
                st["last"] = f"{gb(received.gb)}{expires}"
                lines.append(f"{number}: {st['last']}")
    except SessionExpired:
        print("Prijava je potekla", file=sys.stderr)
        record_failure(state, s, expired=True, error="prijava je potekla")
        save_state(state)
        return 1
    except Exception as exc:
        print(f"Napaka: {exc}", file=sys.stderr)
        record_failure(state, s, expired=False, error=str(exc).splitlines()[0][:300])
        save_state(state)
        return 1

    summary = " | ".join(lines + [f"{s.donor}: {gb(pool_left)} od {gb(pool_total)}"])
    print(summary)
    state.update(fail_count=0, last_error=None, last_alert_at=None, last_ok=stamp(), last=summary)
    save_state(state)
    return 0


# ---------- ukazna vrstica ----------

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="delimgb", description="DELIM GB na Moj Telekom.")
    sub = p.add_subparsers(dest="command", required=True)

    donor = argparse.ArgumentParser(add_help=False)
    donor.add_argument("--from", dest="donor", type=phone, help="številka darovalca (privzeto DONOR iz .env)")

    login = sub.add_parser("login", help="ročna prijava z 2FA, shrani session.json")
    mode = login.add_mutually_exclusive_group()
    mode.add_argument("--window", action="store_true", help="prijava v oknu brskalnika")
    mode.add_argument("--cli", action="store_true", help="prijava v terminalu")
    login.set_defaults(func=cmd_login)

    status = sub.add_parser("status", parents=[donor], help="izpiše stanje, nič ne podari")
    status.add_argument("numbers", nargs="+", type=phone, metavar="številka")
    status.set_defaults(func=cmd_status)

    check = sub.add_parser("check", parents=[donor], help="preverjanje za cron, obvestila in --topup")
    check.add_argument("numbers", nargs="+", type=phone, metavar="številka")
    check.add_argument("--topup", type=share_size, metavar="GB",
                       help="pod pragom podari toliko GB (5, 10, 20, 50); brez tega le obvesti")
    check.add_argument("--below", type=float, metavar="GB", help="prag (privzeto THRESHOLD_GB)")
    check.add_argument("--cap", type=float, metavar="GB", help="največ GB na številko na mesec (privzeto SHARE_MAX_GB_MONTH)")
    check.set_defaults(func=cmd_check)

    share_p = sub.add_parser("share", parents=[donor], help="podari takoj")
    share_p.add_argument("number", type=phone, metavar="številka")
    share_p.add_argument("gb", type=share_size, metavar="GB", help="5, 10, 20 ali 50")
    share_p.add_argument("--cap", type=float, metavar="GB", help="mesečna meja (privzeto SHARE_MAX_GB_MONTH)")
    share_p.add_argument("--force", action="store_true", help="podari tudi čez mesečno mejo")
    share_p.set_defaults(func=cmd_share)
    return p


def main() -> int:
    load_dotenv(HERE / ".env")
    args = parser().parse_args()
    with locked():
        return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
