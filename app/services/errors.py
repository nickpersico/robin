class ValidationError(ValueError):
    """A request broke one or more rules. ``messages`` are safe to show people."""

    def __init__(self, *messages: str):
        super().__init__(" ".join(messages))
        self.messages = list(messages)
