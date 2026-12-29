import sys
import time
import unittest
from pathlib import Path
from xml.sax.saxutils import quoteattr


class Recorder(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.rows = []
        self._start = 0.0

    def startTest(self, test):
        self._start = time.monotonic()
        super().startTest(test)

    def _row(self, test, status, message=""):
        self.rows.append((test.__class__.__module__ + "." + test.__class__.__name__, test._testMethodName, status, message, time.monotonic() - self._start))

    def addSuccess(self, test):
        super().addSuccess(test)
        self._row(test, "passed")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self._row(test, "failure", str(err[1]))

    def addError(self, test, err):
        super().addError(test, err)
        self._row(test, "error", str(err[1]))


suite = unittest.defaultTestLoader.discover("tests")
result = unittest.TextTestRunner(resultclass=Recorder, verbosity=2).run(suite)
lines = ['<testsuite name="unittest" tests="%d" failures="%d" errors="%d">' % (result.testsRun, len(result.failures), len(result.errors))]
for classname, name, status, message, seconds in result.rows:
    lines.append('<testcase classname=%s name=%s time="%.3f">' % (quoteattr(classname), quoteattr(name), seconds))
    if status in ("failure", "error"):
        lines.append('<%s message=%s/>' % (status, quoteattr(message[:200])))
    lines.append("</testcase>")
lines.append("</testsuite>")
Path("reports").mkdir(exist_ok=True)
Path("reports/junit.xml").write_text("\n".join(lines), encoding="utf-8")
sys.exit(0 if result.wasSuccessful() else 1)
