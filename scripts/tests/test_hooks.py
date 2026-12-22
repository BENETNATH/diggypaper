# managed: harness
"""Test fonctionnel du loop complet hooks + gate (git réel, hooks réels).

Scénarios (le loop tel qu'il s'exécutera dans n'importe quel repo harnessed) :
1. commit sans review → bloqué
2. review (record) → commit passe
3. nouveau commit sans nouvelle review → bloqué (marqueur stale)
4. waiver (user) → commit passe, waiver retiré par post-commit
5. push : le pre-push vérifie les messages de l'intervalle poussé (§8)
6. push (lot B §13) : G2 supprimé — plus d'annotations « sec: »/« cpp: » ;
   le blocage vient de verify_clean (run en échec → refus ; JSON frais KO
   ne fait pas passer le push ; mesure fraîche réutilisée)
7. push (lot B §14-§15) : G4 gros commit sans Approved-by: → bloquant ;
   G5 branche fix/* orpheline → avertissement, push non bloqué
8. prepare-commit-msg (lot B §12) : trailer Tests: écrit depuis le JSON
   frais ; supprimé sans JSON ou JSON périmé
9. harness-doctor (lot B §16) : FAIL sans core.hooksPath ; WARN gate dérivé
10. gates natifs (lot H, S1) : core.hooksPath=scripts désactive .git/hooks/ —
    le pre-push chaîne le framework pre-commit (stage pre-push, intervalle
    poussé) ou .agents/checks/run-all.sh APRÈS les gates G ; le pre-commit
    chaîne le stage pre-commit du framework APRÈS le review-gate ; le
    commit-msg chaîne le stage commit-msg (fichier du message) ; doctor
    signale des gates natifs non chaînés (FAIL) et l'adaptateur CLAUDE.md
"""

import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest


def find_scripts() -> Path:
    """Localise le scripts/ du harness (template ou installé)."""
    p = Path(__file__).resolve().parent
    for _ in range(5):
        if (p / "pre-commit").exists():
            return p
        if (p / "scripts" / "pre-commit").exists():
            return p / "scripts"
        p = p.parent
    raise RuntimeError("scripts/ du harness introuvable")


SCRIPTS = find_scripts()


def git(cwd, *args, check=False, env=None):
    r = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, check=False, env=env
    )
    if check:
        assert r.returncode == 0, r.stderr
    return r


@pytest.fixture
def wired(tmp_path):
    """Dépôt git avec les hooks du harness installés (comme init.sh le fait)."""
    r = tmp_path / "repo"
    r.mkdir()
    dst = r / "scripts"
    shutil.copytree(SCRIPTS, dst)
    # Le verify.sh du harness ne doit pas survivre dans le dépôt factice :
    # copié tel quel, verify_clean l'exécuterait, sa suite relancerait
    # elle-même verify_clean via les pushes des fixtures — récursion
    # infinie (constaté le 2026-12-10). init.sh ne l'installe d'ailleurs
    # pas : verify.sh est propre à chaque dépôt (MD-6).
    (dst / "verify.sh").unlink(missing_ok=True)
    for f in dst.iterdir():
        f.chmod(0o755)
    git(r, "init", "-q", check=True)
    git(r, "config", "user.email", "t@t.t", check=True)
    git(r, "config", "user.name", "t", check=True)
    git(r, "config", "core.hooksPath", "scripts", check=True)
    # bootstrap du dépôt (HEAD absent au premier commit : record impossible,
    # --no-verify une fois ; dans un vrai repo, HEAD existe déjà au moment
    # où init.sh installe les hooks)
    (r / "base.txt").write_text("base\n")
    git(r, "add", "base.txt", check=True)
    git(r, "commit", "-q", "--no-verify", "-m", "chore: base", check=True)
    return r


def test_commit_without_review_blocked(wired):
    (wired / "x.txt").write_text("x\n")
    git(wired, "add", "x.txt", check=True)
    r = git(wired, "commit", "-m", "feat: x")
    assert r.returncode != 0
    assert "review" in r.stderr.lower() or "review" in r.stdout.lower()
    # le commit n'a pas eu lieu
    assert git(wired, "log", "--oneline").stdout.count("\n") == 1


def test_review_then_commit_passes(wired):
    (wired / "x.txt").write_text("x\n")
    git(wired, "add", "x.txt", check=True)
    subprocess.run(
        ["python3", str(wired / "scripts" / "review.py"), "record"],
        cwd=wired,
        check=True,
        capture_output=True,
    )
    git(wired, "commit", "-q", "-m", "feat: x", check=True)
    assert "feat: x" in git(wired, "log", "--oneline").stdout


def test_second_commit_without_new_review_blocked(wired):
    (wired / "x.txt").write_text("x\n")
    git(wired, "add", "x.txt", check=True)
    subprocess.run(
        ["python3", str(wired / "scripts" / "review.py"), "record"],
        cwd=wired,
        check=True,
        capture_output=True,
    )
    git(wired, "commit", "-q", "-m", "feat: x", check=True)
    # le prochain commit, sans nouvelle review, doit être bloqué
    (wired / "y.txt").write_text("y\n")
    git(wired, "add", "y.txt", check=True)
    r = git(wired, "commit", "-m", "feat: y")
    assert r.returncode != 0


def test_waiver_one_commit_then_gone(wired):
    (wired / "x.txt").write_text("x\n")
    git(wired, "add", "x.txt", check=True)
    waiver = wired / ".git" / "hermes-review-waived"
    subprocess.run(
        ["sh", str(wired / "scripts" / "waive-review.sh")],
        cwd=wired,
        check=True,
        capture_output=True,
    )
    assert waiver.exists()
    git(wired, "commit", "-q", "-m", "chore: waived", check=True)
    # post-commit a retiré le waiver
    assert not waiver.exists()
    # et le commit suivant re-requiert une review
    (wired / "y.txt").write_text("y\n")
    git(wired, "add", "y.txt", check=True)
    r = git(wired, "commit", "-m", "feat: y")
    assert r.returncode != 0


@pytest.fixture
def pushed_repo(tmp_path):
    """Dépôt avec remote nu : le pre-push s'exécute sur un vrai push.

    La base est poussée une fois (--no-verify) ; les tests portent ensuite
    sur l'intervalle base..HEAD (spec 2026-12-10 §8).
    """
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote), check=True)
    r = tmp_path / "repo"
    r.mkdir()
    dst = r / "scripts"
    shutil.copytree(SCRIPTS, dst, ignore=shutil.ignore_patterns("__pycache__"))
    # verify.sh du harness retiré du dépôt factice — voir le commentaire du
    # fixture wired (récursion infinie sinon : verify_clean le relancerait
    # depuis la suite qu'il mesure).
    (dst / "verify.sh").unlink(missing_ok=True)
    for f in dst.iterdir():
        f.chmod(0o755)
    git(r, "init", "-q", "-b", "main", check=True)
    git(r, "config", "user.email", "t@t.t", check=True)
    git(r, "config", "user.name", "t", check=True)
    git(r, "config", "core.hooksPath", "scripts", check=True)
    git(r, "remote", "add", "origin", str(remote), check=True)
    (r / "base.txt").write_text("base\n")
    git(r, "add", "-A", check=True)
    git(r, "commit", "-q", "--no-verify", "-m", "chore: base", check=True)
    p = git(r, "push", "-q", "-u", "origin", "main", "--no-verify")
    assert p.returncode == 0, p.stderr
    return r


def review_recorded(repo):
    subprocess.run(
        ["python3", str(repo / "scripts" / "review.py"), "record"],
        cwd=repo,
        check=True,
        capture_output=True,
    )


def test_push_blocked_when_message_has_finding_id(pushed_repo):
    """§8 : l'intervalle poussé passe par check_commits --commit."""
    (pushed_repo / "x.txt").write_text("x\n")
    git(pushed_repo, "add", "x.txt", check=True)
    review_recorded(pushed_repo)
    git(pushed_repo, "commit", "-q", "-m", "fix: corrige le bug — W6", check=True)
    r = git(pushed_repo, "push", "origin", "main")
    assert r.returncode != 0
    assert "finding" in (r.stdout + r.stderr).lower()


def test_push_passes_with_clean_message(pushed_repo):
    (pushed_repo / "x.txt").write_text("x\n")
    git(pushed_repo, "add", "x.txt", check=True)
    review_recorded(pushed_repo)
    git(pushed_repo, "commit", "-q", "-m", "fix: corrige le bug", check=True)
    r = git(pushed_repo, "push", "origin", "main")
    assert r.returncode == 0, r.stderr


# ------------------------------------------------- lot B — §13 : G2 → verify_clean


def test_push_routes_api_without_sec_annotation_passes(pushed_repo):
    """§13 : G2 supprimé — un commit routes/api SANS « sec: » ne bloque plus.

    Le blocage ne vient plus d'une annotation à remplir mais de la
    vérification réelle (verify_clean), qui passe sur ce dépôt factice.
    """
    (pushed_repo / "app_routes.py").write_text("def handler():\n    return 1\n")
    git(pushed_repo, "add", "-A", check=True)
    review_recorded(pushed_repo)
    git(pushed_repo, "commit", "-q", "-m", "feat: ajoute la route", check=True)
    r = git(pushed_repo, "push", "origin", "main")
    assert r.returncode == 0, r.stderr
    assert "G2" not in (r.stdout + r.stderr)


def test_push_blocked_when_verify_clean_fails(pushed_repo):
    """§13 : run verify_clean en échec → refus ; un JSON frais KO ne fait pas passer."""
    (pushed_repo / "pyproject.toml").write_text(
        '[project]\nname = "x"\nversion = "0"\n'
    )
    (pushed_repo / "bad.py").write_text("import os\n")  # ruff F401
    git(pushed_repo, "add", "-A", check=True)
    review_recorded(pushed_repo)
    git(pushed_repo, "commit", "-q", "-m", "feat: ajoute un module", check=True)
    r = git(pushed_repo, "push", "origin", "main")
    assert r.returncode != 0
    assert "verify_clean" in (r.stdout + r.stderr)
    # second push : le JSON frais écrit par l'échec (ok=false) n'est pas réutilisé
    r2 = git(pushed_repo, "push", "origin", "main")
    assert r2.returncode != 0


def test_push_reuses_fresh_measurement(pushed_repo):
    """§13 : mesure fraîche (< 24 h, tree concordant, ok) → pas de re-run."""
    (pushed_repo / "x.txt").write_text("x\n")
    git(pushed_repo, "add", "-A", check=True)
    review_recorded(pushed_repo)
    git(pushed_repo, "commit", "-q", "-m", "fix: corrige le bug", check=True)
    v = subprocess.run(
        ["sh", "scripts/verify_clean.sh"],
        cwd=pushed_repo,
        capture_output=True,
        text=True,
        check=False,
    )
    assert v.returncode == 0, v.stderr
    assert "réutilisée" not in v.stdout  # première mesure : pas de réutilisation
    r = git(pushed_repo, "push", "origin", "main")
    assert r.returncode == 0, r.stderr
    assert "réutilisée" in (r.stdout + r.stderr)


# ------------------------------------------------- lot B — §14 : G4 gros commit


def test_push_blocked_large_commit_without_approved_by(pushed_repo):
    """§14 : nouveau commit > 500 lignes sans trailer Approved-by: → bloquant."""
    (pushed_repo / "big.txt").write_text(
        "\n".join(f"ligne {i}" for i in range(501)) + "\n"
    )
    git(pushed_repo, "add", "-A", check=True)
    review_recorded(pushed_repo)
    git(pushed_repo, "commit", "-q", "-m", "feat: gros lot de lignes", check=True)
    r = git(pushed_repo, "push", "origin", "main")
    assert r.returncode != 0
    out = r.stdout + r.stderr
    assert "G4" in out
    assert "Approved-by" in out


def test_push_passes_large_commit_with_approved_by(pushed_repo):
    """§14 : le trailer d'arbitrage user débloque le gros commit."""
    (pushed_repo / "big.txt").write_text(
        "\n".join(f"ligne {i}" for i in range(501)) + "\n"
    )
    git(pushed_repo, "add", "-A", check=True)
    review_recorded(pushed_repo)
    git(
        pushed_repo,
        "commit",
        "-q",
        "-m",
        "feat: gros lot de lignes",
        "-m",
        "Approved-by: user (arbitrage sur la spec)",
        check=True,
    )
    r = git(pushed_repo, "push", "origin", "main")
    assert r.returncode == 0, r.stderr


# ------------------------------------------------- lot B — §15 : G5 fix/* orphelins


def test_push_warns_orphan_fix_branch(pushed_repo):
    """§15 : branche fix/* non atteinte depuis main → avertissement, push non bloqué."""
    git(pushed_repo, "checkout", "-q", "-b", "fix/urgent", check=True)
    (pushed_repo / "fix.txt").write_text("fix\n")
    git(pushed_repo, "add", "-A", check=True)
    review_recorded(pushed_repo)
    git(pushed_repo, "commit", "-q", "-m", "fix: correctif urgent", check=True)
    git(pushed_repo, "checkout", "-q", "main", check=True)
    (pushed_repo / "y.txt").write_text("y\n")
    git(pushed_repo, "add", "-A", check=True)
    review_recorded(pushed_repo)
    git(pushed_repo, "commit", "-q", "-m", "feat: y", check=True)
    r = git(pushed_repo, "push", "origin", "main")
    assert r.returncode == 0, r.stderr
    out = r.stdout + r.stderr
    assert "G5" in out
    assert "fix/urgent" in out


# ------------------------------------------------- lot B — §12 : prepare-commit-msg


def write_verify_json(
    repo, *, passed, skipped=0, failed=0, ok=True, tree=None, ts=None
):
    """Écrit .git/harness-verify-latest.json au format de verify_clean.sh (§11)."""
    data = {
        "ts": ts or datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "head_sha": git(repo, "rev-parse", "HEAD").stdout.strip(),
        "tree_sha": tree
        if tree is not None
        else git(repo, "write-tree").stdout.strip(),
        "ok": ok,
        "lint": "absent",
        "ty": "absent",
        "tests": {"passed": passed, "skipped": skipped, "failed": failed},
        "files": {"tracked": 1, "ignored_excluded": 0},
        "note": "",
    }
    (repo / ".git" / "harness-verify-latest.json").write_text(
        json.dumps(data, indent=2) + "\n", encoding="utf-8"
    )


def test_prepare_commit_msg_writes_tests_trailer(pushed_repo):
    """§12 : mesure fraîche (tree concordant) → trailer Tests: écrit par le gate."""
    (pushed_repo / "x.txt").write_text("x\n")
    git(pushed_repo, "add", "-A", check=True)
    write_verify_json(pushed_repo, passed=7, skipped=2)
    review_recorded(pushed_repo)
    git(pushed_repo, "commit", "-q", "-m", "feat: x", check=True)
    msg = git(pushed_repo, "log", "-1", "--format=%B").stdout
    assert "Tests: 7 passed, 2 skipped" in msg


def test_prepare_commit_msg_drops_trailer_without_json(pushed_repo):
    """§12 : pas de mesure → une réclamation non vérifiée ne survit pas."""
    (pushed_repo / "x.txt").write_text("x\n")
    git(pushed_repo, "add", "-A", check=True)
    review_recorded(pushed_repo)
    git(
        pushed_repo,
        "commit",
        "-q",
        "-m",
        "feat: x",
        "-m",
        "Tests: 999 passed, 0 skipped",
        check=True,
    )
    msg = git(pushed_repo, "log", "-1", "--format=%B").stdout
    assert "Tests:" not in msg


def test_prepare_commit_msg_stale_json_drops_trailer(pushed_repo):
    """§12 : JSON périmé (tree_sha ≠ write-tree courant) → trailer supprimé."""
    (pushed_repo / "x.txt").write_text("x\n")
    git(pushed_repo, "add", "-A", check=True)
    write_verify_json(pushed_repo, passed=7, tree="0" * 40)
    review_recorded(pushed_repo)
    git(
        pushed_repo,
        "commit",
        "-q",
        "-m",
        "feat: x",
        "-m",
        "Tests: 7 passed, 0 skipped",
        check=True,
    )
    msg = git(pushed_repo, "log", "-1", "--format=%B").stdout
    assert "Tests:" not in msg


def test_prepare_commit_msg_aged_json_drops_trailer(pushed_repo):
    """§12 : JSON de plus de 24 h → trailer supprimé."""
    old = (datetime.now(UTC) - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%SZ")
    (pushed_repo / "x.txt").write_text("x\n")
    git(pushed_repo, "add", "-A", check=True)
    write_verify_json(pushed_repo, passed=7, ts=old)
    review_recorded(pushed_repo)
    git(
        pushed_repo,
        "commit",
        "-q",
        "-m",
        "feat: x",
        "-m",
        "Tests: 7 passed, 0 skipped",
        check=True,
    )
    msg = git(pushed_repo, "log", "-1", "--format=%B").stdout
    assert "Tests:" not in msg


# ------------------------------------------------- lot B — §16 : harness-doctor


def run_doctor(target):
    """harness-doctor sur <target>, template épinglé sur le scripts/ de la suite.

    Le template par défaut de doctor ($scripts/../repo/scripts) n'existe pas
    quand la suite tourne depuis repo/tests : HARNESS_TEMPLATE rend le test
    indépendant de la position de la suite.
    """
    return subprocess.run(
        [str(SCRIPTS / "harness-doctor"), str(target)],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "HARNESS_TEMPLATE": str(SCRIPTS)},
    )


def test_doctor_fails_without_hooks_path(tmp_path):
    """§16 : dépôt git sans core.hooksPath (cas vigicortex) → FAIL, exit non nul."""
    r = tmp_path / "nodox"
    r.mkdir()
    git(r, "init", "-q", check=True)
    res = run_doctor(r)
    assert res.returncode != 0
    assert "FAIL" in res.stdout
    assert "hooksPath" in res.stdout


def test_doctor_warns_modified_gate(wired):
    """§16 : gate modifié sans commit (cas tapitask) → WARN dérive, pas FAIL."""
    # le template repo/ range ses tests hors de scripts/ (repo/tests) : côté
    # repo/tests, le dépôt factice (copie de scripts/) n'a pas scripts/tests/
    (wired / "scripts" / "tests").mkdir(exist_ok=True)
    prepush = wired / "scripts" / "pre-push"
    prepush.write_text(
        prepush.read_text(encoding="utf-8") + "\n# gate modifié localement\n",
        encoding="utf-8",
    )
    res = run_doctor(wired)
    out = res.stdout
    assert "WARN" in out
    assert "pre-push" in out
    assert not [ln for ln in out.splitlines() if ln.startswith("FAIL")]
    assert res.returncode == 0


# ------------------------------------------------- lot H — S1 : gates natifs chaînés


def path_without_pre_commit():
    """PATH privé de tout binaire pre-commit (la suite tourne aussi dans des
    dépôts où pre-commit est installé : le repli doit rester observable)."""
    dirs = os.environ["PATH"].split(os.pathsep)
    return os.pathsep.join(d for d in dirs if not (Path(d) / "pre-commit").exists())


def fake_pre_commit(tmp_path, rc=0):
    """Binaire pre-commit factice en tête du PATH : journalise ses arguments."""
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir(exist_ok=True)
    log = tmp_path / "pre-commit.log"
    exe = bin_dir / "pre-commit"
    exe.write_text(f'#!/bin/sh\necho "$*" >> "{log}"\nexit {rc}\n')
    exe.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{path_without_pre_commit()}"}
    return env, log


def add_run_all(repo, rc=0):
    """.agents/checks/run-all.sh factice (exécutable, traçable, code de sortie fixé)."""
    d = repo / ".agents" / "checks"
    d.mkdir(parents=True, exist_ok=True)
    ra = d / "run-all.sh"
    # sur stderr, comme les messages des gates G : l'ordre reste observable
    ra.write_text(f"#!/bin/sh\necho RUNALL-RAN >&2\nexit {rc}\n")
    ra.chmod(0o755)


def add_pre_commit_config(repo):
    (repo / ".pre-commit-config.yaml").write_text("repos: []\n")


def commit_all(repo, msg, env=None):
    git(repo, "add", "-A", check=True)
    review_recorded(repo)
    git(repo, "commit", "-q", "-m", msg, check=True, env=env)


def test_push_chains_run_all_and_blocks_on_failure(pushed_repo):
    """S1 : sans framework pre-commit, run-all.sh du dépôt est chaîné ; son échec bloque."""
    add_run_all(pushed_repo, rc=1)
    commit_all(pushed_repo, "chore: ajoute les checks natifs")
    env = {**os.environ, "PATH": path_without_pre_commit()}
    r = git(pushed_repo, "push", "origin", "main", env=env)
    assert r.returncode != 0
    assert "RUNALL-RAN" in r.stdout + r.stderr


def test_push_chains_run_all_passing(pushed_repo):
    add_run_all(pushed_repo, rc=0)
    commit_all(pushed_repo, "chore: ajoute les checks natifs")
    env = {**os.environ, "PATH": path_without_pre_commit()}
    r = git(pushed_repo, "push", "origin", "main", env=env)
    assert r.returncode == 0, r.stderr
    assert "RUNALL-RAN" in r.stdout + r.stderr


def test_native_gates_run_after_g_gates_and_never_mask_them(pushed_repo):
    """S1 : ordre G puis natifs ; un natif vert ne rattrape pas un G4 rouge."""
    add_run_all(pushed_repo, rc=0)
    (pushed_repo / "big.txt").write_text(
        "\n".join(f"ligne {i}" for i in range(501)) + "\n"
    )
    commit_all(pushed_repo, "feat: gros lot de lignes")
    env = {**os.environ, "PATH": path_without_pre_commit()}
    r = git(pushed_repo, "push", "origin", "main", env=env)
    assert r.returncode != 0
    assert "G4" in r.stderr and "RUNALL-RAN" in r.stderr
    assert r.stderr.index("G4") < r.stderr.index("RUNALL-RAN")


def test_push_prefers_pre_commit_framework_on_pushed_range(pushed_repo, tmp_path):
    """S1 : .pre-commit-config.yaml + pre-commit appelable → stage pre-push sur
    l'intervalle poussé (sans --from-ref, pre-commit sauterait les hooks
    non always_run, run-all.sh compris) ; run-all.sh n'est pas lancé en double."""
    env, log = fake_pre_commit(tmp_path, rc=0)
    add_pre_commit_config(pushed_repo)
    add_run_all(pushed_repo, rc=0)
    commit_all(pushed_repo, "chore: ajoute la config pre-commit", env=env)
    r = git(pushed_repo, "push", "origin", "main", env=env)
    assert r.returncode == 0, r.stderr
    calls = log.read_text()
    assert "run --hook-stage pre-push" in calls
    assert "--from-ref" in calls and "--to-ref HEAD" in calls
    assert "RUNALL-RAN" not in r.stdout + r.stderr


def test_push_blocked_when_pre_commit_framework_fails(pushed_repo, tmp_path):
    add_pre_commit_config(pushed_repo)
    # commit sans pre-commit appelable (le stage pre-commit est signalé, non bloquant)
    commit_all(
        pushed_repo,
        "chore: ajoute la config pre-commit",
        env={**os.environ, "PATH": path_without_pre_commit()},
    )
    env_ko, log = fake_pre_commit(tmp_path, rc=1)
    r = git(pushed_repo, "push", "origin", "main", env=env_ko)
    assert r.returncode != 0
    assert "--hook-stage pre-push" in log.read_text()


def test_push_config_without_binary_falls_back_to_run_all(pushed_repo):
    """S1 : config présente mais pre-commit introuvable → repli run-all.sh, signalé."""
    add_pre_commit_config(pushed_repo)
    add_run_all(pushed_repo, rc=1)
    env = {**os.environ, "PATH": path_without_pre_commit()}
    commit_all(pushed_repo, "chore: natifs", env=env)
    r = git(pushed_repo, "push", "origin", "main", env=env)
    assert r.returncode != 0
    out = r.stdout + r.stderr
    assert "RUNALL-RAN" in out
    assert "pre-commit introuvable" in out


def test_commit_chains_pre_commit_stage_after_review(wired, tmp_path):
    """S1 : le pre-commit du harnais chaîne le stage pre-commit du framework
    (ruff, detect-private-key, blocage .env…) APRÈS le review-gate."""
    env, log = fake_pre_commit(tmp_path, rc=0)
    add_pre_commit_config(wired)
    (wired / "x.txt").write_text("x\n")
    git(wired, "add", "-A", check=True)
    # sans review : refus du review-gate, le framework n'est pas appelé
    r = git(wired, "commit", "-q", "-m", "feat: x", env=env)
    assert r.returncode != 0
    assert not log.exists()
    review_recorded(wired)
    git(wired, "commit", "-q", "-m", "feat: x", check=True, env=env)
    assert "run --hook-stage pre-commit" in log.read_text()


def test_commit_blocked_when_pre_commit_stage_fails(wired, tmp_path):
    env, _ = fake_pre_commit(tmp_path, rc=1)
    add_pre_commit_config(wired)
    (wired / "x.txt").write_text("x\n")
    git(wired, "add", "-A", check=True)
    review_recorded(wired)
    r = git(wired, "commit", "-q", "-m", "feat: x", env=env)
    assert r.returncode != 0
    assert git(wired, "log", "--oneline").stdout.count("\n") == 1


def test_commit_msg_chains_framework_stage(wired, tmp_path):
    """S1 (fin de G2) : commit-msg chaîne le stage commit-msg du framework
    avec le fichier du message ; son échec bloque le commit."""
    env, log = fake_pre_commit(tmp_path, rc=0)
    add_pre_commit_config(wired)
    (wired / "x.txt").write_text("x\n")
    git(wired, "add", "-A", check=True)
    review_recorded(wired)
    git(wired, "commit", "-q", "-m", "feat: x", check=True, env=env)
    calls = log.read_text()
    assert "run --hook-stage commit-msg --commit-msg-filename" in calls
    assert "COMMIT_EDITMSG" in calls

    # échec au seul stage commit-msg (le stage pre-commit, lui, passe)
    (tmp_path / "fakebin" / "pre-commit").write_text(
        '#!/bin/sh\ncase "$*" in *commit-msg*) exit 1 ;; esac\nexit 0\n'
    )
    (wired / "y.txt").write_text("y\n")
    git(wired, "add", "-A", check=True)
    review_recorded(wired)
    r = git(wired, "commit", "-q", "-m", "feat: y", env=env)
    assert r.returncode != 0
    assert git(wired, "log", "--oneline").stdout.count("\n") == 2


def test_commit_msg_without_config_or_launcher_passes(wired):
    """Sans .pre-commit-config.yaml : silencieux ; config sans lanceur :
    signalé, non bloquant (comme le stage pre-commit)."""
    env = {**os.environ, "PATH": path_without_pre_commit()}
    (wired / "x.txt").write_text("x\n")
    git(wired, "add", "-A", check=True)
    review_recorded(wired)
    r = git(wired, "commit", "-q", "-m", "feat: x", env=env)
    assert r.returncode == 0, r.stderr
    assert "commit-msg" not in r.stderr
    add_pre_commit_config(wired)
    git(wired, "add", "-A", check=True)
    review_recorded(wired)
    r = git(wired, "commit", "-q", "-m", "chore: config", env=env)
    assert r.returncode == 0, r.stderr
    assert "harness commit-msg" in r.stderr


def test_doctor_fails_native_gates_not_chained(wired):
    """S1 : gates natifs présents + pre-push ancien (sans chaînage) → FAIL."""
    (wired / "scripts" / "tests").mkdir(exist_ok=True)
    add_run_all(wired)
    (wired / "scripts" / "pre-push").write_text("#!/bin/sh\nexit 0\n")
    res = run_doctor(wired)
    assert res.returncode != 0
    assert [
        ln for ln in res.stdout.splitlines() if ln.startswith("FAIL") and "natifs" in ln
    ]


def test_doctor_ok_native_gates_chained(wired):
    (wired / "scripts" / "tests").mkdir(exist_ok=True)
    add_run_all(wired)
    res = run_doctor(wired)
    assert [
        ln for ln in res.stdout.splitlines() if ln.startswith("OK") and "natifs" in ln
    ]
    assert res.returncode == 0, res.stdout


def test_doctor_claude_md_parity(wired):
    """S3 : CLAUDE.md absent → WARN ; CLAUDE.md propre au dépôt → OK, intact."""
    (wired / "scripts" / "tests").mkdir(exist_ok=True)
    res = run_doctor(wired)
    assert [
        ln
        for ln in res.stdout.splitlines()
        if ln.startswith("WARN") and "CLAUDE.md" in ln
    ]
    own = "# CLAUDE.md\n\nRègles maison.\n"
    (wired / "CLAUDE.md").write_text(own)
    res = run_doctor(wired)
    assert [
        ln
        for ln in res.stdout.splitlines()
        if ln.startswith("OK") and "CLAUDE.md" in ln
    ]
    assert (wired / "CLAUDE.md").read_text() == own
