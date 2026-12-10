# managed: harness
"""Tests du gate de messages de commit (scripts/check_commits.py).

Règles (portées de cardinal, arbitrées 02/11 ; complétées par la spec
2026-12-10-cadrage-opus, lot A) :
- Conventional Commits sur la première ligne
- pas d'attribution IA dans le message
- pas d'ids de finding (§3), trailer Model: validé (§5), français accentué
  bloquant sur les messages (§6)
- mode --commit : claims ops + suppressions sur dépôt git factice (§4)
- mode --files : accents sur les chaînes d'interface, avertissement ou
  blocage (--strict) (§6)

Fonction pure check_messages(log) testable sans git ; les modes CLI sont
testés par subprocess.
"""

import subprocess
import sys
from pathlib import Path

import pytest


def find_scripts() -> Path:
    """Localise le scripts/ du harness (template ou installé)."""
    p = Path(__file__).resolve().parent
    for _ in range(5):
        if (p / "check_commits.py").exists():
            return p
        if (p / "scripts" / "check_commits.py").exists():
            return p / "scripts"
        p = p.parent
    raise RuntimeError("scripts/ du harness introuvable")


CHECK = find_scripts() / "check_commits.py"


def log_of(*commits):
    """Format attendu : pour chaque commit, hash + parents + corps, séparés
    par NUL (format %H%x00%P%x00%B%x00). Chaque commit est soit un corps str
    (1 parent factice), soit un tuple (parents, corps)."""
    parts = []
    for i, c in enumerate(commits):
        parents, msg = ("deadbeef000001", str(c)) if isinstance(c, str) else c
        parts.append(f"deadbeef{i:06d}\x00{parents}\x00{msg}\x00")
    return "".join(parts)


def run_check(log_text):
    res = subprocess.run(
        [sys.executable, str(CHECK), "-"],
        input=log_text,
        capture_output=True,
        text=True,
        check=False,
    )
    return res


def run_commit(cwd, *shas):
    """Mode --commit : lit les commits depuis le dépôt git de *cwd*."""
    return subprocess.run(
        [sys.executable, str(CHECK), "--commit", *shas],
        capture_output=True,
        text=True,
        check=False,
        cwd=str(cwd),
    )


def run_files(*paths, strict=False):
    args = [sys.executable, str(CHECK), "--files", *paths]
    if strict:
        args.append("--strict")
    return subprocess.run(args, capture_output=True, text=True, check=False)


def import_module():
    import importlib.util

    spec = importlib.util.spec_from_file_location("check_commits", CHECK)
    assert spec is not None and spec.loader is not None
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def git(cwd, *args):
    r = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False
    )
    assert r.returncode == 0, r.stderr
    return r


@pytest.fixture
def gitrepo(tmp_path):
    """Dépôt git factice (sans hooks harness) pour le mode --commit."""
    r = tmp_path / "repo"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.email", "t@t.t")
    git(r, "config", "user.name", "t")
    return r


def commit_all(cwd, message):
    git(cwd, "add", "-A")
    git(cwd, "commit", "-q", "-m", message)
    return git(cwd, "rev-parse", "HEAD").stdout.strip()


# ---- Conventional Commits + attribution IA (règles initiales, 02/11) ----


def test_conventional_message_passes():
    m = import_module()
    assert m.check_messages(log_of("fix: corrige le lot d'import")) == []


def test_non_conventional_message_fails_with_hash():
    m = import_module()
    errors = m.check_messages(log_of("Fix multi-source import issues and cleanup"))
    assert len(errors) == 1
    assert "deadbeef000000" in errors[0]


def test_scope_and_breaking_allowed():
    m = import_module()
    assert m.check_messages(log_of("feat(searches)!: nouvelle API")) == []


def test_all_conventional_types():
    m = import_module()
    for t in (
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
    ):
        assert m.check_messages(log_of(f"{t}: ok")) == [], t


def test_subject_must_have_content():
    m = import_module()
    assert m.check_messages(log_of("fix:")) != []


def test_ai_attribution_coaduthor_claude_fails():
    m = import_module()
    errors = m.check_messages(log_of("fix: ok\n\nCo-Authored-By: Claude <noreply>"))
    assert len(errors) == 1
    assert "attribution" in errors[0].lower()


def test_generated_with_fails_case_insensitive():
    m = import_module()
    assert m.check_messages(log_of("fix: ok\n\nGENERATED WITH OpenCode")) != []


def test_robot_emoji_fails():
    m = import_module()
    assert m.check_messages(log_of("fix: ok 🤖")) != []


def test_clean_coaduthor_human_passes():
    m = import_module()
    assert m.check_messages(log_of("fix: ok\n\nCo-Authored-By: B <b@example>")) == []


def test_multi_commit_lists_all_failures():
    m = import_module()
    errors = m.check_messages(log_of("Fix stuff", "feat: ok", "Update README"))
    assert "deadbeef000000" in errors[0]
    assert "deadbeef000002" in errors[-1]
    assert len(errors) == 2


def test_cli_exit_codes():
    ok = run_check(log_of("feat: ok"))
    assert ok.returncode == 0
    bad = run_check(log_of("Bad message"))
    assert bad.returncode == 1
    assert "Bad message" not in bad.stderr  # le message fautif est listé, pas caché
    assert "conventional" in (bad.stdout + bad.stderr).lower()


def test_git_merge_commit_is_skipped():
    """Un merge commit généré par git (>= 2 parents) n'a pas de message
    d'auteur : le gate ne doit pas le refuser (CI PR = checkout de la
    merge ref)."""
    m = import_module()
    p1 = "ba39b21d45b34a5be10817929ee84115f0a76462"
    p2 = "d207dc99d857f02996530edd67fa2c65438890be"
    log = log_of((f"{p1} {p2}", f"Merge {p1} into {p2}"))
    assert m.check_messages(log) == []


def test_one_parent_merge_prefixed_commit_is_checked():
    """Un commit de 1 parent dont la 1re ligne commence par « Merge » est
    écrit par l'auteur : les deux checks s'appliquent."""
    m = import_module()
    errors = m.check_messages(
        log_of("Merge exploit: do bad thing\n\nGenerated with Claude")
    )
    assert len(errors) == 2
    assert all("deadbeef000000" in e for e in errors)


def test_merge_word_in_body_still_detected():
    """Le mot « Merge » dans le body ne masque pas l'attribution IA."""
    m = import_module()
    errors = m.check_messages(
        log_of("fix: ok\n\nGenerated with Claude (before the merge)")
    )
    assert len(errors) == 1
    assert "attribution" in errors[0].lower()


def test_merge_commit_does_not_mask_bad_commit():
    m = import_module()
    errors = m.check_messages(log_of("Bad message", ("abc def", "Merge abc into def")))
    assert len(errors) == 1
    assert "deadbeef000000" in errors[0]


# ---- §3 : ids de finding interdits (fixtures Assoportail + légitimes) ----


def test_audit_subject_fixture_fails():
    """« Audit K3 W6 : … » (Assoportail 3a486d4) : le commit décrit le
    changement, pas le numéro de ligne d'un rapport."""
    m = import_module()
    errors = m.check_messages(log_of("fix: Audit K3 W6 : le lockout n'est plus actif"))
    assert len(errors) == 1
    assert "finding" in errors[0].lower()


def test_md_ids_fixture_fails():
    """« (MD-1 à MD-5) » (Assoportail edf7f70) : les micro-décisions vivent
    dans la spec, pas dans le message."""
    m = import_module()
    errors = m.check_messages(log_of("fix: corrige les points (MD-1 à MD-5)"))
    assert len(errors) == 1
    assert "finding" in errors[0].lower()


def test_closes_fixture_fails():
    m = import_module()
    errors = m.check_messages(log_of("fix: traite Closes D2, D3"))
    assert errors and "finding" in errors[0].lower()


def test_legit_messages_pass():
    """Pas de faux positifs : formes légitimes (spec §3 — la liste de refus
    est travaillée comme la liste légitime)."""
    m = import_module()
    for msg in (
        "fix: ok — sec: n/a",
        "fix: migration PostgreSQL 19",
        "fix: teste (test XSS inclus)",
        "chore: bump versions 1.2.3 et 2026.1",
        "feat: rapport 2026-12-10 rendu",
    ):
        assert m.check_messages(log_of(msg)) == [], msg


# ---- §5 : trailer Model: autorisé, valeur non vide ----


def test_model_trailer_allowed():
    m = import_module()
    assert m.check_messages(log_of("fix: ok\n\nModel: kimi-k3")) == []


def test_model_trailer_multiple_allowed():
    m = import_module()
    log = log_of("fix: ok\n\nModel: kimi-k3\nModel: devllm/glm-5.3")
    assert m.check_messages(log) == []


def test_model_trailer_empty_fails():
    m = import_module()
    errors = m.check_messages(log_of("fix: ok\n\nModel:"))
    assert len(errors) == 1
    assert "Model" in errors[0]


def test_model_trailer_ai_attribution_fails():
    """La valeur de Model: ne contourne pas l'interdiction d'attribution."""
    m = import_module()
    errors = m.check_messages(log_of("fix: ok\n\nModel: generated with Claude"))
    assert len(errors) == 1
    assert "attribution" in errors[0].lower()


# ---- §6 : français accentué bloquant sur les messages ----


def test_accent_missing_blocks():
    m = import_module()
    errors = m.check_messages(log_of("fix: controle la reponse"))
    assert len(errors) == 2
    assert all("accent" in e for e in errors)


def test_accent_identifier_passes():
    """`controle_acces` est un identifiant : la limite de mot ne matche pas."""
    m = import_module()
    assert m.check_messages(log_of("fix: le controle_acces ne change pas")) == []


def test_accent_case_insensitive():
    m = import_module()
    errors = m.check_messages(log_of("fix: Securite du reseau"))
    assert len(errors) == 2


def test_files_mode_warns_exit_zero(tmp_path):
    f = tmp_path / "ui.py"
    f.write_text('MSG = "Verification du controle"\n', encoding="utf-8")
    res = run_files(str(f))
    assert res.returncode == 0
    # le rapport affiche le mot canonique (détection insensible à la casse :
    # « Verification » dans le fichier → « verification » signalé)
    assert "verification" in res.stdout
    assert "controle" in res.stdout


def test_files_mode_strict_blocks(tmp_path):
    f = tmp_path / "ui.py"
    f.write_text("controle\n", encoding="utf-8")
    res = run_files(str(f), strict=True)
    assert res.returncode == 1


def test_files_mode_clean_passes(tmp_path):
    f = tmp_path / "ui.py"
    f.write_text("contrôle vérifié\n", encoding="utf-8")
    res = run_files(str(f))
    assert res.returncode == 0
    assert res.stdout == ""


# ---- §4 : mode --commit (claims ops + suppressions, git réel) ----


def test_commit_mode_ops_path_requires_verified(gitrepo):
    (gitrepo / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    sha = commit_all(gitrepo, "chore: ajoute docker-compose")
    res = run_commit(gitrepo, sha)
    assert res.returncode == 1
    assert "Verified" in res.stdout


def test_commit_mode_ops_with_verified_passes(gitrepo):
    (gitrepo / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    sha = commit_all(
        gitrepo,
        "chore: ajoute docker-compose\n\n"
        "Verified: docker compose config, sortie = services web et api",
    )
    res = run_commit(gitrepo, sha)
    assert res.returncode == 0, res.stdout


def test_commit_mode_proof_is_one_off_passes(gitrepo):
    (gitrepo / "deploy").mkdir()
    (gitrepo / "deploy" / "setup.sh").write_text("echo ok\n", encoding="utf-8")
    sha = commit_all(
        gitrepo,
        "chore: ajoute deploy/setup.sh\n\n"
        "Proof-is-one-off: console cloud, non rejouable depuis le diff",
    )
    res = run_commit(gitrepo, sha)
    assert res.returncode == 0, res.stdout


def test_commit_mode_removal_requires_trailers(gitrepo):
    app = gitrepo / "app.py"
    app.write_text(
        "def keep_a():\n    return 1\n\n\ndef keep_b():\n    return 2\n",
        encoding="utf-8",
    )
    commit_all(gitrepo, "chore: ajoute app")
    app.write_text("def keep_b():\n    return 2\n", encoding="utf-8")
    sha = commit_all(gitrepo, "refactor: retire keep_a")
    res = run_commit(gitrepo, sha)
    assert res.returncode == 1
    assert "Removed" in res.stdout
    assert "Approved-by" in res.stdout


def test_commit_mode_removal_with_trailers_passes(gitrepo):
    app = gitrepo / "app.py"
    app.write_text(
        "def keep_a():\n    return 1\n\n\ndef keep_b():\n    return 2\n",
        encoding="utf-8",
    )
    commit_all(gitrepo, "chore: ajoute app")
    app.write_text("def keep_b():\n    return 2\n", encoding="utf-8")
    sha = commit_all(
        gitrepo,
        "refactor: retire keep_a\n\n"
        "Removed: keep_a (remplacé par keep_b)\n\n"
        "Approved-by: user (question : supprimer ou garder)",
    )
    res = run_commit(gitrepo, sha)
    assert res.returncode == 0, res.stdout


def test_commit_mode_rename_is_not_removal(gitrepo):
    """Un rename git (détection de similarité) n'est pas une suppression."""
    (gitrepo / "app.py").write_text("def shared():\n    return 1\n", encoding="utf-8")
    commit_all(gitrepo, "chore: ajoute app")
    git(gitrepo, "mv", "app.py", "renamed.py")
    sha = commit_all(gitrepo, "refactor: déplace app dans renamed")
    res = run_commit(gitrepo, sha)
    assert res.returncode == 0, res.stdout


def test_commit_mode_move_keeps_capability(gitrepo):
    """Une fonction déplacée d'un fichier à l'autre survit : pas une
    suppression."""
    (gitrepo / "app.py").write_text("def shared():\n    return 1\n", encoding="utf-8")
    commit_all(gitrepo, "chore: ajoute app")
    (gitrepo / "app.py").write_text("x = 1\n", encoding="utf-8")
    (gitrepo / "helper.py").write_text(
        "def shared():\n    return 1\n", encoding="utf-8"
    )
    sha = commit_all(gitrepo, "refactor: déplace shared dans helper")
    res = run_commit(gitrepo, sha)
    assert res.returncode == 0, res.stdout


def test_commit_mode_file_deletion_requires_trailers(gitrepo):
    (gitrepo / "tool.sh").write_text("echo ok\n", encoding="utf-8")
    commit_all(gitrepo, "chore: ajoute tool.sh")
    git(gitrepo, "rm", "-q", "tool.sh")
    sha = commit_all(gitrepo, "chore: retire tool.sh")
    res = run_commit(gitrepo, sha)
    assert res.returncode == 1
    assert "Removed" in res.stdout


def test_commit_mode_markdown_deletion_is_not_removal(gitrepo):
    """Les *.md ne sont pas des capacités (précédent G1 du pre-push)."""
    (gitrepo / "NOTES.md").write_text("note\n", encoding="utf-8")
    commit_all(gitrepo, "docs: ajoute notes")
    git(gitrepo, "rm", "-q", "NOTES.md")
    sha = commit_all(gitrepo, "docs: retire notes")
    res = run_commit(gitrepo, sha)
    assert res.returncode == 0, res.stdout


def test_commit_mode_dependency_removal_requires_trailers(gitrepo):
    pyproject = gitrepo / "pyproject.toml"
    pyproject.write_text(
        '[project]\ndependencies = [\n    "requests>=2.0",\n]\n',
        encoding="utf-8",
    )
    commit_all(gitrepo, "chore: ajoute pyproject")
    pyproject.write_text("[project]\ndependencies = []\n", encoding="utf-8")
    sha = commit_all(gitrepo, "chore: retire requests")
    res = run_commit(gitrepo, sha)
    assert res.returncode == 1
    assert "Removed" in res.stdout


def test_commit_mode_dependency_bump_passes(gitrepo):
    """Un bump de version ne supprime pas la dépendance."""
    pyproject = gitrepo / "pyproject.toml"
    pyproject.write_text(
        '[project]\ndependencies = [\n    "requests>=2.0",\n]\n',
        encoding="utf-8",
    )
    commit_all(gitrepo, "chore: ajoute pyproject")
    pyproject.write_text(
        '[project]\ndependencies = [\n    "requests>=2.3",\n]\n',
        encoding="utf-8",
    )
    sha = commit_all(gitrepo, "chore: bump requests")
    res = run_commit(gitrepo, sha)
    assert res.returncode == 0, res.stdout


def test_commit_mode_applies_message_rules(gitrepo):
    """Le mode --commit applique aussi les règles message (finding-ids)."""
    (gitrepo / "x.txt").write_text("x\n", encoding="utf-8")
    sha = commit_all(gitrepo, "fix: corrige — W6")
    res = run_commit(gitrepo, sha)
    assert res.returncode == 1
    assert "finding" in res.stdout.lower()


def test_commit_mode_merge_commit_skipped(gitrepo):
    """Un merge commit (>= 2 parents) est fabriqué par git : pas de règles
    message (comme check_messages)."""
    (gitrepo / "a.txt").write_text("a\n", encoding="utf-8")
    commit_all(gitrepo, "chore: base")
    git(gitrepo, "checkout", "-q", "-b", "feature")
    (gitrepo / "b.txt").write_text("b\n", encoding="utf-8")
    commit_all(gitrepo, "feat: ajoute b")
    git(gitrepo, "checkout", "-q", "main")
    git(gitrepo, "merge", "-q", "--no-ff", "-m", "Merge branch 'feature'", "feature")
    sha = git(gitrepo, "rev-parse", "HEAD").stdout.strip()
    res = run_commit(gitrepo, sha)
    assert res.returncode == 0, res.stdout


def test_commit_mode_bad_sha_exit_two(gitrepo):
    res = run_commit(gitrepo, "0000000000000000000000000000000000000000")
    assert res.returncode == 2
