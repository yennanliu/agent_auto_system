"""HTTP statuses that mean "refused for now", shared by every reader of other people's sites."""

# Throttled / bot-walled / try later: says nothing about the page, board or job asked for,
# so it is never drift, a missing board or an empty listing. 999 is LinkedIn's bot wall.
TRANSIENT_STATUSES = frozenset({403, 408, 425, 429, 999})
