
import argparse
import csv
import re
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Ports d'entree du switch s1
PORTS = {
    "alarme": "s1-eth1",
    "acces": "s1-eth2",
    "capteur": "s1-eth3",
    "backup": "s1-eth4",
    "camera1": "s1-eth5",
    "camera2": "s1-eth6",
}

# Les deux sens du lien central
LIENS = {
    "aller": "s1-eth7",
    "retour": "s2-eth3",
}

# Identifiants des classes de notre QoS statique
CLASSES = {
    "5:10": "securite_acces",
    "5:20": "videosurveillance",
    "5:30": "donnees_backup",
    "5:40": "autres_flux",
}


def lire_octets(interface, sens):
    chemin = Path(
        f"/sys/class/net/{interface}/statistics/{sens}_bytes"
    )
    return int(chemin.read_text().strip())


def executer_tc(*arguments):
    resultat = subprocess.run(
        ["tc", "-s", *arguments],
        capture_output=True,
        text=True,
        check=True
    )
    return resultat.stdout


def extraire_statistiques(bloc):
    envoi = re.search(
        r"Sent\s+(\d+)\s+bytes\s+(\d+)\s+pkt",
        bloc
    )
    pertes = re.search(r"\bdropped\s+(\d+)", bloc)
    limites = re.search(r"\boverlimits\s+(\d+)", bloc)
    attente = re.search(
        r"\bbacklog\s+\S+\s+(\d+)p",
        bloc
    )

    return {
        "octets": int(envoi.group(1)) if envoi else 0,
        "paquets": int(envoi.group(2)) if envoi else 0,
        "pertes": int(pertes.group(1)) if pertes else 0,
        "overlimits": int(limites.group(1)) if limites else 0,
        "backlog": int(attente.group(1)) if attente else 0,
    }


def lire_tc(interface):
    classes = {}
    fichiers_classes = executer_tc(
        "class", "show", "dev", interface
    )

    blocs = re.split(
        r"(?=^class\s)",
        fichiers_classes,
        flags=re.MULTILINE
    )

    for bloc in blocs:
        debut = re.match(r"class htb\s+(\S+)", bloc)
        if debut:
            classes[debut.group(1)] = (
                extraire_statistiques(bloc)
            )

    files = {}
    fichiers_files = executer_tc(
        "qdisc", "show", "dev", interface
    )

    blocs = re.split(
        r"(?=^qdisc\s)",
        fichiers_files,
        flags=re.MULTILINE
    )

    for bloc in blocs:
        debut = re.match(
            r"qdisc netem\s+\S+\s+parent\s+(\S+)",
            bloc
        )
        if debut:
            files[debut.group(1)] = (
                extraire_statistiques(bloc)
            )

    if not files:
        raise RuntimeError(
            f"Aucune file NetEm detectee sur {interface}"
        )

    return {
        "classes": classes,
        "files": files,
    }


def lire_etat():
    return {
        "ports": {
            nom: lire_octets(interface, "rx")
            for nom, interface in PORTS.items()
        },
        "liens": {
            sens: lire_octets(interface, "tx")
            for sens, interface in LIENS.items()
        },
        "tc": {
            sens: lire_tc(interface)
            for sens, interface in LIENS.items()
        },
    }


def difference(actuel, precedent, cle):
    if actuel is None or precedent is None:
        return None

    return max(0, actuel[cle] - precedent[cle])


def total_files(etat, sens, champ):
    return sum(
        file[champ]
        for file in etat["tc"][sens]["files"].values()
    )


def debit(octets, secondes):
    return round(
        octets * 8 / secondes / 1_000_000,
        4
    )


def main():
    parser = argparse.ArgumentParser()

    parser.add_argument("--duree", type=int, default=10)
    parser.add_argument("--intervalle", type=float, default=1)
    parser.add_argument("--capacite", type=float, default=10)
    parser.add_argument("--scenario", default="essai")
    parser.add_argument("--repetition", type=int, default=1)

    args = parser.parse_args()

    if (
        args.duree <= 0
        or args.intervalle <= 0
        or args.capacite <= 0
        or args.repetition < 1
    ):
        parser.error("Parametres invalides")

    dossier = ROOT / "results" / "ml"
    dossier.mkdir(parents=True, exist_ok=True)

    identifiant = datetime.now().strftime(
        "%Y%m%d_%H%M%S_%f"
    )

    fichier_global = (
        dossier / f"metriques_{identifiant}.csv"
    )
    fichier_classes = (
        dossier / f"classes_{identifiant}.csv"
    )

    colonnes_globales = [
        "timestamp_utc",
        "scenario",
        "repetition",
        "mode_qos",
        "debit_offert_switch_mbps",
        "debit_aller_mbps",
        "debit_retour_mbps",
        "utilisation_aller_pct",
        "utilisation_retour_pct",
        "backlog_aller_paquets",
        "backlog_retour_paquets",
        "pertes_aller_intervalle",
        "pertes_retour_intervalle",
    ]

    colonnes_globales += [
        f"debit_{nom}_mbps" for nom in PORTS
    ]

    colonnes_classes = [
        "timestamp_utc",
        "scenario",
        "repetition",
        "direction",
        "interface",
        "classe",
        "classe_id",
        "octets_intervalle",
        "paquets_intervalle",
        "debit_classe_mbps",
        "pertes_htb_intervalle",
        "overlimits_htb_intervalle",
        "pertes_netem_intervalle",
        "backlog_paquets",
    ]

    precedent = lire_etat()
    temps_precedent = time.monotonic()

    print("\n===== COLLECTEUR CYBERQOS TWIN =====")
    print("Metriques globales :", fichier_global)
    print("Statistiques QoS :", fichier_classes)

    with open(
        fichier_global, "w", newline=""
    ) as fg, open(
        fichier_classes, "w", newline=""
    ) as fc:

        writer_global = csv.DictWriter(
            fg, fieldnames=colonnes_globales
        )
        writer_classes = csv.DictWriter(
            fc, fieldnames=colonnes_classes
        )

        writer_global.writeheader()
        writer_classes.writeheader()

        fin = temps_precedent + args.duree
        numero = 0

        while time.monotonic() < fin:
            attente = min(
                args.intervalle,
                max(0, fin - time.monotonic())
            )
            time.sleep(attente)

            temps_actuel = time.monotonic()
            delta_t = temps_actuel - temps_precedent

            actuel = lire_etat()
            timestamp = datetime.now(
                timezone.utc
            ).isoformat()

            ids = set(
                actuel["tc"]["aller"]["classes"]
            )

            mode = (
                "qos_statique"
                if set(CLASSES).issubset(ids)
                else "sans_qos_differenciee"
            )

            flux = {}

            for nom in PORTS:
                variation = max(
                    0,
                    actuel["ports"][nom]
                    - precedent["ports"][nom]
                )
                flux[nom] = debit(variation, delta_t)

            debits_liens = {}
            pertes_liens = {}
            backlogs = {}

            for sens in LIENS:
                variation = max(
                    0,
                    actuel["liens"][sens]
                    - precedent["liens"][sens]
                )

                debits_liens[sens] = debit(
                    variation, delta_t
                )

                pertes_liens[sens] = max(
                    0,
                    total_files(actuel, sens, "pertes")
                    - total_files(
                        precedent, sens, "pertes"
                    )
                )

                backlogs[sens] = total_files(
                    actuel, sens, "backlog"
                )

            writer_global.writerow({
                "timestamp_utc": timestamp,
                "scenario": args.scenario,
                "repetition": args.repetition,
                "mode_qos": mode,
                "debit_offert_switch_mbps": round(
                    sum(flux.values()), 4
                ),
                "debit_aller_mbps": debits_liens["aller"],
                "debit_retour_mbps": debits_liens["retour"],
                "utilisation_aller_pct": round(
                    100 * debits_liens["aller"]
                    / args.capacite, 2
                ),
                "utilisation_retour_pct": round(
                    100 * debits_liens["retour"]
                    / args.capacite, 2
                ),
                "backlog_aller_paquets": backlogs["aller"],
                "backlog_retour_paquets": backlogs["retour"],
                "pertes_aller_intervalle": pertes_liens["aller"],
                "pertes_retour_intervalle": pertes_liens["retour"],
                **{
                    f"debit_{nom}_mbps": valeur
                    for nom, valeur in flux.items()
                },
            })

            for sens, interface in LIENS.items():
                ids_classes = (
                    list(CLASSES)
                    if mode == "qos_statique"
                    else ["5:1"]
                )

                for classe_id in ids_classes:
                    classe = actuel["tc"][sens][
                        "classes"
                    ].get(classe_id)

                    classe_avant = precedent["tc"][sens][
                        "classes"
                    ].get(classe_id)

                    file = actuel["tc"][sens][
                        "files"
                    ].get(classe_id)

                    file_avant = precedent["tc"][sens][
                        "files"
                    ].get(classe_id)

                    variation_octets = difference(
                        classe, classe_avant, "octets"
                    )

                    writer_classes.writerow({
                        "timestamp_utc": timestamp,
                        "scenario": args.scenario,
                        "repetition": args.repetition,
                        "direction": sens,
                        "interface": interface,
                        "classe": CLASSES.get(
                            classe_id, "globale"
                        ),
                        "classe_id": classe_id,
                        "octets_intervalle": variation_octets,
                        "paquets_intervalle": difference(
                            classe, classe_avant, "paquets"
                        ),
                        "debit_classe_mbps": (
                            debit(variation_octets, delta_t)
                            if variation_octets is not None
                            else ""
                        ),
                        "pertes_htb_intervalle": difference(
                            classe, classe_avant, "pertes"
                        ),
                        "overlimits_htb_intervalle": difference(
                            classe, classe_avant, "overlimits"
                        ),
                        "pertes_netem_intervalle": difference(
                            file, file_avant, "pertes"
                        ),
                        "backlog_paquets": (
                            file["backlog"]
                            if file else ""
                        ),
                    })

            fg.flush()
            fc.flush()

            numero += 1

            print(
                f"[{numero}] "
                f"Offert={sum(flux.values()):.2f} Mb/s | "
                f"Aller={debits_liens['aller']:.2f} Mb/s | "
                f"File={backlogs['aller']} pkt | "
                f"Pertes={pertes_liens['aller']}",
                flush=True
            )

            precedent = actuel
            temps_precedent = temps_actuel

    print("\n===== COLLECTE TERMINEE =====")
    print("Metriques :", fichier_global)
    print("Classes :", fichier_classes)


if __name__ == "__main__":
    main()
