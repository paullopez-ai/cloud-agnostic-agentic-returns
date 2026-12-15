"""Placeholder test — keeps CI green on the skeleton, before real tests exist.

WHY THIS FILE EXISTS:
    pytest exits with a FAILURE code (exit code 5) if it can't find ANY tests to
    run. On Day 1 the app folders are empty stubs, so without at least one test
    the CI job for this folder would go red for the wrong reason. This single
    trivially-passing test lets CI verify the pipeline itself (install + collect
    + run) works, independent of any product code.

    Delete this file on the day you add real tests for this component.

pytest docs: https://docs.pytest.org/en/stable/how-to/writing_tests.html
"""


def test_placeholder():
    """A no-op test that always passes. Exists only so pytest finds >=1 test."""
    pass
