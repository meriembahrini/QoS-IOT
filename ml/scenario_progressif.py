
import csv
import random
import re
import subprocess
import sys
import time

from datetime import datetime, timezone
from pathlib import Path

# =====================================================
# CONFIGURATION GENERALE
# =====================================================

ROOT = Path(__file__).resolve().parent.parent
PYTHON_IOT = ROOT / ".venv" / "bin" / "python"
SERVEUR = "10.0.0.7"

# Numero choisi depuis Mininet
REPETITION = int(globals().get("REPETITION", 1))

if REPETITION < 1:
    raise ValueError("REPETITION doit etre >= 1")

# Les repetitions font tourner les quatre profils
PROFIL = (REPETITION - 1) % 4 + 1

# Variation reproductible des debits et des durees
SEED = 2026 + REPETITION


def maintenant():
    return datetime.now(timezone.utc).isoformat()


# =====================================================
# DETECTION DU MODE QOS
# =====================================================

def detecter_qos():
    attendu = {"5:10", "5:20", "5:30", "5:40"}
    etats = []

    for interface in ("s1-eth7", "s2-eth3"):
        sortie = subprocess.check_output(
            ["tc", "class", "show", "dev", interface],
            text=True
        )

        classes = set(re.findall(
            r"^class htb\s+(\S+)",
            sortie,
            re.MULTILINE
        ))

        etats.append(classes)

    if all(attendu.issubset(e) for e in etats):
        return "qos_statique"

    if all(e == {"5:1"} for e in etats):
        return "sans_qos"

    raise RuntimeError(
        f"Configuration QoS inattendue : {etats}"
    )


# =====================================================
# GENERATION DES QUATRE PROFILS
# =====================================================

def generer_phases():
    rng = random.Random(SEED)

    def debit(minimum, maximum):
        return round(rng.uniform(minimum, maximum), 1)

    def duree(minimum, maximum):
        return rng.randint(minimum, maximum)

    def calme(nom):
        return (
            nom,
            duree(10, 15),
            debit(0.4, 0.8),
            debit(0.4, 0.8),
            None
        )

    # PROFIL 1 : MONTEE PROGRESSIVE
    if PROFIL == 1:
        return [
            calme("normal"),
            (
                "montee",
                duree(10, 15),
                debit(2.0, 3.0),
                debit(2.0, 3.0),
                None
            ),
            (
                "surcharge",
                duree(14, 20),
                debit(5.5, 6.5),
                debit(5.5, 6.5),
                debit(4.0, 5.0)
            ),
            calme("recuperation")
        ]

    # PROFIL 2 : CHARGE MOYENNE SANS SATURATION PREVUE
    if PROFIL == 2:
        return [
            calme("normal"),
            (
                "charge_moyenne",
                duree(12, 18),
                debit(2.0, 3.0),
                debit(2.0, 3.0),
                None
            ),
            (
                "backup_modere",
                duree(12, 18),
                debit(0.5, 0.8),
                debit(0.5, 0.8),
                debit(3.0, 4.5)
            ),
            calme("recuperation")
        ]

    # PROFIL 3 : SURCHARGE BRUTALE
    if PROFIL == 3:
        return [
            calme("normal"),
            (
                "pic_brutal",
                duree(12, 18),
                debit(5.8, 6.5),
                debit(5.8, 6.5),
                debit(4.0, 5.0)
            ),
            calme("recuperation"),
            (
                "charge_moyenne",
                duree(10, 15),
                debit(2.0, 3.0),
                debit(2.0, 3.0),
                None
            ),
            calme("fin")
        ]

    # PROFIL 4 : CAMERAS SEULES PUIS CAMERAS + BACKUP
    return [
        calme("normal"),
        (
            "videos_seules",
            duree(12, 18),
            debit(5.5, 6.5),
            debit(5.5, 6.5),
            None
        ),
        calme("pause"),
        (
            "videos_et_backup",
            duree(12, 18),
            debit(4.5, 5.5),
            debit(4.5, 5.5),
            debit(4.0, 5.0)
        ),
        calme("recuperation")
    ]


# =====================================================
# APPLICATIONS MQTT
# =====================================================

def lancer_application(hote, script, fichier_log):
    fichier = open(fichier_log, "w")

    commande = [
        str(PYTHON_IOT),
        "-u",
        str(ROOT / "iot" / script)
    ]

    processus = net[hote].popen(
        commande,
        stdout=fichier,
        stderr=subprocess.STDOUT
    )

    return processus, fichier


def arreter_application(job):
    if job is None:
        return

    processus, fichier = job

    if processus.poll() is None:
        processus.terminate()

        try:
            processus.wait(timeout=2)
        except subprocess.TimeoutExpired:
            processus.kill()
            processus.wait()

    fichier.close()


def lancer_alarme(duree, dossier):
    fichier = open(
        dossier / "alarme_continue.log", "w"
    )

    processus = net["alarme"].popen(
        [
            str(PYTHON_IOT),
            "-u",
            str(ROOT / "iot/alarme_continue.py"),
            "--duree", str(duree),
            "--intervalle", "1"
        ],
        stdout=fichier,
        stderr=subprocess.STDOUT
    )

    return processus, fichier


# =====================================================
# GENERATION DU TRAFIC IPERF3
# =====================================================

def lancer_flux(
    hote, port, debit_mbps, duree_s,
    udp, fichier_log
):
    commande = [
        "iperf3",
        "-c", SERVEUR,
        "-p", str(port),
        "-b", f"{debit_mbps}M",
        "-t", str(duree_s)
    ]

    if udp:
        commande += ["-u", "-l", "1200"]

    fichier = open(fichier_log, "w")

    processus = net[hote].popen(
        commande,
        stdout=fichier,
        stderr=subprocess.STDOUT
    )

    return processus, fichier


def terminer_flux(job):
    processus, fichier = job

    if processus.poll() is None:
        try:
            processus.wait(timeout=3)
        except subprocess.TimeoutExpired:
            processus.terminate()

            try:
                processus.wait(timeout=2)
            except subprocess.TimeoutExpired:
                processus.kill()
                processus.wait()

    fichier.close()

    if processus.returncode != 0:
        print(
            "[ATTENTION] Un flux iperf3 a echoue :",
            processus.returncode,
            flush=True
        )


# =====================================================
# EXECUTION DES PHASES
# =====================================================

def executer_phase(
    nom, duree_s, cam1, cam2, backup,
    dossier, sondes
):
    print(
        f"\n===== PHASE {nom.upper()} =====",
        flush=True
    )

    print(
        f"Camera1={cam1}M | "
        f"Camera2={cam2}M | "
        f"Backup={backup or 0}M",
        flush=True
    )

    debut = maintenant()
    flux = []

    try:
        flux.append(lancer_flux(
            "camera1", 5302, cam1, duree_s,
            True,
            dossier / f"{nom}_camera1.log"
        ))

        flux.append(lancer_flux(
            "camera2", 5303, cam2, duree_s,
            True,
            dossier / f"{nom}_camera2.log"
        ))

        if backup is not None:
            flux.append(lancer_flux(
                "backup", 5304, backup, duree_s,
                False,
                dossier / f"{nom}_backup.log"
            ))

        fin_phase = time.monotonic() + duree_s

        # Demandes de badges et mesures de capteurs
        # relancees pendant toute l'experience.
        while time.monotonic() < fin_phase:
            instant = time.monotonic()

            for nom_sonde, sonde in sondes.items():

                if instant < sonde["prochain"]:
                    continue

                ancien = sonde["job"]

                # Eviter deux instances simultanees
                if (
                    ancien is not None
                    and ancien[0].poll() is None
                ):
                    continue

                arreter_application(ancien)

                sonde["numero"] += 1

                fichier_log = dossier / (
                    f"{nom_sonde}_"
                    f"{sonde['numero']:02d}.log"
                )

                sonde["job"] = lancer_application(
                    sonde["hote"],
                    sonde["script"],
                    fichier_log
                )

                sonde["prochain"] = (
                    instant + sonde["intervalle"]
                )

            temps_restant = (
                fin_phase - time.monotonic()
            )

            if temps_restant > 0:
                time.sleep(min(0.2, temps_restant))

    finally:
        for job in flux:
            terminer_flux(job)

    fin = maintenant()

    return [
        nom,
        debut,
        fin,
        duree_s,
        cam1,
        cam2,
        backup if backup is not None else 0
    ]


# =====================================================
# PROGRAMME PRINCIPAL
# =====================================================

def main():

    if "net" not in globals():
        raise RuntimeError(
            "Lancer depuis Mininet avec runpy et net"
        )

    if not PYTHON_IOT.exists():
        raise RuntimeError(
            "Environnement Python .venv introuvable"
        )

    scripts = [
        "alarme_continue.py",
        "acces_mqtt.py",
        "capteur_mqtt.py",
        "autorisation_mqtt.py"
    ]

    for script in scripts:
        if not (ROOT / "iot" / script).exists():
            raise RuntimeError(
                f"Script IoT absent : {script}"
            )

    if not (
        ROOT / "ml/collecteur_metriques.py"
    ).exists():
        raise RuntimeError(
            "Collecteur de metriques absent"
        )

    # Verifier Mosquitto et les serveurs iperf3
    services = net["serveur"].cmd("ss -lnt")

    for port in (1883, 5302, 5303, 5304):
        if not re.search(
            rf":{port}\b", services
        ):
            raise RuntimeError(
                f"Service du port {port} absent"
            )

    mode = detecter_qos()
    phases = generer_phases()

    date = datetime.now().strftime(
        "%Y%m%d_%H%M%S"
    )

    dossier = (
        ROOT / "results/ml/experiences"
        / f"profil{PROFIL}_{mode}_r{REPETITION}_{date}"
    )

    dossier.mkdir(
        parents=True,
        exist_ok=True
    )

    duree_totale = sum(
        phase[1] for phase in phases
    )

    print("\n===== CYBERQOS TWIN : PREVENTION IA =====")
    print("Profil :", PROFIL)
    print("Repetition :", REPETITION)
    print("Seed :", SEED)
    print("QoS :", mode)
    print("Resultats :", dossier)

    collecteur = None
    applications = []

    sondes = {
        "acces": {
            "hote": "acces",
            "script": "acces_mqtt.py",
            "intervalle": 9,
            "prochain": 0,
            "numero": 0,
            "job": None
        },
        "capteur": {
            "hote": "capteur",
            "script": "capteur_mqtt.py",
            "intervalle": 21,
            "prochain": 0,
            "numero": 0,
            "job": None
        }
    }

    journal = open(
        dossier / "collecteur.log", "w"
    )

    try:
        # 1. Demarrer la collecte avant le trafic
        collecteur = subprocess.Popen(
            [
                sys.executable,
                "-u",
                str(ROOT / "ml/collecteur_metriques.py"),
                "--duree", str(duree_totale + 8),
                "--intervalle", "1",
                "--scenario", f"profil_{PROFIL}",
                "--repetition", str(REPETITION)
            ],
            stdout=journal,
            stderr=subprocess.STDOUT
        )

        time.sleep(2)

        if collecteur.poll() is not None:
            raise RuntimeError(
                "Collecteur arrete : voir collecteur.log"
            )

        # 2. Alarme active pendant toute l'experience
        applications.append(
            lancer_alarme(
                duree_totale + 10,
                dossier
            )
        )

        # 3. Serveur d'autorisation MQTT
        processus_actuels = subprocess.check_output(
            ["ps", "-eo", "args"],
            text=True
        )

        service_actif = any(
            "iot/autorisation_mqtt.py" in ligne
            for ligne in processus_actuels.splitlines()
        )

        if not service_actif:
            job = lancer_application(
                "serveur",
                "autorisation_mqtt.py",
                dossier / "autorisation_mqtt.log"
            )

            applications.append(job)
            time.sleep(1)

            if job[0].poll() is not None:
                raise RuntimeError(
                    "Serveur d'autorisation MQTT arrete"
                )

        # 4. Executer les phases et enregistrer
        # leurs horodatages reels.
        with open(
            dossier / "phases.csv",
            "w",
            newline=""
        ) as fichier:

            writer = csv.writer(fichier)

            writer.writerow([
                "profil",
                "phase",
                "debut_utc",
                "fin_utc",
                "mode_qos",
                "repetition",
                "seed",
                "duree_configuree_s",
                "camera1_mbps",
                "camera2_mbps",
                "backup_mbps"
            ])

            for parametres in phases:
                resultat = executer_phase(
                    *parametres,
                    dossier,
                    sondes
                )

                writer.writerow([
                    PROFIL,
                    resultat[0],
                    resultat[1],
                    resultat[2],
                    mode,
                    REPETITION,
                    SEED,
                    resultat[3],
                    resultat[4],
                    resultat[5],
                    resultat[6]
                ])

                fichier.flush()

        print("\nPhases terminees.", flush=True)
        print("Finalisation du collecteur...", flush=True)

        collecteur.wait(timeout=25)

        if collecteur.returncode != 0:
            raise RuntimeError(
                "Erreur de collecte : voir collecteur.log"
            )

        print("\n===== EXPERIENCE TERMINEE =====")
        print("Profil :", PROFIL)
        print("Mode QoS :", mode)
        print("Resultats :", dossier)

    finally:
        # Nettoyer les sondes et les applications
        for sonde in sondes.values():
            arreter_application(sonde["job"])

        for job in applications:
            arreter_application(job)

        if collecteur is not None:
            if collecteur.poll() is None:
                collecteur.terminate()
                collecteur.wait()

        journal.close()


main()
