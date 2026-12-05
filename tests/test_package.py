# SPDX-FileCopyrightText: 2026 Daniel Chen
#
# SPDX-License-Identifier: MIT

import denas_base


def test_package_imports():
    assert denas_base.__name__ == "denas_base"
