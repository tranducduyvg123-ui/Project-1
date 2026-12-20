"""Pytest entry point for the stdlib continuous regression gate."""
import regression_check


def test_continuous_regression_gate():
    assert '9/9' in regression_check.run_regression_checks()
