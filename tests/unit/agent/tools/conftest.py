from collections.abc import Callable

import pytest

from hare_code.agent.tools import ToolContext


@pytest.fixture
def placed() -> Callable[[ToolContext], ToolContext]:
    """Where a test's tools run: here, in this process. tests/integration/sandbox runs the
    file tools' tests again with one that puts them in a sandbox."""
    return lambda context: context
