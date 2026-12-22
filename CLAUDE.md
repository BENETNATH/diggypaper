<!-- managed: harness — adaptateur Claude Code posé par ~/harness/init.sh
     (spec 2026-12-22-harmonisation-outils, S3). Surchargé à chaque init :
     ne pas éditer ici. Un CLAUDE.md propre au dépôt (sans ce marqueur)
     n'est jamais touché. -->
# CLAUDE.md

Les règles du dépôt sont dans AGENTS.md, source unique lue par tous les
outils (Claude Code, opencode, Vibe) :

@AGENTS.md

Si `.agents/rules/` existe : chaque règle y déclare les chemins qu'elle
gouverne — lire la règle correspondante avant de toucher ces fichiers.

## Harnais : gates mécaniques (hooks git, `core.hooksPath=scripts`)

- **Review avant tout commit** : relire le diff stagé, puis
  `scripts/review.py record` ; le hook pre-commit refuse tout fichier stagé
  non couvert. Le waiver `scripts/waive-review.sh` est **réservé à
  l'utilisateur** — jamais l'agent.
- **Pas d'attribution IA** dans les messages (`Co-Authored-By: Claude…`,
  « Generated with… », 🤖) : `scripts/check_commits.py` les rejette, y compris
  en rejouant les commits au pre-push.
- **Les gates du dépôt courent au pre-push** : ceux du harnais
  (`scripts/pre-push`, `scripts/verify_clean.sh`), puis les gates natifs du
  dépôt (framework pre-commit, `.agents/checks/run-all.sh`). `--no-verify`
  n'est pas un moyen de passer un gate.
