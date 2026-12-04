import logging
import os
from collections.abc import Sequence
from functools import cache, lru_cache
from typing import Any

from eth_typing import ChecksumAddress, HexAddress, HexStr
from hexbytes import HexBytes

from safe_eth.util.http import prepare_http_session

from .exceptions import BundlerClientConnectionException, BundlerClientResponseException
from .user_operation import UserOperation, UserOperationV07
from .user_operation_receipt import UserOperationReceipt

logger = logging.getLogger(__name__)


class BundlerClient:
    """Account Abstraction client for EIP4337 bundlers."""

    def __init__(
        self,
        url: str,
        retry_count: int = 0,
        request_timeout: int = int(
            os.environ.get("BUNDLER_CLIENT_REQUEST_TIMEOUT", "10")
        ),
    ):
        self.url = url
        self.retry_count = retry_count
        self.request_timeout = request_timeout
        self.http_session = prepare_http_session(1, 100, retry_count=retry_count)

    def __str__(self):
        return f"Bundler client at {self.url}"

    def _do_request(
        self, payload: dict[Any, Any] | Sequence[dict[Any, Any]]
    ) -> dict[str, Any] | None | list[dict[str, Any]] | list[str]:
        """
        Send a JSON RPC request to the bundler.

        :param payload: Allows simple request or a batch request
        :return: Result of the request
        :raises BundlerClientConnectionException: If there's a problem connecting to the bundler
        :raises BundlerClientResponseException: If the request from the bundler contains an error
        """
        try:
            response = self.http_session.post(
                self.url, json=payload, timeout=self.request_timeout
            )
        except OSError as exception:
            raise BundlerClientConnectionException(
                f"Error connecting to bundler {self.url} : {exception}"
            ) from exception

        if not response.ok:
            raise BundlerClientConnectionException(
                f"Error connecting to bundler {self.url} : {response.status_code} {response.content!r}"
            )

        bundler_responses = response.json()
        if not isinstance(bundler_responses, list):
            bundler_responses = [bundler_responses]

        results = []
        for rpc_response in bundler_responses:
            result = rpc_response.get("result")
            if not result and "error" in rpc_response:
                error_str = f"Bundler returned error for payload {payload} : {rpc_response['error']}"
                logger.warning(error_str)
                raise BundlerClientResponseException(error_str)
            results.append(result)

        if not isinstance(payload, list):
            return results[0]
        return results

    @staticmethod
    def _parse_user_operation_receipt(
        user_operation_receipt: dict[str, Any],
    ) -> UserOperationReceipt:
        return UserOperationReceipt(
            HexBytes(user_operation_receipt["userOpHash"]),
            user_operation_receipt["entryPoint"],
            user_operation_receipt["sender"],
            int(user_operation_receipt["nonce"], 16),
            user_operation_receipt["paymaster"],
            int(user_operation_receipt["actualGasCost"], 16),
            int(user_operation_receipt["actualGasUsed"], 16),
            user_operation_receipt["success"],
            user_operation_receipt["reason"],
            user_operation_receipt["logs"],
        )

    @staticmethod
    def _get_user_operation_by_hash_payload(
        user_operation_hash: HexStr, request_id: int = 1
    ) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "method": "eth_getUserOperationByHash",
            "params": [user_operation_hash],
            "id": request_id,
        }

    @staticmethod
    def _get_user_operation_receipt_payload(
        user_operation_hash: HexStr, request_id: int = 1
    ) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "method": "eth_getUserOperationReceipt",
            "params": [user_operation_hash],
            "id": request_id,
        }

    @cache  # noqa: B019 - one client per process
    def get_chain_id(self):
        payload = {
            "jsonrpc": "2.0",
            "method": "eth_chainId",
            "params": [],
            "id": 1,
        }
        result = self._do_request(payload)
        return int(result, 16)

    @lru_cache(maxsize=1024)  # noqa: B019 - one client per process
    def get_user_operation_by_hash(
        self, user_operation_hash: HexStr
    ) -> UserOperation | UserOperationV07 | None:
        """
        https://docs.alchemy.com/reference/eth-getuseroperationbyhash.

        :param user_operation_hash:
        :return: ``UserOperation`` or ``None`` if not found
        :raises BundlerClientConnectionException:
        :raises BundlerClientResponseException:
        """
        payload = self._get_user_operation_by_hash_payload(user_operation_hash)
        result = self._do_request(payload)
        if result and isinstance(result, dict):
            return UserOperation.from_bundler_response(user_operation_hash, result)
        else:
            return None

    @lru_cache(maxsize=1024)  # noqa: B019 - one client per process
    def get_user_operation_receipt(
        self, user_operation_hash: HexStr
    ) -> UserOperationReceipt | None:
        """
        https://docs.alchemy.com/reference/eth-getuseroperationreceipt.

        :param user_operation_hash:
        :return: ``UserOperationReceipt`` or ``None`` if not found
        :raises BundlerClientConnectionException:
        :raises BundlerClientResponseException:
        """
        payload = self._get_user_operation_receipt_payload(user_operation_hash)
        result = self._do_request(payload)
        if result and isinstance(result, dict):
            return UserOperationReceipt.from_bundler_response(result)
        else:
            return None

    @lru_cache(maxsize=1024)  # noqa: B019 - one client per process
    def get_user_operation_and_receipt(
        self, user_operation_hash: HexStr
    ) -> tuple[UserOperation | UserOperationV07, UserOperationReceipt] | None:
        """
        Get UserOperation and UserOperationReceipt in the same request using a batch query.

        NOTE: Batch requests are not supported by Pimlico

        :param user_operation_hash:
        :return: Tuple with ``UserOperation`` and ``UserOperationReceipt``, or ``None`` if not found
        :raises BundlerClientConnectionException:
        :raises BundlerClientResponseException:
        """
        payload = [
            self._get_user_operation_by_hash_payload(user_operation_hash, request_id=1),
            self._get_user_operation_receipt_payload(user_operation_hash, request_id=2),
        ]
        results = self._do_request(payload)
        if (
            results
            and isinstance(results, list)
            and len(results) >= 2
            and isinstance(results[0], dict)
            and isinstance(results[1], dict)
        ):
            return UserOperation.from_bundler_response(
                user_operation_hash, results[0]
            ), self._parse_user_operation_receipt(results[1])

        return None

    @cache  # noqa: B019 - one client per process
    def supported_entry_points(self) -> list[ChecksumAddress]:
        """
        https://docs.alchemy.com/reference/eth-supportedentrypoints.

        :return: List of supported entrypoints
        :raises BundlerClientConnectionException:
        :raises BundlerClientResponseException:
        """
        payload = {
            "jsonrpc": "2.0",
            "method": "eth_supportedEntryPoints",
            "params": [],
            "id": 1,
        }
        result = self._do_request(payload)
        if result and isinstance(result, list):
            return [
                ChecksumAddress(HexAddress(HexStr(address)))
                for address in result
                if isinstance(address, str)
            ]

        return []
