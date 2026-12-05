
import argparse
import csv
import json

from bisect import bisect_left
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from statistics import mean


# ==========================================
# CONFIGURATION
# ==========================================

ROOT = Path(__file__).resolve().parent.parent
BASE = ROOT / "results/ml/experiences"

# Seules ces colonnes seront utilisees
# comme variables explicatives par l'IA.
FEATURES = [
    "ratio_offert_capacite",
    "utilisation_aller_pct",
    "debit_lien_mbps",
    "debit_offert_moyen_3s",
    "pente_offert_mbps_s",
    "backlog_aller_paquets",
    "pertes_netem_aller_intervalle",
    "debit_video_mbps",
    "debit_backup_mbps",
    "utilisation_retour_pct",
]


def lire_csv(chemin):
    with open(
        chemin, newline="", encoding="utf-8"
    ) as fichier:
        return list(csv.DictReader(fichier))


def instant(texte):
    return datetime.fromisoformat(texte)


def trouver_metriques(dossier):
    journal = (
        dossier / "collecteur.log"
    ).read_text(encoding="utf-8")

    for ligne in journal.splitlines():
        if ligne.startswith("Metriques :"):
            chemin = Path(
                ligne.split(":", 1)[1].strip()
            )

            if not chemin.is_absolute():
                chemin = ROOT / chemin

            if chemin.is_file():
                return chemin

    raise FileNotFoundError(
        "Fichier de metriques introuvable"
    )


def phase_a_instant(t, phases):
    for phase in phases:
        if phase["debut"] <= t < phase["fin"]:
            return phase["nom"]

    return "hors_phase"


# ==========================================
# DETECTION DE SURCHARGE GLOBALE
# ==========================================

def surcharge_observee(mesure, args):
    offert = float(
        mesure["debit_offert_switch_mbps"]
    )

    utilisation = float(
        mesure["utilisation_aller_pct"]
    )

    # La cible ne depend plus des pertes
    # NetEm ni de la taille des files HTB.
    return (
        offert >= args.capacite
        * (1 + args.marge_surcharge)
        and utilisation >= args.utilisation_min
    )


def detecter_episodes(instants, etats, args):
    """
    Detecter les suites de mesures consecutives
    confirmant une surcharge globale.
    """

    suites = []
    debut = None
    fin = None

    for i, actif in enumerate(etats):

        adjacent = (
            fin is not None
            and (
                instants[i] - instants[fin]
            ).total_seconds() <= args.trou_max_s
        )

        if actif:
            if debut is None or not adjacent:

                if (
                    debut is not None
                    and fin - debut + 1
                    >= args.confirmations
                ):
                    suites.append((debut, fin))

                debut = i

            fin = i

        else:
            if (
                debut is not None
                and fin - debut + 1
                >= args.confirmations
            ):
                suites.append((debut, fin))

            debut = None
            fin = None

    if (
        debut is not None
        and fin - debut + 1
        >= args.confirmations
    ):
        suites.append((debut, fin))

    # Fusionner les episodes separes par
    # une tres courte interruption.
    episodes = []

    for debut, fin in suites:

        if (
            episodes
            and (
                instants[debut]
                - instants[episodes[-1][1]]
            ).total_seconds() <= args.fusion_s
        ):
            ancien_debut, _ = episodes[-1]
            episodes[-1] = (ancien_debut, fin)

        else:
            episodes.append((debut, fin))

    return episodes


# ==========================================
# TRAITEMENT D'UNE EXPERIENCE
# ==========================================

def traiter_experience(dossier, args):

    mesures = lire_csv(
        trouver_metriques(dossier)
    )

    phases_csv = lire_csv(
        dossier / "phases.csv"
    )

    if len(mesures) < 10 or not phases_csv:
        raise ValueError(
            "Mesures ou phases insuffisantes"
        )

    modes = {
        m["mode_qos"] for m in mesures
    }

    if len(modes) != 1:
        raise ValueError(
            "Plusieurs modes QoS dans une experience"
        )

    if args.mode not in modes:
        return None

    phases = [
        {
            "nom": p["phase"],
            "debut": instant(p["debut_utc"]),
            "fin": instant(p["fin_utc"])
        }
        for p in phases_csv
    ]

    debut_experience = min(
        p["debut"] for p in phases
    )

    fin_experience = max(
        p["fin"] for p in phases
    )

    mesures.sort(
        key=lambda m: instant(
            m["timestamp_utc"]
        )
    )

    # Ignorer la collecte avant et apres
    # les phases experimentales.
    mesures = [
        m for m in mesures
        if debut_experience
        <= instant(m["timestamp_utc"])
        < fin_experience
    ]

    if len(mesures) < 10:
        raise ValueError(
            "Pas assez de mesures dans les phases"
        )

    instants = [
        instant(m["timestamp_utc"])
        for m in mesures
    ]

    etats_bruts = [
        surcharge_observee(m, args)
        for m in mesures
    ]

    episodes = detecter_episodes(
        instants, etats_bruts, args
    )

    # Identifier les instants appartenant
    # aux episodes confirmes.
    deja_congestionne = [
        False
    ] * len(mesures)

    for debut, fin in episodes:
        for i in range(debut, fin + 1):
            deja_congestionne[i] = True

    debuts = [
        instants[d]
        for d, _ in episodes
    ]

    fins = [
        instants[f]
        for _, f in episodes
    ]

    cible_nom = (
        f"congestion_dans_{args.horizon}s"
    )

    lignes = []

    # ======================================
    # CONSTRUIRE LES EXEMPLES
    # ======================================

    for i, mesure in enumerate(mesures):

        t = instants[i]

        # Ne pas entrainer la prevention sur
        # un reseau deja en surcharge.
        if (
            deja_congestionne[i]
            or etats_bruts[i]
        ):
            continue

        # Exclure la recuperation immediate.
        if any(
            0 < (t - fin).total_seconds()
            <= args.recuperation_s
            for fin in fins
        ):
            continue

        horizon = t + timedelta(
            seconds=args.horizon
        )

        if horizon >= fin_experience:
            continue

        # Historique disponible a l'instant t.
        historique = [
            j for j in range(i + 1)
            if 0 <= (
                t - instants[j]
            ).total_seconds()
            <= args.historique_s
        ]

        if len(historique) < 3:
            continue

        duree_historique = (
            t - instants[historique[0]]
        ).total_seconds()

        if duree_historique < 2:
            continue

        # Verifier que l'horizon futur est
        # effectivement couvert par les mesures.
        dernier = bisect_left(
            instants,
            horizon,
            i + 1
        )

        if dernier >= len(instants):
            continue

        # Refuser les fenetres contenant un
        # grand trou dans les echantillons.
        indices = range(
            historique[0],
            dernier + 1
        )

        trou = any(
            (
                instants[j]
                - instants[j - 1]
            ).total_seconds() > args.trou_max_s
            for j in indices
            if j > historique[0]
        )

        if trou:
            continue

        debits = [
            float(
                mesures[j][
                    "debit_offert_switch_mbps"
                ]
            )
            for j in historique
        ]

        offert = float(
            mesure["debit_offert_switch_mbps"]
        )

        pente = (
            debits[-1] - debits[0]
        ) / duree_historique

        # Seule l'etiquette regarde le futur.
        cible = int(any(
            t < debut <= horizon
            for debut in debuts
        ))

        lignes.append({

            # Metadonnees : ne pas donner a l'IA
            "experience": dossier.name,
            "timestamp_utc": t.isoformat(),
            "phase_observee": phase_a_instant(
                t, phases
            ),
            "mode_qos": args.mode,
            "repetition": mesure["repetition"],

            # Variables explicatives
            "ratio_offert_capacite": round(
                offert / args.capacite, 5
            ),

            "utilisation_aller_pct": float(
                mesure["utilisation_aller_pct"]
            ),

            "debit_lien_mbps": float(
                mesure["debit_aller_mbps"]
            ),

            "debit_offert_moyen_3s": round(
                mean(debits), 4
            ),

            "pente_offert_mbps_s": round(
                pente, 4
            ),

            "backlog_aller_paquets": int(
                mesure["backlog_aller_paquets"]
            ),

            "pertes_netem_aller_intervalle": int(
                mesure["pertes_aller_intervalle"]
            ),

            "debit_video_mbps": round(
                float(
                    mesure["debit_camera1_mbps"]
                )
                + float(
                    mesure["debit_camera2_mbps"]
                ),
                4
            ),

            "debit_backup_mbps": float(
                mesure["debit_backup_mbps"]
            ),

            "utilisation_retour_pct": float(
                mesure["utilisation_retour_pct"]
            ),

            # Etiquette future
            cible_nom: cible
        })

    # Journal pour verifier les etiquettes
    evenements = [
        {
            "experience": dossier.name,
            "debut_utc": instants[d].isoformat(),
            "fin_utc": instants[f].isoformat(),
            "phase_debut": phase_a_instant(
                instants[d], phases
            ),
            "duree_observee_s": round(
                (
                    instants[f] - instants[d]
                ).total_seconds(),
                2
            )
        }
        for d, f in episodes
    ]

    return lignes, evenements


# ==========================================
# EXPORT CSV
# ==========================================

def ecrire_csv(chemin, lignes, colonnes):
    with open(
        chemin,
        "w",
        newline="",
        encoding="utf-8"
    ) as fichier:

        writer = csv.DictWriter(
            fichier,
            fieldnames=colonnes
        )

        writer.writeheader()
        writer.writerows(lignes)


# ==========================================
# PROGRAMME PRINCIPAL
# ==========================================

def main():

    parser = argparse.ArgumentParser(
        description="Dataset de surcharge globale"
    )

    parser.add_argument(
        "--mode",
        choices=[
            "qos_statique",
            "sans_qos",
            "sans_qos_differenciee"
        ],
        default="qos_statique"
    )

    parser.add_argument(
        "--capacite",
        type=float,
        default=10.0
    )

    parser.add_argument(
        "--horizon",
        type=int,
        default=5
    )

    parser.add_argument(
        "--marge-surcharge",
        type=float,
        default=0.05
    )

    parser.add_argument(
        "--utilisation-min",
        type=float,
        default=90.0
    )

    parser.add_argument(
        "--confirmations",
        type=int,
        default=2
    )

    parser.add_argument(
        "--fusion-s",
        type=float,
        default=3.5
    )

    parser.add_argument(
        "--recuperation-s",
        type=float,
        default=3.5
    )

    parser.add_argument(
        "--historique-s",
        type=float,
        default=3.5
    )

    parser.add_argument(
        "--trou-max-s",
        type=float,
        default=2.5
    )

    args = parser.parse_args()

    if (
        args.capacite <= 0
        or args.horizon <= 0
        or args.confirmations < 2
        or args.trou_max_s <= 0
    ):
        parser.error(
            "Parametres de configuration invalides"
        )

    # Toutes nos experiences existantes.
    dossiers = sorted(
        dossier
        for dossier in (
            set(BASE.glob("profil[1-4]_*"))
            | set(BASE.glob("progressif_*"))
        )
        if dossier.is_dir()
    )

    donnees = []
    evenements = []
    nb_experiences = 0

    cible_nom = (
        f"congestion_dans_{args.horizon}s"
    )

    print(
        "\n===== DATASET : SURCHARGE GLOBALE ====="
    )

    print("Mode QoS :", args.mode)
    print("Horizon :", args.horizon, "secondes")

    print(
        "Confirmation :",
        args.confirmations,
        "mesures consecutives"
    )

    for dossier in dossiers:

        try:
            resultat = traiter_experience(
                dossier, args
            )

            if resultat is None:
                continue

            lignes, episodes = resultat

            donnees.extend(lignes)
            evenements.extend(episodes)
            nb_experiences += 1

            positifs = sum(
                int(l[cible_nom])
                for l in lignes
            )

            print(
                f"\n{dossier.name}"
                f"\n  Exemples : {len(lignes)}"
                f"\n  Positifs : {positifs}"
                f"\n  Episodes : {len(episodes)}"
            )

            for evenement in episodes:
                print(
                    "  Debut :",
                    evenement["debut_utc"],
                    "| Phase :",
                    evenement["phase_debut"]
                )

        except (
            OSError,
            ValueError,
            KeyError,
            StopIteration
        ) as erreur:
            print(
                "EXPERIENCE IGNOREE :",
                dossier.name,
                erreur
            )

    if not donnees:
        raise RuntimeError(
            "Aucune donnee exploitable"
        )

    # ======================================
    # ENREGISTRER LE DATASET
    # ======================================

    sortie = (
        ROOT / "results/ml"
        / f"dataset_prevention_{args.mode}.csv"
    )

    sortie.parent.mkdir(
        parents=True,
        exist_ok=True
    )

    ecrire_csv(
        sortie,
        donnees,
        list(donnees[0].keys())
    )

    # Journal des vrais debuts de surcharge
    journal = (
        ROOT / "results/ml"
        / f"evenements_surcharge_{args.mode}.csv"
    )

    ecrire_csv(
        journal,
        evenements,
        [
            "experience",
            "debut_utc",
            "fin_utc",
            "phase_debut",
            "duree_observee_s"
        ]
    )

    repartition = Counter(
        int(l[cible_nom])
        for l in donnees
    )

    seuil_offert = (
        args.capacite
        * (1 + args.marge_surcharge)
    )

    configuration = vars(args) | {
        "definition_cible": (
            f"Debit offert >= {seuil_offert:.3f} "
            f"Mb/s ET utilisation >= "
            f"{args.utilisation_min}%, "
            f"pendant {args.confirmations} "
            "mesures consecutives."
        ),

        "colonnes_modele": FEATURES,
        "colonne_cible": cible_nom,
        "colonne_groupe": "experience",

        "experiences": nb_experiences,
        "episodes": len(evenements),
        "positifs": repartition[1],
        "negatifs": repartition[0],

        "note": (
            "Cible de surcharge globale du lien. "
            "Les pertes locales HTB, le debit TCP "
            "non atteint et les delais MQTT "
            "restent des indicateurs distincts. "
            "La separation train/test doit "
            "se faire par experience."
        )
    }

    sortie.with_suffix(".json").write_text(
        json.dumps(
            configuration,
            indent=2,
            ensure_ascii=False
        ),
        encoding="utf-8"
    )

    print("\n===== BILAN FINAL =====")
    print("Experiences :", nb_experiences)
    print("Episodes confirmes :", len(evenements))
    print("Exemples negatifs :", repartition[0])
    print("Exemples positifs :", repartition[1])
    print("Dataset :", sortie)
    print("Journal evenements :", journal)

    if (
        nb_experiences < 8
        or len(evenements) < 10
    ):
        print(
            "\nATTENTION : davantage d'experiences "
            "independantes sont necessaires "
            "avant une evaluation fiable."
        )


if __name__ == "__main__":
    main()
