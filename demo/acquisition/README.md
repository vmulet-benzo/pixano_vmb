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
| `tests/` | Les tests (voir la fin). |

Toutes les commandes ci-dessous se lancent **depuis la racine du dépôt** (le worktree
`demo-acq-v1`). Remplacez `pixano@robot` et `/chemin/enregistrement` par l'utilisateur, la machine et
le dossier réels.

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
