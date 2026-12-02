"""
AI Watchdog pentru IdeeaTa.ai.

Ce face:
  * verifică site-ul la fiecare CHECK_INTERVAL secunde;
  * la un eșec reverifică după RECHECK_INTERVAL secunde (nu alertează imediat);
  * abia după FAIL_THRESHOLD eșecuri consecutive trimite UN SINGUR mesaj Telegram „site picat”;
  * la revenire trimite UN SINGUR mesaj „și-a revenit” (doar dacă s-a trimis alerta);
  * Bucla Agentică (AI) pornește cel mult o dată pe incident și cel mult o dată la
    AGENTIC_COOLDOWN secunde, într-un fir separat, ca monitorizarea să continue;
  * comenzile propuse de AI sunt rulate fără shell, doar dacă sunt în lista permisă.

Toate setările se pot schimba din variabile de mediu (vezi CONFIG mai jos).
"""

import json
import logging
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

import requests

from notifier import send_telegram_alert, wait_for_user_reply
from ai_analyzer import analyze_error_with_ai

# Sub PM2 ieșirea standard e un pipe: fără asta, print/log apar cu ore întârziere.
try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
    stream=sys.stdout,
)
log = logging.getLogger("watchdog")


# --------------------------------------------------------------------------- #
# CONFIG
# --------------------------------------------------------------------------- #
def _env_int(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _env_bool(name, default):
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "da", "on")


BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DOMAINS_TO_MONITOR = [
    d.strip() for d in os.environ.get("WATCHDOG_DOMAINS", "https://ideeata.ai").split(",") if d.strip()
]

CHECK_INTERVAL = _env_int("WATCHDOG_CHECK_INTERVAL", 60)        # verificare normală
RECHECK_INTERVAL = _env_int("WATCHDOG_RECHECK_INTERVAL", 15)    # reverificare după un eșec
FAIL_THRESHOLD = _env_int("WATCHDOG_FAIL_THRESHOLD", 3)         # eșecuri la rând până la alertă
ALERT_COOLDOWN = _env_int("WATCHDOG_ALERT_COOLDOWN", 600)       # min. 10 min între două alerte „picat”
AGENTIC_ENABLED = _env_bool("WATCHDOG_AGENTIC_LOOP", True)      # 0 = doar alertă, fără AI
AGENTIC_COOLDOWN = _env_int("WATCHDOG_AGENTIC_COOLDOWN", 3600)  # min. 60 min între două bucle
MAX_LOOPS = _env_int("WATCHDOG_MAX_LOOPS", 5)
HEARTBEAT_INTERVAL = _env_int("WATCHDOG_HEARTBEAT", 3600)       # o linie „încă online” pe oră
HTTP_TIMEOUT = (5, 15)                                          # (conectare, citire)

STATUS_FILE = os.environ.get("WATCHDOG_STATUS_FILE", os.path.join(BASE_DIR, "status.json"))
MAX_ALERTS_KEPT = 20

# Dacă fișierul există (îl creează update.sh), nu se trimit alerte cât durează deploy-ul.
MAINTENANCE_FILE = os.environ.get("WATCHDOG_MAINTENANCE_FILE", "/tmp/ideeata_maintenance")
MAINTENANCE_MAX_AGE = 30 * 60  # un fișier uitat mai vechi de 30 min e ignorat

PM2_APP = os.environ.get("PM2_APP_NAME", "ideeata")
APP_DIR = os.environ.get("IDEEATA_APP_DIR", "/root/IdeeaTa.ai")
ALLOWED_CWDS = [APP_DIR, BASE_DIR, "/opt/ideeata_monitor"]
ALLOWED_CURL_HOSTS = ("ideeata.ai", "www.ideeata.ai", "localhost", "127.0.0.1")

COMMAND_TIMEOUT = 30
MAX_OUTPUT_CHARS = 3000


# --------------------------------------------------------------------------- #
# Comenzi permise
# --------------------------------------------------------------------------- #
# Doar citire: rulează automat.
SAFE_COMMANDS = {
    ("pm2", "status"),
    ("pm2", "list"),
    ("pm2", "ls"),
    ("pm2", "describe", PM2_APP),
    ("systemctl", "status", "nginx"),
    ("systemctl", "is-active", "nginx"),
    ("nginx", "-t"),
    ("ufw", "status"),
    ("ufw", "status", "verbose"),
    ("df", "-h"),
    ("free", "-m"),
    ("free", "-h"),
    ("uptime",),
}

# Schimbă ceva pe server: cer mereu DA pe Telegram.
APPROVAL_COMMANDS = {
    ("pm2", "restart", PM2_APP),
    ("pm2", "reload", PM2_APP),
    ("systemctl", "restart", "nginx"),
    ("systemctl", "reload", "nginx"),
}

FORBIDDEN_CHARS = set(";&|`$><\\\n\r(){}")
SECRET_LINE = re.compile(r"(KEY|SECRET|TOKEN|PASSWORD|PASSWD|PRIVATE)", re.IGNORECASE)


def clean_ai_command(raw):
    """Scoate formatarea Markdown pe care AI-urile o pun în jurul comenzii."""
    cmd = raw.strip()
    cmd = cmd.replace("`", "").replace("**", "").replace("*", "")
    cmd = cmd.strip().strip('"').strip("'").strip()
    if cmd.startswith("$ "):
        cmd = cmd[2:]
    if cmd.lower().startswith("sudo "):
        cmd = cmd[5:]
    return cmd.strip()


def _check_pm2_logs(argv):
    # pm2 logs ideeata --lines N --nostream  (fără --nostream nu se termină niciodată)
    if len(argv) < 3 or argv[2] != PM2_APP:
        return None
    rest = argv[3:]
    lines = "50"
    i = 0
    while i < len(rest):
        if rest[i] == "--lines" and i + 1 < len(rest) and rest[i + 1].isdigit():
            lines = str(min(int(rest[i + 1]), 200))
            i += 2
        elif rest[i] in ("--nostream", "--err", "--out"):
            i += 1
        else:
            return None
    extra = [a for a in rest if a in ("--err", "--out")]
    return ["pm2", "logs", PM2_APP, "--lines", lines, "--nostream"] + extra


def _check_journalctl(argv):
    # journalctl -u nginx -n N --no-pager
    if argv[:3] != ["journalctl", "-u", "nginx"]:
        return None
    rest = argv[3:]
    lines = "50"
    i = 0
    while i < len(rest):
        if rest[i] == "-n" and i + 1 < len(rest) and rest[i + 1].isdigit():
            lines = str(min(int(rest[i + 1]), 200))
            i += 2
        elif rest[i] == "--no-pager":
            i += 1
        else:
            return None
    return ["journalctl", "-u", "nginx", "-n", lines, "--no-pager"]


def _check_curl(argv):
    # curl doar spre site-ul nostru, doar citire (fără -d, -X, -T, -F, -K, -o fișier)
    allowed_flags = {"-I", "-s", "-S", "-sS", "-sI", "-Is", "-L", "-k", "--head", "--silent", "--show-error"}
    out = ["curl"]
    url = None
    i = 1
    while i < len(argv):
        a = argv[i]
        if a in allowed_flags:
            out.append(a)
        elif a in ("-m", "--max-time") and i + 1 < len(argv) and argv[i + 1].isdigit():
            i += 1
        elif a.startswith(("http://", "https://")) and url is None:
            url = a
        else:
            return None
        i += 1
    if not url:
        return None
    host = re.sub(r"^https?://", "", url).split("/")[0].split(":")[0].lower()
    if host not in ALLOWED_CURL_HOSTS:
        return None
    return out + ["--max-time", "15", url]


def classify_command(command):
    """
    Returnează (argv, nivel) unde nivel e "auto", "approval" sau (None, motiv) dacă e respinsă.
    """
    if not command:
        return None, "comandă goală"
    if any(c in FORBIDDEN_CHARS for c in command):
        return None, "conține caractere de shell interzise (; & | ` $ > < etc.)"
    try:
        argv = shlex.split(command)
    except ValueError as e:
        return None, f"nu pot citi comanda: {e}"
    if not argv:
        return None, "comandă goală"

    t = tuple(argv)
    if t in SAFE_COMMANDS:
        return argv, "auto"
    if t in APPROVAL_COMMANDS:
        return argv, "approval"

    if argv[:2] == ["pm2", "logs"]:
        fixed = _check_pm2_logs(argv)
        if fixed:
            return fixed, "auto"
    if argv[0] == "journalctl":
        fixed = _check_journalctl(argv)
        if fixed:
            return fixed, "auto"
    if argv[0] == "curl":
        fixed = _check_curl(argv)
        if fixed:
            return fixed, "auto"

    return None, "nu e în lista de comenzi permise"


def safe_cwd(cwd):
    if not cwd:
        return None
    cwd = clean_ai_command(cwd)
    real = os.path.realpath(cwd)
    for allowed in ALLOWED_CWDS:
        allowed_real = os.path.realpath(allowed)
        if (real == allowed_real or real.startswith(allowed_real + os.sep)) and os.path.isdir(real):
            return real
    return None


def redact(text):
    lines = []
    for line in text.splitlines():
        lines.append("[ascuns: posibil secret]" if SECRET_LINE.search(line) else line)
    text = "\n".join(lines)
    if len(text) > MAX_OUTPUT_CHARS:
        text = text[:MAX_OUTPUT_CHARS] + "\n...[trunchiat]"
    return text


def execute_command(argv, cwd=None):
    try:
        result = subprocess.run(
            argv, shell=False, cwd=cwd, capture_output=True, text=True, timeout=COMMAND_TIMEOUT
        )
        output = redact(result.stdout.strip())
        err = redact(result.stderr.strip())
        if result.returncode == 0:
            return f"✅ Succes!\nOutput:\n{output}" if output else "✅ Succes! (Fără output text)"
        return f"❌ Eroare (Cod {result.returncode}).\nEroare:\n{err}\nOutput:\n{output}"
    except subprocess.TimeoutExpired:
        return f"❌ Comanda nu s-a terminat în {COMMAND_TIMEOUT}s și a fost oprită."
    except FileNotFoundError:
        return f"❌ Programul '{argv[0]}' nu există pe server."
    except Exception as e:
        return f"❌ Eroare critică sistem: {e}"


# --------------------------------------------------------------------------- #
# Telegram (protejat: o eroare la Telegram nu oprește Watchdog-ul)
# --------------------------------------------------------------------------- #
def notify(text):
    # Fără ** și backticks: dacă notifier-ul folosește parse_mode=Markdown,
    # caracterele nepereche fac Telegram să respingă mesajul.
    text = text.replace("**", "").replace("`", "'")
    if len(text) > 3500:
        text = text[:3500] + "\n...[trunchiat]"
    try:
        send_telegram_alert(text)
        return True
    except Exception as e:
        log.error("Nu am putut trimite pe Telegram: %s", e)
        return False


# --------------------------------------------------------------------------- #
# status.json (cale absolută, scriere atomică, istoric de alerte)
# --------------------------------------------------------------------------- #
_status_lock = threading.Lock()
_status = {"domains": {}, "alerts": []}


def _now_utc():
    return datetime.now(timezone.utc)


def update_status(url, status, alert=None):
    now = _now_utc()
    with _status_lock:
        _status["domains"][url] = {
            "url": url,
            "status": status,
            "last_check": now.strftime("%d.%m.%Y %H:%M:%S UTC"),
            "last_check_iso": now.isoformat(timespec="seconds"),
        }
        if alert:
            _status["alerts"].insert(0, alert)
            del _status["alerts"][MAX_ALERTS_KEPT:]
        data = {"domains": list(_status["domains"].values()), "alerts": _status["alerts"]}
    tmp = STATUS_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, STATUS_FILE)
    except Exception as e:
        log.error("Eroare scriere %s: %s", STATUS_FILE, e)


def _load_previous_alerts():
    try:
        with open(STATUS_FILE, encoding="utf-8") as f:
            _status["alerts"] = list(json.load(f).get("alerts", []))[:MAX_ALERTS_KEPT]
    except Exception:
        pass


# --------------------------------------------------------------------------- #
# Bucla Agentică (într-un fir separat)
# --------------------------------------------------------------------------- #
_agentic_lock = threading.Lock()


def start_agentic_loop(url, error_context, recovered_event):
    if not _agentic_lock.acquire(blocking=False):
        log.info("Bucla Agentică rulează deja; nu pornesc alta.")
        return
    try:
        _run_agentic_loop(url, error_context, recovered_event)
    except Exception as e:
        log.exception("Bucla Agentică a căzut: %s", e)
        notify(f"⚠️ Bucla Agentică s-a oprit din cauza unei erori: {e}")
    finally:
        _agentic_lock.release()


def _run_agentic_loop(url, error_context, recovered_event):
    # Ca să nu umplem Telegramul: pașii de citire rulează în tăcere (doar în log).
    # Pe Telegram ajung doar cererile de aprobare DA/NU și mesajul final.
    conversation_history = None
    log.info("START Bucla Agentică pentru %s: %s", url, error_context)

    for step in range(1, MAX_LOOPS + 1):
        if recovered_event.is_set():
            log.info("Site-ul și-a revenit între timp. Opresc Bucla Agentică.")
            return

        if conversation_history is None:
            ai_advice, conversation_history = analyze_error_with_ai(url, "OFFLINE/ERROR", error_context)
        else:
            ai_advice, conversation_history = analyze_error_with_ai(url, "", "", conversation_history)

        ai_advice = ai_advice or ""
        if conversation_history is None:
            notify("⚠️ AI-ul nu a răspuns (eroare API). Opresc Bucla Agentică.")
            return

        log.info("AI pasul %d: %s", step, ai_advice.replace("\n", " | ")[:1000])

        clean_advice = ai_advice.replace("**", "").replace("`", "")
        if "STATUS: REZOLVAT" in clean_advice.upper():
            notify(f"🤖 Bucla Agentică: AI-ul raportează că problema e rezolvată.\n\n{ai_advice[:1500]}")
            return

        match = re.search(
            r"COMMAND:\s*(.*?)(?:\s*\(din folderul:\s*(.*?)\))?\s*$",
            clean_advice,
            re.MULTILINE | re.IGNORECASE,
        )
        if not match or not match.group(1).strip():
            notify(f"🤖 Bucla Agentică s-a oprit fără o comandă de rulat. Ultimul diagnostic:\n\n{ai_advice[:1500]}")
            return

        command = clean_ai_command(match.group(1))
        cwd = safe_cwd(match.group(2)) if match.group(2) else None
        argv, level = classify_command(command)

        if argv is None:
            reason = level
            log.warning("Comandă AI respinsă (%s): %r", reason, command)
            result = f"Comanda '{command}' a fost RESPINSĂ automat: {reason}."
            conversation_history.append({
                "role": "user",
                "content": (
                    f"{result} Poți folosi doar: pm2 status, pm2 logs {PM2_APP} --lines 50 --nostream, "
                    f"pm2 describe {PM2_APP}, systemctl status nginx, nginx -t, journalctl -u nginx -n 50 --no-pager, "
                    f"curl -I https://ideeata.ai, ufw status, df -h, free -m, uptime, "
                    f"iar cu aprobare: pm2 restart {PM2_APP}, systemctl restart nginx. "
                    f"O singură comandă, fără ; && | sau backticks."
                ),
            })
            continue

        pretty = shlex.join(argv)
        if level == "auto":
            log.info("Rulez automat (doar citire): %s", pretty)
            approved = True
        else:
            notify(f"🤖 Diagnostic AI:\n{ai_advice[:1500]}\n\n⚠️ Vrea să ruleze:\n{pretty}\nRăspunde DA sau NU (5 minute).")
            try:
                approved = bool(wait_for_user_reply(timeout_seconds=300))
            except Exception as e:
                log.error("Eroare la așteptarea răspunsului: %s", e)
                approved = False

        if not approved:
            notify("🚫 Comanda nu a fost aprobată. Opresc Bucla Agentică.")
            return

        result = execute_command(argv, cwd)
        if level == "approval":
            notify(f"📊 Rezultat {pretty}:\n{result}")
        conversation_history.append({
            "role": "user",
            "content": (
                f"Am executat comanda '{pretty}'. Rezultatul de pe serverul Linux:\n{result}\n"
                "Analizează rezultatul. Ce facem mai departe?"
            ),
        })

    notify(f"🛑 Bucla Agentică a atins limita ({MAX_LOOPS} pași). Mă opresc.")


# --------------------------------------------------------------------------- #
# Monitorizare
# --------------------------------------------------------------------------- #
class DomainState:
    def __init__(self):
        self.failures = 0
        self.down_since = None          # momentul primului eșec din incident
        self.alert_sent = False         # s-a trimis „site picat” pentru incidentul curent
        self.loop_started = False       # s-a pornit bucla în incidentul curent
        self.alert_recorded = False     # incidentul e deja în istoricul din status.json
        self.last_alert_time = 0.0
        self.last_loop_time = 0.0
        self.last_heartbeat = 0.0
        self.recovered = threading.Event()


def in_maintenance():
    try:
        return (time.time() - os.path.getmtime(MAINTENANCE_FILE)) < MAINTENANCE_MAX_AGE
    except OSError:
        return False


def probe(url):
    """Returnează (ok, descriere_eroare)."""
    try:
        r = requests.get(url, timeout=HTTP_TIMEOUT, headers={"User-Agent": "IdeeaTa-Watchdog/2"})
        if r.status_code < 400:
            return True, None
        return False, f"Cod Status HTTP: {r.status_code}"
    except requests.exceptions.RequestException as e:
        return False, f"Eroare de conexiune: {type(e).__name__}: {e}"


def _fmt_duration(seconds):
    minutes = int(seconds // 60)
    if minutes < 1:
        return f"{int(seconds)} secunde"
    if minutes < 60:
        return f"{minutes} minute"
    return f"{minutes // 60} h {minutes % 60} min"


def check_website(url, st):
    """Face o verificare și întoarce câte secunde să aștepte până la următoarea."""
    ok, error = probe(url)
    now = time.time()

    if ok:
        if st.failures:
            duration = now - (st.down_since or now)
            log.info("✅ %s a revenit după %s (%d eșecuri).", url, _fmt_duration(duration), st.failures)
            if st.alert_sent:
                notify(f"✅ {url} și-a revenit după {_fmt_duration(duration)}.")
            st.recovered.set()
        elif now - st.last_heartbeat >= HEARTBEAT_INTERVAL:
            log.info("✅ %s încă ONLINE.", url)
            st.last_heartbeat = now
        st.failures = 0
        st.down_since = None
        st.alert_sent = False
        st.loop_started = False
        st.alert_recorded = False
        update_status(url, "ONLINE")
        return CHECK_INTERVAL

    # Eșec
    st.failures += 1
    if st.failures == 1:
        st.down_since = now
        st.recovered = threading.Event()
    log.warning("❌ %s eșec %d/%d: %s", url, st.failures, FAIL_THRESHOLD, error)

    if st.failures < FAIL_THRESHOLD:
        update_status(url, "VERIFICARE")
        return RECHECK_INTERVAL

    status = "OFFLINE" if error.startswith("Eroare de conexiune") else "ERROR"
    new_alert = None

    if in_maintenance():
        log.info("Mentenanță activă (%s): nu trimit alertă.", MAINTENANCE_FILE)
        update_status(url, "MENTENANȚĂ")
        return RECHECK_INTERVAL

    if not st.alert_recorded:
        st.alert_recorded = True
        new_alert = {
            "time": _now_utc().strftime("%d.%m.%Y %H:%M:%S UTC"),
            "url": url,
            "error": error,
            "ai_advice": "Verifică pm2 status / pm2 logs și nginx.",
        }
    update_status(url, status, alert=new_alert)

    if not st.alert_sent and now - st.last_alert_time >= ALERT_COOLDOWN:
        will_loop = AGENTIC_ENABLED and not st.loop_started and now - st.last_loop_time >= AGENTIC_COOLDOWN
        sent = notify(
            f"🔴 {url} nu răspunde ({FAIL_THRESHOLD} verificări la rând).\n{error}\n"
            + ("Pornesc Bucla Agentică (îți scriu doar dacă e nevoie de DA/NU sau la final).\n" if will_loop else "")
            + "Primești un singur mesaj când își revine."
        )
        st.alert_sent = sent
        if sent:
            st.last_alert_time = now

    if (
        AGENTIC_ENABLED
        and not st.loop_started
        and now - st.last_loop_time >= AGENTIC_COOLDOWN
    ):
        st.loop_started = True
        st.last_loop_time = now
        threading.Thread(
            target=start_agentic_loop,
            args=(url, error, st.recovered),
            name="bucla-agentica",
            daemon=True,
        ).start()

    return CHECK_INTERVAL


def start_monitoring():
    log.info(
        "🚀 AI Watchdog pornit. Domenii: %s | alertă după %d eșecuri | reverificare %ds | "
        "Bucla Agentică: %s (cooldown %ds)",
        ", ".join(DOMAINS_TO_MONITOR), FAIL_THRESHOLD, RECHECK_INTERVAL,
        "activă" if AGENTIC_ENABLED else "oprită", AGENTIC_COOLDOWN,
    )
    _load_previous_alerts()
    states = {url: DomainState() for url in DOMAINS_TO_MONITOR}
    for url in DOMAINS_TO_MONITOR:
        update_status(url, "STARTING")

    while True:
        wait = CHECK_INTERVAL
        for url, st in states.items():
            try:
                wait = min(wait, check_website(url, st))
            except Exception as e:
                log.exception("Eroare neașteptată la verificarea %s: %s", url, e)
        time.sleep(wait)


if __name__ == "__main__":
    start_monitoring()
