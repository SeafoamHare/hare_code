"""write_file gives the same results from a sandbox: its unit tests again, with conftest's
`placed`, which puts the tool there."""

from tests.unit.agent.tools.test_write_file import *  # noqa: F403

# It breaks os.replace in this process, which a sandbox does not see.
del test_no_temporary_file_is_left_behind  # noqa: F821
