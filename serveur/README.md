# Sublime Toit – synchro (serveur du Raspberry Pi)

Synchronise la plateforme et sa carte de prospection entre les téléphones de l'équipe.
Aucun secret dans ce dossier : les comptes (codes hachés) et les données restent sur le Pi,
dans `/var/lib/sublime-synchro`.

## Installer ou mettre à jour

Sur le Pi (Raspberry Pi OS, Tailscale connecté, MagicDNS + HTTPS activés dans la console Tailscale) :

    curl -fsSL https://<site-github>/serveur/installer.sh | sudo bash -s https://<site-github>

Relancer la même commande met le serveur à jour sans toucher aux données ni aux comptes.

## Comptes

    sudo sublime-comptes ajouter yohan "Yohan Changuion" commercial
    sudo sublime-comptes ajouter david "David Debouzy" direction
    sudo sublime-comptes liste
    sudo sublime-comptes code yohan          # changer un code
    sudo sublime-comptes desactiver yohan    # téléphone perdu

## Vérifier

    systemctl status sublime-synchro         # le service tourne ?
    sudo journalctl -u sublime-synchro -n 50 # derniers échanges
    tailscale serve status                   # adresse https publiée
    sudo /opt/sublime-synchro/sauvegarde.sh  # sauvegarde manuelle

Sauvegarde automatique chaque nuit à 2 h 30 : sur la clé USB branchée au Pi
(dossier `sauvegardes-sublime`), sinon dans `/var/backups/sublime-synchro`. 30 archives gardées.

## Déménager vers un autre Pi (Pi 5)

1. Installer le nouveau Pi avec la même commande.
2. Copier `/var/lib/sublime-synchro` de l'ancien vers le nouveau (ou restaurer la dernière archive), puis `sudo chown -R sublime:sublime /var/lib/sublime-synchro`.
3. Dans la console Tailscale : supprimer l'ancien Pi, renommer le nouveau `sublime-pi`. Rien à changer sur les téléphones.
4. Effacer la carte SD de l'ancien Pi.

## Données filtrées par rôle (version 1.17.0)

Le Pi n'envoie à chaque appareil que ce que son compte a le droit de voir :

| Rôle | Reçoit |
|---|---|
| Direction | tout |
| Commercial | ses prospects, leurs RDV et chantiers, les leads entrants qui lui sont attribués, ses tâches (et les prospects liés à ses tâches) ; ni trésorerie, ni charges, ni encaissements, ni journal des autres |
| Responsable technique | tous les chantiers et les prospects liés, ses tâches |
| Opérateur | les chantiers où il est affecté, sans montant ni coût matériel, ses tâches |

À l'envoi, un appareil hors direction ne peut modifier ou supprimer que des fiches de son périmètre ; il ne peut pas toucher à la trésorerie, aux étapes, ni déposer des SMS ou des RDV au nom d'un autre. Un appareil ne peut pas écraser l'état d'un appareil enregistré au nom d'un autre compte, et une photo déposée n'est jamais remplacée.

Les SMS et l'agenda abonné de chaque personne viennent de son propre appareil ou d'un appareil de la direction (les seuls qui voient tous ses RDV).

L'anti-doublon des commerciaux interroge le Pi, qui répond seulement « déjà suivi par … », sans montrer la fiche.

## Verrouillage et appareils (version 1.19.0)

- Chaque appareil demande un code à 4-6 chiffres (ou Face ID / empreinte) à l'ouverture et après quelques minutes sans utilisation. Code oublié : le code personnel du serveur est redemandé.
- La direction voit, dans Équipe, les appareils de chacun avec leur dernière connexion, et peut en déconnecter un : à sa prochaine connexion au serveur, il efface toutes ses données. Liste gardée dans `appareils.json`.
- Téléphone perdu ou volé : déconnectez l'appareil ET changez le code personnel de la personne (`sudo sublime-comptes code <identifiant>`).
