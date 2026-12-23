import json
import re
from pathlib import Path


REPO_ROOT = Path(__file__).parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "v1-build-and-push-latest.yml"
QUALITY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "quality-gate.yml"

PRODUCTION_DOCKERFILES = {
    "api": REPO_ROOT / "docker" / "api" / "Dockerfile",
    "video": REPO_ROOT / "docker" / "video-worker" / "Dockerfile",
    "messaging": REPO_ROOT / "docker" / "messaging-worker" / "Dockerfile",
    "ai": REPO_ROOT / "docker" / "ai-worker-cpu" / "Dockerfile",
    "tools": REPO_ROOT / "docker" / "tools-worker" / "Dockerfile",
}


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_base_dependency_copy_does_not_duplicate_the_python_layer() -> None:
    dockerfile = _read(REPO_ROOT / "docker" / "Dockerfile.base")

    assert (
        "COPY --from=builder --chown=appuser:appuser "
        "/root/.local /home/appuser/.local"
    ) in dockerfile
    assert "RUN chown -R appuser:appuser /home/appuser" not in dockerfile


def test_selected_base_build_refreshes_apt_packages() -> None:
    dockerfile = _read(REPO_ROOT / "docker" / "Dockerfile.base")
    workflow = _read(WORKFLOW)

    stages = re.split(r"^FROM [^\n]+\n", dockerfile, flags=re.MULTILINE)[1:]
    assert len(stages) == 3
    for stage in stages:
        assert "ARG APT_REFRESH_TOKEN=manual" in stage
        # The package bind mount may precede the command in the same RUN.
        assert re.search(
            r'^RUN (?:--mount=[^\s]+\s+)?test -n "\$\{APT_REFRESH_TOKEN\}"\s+'
            r'&& sh /usr/local/bin/upgrade-apt\.sh',
            stage.replace("\\\n", " "),
            re.MULTILINE,
        )
    assert (
        "build-args: APT_REFRESH_TOKEN="
        "${{ github.run_id }}-${{ github.run_attempt }}"
    ) in workflow
    assert 'changed_matches "^docker/native-security/" && BASE=true' in workflow


def test_native_security_changes_build_and_run_the_arm64_base_in_pr() -> None:
    workflow = _read(QUALITY_WORKFLOW)
    verifier = _read(
        REPO_ROOT / "docker" / "native-security" / "verify-fixed-libs.sh"
    )

    assert 'docker/Dockerfile.base docker/native-security/' in workflow
    assert "name: Native security arm64 image contract" in workflow
    assert "platforms: linux/arm64" in workflow
    assert "load: true" in workflow
    assert "verify-fixed-libs.sh:/tmp/verify-fixed-libs.sh:ro" in workflow
    assert "academy-base:native-security-check sh /tmp/verify-fixed-libs.sh" in workflow
    for package in ("zlib1g", "libpcre2-8-0", "libxml2", "libexpat1"):
        assert f"dpkg-query -W -f='${{Version}}' {package}" in verifier
    native_job = workflow.split("\n  native-security-image:\n", 1)[1].split("\n  static-contract:\n", 1)[0]
    assert "runs-on: ubuntu-24.04-arm" in native_job
    assert "setup-qemu-action" not in native_job
    assert "docker/setup-buildx-action@f87e5991a6d7451dcb8d9637bfbc97413f497069" in workflow
    assert "docker/build-push-action@c3c9e263c25d99ce0380d002d59b67737d91b0dc" in workflow


def test_runtime_dependencies_precede_frequently_changed_source() -> None:
    for service, path in PRODUCTION_DOCKERFILES.items():
        dockerfile = _read(path)
        source_copy = "COPY --chown=appuser:appuser academy ./academy"

        assert source_copy in dockerfile, service
        assert "RUN pip install" in dockerfile, service
        assert dockerfile.index("RUN pip install") < dockerfile.index(source_copy), service


def test_headless_opencv_images_do_not_explicitly_install_system_glib() -> None:
    for service in ("ai", "video"):
        dockerfile = _read(PRODUCTION_DOCKERFILES[service])

        # OCR may verify its transitive GLib dependency, but OpenCV must not
        # introduce a direct system GLib installation (including version pins).
        assert not any(
            line.strip().startswith("libglib2.0-0")
            for line in dockerfile.splitlines()
        ), service

    ai_requirements = _read(REPO_ROOT / "requirements" / "worker-ai-cpu.txt")
    video_requirements = _read(REPO_ROOT / "requirements" / "worker-video.txt")
    assert "opencv-python-headless" in ai_requirements
    assert "opencv-python-headless" in video_requirements
    assert "OpenCV wheel video support OK" in _read(PRODUCTION_DOCKERFILES["ai"])


def test_runtime_images_remove_unused_perl_after_their_final_apt_layer() -> None:
    required_checks = (
        "dpkg --purge --force-remove-essential perl-base",
        "dpkg --audit",
        "apt-get check",
        "! dpkg-query -W perl-base",
        "for package in perl 'perl-modules-*' 'libperl*' libdpkg-perl liberror-perl",
        "! command -v perl",
    )

    base_dockerfile = _read(REPO_ROOT / "docker" / "Dockerfile.base")
    assert base_dockerfile.rfind("apt-get install") < base_dockerfile.rfind(
        "dpkg --purge --force-remove-essential perl-base"
    )
    for check in required_checks:
        assert check in base_dockerfile

    for service in ("api", "video", "ai", "tools"):
        dockerfile = _read(PRODUCTION_DOCKERFILES[service])
        # FFmpeg and CUPS compile in disposable stages. Check every apt layer
        # inherited by the runtime, starting at its verified base image.
        runtime_stage = "base" if service == "video" else "curl-fixed-system"
        runtime_dockerfile = dockerfile.split(
            "FROM ${BASE_IMAGE} AS " + runtime_stage, maxsplit=1
        )[1]
        apt_layers = re.findall(
            r"RUN apt-get update.*?(?=\n\n)", runtime_dockerfile, flags=re.DOTALL
        )

        assert apt_layers, service
        for apt_layer in apt_layers:
            assert "perl-base \\" in apt_layer, service
            assert apt_layer.index("perl-base \\") < apt_layer.index(
                "dpkg --configure -a"
            ), service
            assert apt_layer.index("dpkg --configure -a") < apt_layer.index(
                "dpkg --purge --force-remove-essential perl-base"
            ), service
            assert "apt-get autoremove -y --purge" in apt_layer, service
            assert "apt-get clean" in apt_layer, service
            for check in required_checks:
                assert check in apt_layer, service

    video_dockerfile = _read(PRODUCTION_DOCKERFILES["video"])
    assert [
        line for line in video_dockerfile.splitlines() if line.startswith("COPY --from=")
    ] == [
        "COPY --from=ffmpeg-builder /opt/academy-ffmpeg /opt/academy-ffmpeg",
        "COPY --from=captions-builder /opt/academy-captions /opt/academy-captions",
    ]
    captions = video_dockerfile.split(" AS captions-builder", 1)[1].split(" AS ffmpeg-builder", 1)[0]
    assert "cmake --build /tmp/build --target whisper-cli" in captions
    assert "base.bin' | sha256sum -c -" in captions
    assert video_dockerfile.index("COPY --from=captions-builder") < video_dockerfile.index(
        'RUN --network=none PYTHONPATH="$PWD" python -B -m academy.adapters.video.lesson_speech'
    )

    tools_dockerfile = _read(PRODUCTION_DOCKERFILES["tools"])
    assert [
        line for line in tools_dockerfile.splitlines() if line.startswith("COPY --from=")
    ] == ["COPY --from=cups-openssl-build /out/ /tmp/academy-cups/"]

    messaging_dockerfile = _read(PRODUCTION_DOCKERFILES["messaging"])
    assert "FROM ${BASE_IMAGE}" in messaging_dockerfile
    assert "apt-get install" not in messaging_dockerfile


def test_reviewed_runtime_images_own_exact_high_budgets() -> None:
    document = json.loads(
        _read(REPO_ROOT / "docs" / "ssot" / "ecr-high-risk-baseline.json")
    )
    baseline = document["maximumHighFindings"]

    assert document["schemaVersion"] == 3
    assert set(baseline) == {
        "academy-base",
        "academy-api",
        "academy-video-worker",
        "academy-messaging-worker",
        "academy-ai-worker-cpu",
        "academy-tools-worker",
    }
    assert all(type(count) is int and count >= 0 for count in baseline.values())
    exact_counts = {repository: 0 for repository in baseline}
    assert "knownHighFindings" not in document
    assert all(
        finding["vendorTracker"]
        == f"https://security-tracker.debian.org/tracker/{finding['cve']}"
        and (finding["expiresOn"] or (
            finding.get("indefiniteAcceptance") is True
            and finding.get("approvedOn")
            and finding.get("approvalReference")
        ))
        and len(finding["rationale"].strip()) >= 40
        for finding in document["acceptedHighFindings"]
    )
    for finding in document["acceptedHighFindings"]:
        for repository in finding["repositories"]:
            exact_counts[repository] += 1
    assert exact_counts == baseline
    assert all(
        finding["packageName"] != "perl"
        for finding in document["acceptedHighFindings"]
    )

    critical_document = json.loads(
        _read(REPO_ROOT / "docs" / "ssot" / "ecr-critical-risk-acceptance.json")
    )
    assert all(
        finding["packageName"] != "perl"
        for finding in critical_document["acceptedFindings"]
    )


def test_runtime_images_build_in_parallel_before_candidate_assembly() -> None:
    workflow = _read(WORKFLOW)
    prepare = workflow.split("\n  prepare-build:\n", maxsplit=1)[1].split(
        "\n  build-runtime-images:\n", maxsplit=1
    )[0]
    runtime_build = workflow.split("\n  build-runtime-images:\n", maxsplit=1)[1].split(
        "\n  build-and-push:\n", maxsplit=1
    )[0]
    assembly = workflow.split("\n  build-and-push:\n", maxsplit=1)[1].split(
        "\n  verify-api-development:\n", maxsplit=1
    )[0]

    assert "base_image_uri: ${{ steps.base-image.outputs.uri }}" in prepare
    assert "strategy:" in runtime_build
    assert "fail-fast: false" in runtime_build
    assert "max-parallel: 5" in runtime_build
    assert runtime_build.count("repository: academy-") == 5
    assert runtime_build.count("uses: docker/build-push-action@") == 1
    assert "build-args: BASE_IMAGE=${{ needs.prepare-build.outputs.base_image_uri }}" in runtime_build
    assert "needs: [detect-changes, prepare-build, build-runtime-images]" in assembly
    assert "Gate all candidate images on completed ECR critical scan" in assembly


def test_production_source_copies_have_final_ownership() -> None:
    for service, path in PRODUCTION_DOCKERFILES.items():
        for line in _read(path).splitlines():
            stripped = line.strip()
            if stripped.startswith(("COPY academy", "COPY apps", "COPY libs")):
                raise AssertionError(f"{service} has an ownership-copy regression: {line}")
            if stripped.startswith(("COPY manage.py", "COPY scripts")):
                raise AssertionError(f"{service} has an ownership-copy regression: {line}")



def test_api_waits_for_tools_and_video_consumers_before_producing_new_job_types() -> None:
    workflow = _read(WORKFLOW)
    api = workflow.split("\n  deploy-api:\n", maxsplit=1)[1].split(
        "\n  deploy-messaging:\n", maxsplit=1
    )[0]
    tools = workflow.split("\n  deploy-tools:\n", maxsplit=1)[1].split(
        "\n  deploy-video:\n", maxsplit=1
    )[0]

    # Wait for the selected worker rollout and exact runtime readback before the API can enqueue new jobs.
    for job in ("deploy-tools", "deploy-video"):
        assert re.search(rf"needs: \[[^\n]*\b{job}\b[^\n]*\]", api)
        assert f"(needs.{job}.result == 'success' || needs.{job}.result == 'skipped')" in api
    assert "needs: [detect-changes, build-and-push, verify-api-preprod, run-migrations]" in tools
    assert "Wait for Tools refresh to complete" in tools
    assert "Verify Tools warm runtime digest" in tools


def test_api_refresh_preserves_capacity_and_uses_native_replacement_headroom() -> None:
    workflow = _read(WORKFLOW)
    deploy_api = workflow.split("\n  deploy-api:\n", maxsplit=1)[1].split(
        "\n  deploy-messaging:\n", maxsplit=1
    )[0]

    assert "Ensure API ASG deploy headroom" not in deploy_api
    assert "--min-size" not in deploy_api
    assert "--desired-capacity" not in deploy_api
    assert "Ensure API ASG launch-before-terminate ceiling" in deploy_api
    assert '\\"MinHealthyPercentage\\":100' in deploy_api
    assert '\\"MaxHealthyPercentage\\":200' in deploy_api
    assert '\\"InstanceWarmup\\":${API_INSTANCE_WARMUP}' in deploy_api
    assert "Restore API ASG max-size ceiling" in deploy_api
    assert deploy_api.index("Restore API ASG max-size ceiling") < deploy_api.index(
        "Compensate failed API pin or refresh"
    )


def test_api_refresh_max_healthy_percentage_is_in_the_runtime_ssot() -> None:
    params = _read(REPO_ROOT / "docs" / "ssot" / "params.yaml")
    loader = _read(REPO_ROOT / "scripts" / "v1" / "core" / "ssot.ps1")
    manual_refresh = _read(
        REPO_ROOT / "scripts" / "v1" / "deploy-api-and-verify-workers.ps1"
    )

    assert "instanceRefreshMaxHealthyPercentage: 200" in params
    assert "ApiInstanceRefreshMaxHealthyPercentage" in loader
    assert "ApiInstanceRefreshMaxHealthyPercentage" in manual_refresh
    assert "$refreshRequiredMax = $refreshDesired + 1" in manual_refresh
    assert '"--max-size", [string]$refreshRequiredMax' in manual_refresh
    assert '"--max-size", [string]$refreshOriginalMax' in manual_refresh
    assert "API refresh ceiling readback mismatch after restore" in manual_refresh


def test_api_compensation_refresh_uses_and_restores_native_headroom() -> None:
    compensation = _read(REPO_ROOT / "scripts" / "v1" / "pin-asg-image.ps1")

    assert "$script:ApiInstanceRefreshMinHealthyPercentage" in compensation
    assert "$script:ApiInstanceRefreshMaxHealthyPercentage" in compensation
    assert "$script:ApiInstanceRefreshInstanceWarmup" in compensation
    assert "$requiredMaxSize = $desiredCapacity + 1" in compensation
    assert "restore $Service compensation refresh ceiling" in compensation
    assert "$Service compensation refresh ceiling readback mismatch" in compensation
