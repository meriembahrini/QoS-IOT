
#!/usr/bin/env python3
"""CyberQoS Twin : deux tests IA et deux scenarios de demonstration."""

import csv
import json
import random
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from statistics import mean

import numpy as np
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import fbeta_score

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "results" / "ml"

SEEDS = [42, 43]
N_ARBRES = 150
SEUILS = np.arange(0.05, 0.951, 0.05)


def lire_csv(chemin):
    with open(chemin, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def construire_folds(lignes, y, k, seed):
    groupes = defaultdict(list)

    for ligne, classe in zip(lignes, y):
        groupes[ligne["experience"]].append(int(classe))

    positifs = sorted(
        nom for nom, valeurs in groupes.items()
        if any(valeurs)
    )

    negatifs = sorted(
        nom for nom, valeurs in groupes.items()
        if not any(valeurs)
    )

    if min(len(positifs), len(negatifs)) < k:
        raise RuntimeError(
            "Pas assez d'experiences positives ou negatives"
        )

    rng = random.Random(seed)
    rng.shuffle(positifs)
    rng.shuffle(negatifs)

    folds = [set() for _ in range(k)]

    for noms in (positifs, negatifs):
        for i, nom in enumerate(noms):
            folds[i % k].add(nom)

    return folds


def creer_modele(poids, seed):
    return RandomForestClassifier(
        n_estimators=N_ARBRES,
        max_depth=6,
        min_samples_leaf=3,
        class_weight=poids,
        random_state=seed,
        n_jobs=-1,
    )


def choisir_seuil(X, y, noms, poids, seed):
    mini_lignes = [
        {"experience": nom}
        for nom in noms
    ]

    folds = construire_folds(
        mini_lignes, y, 2, seed
    )

    proba = np.full(len(y), np.nan)
    noms = np.asarray(noms)

    for j, groupes_test in enumerate(folds):
        test = np.isin(noms, list(groupes_test))
        train = ~test

        rf = creer_modele(poids, seed + j + 1)
        rf.fit(X[train], y[train])

        proba[test] = rf.predict_proba(
            X[test]
        )[:, 1]

    if not np.isfinite(proba).all():
        raise RuntimeError(
            "Predictions internes manquantes"
        )

    return max(
        SEUILS,
        key=lambda seuil: (
            fbeta_score(
                y,
                proba >= seuil,
                beta=2,
                zero_division=0
            ),
            float(np.mean((proba >= seuil) == y)),
            seuil,
        )
    )


def scores(y, predictions):
    tp = int(((y == 1) & (predictions == 1)).sum())
    fp = int(((y == 0) & (predictions == 1)).sum())
    fn = int(((y == 1) & (predictions == 0)).sum())
    tn = int(((y == 0) & (predictions == 0)).sum())

    precision = tp / (tp + fp) if tp + fp else 0
    rappel = tp / (tp + fn) if tp + fn else 0

    f2 = (
        5 * precision * rappel
        / (4 * precision + rappel)
        if 4 * precision + rappel else 0
    )

    return {
        "TP": tp,
        "FP": fp,
        "FN": fn,
        "TN": tn,
        "precision": round(precision, 3),
        "rappel": round(rappel, 3),
        "F2": round(f2, 3),
    }


def validation(lignes, X, y, poids, seed, folds):
    noms = np.asarray([
        ligne["experience"]
        for ligne in lignes
    ])

    predictions = np.zeros(len(y), dtype=int)

    for j, groupes_test in enumerate(folds):
        test = np.isin(noms, list(groupes_test))
        train = ~test

        seuil = choisir_seuil(
            X[train],
            y[train],
            noms[train],
            poids,
            seed + j * 101
        )

        rf = creer_modele(
            poids,
            seed + (j + 1) * 1000
        )

        rf.fit(X[train], y[train])

        probabilites = rf.predict_proba(
            X[test]
        )[:, 1]

        predictions[test] = (
            probabilites >= seuil
        ).astype(int)

    return scores(y, predictions)


def bilan_scenario(lignes, titre, evenements):
    if not lignes:
        print("Scenario indisponible :", titre)
        return

    y = np.asarray([
        int(ligne["verite"])
        for ligne in lignes
    ])

    predictions = np.asarray([
        int(ligne["prediction_ia"])
        for ligne in lignes
    ])

    experience = lignes[0]["experience"]

    print("\n===== " + titre + " =====")
    print("Experience :", experience)
    print("Scores :", scores(y, predictions))

    episodes = [
        e for e in evenements
        if e["experience"] == experience
    ]

    print("Episodes de congestion :", len(episodes))

    for evenement in episodes:
        debut = datetime.fromisoformat(
            evenement["debut_utc"]
        )

        alertes = [
            datetime.fromisoformat(
                ligne["timestamp_utc"]
            )
            for ligne in lignes
            if int(ligne["prediction_ia"]) == 1
            and 0 < (
                debut - datetime.fromisoformat(
                    ligne["timestamp_utc"]
                )
            ).total_seconds() <= 5
        ]

        if alertes:
            avance = (
                debut - min(alertes)
            ).total_seconds()

            print(
                "Congestion annoncee avec",
                round(avance, 2),
                "secondes d'avance"
            )
        else:
            print("Congestion non detectee")

    fausses_alertes = defaultdict(int)

    for ligne in lignes:
        if (
            int(ligne["verite"]) == 0
            and int(ligne["prediction_ia"]) == 1
        ):
            fausses_alertes[
                ligne["phase"]
            ] += 1

    print(
        "Fausses alertes par phase :",
        dict(fausses_alertes)
    )

    nom = (
        "demo_ia_reussite.csv"
        if "A" in titre.split(" : ")[0]
        else "demo_ia_limite.csv"
    )

    sortie = BASE / "evaluations" / nom

    with open(
        sortie, "w",
        newline="",
        encoding="utf-8"
    ) as f:
        writer = csv.DictWriter(
            f, fieldnames=list(lignes[0])
        )
        writer.writeheader()
        writer.writerows(lignes)

    print("Trace enregistree :", sortie)


def main():
    chemin = (
        BASE
        / "dataset_prevention_qos_statique_v1_aligne.csv"
    )

    configuration = json.loads(
        chemin.with_suffix(".json").read_text(
            encoding="utf-8"
        )
    )

    lignes = lire_csv(chemin)

    features = configuration["colonnes_modele"]
    cible = configuration["colonne_cible"]

    X = np.asarray([
        [float(ligne[f]) for f in features]
        for ligne in lignes
    ])

    y5 = np.asarray([
        int(ligne[cible])
        for ligne in lignes
    ])

    evenements = lire_csv(
        BASE
        / "evenements_surcharge_qos_statique_v1_aligne.csv"
    )

    print("\n===== DONNEES HISTORIQUES =====")
    print("Observations :", len(lignes))
    print("Positifs 5s :", int(y5.sum()))
    print(
        "Experiences :",
        len(set(l["experience"] for l in lignes))
    )

    # TEST 1 : modifier la ponderation
    variations = {
        "Sans ponderation": None,
        "Equilibrage actuel": "balanced_subsample",
        "Poids positif x70": {0: 1, 1: 70},
    }

    resultats = defaultdict(list)

    print("\n===== TEST 1 : PONDERATION =====")

    for seed in SEEDS:
        folds = construire_folds(
            lignes, y5, 4, seed
        )

        for nom, poids in variations.items():
            resultat = validation(
                lignes, X, y5,
                poids, seed, folds
            )

            resultats[nom].append(resultat)

            print(
                f"seed={seed} | {nom} | "
                f"TP={resultat['TP']} "
                f"FP={resultat['FP']} "
                f"FN={resultat['FN']} "
                f"F2={resultat['F2']:.3f}"
            )

    print("\n===== MOYENNES TEST 1 =====")

    for nom, valeurs in resultats.items():
        print(
            nom,
            "| precision=",
            round(mean(x["precision"] for x in valeurs), 3),
            "| rappel=",
            round(mean(x["rappel"] for x in valeurs), 3),
            "| F2=",
            round(mean(x["F2"] for x in valeurs), 3)
        )

    # TEST 2 : horizon 10 secondes
    debuts = defaultdict(list)

    for evt in evenements:
        debuts[evt["experience"]].append(
            datetime.fromisoformat(
                evt["debut_utc"]
            )
        )

    y5_verification = []
    y10 = []

    for ligne in lignes:
        t = datetime.fromisoformat(
            ligne["timestamp_utc"]
        )

        distances = [
            (debut - t).total_seconds()
            for debut in debuts[ligne["experience"]]
        ]

        y5_verification.append(
            int(any(0 < d <= 5 for d in distances))
        )

        y10.append(
            int(any(0 < d <= 10 for d in distances))
        )

    divergences = int(
        (np.asarray(y5_verification) != y5).sum()
    )

    print("\n===== VERIFICATION HORIZON =====")
    print(
        "Divergences etiquettes 5s :",
        divergences
    )

    if divergences:
        print(
            "Test 10s non execute : "
            "definitions des etiquettes a verifier."
        )
    else:
        y10 = np.asarray(y10)

        print("\n===== TEST 2 : HORIZON =====")
        print("Positifs 5s :", int(y5.sum()))
        print("Positifs 10s :", int(y10.sum()))

        for seed in SEEDS:
            folds = construire_folds(
                lignes, y5, 4, seed
            )

            for horizon, etiquettes in (
                (5, y5),
                (10, y10)
            ):
                resultat = validation(
                    lignes, X, etiquettes,
                    "balanced_subsample",
                    seed, folds
                )

                print(
                    f"seed={seed} | "
                    f"horizon={horizon}s | "
                    f"TP={resultat['TP']} "
                    f"FP={resultat['FP']} "
                    f"FN={resultat['FN']} "
                    f"precision={resultat['precision']:.3f} "
                    f"rappel={resultat['rappel']:.3f} "
                    f"F2={resultat['F2']:.3f}"
                )

    # Demonstrations a partir des predictions historiques
    historique = (
        BASE / "evaluations"
        / "predictions_qos_statique_cv_seed42.csv"
    )

    if historique.exists():
        predictions = lire_csv(historique)

        anciens_evenements = lire_csv(
            BASE / "evenements_surcharge_qos_statique.csv"
        )

        for titre, motif in (
            (
                "SCENARIO A : ANTICIPATION",
                "profil1_rampe_congestion_variee_qos_statique_r11_"
            ),
            (
                "SCENARIO B : FAUSSES ALERTES",
                "profil2_rampe_sans_congestion_variee_qos_statique_r12_"
            )
        ):
            selection = [
                ligne for ligne in predictions
                if motif in ligne["experience"]
            ]

            bilan_scenario(
                selection,
                titre,
                anciens_evenements
            )

    print("\n===== TESTS TERMINES =====")
    print("Aucun changement de QoS applique.")
    print("Les anciens modeles restent conserves.")


if __name__ == "__main__":
    main()
