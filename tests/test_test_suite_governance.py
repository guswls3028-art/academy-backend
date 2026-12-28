from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
QUALITY_GATE = REPO_ROOT / ".github" / "workflows" / "quality-gate.yml"
TEST_REQUIREMENTS = REPO_ROOT / "requirements" / "test.txt"
COVERAGE_CONFIG = REPO_ROOT / ".coveragerc"
PYPROJECT = REPO_ROOT / "pyproject.toml"
PYTEST_CONFIG = REPO_ROOT / "pytest.ini"
APP_COVERAGE_SHARDS = {
    "api",
    "billing",
    "core",
    "domains",
    "shared",
    "support",
}


def test_quality_gate_runs_the_default_collected_suite_under_coverage() -> None:
    workflow = QUALITY_GATE.read_text(encoding="utf-8")
    normalized_workflow = " ".join(workflow.replace("\\", "").split())

    assert "python -m pip install -r requirements/test.txt" in workflow
    assert workflow.count("python -m coverage run --parallel-mode") == 2
    assert (
        "python -m coverage run --parallel-mode --source=apps,academy -m pytest "
        "tests/test_smoke.py tests/test_critical_academy_journey.py -v --tb=short -x"
    ) in normalized_workflow
    assert (
        "python -m coverage run --parallel-mode --source=apps,academy -m pytest "
        "-q --tb=short apps/api apps/billing apps/core apps/shared apps/support "
        "tests --ignore=tests/test_smoke.py "
        "--ignore=tests/test_critical_academy_journey.py"
    ) in normalized_workflow
    assert "python -m coverage run --source=apps,academy -m pytest -q --tb=short apps/domains" in workflow
    assert "name: django-coverage-${{ matrix.suite }}" in workflow
    assert "COVERAGE_FILE: coverage.data" in workflow
    assert workflow.count("python -m coverage combine") == 2
    assert (
        "python -m coverage combine coverage-parts/django-coverage-domains/coverage.data "
        "coverage-parts/django-coverage-integration/coverage.data"
    ) in normalized_workflow
    assert (
        "python -m coverage report --fail-under=60.5 --skip-covered --show-missing"
        in workflow
    )


def test_quality_gate_runs_production_shape_postgresql_contracts() -> None:
    workflow = QUALITY_GATE.read_text(encoding="utf-8")
    normalized_workflow = " ".join(workflow.replace("\\", "").split())
    postgresql_job = workflow.split("  postgresql-regression:", 1)[1].split("  postgresql-contract:", 1)[0]

    for required in (
        "postgresql-contract:",
        "image: pgvector/pgvector:0.8.2-pg16-bookworm",
        "DJANGO_SETTINGS_MODULE: apps.api.config.settings.test_pg",
        "TEST_DB_NAME: postgres",
        "DB_HOST: 127.0.0.1",
        'assert connection.vendor == "postgresql"',
        'assert database_name == "postgres"',
    ):
        assert required in workflow

    expected_command = (
        "python -m pytest -q --tb=short "
        "apps/api apps/billing apps/core apps/shared apps/support tests"
    )
    assert expected_command in normalized_workflow
    assert (
        "python -m pytest -q --tb=short apps/domains apps/domains/tools/problem_studio/test_conversions.py "
        "--junitxml=test-results/postgresql.xml"
    ) in normalized_workflow
    assert "name: postgresql-test-results-${{ matrix.suite }}" in postgresql_job
    assert postgresql_job.count("--junitxml=test-results/postgresql.xml") == 2
    assert postgresql_job.count("sudo apt-get install --yes poppler-utils") == 1


def test_test_manifest_covers_runner_api_and_pdf_fixture_imports() -> None:
    requirements = TEST_REQUIREMENTS.read_text(encoding="utf-8")

    for required in (
        "-r ./requirements.txt",
        "-r ./api.txt",
        "pytest==",
        "pytest-django==",
        "coverage==",
        "pdfplumber==",
        "pdf2image==",
    ):
        assert required in requirements


def test_coverage_report_excludes_tests_and_migrations() -> None:
    coverage_config = COVERAGE_CONFIG.read_text(encoding="utf-8")

    for omitted in ("*/migrations/*", "*/tests/*", "*/tests.py", "*/test_*.py"):
        assert omitted in coverage_config


def test_pytest_has_one_authoritative_configuration() -> None:
    assert PYTEST_CONFIG.read_text(encoding="utf-8").startswith("[pytest]")
    assert "[tool.pytest.ini_options]" not in PYPROJECT.read_text(encoding="utf-8")


def test_pytest_patterns_cover_nested_test_modules(pytestconfig) -> None:
    patterns = pytestconfig.getini("python_files")
    missing = [
        path.relative_to(REPO_ROOT).as_posix()
        for path in (REPO_ROOT / "tests").rglob("test_*.py")
        if not any(path.relative_to(REPO_ROOT).match(pattern) for pattern in patterns)
    ]

    assert not missing, f"Test modules outside pytest discovery patterns: {sorted(missing)}"


def test_every_app_test_directory_belongs_to_a_coverage_shard() -> None:
    app_test_roots = {
        path.relative_to(REPO_ROOT / "apps").parts[0]
        for path in (REPO_ROOT / "apps").glob("*/**/tests/test_*.py")
    }

    assert app_test_roots == APP_COVERAGE_SHARDS
