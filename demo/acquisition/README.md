# Démo : les épisodes LeRobot arrivent dans Pixano pendant l'enregistrement (v1, rsync)

La machine d'acquisition (le robot) écrit un dossier LeRobot. Elle n'envoie aucun signal de fin
d'enregistrement. Le Mac, où tourne Pixano, **tire** ce dossier par rsync sur SSH toutes les quelques
secondes, dans un dossier miroir local. Puis il importe chaque nouvel épisode complet dans un dataset
Pixano, en mode `add`, par l'API HTTP de Pixano. Dans l'interface, on appuie sur F5 et les nouveaux
épisodes sont là, avec les deux caméras côte à côte.

```
robot : LeRobot écrit  dossier/meta, dossier/data, dossier/videos
          │  rsync sur SSH, lancé depuis le Mac (meta/ d'abord, puis data/ et videos/)
          ▼
Mac   : miroir/<dossier>/...  ──  POST /io/imports (mode add, épisodes nouveaux)  ──►  Pixano
                                                                     F5 dans le navigateur
```

Un épisode est « complet » quand LeRobot l'a inscrit dans ses métadonnées. LeRobot écrit d'abord les
fichiers de l'épisode, puis cette inscription. Le watcher copie donc `meta/` en premier : tout épisode
inscrit dans la copie a déjà ses fichiers sur le robot, et la copie suivante les ramène.

## Les fichiers du kit

| Fichier | Rôle |
| --- | --- |
| `start_pixano.sh` | Démarre Pixano depuis ce dépôt. Il initialise le dossier de données si besoin, refuse de démarrer sans `ffmpeg`/`ffprobe`, construit l'interface si elle ne l'a jamais été, et fixe `LANCE_MEM_POOL_SIZE` (2 Gio par défaut). PostgreSQL n'est pas nécessaire. |
| `watch_rsync.py` | Le watcher v1, sur le Mac. Une boucle toutes les 3 s : rsync de `meta/` (copie exacte, suppressions comprises), lecture des épisodes complets, rsync de `data/` et `videos/`, import `add` des épisodes nouveaux, attente du job. Il tient un journal dans le miroir, donc un redémarrage n'importe rien deux fois. Il reconnaît un dossier réenregistré sous le même nom et un dataset supprimé, et un dossier de session illisible n'arrête pas les autres. |
| `create_empty_dataset.py` | « Initialisation propre » : crée le dataset Pixano **vide** à partir du `meta/info.json` LeRobot, avec exactement le schéma que l'import LeRobot produirait. Le dataset est donc visible dans la bibliothèque avant le premier épisode. Facultatif : sans lui, le watcher crée le dataset au premier épisode. |
| `lerobot_folder.py` | Lecture d'un dossier LeRobot en cours d'écriture : version, épisodes complets, fichiers de chaque épisode. Bibliothèque standard seulement ; pyarrow est requis pour la v3. |
| `pixano_http.py` | Petit client HTTP de Pixano (datasets, uploads, imports, jobs). Bibliothèque standard seulement, pour être repris par le notifier v2 sur le robot. |
| `simulate_acquisition.py` | Pour répéter sans le robot : rejoue un enregistrement existant, ou enregistre avec la vraie bibliothèque LeRobot. |
| `local_demo.py` | La version locale : Pixano et le notifier sur la machine d'acquisition, lancés par une seule commande, sans SSH (dernière section). |
| `tests/` | Les tests (voir la fin). |

Toutes les commandes ci-dessous se lancent **depuis la racine du dépôt** : le worktree `demo-acq-v1`
ou `demo-acq-v2` pour la v1, **le worktree `demo-acq-v2` seulement pour la v2** (voir sa section).
Remplacez `pixano@robot` et `/chemin/enregistrement` par l'utilisateur, la machine et le dossier réels.

## Vérifications de la veille

1. **SSH sans mot de passe** depuis le Mac. Le watcher refuse d'attendre un mot de passe (`BatchMode`) :

   ```sh
   ssh -o BatchMode=yes pixano@robot true && echo OK
   # Si ça échoue : ssh-copy-id pixano@robot
   ```

2. **rsync installé sur le robot.** macOS fournit le sien (openrsync), mais le robot doit en avoir un :

   ```sh
   ssh pixano@robot rsync --version | head -1
   # Absent : sudo apt install rsync
   ```

   **Un tour de watcher contre le vrai robot**, Pixano lancé (« La démo, pas à pas », étape 1), avec un
   miroir et un dataset jetables, pour vérifier que l'openrsync du Mac et le rsync GNU du robot
   s'entendent. Ce couple n'a pas pu être testé ici (le Mac n'a que openrsync) :

   ```sh
   uv run python demo/acquisition/watch_rsync.py --source pixano@robot:/chemin/enregistrement \
       --mirror ~/pixano-essai-miroir --pixano http://127.0.0.1:7492 --dataset robot_essai --once
   echo "code $?"
   ls ~/pixano-essai-miroir/*/
   ```

   Il faut `code 0`, et `meta`, `data`, `videos` dans le miroir (avec un enregistrement qui a déjà des
   épisodes). `--once` sort avec le code 1 si le tour a affiché une erreur. Si la copie échoue,
   installer le rsync GNU sur le Mac et le désigner (`/opt/homebrew/bin` passe en général avant
   `/usr/bin` dans le `PATH`, et `rsync` est alors celui de Homebrew sans rien préciser) :

   ```sh
   brew install rsync
   uv run python demo/acquisition/watch_rsync.py --rsync /opt/homebrew/bin/rsync ...
   ```

   Ensuite, supprimer le dataset d'essai (`~/pixano-demo-data/library/robot_essai`) et le miroir
   `~/pixano-essai-miroir`.

3. **Le dossier et sa version LeRobot.** Le watcher accepte un dossier qui est un dataset LeRobot (il
   contient `meta/info.json`), ou un dossier parent dont chaque sous-dossier est un dataset (une session
   par sous-dossier) :

   ```sh
   ssh pixano@robot 'ls /chemin/enregistrement; grep -h codebase_version /chemin/enregistrement/meta/info.json /chemin/enregistrement/*/meta/info.json 2>/dev/null'
   ```

   - `"v2.1"` (ou une autre v2.x) : chaque épisode arrive dans Pixano dès qu'il est sauvegardé. C'est
     le cas de la démo.
   - `"v3.0"` : **les épisodes n'arrivent qu'à la fin de l'enregistrement**, quand le programme
     d'acquisition appelle `finalize()`. Avant, LeRobot garde la liste des épisodes en mémoire, ou dans
     un fichier parquet encore ouvert donc illisible. C'est vérifié en répétition, voir « Limites ».
     Pour voir les épisodes un par un en v3, deux solutions : le programme d'acquisition appelle
     `dataset.finalize()` puis `LeRobotDataset.resume(...)` après chaque épisode (répété ce soir : ça
     marche), ou il enregistre en v2.1.

4. **ffmpeg sur le Mac**, avec le décodeur AV1 : LeRobot encode ses vidéos en AV1 par défaut.

   ```sh
   ffprobe -version | head -1
   ffmpeg -hide_banner -decoders | grep -i dav1d
   ```

5. **Les horloges** du Mac et du robot, à quelques secondes près (`date` des deux côtés). Elles ne
   servent qu'à afficher le délai « s after the recording wrote it ».

6. **La place disque** sur le Mac (`df -h`), voir « Limites ».

7. **Une répétition complète** avec le simulateur (voir « Répéter sans le robot »), puis une avec le
   robot, en vrai, **avec son propre miroir et son propre dataset** (par exemple
   `--mirror ~/pixano-repetition-miroir --dataset robot_repetition`). La démo part ainsi d'un miroir et
   d'un journal neufs : rien de la répétition ne s'y mêle, même si le robot réutilise le nom de son
   dossier.

## La démo, pas à pas

1. **Démarrer Pixano** (terminal 1) :

   ```sh
   demo/acquisition/start_pixano.sh ~/pixano-demo-data
   ```

   Ouvrir <http://127.0.0.1:7492>. Le second argument change le port :
   `start_pixano.sh ~/pixano-demo-data 7600`.

2. **Facultatif : créer le dataset vide** (« initialisation propre »). Il faut le `meta/info.json` du
   robot. LeRobot l'écrit dès la création du dataset, avant le premier épisode. Un `info.json` d'un
   enregistrement précédent du même robot, avec les mêmes caméras et les mêmes capteurs, convient aussi.

   ```sh
   scp pixano@robot:/chemin/enregistrement/meta/info.json /tmp/info.json
   uv run python demo/acquisition/create_empty_dataset.py --data-dir ~/pixano-demo-data \
       --name robot_demo --lerobot /tmp/info.json --description "Acquisition en direct"
   ```

   F5 dans la bibliothèque : `robot_demo` apparaît, avec 0 enregistrement. Le serveur peut rester lancé
   pendant cette étape.

3. **Lancer le watcher** (terminal 2), avec le même nom de dataset :

   ```sh
   uv run python demo/acquisition/watch_rsync.py --source pixano@robot:/chemin/enregistrement \
       --mirror ~/pixano-demo-mirror --pixano http://127.0.0.1:7492 --dataset robot_demo
   ```

   `--interval 2` raccourcit la boucle (3 s par défaut). `--once` fait un seul tour, utile pour vérifier
   la connexion : il sort avec le code 1 si le tour a affiché une erreur.

4. **Le robot enregistre.** Chaque événement s'affiche sur une ligne :

   ```
   seen acq-out episode 3: 150 frames, task 'Pick the cube and place it in the box'
   copied acq-out episode 3: 3 file(s), 0.2 MB
   importing acq-out episodes 3: adding to 'robot_demo' (job PFmy3rzg2TQMrvVcdG4vTC)
   imported acq-out episodes 3: 1 record(s) in 0.5 s, 3.4 s after the recording wrote it; 'robot_demo' holds 4 record(s)
   ```

   Pendant la répétition, un épisode v2.1 est apparu dans Pixano **3 s environ après sa sauvegarde**
   (entre 2,5 et 3,1 s, boucle de 3 s, en local). Par SSH, il faut ajouter le temps de copie : environ
   0,2 Mo par épisode de 5 s avec deux caméras 320x240 en AV1.

5. **Montrer** : F5 dans la bibliothèque, le compteur augmente. Ouvrir le dataset : la liste des
   épisodes (colonne `episode_index`). Ouvrir un épisode : les deux caméras côte à côte, lecture.

6. **Arrêter** : Ctrl-C dans les deux terminaux. Le journal est à jour après chaque import, donc un
   watcher relancé reprend là où il en était.

### Ce que disent les autres lignes

| Ligne | Sens | Que faire |
| --- | --- | --- |
| `waiting <dossier>: the last line of meta/episodes.jsonl was being written` | La copie a saisi une ligne en cours d'écriture. Le watcher la retire de sa copie. | Rien : l'épisode passe au tour suivant. |
| `waiting <dossier>: meta/episodes/... cannot be read yet` | Enregistrement LeRobot v3 en cours : la liste des épisodes est illisible jusqu'au `finalize()`. | Attendre la fin de l'enregistrement. |
| `waiting <dossier>: episode N: 1 file(s) not copied yet` | L'épisode est inscrit, mais une vidéo manque encore. C'est le cas de LeRobot avec `batch_encoding_size` > 1. | Rien. |
| `error importing ... MediaResolutionError: ffprobe failed ...` juste après un `waiting ... not copied yet` | Avec `batch_encoding_size` > 1, LeRobot écrit la vidéo en place : la copie en a saisi une partie. Tant que le fichier change d'un tour à l'autre, l'échec ne compte pas. | Rien : l'épisode passe quand la vidéo est finie. |
| `busy 'robot_demo' is being modified` | Quelqu'un écrit dans le dataset (des annotations sauvegardées, un autre import). | Rien : nouvel essai au tour suivant. |
| `interrupted ... (Pixano restarted)` | Pixano a redémarré pendant l'import. | Rien : nouvel essai au tour suivant. |
| `exists 'robot_demo' was there already` | Un import `create` a trouvé le dossier du dataset sous un autre nom affiché. | Rien : le watcher passe en `add`. |
| `missing 'robot_demo' is not in Pixano any more` | Le dataset a été supprimé. | Rien : le watcher le recrée, avec tous les épisodes de son journal. |
| `replaced 'robot_demo' was created anew` | Le dataset a été supprimé puis recréé sous ce nom (par `create_empty_dataset.py`, par exemple). | Rien : le watcher y importe de nouveau tous les épisodes. |
| `recorded again <dossier> episodes N` | Les fichiers d'un épisode déjà importé ont changé : le dossier a été supprimé puis réenregistré sous le même nom. | Voir « Le robot réutilise le nom de son dossier ». |
| `warning <dossier> no longer lists episodes N, ...` | Le dossier a été réenregistré sous le même nom et compte (encore) moins d'épisodes que l'ancien : ces épisodes de l'ancien enregistrement restent dans le dataset tant que le nouveau ne les a pas remplacés. | Rien si c'est voulu ; sinon un nouveau `--dataset` et un nouveau `--mirror`. |
| `warning <dossier> episode N was recorded again shorter` | Le nouvel épisode N a moins d'images que l'ancien : son enregistrement dans Pixano garde les dernières images de l'ancien. | Donner au nouvel enregistrement un nouveau `--dataset` et un nouveau `--mirror`. |
| `error copying meta/ of ... failed (rsync exit 255)` | SSH refuse : clé absente, mauvaise machine. | Vérification 1. |
| `error copying meta/ of ... failed (rsync exit 23): ... No such file or directory` | Le dossier n'existe pas (encore) sur le robot. | Vérifier le chemin. Ce message est normal avant le début de l'enregistrement. |
| `error <session>: ...` | Un dossier de session est illisible (ligne corrompue, version de LeRobot non lue). Les autres sessions continuent. | Lire le message ; corriger ou retirer ce dossier. |
| `error Pixano does not answer at ...` | Pixano n'est pas lancé, ou ce n'est pas le bon port. | `start_pixano.sh`. Le watcher réessaie tout seul. |
| `error importing ...` | L'import a échoué pour une autre raison (message de Pixano à la suite, sur une ligne, les lignes du message séparées par `\|`). | Lire le message. L'épisode est réessayé seul. |
| `giving up <dossier> episodes N after 3 failures on the same files` | Trois échecs de suite sur les mêmes fichiers : l'épisode est mis de côté, les suivants continuent. | Corriger, puis relancer le watcher avec `--retry-given-up`. Si les fichiers de l'épisode changent, il est réessayé tout seul (ligne `retrying`). |

## Si quelque chose casse

- **Redémarrer le watcher** est sans risque : son journal
  (`~/pixano-demo-mirror/.pixano-watch-robot_demo.json`) liste les épisodes importés par dossier, et le
  job en cours. Un job en cours au moment de l'arrêt est retrouvé et compté, il n'est pas réimporté.
- **Redémarrer Pixano** est sans risque : l'import en cours devient `interrupted` et le watcher le
  relance.
- **Un import échoue sur une erreur de mémoire LanceDB** (« memory pool ») : Pixano a été lancé sans
  `LANCE_MEM_POOL_SIZE`. Un import `add` de plus de 100 Mo de lignes environ échoue alors, et laisse un
  enregistrement sans images. Relancer Pixano avec `start_pixano.sh`, qui fixe la variable. Si besoin,
  augmenter : `LANCE_MEM_POOL_SIZE=4294967296 demo/acquisition/start_pixano.sh ...`. Le watcher
  réessaie l'épisode tout seul, et l'import `add` réécrit l'enregistrement, images comprises : un import
  en échec n'est jamais noté comme importé. Si `giving up` s'est affiché entre-temps, relancer le
  watcher avec `--retry-given-up`. Le journal ne s'édite pas à la main.
- **Repartir de zéro** : arrêter le watcher, supprimer le dataset
  (`~/pixano-demo-data/library/robot_demo`) **et le miroir** (`~/pixano-demo-mirror`, qui contient le
  journal). Plus simple encore : relancer le watcher avec un nouveau `--dataset` et un nouveau
  `--mirror`. Un import interrompu ou en échec peut laisser un dossier dans
  `~/pixano-demo-data/.pixano/staging/` : Pixano le supprime à son prochain démarrage, sauf s'il peut
  servir à reprendre l'import ; Pixano arrêté, ce dossier peut être vidé à la main.
- **Le robot réutilise le nom de son dossier** : LeRobot refuse d'enregistrer dans un dossier qui
  existe, donc réenregistrer sous le même nom veut dire supprimer le dossier d'abord. Le watcher s'en
  aperçoit : la copie de `meta/` suit le robot (la liste d'épisodes de l'ancien enregistrement ne survit
  pas dans le miroir), et un épisode déjà importé dont les fichiers ont changé est réimporté
  (`recorded again`). Il remplace dans Pixano l'épisode de même numéro, puisque l'identité d'un
  enregistrement est le nom du dossier et le numéro d'épisode. Deux restes de l'ancien enregistrement
  sont possibles, vus en répétition : ses épisodes aux numéros que le nouveau n'atteint pas restent dans
  le dataset (ligne `warning ... no longer lists episodes`) ; un épisode réenregistré plus court garde
  les dernières images de l'ancien (un épisode de
  60 images réenregistré en 30 en sert encore 60), car l'import `add` réécrit les images de même numéro
  sans effacer les autres (ligne `warning`). Pour garder les enregistrements séparés : un nouveau nom de
  dossier côté robot, ou un nouveau `--dataset` avec un nouveau `--mirror`.
- **Le dataset existe déjà sous ce nom** (créé à la main, ou par `create_empty_dataset.py`) : le
  watcher y ajoute les épisodes. Un épisode déjà présent est réécrit (mêmes identifiants), il n'est pas
  dupliqué.
- **Montrer Pixano sur d'autres machines** : `PIXANO_DEMO_HOST=0.0.0.0 demo/acquisition/start_pixano.sh ...`
  ouvre le serveur au réseau local. Il n'a pas d'authentification : à réserver à un réseau de
  confiance.

## Répéter sans le robot

Deux façons d'écrire un dossier LeRobot épisode par épisode, comme le ferait le robot.

**Rejouer un enregistrement v2.x existant** (Python 3.10+ suffit, sans LeRobot). Pour chaque épisode,
les fichiers sont copiés d'abord, puis `meta/info.json` est mis à jour, puis la ligne de l'épisode est
ajoutée à `meta/episodes.jsonl`, dans l'ordre de LeRobot :

```sh
python3 demo/acquisition/simulate_acquisition.py --replay /chemin/vers/un/enregistrement_v2.1 \
    --to /tmp/acq-out --every 15
uv run python demo/acquisition/watch_rsync.py --source /tmp/acq-out --mirror /tmp/acq-mirror \
    --pixano http://127.0.0.1:7492 --dataset robot_repetition
```

Un chemin local (sans `machine:`) fait tourner rsync sans SSH.

**Enregistrer avec la vraie bibliothèque LeRobot**, avec le Python d'un environnement où LeRobot est
installé. Deux caméras 320x240 avec des images de synthèse en mouvement, un état et une action à
6 articulations. Les images arrivent en temps réel par `add_frame`, puis `save_episode` sauvegarde
l'épisode :

```sh
<python avec lerobot> demo/acquisition/simulate_acquisition.py --record --to /tmp/acq-out \
    --every 15 --episodes 6 --episode-seconds 5
```

- Avec LeRobot 0.3.x (format v2.1), chaque épisode arrive seul. La répétition de ce soir a utilisé
  lerobot 0.3.3. Attention : lerobot 0.3.3 plante avec PyAV 19 (`int(AVRational)` dans
  `get_video_info`). Ce soir, `av==15.1.0` a été installé dans l'environnement de répétition.
- Avec LeRobot 0.7 (format v3.0), rien n'arrive avant la fin. `--finalize-each-episode` appelle
  `finalize()` puis `resume()` après chaque épisode : chaque épisode arrive alors seul.
- `--batch-encoding-size 2` enregistre comme le `batch_encoding_size` de LeRobot : chaque épisode est
  inscrit tout de suite, et ses vidéos sont encodées plus tard, deux épisodes ensemble (le cas
  `waiting ... not copied yet`). Les vidéos restantes sont encodées à la fin, comme le fait le script
  d'enregistrement de LeRobot. Avec LeRobot 0.7 (v3), le simulateur refuse cette option : lerobot 0.7.0
  plante au premier lot (`TypeError` dans `_batch_save_episode_video`), vu ce soir.
- **Sur le Mac, l'enregistreur peut planter** en fermant l'encodeur AV1 de PyAV (`Trace/BPT trap: 5`,
  code de sortie -5 ; le rapport de plantage dit « Semaphore object deallocated while in use » dans
  `libSvtAv1Enc`). Ce soir : 3 plantages sur une quinzaine d'enregistrements avec lerobot 0.3.3,
  toujours quand l'encodeur se ferme, à la fin d'une vidéo. Les épisodes sauvegardés avant restent
  bons. Relancer dans un nouveau dossier, ou répéter avec `--replay` d'un enregistrement déjà fait, qui
  n'encode rien. C'est `libdispatch`, une bibliothèque de macOS : le robot sous Linux n'est pas
  concerné.

Chaque sauvegarde affiche `saved episode N at <heure unix>`, pour mesurer le délai.

### Ce qu'a montré la répétition (30 novembre, Mac, rsync local, boucle de 3 s)

| Scénario | Ce qu'on voit dans Pixano | Délai sauvegarde → visible |
| --- | --- | --- |
| LeRobot 0.3.3 (v2.1), un épisode toutes les 15 s, dataset créé vide d'abord (deux répétitions) | +1 enregistrement par épisode, 6 sur 6 puis 4 sur 4 | 2,5 à 3,1 s |
| LeRobot 0.7.0 (v3.0), défaut, 5 épisodes | rien pendant l'enregistrement, puis les 5 d'un coup après `finalize()` | 3,2 s après `finalize()` |
| LeRobot 0.7.0 (v3.0), 12 épisodes | après le 10e, un fichier `meta/episodes` existe mais reste illisible (`waiting ...`), puis les 12 d'un coup après `finalize()` | 2 s environ après `finalize()` |
| LeRobot 0.7.0 (v3.0), `--finalize-each-episode` | +1 enregistrement par épisode, 4 sur 4 | 1,4 à 3,6 s |
| Rejeu v2.1, un épisode toutes les 5 s, boucle de 2 s | +1 par épisode, 6 sur 6 | 1 à 2 s |
| Seconde passe, watcher corrigé : LeRobot 0.3.3 (v2.1), 5 épisodes toutes les 15 s, dataset créé par le watcher | +1 par épisode, 5 sur 5 | 2,5 à 2,8 s |
| LeRobot 0.3.3, `--batch-encoding-size 2`, 5 épisodes toutes les 8 s | `waiting ... not copied yet` jusqu'à l'encodage du lot, puis les épisodes 2 par 2 (0+1, 2+3), puis le 4 ; aucun abandon | 12 s pour le premier d'un lot, 1 à 3,5 s pour le second |
| LeRobot 0.3.3 : 3 épisodes de 60 images, dossier supprimé puis réenregistré sous le même nom (2 épisodes de 30 images), watcher lancé | `recorded again` puis `warning ... shorter` pour 0 et 1, leur tâche et leur longueur changent ; ils servent encore 60 images ; l'épisode 2 reste l'ancien | 3,5 s |
| Même dossier réenregistré watcher arrêté, puis `--once` | `recorded again`, l'épisode réimporté porte la nouvelle tâche | — |
| LeRobot 0.7.0 (v3.0), `--finalize-each-episode`, 4 épisodes toutes les 12 s | +1 par épisode, 4 sur 4, aucun `recorded again` malgré les fichiers v3 | 2,7 à 2,9 s |

Dans tous les cas : un redémarrage du watcher n'a rien réimporté. `GET /datasets/{id}/records` liste
les épisodes avec leur `episode_index`. Les images d'un nouvel épisode sont servies par la route
`sframes/batch` que l'interface utilise (150 images par caméra). Les identifiants sont ceux d'un import
à la main du même dossier.

## Limites connues

- **F5 obligatoire** en v1 : l'interface ne se rafraîchit pas seule. La v2 y remédiera : le serveur
  pousse les fins d'import au navigateur, et le robot pousse ses épisodes, sans copie périodique.
- **Rien n'est calculé automatiquement** sur la vidéo : les imports demandent
  `compute_embeddings: false` et `compute_statistics: false`. Pas d'embeddings, pas de statistiques,
  pas de pré-annotation.
- **La télémétrie** (état, action) est stockée dans la table `timeseries` de Pixano, mais l'interface
  ne l'affiche pas.
- **LeRobot v3** : les épisodes n'arrivent qu'au `finalize()` de l'enregistrement, sauf si le
  programme d'acquisition finalise après chaque épisode.
- **Place disque** : le miroir garde une copie des vidéos (AV1, environ 0,2 Mo par épisode ce soir).
  Pixano stocke chaque image en JPEG de qualité élevée, beaucoup plus lourd que la vidéo : 1 800 images
  320x240 (6 épisodes) occupent 25 Mo. De plus, chaque `add` garde l'ancienne version des tables
  (LanceDB) : 6 imports d'un épisode ont pris 29 Mo, contre 7,6 Mo pour 5 épisodes importés en une
  fois. Pour une vraie caméra, compter images × caméras × 50 à 80 Ko (640x480), puis multiplier par 3
  environ pour les versions. Un import interrompu ou en échec peut aussi laisser un dossier dans
  `<données>/.pixano/staging/` (voir « Repartir de zéro »). Vérifier `df -h` avant une longue session.
- **Identité d'un épisode** = nom du dossier LeRobot + numéro d'épisode, comme dans Pixano. Un dossier
  réenregistré sous le même nom remplace les épisodes de même numéro (voir « Le robot réutilise le nom
  de son dossier »). Le watcher le reconnaît aux fichiers de l'épisode (taille et date) ; un
  enregistrement qui écrirait des fichiers de même taille dans la même seconde passerait inaperçu.
- **Un dataset Pixano par configuration de robot** : toutes les sessions d'un même dataset doivent avoir
  les mêmes caméras et les mêmes capteurs.
- **Le watcher et Pixano tournent sur la même machine** : Pixano lit le miroir par son chemin.
- **SSH** : le chemin distant a été testé avec un faux `ssh` local qui lance rsync en mode serveur, pas
  contre un vrai robot Linux : seul openrsync a parlé à openrsync. Le tour de vérification de la veille
  (`--once` contre le robot) le couvre. Éviter les espaces dans le chemin distant.
- **La copie toutes les 3 s** lance un rsync de `meta/` par SSH à chaque tour, et un de `data/` et
  `videos/` quand un épisode est à importer ou que `meta/` a changé (et une fois au démarrage du
  watcher). C'est négligeable pour la démo.
- **Les dossiers de sessions** : un seul niveau. Le watcher prend le dossier lui-même, ou ses
  sous-dossiers directs.

## Les tests

```sh
uv run pytest demo/acquisition/tests
```

Ils passent par le vrai chemin : la vraie application Pixano, servie sur un port local libre, et le
vrai rsync. Les dossiers LeRobot de `tests/recordings/` sont de vrais enregistrements :
`simulate_acquisition.py --record --every 0 --episodes 2 --episode-seconds 1 --fps 15 --width 128
--height 96 --no-realtime`, avec lerobot 0.3.3 (v2.1) et lerobot 0.7.0 (v3.0), archivés en
`.tar.gz`. Les deux tests de l'enregistreur (un enregistrement simple, un enregistrement par lots de
vidéos) appellent la bibliothèque LeRobot elle-même, et ne tournent que si on leur donne son Python :

```sh
PIXANO_DEMO_LEROBOT_PYTHON=/chemin/vers/venv-lerobot/bin/python uv run pytest demo/acquisition/tests
```

## Version 2 : sans F5, Pixano est prévenu

En v2, plus rien ne tourne en boucle. Le **notifier** tourne sur le robot, à côté de l'enregistrement : le
noyau du robot le prévient quand LeRobot écrit ses métadonnées (inotify sous Linux), il envoie aussitôt
l'épisode à Pixano par HTTP, et Pixano le prévient quand l'import est fini (`GET /io/events`). De son côté,
l'interface suit les mêmes événements : la bibliothèque et l'explorateur se mettent à jour seuls, avec une
notification. Personne n'appuie sur F5.

```
robot : LeRobot écrit un épisode ──► notifier (inotify) ──► upload + POST /io/imports ──┐
          ▲                                                                              │ tunnel SSH
          └──────── fin de l'import (GET /io/events) ◄───────────────────────────────────┤ (ssh -R)
Mac   : Pixano ──► GET /io/events ──► navigateur : le nouvel épisode apparaît seul ◄─────┘
```

Le Mac ouvre un **tunnel SSH inverse** vers le robot : sur le robot, `127.0.0.1:17492` mène à Pixano sur le
Mac. Pixano reste sur `127.0.0.1` côté Mac, aucun port n'est ouvert sur le réseau, et le robot n'a besoin
d'aucun accès au Mac en dehors de ce tunnel.

**Toutes les commandes de cette section se lancent depuis la racine du worktree `demo-acq-v2`** (branche
`demo/acquisition-v2`) : le notifier n'existe que là, et seul le Pixano de cette branche annonce les fins
d'import (`GET /io/events`). Lancé depuis `demo-acq-v1`, Pixano n'a pas ce flux : le notifier attend sans
rien envoyer (`waiting for Pixano ...`), et `--check` affiche `FAILED import events`.

### Les fichiers de la v2

| Fichier | Rôle |
| --- | --- |
| `notify_episodes.py` | Le notifier, sur le robot. Il surveille le dossier d'enregistrement (un dossier LeRobot, ou un dossier parent d'une session par sous-dossier), attend que le dossier soit calme 0,5 s après une écriture, puis envoie les nouveaux épisodes complets : un upload avec `meta/` et les fichiers de ces épisodes seulement, puis un import (`create` au premier, `add` ensuite, `ids.namespace` = le nom du dossier LeRobot). Il apprend la fin de l'import par `GET /io/events`, et tient un journal : un redémarrage n'envoie rien deux fois. `--check` vérifie tout avant la démo. |
| `fs_events.py` | Les événements de fichiers sans boucle : inotify (Linux) ou kqueue (macOS), bibliothèque standard seulement. Sans l'un ou l'autre, le notifier refuse de démarrer au lieu de relire le dossier en boucle. |
| `lerobot_folder.py`, `pixano_http.py`, `watch_rsync.py` | Ceux de la v1 : lecture du dossier LeRobot, client HTTP, et le journal du watcher v1, repris tel quel (même format). |

Sur le robot, il faut **Python 3.10 ou plus** et ces **cinq fichiers** côte à côte, rien d'autre (pyarrow
seulement pour un enregistrement LeRobot v3).

### Vérifications de la veille (v2)

1. **Python sur le robot** : `ssh pixano@robot python3 --version` (3.10 ou plus). Si `python3` est plus ancien
   (Ubuntu 20.04, beaucoup de robots ROS), ou s'il lui manque pyarrow pour un enregistrement v3, prendre **le
   Python de l'environnement LeRobot du robot** : il est en 3.10 ou plus, et il a déjà pyarrow (LeRobot en
   dépend). On le trouve avec `ssh pixano@robot 'conda env list'` (par exemple
   `~/miniconda3/envs/lerobot/bin/python`) ou dans le `.venv` du dossier de LeRobot. Il remplace alors
   `python3` dans **toutes** les commandes du robot ci-dessous. Éviter `python3 -m pip install pyarrow` sur le
   Python du système : pip y manque souvent (Ubuntu 22.04) ou refuse d'installer
   (`externally-managed-environment` sous Debian 12 et Ubuntu 24.04).
2. **Copier les cinq fichiers** sur le robot, depuis la racine du dépôt :

   ```sh
   ssh pixano@robot mkdir -p pixano-notifier
   scp demo/acquisition/{notify_episodes,fs_events,lerobot_folder,pixano_http,watch_rsync}.py pixano@robot:pixano-notifier/
   ```

3. **Pixano sur le Mac** (terminal 1) : `demo/acquisition/start_pixano.sh ~/pixano-demo-data`.
4. **Le tunnel** (terminal 2, il reste ouvert) :

   ```sh
   ssh -N -o ExitOnForwardFailure=yes -o ServerAliveInterval=15 -o ServerAliveCountMax=3 \
       -R 17492:127.0.0.1:7492 pixano@robot
   ```

   C'est `ssh -R 17492:127.0.0.1:7492 pixano@robot` avec trois options utiles. `-N` : pas de shell, le terminal
   ne sert qu'au tunnel. `ExitOnForwardFailure=yes` : si le tunnel ne peut pas s'ouvrir sur le robot (le port
   17492 encore pris par un ancien tunnel, ou un sshd qui refuse les tunnels : voir « Si quelque chose casse
   (v2) »), ssh s'arrête avec `Error: remote port forwarding failed for listen port 17492`. Sans cette option,
   ssh reste ouvert **sans tunnel** et ne dit rien de visible : vu en répétition. `ServerAlive*` : une coupure
   réseau est détectée en 45 s au plus. Si Pixano tourne sur un autre port que 7492, changer le second nombre.
5. **La vérification complète, depuis le robot**, tunnel ouvert :

   ```sh
   ssh pixano@robot python3 pixano-notifier/notify_episodes.py --check --watch /chemin/enregistrement --dataset robot_demo
   ```

   Il faut quatre lignes `ok` (code de sortie 0) :

   ```
   ok file events: inotify heard a file written
   ok folder /chemin/enregistrement: no LeRobot folder yet (the notifier waits for one)
   ok Pixano answers at http://127.0.0.1:17492 (0 dataset(s))
   ok import events at http://127.0.0.1:17492/io/events: streaming
   ```

   `FAILED file events` : inotify n'est pas utilisable (une limite du noyau, `fs.inotify.max_user_instances`).
   `FAILED Pixano` ou `FAILED import events` : le tunnel n'est pas ouvert, ou Pixano n'est pas lancé, ou c'est
   un Pixano sans `GET /io/events` (lancer celui de cette branche). Pour un enregistrement v3, la ligne
   `folder` demande aussi pyarrow (`python3 -c "import pyarrow"` sur le robot).

### La démo, pas à pas (v2)

1. **Pixano** (terminal 1) et **le tunnel** (terminal 2), comme la veille.
2. **Ouvrir Pixano dans le navigateur** : <http://127.0.0.1:7492>, sur la bibliothèque.
3. **Lancer le notifier sur le robot** (terminal 3) :

   ```sh
   ssh -t pixano@robot python3 pixano-notifier/notify_episodes.py --watch /chemin/enregistrement --dataset robot_demo
   ```

   `-t` fait passer Ctrl-C au notifier, qui s'arrête proprement. Le dossier peut ne pas exister encore : le
   notifier l'attend. Au démarrage, il envoie d'abord les épisodes complets déjà dans le dossier et pas encore
   envoyés.

   **`--watch` ne désigne que l'enregistrement de la démo** : le dossier LeRobot que l'enregistrement va créer
   (il peut ne pas exister encore), ou un dossier parent neuf et vide où le robot créera ses sessions. Tout ce
   qui est déjà dessous part au démarrage, avant le direct : les épisodes d'une répétition arriveraient dans
   le dataset de la démo, et une ancienne session d'une autre configuration du robot (autres caméras, autres
   capteurs) créerait le dataset avec son schéma, puis les épisodes de la démo y échoueraient (`error
   importing ...`, puis `giving up`).
4. **Le robot enregistre.** Chaque événement s'affiche sur une ligne (répétition du 30 novembre) :

   ```
   seen session_01 episode 3: 150 frames, task 'Pick the cube and place it in the box'
   uploaded session_01 episodes 3: 7 file(s), 0.2 MB in 0.0 s
   importing session_01 episodes 3: adding to 'robot_demo' (job ea49gpPtFVFw7rukDQiDYq)
   imported session_01 episodes 3: 1 record(s) in 0.5 s, 1.1 s after LeRobot listed it; 'robot_demo' holds 4 record(s)
   ```

5. **Ce que voient les collègues, sans F5** : le premier épisode crée le dataset, qui apparaît seul dans la
   bibliothèque. Dans l'explorateur du dataset, chaque nouvel épisode apparaît seul, environ **1 s après sa
   sauvegarde** par LeRobot, avec une notification en bas à gauche (« New recording in robot_demo
   (1 record) »). Ouvrir un épisode : les deux caméras côte à côte, lecture.
6. **Arrêter** : Ctrl-C dans le terminal 3 (notifier), puis le 2 (tunnel), puis le 1 (Pixano).

**Le dataset vide** (`create_empty_dataset.py`, « initialisation propre ») : il est créé par Python, sans
import, donc Pixano n'envoie aucun événement et la bibliothèque ne le montre qu'après **un F5**. Ensuite, tout
arrive seul. Pour n'avoir aucun F5, ne pas le créer : le premier épisode crée le dataset, et la bibliothèque le
montre seule.

### Ce que disent les lignes (v2)

Les lignes `waiting`, `busy`, `interrupted`, `exists`, `missing`, `replaced`, `recorded again`, `warning`,
`error importing` et `giving up` ont le même sens qu'en v1 (voir plus haut). Les nouvelles :

| Ligne | Sens | Que faire |
| --- | --- | --- |
| `connected to http://127.0.0.1:17492/io/events: ...` | Le notifier suit les fins d'import de Pixano. Il n'envoie rien avant cette ligne. | Rien. |
| `disconnected from ...: Pixano ended the stream; opening it again` | Pixano s'est arrêté, ou le tunnel est tombé. | Voir « Si le tunnel tombe ». |
| `unreachable import events at ...: [Errno 111] Connection refused; trying again, every 5 s at most` | Pas de Pixano au bout du tunnel. Le notifier réessaie toutes les 5 s au plus. | Rouvrir le tunnel, relancer Pixano. |
| `waiting for Pixano at ...: episodes are ready, and go once its import events are connected` | Des épisodes attendent la reconnexion. Ils partent seuls dès la ligne `connected`. | Rien, une fois le tunnel rouvert. |
| `waiting <dossier>: episode N: <fichier> is being written` | Le fichier de l'épisode vient d'être écrit et grandit peut-être encore (vidéo encodée après l'inscription de l'épisode, `batch_encoding_size` > 1). L'épisode part quand le fichier n'a pas changé depuis 0,5 s. | Rien. |
| `uploaded <dossier> episodes N: ...` | Les fichiers de l'épisode sont arrivés sur le Mac, octets vérifiés. | Rien. |
| `error sending <dossier> episodes N: ...` | L'upload a échoué (fichier changé pendant l'envoi, taille différente). Compté comme un échec ; ce dossier réessaie dans 3 s, les autres continuent. | Rien, sauf s'il se répète. |
| `busy 'robot_demo' is being modified; ... sent again in 2 s` | Comme en v1. La pause double tant que le dataset reste occupé : 2 s, 4 s, puis 5 s. | Rien. |
| `unreachable Pixano does not answer at ...` | Une requête n'a pas abouti : tunnel coupé, Pixano arrêté, réponse coupée en route, ou un autre programme qui répond à cette adresse. Nouvel essai après 1 s, puis 2 s, 4 s, 5 s au plus, et aussitôt la ligne `connected`. | Comme `unreachable import events`. |
| `error <Type>: ...; trying again, every 5 s at most` | Une erreur imprévue (dossier illisible, réponse inattendue). Le notifier ne s'arrête pas : il réessaie, 5 s au plus entre deux essais. | Lire le message ; s'il dure, corriger la cause (droits du dossier, par exemple). |
| `error: another notifier uses ~/.pixano-notifier/notify-robot_demo.json ...` | Un notifier tourne déjà pour ce dataset sur le robot (une autre session SSH). | L'arrêter (`pkill -f notify_episodes.py` sur le robot), ou garder celui-là. |
| `error: inotify cannot be used on this machine: ...` | Pas d'événements de fichiers : le notifier refuse de démarrer, il ne relit jamais le dossier en boucle. | Lire le message (limite du noyau). En secours : le watcher v1. |

Un dossier dont les imports échouent attend 3 s entre deux essais et passe après les autres dossiers : il ne
retarde pas l'enregistrement en direct, et ses épisodes sont abandonnés après trois échecs (`giving up`).

### Si quelque chose casse (v2)

- **Le tunnel tombe** : le notifier continue. Il écrit `disconnected` puis `unreachable import events`, et
  les épisodes enregistrés entre-temps attendent (`waiting for Pixano`). Relancer la commande du tunnel dans le
  terminal 2 : moins de 5 s plus tard, le notifier écrit `connected` et envoie les épisodes en attente en un
  seul import. En répétition, avec le tunnel coupé (ssh arrêté) pendant deux épisodes : reconnecté 1 s après
  la réouverture, les deux épisodes importés ensemble 2 s après, puis les suivants en direct.
  **Après une coupure du réseau** (Wi-Fi perdu, câble débranché) plutôt qu'un ssh arrêté, rien ne ferme les
  connexions : le notifier ne s'en aperçoit qu'après 45 s de silence du flux d'événements, et une requête en
  cours peut attendre jusqu'à 30 s avant d'échouer. Côté Mac, ssh abandonne aussi au bout de 45 s
  (`ServerAlive*`). Le réseau revenu, relancer le tunnel : tout repart seul, sauf si le robot garde l'ancien
  port (point suivant).
- **`remote port forwarding failed for listen port 17492`** : après une coupure brutale du réseau, le sshd du
  robot peut garder l'ancien tunnel un moment. Prendre un autre port pour le nouveau tunnel (`-R
  17493:127.0.0.1:7492`) et relancer le notifier avec `--pixano http://127.0.0.1:17493` : le journal évite tout
  doublon. **Si l'erreur revient sur un autre port**, c'est le sshd du robot qui refuse les tunnels inverses :
  regarder `AllowTcpForwarding` (il faut `yes` ou `remote`), `DisableForwarding` et `PermitListen` dans sa
  configuration (`ssh pixano@robot 'grep -iE "forwarding|permitlisten" /etc/ssh/sshd_config
  /etc/ssh/sshd_config.d/*'`). Sans droit de la changer : le watcher v1, qui n'a besoin que de SSH (dernier
  point).
- **La session SSH du notifier tombe** (terminal 3) : le notifier s'arrête avec elle. Relancer la même
  commande : il reprend où il en était, rien n'est envoyé deux fois, et un import en cours au moment de l'arrêt
  est retrouvé (sa fin est relue une fois), pas renvoyé. Pour qu'il survive à la session :
  `ssh pixano@robot 'nohup python3 pixano-notifier/notify_episodes.py --watch /chemin/enregistrement --dataset robot_demo > pixano-notifier/notifier.log 2>&1 &'`,
  puis `ssh pixano@robot tail -f pixano-notifier/notifier.log` ; l'arrêter avec `pkill -f notify_episodes.py`
  (dans ce cas Ctrl-C ne l'atteint pas).
- **Pixano redémarre** : l'import en cours devient `interrupted`, le notifier le renvoie dès que Pixano
  répond. Le navigateur se reconnecte seul.
- **Repartir de zéro** : arrêter le notifier, supprimer le dataset dans Pixano **et** le journal du robot
  (`~/.pixano-notifier/notify-robot_demo.json`). Plus simple : un nouveau `--dataset`, qui a son propre journal.
  Un dataset supprimé alors que le journal le connaît est recréé avec tous les épisodes (ligne `missing`).
  Dans les deux cas, le notifier renvoie **tout ce qui est encore sous `--watch`** : pour ne pas mêler
  l'ancien enregistrement au nouveau, le déplacer, ou donner à `--watch` un dossier neuf.
- **En dernier recours** : le watcher v1 marche toujours, sans rien sur le robot, et **contre le Pixano de
  ce worktree il ne demande pas de F5** : ses imports passent par le même serveur, qui en annonce la fin à
  l'interface. Seule la détection redevient une boucle (rsync toutes les 3 s, depuis le Mac). Vérifié le
  30 novembre dans un Chrome sans interface : chaque épisode apparaît seul dans l'explorateur ouvert, environ
  2 s après sa sauvegarde. Pixano reste lancé ; arrêter le notifier, puis, dans un nouveau terminal, avec un
  nouveau dataset (le journal du notifier reste sur le robot, celui du watcher dans son miroir) :

  ```sh
  uv run python demo/acquisition/watch_rsync.py --source pixano@robot:/chemin/enregistrement \
      --mirror ~/pixano-demo-mirror --pixano http://127.0.0.1:7492 --dataset robot_demo_v1
  ```

### Répéter sur le Mac seul (v2)

Sur macOS, le notifier utilise kqueue : tout se répète sur le Mac, sans robot ni tunnel, avec le Python du Mac
(3.10 ou plus).

```sh
demo/acquisition/start_pixano.sh ~/pixano-repetition 7600                                     # terminal 1
curl -N http://127.0.0.1:7600/io/events                                                       # terminal 2, facultatif
python3 demo/acquisition/notify_episodes.py --watch /tmp/acq-out --pixano http://127.0.0.1:7600 \
    --dataset robot_repetition --state-dir /tmp/acq-state                                      # terminal 3
python3 demo/acquisition/simulate_acquisition.py --replay /chemin/vers/un/enregistrement_v2.1 \
    --to /tmp/acq-out/session_01 --every 15                                                    # terminal 4
```

Ou enregistrer avec la vraie bibliothèque LeRobot (terminal 4) :
`<python avec lerobot> demo/acquisition/simulate_acquisition.py --record --to /tmp/acq-out/session_01 --every 15 --episodes 6 --episode-seconds 5`.
Dans `curl -N`, chaque épisode donne un événement `running` puis un `done` avec `"records": 1`.

### Ce qu'a montré la répétition v2 (30 novembre)

| Scénario | Résultat | Délai depuis la sauvegarde de l'épisode |
| --- | --- | --- |
| Mac (kqueue), LeRobot 0.3.3 (v2.1), 6 épisodes de 150 images toutes les 17 s, notifier arrêté après l'épisode 1 et relancé après la sauvegarde du 2 | 6 sur 6, un `done` par épisode (`records: 1`), 150 images servies par caméra et par épisode, 6 imports au total : rien d'envoyé deux fois | jusqu'à l'événement `done` : 0,97 à 1,22 s ; 2,7 s pour l'épisode enregistré notifier arrêté |
| Conteneur Linux (inotify, Python 3.10.22), rejeu de cet enregistrement toutes les 10 s dans un dossier du conteneur, vers le Pixano du Mac, notifier relancé en cours | 6 sur 6, idem | jusqu'à l'événement `done` : 0,96 à 1,23 s ; 1,8 s pour l'épisode enregistré notifier arrêté |
| Conteneur Linux comme « robot », **vrai tunnel `ssh -R`** depuis le Mac, notifier avec son adresse par défaut ; tunnel coupé après l'épisode 1, rouvert après la sauvegarde du 3 | `--check` : 4 `ok` ; épisodes 2 et 3 importés ensemble 2 s après la réouverture, puis 4 et 5 en direct | jusqu'à la ligne `imported` du notifier : 0,9 à 1,2 s en direct |
| Explorateur ouvert dans Chrome (sans interface), rejeu toutes les 8 s | les enregistrements 2 à 6 apparaissent seuls, sans rechargement ni navigation, notification affichée | jusqu'à l'affichage dans l'explorateur : 1,10 à 1,15 s |
| Mac, LeRobot 0.7.0 (v3.0) avec `--finalize-each-episode`, 4 épisodes toutes les 12 s | 4 sur 4, un import par épisode : l'upload contient tout `meta/` et les seuls fichiers du nouvel épisode | jusqu'à la ligne `imported` du notifier : 0,9 à 1,4 s |
| Seconde passe, notifier corrigé. Mac (kqueue), LeRobot 0.3.3 (v2.1), 5 épisodes de 150 images toutes les 17 s, notifier arrêté après l'épisode 1 et relancé après la sauvegarde du 2 | 5 sur 5, un `running` et un `done` par épisode (`records: 1`), 150 images servies par caméra, 5 imports au total ; notifier au repos 25 s : aucune requête | jusqu'à l'événement `done` : 0,92 à 1,23 s ; 1,7 s pour l'épisode enregistré notifier arrêté |
| LeRobot 0.3.3, `--batch-encoding-size 2`, 4 épisodes toutes les 8 s | `waiting ... not written yet`, puis `waiting ... is being written` pendant l'encodage, puis chaque épisode importé une fois, aucune ligne `error` | jusqu'à la ligne `imported` : 1,0 à 2,0 s après l'inscription de l'épisode |
| Une ancienne session aux vidéos coupées (`a_broken`, 6 épisodes) à côté de la session en direct (`b_live`, rejeu toutes les 10 s) | `b_live` : 6 sur 6 en direct pendant que `a_broken` échoue (13 imports en échec) puis est abandonnée (`giving up`) | `b_live`, jusqu'à l'événement `done` : 0,90 à 1,00 s |
| Conteneur Linux (inotify, Python 3.10.22), rejeu toutes les 8 s dans le conteneur, notifier relancé en cours, vers le Pixano du Mac | 6 sur 6, 6 imports au total | jusqu'à l'événement `done` : 0,97 à 1,07 s ; 1,8 s pour l'épisode enregistré notifier arrêté |

### Limites connues (v2)

- **LeRobot v3** : comme en v1, les épisodes n'arrivent qu'au `finalize()`, sauf si le programme
  d'acquisition finalise après chaque épisode (répété ce soir avec lerobot 0.7.0 : un fichier de données, un
  fichier d'épisodes et une vidéo par caméra et par épisode, envoyés épisode par épisode). pyarrow est
  nécessaire : sans lui, le notifier écrit `error <dossier>: ... run the notifier with the Python of the LeRobot
  environment ...` pour ce dossier, et les autres dossiers continuent. Le Python de l'environnement LeRobot l'a
  (voir « Vérifications de la veille (v2) »).
- **Pixano n'entend que ses propres imports** : les événements vivent dans la mémoire du serveur (raccourci de
  démo, voir `src/pixano/api/io_events.py`). Un import lancé par la ligne de commande n'est pas annoncé.
- **Chaque import renvoie tout `meta/`** (quelques Ko par épisode, `episodes_stats.jsonl` grossit avec
  l'enregistrement) : négligeable pour la démo.
- **`--transport path`** (Pixano lit le dossier lui-même, même machine ou montage NFS, avec `--server-path` pour
  le chemin vu par Pixano) : Pixano lit alors `meta/episodes.jsonl` en direct ; une ligne en cours d'écriture
  pendant l'import le fait échouer (réessayé). L'upload, par défaut, n'a pas ce défaut.
- **Le dataset créé par Python** demande un F5 (voir plus haut).
- **Les vidéos encodées plus tard** (`batch_encoding_size` > 1) : l'épisode attend que sa vidéo existe
  (`waiting ... not written yet`), puis qu'elle n'ait pas changé depuis 0,5 s (`waiting ... is being written`) :
  il part une fois la vidéo finie, sans import en échec. Répété ce soir avec le vrai enregistreur (lerobot
  0.3.3, `--batch-encoding-size 2`), voir le tableau. Pour la démo, `batch_encoding_size` = 1 (le défaut de
  LeRobot) reste le plus direct : chaque épisode arrive dès sa sauvegarde.

### Les tests (v2)

```sh
uv run pytest demo/acquisition/tests
```

`test_fs_events.py` écrit de vrais fichiers sous kqueue (Mac) et, si Docker et l'image `python:3.10-slim` sont
là, relance les mêmes tests dans un conteneur Linux jetable (inotify, Python 3.10), qui importe aussi le
notifier ; sans réseau pour y installer pytest, ce test est sauté. `test_notify_episodes.py` fait tourner le
notifier contre la vraie application Pixano : un dossier qui grandit, un redémarrage sans doublon, Pixano
injoignable puis présent, une vidéo écrite après l'inscription de son épisode (copiée d'un coup, ou encodée en
place pendant une seconde), une session dont les imports échouent à côté de la session en direct, une erreur
imprévue, un dataset supprimé notifier arrêté, un dataset occupé (pause qui double), un import interrompu,
Pixano tué (SIGKILL) au milieu d'un import puis relancé (un vrai processus `pixano server run`), un import en
cours au redémarrage, le transport `path`, des sessions, un dossier v3, un dossier v3 sans pyarrow, la ligne de
commande arrêtée par SIGTERM. Il vérifie aussi, sur le vrai importeur, qu'un upload qui ne contient que les
fichiers des nouveaux épisodes (avec tout `meta/`) s'importe, en v2.1 et en v3. `test_pixano_http.py` vérifie
qu'une réponse coupée en route, ou qui n'est pas du JSON, compte comme un Pixano injoignable.

## Version locale : Pixano sur la machine d'acquisition, sans SSH

Pixano tourne sur la machine même où LeRobot enregistre. Rien ne passe par SSH : le notifier et Pixano se
parlent sur cette machine (`127.0.0.1`), et le navigateur s'ouvre sur cette machine, ou depuis le réseau local
avec `--lan`.

```
machine d'acquisition :
  LeRobot écrit un épisode ──► notifier (inotify) ──► upload + POST /io/imports ──► Pixano
                                   ▲                                                   │
                                   └──────── fin de l'import (GET /io/events) ◄────────┤
  navigateur : le nouveau record apparaît seul, prêt à annoter ◄────────────────────────┘
```

**Pixano est prévenu par une requête HTTP POST.** Le notifier envoie les fichiers de l'épisode
(`POST /io/uploads`, puis un `PUT` par fichier), puis demande l'import (`POST /io/imports` : `create` au premier
épisode, `add` ensuite).
- **Pas de WebSocket** : rien n'a besoin d'un canal ouvert dans les deux sens.
- **Les Server-Sent Events servent dans l'autre sens** : Pixano annonce la fin de chaque import au navigateur, et
  au notifier (`GET /io/events`).

**Le notifier envoie ce POST** parce que le logiciel d'acquisition ne signale pas la fin d'un épisode. Le noyau
le prévient quand LeRobot inscrit l'épisode dans `meta/`, et il ne relit jamais le dossier en boucle.

### Installer sur la machine d'acquisition

Il faut le wheel de Pixano construit depuis cette branche (`uv build --wheel`, les deux interfaces dedans) et
les fichiers du kit côte à côte dans un même dossier :
- `local_demo.py`, `notify_episodes.py`, `fs_events.py`, `lerobot_folder.py`, `pixano_http.py`,
  `watch_rsync.py` ;
- `simulate_acquisition.py`, pour répéter sans le robot.

Les commandes suivantes ont été vérifiées le 1er décembre, sur `python:3.10-slim`, Ubuntu 22.04 (Python
3.10.12) et Debian 13 (Python 3.13.5) :

```sh
sudo apt install python3-venv ffmpeg
python3 -m venv ~/pixano-demo-venv
~/pixano-demo-venv/bin/pip install ./pixano-0.9.0.dev0-py3-none-any.whl
```

- **`python3-venv`** : sans lui, `python3 -m venv` échoue avec `ensurepip is not available`.
- **`ffmpeg`** (avec ffprobe) : les ffmpeg d'Ubuntu 22.04 (4.4.2) et de Debian 13 (7.1.5) décodent l'AV1 avec
  libdav1d. Leurs dépendances apportent aussi `libgl1`, dont ffprobe a besoin. OpenCV, lui, n'est pas sur le
  chemin de la démo.
- **`pip install`** télécharge environ 289 Mo depuis PyPI ; le venv pèse environ 1 Go. Ni Node, ni PostgreSQL,
  ni Docker.
- **Sans internet** sur la machine : sur un poste qui en a, préparer un dossier de wheels pour sa plateforme
  (par exemple `pip download --only-binary=:all: --platform manylinux_2_28_x86_64 --python-version 310
  --implementation cp -d wheelhouse pixano-0.9.0.dev0-py3-none-any.whl`), puis sur la machine
  `pip install --no-index --find-links wheelhouse ./pixano-0.9.0.dev0-py3-none-any.whl`. Vérifié dans un
  conteneur sans réseau.

### Le lanceur : `local_demo.py`

Une commande démarre Pixano, attend qu'il réponde, puis démarre le notifier pointé sur lui :

```sh
~/pixano-demo-venv/bin/python local_demo.py --watch /chemin/enregistrement --dataset robot_demo
```

```
Pixano is starting (its log: /home/robot/pixano-demo-data-server.log)...
Pixano: http://127.0.0.1:7492  (open it in a browser on this machine)
Watching /chemin/enregistrement: each new episode goes to 'robot_demo'. Ctrl-C stops both.
... watching /chemin/enregistrement (inotify) for 'robot_demo' at http://127.0.0.1:7492, sending by upload (...)
... connected to http://127.0.0.1:7492/io/events: Pixano tells this notifier when an import ends
... seen session_01 episode 0: 150 frames, task 'Pick the cube and place it in the box'
... imported session_01 episodes 0: 1 record(s) in 0.8 s, 1.3 s after LeRobot listed it; 'robot_demo' holds 1 record(s)
```

- **Le Python** : celui de l'environnement où Pixano est installé. Le lanceur prend la commande `pixano` à côté
  de ce Python, et lance le notifier avec lui.
- **Le terminal ne montre que le notifier**, une ligne par étape de chaque épisode. La sortie de Pixano va dans
  `<dossier de données>-server.log`.
- **`--data`** : le dossier de données de Pixano. Par défaut `~/pixano-demo-data`, initialisé au premier
  lancement.
- **`--lan`** : Pixano répond aussi aux autres machines du réseau local, sans mot de passe. Le lanceur affiche
  l'adresse à ouvrir.
- **`--niceness`** (10 par défaut) : Pixano laisse la priorité à l'enregistrement, car l'import extrait les
  images avec ffmpeg. `0` l'annule.
- **`--port`** (7492 par défaut) et **`--state-dir`** (le journal du notifier, `~/.pixano-notifier` par défaut).
- **`LANCE_MEM_POOL_SIZE`**, posé devant la commande, remplace les 2 Gio par défaut (par exemple `4294967296`
  pour de longs épisodes).
- **L'arrêt** : Ctrl-C, `kill`, Ctrl-\ ou la fermeture du terminal atteignent le lanceur, qui transmet un SIGTERM
  à Pixano et au notifier. Un second Ctrl-C ne coupe pas l'arrêt, et ce qui tourne encore après 15 s est tué,
  avec un message. Sous Linux, les deux s'arrêtent aussi si le lanceur est tué (`kill -9`). Si l'un des deux
  s'arrête seul, le lanceur arrête l'autre et affiche la fin du journal de Pixano.
- **Les refus et les avertissements** :
  - il refuse un port déjà servi ;
  - il prévient si ffmpeg n'a pas de décodeur AV1 logiciel (libdav1d ou libaom-av1) ;
  - il ignore un proxy posé dans le shell, comme le notifier.

### Ce qu'on voit (répété le 1er décembre sur Linux, dans un Chrome sans interface)

- **La bibliothèque**, ouverte avant le premier épisode : le dataset y apparaît seul, environ 1,7 s après la
  sauvegarde, avec la notification « New recording in robot_demo (1 record) ».
- **L'explorateur** : chaque épisode suivant apparaît seul, 1,3 à 1,5 s après sa sauvegarde. Avec de vrais
  épisodes LeRobot 0.3.3 de 20 s en 640x480 sur deux caméras, il faut 2,6 à 2,9 s.
- **Un record s'ouvre dans l'espace de travail vidéo** : les deux caméras défilent avec la ligne de temps.
  - Les outils sont là : boîte, polygone, polyligne, pinceau.
  - Une boîte dessinée puis enregistrée est bien en base.
  - La segmentation et le suivi automatiques sont grisés : ils demandent un serveur d'inférence.

Les points à connaître pour présenter :
- **Voir le nouvel épisode en premier** : dans l'explorateur, trier par `CREATED AT` décroissant, ou ouvrir
  `#/explorer/<id>?view=grid&sort=created_at&order=desc`. L'ordre par défaut est celui des ids.
- **Dessiner une boîte en vidéo** : glisser, puis Entrée (une image clé d'une nouvelle piste), Entrée de nouveau
  (le formulaire), Confirm, puis Save.
- **Enregistrer pendant qu'un épisode s'importe** peut afficher un message rouge. Aucune donnée n'a été perdue en
  six essais :
  - « Import into robot_demo failed: Dataset is being modified » : le notifier renvoie l'épisode 2 s plus tard,
    et il arrive ;
  - un bandeau rouge sur Save : les modifications restent, il suffit de recliquer Save.
- **Dans l'espace de travail**, le compteur « 2 / 6 » ne suit les nouveaux records qu'au changement de record.
- **Le disque** : chaque ajout compacte toutes les tables, et les anciennes versions restent. 32 petits épisodes
  (5,5 Mo d'enregistrements) donnent 684 Mo de données. Pour une longue session, surveiller `df -h` ; un
  nouveau `--dataset` par session reste petit.

Les règles de `--watch` sont celles de la v2 :
- **Le dossier** : le dossier LeRobot que l'enregistrement va créer (son `--dataset.root`, ou
  `~/.cache/huggingface/lerobot/<utilisateur>/<nom>`), ou son parent direct, neuf.
- **Un niveau seulement** : `~/.cache/huggingface/lerobot` est deux niveaux trop haut, et rien n'arrive.
- **Ne pas le créer à l'avance**, car LeRobot refuse un dossier qui existe.
- **Au démarrage**, tout ce qui est déjà dessous est envoyé.
- **En v3.0**, les épisodes n'arrivent qu'au `finalize()`.
- **`batch_encoding_size` = 1** donne un épisode à la fois.

### Les tests (version locale)

`test_local_demo.py` fait tourner le vrai lanceur, avec la vraie application et le vrai notifier :
- un enregistrement copié dans le dossier surveillé est importé ;
- Ctrl-C arrête tout proprement, bien avant les 15 s du repli : la dernière ligne du notifier et celle de Pixano
  sont là, aucun processus ne reste ;
- de même pour SIGTERM, SIGHUP, SIGINT ou SIGQUIT envoyé au seul lanceur, pour un double Ctrl-C, et pour un
  lanceur démarré avec SIGINT ignoré (`&` dans un script) ;
- un port déjà servi est refusé, même derrière un proxy ;
- `--lan` change l'adresse d'écoute ;
- un ffmpeg sans décodeur AV1 logiciel donne un avertissement.
