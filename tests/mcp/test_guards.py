"""Tests des garde-fous du serveur MCP (mode simulation, aucun matériel)."""
import copy
import json

import pytest

pytest.importorskip("mcp")

import ddt4all.options as options  # noqa: E402
import ddt4all_mcp.server as m  # noqa: E402

# Faux UCH : 1 octet de config = Accueil (bit 7), Condam (bit 6), Tempo_LV (bits 5..0)
FIELDS = {
    "CF_Accueil": {"firstbyte": 3, "bitoffset": 0},
    "CF_Condam": {"firstbyte": 3, "bitoffset": 1},
    "Tempo_LV": {"firstbyte": 3, "bitoffset": 2},
}
BASE_ECU = {
    "obd": {"protocol": "CAN", "send_id": "745", "recv_id": "765", "funcaddr": "26"},
    "endian": "Big", "ecuname": "FAKE UCH", "devices": [],
    "requests": [
        {"name": "Start Diagnostic Session", "sentbytes": "10C0", "replybytes": "50C0"},
        {"name": "Lecture configuration", "sentbytes": "2101", "replybytes": "6101A5",
         "receivebyte_dataitems": FIELDS},
        {"name": "Ecriture configuration", "sentbytes": "3B0100", "replybytes": "7B01",
         "sendbyte_dataitems": FIELDS},
        {"name": "Ecriture VIN", "sentbytes": "3B8100", "replybytes": "7B81",
         "sendbyte_dataitems": {"CF_Accueil": {"firstbyte": 3, "bitoffset": 0}}},
        {"name": "Ecriture orpheline", "sentbytes": "3B0200", "replybytes": "7B02",
         "sendbyte_dataitems": {"CF_Accueil": {"firstbyte": 3, "bitoffset": 0}}},
        {"name": "SR_RESERVED VSC 1", "sentbytes": "31FF", "replybytes": "71FF"},
    ],
    "data": {
        "CF_Accueil": {"bitscount": 1, "lists": {"0": "Sans", "1": "Avec"}},
        "CF_Condam": {"bitscount": 1, "lists": {"0": "Sans", "1": "Avec"}},
        "Tempo_LV": {"bitscount": 6, "scaled": True, "step": 1, "unit": "s"},
    },
}


def write_ecu(folder, name, ecu):
    p = folder / f"{name}.json"
    p.write_text(json.dumps(ecu), encoding="utf-8")
    return str(p)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(options, "simulation_mode", True)
    monkeypatch.setattr(m, "DDT_HOME", tmp_path)
    monkeypatch.setattr(m, "BACKUP_DIR", tmp_path / "backups")
    monkeypatch.setattr(m, "JOURNAL", tmp_path / "backups" / "journal.jsonl")
    monkeypatch.setattr(m, "ALLOW_WRITE", True)
    monkeypatch.setattr(m, "WRITE_ADDRS", {"26"})
    monkeypatch.setenv("DDT_MCP_SIM_VOLTAGE", "12.6")
    for k in ("DDT_MCP_SIM_WRITE_FAIL", "DDT_MCP_SIM_WRITE_IGNORED"):
        monkeypatch.delenv(k, raising=False)
    return tmp_path


def ready(env, ecu=None, name="UCH"):
    """Connexion + scan + ouverture + sauvegarde + test de liaison."""
    f = write_ecu(env, name, ecu or BASE_ECU)
    m.connect("SIM")
    m.scan_ecus()
    assert "error" not in m.open_ecu(f)
    assert "backup" in m.backup_all_reads()
    assert m.link_test()["link_ok"]
    return f


def journal(env):
    p = env / "backups" / "journal.jsonl"
    return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines()]


# ------------------------------------------------------------------ chemin nominal

def test_happy_path_only_target_bit_changes(env):
    ready(env)
    r = m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")
    assert r["frame"] == "3B 01 25"                    # A5 -> 25 : seul le bit 7 change
    assert r["diff"] == [{"field": "CF_Accueil", "from": "Avec", "to": "Sans"}]
    c = m.commit_write(r["token"])
    assert c["positive_response"] and c["verified"] and not c["mismatch"]
    assert m.read("Lecture configuration")["values"] == {
        "CF_Accueil": "Sans", "CF_Condam": "Sans", "Tempo_LV": "37"}
    events = [e["event"] for e in journal(env)]
    assert events.count("send") == 1 and "verify" in events


def test_restore_from_backup(env):
    ready(env)
    t = m.prepare_write("Ecriture configuration", "Tempo_LV", "10")["token"]
    assert m.commit_write(t)["verified"]
    r = m.prepare_restore("Ecriture configuration")
    assert r["frame"] == "3B 01 A5"
    assert m.commit_write(r["token"])["verified"]
    assert "refused" in m.prepare_restore("Ecriture configuration")   # déjà identique


# ------------------------------------------------------------------ conditions préalables

def test_write_disabled_by_default(env, monkeypatch):
    ready(env)
    monkeypatch.setattr(m, "ALLOW_WRITE", False)
    assert "désactivée" in m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")["refused"]


def test_requires_exact_identification(env):
    f = write_ecu(env, "UCH_APPROX", BASE_ECU)
    m.connect("SIM")
    m.scan_ecus()
    m.open_ecu(f)
    m.backup_all_reads()
    m.link_test()
    assert "EXACTEMENT" in m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")["refused"]


def test_ecu_not_whitelisted(env):
    ecu = copy.deepcopy(BASE_ECU)
    ecu["obd"]["funcaddr"] = "7A"   # injection
    ready(env, ecu, "INJ")
    assert "liste blanche" in m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")["refused"]


def test_requires_backup_and_link_test(env):
    f = write_ecu(env, "UCH", BASE_ECU)
    m.connect("SIM")
    m.scan_ecus()
    m.open_ecu(f)
    assert "sauvegarde" in m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")["refused"]
    m.backup_all_reads()
    assert "liaison" in m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")["refused"]


@pytest.mark.parametrize("volts", ["11.9", "15.2"])
def test_voltage_out_of_range(env, monkeypatch, volts):
    ready(env)
    monkeypatch.setenv("DDT_MCP_SIM_VOLTAGE", volts)
    assert "Tension" in m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")["refused"]


def test_voltage_drop_between_prepare_and_commit(env, monkeypatch):
    ready(env)
    t = m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")["token"]
    monkeypatch.setenv("DDT_MCP_SIM_VOLTAGE", "11.8")
    assert "Tension" in m.commit_write(t)["refused"]
    assert m.read("Lecture configuration")["values"]["CF_Accueil"] == "Avec"


# ------------------------------------------------------------------ requêtes interdites

def test_never_services_blocked(env):
    ready(env)
    assert "refused" in m.prepare_write("SR_RESERVED VSC 1", "x", "1")
    assert "refused" in m.read("SR_RESERVED VSC 1")


def test_denylisted_request_name(env):
    ready(env)
    assert "liste noire" in m.prepare_write("Ecriture VIN", "CF_Accueil", "Sans")["refused"]


def test_denylisted_field_name(env):
    ecu = copy.deepcopy(BASE_ECU)
    ecu["data"]["VIN_Code"] = {"bitscount": 1}
    ecu["requests"][2]["sendbyte_dataitems"]["VIN_Code"] = {"firstbyte": 3, "bitoffset": 0}
    ready(env, ecu)
    assert "sensibles" in m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")["refused"]


def test_no_twin_read(env):
    ready(env)
    assert "jumelle" in m.prepare_write("Ecriture orpheline", "CF_Accueil", "Sans")["refused"]


# ------------------------------------------------------------------ contenu de la trame

def test_definition_mismatch_would_overwrite_other_bits(env):
    """L'écriture ne couvre que 2 bits : la trame neutre (A5 -> 80) ne correspond pas
    aux octets lus -> on écraserait Tempo_LV. Doit être refusé."""
    ecu = copy.deepcopy(BASE_ECU)
    ecu["requests"][2]["sendbyte_dataitems"] = {k: FIELDS[k] for k in ("CF_Accueil", "CF_Condam")}
    ready(env, ecu)
    assert "ne correspond pas" in m.prepare_write("Ecriture configuration", "CF_Condam", "Avec")["refused"]


@pytest.mark.parametrize("field,value", [("CF_Accueil", "Peut-être"), ("Tempo_LV", "abc"),
                                         ("Tempo_LV", "999"), ("Inconnu", "1")])
def test_invalid_values(env, field, value):
    ready(env)
    assert "refused" in m.prepare_write("Ecriture configuration", field, value)


def test_same_value_refused(env):
    ready(env)
    assert "refused" in m.prepare_write("Ecriture configuration", "CF_Accueil", "Avec")


# ------------------------------------------------------------------ jeton / envoi

def test_token_single_use_and_expiry(env, monkeypatch):
    ready(env)
    t = m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")["token"]
    assert "refused" in m.commit_write("deadbeef")          # mauvais jeton -> annule aussi le bon
    assert "refused" in m.commit_write(t)
    t = m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")["token"]
    real = m.time.time
    monkeypatch.setattr(m.time, "time", lambda: real() + 500)
    assert "expiré" in m.commit_write(t)["refused"]


def test_ecu_changed_between_prepare_and_commit(env):
    ready(env)
    t = m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")["token"]
    m.state["sim_memory"]["2101"] = "61 01 A4"
    assert "changé" in m.commit_write(t)["refused"]


def test_negative_response_no_retry(env, monkeypatch):
    ready(env)
    t = m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")["token"]
    monkeypatch.setenv("DDT_MCP_SIM_WRITE_FAIL", "1")
    c = m.commit_write(t)
    assert not c["positive_response"] and c["nrc"] == "22"
    assert [e["event"] for e in journal(env)].count("send") == 1


def test_write_ignored_detected(env, monkeypatch):
    ready(env)
    t = m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")["token"]
    monkeypatch.setenv("DDT_MCP_SIM_WRITE_IGNORED", "1")
    c = m.commit_write(t)
    assert c["positive_response"] and not c["verified"]
    assert c["mismatch"][0]["field"] == "CF_Accueil"


@pytest.mark.parametrize("junk", ["NO DATA", "CAN ERROR", "BUFFER FULL", "?", "", "SEARCHING...61 01 A5"])
def test_elm_error_text_never_parsed_as_bytes(env, junk):
    ready(env)
    m.state["sim_memory"]["2101"] = junk
    assert "error" in m.read("Lecture configuration")
    assert "refused" in m.prepare_write("Ecriture configuration", "CF_Accueil", "Sans")
