"""Transport failures from requests and yfinance's HTTP client."""

from curl_cffi.requests.exceptions import RequestException as CurlRequestError
from requests.exceptions import RequestException
from yfinance.exceptions import YFRateLimitError


MARKET_TRANSPORT_ERRORS = (
    RequestException,
    CurlRequestError,
    ConnectionError,
    TimeoutError,
    YFRateLimitError,
)
