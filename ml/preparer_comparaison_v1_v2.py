"""Cree une version V1 sur les EXACTES lignes de V2 pour comparer les modeles."""
import argparse
import csv
import json
import math
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def lire(chemin):
    with open(chemin, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        return list(reader), reader.fieldnames


def ecrire(chemin, lignes, colonnes):
    with open(chemin, "w", newline="", encoding="utf-8") as f:
        wr = csv.DictWriter(f, fieldnames=colonnes)
        wr.writeheader()
        wr.writerows(lignes)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", default="qos_statique")
    args = parser.parse_args()

    base = ROOT / "results" / "ml"
    original = base / f"dataset_prevention_{args.mode}.csv"
    nouveau = base / f"dataset_prevention_{args.mode}_v2.csv"
    ancien_cfg = json.loads(original.with_suffix(".json").read_text(encoding="utf-8"))
    nouveau_cfg = json.loads(nouveau.with_suffix(".json").read_text(encoding="utf-8"))
    v1, colonnes_v1 = lire(original)
    v2, _ = lire(nouveau)

    if not v1 or not v2:
        raise RuntimeError("Dataset vide : executer d'abord le constructeur V2")
    if ancien_cfg["colonne_cible"] != nouveau_cfg["colonne_cible"]:
        raise RuntimeError("Les colonnes cibles sont differentes")
    if not set(ancien_cfg["colonnes_modele"]).issubset(nouveau_cfg["colonnes_modele"]):
        raise RuntimeError("V2 ne contient pas toutes les anciennes variables")

    cible = ancien_cfg["colonne_cible"]
    cle = lambda r: (r["experience"], r["timestamp_utc"])
    index = {cle(r): r for r in v1}
    if len(index) != len(v1):
        raise RuntimeError("Doublons experience/horodatage dans V1")
    if len(set(map(cle, v2))) != len(v2):
        raise RuntimeError("Doublons experience/horodatage dans V2")

    alignes = []
    for ligne in v2:
        k = cle(ligne)
        if k not in index:
            raise RuntimeError(f"Observation V2 absente de V1 : {k}")
        origine = index[k]
        if int(origine[cible]) != int(ligne[cible]):
            raise RuntimeError(f"Etiquette differente entre V1 et V2 : {k}")
        for variable in ancien_cfg["colonnes_modele"]:
            a, b = float(origine[variable]), float(ligne[variable])
            if not math.isclose(a, b, rel_tol=0, abs_tol=0.00001):
                raise RuntimeError(f"Variable {variable} differente : {k}")
        alignes.append(origine)

    suffixe = f"{args.mode}_v1_aligne"
    chemin = base / f"dataset_prevention_{suffixe}.csv"
    ecrire(chemin, alignes, colonnes_v1)

    cfg = dict(ancien_cfg)
    cfg.update({
        "version_dataset": "v1_aligne_sur_v2",
        "note_comparaison": "Memes experiences et observations que V2, seules les features different",
        "positifs": sum(int(l[cible]) for l in alignes),
        "negatifs": sum(1 - int(l[cible]) for l in alignes),
    })
    chemin.with_suffix(".json").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    src_evt = base / f"evenements_surcharge_{args.mode}.csv"
    dst_evt = base / f"evenements_surcharge_{suffixe}.csv"
    shutil.copyfile(src_evt, dst_evt)

    print("\n===== COMPARAISON PRETE =====")
    print("V1 aligne :", chemin)
    print("V2 :", nouveau)
    print("Memes observations :", len(alignes))
    print("Meme nombre de positifs :", cfg["positifs"])
    print("Variables V1 :", len(ancien_cfg["colonnes_modele"]))
    print("Variables V2 :", len(nouveau_cfg["colonnes_modele"]))
    print("Les scores pourront etre compares avec la MEME seed et les MEMES folds.")


if __name__ == "__main__":
    main()
