import argparse
import csv
import json
import random
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

import joblib
import numpy as np
from sklearn.ensemble import RandomForestClassifier
from sklearn.metrics import (
    average_precision_score,
    confusion_matrix,
    f1_score,
    fbeta_score,
    precision_score,
    recall_score,
)

ROOT = Path(__file__).resolve().parent.parent
DOSSIER = ROOT / "results/ml"


def lire_csv(chemin):
    with open(chemin, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def creer_modele(seed):
    return RandomForestClassifier(
        n_estimators=300,
        max_depth=6,
        min_samples_leaf=3,
        class_weight="balanced_subsample",
        random_state=seed,
        n_jobs=-1,
    )


def groupes_par_classe(lignes, cible):
    groupes = defaultdict(list)
    for ligne in lignes:
        groupes[ligne["experience"]].append(int(ligne[cible]))
    positifs = sorted(nom for nom, y in groupes.items() if any(y))
    negatifs = sorted(nom for nom, y in groupes.items() if not any(y))
    return positifs, negatifs


def repartition_groupes(lignes, cible, k, seed):
    """Chaque experience est affectee a un seul fold.

    Repartir separement les experiences avec/sans positifs,
    pour garantir des surcharges dans chaque fold de test.
    """
    pos, neg = groupes_par_classe(lignes, cible)
    if len(pos) < k or len(neg) < k:
        raise ValueError(
            f"Validation en {k} folds impossible : "
            f"{len(pos)} experiences positives et {len(neg)} negatives"
        )
    rng = random.Random(seed)
    rng.shuffle(pos)
    rng.shuffle(neg)
    folds = [set() for _ in range(k)]
    for groupes in (pos, neg):
        for indice, groupe in enumerate(groupes):
            folds[indice % k].add(groupe)
    return folds


def matrice(lignes, features, cible):
    X = np.asarray(
        [[float(ligne[champ]) for champ in features] for ligne in lignes],
        dtype=float,
    )
    y = np.asarray([int(ligne[cible]) for ligne in lignes], dtype=int)
    if not np.isfinite(X).all():
        raise ValueError("Valeurs NaN ou infinies detectees dans les features")
    return X, y


def predictions_validation_interne(lignes, features, cible, k, seed):
    """Probabilites hors-groupe produites uniquement avec les donnees fournies."""
    folds = repartition_groupes(lignes, cible, k, seed)
    probabilites = np.full(len(lignes), np.nan, dtype=float)
    X, y = matrice(lignes, features, cible)
    experiences = [l["experience"] for l in lignes]

    for numero, groupes_test in enumerate(folds, 1):
        indices_test = np.array(
            [i for i, g in enumerate(experiences) if g in groupes_test],
            dtype=int,
        )
        indices_train = np.array(
            [i for i, g in enumerate(experiences) if g not in groupes_test],
            dtype=int,
        )
        if len(np.unique(y[indices_train])) != 2:
            raise ValueError("Fold interne avec une seule classe d'entrainement")
        modele = creer_modele(seed + numero)
        modele.fit(X[indices_train], y[indices_train])
        probabilites[indices_test] = modele.predict_proba(X[indices_test])[:, 1]

    if not np.isfinite(probabilites).all():
        raise RuntimeError("Certaines predictions internes manquent")
    return y, probabilites


def choisir_seuil(y, scores, candidats, beta=2.0):
    """Maximiser F-beta sur le train uniquement ; egalite -> moins d'alertes."""
    meilleur = None
    for seuil in candidats:
        pred = (scores >= seuil).astype(int)
        valeur = fbeta_score(y, pred, beta=beta, zero_division=0)
        precision = precision_score(y, pred, zero_division=0)
        cle = (valeur, precision, seuil)
        if meilleur is None or cle > meilleur[0]:
            meilleur = (cle, float(seuil))
    return meilleur[1]


def statistiques(vrai, prediction):
    tn, fp, fn, tp = confusion_matrix(
        vrai, prediction, labels=[0, 1]
    ).ravel()
    return {
        "TP": int(tp), "FP": int(fp), "FN": int(fn), "TN": int(tn),
        "precision": float(precision_score(vrai, prediction, zero_division=0)),
        "rappel": float(recall_score(vrai, prediction, zero_division=0)),
        "f1": float(f1_score(vrai, prediction, zero_division=0)),
        "f2": float(fbeta_score(vrai, prediction, beta=2, zero_division=0)),
    }


def afficher_scores(titre, stats):
    print(f"{titre:27} "
          f"TP={stats['TP']:3d} FP={stats['FP']:4d} "
          f"FN={stats['FN']:3d} TN={stats['TN']:4d} | "
          f"precision={stats['precision']:.3f} "
          f"rappel={stats['rappel']:.3f} "
          f"F1={stats['f1']:.3f} F2={stats['f2']:.3f}")


def bilan_evenements(predictions, chemin, horizon):
    if not chemin.is_file():
        print("ATTENTION : journal d'evenements absent, bilan par episode impossible")
        return []
    par_experience = defaultdict(list)
    for ligne in predictions:
        par_experience[ligne["experience"]].append(ligne)

    bilan = []
    for evt in lire_csv(chemin):
        experience = evt["experience"]
        if experience not in par_experience:
            continue
        debut = datetime.fromisoformat(evt["debut_utc"])
        minimum = debut - timedelta(seconds=horizon)
        fenetre = [
            p for p in par_experience[experience]
            if minimum <= datetime.fromisoformat(p["timestamp_utc"]) < debut
        ]
        alertes = [
            datetime.fromisoformat(p["timestamp_utc"])
            for p in fenetre if p["prediction_ia"] == 1
        ]
        bilan.append({
            "experience": experience,
            "phase": evt.get("phase_debut", "?"),
            "evaluable": bool(fenetre),
            "detecte": bool(alertes),
            "avance_s": round((debut - min(alertes)).total_seconds(), 2)
            if alertes else None,
        })

    evaluables = [e for e in bilan if e["evaluable"]]
    detectes = sum(e["detecte"] for e in evaluables)
    print(f"\nEPISODES : {detectes}/{len(evaluables)} detectes "
          f"({len(bilan) - len(evaluables)} non evaluables)")
    for e in bilan:
        print("  ", e["phase"], "|", e["experience"],
              "| detecte=", e["detecte"], "| avance_s=", e["avance_s"])
    return bilan


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="qos_statique")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--folds", type=int, default=4)
    parser.add_argument("--beta", type=float, default=2.0)
    args = parser.parse_args()
    if args.folds < 3 or args.beta <= 0:
        parser.error("Utiliser au moins 3 folds et beta > 0")

    dataset = DOSSIER / f"dataset_prevention_{args.mode}.csv"
    config = json.loads(dataset.with_suffix(".json").read_text(encoding="utf-8"))
    lignes = lire_csv(dataset)
    features = config["colonnes_modele"]
    cible = config["colonne_cible"]
    horizon = int(config["horizon"])

    pos, neg = groupes_par_classe(lignes, cible)
    print("\n===== CYBERQOS : VALIDATION CROISEE PAR EXPERIENCE =====")
    print(f"{len(lignes)} observations, {len(pos) + len(neg)} experiences "
          f"({len(pos)} avec positifs, {len(neg)} sans positifs)")
    print(f"Horizon : {horizon} s | {args.folds} folds | seed={args.seed}")
    if len(pos) < args.folds or len(neg) < args.folds:
        raise RuntimeError("Pas assez d'experiences pour ce nombre de folds")

    folds = repartition_groupes(lignes, cible, args.folds, args.seed)
    # Candidats fixes a l'avance, selection a l'interieur de chaque train.
    seuils_ia = np.round(np.arange(0.05, 0.951, 0.05), 2)
    seuils_regle = np.round(np.arange(0.60, 1.101, 0.025), 3)
    predictions = []

    for numero, groupes_test in enumerate(folds, 1):
        train = [l for l in lignes if l["experience"] not in groupes_test]
        test = [l for l in lignes if l["experience"] in groupes_test]
        if not train or not test:
            raise RuntimeError("Fold vide")
        pos_train, neg_train = groupes_par_classe(train, cible)
        nb_inner = min(3, len(pos_train), len(neg_train))
        if nb_inner < 2:
            raise RuntimeError("Pas assez de groupes pour la validation interne")

        # 1. Choisir le seuil IA sur les predictions hors-groupe du TRAIN.
        y_interne, proba_interne = predictions_validation_interne(
            train, features, cible, nb_inner, args.seed + numero * 100
        )
        seuil_ia = choisir_seuil(y_interne, proba_interne, seuils_ia, args.beta)

        # 2. Calibrer la regle simple sur le TRAIN (jamais le TEST).
        ratio_train = np.array([float(l["ratio_offert_capacite"]) for l in train])
        seuil_regle = choisir_seuil(y_interne, ratio_train, seuils_regle, args.beta)

        # 3. Entrainer sur les experiences train, evaluer sur experiences test.
        X_train, y_train = matrice(train, features, cible)
        X_test, y_test = matrice(test, features, cible)
        modele = creer_modele(args.seed + numero * 1000)
        modele.fit(X_train, y_train)
        proba_test = modele.predict_proba(X_test)[:, 1]
        pred_ia = (proba_test >= seuil_ia).astype(int)
        ratio_test = np.array([float(l["ratio_offert_capacite"]) for l in test])
        pred_regle = (ratio_test >= seuil_regle).astype(int)
        pred_85 = (ratio_test >= 0.85).astype(int)

        print(f"\nFOLD {numero}/{args.folds} | train={len(train)} test={len(test)} "
              f"positifs_test={int(y_test.sum())} "
              f"| seuil_IA={seuil_ia:.2f} seuil_regle={seuil_regle:.3f}")
        afficher_scores("Random Forest", statistiques(y_test, pred_ia))
        afficher_scores("Regle calibree", statistiques(y_test, pred_regle))
        afficher_scores("Regle fixe a 85 %", statistiques(y_test, pred_85))

        for j, ligne in enumerate(test):
            predictions.append({
                "experience": ligne["experience"],
                "timestamp_utc": ligne["timestamp_utc"],
                "phase": ligne["phase_observee"],
                "fold": numero,
                "verite": int(y_test[j]),
                "probabilite_ia": round(float(proba_test[j]), 5),
                "seuil_ia": seuil_ia,
                "prediction_ia": int(pred_ia[j]),
                "seuil_regle": seuil_regle,
                "prediction_regle": int(pred_regle[j]),
                "prediction_regle_85": int(pred_85[j]),
            })

    # Chaque observation est predite UNE fois, par un modele
    # qui n'a vu aucune ligne de son experience.
    if len(predictions) != len(lignes):
        raise RuntimeError("Nombre de predictions incoherent")

    vrai = np.array([p["verite"] for p in predictions])
    print("\n===== BILAN HORS-GROUPE (TOUS LES FOLDS) =====")
    bilan = {}
    comparaisons = {
        "Random Forest": "prediction_ia",
        "Regle calibree": "prediction_regle",
        "Regle fixe a 85 %": "prediction_regle_85",
        "Toujours 0": None,
    }
    for nom, colonne in comparaisons.items():
        pred = (np.array([p[colonne] for p in predictions], dtype=int)
                if colonne else np.zeros_like(vrai))
        resultat = statistiques(vrai, pred)
        bilan[nom] = resultat
        afficher_scores(nom, resultat)

    ap = average_precision_score(
        vrai, [p["probabilite_ia"] for p in predictions]
    )
    print(f"Average precision IA : {ap:.3f} "
          "(probabilites hors-groupe, agregation exploratoire)")

    episodes = bilan_evenements(
        predictions, DOSSIER / f"evenements_surcharge_{args.mode}.csv", horizon
    )

    # Modele final : utilise toutes les experiences APRES evaluation.
    # Son seuil est selectionne sur des predictions hors-groupe
    # produites exclusivement a partir de ce dataset.
    y_oof, proba_oof = predictions_validation_interne(
        lignes, features, cible, args.folds, args.seed + 9000
    )
    seuil_final = choisir_seuil(y_oof, proba_oof, seuils_ia, args.beta)
    X_tout, y_tout = matrice(lignes, features, cible)
    modele_final = creer_modele(args.seed)
    modele_final.fit(X_tout, y_tout)
    print(f"\nModele final entraine sur toutes les experiences. "
          f"Seuil retenu par validation groupee : {seuil_final:.2f}")

    (DOSSIER / "modeles").mkdir(parents=True, exist_ok=True)
    (DOSSIER / "evaluations").mkdir(parents=True, exist_ok=True)
    nom_base = f"{args.mode}_cv_seed{args.seed}"
    chemin_modele = DOSSIER / "modeles" / f"random_forest_{nom_base}.joblib"
    chemin_csv = DOSSIER / "evaluations" / f"predictions_{nom_base}.csv"
    chemin_json = DOSSIER / "evaluations" / f"bilan_{nom_base}.json"

    joblib.dump({
        "modele": modele_final, "features": features, "cible": cible,
        "horizon_s": horizon, "seuil": seuil_final,
        "configuration": config,
        "note": "Modele exploratoire ; validation par experiences apparentees",
    }, chemin_modele)

    with open(chemin_csv, "w", newline="", encoding="utf-8") as f:
        colonnes = list(predictions[0])
        writer = csv.DictWriter(f, fieldnames=colonnes)
        writer.writeheader()
        writer.writerows(predictions)

    chemin_json.write_text(json.dumps({
        "seed": args.seed, "folds": args.folds, "beta": args.beta,
        "seuil_final": seuil_final, "score_par_modele": bilan,
        "average_precision": float(ap), "episodes": episodes,
        "note": (
            "Evaluation croisee par experience. Choix des seuils "
            "interne au train. Les experiences sont apparentees : "
            "pas de preuve de generalisation a un autre reseau. "
            "La cible est la surcharge du lien, pas le delai MQTT."
        ),
    }, indent=2, ensure_ascii=False), encoding="utf-8")

    print("\n===== FICHIERS ENREGISTRES =====")
    print("Modele :", chemin_modele)
    print("Predictions :", chemin_csv)
    print("Bilan :", chemin_json)


if __name__ == "__main__":
    main()
