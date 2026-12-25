"""A rehearsal runs the release build on a commit that has no tag yet, and publishes nothing."""

import re
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/release.yml"


def jobs():
    text = WORKFLOW.read_text().split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([a-z][a-z-]*):\n", text, flags=re.MULTILINE)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def test_jobs_that_can_publish_do_not_run_in_a_rehearsal():
    publishing = {name: body for name, body in jobs().items() if ": write" in body}
    assert set(publishing) == {"publish", "github-release"}
    for name, body in publishing.items():
        assert "\n    if: ${{ !inputs.rehearse_tag }}\n" in body, name


def test_a_rehearsal_runs_every_other_job_on_its_own_commit():
    text = WORKFLOW.read_text()
    assert text.count("inputs.rehearse_tag && github.sha") == 1
    for name in ("validate", "build"):
        body = jobs()[name]
        assert "ref: ${{ env.SOURCE_REF }}" in body, name
        assert "\n    if:" not in body, name


def test_the_run_title_names_the_rehearsed_tag():
    """The orchestrator in xian-stack finds a rehearsal by this title."""
    assert "format('Rehearsal of {0}', inputs.rehearse_tag)" in WORKFLOW.read_text()
