"""TEST-ONLY probe that intentionally fails flake8. DO NOT MERGE.

This file exists solely so the `lint` job is red while verifying the
DevOps auto-merge gates on PR #93.
"""

import os
import sys

PROBE_NOTE = "This deliberately exceeds the configured 120-character line limit so flake8 reports E501 in addition to the unused-import findings."
