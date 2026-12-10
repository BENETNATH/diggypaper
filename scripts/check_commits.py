#!/usr/bin/env python3
# managed: harness
"""Gate des messages de commit + claims (spec 2026-12-10-cadrage-opus, lot A).

Modes :
- stdin (ou fichier) : log %H%x00%P%x00%B%x00 — règles message seules.
  Utilisé par la CI (job `commits`) :
  git log --format=%H%x00%P%x00%B%x00 base..head | check_commits.py -
- --commit <sha>… : règles message + claims sur le diff (chemins ops →
  trailer Verified:/Proof-is-one-off: ; suppressions de capacité →
  Removed: + Approved-by:).
- --files <chemin>… [--strict] : français accentué dans les fichiers
  (avertissement par défaut ; --strict bloque).

Règles message (portées de cardinal, arbitrées 02/11 ; complétées lot A) :
- première ligne conforme Conventional Commits
- pas d'attribution IA (Co-Authored-By IA, 🤖, « generated with »)
- trailer Model: autorisé, valeur non vide (§5)
- pas d'ids de finding (§3) : le commit décrit le changement, pas le rapport
- français accentué bloquant sur les messages (§6)

Exit : 0 = OK, 1 = erreurs, 2 = usage ou sha impossible à résoudre.
"""

import fnmatch
import re
import subprocess
import sys
from pathlib import Path

TYPES = (
    "feat",
    "fix",
    "docs",
    "refactor",
    "test",
    "chore",
    "perf",
    "style",
    "build",
    "ci",
)
CONVENTIONAL = re.compile(rf"^({'|'.join(TYPES)})(\([^)]+\))?!?: .+")

# motifs d'attribution IA, insensibles à la casse
AI_PATTERNS = (
    "generated with",
    "co-authored-by: claude",
    "co-authored-by: gpt",
    "co-authored-by: chatgpt",
    "co-authored-by: openai",
    "co-authored-by: gemini",
    "co-authored-by: copilot",
    "co-authored-by: opencode",
    "co-authored-by: hermes",
    "co-authored-by: qwen",
    "\U0001f916",  # 🤖
)

# §3 : ids de finding interdits — portage strict du _FORBIDDEN de
# preclinilab/scripts/check_commit_message.py + les 2 motifs de la spec.
FORBIDDEN_FINDINGS = (
    re.compile(r"\b(?:Closes?d?|Fixe[sd]?|Refs?|See)\s+[A-Z]{1,3}\d{1,3}\b"),
    re.compile(r"(?m)[\u2014\u2013-]\s*[A-Z]{1,2}\d{1,2}\s*$"),
    re.compile(r"\(\s*[A-Za-z]\d{1,2}\s*(?:,|\)|$)"),
    re.compile(r"\b[A-Z]\d{1,2}\s*/\s*[A-Z]\d{1,2}\b"),
    re.compile(r"\baudit/[\w./-]+"),
    re.compile(r"(?i)\b(?:previous|earlier|last)\s+session\b"),
    re.compile(r"\bAudit\s+[A-Z]?\d+"),
    re.compile(r"\bMD-\d+\b"),
)

# §5 : trailer Model: autorisé — seule une valeur vide est refusée
MODEL_EMPTY = re.compile(r"(?m)^Model:[ \t]*$")

# §6 : mots français sans accent — bloquants sur les messages, avertissement
# sur les fichiers (--files ; --strict bloque). \b exclut les identifiants
# (controle_acces ne matche pas : « _ » est un caractère de mot).
ACCENT_WORDS = {
    "controle": "contrôle",
    "verification": "vérification",
    "securite": "sécurité",
    "donnee": "donnée",
    "reponse": "réponse",
    "creation": "création",
    "methode": "méthode",
    "reseau": "réseau",
    "numerique": "numérique",
    "detection": "détection",
    "echec": "échec",
    "execution": "exécution",
    "demonstration": "démonstration",
    "separation": "séparation",
    "generation": "génération",
    "reference": "référence",
    "difference": "différence",
    "implementation": "implémentation",
    "decision": "décision",
    "desactivation": "désactivation",
}
ACCENT_RES = tuple(
    (re.compile(rf"(?i)\b{word}\b"), word, correct)
    for word, correct in ACCENT_WORDS.items()
)

# §4 : chemins ops — toute modification exige une preuve rejouable
OPS_PREFIXES = (
    "docker-compose",
    "Dockerfile",
    "nginx/",
    "deploy/",
    ".github/workflows/",
)
OPS_GLOBS = ("scripts/*.sh",)
VERIFIED = re.compile(r"(?m)^Verified:\s*\S")
PROOF_ONE_OFF = re.compile(r"(?m)^Proof-is-one-off:\s*\S")
REMOVED_TRAILER = re.compile(r"(?m)^Removed:\s*\S")
APPROVED_TRAILER = re.compile(r"(?m)^Approved-by:\s*\S")

REMOVED_DEF = re.compile(r"^-\s*(?:async\s+)?(?:def|class)\s+(\w+)")
REMOVED_ROUTE = re.compile(r"^-\s*@\s*[\w.]*\.?route\s*\(")
REMOVED_ALERT = re.compile(r"^-\s*-\s*alert:\s*\S+")
# shortcut: tout paquet citéré dans le diff pyproject.toml compte comme
# dépendance (pas seulement [project].dependencies) ; upgrade = cibler la section.
DEP_LINE = re.compile(r'^([-+])\s*"([A-Za-z0-9][A-Za-z0-9._-]*)')

# §4 : *.md et dossiers de doc ne sont pas des capacités (précédent G1)
DOC_PREFIXES = ("specs/", "audit-findings/", "docs/")

# en-tête d'un commit dans la sortie de git log --no-walk -p
COMMIT_HEADER = re.compile(r"(?s)([0-9a-f]{7,64})\x00([0-9a-f ]*)\x00(.*?)\x00")


def message_errors(body: str) -> list:
    """Règles message sans diff : conventional, attribution IA, Model:,
    finding-ids (§3), accents (§6). Partagées par stdin et --commit."""
    errors = []
    first_line = body.strip().splitlines()[0] if body.strip() else ""
    if not CONVENTIONAL.match(first_line):
        errors.append(
            f"conventional commits : première ligne non conforme : {first_line!r}"
        )
    low = body.lower()
    for pat in AI_PATTERNS:
        if pat in low:
            errors.append(f"attribution IA détectée : {pat!r}")
            break
    if MODEL_EMPTY.search(body):
        errors.append("trailer Model: avec une valeur vide")
    for rx in FORBIDDEN_FINDINGS:
        m = rx.search(body)
        if m:
            errors.append(
                f"finding-id dans le message : {m.group(0)!r} — le commit "
                "décrit le changement, pas le rapport d'audit"
            )
            break
    for rx, word, correct in ACCENT_RES:
        if rx.search(body):
            errors.append(f"accent manquant : « {word} » → « {correct} »")
    return errors


def check_messages(log: str) -> list:
    """log = séquence de 'hash\\x00parents\\x00message\\x00' (format %H%x00%P%x00%B%x00)."""
    errors = []
    parts = list(log.split("\x00"))
    if parts and parts[-1] == "":
        parts = parts[:-1]
    for i in range(0, len(parts) - 2, 3):
        commit = parts[i].strip()
        parents = parts[i + 1].split()
        body = parts[i + 2]
        if not commit and not body.strip():
            continue
        # Un vrai merge commit (>= 2 parents) est fabriqué par git, pas écrit par
        # l'auteur : le gate vérifie les commits écrits. Un commit de 1 parent
        # dont le message commence par « Merge » passe les deux checks.
        if len(parents) >= 2:
            continue
        errors.extend(f"{commit}: {e}" for e in message_errors(body))
    return errors


def git(*args):
    r = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
    return r


def is_ops(path: str) -> bool:
    return path.startswith(OPS_PREFIXES) or any(
        fnmatch.fnmatch(path, g) for g in OPS_GLOBS
    )


def is_doc_path(path: str) -> bool:
    """*.md et dossiers de documentation ne sont pas des capacités."""
    return path.endswith(".md") or path.startswith(DOC_PREFIXES)


def norm_dep(name: str) -> str:
    """Normalisation PEP 503 : Requests_Security == requests-security."""
    return re.sub(r"[-_.]+", "-", name).lower()


def capability_survives(sha: str, name: str) -> bool:
    """La définition survit-elle ailleurs dans l'arbre du commit (move ≠ suppression) ?"""
    return git("grep", "-q", "-w", name, sha).returncode == 0


def claim_errors(sha: str, body: str, patch: str) -> list:
    """§4 sur le diff d'un commit : chemins ops sans preuve, suppressions
    de capacité sans Removed:/Approved-by:."""
    errors = []
    ops_paths = []
    deleted = []
    removed_defs = []
    route_removed = False
    alert_removed = False
    deps_removed = set()
    deps_added = set()
    cur_old = ""
    cur_new = ""
    for line in patch.splitlines():
        if line.startswith("diff --git "):
            cur_old = cur_new = ""
        elif line.startswith("rename from "):
            cur_old = line[12:]
        elif line.startswith("rename to "):
            cur_new = line[11:]
            if is_ops(cur_new):
                ops_paths.append(cur_new)
        elif line.startswith("--- "):
            side = line[4:]
            cur_old = side.removeprefix("a/")
        elif line.startswith("+++ "):
            side = line[4:]
            if side == "/dev/null":
                cur_new = ""
                if cur_old and cur_old != "/dev/null":
                    deleted.append(cur_old)
                    if is_ops(cur_old):
                        ops_paths.append(cur_old)
            else:
                cur_new = side.removeprefix("b/")
                if is_ops(cur_new):
                    ops_paths.append(cur_new)
        elif line.startswith("-") and not line.startswith("---"):
            path = cur_new or cur_old
            if not path:
                continue
            if path.endswith(".py"):
                m = REMOVED_DEF.match(line)
                if m:
                    removed_defs.append(m.group(1))
            if REMOVED_ROUTE.match(line):
                route_removed = True
            if path.endswith((".yml", ".yaml")) and REMOVED_ALERT.match(line):
                alert_removed = True
            if path == "pyproject.toml":
                m = DEP_LINE.match(line)
                if m and m.group(1) == "-":
                    deps_removed.add(norm_dep(m.group(2)))
        elif line.startswith("+") and not line.startswith("+++"):
            path = cur_new or cur_old
            if path == "pyproject.toml":
                m = DEP_LINE.match(line)
                if m and m.group(1) == "+":
                    deps_added.add(norm_dep(m.group(2)))

    if ops_paths and not (VERIFIED.search(body) or PROOF_ONE_OFF.search(body)):
        liste = ", ".join(sorted(set(ops_paths)))
        errors.append(
            f"chemin ops sans preuve ({liste}) — ajouter « Verified: <preuve "
            f"rejouable> » ou « Proof-is-one-off: <raison> »"
        )
    removals = [f"fichier {d}" for d in deleted if not is_doc_path(d)]
    for name in removed_defs:
        if not capability_survives(sha, name):
            removals.append(f"définition {name}")
    if route_removed:
        removals.append("route")
    if alert_removed:
        removals.append("règle d'alerte")
    removals += [f"dépendance {d}" for d in sorted(deps_removed - deps_added)]
    if removals and not (
        REMOVED_TRAILER.search(body) and APPROVED_TRAILER.search(body)
    ):
        details = ", ".join(removals)
        errors.append(
            f"suppression de capacité sans justification ({details}) — ajouter "
            f"« Removed: <quoi/pourquoi> » et « Approved-by: <qui, question posée> »"
        )
    return errors


def commit_errors(shas: list) -> list:
    """Mode --commit : règles message + claims, en un seul appel git log."""
    r = git(
        "log",
        "--no-walk",
        "--find-renames",
        "-p",
        "-U0",
        "--no-color",
        "--format=%H%x00%P%x00%B%x00",
        *shas,
    )
    if r.returncode != 0:
        print(f"check_commits: sha introuvable : {r.stderr.strip()}", file=sys.stderr)
        sys.exit(2)
    heads = list(COMMIT_HEADER.finditer(r.stdout))
    commits = {}
    for i, h in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(r.stdout)
        commits[h.group(1)] = (h.group(2), h.group(3), r.stdout[h.end() : end])
    errors = []
    for sha in shas:
        full = next((h for h in commits if h.startswith(sha)), None)
        if full is None:
            print(f"check_commits: sha introuvable : {sha}", file=sys.stderr)
            sys.exit(2)
        parents, body, patch = commits[full]
        # merge commit (>= 2 parents) : fabriqué par git, pas d'auteur
        if len(parents.split()) >= 2:
            continue
        errors.extend(f"{full[:12]}: {e}" for e in message_errors(body))
        errors.extend(f"{full[:12]}: {e}" for e in claim_errors(full, body, patch))
    return errors


def files_errors(paths: list) -> list:
    """§6 : mots français sans accent dans les fichiers."""
    errors = []
    for p in paths:
        try:
            text = Path(p).read_text(encoding="utf-8")
        # Scindé en deux clauses : « except (A, B): » est réécrit « except A, B: »
        # par ruff format en target py314 (PEP 758) — invalide en py3.12 (CI).
        except OSError:
            continue
        except UnicodeDecodeError:
            continue  # binaire ou illisible : hors périmètre
        for n, line in enumerate(text.splitlines(), 1):
            for rx, word, correct in ACCENT_RES:
                if rx.search(line):
                    errors.append(f"{p}:{n}: « {word} » → « {correct} »")
    return errors


def usage():
    print(
        "usage: check_commits.py - | <fichier> | --commit <sha>… | "
        "--files <chemin>… [--strict]",
        file=sys.stderr,
    )
    sys.exit(2)


def main():
    args = sys.argv[1:]
    if args and args[0] == "--commit":
        if len(args) < 2:
            usage()
        errors = commit_errors(args[1:])
    elif args and args[0] == "--files":
        strict = "--strict" in args[1:]
        paths = [a for a in args[1:] if a != "--strict"]
        if not paths:
            usage()
        errors = files_errors(paths)
        for e in errors:
            print(e)
        sys.exit(1 if errors and strict else 0)
    else:
        # stdin (« - » ou absent) ou fichier : règles message seules (CI existante)
        if not args or args[0] == "-":
            log = sys.stdin.read()
        else:
            log = Path(args[0]).read_text(encoding="utf-8")
        errors = check_messages(log)
    for e in errors:
        print(e)
    sys.exit(1 if errors else 0)


if __name__ == "__main__":
    main()
