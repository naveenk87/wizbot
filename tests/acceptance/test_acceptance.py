"""Collects every scenario in features/. New .feature files are picked up automatically;
add step definitions under steps/ and register new step modules in conftest.py."""

from pytest_bdd import scenarios

scenarios(".")
