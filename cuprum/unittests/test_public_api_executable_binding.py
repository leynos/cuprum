"""Package-root re-export of the executable-binding validation exception.

``bind_executable`` is a package-root export, and the exception it raises at
registration should be reachable the same way: an adapter that catches a failed
binding needs one import line, not a discovery round-trip to learn which module
the class lives in. This module pins that export in isolation, beside the
sibling ``test_public_api_*`` modules that keep ``test_public_api`` itself
focused.

The assertion is by identity, not presence: a facade that grew a look-alike
class would make ``except InvalidExecutableBindingError`` miss the raised one.
The structured attributes are asserted on a real rejection, so the re-export
carries the whole contract rather than only the name.
"""

from __future__ import annotations

import pytest

import cuprum as c


def test_invalid_binding_error_is_exported_from_the_package_root() -> None:
    """The validation exception is importable beside ``bind_executable``."""
    from cuprum import executable_paths as paths_module

    assert (
        c.InvalidExecutableBindingError is paths_module.InvalidExecutableBindingError
    ), "the root export must be the class the binding feature raises"
    assert "InvalidExecutableBindingError" in c.__all__, (
        "the exception is public surface; __all__ must name it"
    )
    assert issubclass(c.InvalidExecutableBindingError, ValueError), (
        "callers catching ValueError must keep working"
    )


def test_the_exported_exception_carries_the_structured_rejection() -> None:
    """A real rejection keeps its program, verbatim path, and classified reason."""
    from cuprum import executable_paths as paths_module

    with pytest.raises(c.InvalidExecutableBindingError) as exc_info:
        c.bind_executable(c.ECHO, "bin/echo")
    error = exc_info.value
    assert error.program == c.ECHO, "the error must name the logical program"
    assert error.path == "bin/echo", "the error must quote the path verbatim"
    assert error.reason is paths_module.PathBindingRejection.NOT_ABSOLUTE, (
        "the error must carry the classified reason"
    )
