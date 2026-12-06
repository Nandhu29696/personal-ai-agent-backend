"""What every mail and calendar provider raises, so callers handle Google and Microsoft alike."""


class ProviderError(Exception):
    def __init__(self, message: str, *, reauth: bool = False, stale_token: bool = False) -> None:
        super().__init__(message)
        self.reauth = reauth  # the user must connect again
        self.stale_token = stale_token  # refresh the access token and retry once
