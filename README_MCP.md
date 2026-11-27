# ddt4all-mcp

Fork de [DDT4ALL](https://github.com/cedricp/ddt4all) qui ajoute un **serveur MCP** : Claude peut
lire les calculateurs Renault via une interface ELM327, et modifier des options de
**configuration** sous une série de garde-fous très stricts.

Le serveur réutilise le moteur de DDT4ALL (base ECU, encodage/décodage des trames, gestion ELM)
sans son interface Qt. Code : `src/ddt4all_mcp/server.py`. Tests : `tests/mcp/`.

> ⚠️ Aucun logiciel ne rend une intervention sur un calculateur sans risque. Ce serveur réduit
> fortement les risques (voir plus bas), mais tu restes responsable de ce que tu valides.

## Installation (Windows)

```powershell
git clone https://github.com/QuentinIII/ddt4all-mcp.git C:\ddt4all-mcp
cd C:\ddt4all-mcp
python -m pip install -e ".[mcp]"
```

Python 3.10 ou plus récent est requis pour la partie MCP.

La base calculateurs `ecu.zip` n'est **pas** dans le dépôt : copie celle de ton DDT4ALL dans
le dossier indiqué par `DDT4ALL_HOME`.

## Config Claude desktop

`%APPDATA%\Claude\claude_desktop_config.json` :

```json
{
  "mcpServers": {
    "ddt4all": {
      "command": "ddt4all-mcp",
      "env": {
        "DDT4ALL_HOME": "C:\\ddt4all-mcp",
        "DDT_MCP_ALLOW_WRITE": "0",
        "DDT_MCP_WRITE_ADDRS": "26"
      }
    }
  }
}
```

Si `ddt4all-mcp` n'est pas trouvé, mets `"command": "python"` et `"args": ["-m", "ddt4all_mcp.server"]`.

| Variable | Rôle | Défaut |
|---|---|---|
| `DDT4ALL_HOME` | Dossier qui contient `ecu.zip` | dossier courant |
| `DDT_MCP_ALLOW_WRITE` | `1` = écritures de configuration possibles | `0` (lecture seule) |
| `DDT_MCP_WRITE_ADDRS` | Adresses ECU autorisées en écriture | `26` (UCH) |
| `DDT_MCP_SIMULATION` | `1` = sans matériel (tests) | `0` |

DDT4ALL et le serveur ne peuvent pas ouvrir le port COM en même temps.

## Outils exposés

| Outil | Rôle |
|---|---|
| `connect(port, speed, adapter)` | Ouvre l'interface (`COM3`, 38400, `STD`) |
| `battery_voltage()` | Tension à la prise OBD (`ATRV`) |
| `scan_ecus(project)` | Identifie les calculateurs (`X91` = Laguna III ph1) |
| `open_ecu(ecu_file)` | Charge l'ECU, ouvre la session diag |
| `list_requests(contains, kind)` | Liste lectures / écritures |
| `read(request_name)` | Une lecture décodée |
| `backup_all_reads()` | Lit tout, sauvegarde octets bruts + valeurs (`mcp_backups/`) |
| `link_test()` | 20 lectures consécutives, 0 erreur exigée |
| `describe_write(name)` | Champs, choix, valeur actuelle, raison d'un blocage |
| `prepare_write(name, field, value)` | Prépare **un** changement, n'envoie rien |
| `prepare_restore(name)` | Prépare le retour aux valeurs de la sauvegarde |
| `commit_write(token)` | Envoie la trame préparée, relit et vérifie |

## Garde-fous

Tout ce qui n'est pas explicitement autorisé est refusé.

**Jamais possible** (même écritures activées) : effacement DTC (14), reset (11), accès sécurité (27),
commandes d'actionneurs (2F), routines (31, par ex. la « virginisation » d'UCH), téléchargement / flash
(34 à 37), et tout service non listé.

**Écriture de configuration (3B / 2E)** : toutes les conditions doivent être réunies.

1. Écritures activées explicitement (`DDT_MCP_ALLOW_WRITE=1`).
2. Calculateur identifié **exactement** par le scan : une correspondance approximative de la base est refusée.
3. Calculateur dans la liste blanche (UCH par défaut). Injection, ABS, airbag, antidémarrage : non.
4. Nom de requête **et** noms de champs hors liste noire : VIN, clés/cartes, immobiliseur, codage,
   apprentissages, kilométrage, calibration, programmation, reset, usine…
5. Sauvegarde complète de l'ECU faite dans la session.
6. Test de liaison réussi : 20 lectures sans aucune erreur. Un clone ELM instable est donc écarté.
7. Tension entre 12,2 V et 14,8 V, vérifiée à la préparation **et** juste avant l'envoi.
8. Une lecture « jumelle » existe (21xx pour 3Bxx, 22xxxx pour 2Exxxx) et contient tous les champs.
9. **Trame neutre = contenu réel** : la trame reconstruite sans changement doit être identique,
   octet par octet, à ce que le calculateur renvoie. Si la définition de la base ne colle pas
   exactement à ton calculateur, rien n'est écrit. C'est ce qui empêche d'écraser le reste de la config.
10. Un seul champ par écriture, et seuls les octets de ce champ peuvent changer.
11. La trame est redécodée et doit donner exactement les valeurs voulues. Une valeur hors liste ou
    hors plage est refusée.
12. Jeton à usage unique, valable 120 s. Un mauvais jeton annule aussi la préparation en cours.
13. Juste avant l'envoi, l'ECU est relu et doit être inchangé depuis la préparation.
14. **Un seul envoi**, jamais de nouvelle tentative automatique. Le serveur relit ensuite et compare champ par champ.
15. Toutes les trames sont journalisées dans `mcp_backups/journal.jsonl`.

Côté Claude : je montre toujours le diff (`avant → après`) et j'attends ton **oui** explicite
avant `commit_write`.

## Ce qui reste de ta responsabilité

- **Batterie** : mets la voiture sur un chargeur ou un maintien de charge pendant les écritures.
- **Ne coupe pas** le contact et ne débranche pas l'interface pendant un envoi.
- **Sens des options** : le serveur garantit qu'on écrit ce qui est demandé et rien d'autre. Il ne
  peut pas savoir si l'option a du sens pour ta voiture (option sans le matériel correspondant).
- **Qualité de la base DDT** : les garde-fous 2, 8 et 9 détectent une base qui ne correspond pas
  au calculateur, mais pas une erreur de libellé dans la base elle-même.

## Tests

```bash
PYTHONPATH=src python -m pytest tests/mcp -v
```

Chaque garde-fou a son test, en simulation, sans voiture : chemin nominal, restauration, ECU
approximatif, hors liste blanche, sans sauvegarde, sans test de liaison, tension basse/haute,
chute de tension entre préparation et envoi, services interdits, liste noire, pas de lecture
jumelle, définition qui écraserait d'autres bits, valeurs invalides, jeton réutilisé/expiré,
ECU modifié entre préparation et envoi, réponse négative sans renvoi, écriture ignorée par l'ECU.

Licence : GPL-3.0-or-later, comme DDT4ALL.
