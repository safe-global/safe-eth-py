import json
import os
from functools import cache
from typing import Any
from urllib.parse import urljoin

import aiohttp

from ...util.http import prepare_http_session, wrap_http_exceptions
from .. import EthereumNetwork
from ..utils import fast_is_checksum_address
from .contract_metadata import ContractMetadata


class SourcifyClientException(Exception):
    pass


class SourcifyClientConfigurationProblem(Exception):
    pass


class SourcifyRateLimitError(SourcifyClientException):
    pass


class SourcifyConnectionError(SourcifyClientException, ConnectionError):
    """Sourcify could not be reached, or its response is not the expected JSON."""


class SourcifyHttpError(SourcifyClientException):
    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__(f"Error connecting to Sourcify, HTTP {status_code}")


class SourcifyClient:
    """
    Get contract metadata from Sourcify.

    Matches can be full or partial:

      - Full: Both the source files and the metadata files were an exact match between the deployed bytecode
        and the published files.
      - Partial: Source code compiles to the same bytecode and thus the contract behaves in the same way,
        but the source code can be different: variables can have misleading names,
        comments can be different and especially the NatSpec comments could have been modified.

    Reference: https://docs.sourcify.dev/docs/api/
    """

    def __init__(
        self,
        network: EthereumNetwork = EthereumNetwork.MAINNET,
        base_url_api: str = os.environ.get(
            "SOURCIFY_BASE_URL_API", "https://sourcify.dev"
        ),
        request_timeout: int = int(
            os.environ.get("SOURCIFY_CLIENT_REQUEST_TIMEOUT", "10")
        ),
        max_requests: int = int(os.environ.get("SOURCIFY_CLIENT_MAX_REQUESTS", "100")),
    ):
        self.network = network
        self.base_url_api = base_url_api
        self.http_session = prepare_http_session(10, max_requests)
        self.request_timeout = request_timeout
        if not self.is_chain_supported(network.value):
            raise SourcifyClientConfigurationProblem(
                f"Network {network.name} - {network.value} not supported"
            )

    @staticmethod
    def _is_contract_not_verified(contract_data: Any) -> bool:
        """
        Check if a Sourcify HTTP 404 response is for a contract that is not verified.

        Sourcify answers HTTP 404 with the contract object and ``match: null`` when the
        contract is not verified. Any other 404 (unknown route, proxy page) is an error

        :param contract_data: Decoded response of the contract endpoint
        :return: ``True`` if the response says the contract is not verified
        """
        return (
            isinstance(contract_data, dict)
            and "match" in contract_data
            and contract_data["match"] is None
        )

    @classmethod
    def _process_response(cls, status_code: int, response_text: str) -> Any:
        """
        Decode a Sourcify response, or raise the exception for its HTTP status.

        :param status_code: HTTP status code of the response
        :param response_text: Body of the response
        :return: Decoded response, also for the HTTP 404 of a contract that is not
            verified
        :raises SourcifyRateLimitError: If the rate limit is reached
        :raises SourcifyHttpError: For any other non ok HTTP status code
        :raises json.JSONDecodeError: If a successful response is not JSON
        """
        if status_code == 404:
            try:
                response_json = json.loads(response_text)
            except json.JSONDecodeError:
                response_json = None
            if cls._is_contract_not_verified(response_json):
                return response_json
        if status_code == 429:
            raise SourcifyRateLimitError(f"Rate limit reached, HTTP {status_code}")
        if status_code >= 400:
            raise SourcifyHttpError(status_code)
        return json.loads(response_text)

    def _do_request(self, url: str) -> Any:
        """
        Request ``url`` and return the decoded response.

        :return: Decoded response, also for the HTTP 404 of a contract that is not
            verified
        :raises SourcifyRateLimitError: If the rate limit is reached
        :raises SourcifyHttpError: For any other non ok HTTP status code
        :raises SourcifyConnectionError: If Sourcify cannot be reached or the response
            cannot be decoded
        """
        with wrap_http_exceptions(url, SourcifyConnectionError):
            response = self.http_session.get(url, timeout=self.request_timeout)
            return self._process_response(response.status_code, response.text)

    def is_chain_supported(self, chain_id: int) -> bool:
        """
        Check if Sourcify supports a chain.

        :param chain_id: Chain id to check
        :return: ``True`` if Sourcify supports the chain
        :raises OSError: If the list of chains cannot be loaded from Sourcify
        """
        try:
            chains = self.get_chains()
        except SourcifyClientException as exc:
            raise OSError("Cannot get chains for SourcifyClient") from exc
        if not chains:
            raise OSError("Cannot get chains for SourcifyClient")
        for chain in chains:
            if not isinstance(chain, dict):
                continue
            chain_id_value = chain.get("chainId")
            if chain_id_value is None:
                continue
            try:
                if chain_id == int(chain_id_value):
                    return True
            except (TypeError, ValueError):
                continue
        return False

    @cache  # noqa: B019 - one client per process
    def get_chains(self) -> list[Any]:
        """
        Get the chains supported by Sourcify.

        :return: Chains supported by Sourcify
        :raises SourcifyRateLimitError: If the rate limit is reached
        :raises SourcifyHttpError: For any other non ok HTTP status code
        :raises SourcifyConnectionError: If Sourcify cannot be reached or the response
            is not a JSON list
        """
        url = urljoin(self.base_url_api, "/server/chains")
        chains = self._do_request(url)
        if not isinstance(chains, list):
            raise SourcifyConnectionError(
                f"Expected a list of chains from {url}, got {type(chains).__name__}"
            )
        return chains

    @staticmethod
    def _get_object_field(data: dict[str, Any], field: str) -> dict[str, Any]:
        """
        Get a field of a JSON object that must hold a JSON object or null.

        :param data: JSON object of the response
        :param field: Field that holds a JSON object or null
        :return: Value of the field, empty if it is missing or null
        :raises SourcifyConnectionError: If the field is not a JSON object
        """
        value = data.get(field) or {}
        if not isinstance(value, dict):
            raise SourcifyConnectionError(
                f"Expected a JSON object in `{field}`, got {type(value).__name__}"
            )
        return value

    def _process_v2_contract_data(
        self, contract_data: dict[str, Any]
    ) -> ContractMetadata:
        """
        Build the contract metadata from a Sourcify v2 contract response.

        :raises SourcifyConnectionError: If a field does not have the expected type
        """
        abi = contract_data.get("abi") or []
        if not isinstance(abi, list):
            raise SourcifyConnectionError(
                f"Expected a JSON list in `abi`, got {type(abi).__name__}"
            )
        name = self._get_object_field(contract_data, "compilation").get("name")
        if not name:
            metadata = self._get_object_field(contract_data, "metadata")
            settings = self._get_object_field(metadata, "settings")
            compilation_target = self._get_object_field(settings, "compilationTarget")
            values = list(compilation_target.values())
            name = values[0] if values else None
        # exact_match means full match (not partial); plain "match" means partial match
        partial_match = contract_data.get("match") != "exact_match"
        return ContractMetadata(name, abi, partial_match)

    def _process_contract_response(
        self, url: str, contract_data: Any
    ) -> ContractMetadata | None:
        """
        Build the contract metadata from the response of the contract endpoint.

        :param url: Url requested, used for the error message
        :param contract_data: Decoded response of the contract endpoint
        :return: Contract metadata, ``None`` if the contract is not verified
        :raises SourcifyConnectionError: If the response is neither a verified nor a
            not verified contract
        """
        if self._is_contract_not_verified(contract_data):
            return None
        if not isinstance(contract_data, dict) or not contract_data.get("match"):
            raise SourcifyConnectionError(
                f"Expected a contract object with a match from {url}, "
                f"got {type(contract_data).__name__}"
            )
        return self._process_v2_contract_data(contract_data)

    def get_contract_metadata(self, contract_address: str) -> ContractMetadata | None:
        """
        Get the metadata of a contract verified on Sourcify.

        :param contract_address: Checksummed contract address
        :return: Contract metadata, ``None`` if the contract is not verified
        :raises SourcifyRateLimitError: If the rate limit is reached
        :raises SourcifyHttpError: For any other non ok HTTP status code
        :raises SourcifyConnectionError: If Sourcify cannot be reached or the response
            is not the expected JSON
        """
        assert fast_is_checksum_address(contract_address), (
            "Expecting a checksummed address"
        )

        url = urljoin(
            self.base_url_api,
            f"/server/v2/contract/{self.network.value}/{contract_address}?fields=abi,metadata,compilation.name",
        )
        contract_data = self._do_request(url)
        return self._process_contract_response(url, contract_data)


class AsyncSourcifyClient(SourcifyClient):
    def __init__(
        self,
        network: EthereumNetwork = EthereumNetwork.MAINNET,
        base_url_api: str = os.environ.get(
            "SOURCIFY_BASE_URL_API", "https://sourcify.dev"
        ),
        request_timeout: int = int(
            os.environ.get("SOURCIFY_CLIENT_REQUEST_TIMEOUT", "10")
        ),
        max_requests: int = int(os.environ.get("SOURCIFY_CLIENT_MAX_REQUESTS", "100")),
    ):
        super().__init__(network, base_url_api, request_timeout, max_requests)
        # Limit simultaneous connections to the same host.
        self.async_session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit_per_host=max_requests)
        )

    async def _async_do_request(self, url: str) -> Any:
        """Asynchronous version of _do_request."""
        with wrap_http_exceptions(url, SourcifyConnectionError):
            async with self.async_session.get(
                url, timeout=aiohttp.ClientTimeout(total=self.request_timeout)
            ) as response:
                return self._process_response(
                    response.status, await response.text(errors="replace")
                )

    async def async_get_contract_metadata(
        self, contract_address: str
    ) -> ContractMetadata | None:
        """Asynchronous version of get_contract_metadata."""
        assert fast_is_checksum_address(contract_address), (
            "Expecting a checksummed address"
        )

        url = urljoin(
            self.base_url_api,
            f"/server/v2/contract/{self.network.value}/{contract_address}?fields=abi,metadata,compilation.name",
        )
        contract_data = await self._async_do_request(url)
        return self._process_contract_response(url, contract_data)
