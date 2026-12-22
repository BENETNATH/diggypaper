#!/bin/sh
# managed: harness
# verify_clean.sh — vérification sur copie propre (spec 2026-12-10-cadrage-opus §11).
#
# Worktree git détaché de HEAD — ou de l'index via `git stash create` si
# index ≠ HEAD (le test porte sur ce qui va être commité) — puis :
#   - ruff check + format --check (si pyproject.toml) — ruff du .venv du
#     checkout principal s'il existe (version épinglée), sinon du PATH ;
#   - ty (si pyproject.toml) — PHASE RAPPORT : jamais bloquant ;
#   - tests : scripts/verify.sh DU DÉPÔT s'il existe (surcharge env/commande,
#     MD-6), sinon pytest scopé à tests/ s'il existe, sinon absence documentée
#     (pas d'échec).
#     Contrat (lot H, S1) — dépôt dont la suite complète est réservée au
#     mainteneur (ex. preclinilab, ~18 min, base de données) : il DOIT
#     committer un scripts/verify.sh qui lance son sous-ensemble déclaré
#     (smoke, collect-only…). verify.sh REMPLACE le repli pytest tests/ : la
#     suite complète n'est alors jamais lancée par le gate. Il s'exécute dans
#     le worktree propre (cwd), sans .venv ni fichiers ignorés : retrouver le
#     checkout principal via `dirname "$(git rev-parse --git-common-dir)"`.
#     Sa sortie est analysée comme un résumé pytest (« N passed… ») ; sans
#     résumé, compteurs null et seul son code de sortie compte.
# Les fichiers ignorés/non commités sont hors jeu par construction (le
# compteur JSON les recense comme exclus).
#
# Résultat mesuré : .git/harness-verify-latest.json
#   {ts, head_sha, tree_sha, ok, lint, ty, tests:{passed,skipped,failed},
#    files:{tracked, ignored_excluded}, note}
# Réutilisation : JSON frais (< 24 h) + tree_sha == write-tree courant + ok
# → pas de re-run (exit selon ok ; une mesure KO est toujours re-run).
# Le worktree temporaire est TOUJOURS supprimé (trap).
# Exit : 0 = OK (ou réutilisé OK), 1 = échec mesuré, 2 = environnement/usage.
set -u

MAX_AGE=86400  # 24 h

git_dir=$(git rev-parse --git-dir 2>/dev/null) || {
  echo "harness verify_clean : pas dans un dépôt git" >&2
  exit 2
}
case "$git_dir" in
  /*) ;;
  *) git_dir="$PWD/$git_dir" ;;
esac
json="$git_dir/harness-verify-latest.json"

head_sha=$(git rev-parse HEAD 2>/dev/null || true)
[ -n "$head_sha" ] || {
  echo "harness verify_clean : aucun commit de base (HEAD inexistant)" >&2
  exit 2
}
tree_sha=$(git write-tree) || {
  echo "harness verify_clean : git write-tree a échoué" >&2
  exit 2
}

# ---- réutilisation : mesure fraîche, arbre concordant et concluant
if [ -f "$json" ]; then
  j_ts=$(sed -n 's/.*"ts": *"\([^"]*\)".*/\1/p' "$json" | head -1)
  j_tree=$(sed -n 's/.*"tree_sha": *"\([^"]*\)".*/\1/p' "$json" | head -1)
  j_age=$(( $(date +%s) - $(date -u -d "$j_ts" +%s 2>/dev/null || echo 0) ))
  if [ "$j_tree" = "$tree_sha" ] && [ "$j_age" -lt "$MAX_AGE" ]; then
    if grep -q '"ok": *true' "$json"; then
      tree_short=$(printf '%s' "$tree_sha" | cut -c1-8)
      echo "harness verify_clean : mesure fraîche réutilisée (tree $tree_short, âge ${j_age}s)"
      exit 0
    fi
    echo "harness verify_clean : mesure fraîche mais en échec — re-run" >&2
  fi
fi

# ---- arbre à vérifier : HEAD, ou l'index (stash create) si index ≠ HEAD
target="$head_sha"
if ! git diff --cached --quiet 2>/dev/null; then
  stashed=$(git stash create 2>/dev/null || true)
  [ -n "$stashed" ] || {
    echo "harness verify_clean : index ≠ HEAD mais git stash create a échoué (identité git ?)" >&2
    exit 2
  }
  target="$stashed"
fi

parent=$(mktemp -d) || exit 2
wt="$parent/worktree"
trap 'git worktree remove --force "$wt" >/dev/null 2>&1; rm -rf "$parent"' EXIT

git worktree add --detach -q "$wt" "$target" 2>/dev/null || {
  echo "harness verify_clean : git worktree add échoué" >&2
  exit 2
}

# checkout PRINCIPAL : ses .venv/.testenv sont absents du worktree propre
common_dir=$(git -C "$wt" rev-parse --git-common-dir 2>/dev/null) || common_dir=""
if [ -n "$common_dir" ]; then
  main_dir=$(dirname "$common_dir")
else
  main_dir="$PWD"
fi

# ---- lint (si pyproject) : ruff check + format --check — bloquant.
# ruff du .venv du checkout principal (version épinglée par le dépôt) avant
# celui du PATH : un ruff d'une autre version peut refuser un arbre que le
# dépôt tient pour propre (faux échec bloquant — cas preclinilab, ruff
# épinglé v0.17.7 vs 0.17.3 au PATH, run 2 du lot H).
lint=absent
ruff_cmd=""
if [ -x "$main_dir/.venv/bin/ruff" ]; then
  ruff_cmd="$main_dir/.venv/bin/ruff"
elif command -v ruff >/dev/null 2>&1; then
  ruff_cmd=ruff
fi
if [ -f "$wt/pyproject.toml" ] && [ -n "$ruff_cmd" ]; then
  lint=pass
  (cd "$wt" && "$ruff_cmd" check . >/dev/null 2>&1) || lint=fail
  (cd "$wt" && "$ruff_cmd" format --check . >/dev/null 2>&1) || lint=fail
fi

# ---- ty (si pyproject) : phase rapport — jamais bloquant
ty=absent
if [ -f "$wt/pyproject.toml" ] && command -v ty >/dev/null 2>&1; then
  if (cd "$wt" && ty check . >/dev/null 2>&1); then
    ty=pass
  else
    ty=fail
  fi
fi

# ---- tests : verify.sh du dépôt (MD-6), sinon pytest si tests/, sinon documenté
tests=null
test_rc=0
ran_tests=0
note=""
if [ -f "$wt/scripts/verify.sh" ]; then
  ran_tests=1
  (cd "$wt" && sh scripts/verify.sh) >"$parent/test-out.txt" 2>&1
  test_rc=$?
elif [ -d "$wt/tests" ]; then
  ran_tests=1
  # scopé à tests/ : un pytest non scopé collecterait aussi scripts/tests/
  # (les tests du gate, posés par init.sh) qui relancent verify_clean —
  # récursion infinie. Les dépôts à layout particulier passent par
  # scripts/verify.sh (MD-6).
  # Interprète pytest : venv du checkout PRINCIPAL (.testenv puis .venv —
  # absents du worktree propre), sinon PATH, sinon module python3, sinon uv
  # éphémère (--no-project : pas de pyproject garanti dans le worktree).
  if [ -x "$main_dir/.testenv/bin/python" ]; then
    pytest_cmd="$main_dir/.testenv/bin/python -m pytest"
  elif [ -x "$main_dir/.venv/bin/python" ]; then
    pytest_cmd="$main_dir/.venv/bin/python -m pytest"
  elif command -v pytest >/dev/null 2>&1; then
    pytest_cmd=pytest
  elif python3 -m pytest --version >/dev/null 2>&1; then
    pytest_cmd="python3 -m pytest"
  else
    pytest_cmd="uv run --no-project --with pytest pytest"
  fi
  (cd "$wt" && $pytest_cmd -q tests) >"$parent/test-out.txt" 2>&1
  test_rc=$?
else
  note="aucun dossier tests/ ni scripts/verify.sh — tests non exécutés"
fi

if [ "$ran_tests" = 1 ]; then
  # résumé pytest (« 3 failed, 54 passed, 2 skipped in … ») : compteurs omis = 0 ;
  # résumé absent (commande custom) : compteurs non mesurés (null).
  summary=$(grep -E '[0-9]+ (passed|failed|skipped|error)' "$parent/test-out.txt" | tail -1)
  if [ -n "$summary" ]; then
    passed=$(printf '%s\n' "$summary" | grep -oE '[0-9]+ passed' | grep -oE '[0-9]+' | head -1)
    skipped=$(printf '%s\n' "$summary" | grep -oE '[0-9]+ skipped' | grep -oE '[0-9]+' | head -1)
    failed=$(printf '%s\n' "$summary" | grep -oE '[0-9]+ failed' | grep -oE '[0-9]+' | head -1)
    tests="{\"passed\": ${passed:-0}, \"skipped\": ${skipped:-0}, \"failed\": ${failed:-0}}"
  fi
fi

ok=true
[ "$lint" = fail ] && ok=false
[ "$ran_tests" = 1 ] && [ "$test_rc" -ne 0 ] && ok=false

tracked=$(cd "$wt" && git ls-files | wc -l | tr -d ' ')
ignored=$(git ls-files --others --ignored --exclude-standard | wc -l | tr -d ' ')
ts_iso=$(date -u +%Y-%m-%dT%H:%M:%SZ)

{
  printf '{\n'
  printf '  "ts": "%s",\n' "$ts_iso"
  printf '  "head_sha": "%s",\n' "$head_sha"
  printf '  "tree_sha": "%s",\n' "$tree_sha"
  printf '  "ok": %s,\n' "$ok"
  printf '  "lint": "%s",\n' "$lint"
  printf '  "ty": "%s",\n' "$ty"
  printf '  "tests": %s,\n' "$tests"
  printf '  "files": {"tracked": %s, "ignored_excluded": %s},\n' "$tracked" "$ignored"
  printf '  "note": "%s"\n' "$note"
  printf '}\n'
} >"$json"

if [ "$ok" = true ]; then
  echo "harness verify_clean : OK (lint=$lint, ty=$ty [rapport], tests=$tests)"
  exit 0
fi
echo "harness verify_clean : ÉCHEC (lint=$lint, ty=$ty [rapport], tests=$tests, code tests=$test_rc)" >&2
exit 1
