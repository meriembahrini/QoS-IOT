import argparse
import csv
import json
import math
import random
from datetime import datetime, timedelta
from pathlib import Path

try:
    import numpy as np
    import joblib
    from sklearn.ensemble import RandomForestClassifier
    from sklearn.metrics import (confusion_matrix, precision_score,
                                 recall_score, f1_score, average_precision_score)
except ImportError as e:
    raise SystemExit(f"Module absent : {e}. Installer scikit-learn et joblib.")

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "results/ml"


def lire_csv(chemin):
    with open(chemin, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def separer_par_experience(lignes, cible, seed):
    groupes = {}
    for ligne in lignes:
        groupes.setdefault(ligne["experience"], []).append(ligne)

    positifs = sorted(g for g, vals in groupes.items()
                     if any(int(v[cible]) == 1 for v in vals))
    negatifs = sorted(set(groupes) - set(positifs))
    if len(positifs) < 4 or len(negatifs) < 3:
        raise RuntimeError("Pas assez d'experiences independantes : "
                           f"{len(positifs)} positives, {len(negatifs)} negatives")

    alea = random.Random(seed)
    alea.shuffle(positifs)
    alea.shuffle(negatifs)
    # Deux groupes avec positifs et environ un quart des groupes negatifs au test.
    n_pos = max(2, math.ceil(len(positifs) * 0.25))
    n_neg = max(2, math.ceil(len(negatifs) * 0.25))
    test = set(positifs[:n_pos] + negatifs[:n_neg])
    train = set(groupes) - test
    return train, test


def scores(nom, verite, prediction):
    tn, fp, fn, tp = confusion_matrix(
        verite, prediction, labels=[0, 1]
    ).ravel()
    precision = precision_score(verite, prediction, zero_division=0)
    rappel = recall_score(verite, prediction, zero_division=0)
    f1 = f1_score(verite, prediction, zero_division=0)
    print(f"\n--- {nom} ---")
    print(f"TP={tp}  FP={fp}  FN={fn}  TN={tn}")
    print(f"Precision={precision:.3f} | Rappel={rappel:.3f} | F1={f1:.3f}")
    return dict(TP=int(tp), FP=int(fp), FN=int(fn), TN=int(tn),
                precision=float(precision), rappel=float(rappel), f1=float(f1))


def bilan_episodes(test, predictions, journal, groupes_test, horizon):
    if not journal.is_file():
        print("Journal des episodes absent : evaluation par evenement ignoree")
        return []
    alertes = {}
    for ligne, pred in zip(test, predictions):
        if pred:
            alertes.setdefault(ligne["experience"], []).append(
                datetime.fromisoformat(ligne["timestamp_utc"])
            )
    bilan = []
    for evt in lire_csv(journal):
        exp = evt["experience"]
        if exp not in groupes_test:
            continue
        debut = datetime.fromisoformat(evt["debut_utc"])
        limite = debut - timedelta(seconds=horizon)
        observations = [l for l in test if l["experience"] == exp
                        and limite <= datetime.fromisoformat(l["timestamp_utc"]) < debut]
        detections = [t for t in alertes.get(exp, []) if limite <= t < debut]
        avance = round((debut - min(detections)).total_seconds(), 2) if detections else None
        resultat = dict(experience=exp, phase=evt["phase_debut"],
                        evaluable=bool(observations), detecte=bool(detections),
                        avance_s=avance)
        bilan.append(resultat)
    evaluables = [e for e in bilan if e["evaluable"]]
    print("\n===== DETECTION DES EPISODES DU TEST =====")
    print(f"Episodes detectes : {sum(e['detecte'] for e in evaluables)}/"
          f"{len(evaluables)} evaluables")
    for e in bilan:
        print(f"{e['experience']} | {e['phase']} | "
              f"detecte={e['detecte']} | avance={e['avance_s']} s")
    return bilan


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="qos_statique")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--seuil", type=float, default=0.5)
    args = parser.parse_args()
    if not 0 < args.seuil < 1:
        parser.error("Le seuil doit etre entre 0 et 1")

    chemin = BASE / f"dataset_prevention_{args.mode}.csv"
    config = json.loads(chemin.with_suffix(".json").read_text(encoding="utf-8"))
    lignes = lire_csv(chemin)
    features = config["colonnes_modele"]
    cible = config["colonne_cible"]
    horizon = int(config["horizon"])
    groupes_train, groupes_test = separer_par_experience(lignes, cible, args.seed)
    train = [l for l in lignes if l["experience"] in groupes_train]
    test = [l for l in lignes if l["experience"] in groupes_test]

    def matrice(lignes):
        X = np.asarray([[float(l[f]) for f in features] for l in lignes], dtype=float)
        y = np.asarray([int(l[cible]) for l in lignes], dtype=int)
        if not np.isfinite(X).all():
            raise ValueError("Valeur NaN/inf dans les indicateurs")
        return X, y

    X_train, y_train = matrice(train)
    X_test, y_test = matrice(test)
    if set(y_train) != {0, 1} or set(y_test) != {0, 1}:
        raise RuntimeError("Il faut des exemples 0 ET 1 dans train et test")

    print("\n===== ENTRAINEMENT CYBERQOS =====")
    print("Mode :", args.mode, "| Horizon :", horizon, "secondes")
    print(f"Train : {len(groupes_train)} experiences, {len(train)} lignes, "
          f"{sum(y_train)} positifs")
    print(f"Test  : {len(groupes_test)} experiences, {len(test)} lignes, "
          f"{sum(y_test)} positifs")
    print("Experiences communes :", len(groupes_train & groupes_test))

    modele = RandomForestClassifier(
        n_estimators=300, max_depth=6, min_samples_leaf=3,
        class_weight="balanced_subsample", random_state=args.seed, n_jobs=-1
    )
    modele.fit(X_train, y_train)
    probabilites = modele.predict_proba(X_test)[:, 1]
    predictions = (probabilites >= args.seuil).astype(int)

    resultat = scores("RANDOM FOREST", y_test, predictions)
    resultat["average_precision"] = float(
        average_precision_score(y_test, probabilites)
    )
    print("Average precision (AP) :", round(resultat["average_precision"], 3))
    scores("TOUJOURS 0", y_test, np.zeros_like(y_test))
    indice = features.index("ratio_offert_capacite")
    scores("REGLE SIMPLE : DEBIT OFFERT >= 85 %", y_test,
           (X_test[:, indice] >= 0.85).astype(int))

    print("\n===== IMPORTANCE DES VARIABLES (INDICATIVE) =====")
    for f, v in sorted(zip(features, modele.feature_importances_),
                       key=lambda z: z[1], reverse=True):
        print(f"{f:36s} {v:.3f}")

    episodes = bilan_episodes(
        test, predictions, BASE / f"evenements_surcharge_{args.mode}.csv",
        groupes_test, horizon
    )
    dossier_modeles = BASE / "modeles"
    dossier_eval = BASE / "evaluations"
    dossier_modeles.mkdir(parents=True, exist_ok=True)
    dossier_eval.mkdir(parents=True, exist_ok=True)
    chemin_modele = dossier_modeles / f"random_forest_{args.mode}.joblib"
    chemin_predictions = dossier_eval / f"predictions_{args.mode}.csv"
    chemin_bilan = dossier_eval / f"bilan_{args.mode}.json"

    joblib.dump(dict(modele=modele, features=features, cible=cible,
                     horizon_s=horizon, seuil=args.seuil,
                     config=config, train_experiences=sorted(groupes_train)),
                chemin_modele)

    with open(chemin_predictions, "w", newline="", encoding="utf-8") as f:
        wr = csv.writer(f)
        wr.writerow(["experience", "timestamp_utc", "phase", "verite",
                     "probabilite", "prediction"])
        for l, vrai, proba, pred in zip(test, y_test, probabilites, predictions):
            wr.writerow([l["experience"], l["timestamp_utc"], l["phase_observee"],
                         int(vrai), round(float(proba), 5), int(pred)])

    chemin_bilan.write_text(json.dumps(dict(
        train_experiences=sorted(groupes_train),
        test_experiences=sorted(groupes_test),
        train_positifs=int(sum(y_train)), test_positifs=int(sum(y_test)),
        resultats=resultat, episodes_test=episodes,
        note="Evaluation exploratoire : scenarios de laboratoire apparentes"
    ), indent=2, ensure_ascii=False), encoding="utf-8")

    print("\n===== FICHIERS ENREGISTRES =====")
    print("Modele :", chemin_modele)
    print("Predictions :", chemin_predictions)
    print("Bilan :", chemin_bilan)


if __name__ == "__main__":
    main()
