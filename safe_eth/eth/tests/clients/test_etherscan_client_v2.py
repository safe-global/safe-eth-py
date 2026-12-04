import asyncio
import os
import time
import unittest
from typing import Any
from unittest import mock

from django.test import TestCase

import pytest
import requests

from ... import EthereumNetwork
from ...clients import (
    EtherscanClientException,
    EtherscanClientV2,
    EtherscanConnectionError,
    EtherscanDailyRateLimitError,
    EtherscanHttpError,
    EtherscanRateLimitError,
    EtherscanTemporaryError,
)
from ...clients.etherscan_client_v2 import AsyncEtherscanClientV2
from .mocks import sourcify_safe_metadata

# Errors on the Etherscan side that are out of our control. Network tests skip on them,
# while any other `EtherscanClientException` (e.g. an invalid API key) fails the test
ETHERSCAN_TRANSIENT_ERRORS = (
    EtherscanRateLimitError,
    EtherscanTemporaryError,
    EtherscanConnectionError,
    EtherscanHttpError,
)


def build_error_response_json(
    result: str | None, message: str | None = "NOTOK"
) -> dict[str, Any]:
    return {"status": "0", "message": message, "result": result}


class TestEtherscanClientV2ResponseProcessing(unittest.TestCase):
    def test_process_response_json(self):
        result = [{"ContractName": "GnosisSafe", "ABI": "[]"}]
        self.assertEqual(
            EtherscanClientV2._process_response_json(
                {"status": "1", "message": "OK", "result": result}
            ),
            result,
        )

    def test_process_response_json_rate_limit(self):
        """Each rate limit message raises its rate limit exception."""
        rate_limit_message_exceptions = (
            (
                "Max rate limit reached, please use API Key for higher rate limit",
                EtherscanRateLimitError,
            ),
            ("Max calls per sec rate limit reached (5/sec)", EtherscanRateLimitError),
            (
                "Max daily rate limit reached. 100000 (100%) of 100000 day/limit",
                EtherscanDailyRateLimitError,
            ),
            (
                "Community Free API limit reached. Resets 2026-06-24 12:00:00 UTC.",
                EtherscanDailyRateLimitError,
            ),
        )
        for rate_limit_message, exception_class in rate_limit_message_exceptions:
            with self.subTest(rate_limit_message=rate_limit_message):
                with self.assertRaises(EtherscanRateLimitError) as ctx:
                    EtherscanClientV2._process_response_json(
                        build_error_response_json(rate_limit_message)
                    )
                self.assertIs(type(ctx.exception), exception_class)

    def test_process_response_json_not_found(self):
        self.assertIsNone(
            EtherscanClientV2._process_response_json(
                build_error_response_json("Contract source code not verified")
            )
        )

    def test_process_response_json_temporary_error(self):
        """Timeouts and a busy server raise EtherscanTemporaryError."""
        temporary_error_messages = (
            "Unexpected err, timeout occurred or server too busy. Please try again later",
            "Query Timeout occured. Please select a smaller result dataset",
        )
        for temporary_error_message in temporary_error_messages:
            with (
                self.subTest(temporary_error_message=temporary_error_message),
                self.assertRaises(EtherscanTemporaryError),
            ):
                EtherscanClientV2._process_response_json(
                    build_error_response_json(temporary_error_message)
                )

    def test_process_response_json_permanent_error(self):
        """
        Permanent and unknown errors raise the base EtherscanClientException.

        Permanent errors are the ones that the same query gets again. They do not raise
        a rate limit or a temporary error.
        """
        permanent_error_messages = (
            "Invalid API Key",
            "Too many invalid api key attempts, please try again later",
            (
                "Free API access is not supported for this chain. Please upgrade your api "
                "plan for full chain coverage."
            ),
            (
                "Missing or unsupported chainid parameter (required for v2 api), please "
                "see chainlist for the list of supported chainids"
            ),
            "Error! Missing Or invalid Action name",
            "Error! Invalid address format",
            "Some new Etherscan error",
        )
        for permanent_error_message in permanent_error_messages:
            with self.subTest(permanent_error_message=permanent_error_message):
                with self.assertRaises(EtherscanClientException) as ctx:
                    EtherscanClientV2._process_response_json(
                        build_error_response_json(permanent_error_message)
                    )
                self.assertIs(type(ctx.exception), EtherscanClientException)

    def test_process_response_json_non_object(self):
        """Raise EtherscanConnectionError for JSON that is not a JSON object."""
        for response_json in ([], "error", 1, None):
            with (
                self.subTest(response_json=response_json),
                self.assertRaises(EtherscanConnectionError),
            ):
                EtherscanClientV2._process_response_json(response_json)

    def test_process_response_json_error(self):
        # `result` is null on some errors, the reason is then only in `message`
        with self.assertRaises(EtherscanClientException):
            EtherscanClientV2._process_response_json(
                build_error_response_json(None, message="Invalid API Key")
            )

        # Both null
        with self.assertRaises(EtherscanClientException):
            EtherscanClientV2._process_response_json(
                build_error_response_json(None, message=None)
            )

    def test_build_http_error(self):
        self.assertIsInstance(
            EtherscanClientV2._build_http_error(429), EtherscanRateLimitError
        )
        http_error = EtherscanClientV2._build_http_error(500)
        self.assertIsInstance(http_error, EtherscanHttpError)
        self.assertEqual(http_error.status_code, 500)

    def test_retry_request_rate_limit(self):
        etherscan_client = EtherscanClientV2(EthereumNetwork.MAINNET)
        with (
            mock.patch.object(
                EtherscanClientV2, "_do_request", side_effect=EtherscanRateLimitError
            ) as do_request_mock,
            mock.patch.object(time, "sleep") as sleep_mock,
        ):
            with self.assertRaises(EtherscanRateLimitError):
                etherscan_client._retry_request("https://api.etherscan.io")
            self.assertEqual(do_request_mock.call_count, 3)
            self.assertEqual(sleep_mock.call_count, 2)

            do_request_mock.reset_mock()
            sleep_mock.reset_mock()
            with self.assertRaises(EtherscanRateLimitError):
                etherscan_client._retry_request("https://api.etherscan.io", retry=False)
            self.assertEqual(do_request_mock.call_count, 1)
            sleep_mock.assert_not_called()

    def test_retry_request_daily_rate_limit(self):
        etherscan_client = EtherscanClientV2(EthereumNetwork.MAINNET)
        with (
            mock.patch.object(
                EtherscanClientV2,
                "_do_request",
                side_effect=EtherscanDailyRateLimitError,
            ) as do_request_mock,
            mock.patch.object(time, "sleep") as sleep_mock,
        ):
            with self.assertRaises(EtherscanDailyRateLimitError):
                etherscan_client._retry_request("https://api.etherscan.io")
            self.assertEqual(do_request_mock.call_count, 1)
            sleep_mock.assert_not_called()

    def test_retry_request_connection_error(self):
        # Only the rate limit is retried, a connection error is raised on the first attempt
        etherscan_client = EtherscanClientV2(EthereumNetwork.MAINNET)
        with (
            mock.patch.object(
                EtherscanClientV2, "_do_request", side_effect=EtherscanConnectionError
            ) as do_request_mock,
            mock.patch.object(time, "sleep") as sleep_mock,
        ):
            with self.assertRaises(EtherscanConnectionError):
                etherscan_client._retry_request("https://api.etherscan.io")
            self.assertEqual(do_request_mock.call_count, 1)
            sleep_mock.assert_not_called()

    def test_do_request_connection_error(self):
        etherscan_client = EtherscanClientV2(EthereumNetwork.MAINNET)
        with mock.patch.object(
            etherscan_client.http_session,
            "get",
            side_effect=requests.ConnectionError,
        ):
            with self.assertRaises(EtherscanConnectionError) as ctx:
                etherscan_client._do_request("https://api.etherscan.io")
            # It is also a builtin `ConnectionError`, and the `requests` exception is
            # kept as the cause
            self.assertIsInstance(ctx.exception, ConnectionError)
            self.assertIsInstance(ctx.exception.__cause__, requests.ConnectionError)


class TestAsyncEtherscanClientV2ResponseProcessing(unittest.IsolatedAsyncioTestCase):
    async def test_async_do_request_connection_error(self):
        etherscan_client = AsyncEtherscanClientV2(EthereumNetwork.MAINNET)
        self.addAsyncCleanup(etherscan_client.async_session.close)
        with mock.patch.object(
            etherscan_client.async_session,
            "get",
            side_effect=asyncio.TimeoutError,
        ):
            with self.assertRaises(EtherscanConnectionError) as ctx:
                await etherscan_client._async_do_request("https://api.etherscan.io")
            self.assertIsInstance(ctx.exception, ConnectionError)
            self.assertIsInstance(ctx.exception.__cause__, asyncio.TimeoutError)


@pytest.mark.network
class TestEtherscanClientV2(TestCase):
    @classmethod
    def get_etherscan_api(cls, network: EthereumNetwork):
        etherscan_api_key_variable_name = "ETHERSCAN_API_KEY"
        etherscan_api_key = os.environ.get(etherscan_api_key_variable_name)
        if not etherscan_api_key:
            pytest.skip(f"{etherscan_api_key_variable_name} needs to be defined")

        return EtherscanClientV2(network, api_key=etherscan_api_key)

    @pytest.mark.flaky(reruns=5, reruns_delay=5)
    def test_etherscan_get_abi(self):
        try:
            etherscan_api = self.get_etherscan_api(EthereumNetwork.MAINNET)
            safe_master_copy_abi = sourcify_safe_metadata["output"]["abi"]
            safe_master_copy_address = "0x6851D6fDFAfD08c0295C392436245E5bc78B0185"
            self.assertEqual(
                etherscan_api.get_contract_abi(safe_master_copy_address),
                safe_master_copy_abi,
            )

            contract_metadata = etherscan_api.get_contract_metadata(
                safe_master_copy_address
            )
            if contract_metadata is None:
                self.skipTest("Etherscan did not return the contract metadata")
            self.assertEqual(contract_metadata.name, "GnosisSafe")
            self.assertEqual(contract_metadata.abi, safe_master_copy_abi)
            self.assertIsNone(contract_metadata.implementation)

            random_address = "0xaE32496491b53841efb51829d6f886387708F99a"
            self.assertIsNone(etherscan_api.get_contract_abi(random_address))
            self.assertIsNone(etherscan_api.get_contract_metadata(random_address))
        except ETHERSCAN_TRANSIENT_ERRORS as exc:
            self.skipTest(f"Etherscan not available: {exc}")

    @pytest.mark.flaky(reruns=5, reruns_delay=5)
    def test_etherscan_get_contract_metadata(self):
        try:
            etherscan_api = self.get_etherscan_api(EthereumNetwork.MAINNET)
            proxy_address = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"

            contract_metadata = etherscan_api.get_contract_metadata(proxy_address)
            if contract_metadata is None:
                self.skipTest("Etherscan did not return the contract metadata")
            self.assertEqual(contract_metadata.name, "FiatTokenProxy")
            self.assertEqual(
                contract_metadata.implementation,
                "0x43506849d7c04f9138d1a2050bbf3a0c054402dd",
            )

        except ETHERSCAN_TRANSIENT_ERRORS as exc:
            self.skipTest(f"Etherscan not available: {exc}")

    def test_get_supported_networks_timeout(self):
        """The chainlist request uses the client timeout, so a silent server cannot block it."""
        with (
            mock.patch.object(
                requests, "get", side_effect=requests.exceptions.Timeout
            ) as get_mock,
            self.assertRaises(requests.exceptions.Timeout),
        ):
            EtherscanClientV2.get_supported_networks()
        self.assertEqual(get_mock.call_args.kwargs["timeout"], 10)

        with (
            mock.patch.dict(os.environ, {"ETHERSCAN_CLIENT_REQUEST_TIMEOUT": "3"}),
            mock.patch.object(
                requests, "get", return_value=mock.MagicMock(ok=False)
            ) as get_mock,
        ):
            self.assertEqual(EtherscanClientV2.get_supported_networks(), [])
        self.assertEqual(get_mock.call_args.kwargs["timeout"], 3)

    @pytest.mark.flaky(reruns=5, reruns_delay=5)
    def test_is_supported_network(self):
        self.assertTrue(EtherscanClientV2.is_supported_network(EthereumNetwork.GNOSIS))
        self.assertFalse(
            EtherscanClientV2.is_supported_network(EthereumNetwork.UNKNOWN)
        )

    @pytest.mark.flaky(reruns=5, reruns_delay=5)
    def test_get_base_url(self):
        self.assertEqual(
            EtherscanClientV2(EthereumNetwork.POLYGON).get_base_url(),
            "https://polygonscan.com/",
        )


@pytest.mark.network
class TestAsyncEtherscanClientV2(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def get_etherscan_api(cls, network: EthereumNetwork):
        etherscan_api_key_variable_name = "ETHERSCAN_API_KEY"
        etherscan_api_key = os.environ.get(etherscan_api_key_variable_name)
        if not etherscan_api_key:
            pytest.skip(f"{etherscan_api_key_variable_name} needs to be defined")

        return AsyncEtherscanClientV2(network, api_key=etherscan_api_key)

    @pytest.mark.flaky(reruns=5, reruns_delay=5)
    async def test_async_etherscan_get_abi(self):
        try:
            etherscan_api = self.get_etherscan_api(EthereumNetwork.MAINNET)
            safe_master_copy_abi = sourcify_safe_metadata["output"]["abi"]
            safe_master_copy_address = "0x6851D6fDFAfD08c0295C392436245E5bc78B0185"
            self.assertEqual(
                await etherscan_api.async_get_contract_abi(safe_master_copy_address),
                safe_master_copy_abi,
            )

            contract_metadata = await etherscan_api.async_get_contract_metadata(
                safe_master_copy_address
            )
            if contract_metadata is None:
                self.skipTest("Etherscan did not return the contract metadata")
            self.assertEqual(contract_metadata.name, "GnosisSafe")
            self.assertEqual(contract_metadata.abi, safe_master_copy_abi)

            random_address = "0xaE32496491b53841efb51829d6f886387708F99a"
            self.assertIsNone(
                await etherscan_api.async_get_contract_abi(random_address)
            )
            self.assertIsNone(
                await etherscan_api.async_get_contract_metadata(random_address)
            )
        except ETHERSCAN_TRANSIENT_ERRORS as exc:
            self.skipTest(f"Etherscan not available: {exc}")
