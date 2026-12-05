
"""CyberQoS Twin : dataset V2 avec tendances temporelles."""

import argparse
import csv
import json

from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from pathlib import Path
from statistics import mean, pstdev
from types import SimpleNamespace

import construire_dataset as ancien

ROOT = Path(__file__).resolve().parent.parent
DOSSIER_ML = ROOT / "results" / "ml"
DOSSIER_EXPERIENCES = DOSSIER_ML / "experiences"

NOUVELLES_FEATURES = [
    "debit_offert_moyen_5s",
    "debit_offert_moyen_10s",
    "pente_offert_5s",
    "pente_offert_10s",
    "variabilite_offert_5s",
    "backlog_max_5s",
]


def charger_mesures(dossier):
    chemin = ancien.trouver_metriques(dossier)

    with open(chemin, newline="", encoding="utf-8") as f:
        mesures = list(csv.DictReader(f))

    mesures.sort(
        key=lambda x: datetime.fromisoformat(
            x["timestamp_utc"]
        )
    )

    instants = [
        datetime.fromisoformat(x["timestamp_utc"])
        for x in mesures
    ]

    return mesures, instants


def historique(instants, mesures, index, secondes, ecart_max):
    t = instants[index]

    debut = bisect_left(
        instants,
        t - timedelta(seconds=secondes),
        0,
        index + 1
    )

    indices = range(debut, index + 1)

    if any(
        (
            instants[j] - instants[j - 1]
        ).total_seconds() > ecart_max
        for j in range(debut + 1, index + 1)
    ):
        return None

    debits = [
        float(
            mesures[j]["debit_offert_switch_mbps"]
        )
        for j in indices
    ]

    backlogs = [
        int(mesures[j]["backlog_aller_paquets"])
        for j in indices
    ]

    return {
        "debits": debits,
        "backlogs": backlogs,
        "couverture": (
            t - instants[debut]
        ).total_seconds(),
    }


def ajouter_features(
    lignes, dossier, couverture_min, ecart_max
):
    mesures, instants = charger_mesures(dossier)

    nouvelles = []
    sans_historique = 0

    for ligne in lignes:
        t = datetime.fromisoformat(
            ligne["timestamp_utc"]
        )

        i = bisect_right(instants, t) - 1

        if i < 0 or instants[i] != t:
            raise ValueError(
                f"Mesure introuvable : {t}"
            )

        h5 = historique(
            instants, mesures, i, 5, ecart_max
        )

        h10 = historique(
            instants, mesures, i, 10, ecart_max
        )

        if (
            not h5
            or not h10
            or len(h5["debits"]) < 3
            or len(h10["debits"]) < 5
            or h10["couverture"] < couverture_min
            or h5["couverture"] <= 0
        ):
            sans_historique += 1
            continue

        def pente(h):
            return (
                h["debits"][-1] - h["debits"][0]
            ) / h["couverture"]

        nouvelles.append({
            **ligne,

            "debit_offert_moyen_5s": round(
                mean(h5["debits"]), 5
            ),

            "debit_offert_moyen_10s": round(
                mean(h10["debits"]), 5
            ),

            "pente_offert_5s": round(
                pente(h5), 5
            ),

            "pente_offert_10s": round(
                pente(h10), 5
            ),

            "variabilite_offert_5s": round(
                pstdev(h5["debits"]), 5
            ),

            "backlog_max_5s": max(
                h5["backlogs"]
            ),
        })

    return nouvelles, sans_historique


def exporter(chemin, lignes, colonnes):
    with open(
        chemin,
        "w",
        newline="",
        encoding="utf-8"
    ) as f:
        writer = csv.DictWriter(
            f, fieldnames=colonnes
        )
        writer.writeheader()
        writer.writerows(lignes)


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--mode",
        default="qos_statique"
    )

    parser.add_argument(
        "--couverture-min-10s",
        type=float,
        default=9.0
    )

    args = parser.parse_args()

    if not 0 < args.couverture_min_10s <= 10:
        parser.error(
            "Couverture historique invalide"
        )

    # Conserver exactement les etiquettes V1
    ancien_json = (
        DOSSIER_ML
        / f"dataset_prevention_{args.mode}.json"
    )

    config = json.loads(
        ancien_json.read_text(encoding="utf-8")
    )

    requis = [
        "mode",
        "capacite",
        "horizon",
        "marge_surcharge",
        "utilisation_min",
        "confirmations",
        "fusion_s",
        "recuperation_s",
        "historique_s",
        "trou_max_s",
        "colonnes_modele",
        "colonne_cible",
    ]

    manquants = [
        champ for champ in requis
        if champ not in config
    ]

    if manquants:
        raise ValueError(
            f"Configuration incomplete : {manquants}"
        )

    if config["mode"] != args.mode:
        raise ValueError(
            "Mode QoS different de la V1"
        )

    parametres = SimpleNamespace(**config)

    cible = config["colonne_cible"]

    dossiers = sorted({
        dossier
        for motif in ("profil[1-4]_*", "progressif_*")
        for dossier in DOSSIER_EXPERIENCES.glob(motif)
        if dossier.is_dir()
    })

    donnees = []
    evenements = []
    nb_experiences = 0
    exclus = 0
    nb_mqtt = 0

    print(
        "\n===== DATASET V2 : "
        "TENDANCES 3 / 5 / 10 SECONDES ====="
    )

    print(
        "Mode :", args.mode,
        "| Etiquettes identiques a V1"
    )

    for dossier in dossiers:
        try:
            resultat = ancien.traiter_experience(
                dossier,
                parametres
            )

            if resultat is None:
                continue

            lignes_v1, episodes = resultat

            nouvelles, ignores = ajouter_features(
                lignes_v1,
                dossier,
                args.couverture_min_10s,
                config["trou_max_s"]
            )

            donnees.extend(nouvelles)
            evenements.extend(episodes)

            nb_experiences += 1
            exclus += ignores

            nb_mqtt += int(
                (
                    dossier / "mqtt_evenements.csv"
                ).is_file()
            )

            positifs = sum(
                int(l[cible])
                for l in nouvelles
            )

            print(
                f"{dossier.name} : "
                f"{len(nouvelles)} lignes, "
                f"{positifs} positives, "
                f"{ignores} exclues"
            )

        except (
            OSError,
            ValueError,
            KeyError,
            ZeroDivisionError
        ) as erreur:
            print(
                "ATTENTION :",
                dossier.name,
                erreur
            )

    if not donnees:
        raise RuntimeError(
            "Aucune donnee V2 exploitable"
        )

    nom = f"{args.mode}_v2"

    chemin_dataset = (
        DOSSIER_ML
        / f"dataset_prevention_{nom}.csv"
    )

    chemin_evenements = (
        DOSSIER_ML
        / f"evenements_surcharge_{nom}.csv"
    )

    exporter(
        chemin_dataset,
        donnees,
        list(donnees[0].keys())
    )

    exporter(
        chemin_evenements,
        evenements,
        [
            "experience",
            "debut_utc",
            "fin_utc",
            "phase_debut",
            "duree_observee_s"
        ]
    )

    config_v2 = dict(config)

    config_v2.update({
        "colonnes_modele": (
            list(config["colonnes_modele"])
            + NOUVELLES_FEATURES
        ),

        "version_dataset": "v2_tendances_temporelles",

        "historique_10s_couverture_min_s":
            args.couverture_min_10s,

        "experiences": nb_experiences,

        "episodes": len(evenements),

        "positifs": sum(
            int(l[cible]) for l in donnees
        ),

        "negatifs": sum(
            1 - int(l[cible]) for l in donnees
        ),

        "note_mqtt": (
            "MQTT exclu des features pour le moment."
        )
    })

    chemin_dataset.with_suffix(".json").write_text(
        json.dumps(
            config_v2,
            indent=2,
            ensure_ascii=False
        ),
        encoding="utf-8"
    )

    print("\n===== BILAN V2 =====")
    print("Experiences :", nb_experiences)
    print("Episodes :", len(evenements))
    print("Observations :", len(donnees))
    print("Positifs :", config_v2["positifs"])
    print("Negatifs :", config_v2["negatifs"])
    print("Lignes exclues :", exclus)
    print("Experiences avec MQTT :", nb_mqtt)
    print("Dataset :", chemin_dataset)

    print(
        "\nAncien dataset conserve, "
        "aucun modele reentraine."
    )


if __name__ == "__main__":
    main()
