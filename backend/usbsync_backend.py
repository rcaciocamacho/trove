#!/usr/bin/env python3
"""USB Sync backend — sincroniza carpetas del equipo con una SSD USB (rsync).

Servicio systemd user que:
  - Detecta la SSD USB montada en /run/media/$USER/<label>
  - Mantiene la config de pares (origen local -> subcarpeta en la SSD)
  - Ejecuta rsync unidireccional (backup equipo -> SSD)
  - Expone API HTTP en 127.0.0.1:8135 para el plasmoid
"""

import http.server
import getpass
import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from pathlib import Path

PORT = 8135
PENDING_TTL = 30   # caché del cálculo de cambios pendientes (segundos)
NAS_TTL = 300      # caché de la resolución del NAS por descubrimiento (segundos)
USER = os.environ.get("USER") or os.environ.get("LOGNAME") or getpass.getuser()
MEDIA_DIR = Path("/run/media") / USER
CONFIG_DIR = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "usbsync"
CONFIG_FILE = CONFIG_DIR / "config.json"
STATE_DIR = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local/state")) / "usbsync"
LOG_FILE = STATE_DIR / "usbsync.log"

DEFAULT_CONFIG = {
    "ssd_uuid": "",             # UUID de la partición de la SSD objetivo ("" = auto)
    "ssd_label": "",            # label de la SSD (legacy; se guarda junto al uuid)
    "autosync_on_connect": True,  # sincronizar automáticamente al conectar la SSD
    "autosync_periodic": True,    # revisión periódica activa (comprobar cambios + sincronizar si hay pendiente)
    "check_interval_min": 10,     # cada cuántos minutos comprobar cambios (dry-run; actualiza el badge)
    "sync_interval_hours": 3,     # cada cuántas horas sincronizar si hay cambios pendientes (0 = desactivado)
    "default_delete": False,    # espejo exacto (--delete) por defecto en pares nuevos
    "pairs": [],                # [{id, source, dest_rel, delete}]
    "remote_backup": {          # backup diario completo de la SSD -> NAS (snapshots rotativos)
        "enabled": False,
        "host": "",             # override manual (nombre/IP); vacío = resolver "truenas" por descubrimiento
        "user": "rccamacho",
        "ssh_key": "~/.ssh/id_ed25519",
        "base_dir": "/backups/StorageSSD",
        "backup_hour": 5,          # hora fija (0-23); si la SSD no está conectada, se hace en la 1ª conexión del día
        "retention_days": 7,       # snapshots diarios a conservar (se borra el que exceda)
        "last_date": "",           # YYYY-MM-DD del último backup remoto con éxito
        "last_ts": "",             # timestamp ISO del último backup remoto
        "last_ok": False,
        "last_msg": "",
        "last_files": 0,
        "last_attempt_date": "",   # fecha del último INTENTO (éxito o fallo) — evita reintentos 2s
    },
}

state = {
    "config": dict(DEFAULT_CONFIG),
    "prev_connected": False,
    "sync": {
        "running": False,
        "proc": None,
        "pair_id": None,
        "pair_label": "",
        "started": None,
        "pct": None,
        "pct_global": None,
        "pair_index": 0,
        "pairs_total": 0,
        "last_line": "",
    },
    "last_sync": None,  # {"ts": iso, "ok": bool, "msg": str, "files": int, "trigger": str}
    "last_remote_backup": None,  # {"ts": iso, "ok": bool, "files": int, "snapshot": str, "trigger": str}
    "pending": {        # cambios no sincronizados por par (caché de rsync --dry-run)
        "pairs": {},    # pair_id -> {"pending": bool|None, "n": int, "error": str|None}
        "computed_at": 0.0,
        "computing": False,
    },
    "remote_backup": {  # estado en memoria del backup al core-server
        "running": False,
        "started": None,
        "phase": "",
        "pct": None,
        "last_line": "",
        "last_attempt_ts": 0.0,
    },
    "nas": {            # NAS resuelto por descubrimiento (nombre "truenas")
        "host": "",
        "estado": "desconocido",   # desconocido | resuelto | no_localizado
        "msg": "",
        "origen": "",
        "ts": 0.0,
        "resolving": False,
    },
    "lock": threading.Lock(),
}

# ---------------------------------------------------------------- logging

def log(msg: str):
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}\n")
    except Exception:
        pass

# ---------------------------------------------------------------- config

def load_config():
    try:
        if CONFIG_FILE.exists():
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            for k, v in DEFAULT_CONFIG.items():
                if k not in data:
                    data[k] = v
            if not isinstance(data.get("pairs"), list):
                data["pairs"] = []
            state["config"] = data
    except Exception as e:
        log(f"config corrupta ({e}) — usando defaults")

def save_config():
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(state["config"], indent=2, ensure_ascii=False), encoding="utf-8")

# ---------------------------------------------------------------- SSD detection

def scan_removable() -> list:
    """Lista dispositivos extraíbles montados vía lsblk: [{label, uuid, mount, size, fs}]."""
    try:
        out = subprocess.run(
            ["lsblk", "-o", "NAME,LABEL,UUID,FSTYPE,SIZE,MOUNTPOINT,TRAN", "-J"],
            capture_output=True, text=True, timeout=5,
        ).stdout
        data = json.loads(out)
        devs = []
        def walk(items):
            for b in items:
                mp = b.get("mountpoint")
                if mp and str(mp).startswith(f"/run/media/{USER}/"):
                    devs.append({
                        "label": b.get("label") or b.get("name", ""),
                        "uuid": b.get("uuid") or "",
                        "mount": mp,
                        "size": b.get("size") or "",
                        "fs": b.get("fstype") or "",
                    })
                if b.get("children"):
                    walk(b["children"])
        walk(data.get("blockdevices", []))
        return devs
    except Exception as e:
        log(f"scan_removable error: {e}")
        return []

def detect_ssd() -> dict:
    """Devuelve el estado de la SSD objetivo (por UUID configurado, label legacy o única)."""
    result = {"connected": False, "label": None, "mount": None, "uuid": None, "ambiguous": False}
    devs = scan_removable()
    if not devs:
        return result
    cfg_uuid = (state["config"].get("ssd_uuid") or "").strip()
    cfg_label = (state["config"].get("ssd_label") or "").strip()

    def match(d):
        return {"connected": True, "label": d["label"], "mount": d["mount"],
                "uuid": d["uuid"], "ambiguous": False}

    if cfg_uuid:
        for d in devs:
            if d["uuid"] == cfg_uuid:
                return match(d)
        return result  # uuid configurado pero no montado
    if cfg_label:
        for d in devs:
            if d["label"] == cfg_label:
                return match(d)
        return result
    if len(devs) == 1:
        return match(devs[0])
    result.update(ambiguous=True)
    return result

# ---------------------------------------------------------------- pick folder (Dolphin)

PICK_FILE = STATE_DIR / "pick_request.json"

def ensure_servicemenu():
    """Instala el service menu de Dolphin + el script helper si faltan."""
    try:
        sm_dir = Path.home() / ".local/share/kio/servicemenus"
        sm_dir.mkdir(parents=True, exist_ok=True)
        sm_file = sm_dir / "usbsync-select.desktop"
        if not sm_file.exists():
            content = """[Desktop Entry]
Type=Service
ServiceTypes=KFileItem;inode/directory;
MimeType=inode/directory;
Actions=useAsSource;useAsDest;
X-KDE-Submenu=USB Sync

[Desktop Action useAsSource]
Name=Seleccionar como ORIGEN del equipo
Icon=go-previous
Exec=/home/{user}/.local/bin/usbsync_pick.sh %f source

[Desktop Action useAsDest]
Name=Seleccionar como DESTINO en la SSD
Icon=go-next
Exec=/home/{user}/.local/bin/usbsync_pick.sh %f dest
""".format(user=USER)
            sm_file.write_text(content, encoding="utf-8")
        helper = Path.home() / ".local/bin/usbsync_pick.sh"
        if not helper.exists():
            content = """#!/bin/bash
# usbsync_pick.sh — service menu de Dolphin para USB Sync
# $1 = URL de la carpeta (file:///...), $2 = campo ("source" | "dest")
set -e
URL="$1"
FIELD="$2"
PATH_RAW="${URL#file://}"
PATH_DECODED=$(python3 -c "import sys, urllib.parse; print(urllib.parse.unquote(sys.argv[1]))" "$PATH_RAW")
DIR="$HOME/.local/state/usbsync"
mkdir -p "$DIR"
printf '{{"ts": %s, "path": "%s", "field": "%s"}}' "$(date +%s)" "$PATH_DECODED" "$FIELD" > "$DIR/pick_request.json"
"""
            helper.write_text(content, encoding="utf-8")
            helper.chmod(0o755)
    except Exception as e:
        log(f"ensure_servicemenu error: {e}")

def pick_folder(start: str = "", field: str = "source") -> str | None:
    """Abre el diálogo nativo de KDE (KFileWidget — el mismo que usa Dolphin)
    con botón Aceptar, lanzado con el entorno gráfico completo de la sesión.

    Fallback: si kdialog no está, usa Dolphin + service menu (clic derecho →
    USB Sync → Seleccionar), que escribe pick_request.json.
    """
    try:
        if PICK_FILE.exists():
            PICK_FILE.unlink()
        start = start or str(Path.home())
        if not os.path.isdir(start):
            start = str(Path.home())
        env = session_env()

        # 1) Diálogo nativo KDE (KFileWidget = UI de Dolphin) con Aceptar
        try:
            p = subprocess.run(
                ["kdialog", "--getexistingdirectory", start],
                capture_output=True, text=True, env=env, timeout=300,
            )
            path = (p.stdout or "").strip()
            log(f"[PICK] kdialog rc={p.returncode} stdout='{path}' stderr='{(p.stderr or '').strip()[:120]}'")
            if path and os.path.isdir(path):
                log(f"[PICK] {field} -> {path} (diálogo nativo)")
                return path
            log("[PICK] diálogo cancelado")
            return None
        except FileNotFoundError:
            log("[PICK] kdialog ausente — usando Dolphin + service menu")
        except subprocess.TimeoutExpired:
            log("[PICK] kdialog timeout")

        # 2) Fallback: Dolphin + service menu
        subprocess.Popen(["dolphin", "--new-window", start],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         env=env, start_new_session=True)
        deadline = time.time() + 120
        while time.time() < deadline:
            if PICK_FILE.exists():
                try:
                    data = json.loads(PICK_FILE.read_text(encoding="utf-8"))
                except Exception:
                    time.sleep(0.5)
                    continue
                if data.get("path"):
                    picked = data["path"]
                    if os.path.isdir(picked):
                        log(f"[PICK] {data.get('field')} -> {picked}")
                        return picked
            time.sleep(0.5)
        log("[PICK] timeout sin selección (Dolphin cerrado sin elegir)")
        return None
    except Exception as e:
        log(f"pick_folder error: {e}")
        return None

def session_env() -> dict:
    """Entorno gráfico de la sesión, leído del proceso plasmashell."""
    env = {}
    try:
        out = subprocess.run(["pgrep", "-x", "plasmashell"], capture_output=True, text=True).stdout.split()
        for pid in out[:1]:
            raw = Path(f"/proc/{pid}/environ").read_bytes()
            for kv in raw.split(b"\0"):
                if b"=" in kv:
                    k, _, v = kv.partition(b"=")
                    if k in (b"DISPLAY", b"WAYLAND_DISPLAY", b"XAUTHORITY",
                             b"XDG_RUNTIME_DIR", b"DBUS_SESSION_BUS_ADDRESS", b"HOME",
                             b"KDE_FULL_SESSION", b"XDG_CURRENT_DESKTOP", b"DESKTOP_SESSION",
                             b"XDG_SESSION_TYPE", b"XDG_SESSION_DESKTOP", b"QT_QPA_PLATFORMTHEME"):
                        env[k.decode()] = v.decode()
    except Exception:
        pass
    env.setdefault("DISPLAY", ":0")
    env.setdefault("WAYLAND_DISPLAY", "wayland-0")
    env.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    env.setdefault("KDE_FULL_SESSION", "true")
    env.setdefault("XDG_CURRENT_DESKTOP", "KDE")
    return env

# ---------------------------------------------------------------- sync engine

def _rsync_cmd(pair: dict, dest: str) -> list:
    src = pair.get("source", "").rstrip("/")
    cmd = ["rsync", "-a", "--partial", "--info=progress2", "--stats"]
    if pair.get("delete"):
        cmd.append("--delete")
    cmd += [src + "/", dest.rstrip("/") + "/"]
    return cmd

def _update_progress(line: str):
    with state["lock"]:
        state["sync"]["last_line"] = line.strip()[:120]
        m = re.search(r"(\d+(?:\.\d+)?)\s*%", line)
        if m:
            state["sync"]["pct"] = m.group(1)
            _update_global_pct()
        else:
            state["sync"]["pct"] = None

def _update_global_pct():
    """% global ponderado: (pares completados + % del actual) / total pares."""
    s = state["sync"]
    total = s.get("pairs_total", 0)
    idx = s.get("pair_index", 0)
    if total <= 0:
        s["pct_global"] = None
        return
    pct_cur = 0.0
    try:
        pct_cur = float(s.get("pct") or 0)
    except (TypeError, ValueError):
        pct_cur = 0.0
    s["pct_global"] = round((idx + pct_cur / 100.0) / total * 100.0, 1)

def run_sync(pair: dict, trigger: str = "manual", pair_index: int = 0,
             pairs_total: int = 1) -> dict:
    """Ejecuta rsync de un par. Devuelve {ok, msg, files}."""
    ssd = detect_ssd()
    if not ssd["connected"]:
        return {"ok": False, "msg": "SSD no conectada", "files": 0}
    src = pair.get("source", "")
    dest_rel = (pair.get("dest_rel") or "").strip().strip("/")
    if not src or not os.path.isdir(src):
        return {"ok": False, "msg": f"Origen no existe: {src}", "files": 0}
    if not dest_rel:
        return {"ok": False, "msg": "Destino vacío", "files": 0}
    dest = os.path.join(ssd["mount"], dest_rel)
    try:
        os.makedirs(dest, exist_ok=True)
    except Exception as e:
        return {"ok": False, "msg": f"No se puede crear destino: {e}", "files": 0}

    cmd = _rsync_cmd(pair, dest)
    log(f"[SYNC] {trigger} {src} -> {dest} {'(--delete)' if pair.get('delete') else ''}")
    try:
        env = dict(os.environ)
        env["LC_ALL"] = "C"  # resumen rsync en inglés (el locale localiza "Number of regular files")
        # --stats va a stdout; el progreso (--info=progress2) a stderr.
        # Combinar ambos en un solo stream para parsear el resumen al final.
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace", env=env)
    except FileNotFoundError:
        return {"ok": False, "msg": "rsync no instalado", "files": 0}

    with state["lock"]:
        state["sync"]["running"] = True
        state["sync"]["proc"] = proc
        state["sync"]["pair_id"] = pair.get("id")
        state["sync"]["pair_label"] = f"{src} → {dest_rel}"
        state["sync"]["started"] = time.time()
        state["sync"]["pct"] = None
        state["sync"]["pair_index"] = pair_index
        state["sync"]["pairs_total"] = pairs_total
        state["sync"]["pct_global"] = None
        state["sync"]["last_line"] = ""
        _update_global_pct()

    buf = ""
    try:
        for chunk in iter(lambda: proc.stdout.read(4096), ""):
            buf += chunk
            # progress2 usa \r; procesar el último segmento de cada chunk
            parts = buf.split("\r")
            buf = parts[-1]
            for part in parts[:-1]:
                if part.strip():
                    _update_progress(part)
        if buf.strip():
            _update_progress(buf)
        proc.wait(timeout=3600)
    except Exception as e:
        proc.kill()
        log(f"[SYNC] error: {e}")
        with state["lock"]:
            state["sync"]["running"] = False
        return {"ok": False, "msg": str(e), "files": 0}
    finally:
        with state["lock"]:
            state["sync"]["running"] = False

    ok = proc.returncode == 0
    files = 0
    m = re.search(r"Number of regular files transferred:\s*(\d+)", buf)
    if m:
        files = int(m.group(1))
    msg = f"{files} archivos" if ok else f"rsync error ({proc.returncode})"
    if ok:
        log(f"[SYNC] OK {src} -> {dest_rel} ({files} archivos)")
    else:
        log(f"[SYNC] FALLO {src} -> {dest_rel} rc={proc.returncode}")
    return {"ok": ok, "msg": msg, "files": files}

def run_all_syncs(trigger: str = "manual"):
    with state["lock"]:
        if state["sync"]["running"]:
            return
    results = []
    pairs = state["config"].get("pairs", [])
    total = len(pairs)
    for idx, pair in enumerate(pairs):
        with state["lock"]:
            if state["sync"]["running"]:
                break  # parado a mitad
        r = run_sync(pair, trigger, pair_index=idx, pairs_total=total)
        results.append(r)
        # última sincronización por par (persistida) + invalidar caché de pendientes
        with state["lock"]:
            pair["last_sync"] = {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "ok": r["ok"],
                "files": r["files"],
            }
            state["pending"]["computed_at"] = 0.0
        save_config()
        if not r["ok"]:
            break
    total_files = sum(r["files"] for r in results)
    ok = all(r["ok"] for r in results)
    msgs = [r["msg"] for r in results]
    state["last_sync"] = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "ok": ok,
        "msg": "; ".join(msgs) if msgs else "Sin pares configurados",
        "files": total_files,
        "trigger": trigger,
    }
    log(f"[SYNC] total {trigger}: {'OK' if ok else 'FALLO'} ({total_files} archivos)")

def stop_sync():
    with state["lock"]:
        proc = state["sync"]["proc"]
        state["sync"]["running"] = False
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()

# ---------------------------------------------------------------- pending changes

def _pair_pending(pair: dict, mount: str) -> dict:
    """Cambios no sincronizados de un par vía `rsync --dry-run` (cuenta líneas).

    --out-format imprime una línea por elemento que CAMBIARÍA; sin -v no imprime
    los ya sincronizados, así que contar líneas = nº de cambios pendientes.
    """
    src = pair.get("source", "")
    dest_rel = (pair.get("dest_rel") or "").strip().strip("/")
    if not src or not os.path.isdir(src):
        return {"pending": None, "n": 0, "error": "origen no existe"}
    if not dest_rel:
        return {"pending": None, "n": 0, "error": "destino vacío"}
    dest = os.path.join(mount, dest_rel)
    cmd = ["rsync", "-a", "--dry-run", "--out-format=%i %n"]
    if pair.get("delete"):
        cmd.append("--delete")
    cmd += [src.rstrip("/") + "/", dest.rstrip("/") + "/"]
    try:
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        out = subprocess.run(cmd, capture_output=True, text=True,
                             errors="replace", env=env, timeout=120)
        lines = [l for l in out.stdout.splitlines() if l.strip()]
        err = None if out.returncode == 0 else f"rc={out.returncode}"
        return {"pending": bool(lines), "n": len(lines), "error": err}
    except subprocess.TimeoutExpired:
        return {"pending": None, "n": 0, "error": "timeout"}
    except FileNotFoundError:
        return {"pending": None, "n": 0, "error": "rsync ausente"}

def compute_pending(force: bool = False):
    """Calcula los cambios pendientes por par si la caché está vieja. Hilo propio."""
    p = state["pending"]
    with state["lock"]:
        if p["computing"]:
            return
        if not force and time.time() - p["computed_at"] < PENDING_TTL:
            return
        if state["sync"]["running"]:
            return
        p["computing"] = True
    try:
        ssd = detect_ssd()
        result = {}
        if ssd["connected"]:
            for pair in state["config"].get("pairs", []):
                result[pair["id"]] = _pair_pending(pair, ssd["mount"])
        with state["lock"]:
            p["pairs"] = result
            p["computed_at"] = time.time()
    except Exception as e:
        log(f"[PENDING] error: {e}")
    finally:
        with state["lock"]:
            p["computing"] = False

# ---------------------------------------------------------------- periodic autosync (check + sync)

def periodic_check(ssd: dict):
    """Solo COMPRUEBA si hay cambios locales (dry-run) y actualiza la caché
    que alimenta el badge de pendientes. NO sincroniza. Se ejecuta en hilo
    propio para no bloquear la monitorización."""
    with state["lock"]:
        if state["sync"]["running"]:
            return
    compute_pending(force=True)

def periodic_sync_if_pending(ssd: dict):
    """Cada N horas: si hay cambios pendientes, sincroniza todas las carpetas."""
    with state["lock"]:
        if state["sync"]["running"]:
            return
        if not state["config"].get("pairs"):
            return
    compute_pending(force=True)
    with state["lock"]:
        pairs_pending = state["pending"].get("pairs", {})
        has_changes = any(
            (v or {}).get("pending") and not (v or {}).get("error")
            for v in pairs_pending.values()
        )
    if has_changes:
        log("[AUTOSYNC 3h] cambios pendientes — sincronizando todas las carpetas")
        threading.Thread(target=run_all_syncs, args=("auto",), daemon=True).start()
    else:
        log("[AUTOSYNC 3h] sin cambios locales pendientes")

# ---------------------------------------------------------------- monitor (autosync)

def monitor_loop():
    last_check = 0.0
    last_sync = 0.0
    while True:
        try:
            ssd = detect_ssd()
            connected = ssd["connected"]
            if connected and not state["prev_connected"]:
                log(f"SSD conectada: {ssd['label']} en {ssd['mount']}")
                if state["config"].get("autosync_on_connect") and state["config"].get("pairs"):
                    threading.Thread(target=run_all_syncs, args=("auto",), daemon=True).start()
            if state["prev_connected"] and not connected:
                log("SSD desconectada")
            state["prev_connected"] = connected

            # Revisión periódica en dos cadencias (solo con SSD conectada y activa):
            # - cada check_interval_min: comprobar cambios (dry-run) -> badge de pendientes
            # - cada sync_interval_hours: sincronizar si hay cambios pendientes
            if connected and state["config"].get("autosync_periodic"):
                now = time.time()
                check_min = int(state["config"].get("check_interval_min") or 10)
                sync_h = int(state["config"].get("sync_interval_hours") or 3)
                if check_min > 0 and now - last_check >= check_min * 60:
                    last_check = now
                    threading.Thread(target=periodic_check, args=(ssd,), daemon=True).start()
                if sync_h > 0 and now - last_sync >= sync_h * 3600:
                    last_sync = now
                    threading.Thread(target=periodic_sync_if_pending, args=(ssd,), daemon=True).start()

            # backup remoto diario (SSD -> core-server): hora fija o primera conexión del día
            if remote_backup_due(ssd) and not state["remote_backup"]["running"]:
                threading.Thread(target=run_remote_backup, args=("auto",), daemon=True).start()
        except Exception as e:
            log(f"monitor error: {e}")
        time.sleep(2)

# ---------------------------------------------------------------- NAS por descubrimiento

def _host_manual() -> str:
    """Host configurado a mano (nombre o IP). Vacío = usar el descubrimiento."""
    return ((state["config"].get("remote_backup") or {}).get("host") or "").strip()


def _resolver_nas_sync(force: bool = False) -> dict:
    """Resuelve el NAS ("truenas") por descubrimiento y lo cachea NAS_TTL segundos.

    Devuelve {host, estado, msg, origen, ts} con estado "resuelto" | "no_localizado".
    Nunca inventa una IP: si el detector no lo localiza, host queda vacío y el
    mensaje lo dice explícitamente (el widget distingue "NAS no localizado" de
    "sin conexión").
    """
    with state["lock"]:
        nas = state["nas"]
        if nas["resolving"]:
            return dict(nas)
        if not force and nas["estado"] != "desconocido" and (time.time() - nas["ts"]) < NAS_TTL:
            return dict(nas)
        nas["resolving"] = True

    host, origen = "", ""
    estado, msg = "no_localizado", "NAS no localizado: apagado o con IP nueva"
    try:
        lib = Path.home() / ".local" / "lib"
        if str(lib) not in sys.path:
            sys.path.insert(0, str(lib))
        from homelab.discovery import resolver as _resolver  # import perezoso: el backend arranca sin él

        hall = _resolver(["truenas"], forzar=force).get("truenas")
        if hall is not None:
            host, origen, estado = hall.ip, hall.origen, "resuelto"
            msg = f"NAS en {hall.ip} ({hall.origen})"
    except KeyError:
        msg = "NAS no localizado: 'truenas' no está en el catálogo del homelab"
    except Exception as exc:  # detector ausente, red caída, catálogo roto…
        msg = f"NAS no localizado: descubrimiento no disponible ({type(exc).__name__})"
    finally:
        with state["lock"]:
            state["nas"].update(host=host, estado=estado, msg=msg, origen=origen,
                                ts=time.time(), resolving=False)
            resultado = dict(state["nas"])
    log(f"[NAS] {msg}")
    return resultado


def _resolver_nas_async() -> None:
    """Lanza la resolución en un hilo: un poll del widget nunca debe barrer la LAN."""
    with state["lock"]:
        nas = state["nas"]
        if nas["resolving"]:
            return
        if nas["estado"] != "desconocido" and (time.time() - nas["ts"]) < NAS_TTL:
            return
    threading.Thread(target=_resolver_nas_sync, daemon=True).start()


def _estado_nas() -> dict:
    """Copia del estado del NAS para /api/status, sin bloquear (resuelve en 2º plano)."""
    _resolver_nas_async()
    with state["lock"]:
        return dict(state["nas"])


def _remote_host() -> str:
    """Host del backup remoto: override manual o el NAS resuelto por descubrimiento."""
    manual = _host_manual()
    if manual:
        return manual
    nas = state["nas"]
    if nas["estado"] == "desconocido" or (time.time() - nas["ts"]) > NAS_TTL:
        nas = _resolver_nas_sync()   # reintenta si el estado caducó (NAS apagado y vuelto)
    return nas.get("host") or ""


# ---------------------------------------------------------------- remote backup (SSD -> core-server)

REMOTE_BACKUP_SSH_KEY = str(Path.home() / ".ssh" / "id_ed25519")

def _remote_ssh_cmd(command: str, timeout: int = 60) -> subprocess.CompletedProcess:
    """Ejecuta un comando remoto en el NAS vía SSH (una sóla ejecución)."""
    rb = state["config"].get("remote_backup") or {}
    host = _remote_host()
    user = rb.get("user") or USER
    key = rb.get("ssh_key") or REMOTE_BACKUP_SSH_KEY
    if not host:
        # sin NAS no se inventa un destino: se devuelve un fallo explícito
        motivo = state["nas"].get("msg") or "NAS no localizado"
        return subprocess.CompletedProcess([], 2, "", motivo)
    cmd = ["ssh", "-i", os.path.expanduser(key), "-o", "BatchMode=yes",
           "-o", "StrictHostKeyChecking=no", "-o", "ConnectTimeout=8",
           f"{user}@{host}", command]
    try:
        return subprocess.run(cmd, capture_output=True, text=True,
                              errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        r = subprocess.CompletedProcess(cmd, 124, "", "SSH timeout")
        return r
    except FileNotFoundError:
        r = subprocess.CompletedProcess(cmd, 127, "", "ssh no disponible")
        return r

def list_remote_snapshots() -> list:
    """Nombres de los snapshots diarios existentes en el core-server (solo YYYY-MM-DD)."""
    rb = state["config"].get("remote_backup") or {}
    base = (rb.get("base_dir") or "").rstrip("/")
    r = _remote_ssh_cmd(f"ls -1 {base} 2>/dev/null")
    if r.returncode != 0:
        return []
    names = [ln.strip() for ln in (r.stdout or "").splitlines() if ln.strip()]
    return sorted(n for n in names if re.fullmatch(r"\d{4}-\d{2}-\d{2}", n))

def _prune_remote_snapshots():
    """Borra los snapshots más antiguos hasta dejar `retention_days` (los N más recientes)."""
    rb = state["config"].get("remote_backup") or {}
    base = (rb.get("base_dir") or "").rstrip("/")
    keep = max(1, int(rb.get("retention_days") or 7))
    snaps = list_remote_snapshots()
    if len(snaps) > keep:
        for old in snaps[:-keep]:
            r = _remote_ssh_cmd(f"rm -rf {base}/{old}")
            log(f"[RBACKUP] prune snapshot {old} rc={r.returncode}")
        return True
    return False

def run_remote_backup(trigger: str = "manual") -> dict:
    """Copia la SSD completa (raíz montada) al /backups del core-server usando rsync
    sobre SSH con snapshots rotativos por hardlinks (--link-dest) y retención N días.

    Devuelve {ok, msg, snapshot}.
    """
    rb = state["config"].get("remote_backup") or {}
    with state["lock"]:
        if state["sync"]["running"] or state["remote_backup"]["running"]:
            return {"ok": False, "msg": "otra sync en curso", "snapshot": None}
    if not rb.get("enabled"):
        return {"ok": False, "msg": "backup remoto desactivado", "snapshot": None}
    host = _remote_host()
    if not host:
        motivo = state["nas"].get("msg") or "NAS no localizado"
        _mark_remote_failure(motivo, trigger)
        return {"ok": False, "msg": motivo, "snapshot": None, "nas": dict(state["nas"])}
    ssd = detect_ssd()
    if not ssd["connected"]:
        return {"ok": False, "msg": "SSD no conectada", "snapshot": None}

    src = ssd["mount"].rstrip("/")
    base = (rb.get("base_dir") or "").rstrip("/")
    remote = f"{rb.get('user') or USER}@{host}"
    key = os.path.expanduser(rb.get("ssh_key") or REMOTE_BACKUP_SSH_KEY)
    snapshot = time.strftime("%Y-%m-%d")
    dest_path = f"{base}/{snapshot}"
    dest = f"{remote}:{dest_path}"

    # marcar el INTENTO de hoy (para no reintentar cada 2s en el monitor si algo falla)
    _mark_remote_attempt()

    # mkdir remoto del snapshot de hoy
    mk = _remote_ssh_cmd(f"mkdir -p {dest_path}", timeout=15)
    if mk.returncode != 0:
        motivo = (mk.stderr or mk.stdout or "").strip()[:160] or f"rc={mk.returncode}"
        _mark_remote_failure(f"mkdir remoto falló: {motivo}", trigger)
        return {"ok": False, "msg": f"mkdir remoto falló: {motivo}", "snapshot": None}

    # snapshot referente (el más reciente que ya exista) para --link-dest (hardlinks)
    existing = list_remote_snapshots()
    existing = [s for s in existing if s < snapshot]  # solo previos, no de hoy/futuro
    link_dest = f"--link-dest={base}/{existing[-1]}" if existing else ""

    cmd = ["rsync", "-a", "--partial", "--info=progress2", "--stats", "--mkpath",
           "-e", " ".join(["ssh", "-i", key, "-o", "BatchMode=yes",
                           "-o", "StrictHostKeyChecking=no"])]
    if link_dest:
        cmd.append(link_dest)
    cmd += [src + "/", dest + "/"]

    log(f"[RBACKUP] {trigger} {src}/ -> {dest}{'  (link-dest ' + link_dest + ')' if link_dest else ''}")
    with state["lock"]:
        state["remote_backup"]["running"] = True
        state["remote_backup"]["started"] = time.time()
        state["remote_backup"]["phase"] = "backup"
        state["remote_backup"]["pct"] = None
        state["remote_backup"]["last_line"] = ""
        state["remote_backup"]["snapshot"] = snapshot

    try:
        env = dict(os.environ)
        env["LC_ALL"] = "C"
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace", env=env)
    except FileNotFoundError:
        with state["lock"]:
            state["remote_backup"]["running"] = False
        _mark_remote_failure("rsync no instalado", trigger, snapshot)
        return {"ok": False, "msg": "rsync no instalado", "snapshot": snapshot}

    buf = ""
    todo = ""   # salida completa: el resumen de --stats llega al final y `buf` se consume
    try:
        for chunk in iter(lambda: proc.stdout.read(4096), ""):
            todo += chunk
            buf += chunk
            parts = buf.split("\r")
            buf = parts[-1]
            for part in parts[:-1]:
                if part.strip():
                    with state["lock"]:
                        state["remote_backup"]["last_line"] = part.strip()[:120]
                        m = re.search(r"(\d+(?:\.\d+)?)\s*%", part)
                        if m:
                            state["remote_backup"]["pct"] = m.group(1)
        if buf.strip():
            m = re.search(r"(\d+(?:\.\d+)?)\s*%", buf)
            with state["lock"]:
                state["remote_backup"]["last_line"] = buf.strip()[:120]
                if m:
                    state["remote_backup"]["pct"] = m.group(1)
        proc.wait(timeout=3600)
    except Exception as e:
        proc.kill()
        with state["lock"]:
            state["remote_backup"]["running"] = False
        _mark_remote_failure(f"error: {type(e).__name__}: {e}", trigger, snapshot)
        return {"ok": False, "msg": str(e), "snapshot": snapshot}
    finally:
        with state["lock"]:
            state["remote_backup"]["running"] = False

    ok = proc.returncode == 0
    files = 0
    m = re.search(r"Number of regular files transferred:\s*(\d+)", todo)
    if m:
        files = int(m.group(1))
    if ok:
        _prune_remote_snapshots()
        with state["lock"]:
            st = state["config"].setdefault("remote_backup", {})
            st["last_date"] = snapshot
            st["last_ts"] = time.strftime("%Y-%m-%d %H:%M:%S")
            st["last_ok"] = True
            state["last_remote_backup"] = {"ts": snapshot, "ok": True, "files": files,
                                           "snapshot": snapshot, "trigger": trigger}
        save_config()
        log(f"[RBACKUP] OK {snapshot} ({files} archivos) — retención {len(list_remote_snapshots())} snapshots")
    else:
        ult = (state["remote_backup"].get("last_line") or "").strip()
        motivo = f"rsync rc={proc.returncode}" + (f": {ult[:120]}" if ult else "")
        _mark_remote_failure(motivo, trigger, snapshot)
    return {"ok": ok, "msg": f"{files} archivos" if ok else f"rsync error ({proc.returncode})", "snapshot": snapshot}

def _mark_remote_failure(msg: str, trigger: str = "auto", snapshot: str = ""):
    """Deja constancia VISIBLE de un fallo del backup remoto.

    Antes, si el `mkdir -p` remoto fallaba (host caído, IP cambiada, red distinta),
    `run_remote_backup` retornaba sin log ni estado: el panel seguía mostrando el
    último OK de semanas atrás y el fallo pasaba inadvertido.
    """
    ahora = time.strftime("%Y-%m-%d %H:%M:%S")
    with state["lock"]:
        st = state["config"].setdefault("remote_backup", {})
        st["last_ok"] = False
        st["last_msg"] = msg[:200]
        st["last_ts"] = ahora
        state["last_remote_backup"] = {"ts": ahora, "ok": False, "files": 0,
                                       "snapshot": snapshot or None,
                                       "trigger": trigger, "msg": msg[:200]}
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(state["config"], indent=2, ensure_ascii=False),
                               encoding="utf-8")
    log(f"[RBACKUP] FALLO: {msg}")

def remote_backup_due(ssd: dict) -> bool:
    """True si toca lanzar el backup remoto hoy: hora fija alcanzada Y SSD conectada,
    o primera conexión tras la hora si aún no se ha hecho hoy. Una vez al día por
    intento (last_attempt_date) y por éxito (last_date)."""
    rb = state["config"].get("remote_backup") or {}
    if not rb.get("enabled"):
        return False
    if not ssd["connected"]:
        return False
    with state["lock"]:
        if state["sync"]["running"]:
            return False  # no lanzar mientras una sync local hacia la SSD esté corriendo
    today = time.strftime("%Y-%m-%d")
    if rb.get("last_date") == today:
        return False  # ya hecho hoy con éxito
    if rb.get("last_attempt_date") == today:
        return False  # ya se intentó hoy (evita reintentos cada 2s si falló)
    hour = int(rb.get("backup_hour") or 5)
    if int(time.strftime("%H")) >= hour:
        return True
    return False

def _mark_remote_attempt():
    """Marca el intento de hoy en config (para no reintentar cada 2s el mismo día)."""
    with state["lock"]:
        st = state["config"].setdefault("remote_backup", {})
        st["last_attempt_date"] = time.strftime("%Y-%m-%d")
        # persiste para que el guard sobreviva a reinicios del servicio
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CONFIG_FILE.write_text(json.dumps(state["config"], indent=2, ensure_ascii=False),
                               encoding="utf-8")

# ---------------------------------------------------------------- HTTP API

def _json(data, code=200):
    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    return (code, {
        "Content-Type": "application/json; charset=utf-8",
        "Content-Length": str(len(body)),
        "Access-Control-Allow-Origin": "*",
        "Cache-Control": "no-store",
    }, body)

class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "USBSync/1.0"

    def log_message(self, fmt, *args):
        pass  # silencioso; loguear solo eventos de sync

    def _read_body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            return json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except Exception:
            return {}

    def _send(self, data, code=200):
        code, headers, body = _json(data, code)
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/api/status":
            ssd = detect_ssd()
            nas = _estado_nas()   # no bloquea: si toca resolver, lo hace en 2º plano
            with state["lock"]:
                sync = {k: state["sync"][k] for k in
                        ("running", "pair_id", "pair_label", "started", "pct",
                         "pct_global", "pair_index", "pairs_total", "last_line")}
            self._send({
                "ok": True,
                "ssd": ssd,
                "nas": nas,
                "autosync_on_connect": bool(state["config"].get("autosync_on_connect")),
                "autosync_periodic": bool(state["config"].get("autosync_periodic")),
                "check_interval_min": int(state["config"].get("check_interval_min") or 10),
                "sync_interval_hours": int(state["config"].get("sync_interval_hours") or 3),
                "ssd_label_cfg": state["config"].get("ssd_label", ""),
                "sync": sync,
                "last_sync": state["last_sync"],
                "last_remote_backup": state["last_remote_backup"],
                "remote_backup": {
                    "enabled": bool((state["config"].get("remote_backup") or {}).get("enabled")),
                    "host": _host_manual() or nas.get("host", ""),
                    "nas_estado": nas.get("estado", "desconocido"),
                    "nas_msg": nas.get("msg", ""),
                    "base_dir": (state["config"].get("remote_backup") or {}).get("base_dir", ""),
                    "backup_hour": (state["config"].get("remote_backup") or {}).get("backup_hour", 5),
                    "retention_days": (state["config"].get("remote_backup") or {}).get("retention_days", 7),
                    "running": state["remote_backup"]["running"],
                    "phase": state["remote_backup"]["phase"],
                    "pct": state["remote_backup"]["pct"],
                    "last_line": state["remote_backup"]["last_line"],
                    "snapshot": state["remote_backup"].get("snapshot"),
                    "last_date": (state["config"].get("remote_backup") or {}).get("last_date", ""),
                    "last_ts": (state["config"].get("remote_backup") or {}).get("last_ts", ""),
                    "last_ok": bool((state["config"].get("remote_backup") or {}).get("last_ok")),
                },
                "pairs_count": len(state["config"].get("pairs", [])),
                "pairs": state["config"].get("pairs", []),
                "version": "1.4.0",
            })
        elif path == "/api/pairs":
            self._send({"ok": True, "pairs": state["config"].get("pairs", [])})
        elif path == "/api/devices":
            self._send({"ok": True, "devices": scan_removable(),
                        "ssd_uuid_cfg": state["config"].get("ssd_uuid", "")})
        elif path == "/api/config":
            self._send({"ok": True, "config": state["config"]})
        elif path == "/api/log":
            try:
                lines = LOG_FILE.read_text(encoding="utf-8").splitlines()[-40:]
            except Exception:
                lines = []
            self._send({"ok": True, "lines": lines})
        elif path == "/api/pending":
            # ?no_compute=1 => solo lectura de la caché (sin lanzar dry-run);
            # sin él, lanza el cálculo si la caché está vieja; responde al momento
            force = True
            if "?" in self.path:
                q = urllib.parse.parse_qs(self.path.split("?", 1)[1])
                if q.get("no_compute") == ["1"]:
                    force = False
            if force:
                threading.Thread(target=compute_pending, daemon=True).start()
            with state["lock"]:
                self._send({
                    "ok": True,
                    "computing": state["pending"]["computing"],
                    "computed_at": state["pending"]["computed_at"],
                    "ssd_connected": detect_ssd()["connected"],
                    "pairs": state["pending"]["pairs"],
                })
        else:
            self._send({"ok": False, "error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        body = self._read_body()
        if path == "/api/pairs":
            source = (body.get("source") or "").strip()
            dest_rel = (body.get("dest_rel") or "").strip().strip("/")
            pair_id = (body.get("id") or "").strip()
            if not source:
                self._send({"ok": False, "error": "source vacío"}, 400)
                return
            if not dest_rel:
                dest_rel = os.path.basename(source.rstrip("/")) or "backup"
            delete = bool(body.get("delete", state["config"].get("default_delete", False)))
            pairs = state["config"].setdefault("pairs", [])
            if pair_id:
                for p in pairs:
                    if p.get("id") == pair_id:
                        p["source"] = source
                        p["dest_rel"] = dest_rel
                        p["delete"] = delete
                        break
                else:
                    pair_id = ""
            if not pair_id:
                pair_id = uuid.uuid4().hex[:8]
                pairs.append({"id": pair_id, "source": source, "dest_rel": dest_rel, "delete": delete})
            save_config()
            log(f"[CONFIG] par {pair_id}: {source} -> {dest_rel} (delete={delete})")
            with state["lock"]:
                state["pending"]["computed_at"] = 0.0  # invalidar caché de pendientes
            saved = next((p for p in pairs if p.get("id") == pair_id), pairs[-1])
            self._send({"ok": True, "pair": saved})
        elif path == "/api/pairs/delete":
            pair_id = (body.get("id") or "").strip()
            pairs = state["config"].get("pairs", [])
            state["config"]["pairs"] = [p for p in pairs if p.get("id") != pair_id]
            save_config()
            log(f"[CONFIG] par eliminado: {pair_id}")
            with state["lock"]:
                state["pending"]["computed_at"] = 0.0  # invalidar caché de pendientes
            self._send({"ok": True})
        elif path == "/api/config":
            cfg = state["config"]
            if "ssd_uuid" in body:
                cfg["ssd_uuid"] = (body.get("ssd_uuid") or "").strip()
            if "ssd_label" in body:
                cfg["ssd_label"] = (body.get("ssd_label") or "").strip()
            if "autosync_on_connect" in body:
                cfg["autosync_on_connect"] = bool(body.get("autosync_on_connect"))
            if "autosync_periodic" in body:
                cfg["autosync_periodic"] = bool(body.get("autosync_periodic"))
            if "check_interval_min" in body:
                try:
                    cfg["check_interval_min"] = max(0, int(body.get("check_interval_min") or 0))
                except (TypeError, ValueError):
                    cfg["check_interval_min"] = 10
            if "sync_interval_hours" in body:
                try:
                    cfg["sync_interval_hours"] = max(0, int(body.get("sync_interval_hours") or 0))
                except (TypeError, ValueError):
                    cfg["sync_interval_hours"] = 3
            if "default_delete" in body:
                cfg["default_delete"] = bool(body.get("default_delete"))
            save_config()
            log(f"[CONFIG] actualizado: uuid='{cfg['ssd_uuid']}' label='{cfg['ssd_label']}' "
                f"autosync={cfg['autosync_on_connect']} periódico={cfg['autosync_periodic']} "
                f"check={cfg['check_interval_min']}min sync={cfg['sync_interval_hours']}h")
            self._send({"ok": True, "config": cfg})
        elif path == "/api/sync":
            with state["lock"]:
                already = state["sync"]["running"]
            if already:
                self._send({"ok": False, "error": "sync en curso"})
                return
            threading.Thread(target=run_all_syncs, args=("manual",), daemon=True).start()
            self._send({"ok": True, "started": True})
        elif path == "/api/sync/stop":
            stop_sync()
            self._send({"ok": True})
        elif path == "/api/remote_backup":
            rb = state["config"].get("remote_backup") or {}
            if not rb.get("enabled"):
                self._send({"ok": False, "error": "backup remoto desactivado", "enabled": False})
                return
            if state["remote_backup"]["running"] or state["sync"]["running"]:
                self._send({"ok": False, "error": "otra sync en curso"})
                return
            threading.Thread(target=run_remote_backup, args=("manual",), daemon=True).start()
            self._send({"ok": True, "started": True})
        elif path == "/api/pick_folder":
            start = (body.get("start") or "").strip()
            field = (body.get("field") or "source").strip()
            if field not in ("source", "dest"):
                field = "source"
            picked = pick_folder(start, field)
            self._send({"ok": True, "picked": picked, "field": field})
        else:
            self._send({"ok": False, "error": "not found"}, 404)

    def do_DELETE(self):
        path = self.path.split("?")[0]
        if path.startswith("/api/pairs/"):
            pair_id = path.rsplit("/", 1)[-1]
            pairs = state["config"].get("pairs", [])
            state["config"]["pairs"] = [p for p in pairs if p.get("id") != pair_id]
            save_config()
            log(f"[CONFIG] par eliminado: {pair_id}")
            with state["lock"]:
                state["pending"]["computed_at"] = 0.0  # invalidar caché de pendientes
            self._send({"ok": True})
        else:
            self._send({"ok": False, "error": "not found"}, 404)

def main():
    load_config()
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    ensure_servicemenu()
    if not CONFIG_FILE.exists():
        save_config()
    ssd = detect_ssd()
    log(f"Backend arrancado (puerto {PORT}); SSD {'conectada: ' + ssd['label'] if ssd['connected'] else 'no detectada'}")
    _resolver_nas_async()   # el NAS se resuelve en 2º plano: el arranque no espera al barrido
    threading.Thread(target=monitor_loop, daemon=True).start()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    server.serve_forever()

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
