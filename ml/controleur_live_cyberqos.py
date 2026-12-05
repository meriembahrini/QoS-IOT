#!/usr/bin/env python3
"""CyberQoS Twin : controleur live en shadow ou avec adaptation HTB."""
import argparse
import csv
import math
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent / "results" / "ml"
IFACE = "s1-eth7"                # sens IoT vers serveur
CAPACITE = 10.0                 # Mb/s
REQUISES = {"timestamp_utc", "repetition", "debit_offert_switch_mbps",
            "debit_aller_mbps", "utilisation_aller_pct", "utilisation_retour_pct",
            "backlog_aller_paquets", "debit_camera1_mbps",
            "debit_camera2_mbps", "debit_backup_mbps"}


def tc(*args):
    p = subprocess.run(["tc", *args], text=True, capture_output=True)
    if p.returncode:
        raise RuntimeError("tc : " + p.stderr.strip())
    return p.stdout


def verifier_qos():
    s = tc("class", "show", "dev", IFACE)
    ids = set(re.findall(r"^class htb\s+(\S+)", s, re.M))
    if not {"5:1", "5:10", "5:20", "5:30", "5:40"} <= ids:
        raise RuntimeError("Activer d'abord qos_statique.py apply")


def changer(activer):
    # CRITIQUE 5:10 et DEFAULT 5:40 restent INCHANGES.
    for ident, debit, plafond, prio in (
        ("20", "5mbit", "7mbit" if activer else "10mbit", "1"),
        ("30", "2mbit" if activer else "4mbit",
         "3mbit" if activer else "10mbit", "2"),
    ):
        tc("class", "change", "dev", IFACE, "parent", "5:1",
           "classid", "5:" + ident, "htb", "rate", debit,
           "ceil", plafond, "prio", prio, "quantum", "1514",
           "burst", "15k", "cburst", "1600")


def lire_csv(p):
    with p.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or not REQUISES <= set(reader.fieldnames):
            return []
        return [r for r in reader if r.get("timestamp_utc")]


def source_mesures(rep, debut):
    candidats = []
    for p in BASE.rglob("*.csv"):
        if "metri" not in p.name.lower() or p.stat().st_mtime < debut - 2:
            continue
        try:
            lignes = lire_csv(p)
            if lignes and str(lignes[-1]["repetition"]) == str(rep):
                candidats.append((p.stat().st_mtime, p))
        except (OSError, ValueError):
            pass
    return max(candidats)[1] if candidats else None


def perte_netem_cumulee():
    blocs = re.split(r"(?=^qdisc\s)", tc("-s", "qdisc", "show", "dev", IFACE), flags=re.M)
    valeurs = []
    for bloc in blocs:
        if bloc.startswith("qdisc netem "):
            m = re.search(r"\bdropped\s+(\d+)", bloc)
            if m:
                valeurs.append(int(m.group(1)))
    if not valeurs:
        raise RuntimeError("Compteurs netem introuvables")
    return sum(valeurs)


def features(lignes, pertes):
    r = lignes[-1]
    if len(lignes) < 3:
        raise ValueError("Historique insuffisant")
    hist = lignes[-3:]
    t0 = datetime.fromisoformat(hist[0]["timestamp_utc"])
    t = datetime.fromisoformat(hist[-1]["timestamp_utc"])
    dt = (t - t0).total_seconds()
    if not 0 < dt <= 4:
        raise ValueError("Historique trop ancien")
    def n(row, cle):
        v = float(row[cle])
        if not math.isfinite(v):
            raise ValueError("Valeur non finie : " + cle)
        return v
    debits = [n(x, "debit_offert_switch_mbps") for x in hist]
    return {
        "ratio_offert_capacite": debits[-1] / CAPACITE,
        "utilisation_aller_pct": n(r, "utilisation_aller_pct"),
        "debit_lien_mbps": n(r, "debit_aller_mbps"),
        "debit_offert_moyen_3s": sum(debits) / 3,
        "pente_offert_mbps_s": (debits[-1] - debits[0]) / dt,
        "backlog_aller_paquets": n(r, "backlog_aller_paquets"),
        "pertes_netem_aller_intervalle": pertes,
        "debit_video_mbps": n(r, "debit_camera1_mbps") + n(r, "debit_camera2_mbps"),
        "debit_backup_mbps": n(r, "debit_backup_mbps"),
        "utilisation_retour_pct": n(r, "utilisation_retour_pct"),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", required=True, choices=["statique", "regle", "ia"])
    ap.add_argument("--repetition", type=int, required=True)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--duree", type=int, default=240)
    ap.add_argument("--apply", action="store_true", help="Autorise la modification HTB")
    a = ap.parse_args()
    if a.repetition < 5 or a.duree < 1:
        ap.error("Repetition >=5 et duree positive")
    verifier_qos()
    modele = None
    if a.mode == "ia":
        import joblib
        import numpy as np
        p = (BASE / "modeles" /
             f"random_forest_qos_statique_v1_aligne_cv_seed{a.seed}.joblib")
        modele = joblib.load(p)  # Fichier genere localement par ton projet uniquement
    if a.apply and a.mode == "statique":
        ap.error("Le controleur statique n'applique aucun changement")
    dossier = BASE / "controleur"
    dossier.mkdir(parents=True, exist_ok=True)
    journal = dossier / (f"live_{a.mode}_r{a.repetition}_"
                         f"{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv")
    debut = time.time()
    derniere_ligne = None
    derniere_arrivee = None
    dernier_risque = debut
    activation = debut
    actif = False
    print(f"MODE={a.mode} / {'APPLY' if a.apply else 'SHADOW'}")
    print("Demarre ensuite scenario_rampes.py dans mininet> ...")
    print("Journal :", journal, flush=True)
    try:
        with journal.open("w", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            w.writerow(["timestamp_utc", "mode", "offert_mbps", "probabilite_ia",
                        "seuil", "risque", "restriction", "action"])
            while time.time() - debut < a.duree:
                source = source_mesures(a.repetition, debut)
                lignes = lire_csv(source) if source else []
                if not lignes or lignes[-1]["timestamp_utc"] == derniere_ligne:
                    if derniere_arrivee and time.time() - derniere_arrivee > 8:
                        print("Collecte terminee ou bloquee : arret de securite")
                        break
                    time.sleep(0.5)
                    continue
                r = lignes[-1]
                stamp = r["timestamp_utc"]
                age = (datetime.now(timezone.utc) -
                       datetime.fromisoformat(stamp).astimezone(timezone.utc)).total_seconds()
                if abs(age) > 8:
                    time.sleep(0.5)
                    continue
                derniere_ligne = stamp
                derniere_arrivee = time.time()
                action, proba, seuil = "aucune", "", ""
                try:
                    if a.mode == "statique":
                        risque = False
                    elif a.mode == "regle":
                        seuil = 0.95
                        risque = float(r["debit_offert_switch_mbps"]) / CAPACITE >= seuil
                    else:
                        pertes = int(r["pertes_aller_intervalle"])
                        x = features(lignes, pertes)
                        matrice = np.array([[x[n] for n in modele["features"]]], dtype=float)
                        proba = float(modele["modele"].predict_proba(matrice)[0, 1])
                        seuil = float(modele["seuil"])
                        risque = proba >= seuil
                except (ValueError, KeyError) as exc:
                    print("Mesure non exploitable (aucune action) :", exc)
                    continue
                maintenant = time.time()
                if risque:
                    dernier_risque = maintenant
                if a.mode != "statique":
                    if risque and not actif:
                        actif = True
                        activation = maintenant
                        action = "restreindre"
                        if a.apply:
                            changer(True)
                    elif (actif and maintenant - activation >= 5
                          and maintenant - dernier_risque >= 4):
                        actif = False
                        action = "restaurer"
                        if a.apply:
                            changer(False)
                w.writerow([stamp, a.mode, r["debit_offert_switch_mbps"],
                            proba, seuil, int(risque), int(actif), action])
                f.flush()
                print(f"{stamp} | risque={int(risque)} | restriction={int(actif)} | {action}", flush=True)
                time.sleep(0.25)
    except KeyboardInterrupt:
        print("Interruption par l'utilisateur")
    finally:
        if a.apply:
            try:
                changer(False)
                print("HTB restaure")
            except Exception as exc:
                print("ATTENTION : restaurer HTB manuellement :", exc)
        print("Journal :", journal)


if __name__ == "__main__":
    main()
