"""Reading a job board: the one way to say it does not exist.

"There is no such board" is a fact callers act on (the resolver remembers it for a
month, the country scan records the board as dead), so it has its own type and is
raised only when the platform said so. Every other failure (throttling, 5xx, a
timeout) is raised as itself: we don't know, ask again later.
"""


class BoardMissing(RuntimeError):
    """The platform answered that this board does not exist."""


def board_response(resp, name: str, missing: tuple[int, ...] = (404,)):
    """``resp`` when it is a usable answer. Raises ``BoardMissing("no such <name>")``
    for the statuses this platform gives an unknown board, else the HTTP error itself."""
    if resp.status_code in missing:
        raise BoardMissing(f"no such {name}")
    resp.raise_for_status()
    return resp
