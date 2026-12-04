# Backlog

Mise à jour : 2026-12-04. Commits cités : `git log --oneline`.

## Ajouté le 2026-12-03

- **Import groupé des fichiers connecteur** (spec `2026-12-03-batch-connector-upload`,
  `bebaad6`) : sélection multiple sur la page Import (« Fichiers de sources ») —
  un transfert multipart (champ `files`), un seul job, import séquentiel
  « fichier k/N » dans la bannière de jobs ; un lot contenant des fichiers
  invalides est refusé en bloc (422 listant chaque fichier + motif) avant tout
  import ; plafonds 50 fichiers / 512 Mo par fichier / 2 Go par lot ; rate-limit
  partagé avec l'endpoint mono-fichier (1 lot = 1 appel) ; l'endpoint
  mono-fichier reste disponible à l'API. nginx : location dédiée à 2100 m
  (le corps du lot passait sous la limite 650 m de `/api/v1/`).
- **Portabilité des analyses** (spec `2026-12-03-search-portability`, `bebaad6`) :
  dupliquer une analyse standard dans un autre projet du lead (menu ⋯ de la
  carte — question, champs et sections ; le lot = tout le corpus cible, la
  copie est indépendante ; les analyses blind/tuning sont refusées 422) ;
  export du questionnaire en `.json` v1 (téléchargement côté client) et
  réimport dans le formulaire de création (pré-rempli, sans auto-création) ;
  vocabulaire : « Question – … » à la place de « Corpus de questions – … ».

## Corrigé le 2026-12-03

- **Champs CSV NTS > 64 Ko refusés à l'import** (`bebaad6`) : les fichiers NTS
  portent des champs `procedure` de ~245 Ko, refusés par la limite de champ
  csv par défaut (131 072 octets) — `_csv.Error: field larger than field
  limit`. `csv.field_size_limit(sys.maxsize)` posé dans `iter_records`
  (connecteur ALURES) ; test de régression (champ 245 Ko importé).

## Ajouté le 2026-12-02

- **PRISMA 2020 strict + critères d'exclusion** (spec `2026-12-01-prisma-criteres-exclusion`) :
  critères déclarés par champ (`triage`/`triage_when`, boolean/choice, un seul
  choix par critère — MD-2) ; compteurs et raisons d'exclusion dans le rapport
  et le SVG, **recherche principale uniquement** (anti-oracle sur les recherches
  blind/dérivées) ; la file de relecture saute les articles exclus ; badge
  d'exclusion sur la ligne de résultat. Le périmètre texte reste le choix
  `text_sections` (pas d'exclusion d'emblée des abstracts).
- **Questions conditionnelles (skip logic)** (spec `2026-12-01-questions-conditionnelles`) :
  `condition: {field, op, value}` — boolean `eq`, choice `in` (une ou plusieurs
  options), multichoice `contains_any`/`contains_none`, integer `lt`/`eq`/`gt` ;
  le champ référencé doit précéder (évaluation transitive) ; `primary` interdit
  sur un champ conditionnel ; tolérance : une valeur rendue hors condition est
  conservée ; le prompt du modèle et le formulaire de relecture omettent les
  champs inactifs. Fix d'audit (même jour) : l'enregistrement de la relecture
  tolérait mal un champ inactif absent du payload (500 KeyError) — seuls les
  champs répondus sont stockés (test API).
- **Rattachement PDF auto** : un upload dont le titre correspond à un article
  existant sans fulltext (couverture ≥ 0,8) est rattaché comme fulltext de cet
  article au lieu de créer un nouvel article.
- **Garde de suppression projet** : refusée (409) tant qu'une analyse tourne
  (job PENDING/RUNNING) ; message dédié (4 langues).
- **Suppression d'une question depuis les pastilles** (lead, non par défaut) ;
  refonte de la page d'import ; vocabulaire/UX 2026-12-02 (i18n 4 locales).

## Corrigé le 2026-12-01

- **Options collées / doubles espaces d'un PDF** (bug 2026-12-01) : des options
  collées depuis un PDF portaient des espaces multiples et des mots collés
  (« generationofasimulationmodel »), bloquant la confirmation humaine de la
  réponse du modèle (422 « one of […] » + page effondrée). Trois couches :
  normalisation des options à la définition (`check_fields`, `_norm_ws` dans
  `backend/app/schema.py`), validation des décisions et ré-orthographe
  insensibles aux séquences d'espaces (`validate_decision`, `_option_spelling` —
  la casse reste stricte pour les réponses humaines), et le rejet est affiché
  en bandeau inline (formulaire modifiable, plus d'effondrement de page —
  `submitError` distinct de `error` sur l'annotate). Frontend : les options sont
  nettoyées à la saisie (blur, `cleanOptions` dans `frontend/src/lib/schema.ts`
  + `QuestionEditor`) ; la base staging a été nettoyée (script v2, objets neufs
  pour le dirty tracking SQLAlchemy JSONB).
- **Extraits de preuve affichés deux fois en relecture** (bug 2026-12-01) : les
  quotes du modèle étaient rendues en puces sous le champ (spec P-5 abrogée)
  ET dans le bloc « Evidence quotes » — les puces sont supprimées ; il reste un
  seul bloc, éditable (× supprime, clic = surlignage dans le document, ajout
  possible). Maquette `specs/mockups/2026-12-01-evidence-dedup/`.
- **Parallélisme par lead** (spec `2026-12-01-parallelisme-par-lead`) : verrou
  Celery par clé API modèle (`model_lock_identifier`) — des leads différents
  tournent en parallèle sur des clés différentes, la même clé est toujours
  sérialisée (sentinelle `key:none` = infra partagée, sérialisée). Nouvelle
  colonne `model_api_key_hash` sur `model_registry` (migration 0046) — la clé
  n'est stockée que hachée. Audit sécurité GO, déployé staging, tests verts
  (1391 backend / 540 frontend).

## Corrigé le 2026-11-19

- **Fenêtre DNS check→connect fermée (SSRF rebinding)** : l'URL est résolue une
  fois, tous les enregistrements doivent être publics, et la connexion est
  **épinglée sur l'IP validée** pour tout l'appel (Host/SNI préservés ; téléchargement
  PDF : chaque hop de redirect re-vérifié et ré-épinglé). Plus besoin de filtrer la
  sortie comme palliatif principal (recommandation README maintenue en défense
  en profondeur). Validé par l'audit sécurité run-4 (harnais empirique : rebind
  reproduit → 0 hit interne, le contrôle sans épinglage réussit).
- **Export « blind » : fuite d'orphelins corrigée** (finding HIGH audit run-4) :
  le filtre `false()` exclut désormais les orphelins (articles sans revue) du
  listing ; avertissement log au lieu du silence (`dd00842`).
- **Gate commits : les skip de vérification n'appliquent plus aux merge commits**
  (finding LOW audit run-4) : la convention est vérifiée sur le corps des commits
  non-merge ; un merge (≥ 2 parents) est ignoré comme avant, un commit normal
  n'échappe plus au préfixe « Merge » (`302e298`, propagé au repo harness `73df5ee`).
- **`is_active=false` = révocation d'exécution** (décision owner sur la NV run-4) :
  un modèle désactivé est refusé sur les 6 surfaces d'exécution (chat, inference,
  benchmarks, searches, query assistant, veille) y compris pour son owner ; les
  jobs déjà en file échouent avec une raison claire au lieu de tourner ; un job
  déjà démarré termine. Les prédictions déjà produites sont conservées (`eb2af94`).
- **Chat SSE : cap total sur la réponse streamée** (NV run-4 « accumulation sans
  borne ») : bornes taille totale (200 k caractères) et durée totale (600 s) dans
  le moteur de streaming ; dépassement → event SSE `error` propre, pas
  d'accumulation illimitée dans le conteneur API (`9a9d05b`).

## Corrigé le 2026-10-30

- **Suite de tests lançable depuis la racine du repo** : `Settings` lit `./.env`
  relatif au CWD → lancé depuis la racine, pytest chargeait le `.env` de production
  (secrets réels, cap, langue) et 12 tests échouaient à tort. `backend/tests/
  conftest.py` se place maintenant dans `backend/` (le CWD documenté du README)
  avant tout import de `app` — aucun test ne dépendait de l'ancien CWD.
- **Phase 4b multi-sources : adapter HAL** (spec 2026-10-30-sources-phase4b-hal.md)
  : recherche Solr (curseur `cursorMark`, les plus récents d'abord via
  `producedDate_tdate desc,docid desc`, bornes date en `fq`), métadonnées
  (`halId_s` en identifiant natif, DOI, rattachement inter-sources par DOI =
  phase 2), plein texte PDF via l'extracteur **existant**
  (`fileMain_s` → `_download_pdf` + `pdf_to_sections`, aucun nouveau parseur) ;
  sans fichier → `fulltext_note="hal_no_file"`. « HAL » sélectionnable en UI.
  E2E vérifié sur la vraie API : 89 803 résultats, itération 20 ids, PDF → 3
  sections (87 k caractères).
- **`GET /projects/{id}` ne renvoyait pas `role_in_project`** (bug 2026-10-30) :
  seul `list_projects` l'ajoutait → `isProjectLead()` faux dans l'UI pour tout
  non-admin. Un LEAD **invité** (ni créateur ni admin) voyait « Seul un chef de
  projet peut créer des recherches » sur la page Recherches. Le champ est
  maintenant dans le détail projet (test : LEAD invité + admin non membre).
  À noter, pas un bug : la page *Administration → Utilisateurs* affiche « Invité »
  pour tout compte `can_create_projects=false` (niveau compte, distinct du rôle
  projet) ; et le bouton « retirer un membre » était légitime — le membre est bien
  LEAD (garde backend `_require_lead`).
- **Vocabulaire des rôles unifié** (4 langues + README) : un terme par concept —
  « Administrateur », « Créateur de projets », « Invité », « Responsable de projet »
  (au lieu de chef de projet / responsable / LEAD), « Annotateur ». « sans créateur »
  (projet orphelin) devient « sans auteur » pour ne plus collisionner avec le droit
  de créer des projets.

## État (2026-12-02)

- **PRISMA + skip logic : livrés le 2026-12-02** (voir « Ajouté » ci-dessus) —
  specs `2026-12-01-prisma-criteres-exclusion` + `2026-12-01-questions-conditionnelles`,
  implémentés en une passe, audit sécurité (1 bug 🔴 corrigé + test), E2E
  staging vert.

- **Multi-sources : phases 1–4 terminées** (PubMed, Europe PMC, OpenAlex, HAL ;
  sélecteur de source en UI, dédoublonnage DOI inter-sources, exports conformes).
- **Réorganisation corpus/analyses : terminée** (specs `2026-11-20-analyses-runs-1/-2`,
  maquette validée 2026-11-20) : corpus de questions (Search) séparés des
  analyses/runs (InferenceJob + `name` + `definition_hash` figée, écraser,
  supprimer, `?run=` sur les résultats).
- **RAG sans analyse** (spec `2026-12-01-rag-access-sans-analyse`, `018e515`) :
  la recherche sémantique + le chat RAG sont accessibles sans lancer d'analyse.
- **Import connecteur avec barre de progression** (`d52c61b`, XHR onprogress) ;
  connecteur fichiers ALURES (`1b47581`, spec 2026-11-30).
- Timeout inférence paramétrable, warm-up anti cold start, ordre des PMIDs,
  suppression des poids Ollama, lock par modèle + file visible, bornes date
  d'import : corrigés (2026-10-27 → 29 ; specs `2026-10-2*` et `git log`).

## Bugs / gaps connus

1. **HAL : fichiers non-PDF (TEI, HTML) non extraits** — shortcut documenté dans
   `backend/app/hal/__init__.py` : la notice reste en résumé seul (comme un article
   sans copie ouverte). Le fichier principal HAL est écrasant du PDF (vérifié
   2026-10-30) ; extracteur à écrire seulement si un corpus réel en dépend.
2. **Batch upload plafonné à ~100 Mo/requête derrière Cloudflare** — la prod
   (diggy.benetnath.fr) est proxifiée par Cloudflare, qui refuse à l'edge
   (413) toute requête dont le corps dépasse ~100 Mo (plafond plan Free/Pro) —
   l'app et le nginx du Pi (2100 m) ne sont jamais atteints. Décision
   2026-12-04 : pas de changement côté app (pas de sous-lots automatiques) ;
   les lots au-dessus sont envoyés par accès direct à la VM.

## Évolutions prévues

1. **Filtre « non posée » dans les résultats** (v2 des questions
   conditionnelles) : filtrer les articles dont le champ conditionnel n'a pas
   été posé (condition non remplie) — décision 2026-12-01, reporté après la
   v1 livrée le 2026-12-02.

## Contexte publication

- Latences mesurées (par article, cold start, par modèle) pour la section
  « coût CPU » du papier : Xeon E5-2609 v2, qwen3:4b > 15 min/article →
  qwen3:1.7b pour le gate (job 906766d9, 3 articles, seed 42).
- Journals cibles (Couperin) : RSM (0 €, CUP illimité) n°1, SysRevs n°2 (fit exact).

## À arbitrer (2026-11-21)

- **Benchmarks blind : l'existence d'un run blind reste visible en liste**
  (`GET /projects/{id}/benchmarks`) — métadonnées (`models_tested`, `variants`,
  `options`, `progress`, `errors_total`) mais aucun score ni décision par
  article. Verdict de la review sécurité de la release v1.0.0 (2026-11-21) :
  LOW / par conception, pas de fuite d'oracle, pas corrigé. Si l'existence
  elle-même du run doit être masquée aux membres : filtrer la liste par
  `search.kind` (1 endpoint) + tests.

## À arbitrer (2026-11-20)

- **Refresh full-text « Relancer la recherche du texte intégral » : membre ou lead ?**
  `search_fulltext` (annotations.py:182) n'exige que le rôle MEMBRE (rate-limit 10),
  comportement existant depuis e521e05 ; l'UI scopée l'expose déjà à tous les membres.
  Audit feature fiche-corpus (2026-11-20) : si lead-only est attendu, ajouter
  `_require_lead_or_admin` dans un commit dédié (pas de régression dans le diff).
