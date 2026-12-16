#
# PartCAD, 2026
#
# Licensed under Apache License, Version 2.0.
#
"""PartCAD's half of a run, importable as it is when PartCAD runs the script; and the tests that need it, counted.

The analysis scripts import `cae_support` -- PartCAD's verdicts, the one
conversion of a run's limits (`numbers`), the one way a number is written for a
person (`figures`), and through it the record writer, `record` -- which live
beside PartCAD's meta-wrapper and are on `sys.path` whenever PartCAD runs an
implementation; the tests read a result back with `cae_result`, from the same
directory. Under pytest nothing put them there, so this does: from
`$PARTCAD_WRAPPERS` where it is set (a checkout's `src/partcad/wrappers`, which
is what CI hands it), else from the `partcad` installed beside the tests, found
without importing it. In front of the path, so the wrappers named win over an
older `partcad`'s.

A test that needs any of that is marked `record`, and on a PartCAD without it
skips with the one reason below -- it does not fail, and it does not say a
version, because the release that has it is the one this package's change is
merged as. So a run against such a PartCAD is green with every one of those
skipped, and says it: the summary line, which a CI job writes to its summary
too (`$GITHUB_STEP_SUMMARY`), says how many ran against the record; and a run
whose PartCAD has the record and in which none ran fails.

A test that runs the solver says what it needs with `needs` (or `missing`,
`import_needed`), and skips without it - except in the job that runs the tests
in this package's image, which sets `PC_REQUIRE_SOLVER`: there it fails, since
the image without its solver is what it is run to catch.

This file is the same in every CAE package that hands PartCAD a result.
"""

import importlib.util
import os
import sys

import pytest


def _wrappers():
    """Where PartCAD's wrappers are: '$PARTCAD_WRAPPERS', or the 'partcad' installed here; None for neither."""
    named = os.environ.get("PARTCAD_WRAPPERS")
    if named:
        return named
    try:
        spec = importlib.util.find_spec("partcad")
    except (ImportError, ValueError):
        return None
    for location in (spec.submodule_search_locations or []) if spec else []:
        return os.path.join(location, "wrappers")
    return None


WRAPPERS = _wrappers()
if WRAPPERS and os.path.isfile(os.path.join(WRAPPERS, "cae_support.py")) and WRAPPERS not in sys.path:
    sys.path.insert(0, WRAPPERS)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _has_record():
    """Whether the PartCAD found has the result record, its limits of a run, the one conversion of limits, 'figures'."""
    try:
        import cae_result
        import cae_support
        import record
    except ImportError:
        return False
    return (
        hasattr(record, "Result")
        and hasattr(record, "RUN")
        and hasattr(cae_result, "RUN")
        and hasattr(cae_support, "numbers")
        and hasattr(cae_support, "Misconfigured")
        and hasattr(cae_support, "figures")
    )


RECORD = _has_record()

# The one reason every test that needs the record skips with.
NO_RECORD = (
    "needs PartCAD's result record (record.Result, cae_result, cae_support.numbers, cae_support.figures), which "
    "the PartCAD found here does not have: set PARTCAD_WRAPPERS to the wrappers of one that does"
)

# Set ('PC_REQUIRE_SOLVER=1') by the one CI job that runs these tests inside the
# image this package builds, and by nothing else: there the solver, gmsh and the
# CAD kernel are what the image and the job put in, so an end-to-end test that
# would skip for want of one is an image without it - and it fails, saying
# which, rather than passing with the solver never run. Anywhere else such a
# test skips, as on a machine with no solver it has to.
REQUIRE_SOLVER = os.environ.get("PC_REQUIRE_SOLVER", "").strip() not in ("", "0")


def missing(reason):
    """What an end-to-end test needs is not here: skipped with 'reason' - failed, where PC_REQUIRE_SOLVER is set."""
    if REQUIRE_SOLVER:
        pytest.fail(
            "%s - and PC_REQUIRE_SOLVER is set: this is the image the solver runs in, and it is missing from it"
            % reason,
            pytrace=False,
        )
    pytest.skip(reason)


def import_needed(name):
    """The module 'name', which an end-to-end test needs: 'pytest.importorskip', but through 'missing'."""
    try:
        return importlib.import_module(name)
    except ImportError as e:
        said = str(e)
    missing("needs %s, which cannot be imported here: %s" % (name, said))


def needs(present, reason):
    """The mark of an end-to-end test that needs what 'present' says is here: through 'missing' where it is not."""
    return pytest.mark.needs(present=bool(present), reason=reason)


_COUNTS = {"passed": 0, "failed": 0, "skipped": 0}


def pytest_configure(config):
    config.addinivalue_line(
        "markers", "record: needs PartCAD's result record; skipped with one reason without it, and counted"
    )
    config.addinivalue_line(
        "markers", "needs(present, reason): an end-to-end test's solver; skipped without it, failed where required"
    )


def pytest_runtest_setup(item):
    if item.get_closest_marker("record") is not None and not RECORD:
        pytest.skip(NO_RECORD)
    for mark in item.iter_markers("needs"):
        if not mark.kwargs["present"]:
            missing(mark.kwargs["reason"])


def pytest_runtest_logreport(report):
    if "record" not in report.keywords:
        return
    if report.when == "setup" and report.skipped:
        _COUNTS["skipped"] += 1
    elif report.when == "setup" and report.failed:
        _COUNTS["failed"] += 1
    elif report.when == "call":
        _COUNTS["passed" if report.passed else "skipped" if report.skipped else "failed"] += 1


def summary():
    """The line a run ends with, and whether it fails the run: the record found here, and no test ran against it."""
    ran = _COUNTS["passed"] + _COUNTS["failed"]
    if RECORD:
        said = "%d test(s) ran against PartCAD's result record: %d passed, %d failed, %d skipped." % (
            ran,
            _COUNTS["passed"],
            _COUNTS["failed"],
            _COUNTS["skipped"],
        )
        if ran == 0:
            said += " The PartCAD found here has the record, so none running is a failure."
        return said, ran == 0
    return (
        "0 tests ran against PartCAD's result record: the PartCAD found here has none, so the %d that need it "
        "were skipped." % _COUNTS["skipped"],
        False,
    )


def pytest_terminal_summary(terminalreporter):
    terminalreporter.write_sep("-", "PartCAD's result record")
    terminalreporter.write_line(summary()[0])


def pytest_sessionfinish(session, exitstatus):
    if hasattr(session.config, "workerinput"):
        # A pytest-xdist worker: what it ran is counted where its reports go.
        return
    said, fails = summary()
    written = os.environ.get("GITHUB_STEP_SUMMARY")
    if written:
        with open(written, "a", encoding="utf-8") as f:
            f.write(said + "\n")
    if fails and session.exitstatus == 0:
        session.exitstatus = 1
