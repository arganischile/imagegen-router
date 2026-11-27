# -*- coding: utf-8 -*-
"""Router de generacion de imagenes: Codex primero, APIMART como red de contencion.

Politica:
  1. Mientras haya cuota de Codex, se usa Codex — sale $0.
  2. En cuanto Codex contesta "You've hit your usage limit", se anota la fecha de reset,
     ESA imagen se rehace por APIMART y el resto de la tanda sigue por APIMART sin
     volver a golpear Codex (cada intento fallido cuesta ~20 s de nada).
  3. Pasada la fecha de reset, la primera llamada vuelve a probar Codex sola.

Ambos caminos usan el MISMO modelo (gpt-image-2), asi que la imagen no cambia de calidad
al cambiar de carril. APIMART cuesta $0,0085 por imagen.

Uso como CLI (reemplazo drop-in de los gen.py):
    python imagegen.py --targets _targets.json --all
    python imagegen.py --targets _targets.json --missing
    python imagegen.py --targets _targets.json psef_cs_ad1_g5_s1
    python imagegen.py --prompt-file hero.txt --out C:\\ruta\\hero.png --size 1024x1536
    python imagegen.py --status          # que carril esta activo y hasta cuando
    python imagegen.py --reset           # olvidar el bloqueo y volver a probar Codex

    JOBS=5 python imagegen.py ...        # paralelismo (default 5)
    IMAGEGEN_FORCE=apimart|codex         # forzar un carril

Uso como libreria (desde un gen.py existente):
    from imagegen import generate
    generate(prompt_text, dest_path)     # devuelve "codex" | "apimart" | None
"""
import io
import json
import glob
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(HERE, "state.json")
HOME = os.path.expanduser("~")
CODEX = shutil.which("codex.cmd") or shutil.which("codex")
# La llave se busca en: variable de entorno APIMART_API_KEY, luego ./.env junto al script,
# luego ~/.imagegen.env
APIMART_ENVS = [os.path.join(HERE, ".env"), os.path.join(HOME, ".imagegen.env")]
APIMART_ENV = APIMART_ENVS[0]
APIMART_BASE = "https://api.apimart.ai/v1"
APIMART_MODEL = os.environ.get("IMAGEGEN_APIMART_MODEL", "gpt-image-2")

# Firma de cuota agotada de Codex. Capturada en vivo el 2026-09-02:
#   ERROR: You've hit your usage limit. Upgrade to Pro (...) or try again at Sep 6th, 2026 10:24 PM.
QUOTA_PAT = re.compile(
    r"hit your usage limit|usage limit reached|rate.?limit exceeded|"
    r"quota (?:exceeded|exhausted)|purchase more credits",
    re.I,
)
RESET_PAT = re.compile(
    r"try again at\s+([A-Z][a-z]{2})\w*\s+(\d{1,2})\w*,?\s+(\d{4})\s+"
    r"(\d{1,2}):(\d{2})\s*([AP]M)",
    re.I,
)
MONTHS = {m: i for i, m in enumerate(
    "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split(), 1)}

_lock = threading.Lock()
_say_lock = threading.Lock()


def say(msg):
    with _say_lock:
        print(msg, flush=True)


# --------------------------------------------------------------------------- estado

def _load_state():
    try:
        with io.open(STATE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_state(st):
    # tmp + os.replace: un write a medias no debe dejar el archivo en 0 bytes
    fd, tmp = tempfile.mkstemp(dir=HERE, suffix=".tmp")
    try:
        with io.open(fd, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=2, ensure_ascii=False)
        os.replace(tmp, STATE_PATH)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def codex_blocked_until():
    """Epoch hasta el que Codex esta agotado, o 0 si esta disponible."""
    until = _load_state().get("codex_blocked_until", 0)
    return until if until > time.time() else 0


def _block_codex(reset_epoch, evidence):
    with _lock:
        st = _load_state()
        # el que ya esta anotado gana si es posterior (varios hilos chocan a la vez)
        if st.get("codex_blocked_until", 0) >= reset_epoch:
            return
        st["codex_blocked_until"] = reset_epoch
        st["detected_at"] = time.time()
        st["evidence"] = evidence[:400]
        _save_state(st)
    say("    [router] Codex sin cuota -> APIMART hasta %s"
        % time.strftime("%Y-%m-%d %H:%M", time.localtime(reset_epoch)))


def _parse_reset(text):
    m = RESET_PAT.search(text)
    if not m:
        return time.time() + 3 * 3600          # sin fecha legible: reintentar en 3 h
    mon, day, year, hh, mm, ap = m.groups()
    hh = int(hh) % 12 + (12 if ap.upper() == "PM" else 0)
    try:
        return time.mktime((int(year), MONTHS[mon.title()], int(day),
                            hh, int(mm), 0, 0, 0, -1))
    except (KeyError, ValueError, OverflowError):
        return time.time() + 3 * 3600


# ----------------------------------------------------------------------- tamano

def infer_size(prompt):
    """Deduce el size de APIMART leyendo la relacion de aspecto del propio prompt."""
    t = prompt[:1200]
    if re.search(r"\b(9\s*[:x]\s*16|4\s*[:x]\s*5|2\s*[:x]\s*3|3\s*[:x]\s*4|1080\s*[x×]\s*1350|"
                 r"1080\s*[x×]\s*1920|1024\s*[x×]\s*1536)\b", t, re.I):
        return "1024x1536"
    if re.search(r"\b(16\s*[:x]\s*9|3\s*[:x]\s*2|4\s*[:x]\s*3|1920\s*[x×]\s*1080|"
                 r"1536\s*[x×]\s*1024)\b", t, re.I):
        return "1536x1024"
    if re.search(r"\b(vertical|retrato|portrait|verticale)\b", t, re.I):
        return "1024x1536"
    if re.search(r"\b(horizontal|apaisad|landscape|orizzontale)\b", t, re.I):
        return "1536x1024"
    return "1024x1024"


# ----------------------------------------------------------------------- Codex

def _gen_codex(prompt, dest, tag):
    """Devuelve True si genero, False si fallo por otra cosa, 'QUOTA' si se acabo la cuota."""
    if not CODEX:
        return False
    work = os.path.join(tempfile.gettempdir(), "imagegen_codex")
    home = os.path.join(work, "home_" + re.sub(r"[^A-Za-z0-9_.-]", "_", tag))
    shutil.rmtree(home, ignore_errors=True)
    os.makedirs(home, exist_ok=True)
    for f in ("auth.json", "config.toml"):
        src = os.path.join(HOME, ".codex", f)
        if os.path.exists(src):
            shutil.copyfile(src, os.path.join(home, f))

    env = dict(os.environ)
    env["CODEX_HOME"] = home

    try:
        p = subprocess.run(
            [CODEX, "exec", "--sandbox", "read-only", "--skip-git-repo-check", "-"],
            input=prompt.encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            env=env, timeout=600,
        )
        out = p.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return False

    if QUOTA_PAT.search(out):
        _block_codex(_parse_reset(out), out.strip().splitlines()[-1] if out.strip() else "")
        return "QUOTA"

    pngs = glob.glob(os.path.join(home, "generated_images", "*", "*.png"))
    if not pngs:
        return False
    png = max(pngs, key=os.path.getmtime)
    os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
    shutil.copyfile(png, dest)
    shutil.rmtree(home, ignore_errors=True)
    return True


# --------------------------------------------------------------------- APIMART

def _apimart_key():
    k = os.environ.get("APIMART_API_KEY")
    if k:
        return k
    for path in APIMART_ENVS:
        try:
            with io.open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line.startswith("APIMART_API_KEY"):
                        return line.split("=", 1)[1].strip().strip('"').strip("'")
        except OSError:
            continue
    return None


def _gen_apimart(prompt, dest, size=None):
    import urllib.request
    import urllib.error

    key = _apimart_key()
    if not key:
        say("    [apimart] falta APIMART_API_KEY (%s)" % APIMART_ENV)
        return False

    # Los prompts escritos para Codex traen un cierre conversacional que gpt-image
    # no necesita y que a veces termina impreso dentro de la imagen.
    clean = re.sub(r"(?im)^\s*(generate this image|genera(?:me)? esta imagen)\.?\s*$", "",
                   prompt).strip()
    size = size or infer_size(clean)

    def call(path, payload=None):
        req = urllib.request.Request(
            APIMART_BASE + path,
            data=json.dumps(payload).encode("utf-8") if payload is not None else None,
            headers={"Authorization": "Bearer " + key,
                     "Content-Type": "application/json"},
            method="POST" if payload is not None else "GET",
        )
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read().decode("utf-8"))

    try:
        j = call("/images/generations",
                 {"model": APIMART_MODEL, "prompt": clean, "n": 1, "size": size})
    except (urllib.error.URLError, ValueError, OSError) as e:
        say("    [apimart] error al enviar: %s" % e)
        return False

    d = j.get("data")
    task = (d[0] if isinstance(d, list) and d else d) or {}
    tid = task.get("task_id")
    if not tid:
        say("    [apimart] sin task_id: %s" % json.dumps(j)[:300])
        return False

    for _ in range(90):
        time.sleep(4)
        try:
            t = call("/tasks/" + tid)
        except (urllib.error.URLError, ValueError, OSError):
            continue
        dd = t.get("data") or t
        st = (dd.get("status") or dd.get("state") or "").lower()
        if st in ("completed", "succeeded", "success", "done"):
            m = re.search(r"https?://[^\"\\ ]+?\.(?:png|jpg|jpeg|webp)", json.dumps(dd))
            if not m:
                say("    [apimart] terminada sin URL de imagen")
                return False
            os.makedirs(os.path.dirname(os.path.abspath(dest)), exist_ok=True)
            with urllib.request.urlopen(m.group(0), timeout=180) as r, \
                    io.open(dest, "wb") as f:
                shutil.copyfileobj(r, f)
            return True
        if st in ("failed", "error", "cancelled"):
            say("    [apimart] tarea fallida: %s" % json.dumps(dd)[:300])
            return False
    say("    [apimart] timeout esperando la tarea")
    return False


# ----------------------------------------------------------------------- router

def generate(prompt, dest, size=None, tag=None):
    """Genera una imagen en `dest`. Devuelve 'codex', 'apimart' o None."""
    tag = tag or os.path.splitext(os.path.basename(dest))[0]
    force = (os.environ.get("IMAGEGEN_FORCE") or "").lower()

    if force != "apimart" and not codex_blocked_until():
        r = _gen_codex(prompt, dest, tag)
        if r is True:
            return "codex"
        if r != "QUOTA" and force == "codex":
            return None
        # r == "QUOTA"  -> el estado ya quedo anotado, seguimos por APIMART
        # r is False    -> Codex fallo por otra razon; APIMART lo cubre igual
    if force == "codex":
        return None

    return "apimart" if _gen_apimart(prompt, dest, size) else None


# -------------------------------------------------------------------------- CLI

def _status():
    until = codex_blocked_until()
    st = _load_state()
    if until:
        say("carril activo : APIMART  ($0,0085/imagen)")
        say("Codex vuelve  : %s" % time.strftime("%Y-%m-%d %H:%M", time.localtime(until)))
        falta = until - time.time()
        say("faltan        : %dh %dm" % (falta // 3600, (falta % 3600) // 60))
        if st.get("evidence"):
            say("evidencia     : %s" % st["evidence"][:160])
    else:
        say("carril activo : CODEX (cuota disponible, costo $0)")
        say("fallback      : APIMART %s automatico al agotarse" % APIMART_MODEL)


def main(argv):
    if "--status" in argv:
        _status()
        return 0
    if "--reset" in argv:
        _save_state({})
        say("estado borrado: la proxima llamada vuelve a probar Codex")
        return 0

    size = None
    if "--size" in argv:
        size = argv[argv.index("--size") + 1]

    # modo suelto: un prompt, una salida
    if "--prompt-file" in argv or "--prompt" in argv:
        if "--prompt-file" in argv:
            with io.open(argv[argv.index("--prompt-file") + 1], encoding="utf-8") as f:
                prompt = f.read()
        else:
            prompt = argv[argv.index("--prompt") + 1]
        out = argv[argv.index("--out") + 1]
        via = generate(prompt, out, size)
        say(("OK  %s  via %s" % (out, via)) if via else ("FALLO  %s" % out))
        return 0 if via else 1

    # modo tanda: _targets.json + <name>.txt, igual que los gen.py
    if "--targets" not in argv:
        say(__doc__)
        return 2
    tpath = os.path.abspath(argv[argv.index("--targets") + 1])
    base = os.path.dirname(tpath)
    with io.open(tpath, encoding="utf-8") as f:
        targets = json.load(f)

    rest = [a for a in argv if not a.startswith("--")
            and a not in (tpath, argv[argv.index("--targets") + 1])
            and (size is None or a != size)]
    if "--all" in argv:
        names = sorted(targets)
    elif "--missing" in argv:
        names = [n for n in sorted(targets) if not os.path.exists(targets[n])]
    else:
        names = rest
    if not names:
        say("nada que generar")
        return 0

    jobs = int(os.environ.get("JOBS", "5"))
    _status()
    say("generando %d imagenes, %d en paralelo\n" % (len(names), jobs))
    counts = {"codex": 0, "apimart": 0, "fallo": 0}

    def one(name):
        ppath = os.path.join(base, name + ".txt")
        if not os.path.exists(ppath):
            say("FALTA PROMPT  %s" % name)
            counts["fallo"] += 1
            return
        with io.open(ppath, encoding="utf-8") as f:
            prompt = f.read()
        say(">>> %s" % name)
        via = generate(prompt, targets[name], size, tag=name)
        if via:
            counts[via] += 1
            say("OK  %-24s %6d KB  via %s"
                % (name, os.path.getsize(targets[name]) // 1024, via))
        else:
            counts["fallo"] += 1
            say("!!! SIN IMAGEN  %s" % name)

    with ThreadPoolExecutor(max_workers=jobs) as ex:
        list(ex.map(one, names))

    say("\n=== FIN === %d por Codex ($0) | %d por APIMART ($%.3f) | %d fallidas"
        % (counts["codex"], counts["apimart"], counts["apimart"] * 0.0085, counts["fallo"]))
    return 0 if counts["fallo"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
