import csv
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import joblib

from construire_dataset import traiter_experience

base = Path(__file__).resolve().parent.parent / "results" / "ml"
dossier = base / "experiences" / (
    "profil2_rampe_sans_congestion_variee_qos_statique_r27_20261125_002714"
)
journal = base / "controleur" / "live_ia_r27_20261125_002708.csv"
chemin_modele = base / "modeles" / (
    "random_forest_qos_statique_v1_aligne_cv_seed42.joblib"
)

modele = joblib.load(chemin_modele)
config = SimpleNamespace(**modele["configuration"])
config.mode = "qos_statique"
resultat = traiter_experience(dossier, config)
if resultat is None:
    raise SystemExit(f"Impossible de reconstruire les mesures de {dossier}")

mesures, episodes = resultat
with journal.open(newline="", encoding="utf-8") as source:
    decisions = list(csv.DictReader(source))

cible = modele["cible"]
verites = {
    datetime.fromisoformat(mesure["timestamp_utc"]): int(mesure[cible])
    for mesure in mesures
}

comptes = Counter()
alertes = []
for decision in decisions:
    instant = datetime.fromisoformat(decision["timestamp_utc"])
    if instant not in verites:
        comptes["hors"] += 1
        continue

    risque = int(decision["risque"])
    comptes[verites[instant], risque] += 1
    if risque == 1:
        alertes.append((instant, decision))

horizon = timedelta(seconds=int(modele["horizon_s"]))
rapport = [
    "R27 — Prédictions IA en direct, mode SHADOW",
    f"Expérience : {dossier.name}",
    f"Journal : {journal.name}",
    f"Modèle : {chemin_modele.name}",
    f"Horizon de prédiction : {horizon.total_seconds():g} s",
    "Les actions HTB sont simulées.",
    "",
    f"Décisions journalisées : {len(decisions)}",
    f"Décisions évaluables : {len(decisions) - comptes['hors']}",
    f"Décisions hors évaluation : {comptes['hors']}",
    f"TP={comptes[1, 1]} | FP={comptes[0, 1]} | "
    f"FN={comptes[1, 0]} | TN={comptes[0, 0]}",
    f"Épisodes de surcharge mesurés : {len(episodes)}",
]

detectes = 0
for numero, episode in enumerate(episodes, 1):
    debut = datetime.fromisoformat(episode["debut_utc"])
    rapport.extend(["", f"Épisode {numero}", f"Début : {debut.isoformat()}"])
    proches = [a for a in alertes if debut - horizon <= a[0] < debut]
    if not proches:
        rapport.append("Aucune alerte évaluable avant le début dans l'horizon.")
        continue

    detectes += 1
    instant, decision = min(proches, key=lambda alerte: alerte[0])
    rapport.extend([
        f"Première alerte évaluable : {instant.isoformat()}",
        f"Avance : {(debut - instant).total_seconds():.2f} s",
        f"Débit offert : {decision['offert_mbps']} Mbit/s",
        f"Score IA : {float(decision['probabilite_ia']):.3f}",
        f"Seuil : {decision['seuil']}",
        f"Risque : {decision['risque']} | Restriction simulée : "
        f"{decision['restriction']} | Action : {decision['action']}",
    ])

rapport.extend(["", f"Épisodes anticipés : {detectes}/{len(episodes)}"])
if sum(comptes[attendu, risque] for attendu in (0, 1) for risque in (0, 1)) == 0:
    raise SystemExit("Aucune décision associée à une mesure évaluable.")

rapport.extend(["", "Fausses alertes évaluables (UTC)"])
if comptes[0, 1] == 0:
    rapport.append("Aucune fausse alerte parmi les décisions évaluables.")
else:
    for instant, decision in alertes:
        if verites[instant] != 0:
            continue
        rapport.append(
            f"{instant.isoformat()} | débit offert={decision['offert_mbps']} Mbit/s"
            f" | score={float(decision['probabilite_ia']):.3f}"
            f" | seuil={decision['seuil']}"
            f" | restriction simulée={decision['restriction']}"
            f" | action={decision['action']}"
        )

sortie = base / "evaluations" / "preuve_r27_shadow.txt"
sortie.parent.mkdir(parents=True, exist_ok=True)
contenu = "\n".join(rapport) + "\n"
sortie.write_text(contenu, encoding="utf-8")
print(contenu, end="")
print(f"\nRapport enregistré : {sortie}")
