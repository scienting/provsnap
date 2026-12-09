# SPDX-FileCopyrightText: 2026 Scienting
# SPDX-License-Identifier: Apache-2.0
"""A check that code raises one exact typed error with one exact message.

A negative test of the pure core names the class it expects, which fixes the
error's `code` and `exit_code`, and the whole message, so that it cannot
pass because of some other failure on the way.
"""

from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

import pytest

from provsnap._core.errors import ProvsnapError


def untyped(value: object) -> Any:  # noqa: ANN401 - hides a wrong type from ty on purpose
    """Pass a value of the wrong type, as untyped input would arrive.

    Args:
        value: Any value.

    Returns:
        The same value, typed so that `ty` accepts it anywhere.
    """
    return value


@contextmanager
def raises_exactly(error: type[ProvsnapError], message: str) -> Generator[None]:
    """Expect the block to raise `error` itself, with exactly `message`.

    Args:
        error: The class of the error; a subclass does not count.
        message: The whole message.

    Yields:
        Nothing; the block runs inside.
    """
    with pytest.raises(error) as caught:
        yield
    assert type(caught.value) is error
    assert str(caught.value) == message
