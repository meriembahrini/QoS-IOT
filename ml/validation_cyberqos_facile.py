
"""Validation des IA V1 et V2 sur R21 a R25."""
import csv
import json
from pathlib import Path
from types import SimpleNamespace
from datetime import datetime, timedelta

import joblib
import numpy as np

from construire_dataset import traiter_experience
from construire_dataset_v2 import ajouter_features

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "results" / "ml"
SEED = 42


def lire_csv(chemin):
    with open(chemin, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def scores(verites, predictions):
    tp = sum(v == 1 and p == 1 for v, p in zip(verites, predictions))
    fp = sum(v == 0 and p == 1 for v, p in zip(verites, predictions))
    fn = sum(v == 1 and p == 0 for v, p in zip(verites, predictions))
    tn = sum(v == 0 and p == 0 for v, p in zip(verites, predictions))

    precision = tp / (tp + fp) if tp + fp else 0
    rappel = tp / (tp + fn) if tp + fn else 0

    return tp, fp, fn, tn, precision, rappel


def compter_episodes(lignes, evenements, predictions, horizon):
    alertes = {}

    for ligne, pred in zip(lignes, predictions):
        if pred == 1:
            exp = ligne["experience"]
            t = datetime.fromisoformat(ligne["timestamp_utc"])
            alertes.setdefault(exp, []).append(t)

    detectes = 0

    for evenement in evenements:
        debut = datetime.fromisoformat(evenement["debut_utc"])
        minimum = debut - timedelta(seconds=horizon)

        instants = alertes.get(evenement["experience"], [])

        if any(minimum <= t < debut for t in instants):
            detectes += 1

    return detectes


def main():
    modeles = {}

    for version in ("v1_aligne", "v2"):
        fichier = BASE / "modeles" / (
            f"random_forest_qos_statique_{version}"
            f"_cv_seed{SEED}.joblib"
        )

        modeles[version] = joblib.load(fichier)

    v1 = modeles["v1_aligne"]
    v2 = modeles["v2"]

    if v1["cible"] != v2["cible"]:
        raise RuntimeError("Les cibles V1 et V2 sont differentes")

    cible = v1["cible"]

    config = SimpleNamespace(**v1["configuration"])
    config.mode = "qos_statique"

    couverture = float(
        v2["configuration"].get(
            "historique_10s_couverture_min_s", 9.0
        )
    )

    anciens = {
        r["experience"]
        for r in lire_csv(
            BASE / "dataset_prevention_qos_statique_v1_aligne.csv"
        )
    }

    lignes = []
    evenements = []

    print("===== NOUVELLES EXPERIENCES =====")

    for repetition in range(21, 26):
        dossiers = [
            d for d in (BASE / "experiences").glob(
                f"*_r{repetition}_*"
            )
            if d.is_dir()
        ]

        if len(dossiers) != 1:
            raise RuntimeError(
                f"R{repetition}: attendu 1 dossier, trouve {len(dossiers)}"
            )

        dossier = dossiers[0]

        if dossier.name in anciens:
            raise RuntimeError(
                "Experience deja utilisee pour l'entrainement"
            )

        resultat = traiter_experience(dossier, config)

        if resultat is None:
            raise RuntimeError(
                f"Impossible de traiter R{repetition}"
            )

        lignes_v1, episodes = resultat

        nouvelles, exclues = ajouter_features(
            lignes_v1,
            dossier,
            couverture,
            float(config.trou_max_s)
        )

        if not nouvelles:
            raise RuntimeError(
                f"Aucune observation valide pour R{repetition}"
            )

        lignes.extend(nouvelles)
        evenements.extend(episodes)

        nb_positifs = sum(
            int(r[cible]) for r in nouvelles
        )

        print(
            f"R{repetition}: {len(nouvelles)} observations, "
            f"{nb_positifs} positives, "
            f"{len(episodes)} episodes, "
            f"{exclues} exclues"
        )

    verites = [int(r[cible]) for r in lignes]

    predictions = {}

    for nom, modele in (
        ("IA V1", v1),
        ("IA V2", v2)
    ):
        X = np.array([
            [float(r[feature]) for feature in modele["features"]]
            for r in lignes
        ])

        if not np.isfinite(X).all():
            raise RuntimeError("Mesures non numeriques")

        probabilites = modele["modele"].predict_proba(X)[:, 1]

        predictions[nom] = (
            probabilites >= float(modele["seuil"])
        ).astype(int).tolist()

    ratios = [
        float(r["ratio_offert_capacite"])
        for r in lignes
    ]

    predictions["Regle 95%"] = [
        int(r >= 0.95) for r in ratios
    ]

    predictions["Regle 85%"] = [
        int(r >= 0.85) for r in ratios
    ]

    print("\n===== TEST EXTERNE R21-R25 =====")
    print("Observations :", len(lignes))
    print("Positifs :", sum(verites))
    print("Episodes :", len(evenements))

    rapport = {}

    for nom, pred in predictions.items():
        tp, fp, fn, tn, precision, rappel = scores(
            verites, pred
        )

        detectes = compter_episodes(
            lignes,
            evenements,
            pred,
            int(v1["horizon_s"])
        )

        print(
            f"\n{nom}\n"
            f"TP={tp} FP={fp} FN={fn} TN={tn}\n"
            f"Precision={precision:.3f} "
            f"Rappel={rappel:.3f}\n"
            f"Episodes detectes={detectes}/{len(evenements)}"
        )

        rapport[nom] = {
            "TP": tp,
            "FP": fp,
            "FN": fn,
            "TN": tn,
            "precision": precision,
            "rappel": rappel,
            "episodes_detectes": detectes
        }

    sortie = (
        BASE / "evaluations" /
        "validation_externe_r21_r25.json"
    )

    sortie.parent.mkdir(parents=True, exist_ok=True)

    sortie.write_text(
        json.dumps(
            rapport,
            indent=2,
            ensure_ascii=False
        ),
        encoding="utf-8"
    )

    print("\nResultats sauvegardes :", sortie)


if __name__ == "__main__":
    main()
