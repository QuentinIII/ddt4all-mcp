"""
ddt4all-mcp — serveur MCP qui réutilise le moteur de DDT4ALL (sans l'interface Qt)
pour lire / configurer des calculateurs Renault via une interface ELM327.

PHILOSOPHIE : tout ce qui n'est pas explicitement autorisé est refusé.

Lecture (toujours possible) : services 10, 17, 19, 1A, 21, 22, 3E.

Écriture (désactivée par défaut, DDT_MCP_ALLOW_WRITE=1) : uniquement une écriture de
CONFIGURATION (3B / 2E), et seulement si TOUTES ces conditions sont réunies :
   1. calculateur identifié EXACTEMENT par scan_ecus() (pas d'approximation de base) ;
   2. calculateur dans la liste blanche d'adresses (par défaut : 26 = UCH) ;
   3. nom de requête hors liste noire (VIN, immobiliseur, clés, kilométrage, codage,
      apprentissages, routines, reset, programmation…) ;
   4. sauvegarde complète de l'ECU faite dans la session ;
   5. test de liaison réussi (N lectures consécutives sans aucune erreur) ;
   6. tension batterie entre 12,2 V et 14,8 V, contrôlée à la préparation ET à l'envoi ;
   7. une requête de lecture "jumelle" existe (21xx pour 3Bxx, 22xxxx pour 2Exxxx)
      et contient tous les champs de l'écriture ;
   8. la trame "neutre" (sans changement) reconstruite par DDT4ALL est IDENTIQUE octet par
      octet à ce que le calculateur renvoie à l'instant -> prouve que la définition de la base
      correspond au calculateur et qu'on ne réécrit rien d'autre que le champ visé ;
   9. un seul champ modifié par écriture, et seuls les octets de ce champ changent ;
  10. la trame se redécode exactement en les valeurs voulues ;
  11. jeton à usage unique valable 120 s ; à l'envoi, le contenu de l'ECU est relu et doit
      être inchangé depuis la préparation ;
  12. aucune nouvelle tentative automatique : en cas de non-réponse, on relit, on ne renvoie pas ;
  13. relecture automatique après écriture et comparaison champ par champ ;
  14. journal de toutes les trames envoyées (mcp_backups/journal.jsonl).

Jamais possibles, même en écriture activée : 04, 11, 14, 27, 28, 2F, 31, 34, 35, 36, 37, 3D, 85
(effacement DTC, reset, accès sécurité, commandes d'actionneurs, routines, flash…).

Variables d'environnement :
  DDT4ALL_HOME           dossier qui contient ecu.zip (base DDT)
  DDT_MCP_ALLOW_WRITE    "1" pour autoriser les écritures de configuration
  DDT_MCP_WRITE_ADDRS    adresses ECU autorisées en écriture, ex "26" (UCH) ou "26,51"
  DDT_MCP_SIMULATION     "1" = pas de matériel (tests)
"""
from __future__ import annotations

import contextlib
import datetime as dt
import functools
import json
import os
import re
import secrets
import sys
import time
from pathlib import Path

try:  # mcp >= 2
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # mcp 1.x
    from mcp.server.fastmcp import FastMCP

# ----------------------------------------------------------------------------- réglages

DDT_HOME = Path(os.environ.get("DDT4ALL_HOME", ".")).resolve()
ALLOW_WRITE = os.environ.get("DDT_MCP_ALLOW_WRITE") == "1"
WRITE_ADDRS = {a.strip().upper() for a in os.environ.get("DDT_MCP_WRITE_ADDRS", "26").split(",") if a.strip()}
BACKUP_DIR = Path(os.environ.get("DDT_MCP_BACKUPS", DDT_HOME / "mcp_backups"))
JOURNAL = BACKUP_DIR / "journal.jsonl"

READ_SERVICES = {"10", "17", "19", "1A", "21", "22", "3E"}
WRITE_SERVICES = {"3B": ("21", 2), "2E": ("22", 3)}   # écriture -> (lecture jumelle, taille entête)
NEVER = {"04", "11", "14", "27", "28", "2F", "31", "34", "35", "36", "37", "3D", "85"}

DENY_NAME = re.compile(
    r"vin|identif|calib|apprent|learn|codage|coding|\bcode|cl[ée]s?\b|key|badge|carte|card|"
    r"immo|antid[ée]m|transpond|program|flash|reserved|^sr_|\bsr\b|init|reset|virgin|blank|"
    r"effac|clear|erase|serial|s[ée]rie|secur|crypt|seed|mileage|kilom|odom|\bodo|\bkms?\b|"
    r"compteur|counter|total|usine|factory|plant|supplier|fournisseur|bootloader|boot",
    re.IGNORECASE,
)

VMIN, VMAX = 12.2, 14.8
LINK_TEST_READS = 20
TOKEN_TTL = 120

import ddt4all.options as options  # noqa: E402
import ddt4all.core.elm.elm as elm  # noqa: E402
from ddt4all.core.ecu.ecu_file import EcuFile  # noqa: E402

options.promode = False
options.simulation_mode = os.environ.get("DDT_MCP_SIMULATION") == "1"

mcp = FastMCP("ddt4all")


def _fresh_state():
    return {
        "scan": {},           # fichier ECU -> {"addr":..., "exact": bool}
        "ecu": None, "ecu_name": None, "ecu_addr": None, "ecu_exact": False,
        "backup_file": None, "backup": None,
        "link_ok": False,
        "pending": None,
        "sim_memory": {},     # simulation : sentbytes lecture -> réponse
    }


state = _fresh_state()


class Refus(Exception):
    """Un garde-fou a bloqué l'action."""


def quiet(fn):
    """DDT4ALL fait des print() : redirigés sur stderr pour ne pas casser le protocole MCP."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        with contextlib.redirect_stdout(sys.stderr):
            try:
                return fn(*a, **kw)
            except Refus as e:
                return {"refused": str(e)}
            except Exception as e:
                return {"error": f"{type(e).__name__}: {e}"}
    return wrapper


# ----------------------------------------------------------------------------- utilitaires

def _hex(s: str) -> str:
    return re.sub(r"[^0-9A-Fa-f]", "", s or "").upper()


def _bytes(s: str) -> list[str]:
    h = _hex(s)
    return [h[i:i + 2] for i in range(0, len(h), 2)]


def _service(req) -> str:
    return _hex(req.sentbytes)[:2]


def _kind(req) -> str:
    s = _service(req)
    if s in NEVER:
        return "blocked"
    if s in READ_SERVICES:
        return "read" if not req.sendbyte_dataitems else "read_param"
    if s in WRITE_SERVICES:
        return "write"
    return "blocked"


def _log(event: dict):
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    event = {"t": dt.datetime.now().isoformat(timespec="seconds"), "ecu": state["ecu_name"], **event}
    with open(JOURNAL, "a", encoding="utf-8") as f:
        f.write(json.dumps(event, ensure_ascii=False) + "\n")


def _need_elm():
    if options.simulation_mode:
        return
    if options.elm is None or not options.elm.connectionStatus:
        raise Refus("Interface non connectée : appelle connect() d'abord.")


def _need_ecu():
    if state["ecu"] is None:
        raise Refus("Aucun calculateur ouvert : appelle open_ecu() d'abord.")
    return state["ecu"]


def _raw_request(frame: str) -> str:
    """Envoie une trame et renvoie la réponse brute (sans cache)."""
    if options.simulation_mode:
        return state["sim_memory"].get(_hex(frame), "")
    options.elm.clear_cache()
    return options.elm.request(frame, cache=False) or ""


def _positive(rsp: str, sid: str) -> bool:
    # Tout texte de l'ELM (NO DATA, CAN ERROR, BUFFER FULL, ?, SEARCHING...) = échec,
    # pour ne jamais interpréter un message d'erreur comme des octets.
    if not rsp or re.search(r"[G-Zg-z?]", rsp):
        return False
    b = _bytes(rsp)
    return bool(b) and b[0] == "%02X" % (int(sid, 16) + 0x40)


def _read_raw(req):
    """Lecture simple -> (octets bruts, valeurs décodées). Refuse tout ce qui n'est pas une lecture."""
    if _kind(req) != "read":
        raise Refus(f"'{req.name}' n'est pas une lecture simple (service {_service(req)}).")
    frame = " ".join(_bytes(req.sentbytes))
    rsp = _raw_request(frame)
    if not _positive(rsp, _service(req)):
        return None, None
    raw = _bytes(rsp)
    values = req.get_values_from_stream(" ".join(raw))
    return raw, values


def _voltage() -> float:
    if options.simulation_mode:
        return float(os.environ.get("DDT_MCP_SIM_VOLTAGE", "12.6"))
    txt = options.elm.cmd("ATRV")
    m = re.search(r"(\d{1,2}[.,]\d)\s*V", txt or "")
    if not m:
        raise Refus(f"Tension illisible ({txt!r}) : écriture refusée.")
    return float(m.group(1).replace(",", "."))


def _check_voltage():
    v = _voltage()
    if not VMIN <= v <= VMAX:
        raise Refus(f"Tension {v:.1f} V hors plage [{VMIN}-{VMAX} V] : branche un chargeur / vérifie la batterie.")
    return v


def _twin_read(ecu, wreq):
    """Trouve la lecture jumelle d'une écriture (21xx pour 3Bxx, 22xxxx pour 2Exxxx)."""
    sid = _service(wreq)
    rsid, hlen = WRITE_SERVICES[sid]
    wid = _bytes(wreq.sentbytes)[1:hlen]
    for r in ecu.requests.values():
        rb = _bytes(r.sentbytes)
        if _kind(r) == "read" and rb[0] == rsid and rb[1:] == wid:
            if set(wreq.sendbyte_dataitems) <= set(r.dataitems):
                return r, hlen
    raise Refus(f"Pas de lecture jumelle ({rsid}{''.join(wid)}) contenant tous les champs de "
                f"'{wreq.name}' : impossible de vérifier, écriture refusée.")


def _field_byte_span(ecu, req, name):
    di = req.sendbyte_dataitems[name]
    d = ecu.data[name]
    nbits = d.bitscount if not d.bytesascii else 8 * d.bytescount
    first = di.firstbyte - 1
    last = first + (di.bitoffset + nbits - 1) // 8
    return set(range(first, last + 1))


def _write_guards(ecu, wreq):
    """Garde-fous statiques (ne nécessitent pas de communication)."""
    if not ALLOW_WRITE:
        raise Refus("Écriture désactivée (DDT_MCP_ALLOW_WRITE != 1). Lecture seule.")
    if _kind(wreq) != "write":
        raise Refus(f"'{wreq.name}' n'est pas une écriture de configuration autorisée (service {_service(wreq)}).")
    if DENY_NAME.search(wreq.name):
        raise Refus(f"'{wreq.name}' touche une zone sensible (liste noire) : interdit.")
    bad = [f for f in wreq.sendbyte_dataitems if DENY_NAME.search(f)]
    if bad:
        raise Refus(f"La trame contient des champs sensibles {bad} : écriture interdite.")
    if not state["ecu_exact"]:
        raise Refus("Calculateur non identifié EXACTEMENT par scan_ecus() : écriture interdite.")
    if str(state["ecu_addr"]).upper() not in WRITE_ADDRS:
        raise Refus(f"Calculateur @{state['ecu_addr']} hors liste blanche {sorted(WRITE_ADDRS)}.")
    if not state["backup_file"]:
        raise Refus("Pas de sauvegarde complète : lance backup_all_reads() d'abord.")
    if not state["link_ok"]:
        raise Refus("Test de liaison non fait ou échoué : lance link_test() d'abord.")


def _build_frame(ecu, wreq, rreq, hlen, changes: dict, allow_multi=False):
    """Construit la trame après tous les contrôles. Renvoie un dict prêt pour l'envoi."""
    unknown = set(changes) - set(wreq.sendbyte_dataitems)
    if unknown:
        raise Refus(f"Champs inconnus : {sorted(unknown)}")
    if not changes:
        raise Refus("Aucun changement demandé.")
    if len(changes) > 1 and not allow_multi:
        raise Refus("Un seul champ par écriture (vérification plus sûre). Fais-les une par une.")

    raw, current = _read_raw(rreq)
    if raw is None:
        raise Refus(f"Lecture jumelle '{rreq.name}' en échec : écriture refusée.")
    fields = list(wreq.sendbyte_dataitems)
    base = {n: current.get(n) for n in fields}
    if any(v is None for v in base.values()):
        raise Refus("Valeur actuelle illisible pour au moins un champ : écriture refusée.")

    for n, v in changes.items():
        d = ecu.data[n]
        if d.items and str(v) not in d.items:
            raise Refus(f"Valeur {v!r} invalide pour {n}. Choix : {list(d.items)}")

    template = _bytes(wreq.sentbytes)
    neutral = [b.upper() for b in wreq.build_data_stream(dict(base))]
    wanted = {**base, **{k: str(v) for k, v in changes.items()}}
    frame = [b.upper() for b in wreq.build_data_stream(dict(wanted))]

    # entête (service + identifiant) et longueur inchangés
    if neutral[:hlen] != template[:hlen] or frame[:hlen] != template[:hlen] or len(frame) != len(template):
        raise Refus("Entête ou longueur de trame modifiée : incohérence, écriture refusée.")
    # trame neutre == contenu actuel du calculateur
    if neutral[hlen:] != raw[hlen:hlen + len(neutral) - hlen]:
        raise Refus("La trame reconstruite sans changement ne correspond pas aux octets lus dans le "
                    "calculateur : la définition de la base ne colle pas exactement. Écriture refusée.")
    # seuls les octets des champs modifiés changent
    allowed = set()
    for n in changes:
        allowed |= _field_byte_span(ecu, wreq, n)
    touched = {i for i, (a, b) in enumerate(zip(neutral, frame)) if a != b}
    if not touched:
        raise Refus("La trame est identique à l'actuelle : rien à écrire.")
    if not touched <= allowed:
        raise Refus(f"Octets modifiés hors du champ visé ({sorted(touched - allowed)}) : refusé.")
    # redécodage exact
    sent = " ".join(frame)
    for n, want in wanted.items():
        got = ecu.data[n].getDisplayValue(sent, wreq.sendbyte_dataitems[n], ecu.endianness)
        if str(got) != str(want):
            raise Refus(f"Encodage invalide pour {n} : voulu {want!r}, obtenu {got!r}.")

    diff = [{"field": n, "from": base[n], "to": wanted[n]} for n in fields if base[n] != wanted[n]]
    return {"frame": sent, "raw_before": raw, "diff": diff, "wanted": wanted}


# ----------------------------------------------------------------------------- outils : connexion

@mcp.tool()
@quiet
def connect(port: str, speed: int = 38400, adapter: str = "STD") -> dict:
    """Ouvre l'interface. port: 'COM3' (Windows) ou '/dev/ttyUSB0'.
    adapter: STD, STD_USB, VLINKER, OBDLINK, VGATE, ELS27."""
    state.update(_fresh_state())
    if options.simulation_mode:
        return {"connected": True, "simulation": True, "write_enabled": ALLOW_WRITE}
    options.port = port
    options.elm = elm.ELM(port, speed, adapter)
    ok = bool(options.elm.connectionStatus)
    return {"connected": ok, "port": port, "speed": options.port_speed, "write_enabled": ALLOW_WRITE,
            "error": None if ok else getattr(options, "last_error", "connexion impossible")}


@mcp.tool()
@quiet
def battery_voltage() -> dict:
    """Tension mesurée par l'interface sur la prise OBD (ATRV)."""
    _need_elm()
    v = _voltage()
    return {"voltage_V": v, "write_range_V": [VMIN, VMAX], "ok_for_write": VMIN <= v <= VMAX}


@mcp.tool()
@quiet
def scan_ecus(project: str = "X91") -> dict:
    """Scanne le véhicule et identifie les calculateurs dans la base DDT.
    Laguna III : X91 (ph1), X91PH2, X91PH3. Seuls les 'exact' pourront être écrits."""
    _need_elm()
    state["scan"] = {}
    out = {"exact": [], "approximate": []}
    if options.simulation_mode:  # tests : chaque .json du dossier = un ECU "trouvé"
        for f in sorted(Path(DDT_HOME).glob("*.json")):
            exact = not f.stem.endswith("_APPROX")
            addr = json.loads(f.read_text(encoding="utf-8"))["obd"]["funcaddr"]
            state["scan"][str(f)] = {"addr": addr, "exact": exact}
            out["exact" if exact else "approximate"].append({"file": str(f), "addr": addr})
        return out
    from ddt4all.core.ecu.ecu_scanner import EcuScanner
    sc = EcuScanner()
    sc.scan(vehiclefilter=project)
    for kind, d in (("exact", sc.ecus), ("approximate", sc.approximate_ecus)):
        for label, t in d.items():
            state["scan"].setdefault(t.name, {"addr": t.addr, "exact": kind == "exact"})
            out[kind].append({"label": label, "file": t.name, "group": t.group, "addr": t.addr})
    return out


@mcp.tool()
@quiet
def open_ecu(ecu_file: str) -> dict:
    """Charge un fichier ECU de la base (nom donné par scan_ecus) et ouvre la session diag.
    Un fichier non trouvé exactement par le scan reste en lecture seule."""
    _need_elm()
    ecu = EcuFile(ecu_file, True)
    if not ecu.requests:
        raise Refus(f"Fichier ECU introuvable ou vide : {ecu_file}")
    if not options.simulation_mode and not ecu.connect_to_hardware():
        raise Refus("Impossible de joindre le calculateur.")
    sds = ecu.get_request("Start Diagnostic Session")
    stream = " ".join(sds.build_data_stream({})) if sds else "10 C0"
    if _hex(stream)[:2] != "10":
        raise Refus(f"Requête de session inattendue : {stream}")
    if not options.simulation_mode:
        if ecu.ecu_protocol.upper() == "CAN":
            options.elm.start_session_can(stream)
        else:
            options.elm.start_session_iso(stream)
    info = state["scan"].get(ecu_file, {})
    addr = info.get("addr") or ecu.funcaddr
    state.update(ecu=ecu, ecu_name=ecu_file, ecu_addr=str(addr).upper(),
                 ecu_exact=bool(info.get("exact")), backup_file=None, backup=None,
                 link_ok=False, pending=None)
    if options.simulation_mode:
        state["sim_memory"] = {_hex(r.sentbytes): " ".join(_bytes(r.replybytes))
                               for r in ecu.requests.values() if r.replybytes}
    kinds = [_kind(r) for r in ecu.requests.values()]
    writable = ALLOW_WRITE and state["ecu_exact"] and state["ecu_addr"] in WRITE_ADDRS
    return {"ecu": ecu_file, "addr": state["ecu_addr"], "protocol": ecu.ecu_protocol,
            "session": stream, "exact_match": state["ecu_exact"], "writable": writable,
            "requests": {k: kinds.count(k) for k in ("read", "read_param", "write", "blocked")}}


# ----------------------------------------------------------------------------- outils : lecture

@mcp.tool()
@quiet
def list_requests(contains: str = "", kind: str = "all") -> list:
    """Liste les requêtes de l'ECU ouvert. kind: read | write | blocked | all.
    'write_allowed' indique si la requête passe la liste noire."""
    ecu = _need_ecu()
    out = []
    for r in ecu.requests.values():
        k = _kind(r)
        if kind != "all" and k != kind:
            continue
        if contains.lower() not in r.name.lower():
            continue
        item = {"name": r.name, "kind": k, "service": _service(r)}
        if k == "write":
            item["fields"] = list(r.sendbyte_dataitems)
            item["write_allowed"] = not DENY_NAME.search(r.name)
        out.append(item)
    return out


@mcp.tool()
@quiet
def read(request_name: str) -> dict:
    """Exécute UNE requête de lecture et renvoie les valeurs décodées."""
    _need_elm()
    ecu = _need_ecu()
    req = ecu.get_request(request_name)
    if req is None:
        raise Refus(f"Requête inconnue : {request_name}")
    raw, values = _read_raw(req)
    if raw is None:
        return {"request": req.name, "error": "réponse négative ou absente"}
    return {"request": req.name, "values": values}


@mcp.tool()
@quiet
def backup_all_reads() -> dict:
    """Lit TOUTES les lectures simples de l'ECU, sauvegarde octets bruts + valeurs en JSON.
    Obligatoire avant toute écriture. Sert aussi à restaurer."""
    _need_elm()
    ecu = _need_ecu()
    result, failed = {}, []
    for r in ecu.requests.values():
        if _kind(r) != "read" or _service(r) in {"10", "3E"}:
            continue
        raw, v = _read_raw(r)
        if raw is None:
            failed.append(r.name)
        else:
            result[r.name] = {"raw": " ".join(raw), "values": v}
    if not result:
        raise Refus("Aucune lecture n'a répondu : sauvegarde vide, vérifie la liaison.")
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    f = BACKUP_DIR / f"{state['ecu_name']}_{dt.datetime.now():%Y%m%d_%H%M%S}.json"
    payload = {"ecu": state["ecu_name"], "addr": state["ecu_addr"], "date": dt.datetime.now().isoformat(),
               "reads": result, "failed": failed}
    f.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    state["backup_file"], state["backup"] = str(f), payload
    _log({"event": "backup", "file": str(f), "ok": len(result), "failed": len(failed)})
    return {"backup": str(f), "ok": len(result), "failed": failed}


@mcp.tool()
@quiet
def link_test(request_name: str = "") -> dict:
    """Fait LINK_TEST_READS lectures consécutives ; il faut 100 % de réponses identiques.
    Sans argument : utilise la première lecture qui a répondu dans la sauvegarde."""
    _need_elm()
    ecu = _need_ecu()
    if not request_name:
        if not state["backup"]:
            raise Refus("Fais backup_all_reads() d'abord ou précise une requête.")
        request_name = next(iter(state["backup"]["reads"]))
    req = ecu.get_request(request_name)
    if req is None:
        raise Refus(f"Requête inconnue : {request_name}")
    first, errors = None, 0
    for _ in range(LINK_TEST_READS):
        raw, _v = _read_raw(req)
        if raw is None:
            errors += 1
        elif first is None:
            first = raw
        elif len(raw) != len(first):
            errors += 1          # trame tronquée / mal reçue
    state["link_ok"] = errors == 0 and first is not None
    _log({"event": "link_test", "request": req.name, "errors": errors})
    return {"request": req.name, "reads": LINK_TEST_READS, "errors": errors, "link_ok": state["link_ok"]}


# ----------------------------------------------------------------------------- outils : écriture

@mcp.tool()
@quiet
def describe_write(request_name: str) -> dict:
    """Détaille une écriture : champs, choix possibles, valeur actuelle, et si elle est autorisée."""
    _need_elm()
    ecu = _need_ecu()
    req = ecu.get_request(request_name)
    if req is None or _kind(req) != "write":
        raise Refus(f"'{request_name}' n'est pas une écriture de configuration.")
    blocked_by = None
    try:
        _write_guards(ecu, req)
    except Refus as e:
        blocked_by = str(e)
    try:
        rreq, _h = _twin_read(ecu, req)
        _raw, current = _read_raw(rreq)
        twin = rreq.name
    except Refus as e:
        current, twin, blocked_by = {}, None, blocked_by or str(e)
    fields = {}
    for name in req.sendbyte_dataitems:
        d = ecu.data.get(name)
        fields[name] = {
            "current": (current or {}).get(name),
            "choices": list(d.items) if d and d.items else None,
            "unit": d.unit if d else "",
            "comment": ((d.comment or d.description) or "")[:200] if d else "",
        }
    return {"request": req.name, "twin_read": twin, "fields": fields,
            "write_possible": blocked_by is None, "blocked_by": blocked_by}


@mcp.tool()
@quiet
def prepare_write(request_name: str, field: str, value: str) -> dict:
    """Prépare la modification d'UN champ SANS rien envoyer. Exécute tous les contrôles.
    Renvoie un jeton (120 s) et le diff à montrer à l'utilisateur."""
    _need_elm()
    ecu = _need_ecu()
    wreq = ecu.get_request(request_name)
    if wreq is None:
        raise Refus(f"Requête inconnue : {request_name}")
    _write_guards(ecu, wreq)
    v = _check_voltage()
    rreq, hlen = _twin_read(ecu, wreq)
    built = _build_frame(ecu, wreq, rreq, hlen, {field: value})
    token = secrets.token_hex(4)
    state["pending"] = {"token": token, "t": time.time(), "req": wreq.name, "twin": rreq.name,
                        "hlen": hlen, "ecu": state["ecu_name"], **built}
    _log({"event": "prepare", "request": wreq.name, "frame": built["frame"], "diff": built["diff"]})
    return {"token": token, "request": wreq.name, "frame": built["frame"], "diff": built["diff"],
            "voltage_V": v, "expires_in_s": TOKEN_TTL,
            "note": "Rien n'a été envoyé. commit_write(token) seulement après le OUI explicite de l'utilisateur."}


@mcp.tool()
@quiet
def prepare_restore(request_name: str) -> dict:
    """Prépare la remise de TOUS les champs d'une écriture aux valeurs de la sauvegarde.
    Mêmes contrôles que prepare_write (multi-champs autorisé car état connu)."""
    _need_elm()
    ecu = _need_ecu()
    wreq = ecu.get_request(request_name)
    if wreq is None:
        raise Refus(f"Requête inconnue : {request_name}")
    _write_guards(ecu, wreq)
    v = _check_voltage()
    rreq, hlen = _twin_read(ecu, wreq)
    saved = state["backup"]["reads"].get(rreq.name)
    if not saved:
        raise Refus(f"'{rreq.name}' absent de la sauvegarde.")
    _raw, current = _read_raw(rreq)
    changes = {n: saved["values"][n] for n in wreq.sendbyte_dataitems
               if current and saved["values"].get(n) != current.get(n)}
    if not changes:
        raise Refus("Déjà identique à la sauvegarde.")
    built = _build_frame(ecu, wreq, rreq, hlen, changes, allow_multi=True)
    token = secrets.token_hex(4)
    state["pending"] = {"token": token, "t": time.time(), "req": wreq.name, "twin": rreq.name,
                        "hlen": hlen, "ecu": state["ecu_name"], **built}
    _log({"event": "prepare_restore", "request": wreq.name, "frame": built["frame"], "diff": built["diff"]})
    return {"token": token, "request": wreq.name, "frame": built["frame"], "diff": built["diff"],
            "voltage_V": v, "expires_in_s": TOKEN_TTL}


@mcp.tool()
@quiet
def commit_write(token: str) -> dict:
    """Envoie l'écriture préparée. À n'appeler qu'après le OUI explicite de l'utilisateur.
    Recontrôle tension + contenu ECU, envoie UNE fois, relit et compare."""
    _need_elm()
    ecu = _need_ecu()
    p, state["pending"] = state["pending"], None          # jeton à usage unique
    if not p or p["token"] != token:
        raise Refus("Jeton inconnu ou déjà utilisé : refais prepare_write().")
    if time.time() - p["t"] > TOKEN_TTL:
        raise Refus("Jeton expiré : refais prepare_write().")
    if p["ecu"] != state["ecu_name"]:
        raise Refus("Le calculateur ouvert a changé depuis la préparation.")
    wreq, rreq = ecu.get_request(p["req"]), ecu.get_request(p["twin"])
    _write_guards(ecu, wreq)
    _check_voltage()
    raw_now, _v = _read_raw(rreq)
    if raw_now != p["raw_before"]:
        raise Refus("Le contenu du calculateur a changé depuis la préparation : abandon.")

    _log({"event": "send", "request": p["req"], "frame": p["frame"]})
    rsp = _raw_request(p["frame"]) if not options.simulation_mode else _sim_write(p)
    _log({"event": "response", "request": p["req"], "response": _hex(rsp)})

    positive = _positive(rsp, _service(wreq))
    raw_after, after = _read_raw(rreq)                    # relecture, jamais de renvoi
    mismatch = []
    if after is not None:
        for n, want in p["wanted"].items():
            if str(after.get(n)) != str(want):
                mismatch.append({"field": n, "wanted": want, "read": after.get(n)})
    verified = positive and after is not None and not mismatch
    _log({"event": "verify", "request": p["req"], "verified": verified, "mismatch": mismatch})

    result = {"sent": p["frame"], "response": " ".join(_bytes(rsp)), "positive_response": positive,
              "verified": verified, "diff": p["diff"], "mismatch": mismatch}
    if not positive:
        b = _bytes(rsp)
        result["nrc"] = b[2] if len(b) >= 3 and b[0] == "7F" else None
        result["advice"] = ("Écriture refusée ou sans réponse. Ne PAS renvoyer en boucle : "
                            "relire, couper le contact 1 min, puis réessayer une seule fois si besoin.")
    elif not verified:
        result["advice"] = "Valeur relue différente : utiliser prepare_restore() pour revenir à la sauvegarde."
    else:
        result["advice"] = ("OK. Pour que l'UCH prenne la config : couper le contact, verrouiller, "
                            "attendre ~1 min, puis tester la fonction.")
    return result


def _sim_write(p) -> str:
    """Simulation : la 'mémoire' de la lecture jumelle prend les octets écrits."""
    if os.environ.get("DDT_MCP_SIM_WRITE_FAIL") == "1":
        return "7F " + _bytes(p["frame"])[0] + " 22"
    hlen, fb = p["hlen"], _bytes(p["frame"])
    twin = state["ecu"].get_request(p["twin"])
    key = _hex(twin.sentbytes)
    old = _bytes(state["sim_memory"][key])
    new = old[:hlen] + fb[hlen:] + old[len(fb):]
    if os.environ.get("DDT_MCP_SIM_WRITE_IGNORED") != "1":
        state["sim_memory"][key] = " ".join(new)
    return "%02X" % (int(fb[0], 16) + 0x40) + " " + " ".join(fb[1:hlen])


def main():
    # DDT4ALL charge ecu.zip / ecus/ / json/ en chemins relatifs
    os.chdir(DDT_HOME)
    mcp.run()


if __name__ == "__main__":
    main()
