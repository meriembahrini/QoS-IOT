"""CyberQoS: comparer des filtres d'alertes sur les predictions hors-groupe.

Analyse exploratoire uniquement : les filtres ne sont pas encore valides sur
une campagne independante. N'effectue aucune commande tc/HTB.
"""
import argparse
import csv
import json
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def lire_csv(chemin):
    with open(chemin, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def instant(texte):
    return datetime.fromisoformat(texte)


def calculer_scores(verites, preds):
    tp = sum(v == 1 and p == 1 for v, p in zip(verites, preds))
    fp = sum(v == 0 and p == 1 for v, p in zip(verites, preds))
    fn = sum(v == 1 and p == 0 for v, p in zip(verites, preds))
    tn = sum(v == 0 and p == 0 for v, p in zip(verites, preds))
    precision = tp / (tp + fp) if tp + fp else 0.0
    rappel = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * rappel / (precision + rappel) if precision + rappel else 0.0
    f2 = 5 * precision * rappel / (4 * precision + rappel) if (4 * precision + rappel) else 0.0
    return dict(TP=tp, FP=fp, FN=fn, TN=tn, precision=precision,
                rappel=rappel, F1=f1, F2=f2)


def confirmer_deux(lignes, predictions):
    """Ne confirme que si 2 observations positives sont rapprochees.

    Le passe est considere uniquement dans la meme experience.
    """
    resultat = [0] * len(lignes)
    for i in range(1, len(lignes)):
        if not predictions[i] or not predictions[i - 1]:
            continue
        if lignes[i]["experience"] != lignes[i - 1]["experience"]:
            continue
        ecart = (instant(lignes[i]["timestamp_utc"])
                 - instant(lignes[i - 1]["timestamp_utc"])).total_seconds()
        if 0 < ecart <= 2.5:
            resultat[i] = 1
    return resultat


def evaluer_episodes(lignes, predictions, evenements, horizon_s=5):
    par_experience = defaultdict(list)
    for ligne, prediction in zip(lignes, predictions):
        if prediction:
            par_experience[ligne["experience"]].append(
                instant(ligne["timestamp_utc"])
            )
    detectes = 0
    assez_tot = 0
    total = 0
    avances = []
    for evenement in evenements:
        debut = instant(evenement["debut_utc"])
        minimum = debut - timedelta(seconds=horizon_s)
        instants = [t for t in par_experience.get(evenement["experience"], [])
                    if minimum <= t < debut]
        total += 1
        if instants:
            detectes += 1
            avance = (debut - min(instants)).total_seconds()
            avances.append(round(avance, 2))
            if avance >= 2:
                assez_tot += 1
    return dict(detectes=detectes, episodes=total,
                detection_avance_au_moins_2s=assez_tot,
                avances_s=avances)


def compter_sequences(lignes, predictions):
    """Nombre de debuts de sequences d'alertes (et non secondes d'alerte)."""
    nombre = 0
    for i, prediction in enumerate(predictions):
        if not prediction:
            continue
        if i == 0 or not predictions[i - 1]:
            nombre += 1
            continue
        precedente, courante = lignes[i - 1], lignes[i]
        if precedente["experience"] != courante["experience"]:
            nombre += 1
            continue
        ecart = (instant(courante["timestamp_utc"])
                 - instant(precedente["timestamp_utc"])).total_seconds()
        if not 0 < ecart <= 2.5:
            nombre += 1
    return nombre


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="qos_statique")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--charge-min", type=float, default=0.70)
    parser.add_argument("--base", type=Path, default=ROOT / "results/ml")
    args = parser.parse_args()
    if not 0 <= args.charge_min <= 2:
        parser.error("--charge-min doit etre entre 0 et 2")

    base = args.base
    nom = f"{args.mode}_cv_seed{args.seed}"
    predictions_csv = base / "evaluations" / f"predictions_{nom}.csv"
    dataset_csv = base / f"dataset_prevention_{args.mode}.csv"
    evenements_csv = base / f"evenements_surcharge_{args.mode}.csv"
    config = json.loads(dataset_csv.with_suffix(".json").read_text(encoding="utf-8"))
    horizon = int(config["horizon"])

    donnees = lire_csv(dataset_csv)
    predictions = lire_csv(predictions_csv)
    evenements = lire_csv(evenements_csv)
    index_donnees = {
        (ligne["experience"], ligne["timestamp_utc"]): ligne
        for ligne in donnees
    }
    if len(predictions) != len(donnees):
        raise RuntimeError("Le nombre de predictions differe du dataset")

    lignes = []
    for prediction in predictions:
        cle = (prediction["experience"], prediction["timestamp_utc"])
        if cle not in index_donnees:
            raise RuntimeError(f"Ligne de prediction absente du dataset : {cle}")
        d = index_donnees[cle]
        lignes.append({**prediction, "ratio": float(d["ratio_offert_capacite"])})

    lignes.sort(key=lambda l: (l["experience"], instant(l["timestamp_utc"])))
    verites = [int(l["verite"]) for l in lignes]
    rf = [int(l["prediction_ia"]) for l in lignes]
    filtre_charge = [int(p == 1 and l["ratio"] >= args.charge_min)
                     for l, p in zip(lignes, rf)]
    regle = [int(l["prediction_regle"]) for l in lignes]
    politiques = {
        "Random Forest initial": rf,
        f"RF + charge >= {args.charge_min:.0%}": filtre_charge,
        "RF + 2 alertes consecutives": confirmer_deux(lignes, rf),
        f"RF + charge >= {args.charge_min:.0%} + 2": confirmer_deux(lignes, filtre_charge),
        "Regle simple calibree": regle,
    }

    print("\n===== EVALUATION EXPLORATOIRE DES ALERTES =====")
    print(f"Experiences : {len(set(l['experience'] for l in lignes))}"
          f" | observations : {len(lignes)} | positifs : {sum(verites)}")
    print(f"Horizon : {horizon}s | seed : {args.seed} | filtre : {args.charge_min:.0%}")

    rapport = {}
    for nom_politique, pred in politiques.items():
        score = calculer_scores(verites, pred)
        episodes = evaluer_episodes(lignes, pred, evenements, horizon)
        sequences = compter_sequences(lignes, pred)
        print(f"\n--- {nom_politique} ---")
        print(f"TP={score['TP']} FP={score['FP']} FN={score['FN']} TN={score['TN']}")
        print(f"Precision={score['precision']:.3f} | Rappel={score['rappel']:.3f}"
              f" | F1={score['F1']:.3f} | F2={score['F2']:.3f}")
        print(f"Sequences d'alerte={sequences} | Episodes detectes="
              f"{episodes['detectes']}/{episodes['episodes']}"
              f" | >=2s d'avance : {episodes['detection_avance_au_moins_2s']}")
        rapport[nom_politique] = {"scores": score, "sequences": sequences,
                                  "episodes": episodes}

    sortie = base / "evaluations" / f"diagnostic_filtres_{nom}.json"
    sortie.parent.mkdir(parents=True, exist_ok=True)
    sortie.write_text(json.dumps({
        "note": "Analyse exploratoire sur predictions hors-groupe deja examinees. "
                "NE PAS selectionner une politique sur ces resultats puis "
                "presenter son score comme un nouveau test independant.",
        "charge_min": args.charge_min, "horizon_s": horizon, "politiques": rapport,
    }, indent=2, ensure_ascii=False), encoding="utf-8")
    print("\nDiagnostic sauvegarde :", sortie)


if __name__ == "__main__":
    main()
