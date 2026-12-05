"""CyberQoS Twin : experiences IoT variees pour le dataset de prevention.

Lancement depuis l'invite mininet> :
px __import__('runpy').run_path('/home/bahrini/Predictive-CyberQoS-Twin/ml/scenario_rampes.py', init_globals={'net':net,'REPETITION':8})
"""

import csv
import json
import random
import re
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PYTHON_IOT = ROOT / ".venv" / "bin" / "python"
IP_SERVEUR = "10.0.0.7"
REPETITION = int(globals().get("REPETITION", 8))
MODE_DEMANDE = str(globals().get("MODE_QOS", "auto"))
SEED = 7000 + REPETITION
RNG = random.Random(SEED)

if REPETITION < 5:
    raise ValueError("Utiliser REPETITION >= 5 pour ce generateur")

# Les repetitions 8, 9, 10, puis 11, 12, 13, etc.
# alternent les trois familles sans effacer les essais precedents.
FAMILLE = (REPETITION - 5) % 3
TYPE, PROFIL = [
    ("rampe_congestion_variee", 1),
    ("rampe_sans_congestion_variee", 2),
    ("backup_dominant_varie", 3),
][FAMILLE]


# Moniteur independant : uniquement le CSV de cette experience.
# Les horodatages sent_ns des applis utilisant une horloge monotone
# ne sont pas compares a l'horloge Unix.
MONITEUR_MQTT = r'''
import csv
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
import paho.mqtt.client as mqtt

sortie = Path(sys.argv[1])
pret = Path(sys.argv[2])
f = open(sortie, "w", newline="", encoding="utf-8")
w = csv.writer(f)
w.writerow(["recu_utc", "topic", "payload", "seq", "device_id", "sent_ns", "delai_ms"])
f.flush()

def on_connect(client, userdata, flags, reason_code, properties=None):
    client.subscribe("#", qos=1)

def on_subscribe(client, userdata, mid, *args):
    pret.write_text("ok", encoding="utf-8")

def on_message(client, userdata, message):
    texte = message.payload.decode("utf-8", errors="replace")
    ns_recu = time.time_ns()
    seq, device_id, sent_ns, delai_ms = "", "", "", ""
    try:
        objet = json.loads(texte)
        if isinstance(objet, dict):
            seq = objet.get("seq", "")
            device_id = objet.get("device_id", "")
            if "sent_ns" in objet:
                ns = int(objet["sent_ns"])
                ecart = ns_recu - ns
                if 0 <= ecart <= 60_000_000_000:
                    sent_ns = ns
                    delai_ms = round(ecart / 1_000_000, 3)
    except (ValueError, TypeError):
        pass
    w.writerow([
        datetime.fromtimestamp(ns_recu / 1e9, timezone.utc).isoformat(),
        message.topic, texte, seq, device_id, sent_ns, delai_ms
    ])
    f.flush()

try:
    client = mqtt.Client(
        mqtt.CallbackAPIVersion.VERSION2,
        client_id=f"cyberqos-watch-{os.getpid()}"
    )
except (AttributeError, TypeError):
    client = mqtt.Client(client_id=f"cyberqos-watch-{os.getpid()}")
client.on_connect = on_connect
client.on_subscribe = on_subscribe
client.on_message = on_message
client.connect("10.0.0.7", 1883, keepalive=30)
client.loop_forever()
'''


def utc():
    return datetime.now(timezone.utc).isoformat()


def phase(nom, video_total, backup=None, duree=None):
    """Video en UDP repartie entre cameras ; backup TCP si specifie."""
    video_total = max(0.4, video_total + RNG.uniform(-0.15, 0.15))
    part_c1 = RNG.uniform(0.36, 0.64)
    cam1 = round(video_total * part_c1, 2)
    cam2 = round(video_total - cam1, 2)
    debit_backup = None if backup is None else round(
        max(0.2, backup + RNG.uniform(-0.2, 0.2)), 2
    )
    return (
        nom,
        duree if duree is not None else RNG.randint(7, 14),
        cam1, cam2, debit_backup,
    )


def generer_phases():
    """Trajectoires aleatoires, non identiques d'une repetition a l'autre."""
    phases = [phase("normal", RNG.uniform(0.8, 1.5))]

    # Plusieurs nombres de paliers et durees possibles.
    paliers = [
        RNG.uniform(2.0, 3.4),
        RNG.uniform(3.6, 5.1),
        RNG.uniform(5.2, 6.6),
        RNG.uniform(6.8, 7.9),
        RNG.uniform(8.0, 8.8),
        RNG.uniform(8.9, 9.5),
    ]
    positions = sorted(RNG.sample(range(len(paliers)), RNG.randint(4, 6)))
    for numero, position in enumerate(positions, 1):
        phases.append(phase(f"montee_{numero}", paliers[position]))

    if FAMILLE == 0:
        # Un plateau de pre-saturation plus ou moins long.
        phases.append(phase(
            "proche_limite", RNG.uniform(9.1, 9.65),
            duree=RNG.randint(3, 7)
        ))
        # Avec ou sans backup : plusieurs causes de surcharge.
        backup1 = RNG.uniform(0.7, 2.0) if RNG.random() < 0.55 else None
        phases.append(phase(
            "saturation", RNG.uniform(10.9, 12.7), backup1,
            duree=RNG.randint(9, 16)
        ))
        phases.append(phase(
            "surcharge", RNG.uniform(11.5, 13.5),
            RNG.uniform(1.0, 3.0) if RNG.random() < 0.65 else None,
            duree=RNG.randint(8, 15)
        ))
        if RNG.random() < 0.40:
            phases.append(phase("pause_apres_pic", RNG.uniform(0.8, 1.5), duree=10))
            phases.append(phase(
                "second_pic", RNG.uniform(11.0, 13.5),
                duree=RNG.randint(8, 13)
            ))

    elif FAMILLE == 1:
        # Approche initiale semblable au positif, mais retour sous la limite.
        phases.append(phase(
            "proche_limite", RNG.uniform(9.0, 9.45),
            duree=RNG.randint(3, 7)
        ))
        # Des plateaux eleves, mais pas de saturation globale attendue.
        for numero in range(RNG.randint(2, 4)):
            phases.append(phase(
                f"plateau_{numero + 1}", RNG.uniform(8.5, 9.35),
                duree=RNG.randint(7, 15)
            ))
        phases.append(phase("descente", RNG.uniform(5.0, 7.0)))
        if RNG.random() < 0.65:
            phases.append(phase("rebond_sans_surcharge", RNG.uniform(8.1, 9.2)))

    else:
        # Backup TCP dominant : le debit demande n'est PAS le debit garanti.
        for numero, cible in enumerate((4.0, 7.0, 9.0, 12.0), 1):
            phases.append(phase(
                f"backup_{numero}", RNG.uniform(0.7, 1.3),
                backup=cible + RNG.uniform(-0.6, 0.6)
            ))
        # Un sous-cas associe une petite pointe video a un backup actif.
        # On ne presuppose pas qu'il en resultera une surcharge mesuree.
        if RNG.random() < 0.55:
            phases.append(phase(
                "backup_avec_pointe_video", RNG.uniform(2.8, 4.1),
                backup=RNG.uniform(10.0, 13.0)
            ))

    phases.append(phase("recuperation", RNG.uniform(0.8, 1.4), duree=RNG.randint(9, 13)))
    return phases


def detecter_mode_qos():
    classes_attendues = {"5:10", "5:20", "5:30", "5:40"}
    listes = []
    for interface in ("s1-eth7", "s2-eth3"):
        sortie = subprocess.check_output(
            ["tc", "class", "show", "dev", interface], text=True
        )
        listes.append(set(re.findall(r"^class htb\s+(\S+)", sortie, re.MULTILINE)))
    if all(classes_attendues.issubset(c) for c in listes):
        mode = "qos_statique"
    elif all("5:1" in c and not (c & classes_attendues) for c in listes):
        mode = "sans_qos"
    else:
        raise RuntimeError(f"Classes HTB incoherentes : {listes}")
    if MODE_DEMANDE not in ("auto", mode):
        raise RuntimeError(f"Mode demande {MODE_DEMANDE}, mode detecte {mode}")
    return mode


def verifier():
    if "net" not in globals():
        raise RuntimeError("Lancer ce script depuis mininet> avec init_globals={'net':net,...}")
    if not PYTHON_IOT.is_file():
        raise RuntimeError(f"Python .venv introuvable : {PYTHON_IOT}")
    for nom in (
        "alarme_continue.py", "acces_mqtt.py", "capteur_mqtt.py", "autorisation_mqtt.py"
    ):
        if not (ROOT / "iot" / nom).is_file():
            raise RuntimeError(f"Script IoT introuvable : {nom}")
    if not (ROOT / "ml" / "collecteur_metriques.py").is_file():
        raise RuntimeError("Collecteur introuvable")
    services = net["serveur"].cmd("ss -lnt")
    for port in (1883, 5302, 5303, 5304):
        if not re.search(rf":{port}\b", services):
            raise RuntimeError(f"Serveur indisponible : port {port}")
    return detecter_mode_qos()


def lancer(hote, commande, log, dossier):
    fichier = open(log, "w", encoding="utf-8")
    try:
        proc = net[hote].popen(
            commande, cwd=str(dossier), stdout=fichier, stderr=subprocess.STDOUT
        )
    except Exception:
        fichier.close()
        raise
    return proc, fichier


def arreter(job, attente=1):
    if job is None:
        return
    proc, fichier = job
    if proc.poll() is None:
        try:
            proc.wait(timeout=attente)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    fichier.close()


def entretenir_sondes(sondes, dossier):
    maintenant = time.monotonic()
    for sonde in sondes:
        if sonde["job"] is not None and sonde["job"][0].poll() is not None:
            arreter(sonde["job"], attente=0)
            sonde["job"] = None
        if maintenant >= sonde["prochain"] and sonde["job"] is None:
            sonde["numero"] += 1
            sonde["job"] = lancer(
                sonde["hote"],
                [str(PYTHON_IOT), "-u", str(ROOT / "iot" / sonde["script"])],
                dossier / f"{sonde['nom']}_{sonde['numero']:03d}.log",
                dossier,
            )
            sonde["prochain"] = maintenant + sonde["intervalle"]


def executer_phase(numero, params, dossier, sondes):
    nom, duree, cam1, cam2, backup = params
    print(
        f"\nPHASE {nom} ({duree}s) : camera1={cam1}M, "
        f"camera2={cam2}M, backup={backup or 0}M", flush=True
    )
    debut = utc()
    jobs = []
    flux = [("camera1", 5302, cam1, True), ("camera2", 5303, cam2, True)]
    if backup is not None:
        flux.append(("backup", 5304, backup, False))
    try:
        for hote, port, debit, udp in flux:
            cmd = [
                "iperf3", "-c", IP_SERVEUR, "-p", str(port),
                "-b", f"{debit}M", "-t", str(duree)
            ]
            if udp:
                cmd += ["-u", "-l", "1200"]
            jobs.append(lancer(
                hote, cmd,
                dossier / f"{numero:02d}_{nom}_{hote}.log", dossier
            ))
        fin = time.monotonic() + duree
        while time.monotonic() < fin:
            entretenir_sondes(sondes, dossier)
            time.sleep(min(0.2, max(0.01, fin - time.monotonic())))
    finally:
        erreurs = []
        for job in jobs:
            arreter(job, attente=3)
            if job[0].returncode != 0:
                erreurs.append(job[0].returncode)
        if erreurs:
            raise RuntimeError(
                f"Flux iperf3 en echec pendant {nom}: "
                f"codes={erreurs}; consulter les logs"
            )
    return [nom, debut, utc(), duree, cam1, cam2, backup or 0]


def main():
    mode = verifier()
    phases = generer_phases()
    duree_totale = sum(p[1] for p in phases)
    date = datetime.now().strftime("%Y%m%d_%H%M%S")
    dossier = ROOT / "results" / "ml" / "experiences" / (
        f"profil{PROFIL}_{TYPE}_{mode}_r{REPETITION}_{date}"
    )
    dossier.mkdir(parents=True, exist_ok=False)
    (dossier / "results" / "mqtt").mkdir(parents=True, exist_ok=True)
    (dossier / "configuration.json").write_text(
        json.dumps({
            "profil": PROFIL, "type": TYPE, "repetition": REPETITION,
            "seed": SEED, "mode_qos": mode, "phases_prevues": phases,
            "remarque": "Debit backup TCP configure, non garanti."
        }, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    print("\n===== CYBERQOS : NOUVELLE EXPERIENCE =====")
    print("Type :", TYPE, "| repetition :", REPETITION, "| seed :", SEED)
    print("QoS detectee :", mode)
    print("Dossier :", dossier, flush=True)

    collecteur = moniteur = alarme = autorisation = None
    sondes = [
        {"nom": "acces", "hote": "acces", "script": "acces_mqtt.py",
         "intervalle": 9, "prochain": 0, "numero": 0, "job": None},
        {"nom": "capteur", "hote": "capteur", "script": "capteur_mqtt.py",
         "intervalle": 22, "prochain": 0, "numero": 0, "job": None},
    ]
    journal = open(dossier / "collecteur.log", "w", encoding="utf-8")
    try:
        collecteur = subprocess.Popen([
            sys.executable, "-u", str(ROOT / "ml" / "collecteur_metriques.py"),
            "--duree", str(duree_totale + 18), "--intervalle", "1",
            "--scenario", TYPE, "--repetition", str(REPETITION),
        ], stdout=journal, stderr=subprocess.STDOUT)
        time.sleep(1)
        if collecteur.poll() is not None:
            raise RuntimeError("Collecteur arrete : voir collecteur.log")

        processus = subprocess.check_output(["ps", "-eo", "args"], text=True)
        if not any("iot/autorisation_mqtt.py" in x for x in processus.splitlines()):
            autorisation = lancer(
                "serveur", [str(PYTHON_IOT), "-u", str(ROOT / "iot" / "autorisation_mqtt.py")],
                dossier / "autorisation_mqtt.log", dossier
            )
            time.sleep(1)
            if autorisation[0].poll() is not None:
                raise RuntimeError("Service autorisation MQTT arrete")

        pret = dossier / "mqtt_moniteur_pret.txt"
        moniteur = lancer(
            "serveur", [str(PYTHON_IOT), "-u", "-c", MONITEUR_MQTT,
                       str(dossier / "mqtt_evenements.csv"), str(pret)],
            dossier / "mqtt_moniteur.log", dossier
        )
        for _ in range(50):
            if pret.is_file():
                break
            if moniteur[0].poll() is not None:
                raise RuntimeError("Moniteur MQTT arrete : voir mqtt_moniteur.log")
            time.sleep(0.1)
        if not pret.exists():
            raise RuntimeError("Moniteur MQTT non pret : voir mqtt_moniteur.log")

        alarme = lancer(
            "alarme", [str(PYTHON_IOT), "-u", str(ROOT / "iot" / "alarme_continue.py"),
                       "--duree", str(duree_totale + 5), "--intervalle", "1"],
            dossier / "alarme_continue.log", dossier
        )

        with open(dossier / "phases.csv", "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow([
                "phase", "debut_utc", "fin_utc", "duree_configuree_s",
                "camera1_mbps", "camera2_mbps", "backup_mbps",
                "mode_qos", "repetition", "seed"
            ])
            for numero, params in enumerate(phases):
                resultat = executer_phase(numero, params, dossier, sondes)
                writer.writerow([*resultat, mode, REPETITION, SEED])
                f.flush()

        print("\nPhases terminees. Finalisation...", flush=True)
        arreter(alarme, attente=7)
        alarme = None
        log_alarme = (dossier / "alarme_continue.log").read_text(encoding="utf-8")
        if "Termine" not in log_alarme:
            print("ATTENTION : fin autonome de l'alarme non confirmee")
        collecteur.wait(timeout=35)
        if collecteur.returncode != 0:
            raise RuntimeError("Collecteur en echec : voir collecteur.log")
        arreter(moniteur, attente=0)
        moniteur = None

        with open(dossier / "mqtt_evenements.csv", newline="", encoding="utf-8") as f:
            evenements = list(csv.DictReader(f))
        compte = Counter(m["topic"] for m in evenements)
        print("MQTT recus :", len(evenements), "| alarmes :", compte["batiment/alarme"])
        for topic, quantite in compte.most_common():
            print(" -", topic, ":", quantite)
        print("===== EXPERIENCE TERMINEE =====")
        print("Dossier :", dossier, flush=True)
    finally:
        for sonde in sondes:
            arreter(sonde["job"], attente=0)
        for job in (alarme, moniteur, autorisation):
            arreter(job, attente=0)
        if collecteur is not None and collecteur.poll() is None:
            collecteur.terminate()
            collecteur.wait()
        journal.close()


if __name__ == "__main__" or "net" in globals():
    main()
