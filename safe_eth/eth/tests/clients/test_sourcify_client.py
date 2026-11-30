import json
import unittest
from contextlib import AbstractContextManager
from typing import Any
from unittest import mock
from unittest.mock import MagicMock

from django.test import TestCase

import aiohttp
import pytest
import requests

from ... import EthereumNetwork
from ...clients import (
    ContractMetadata,
    SourcifyClient,
    SourcifyClientException,
    SourcifyConnectionError,
    SourcifyHttpError,
    SourcifyRateLimitError,
)
from ...clients.sourcify_client import (
    AsyncSourcifyClient,
    SourcifyClientConfigurationProblem,
)
from .test_blockscout_client import AiohttpResponseMock, build_requests_response

SAFE_CONTRACT_ADDRESS = "0x41675C099F32341bf84BFc5382aF534df5C7461a"
SAFE_ABI = [{"inputs": [], "name": "VERSION", "type": "function"}]
FULL_MATCH_BODY = json.dumps(
    {"match": "exact_match", "abi": SAFE_ABI, "compilation": {"name": "Safe"}}
)
PARTIAL_MATCH_BODY = json.dumps(
    {"match": "match", "abi": SAFE_ABI, "compilation": {"name": "Safe"}}
)
# Body of the HTTP 404 that Sourcify returns when the contract is not verified
NOT_VERIFIED_BODY = json.dumps(
    {
        "match": None,
        "creationMatch": None,
        "runtimeMatch": None,
        "chainId": "1",
        "address": SAFE_CONTRACT_ADDRESS,
    }
)
# Bodies of a 404 that does not mean "not verified": an unknown route, a proxy page
# and JSON without the ``match`` field
OTHER_NOT_FOUND_BODIES = (
    json.dumps(
        {"customCode": "route_not_found", "message": "Not found", "errorId": "1"}
    ),
    "<html>404 page not found</html>",
    "[]",
    "{}",
)
# 200 bodies of the contract endpoint that are neither a match nor the "not verified"
# answer
UNEXPECTED_CONTRACT_BODIES = (
    "[]",
    '"ok"',
    "1",
    "null",
    "{}",
    '{"error": "Internal"}',
    '{"match": "exact_match", "abi": "oops"}',
    '{"match": "exact_match", "compilation": ["Safe"]}',
    '{"match": "exact_match", "metadata": {"settings": "oops"}}',
)
# Entries with a chain id that is not a number are skipped
CHAINS_BODY = json.dumps(
    [
        {"chainId": [1], "name": "Wrong chain id"},
        {"chainId": "not a number", "name": "Wrong chain id"},
        {"chainId": 1, "name": "Ethereum Mainnet"},
    ]
)
# Status code returned by Sourcify, with a body that is not the "not verified" one, and
# the exception the client must raise for it
HTTP_ERROR_STATUS_EXCEPTIONS = (
    (400, SourcifyHttpError),
    (403, SourcifyHttpError),
    (404, SourcifyHttpError),
    (429, SourcifyRateLimitError),
    (500, SourcifyHttpError),
    (502, SourcifyHttpError),
    (503, SourcifyHttpError),
)


def is_sourcify_transient_error(exception: BaseException | None) -> bool:
    """
    Errors on the Sourcify side that are out of our control. Network tests skip on
    them, while any other error (e.g. an HTTP 400 after an API change) fails the test
    """
    if isinstance(exception, SourcifyHttpError):
        return exception.status_code >= 500
    return isinstance(exception, (SourcifyConnectionError, SourcifyRateLimitError))


class TestSourcifyClientProcessResponse(unittest.TestCase):
    def test_process_response(self):
        """
        A successful response is decoded
        """
        self.assertEqual(
            SourcifyClient._process_response(200, FULL_MATCH_BODY),
            json.loads(FULL_MATCH_BODY),
        )

    def test_process_response_not_found(self):
        """
        HTTP 404 with the Sourcify "not verified" body is decoded. Any other 404 is an
        error
        """
        self.assertEqual(
            SourcifyClient._process_response(404, NOT_VERIFIED_BODY),
            json.loads(NOT_VERIFIED_BODY),
        )
        for body in OTHER_NOT_FOUND_BODIES:
            with self.subTest(body=body):
                with self.assertRaises(SourcifyHttpError) as ctx:
                    SourcifyClient._process_response(404, body)
                self.assertEqual(ctx.exception.status_code, 404)

    def test_process_response_http_errors(self):
        """
        Any other non ok status raises its exception, with the status code for the
        generic HTTP error
        """
        for status_code, exception_class in HTTP_ERROR_STATUS_EXCEPTIONS:
            with self.subTest(status_code=status_code):
                with self.assertRaises(exception_class) as ctx:
                    SourcifyClient._process_response(status_code, "{}")
                if isinstance(ctx.exception, SourcifyHttpError):
                    self.assertEqual(ctx.exception.status_code, status_code)

    def test_exception_hierarchy(self):
        """
        Every error is a SourcifyClientException, the rate limit can be told from the
        other HTTP errors and the connection error is a builtin ConnectionError
        """
        for exception_class in (
            SourcifyRateLimitError,
            SourcifyHttpError,
            SourcifyConnectionError,
        ):
            self.assertTrue(issubclass(exception_class, SourcifyClientException))
        self.assertFalse(issubclass(SourcifyRateLimitError, SourcifyHttpError))
        self.assertTrue(issubclass(SourcifyConnectionError, ConnectionError))


class TestSourcifyClientRequest(unittest.TestCase):
    def setUp(self):
        with mock.patch.object(SourcifyClient, "is_chain_supported", return_value=True):
            self.sourcify_client = SourcifyClient()

    def patch_session_get(self, **kwargs: Any) -> AbstractContextManager[Any]:
        return mock.patch.object(self.sourcify_client.http_session, "get", **kwargs)

    def test_get_contract_metadata(self):
        """
        A full and a partial match return the contract metadata, a response with no
        match returns None
        """
        with self.patch_session_get(
            return_value=build_requests_response(200, FULL_MATCH_BODY)
        ):
            self.assertEqual(
                self.sourcify_client.get_contract_metadata(SAFE_CONTRACT_ADDRESS),
                ContractMetadata("Safe", SAFE_ABI, False),
            )

        with self.patch_session_get(
            return_value=build_requests_response(200, PARTIAL_MATCH_BODY)
        ):
            self.assertEqual(
                self.sourcify_client.get_contract_metadata(SAFE_CONTRACT_ADDRESS),
                ContractMetadata("Safe", SAFE_ABI, True),
            )

        with self.patch_session_get(
            return_value=build_requests_response(200, '{"match": null}')
        ):
            self.assertIsNone(
                self.sourcify_client.get_contract_metadata(SAFE_CONTRACT_ADDRESS)
            )

        # Null nested fields mean the contract name is not known
        no_name_body = json.dumps(
            {"match": "exact_match", "abi": SAFE_ABI, "metadata": {"settings": None}}
        )
        with self.patch_session_get(
            return_value=build_requests_response(200, no_name_body)
        ):
            self.assertEqual(
                self.sourcify_client.get_contract_metadata(SAFE_CONTRACT_ADDRESS),
                ContractMetadata(None, SAFE_ABI, False),
            )

    def test_get_contract_metadata_not_found(self):
        """
        HTTP 404 with the "not verified" body returns None
        """
        with self.patch_session_get(
            return_value=build_requests_response(404, NOT_VERIFIED_BODY)
        ):
            self.assertIsNone(
                self.sourcify_client.get_contract_metadata(SAFE_CONTRACT_ADDRESS)
            )

    def test_get_contract_metadata_http_error(self):
        """
        A non ok status, also a 404 without the "not verified" body, is raised through
        the sync transport
        """
        for status_code, exception_class in HTTP_ERROR_STATUS_EXCEPTIONS:
            with self.subTest(status_code=status_code):
                with self.patch_session_get(
                    return_value=build_requests_response(status_code, "{}")
                ):
                    with self.assertRaises(exception_class):
                        self.sourcify_client.get_contract_metadata(
                            SAFE_CONTRACT_ADDRESS
                        )

    def test_get_contract_metadata_connection_error(self):
        """
        A connection error, a timeout and a response that is not JSON are raised as
        SourcifyConnectionError
        """
        for transport_exception in (requests.ConnectionError, requests.Timeout):
            with self.subTest(transport_exception=transport_exception):
                with self.patch_session_get(side_effect=transport_exception):
                    with self.assertRaises(SourcifyConnectionError) as ctx:
                        self.sourcify_client.get_contract_metadata(
                            SAFE_CONTRACT_ADDRESS
                        )
                    self.assertIsInstance(ctx.exception.__cause__, transport_exception)

        with self.patch_session_get(
            return_value=build_requests_response(200, "<html>not json</html>")
        ):
            with self.assertRaises(SourcifyConnectionError) as ctx:
                self.sourcify_client.get_contract_metadata(SAFE_CONTRACT_ADDRESS)
            self.assertIsInstance(ctx.exception.__cause__, json.JSONDecodeError)

    def test_get_contract_metadata_unexpected_response(self):
        """
        A 200 response that is neither a match nor the "not verified" answer is raised
        as SourcifyConnectionError
        """
        for body in UNEXPECTED_CONTRACT_BODIES:
            with self.subTest(body=body):
                with self.patch_session_get(
                    return_value=build_requests_response(200, body)
                ):
                    with self.assertRaises(SourcifyConnectionError):
                        self.sourcify_client.get_contract_metadata(
                            SAFE_CONTRACT_ADDRESS
                        )

    def test_is_chain_supported(self):
        """
        The chain list is read from Sourcify
        """
        with self.patch_session_get(
            return_value=build_requests_response(200, CHAINS_BODY)
        ):
            self.assertTrue(self.sourcify_client.is_chain_supported(1))
            self.assertFalse(self.sourcify_client.is_chain_supported(2))

    def test_is_chain_supported_errors(self):
        """
        Any error loading the chain list raises OSError, the error type callers of
        the constructor expect
        """
        responses = (
            build_requests_response(404, "{}"),
            build_requests_response(429, "{}"),
            build_requests_response(500, "{}"),
            build_requests_response(200, "[]"),
            build_requests_response(200, '{"error": "Internal error"}'),
            requests.ConnectionError(),
        )
        for response in responses:
            with self.subTest(response=response):
                SourcifyClient.get_chains.cache_clear()
                with self.patch_session_get(side_effect=[response]):
                    with self.assertRaisesRegex(
                        OSError, "Cannot get chains for SourcifyClient"
                    ):
                        self.sourcify_client.is_chain_supported(1)


class TestAsyncSourcifyClientRequest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        with mock.patch.object(SourcifyClient, "is_chain_supported", return_value=True):
            self.sourcify_client = AsyncSourcifyClient()
        self.addAsyncCleanup(self.sourcify_client.async_session.close)

    def patch_session_get(self, **kwargs: Any) -> AbstractContextManager[Any]:
        return mock.patch.object(self.sourcify_client.async_session, "get", **kwargs)

    async def test_async_get_contract_metadata(self):
        """
        A full match returns the contract metadata
        """
        with self.patch_session_get(
            return_value=AiohttpResponseMock(200, FULL_MATCH_BODY)
        ):
            self.assertEqual(
                await self.sourcify_client.async_get_contract_metadata(
                    SAFE_CONTRACT_ADDRESS
                ),
                ContractMetadata("Safe", SAFE_ABI, False),
            )

    async def test_async_get_contract_metadata_not_found(self):
        """
        HTTP 404 with the "not verified" body returns None
        """
        with self.patch_session_get(
            return_value=AiohttpResponseMock(404, NOT_VERIFIED_BODY)
        ):
            self.assertIsNone(
                await self.sourcify_client.async_get_contract_metadata(
                    SAFE_CONTRACT_ADDRESS
                )
            )

    async def test_async_get_contract_metadata_http_error(self):
        """
        A non ok status, also a 404 without the "not verified" body, is raised through
        the async transport
        """
        for status_code, exception_class in HTTP_ERROR_STATUS_EXCEPTIONS:
            with self.subTest(status_code=status_code):
                with self.patch_session_get(
                    return_value=AiohttpResponseMock(status_code, "{}")
                ):
                    with self.assertRaises(exception_class):
                        await self.sourcify_client.async_get_contract_metadata(
                            SAFE_CONTRACT_ADDRESS
                        )

    async def test_async_get_contract_metadata_connection_error(self):
        """
        A timeout, a connection error and a response that is not JSON are raised as
        SourcifyConnectionError
        """
        for transport_exception in (
            TimeoutError(),
            aiohttp.ClientConnectionError(),
        ):
            with self.subTest(transport_exception=transport_exception):
                with self.patch_session_get(side_effect=transport_exception):
                    with self.assertRaises(SourcifyConnectionError) as ctx:
                        await self.sourcify_client.async_get_contract_metadata(
                            SAFE_CONTRACT_ADDRESS
                        )
                    self.assertIs(ctx.exception.__cause__, transport_exception)

        with self.patch_session_get(
            return_value=AiohttpResponseMock(200, "<html>not json</html>")
        ):
            with self.assertRaises(SourcifyConnectionError) as ctx:
                await self.sourcify_client.async_get_contract_metadata(
                    SAFE_CONTRACT_ADDRESS
                )
            self.assertIsInstance(ctx.exception.__cause__, json.JSONDecodeError)


class TestSourcifyClient(TestCase):
    @mock.patch.object(SourcifyClient, "is_chain_supported")
    def test_init(self, is_chain_supported_mock: MagicMock):
        is_chain_supported_mock.return_value = False
        with self.assertRaises(SourcifyClientConfigurationProblem):
            SourcifyClient(EthereumNetwork.OLYMPIC)

        is_chain_supported_mock.return_value = True
        self.assertIsInstance(SourcifyClient(), SourcifyClient)
        self.assertIsInstance(SourcifyClient(EthereumNetwork.GNOSIS), SourcifyClient)

    @pytest.mark.network
    def test_is_chain_supported(self):
        try:
            sourcify = SourcifyClient()
        except OSError as exc:
            # The constructor raises OSError for any error loading the chain list,
            # the Sourcify error is the cause
            if not is_sourcify_transient_error(exc.__cause__):
                raise
            self.skipTest("Cannot connect to Sourcify")

        self.assertTrue(sourcify.is_chain_supported(EthereumNetwork.MAINNET.value))
        self.assertTrue(sourcify.is_chain_supported(EthereumNetwork.GNOSIS.value))
        self.assertFalse(sourcify.is_chain_supported(2))

    @pytest.mark.network
    @mock.patch.object(SourcifyClient, "is_chain_supported", return_value=True)
    def test_get_contract_metadata(self, is_chain_supported_mock: MagicMock):
        sourcify_client_mainnet = SourcifyClient()
        sourcify_client_sepolia = SourcifyClient(EthereumNetwork.SEPOLIA)
        partial_match_contract_address = "0x000000000000C1CB11D5c062901F32D06248CE48"
        try:
            safe_contract_metadata_mainnet = (
                sourcify_client_mainnet.get_contract_metadata(SAFE_CONTRACT_ADDRESS)
            )
            contract_metadata_sepolia = sourcify_client_sepolia.get_contract_metadata(
                SAFE_CONTRACT_ADDRESS
            )
            token_contract_metadata_mainnet = (
                sourcify_client_mainnet.get_contract_metadata(
                    partial_match_contract_address
                )
            )
        except SourcifyClientException as exc:
            if not is_sourcify_transient_error(exc):
                raise
            self.skipTest("Cannot connect to Sourcify")
        assert safe_contract_metadata_mainnet is not None
        self.assertEqual(safe_contract_metadata_mainnet.name, "Safe")
        self.assertIsInstance(safe_contract_metadata_mainnet.abi, list)
        self.assertTrue(safe_contract_metadata_mainnet.abi)
        self.assertFalse(safe_contract_metadata_mainnet.partial_match)
        self.assertEqual(safe_contract_metadata_mainnet, contract_metadata_sepolia)

        # Sourcify partial match token
        assert token_contract_metadata_mainnet is not None
        self.assertEqual(token_contract_metadata_mainnet.name, "LiquidGasToken")
        self.assertIsInstance(token_contract_metadata_mainnet.abi, list)
        self.assertTrue(token_contract_metadata_mainnet.abi)
        self.assertTrue(token_contract_metadata_mainnet.partial_match)


@pytest.mark.network
class TestAsyncSourcifyClient(unittest.IsolatedAsyncioTestCase):
    @mock.patch.object(SourcifyClient, "is_chain_supported", return_value=True)
    async def test_async_get_contract_metadata(
        self, is_chain_supported_mock: MagicMock
    ):
        sourcify_client_mainnet = AsyncSourcifyClient()
        sourcify_client_sepolia = AsyncSourcifyClient(EthereumNetwork.SEPOLIA)
        partial_match_contract_address = "0x000000000000C1CB11D5c062901F32D06248CE48"
        try:
            safe_contract_metadata_mainnet = (
                await sourcify_client_mainnet.async_get_contract_metadata(
                    SAFE_CONTRACT_ADDRESS
                )
            )
            contract_metadata_sepolia = (
                await sourcify_client_sepolia.async_get_contract_metadata(
                    SAFE_CONTRACT_ADDRESS
                )
            )
            token_contract_metadata_mainnet = (
                await sourcify_client_mainnet.async_get_contract_metadata(
                    partial_match_contract_address
                )
            )
        except SourcifyClientException as exc:
            if not is_sourcify_transient_error(exc):
                raise
            self.skipTest("Cannot connect to Sourcify")
        assert safe_contract_metadata_mainnet is not None
        self.assertEqual(safe_contract_metadata_mainnet.name, "Safe")
        self.assertIsInstance(safe_contract_metadata_mainnet.abi, list)
        self.assertTrue(safe_contract_metadata_mainnet.abi)
        self.assertFalse(safe_contract_metadata_mainnet.partial_match)
        self.assertEqual(safe_contract_metadata_mainnet, contract_metadata_sepolia)

        # Sourcify partial match token
        assert token_contract_metadata_mainnet is not None
        self.assertEqual(token_contract_metadata_mainnet.name, "LiquidGasToken")
        self.assertIsInstance(token_contract_metadata_mainnet.abi, list)
        self.assertTrue(token_contract_metadata_mainnet.abi)
        self.assertTrue(token_contract_metadata_mainnet.partial_match)
