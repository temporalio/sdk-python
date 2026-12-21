"""Test importing the optional OpenTelemetry integration in a fresh process."""

import subprocess
import sys


def test_import_without_deprecated_logs_namespace_warning():
    # conftest has already imported OpenTelemetry in this process.
    subprocess.run(
        [
            sys.executable,
            "-Werror:The opentelemetry._logs module is deprecated:DeprecationWarning",
            "-c",
            "import temporalio.contrib.opentelemetry",
        ],
        check=True,
    )
