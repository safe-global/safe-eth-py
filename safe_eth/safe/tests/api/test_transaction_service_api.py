import copy
import os
from unittest import mock
from unittest.mock import MagicMock, PropertyMock, patch

from django.test import SimpleTestCase, TestCase

import pytest
from eth_account import Account
from eth_typing import HexStr
from hexbytes import HexBytes

from safe_eth.eth import EthereumClient, EthereumNetwork, EthereumNetworkNotSupported
from safe_eth.eth.tests.ethereum_test_case import EthereumTestCaseMixin
from safe_eth.safe import SafeTx
from safe_eth.safe.api.transaction_service_api import (
    ApiSafeTxHashNotMatchingException,
    TransactionServiceApi,
)
from safe_eth.util.util import to_0x_hex_str

from ...api import SafeAPIException
from ..mocks.mock_transactions import (
    transaction_data_decoded_mock,
    transaction_data_mock,
    transaction_mock,
)


class TestTransactionServiceAPI(EthereumTestCaseMixin, TestCase):
    def setUp(self) -> None:
        safe_transaction_service_api_key_variable_name = (
            "SAFE_TRANSACTION_SERVICE_API_KEY"
        )
        safe_transaction_service_api_key = os.environ.get(
            safe_transaction_service_api_key_variable_name
        )
        if not safe_transaction_service_api_key:
            pytest.skip(
                f"{safe_transaction_service_api_key_variable_name} needs to be defined"
            )

        self.transaction_service_api = TransactionServiceApi(
            EthereumNetwork.GNOSIS, ethereum_client=self.ethereum_client
        )
        self.safe_address = "0xAedF684C1c41B51CbD228116e11484425d2FACB9"

    def test_constructor(self):
        ethereum_network = EthereumNetwork.SEPOLIA
        base_url = "https://safe.global"
        transaction_service_api = TransactionServiceApi(
            ethereum_network,
            ethereum_client=None,
            base_url=base_url,
            api_key="test-api-key",
        )
        self.assertEqual(transaction_service_api.network, ethereum_network)
        self.assertIsNone(transaction_service_api.ethereum_client)
        self.assertEqual(transaction_service_api.base_url, base_url)
        self.assertEqual(transaction_service_api.api_key, "test-api-key")

        ethereum_network = EthereumNetwork.INK
        transaction_service_api_calculated_base_url_with_env_api_key = (
            TransactionServiceApi(ethereum_network)
        )
        self.assertEqual(
            transaction_service_api_calculated_base_url_with_env_api_key.network,
            ethereum_network,
        )
        self.assertIsNone(
            transaction_service_api_calculated_base_url_with_env_api_key.ethereum_client
        )
        self.assertEqual(
            transaction_service_api_calculated_base_url_with_env_api_key.base_url,
            f"{transaction_service_api_calculated_base_url_with_env_api_key.TRANSACTION_SERVICE_BASE_URL}/ink",
        )
        self.assertIsNotNone(
            transaction_service_api_calculated_base_url_with_env_api_key.api_key
        )

        for ethereum_network, short_name in (
            (EthereumNetwork.TEMPO_MAINNET, "tempo"),
            (EthereumNetwork.TEMPO_TESTNET_MODERATO, "tempo-moderato"),
        ):
            transaction_service_api = TransactionServiceApi(ethereum_network)
            self.assertEqual(
                transaction_service_api.base_url,
                f"{transaction_service_api.TRANSACTION_SERVICE_BASE_URL}/{short_name}",
            )

        with self.assertRaises(EthereumNetworkNotSupported):
            TransactionServiceApi(EthereumNetwork.BOBA_NETWORK)

    def test_from_ethereum_client(self):
        with self.assertRaisesMessage(EthereumNetworkNotSupported, "GANACHE"):
            TransactionServiceApi.from_ethereum_client(self.ethereum_client)

        with mock.patch.object(
            EthereumClient, "get_network", return_value=EthereumNetwork.SEPOLIA
        ):
            transaction_service_api = TransactionServiceApi.from_ethereum_client(
                self.ethereum_client, api_key="test-api-key"
            )
            self.assertEqual(
                transaction_service_api.ethereum_client, self.ethereum_client
            )
            self.assertEqual(transaction_service_api.network, EthereumNetwork.SEPOLIA)
            self.assertEqual(
                transaction_service_api.base_url,
                f"{transaction_service_api.TRANSACTION_SERVICE_BASE_URL}/sep",
            )
            self.assertEqual(transaction_service_api.api_key, "test-api-key")

    @pytest.mark.network
    def test_custom_base_url(self):
        ethereum_network = EthereumNetwork.GNOSIS
        transaction_service_api_with_custom_url = TransactionServiceApi(
            ethereum_network,
            ethereum_client=None,
            base_url="https://safe-transaction-gnosis-chain.safe.global",
            api_key=None,
        )
        transactions = transaction_service_api_with_custom_url.get_transactions(
            self.safe_address
        )
        self.assertIsInstance(transactions, list)
        self.assertGreaterEqual(len(transactions), 6)

    def test_data_decoded_to_text(self):
        decoded_data_text = self.transaction_service_api.data_decoded_to_text(
            transaction_data_mock
        )
        self.assertIn(
            "- changeMasterCopy: 0x34CfAC646f301356fAa8B21e94227e3583Fe3F5F",
            decoded_data_text,
        )
        self.assertIn(
            "- setFallbackHandler: 0xd5D82B6aDDc9027B22dCA772Aa68D5d74cdBdF44",
            decoded_data_text,
        )

    @pytest.mark.network
    def test_get_balances(self):
        balances = self.transaction_service_api.get_balances(self.safe_address)
        self.assertIsInstance(balances, list)
        self.assertGreaterEqual(len(balances), 1)

    @pytest.mark.network
    def test_get_transactions(self):
        transactions = self.transaction_service_api.get_transactions(self.safe_address)
        self.assertIsInstance(transactions, list)
        self.assertEqual(len(transactions), 6)

        # Test arguments
        with patch.object(TransactionServiceApi, "_get_request") as mock_get_request:
            self.transaction_service_api.get_transactions(
                self.safe_address, limit=2, nonce__lt=30, failed=False
            )

        expected_url = f"/api/v2/safes/{self.safe_address}/multisig-transactions/?limit=2&nonce__lt=30&failed=False"
        mock_get_request.assert_called_once_with(expected_url)

        # Test valid safe tx has
        with patch.object(
            SafeTx, "safe_version", new_callable=PropertyMock
        ) as mock_safe_version:
            mock_safe_version.return_value = "1.4.1"
            safe_tx_hash = (
                "0x06c88df42a8ab64b2b2c5e2b5c8c4df384c267b39929a8416d1518db23f91783"
            )
            transactions = self.transaction_service_api.get_transactions(
                self.safe_address, safe_tx_hash=safe_tx_hash
            )
            self.assertIsInstance(transactions, list)
            self.assertEqual(len(transactions), 1)

        # Test invalid safe tx hash
        with (
            patch.object(TransactionServiceApi, "_get_request") as mock_get_request,
            patch.object(
                SafeTx, "safe_version", new_callable=PropertyMock
            ) as mock_safe_version,
        ):
            mock_safe_version.return_value = "1.4.1"
            mock_get_request.return_value.ok = True
            mock_get_request.return_value.json = MagicMock(
                return_value={"results": [transaction_mock]}
            )

            safe_tx_invalid_hash = (
                "0x06c88df42a8ab64b2b2c5e2b5c8c4df384c267b39929a8416d1518db23f90000"
            )
            with self.assertRaises(ApiSafeTxHashNotMatchingException) as context:
                self.transaction_service_api.get_transactions(
                    self.safe_address, safe_tx_hash=safe_tx_invalid_hash
                )
            safe_tx_hash_expected = transaction_mock.get("safeTxHash")
            self.assertIn(
                f"API safe-tx-hash: {safe_tx_invalid_hash} doesn't match the calculated safe-tx-hash: {safe_tx_hash_expected}",
                str(context.exception),
            )

    @pytest.mark.network
    def test_get_safes_for_owner(self):
        owner_address = "0x3066786706Ff0B6e71044e55074dBAE7D01573cB"
        safes = self.transaction_service_api.get_safes_for_owner(owner_address)
        self.assertListEqual(safes, [self.safe_address])

    def test_get_safe_transaction(self):
        safe_tx_hash = HexBytes(
            "0x06c88df42a8ab64b2b2c5e2b5c8c4df384c267b39929a8416d1518db23f91783"
        )
        with (
            patch.object(TransactionServiceApi, "_get_request") as mock_get_request,
            patch.object(
                SafeTx, "safe_version", new_callable=PropertyMock
            ) as mock_safe_version,
        ):
            mock_safe_version.return_value = "1.4.1"
            mock_get_request.return_value.ok = True
            mock_get_request.return_value.json = MagicMock(
                return_value=transaction_mock
            )

            safe_tx, tx_hash = self.transaction_service_api.get_safe_transaction(
                safe_tx_hash
            )
            self.assertEqual(safe_tx.tx_hash, tx_hash)
            self.assertEqual(safe_tx.safe_version, "1.4.1")
            self.assertEqual(safe_tx.safe_tx_hash, safe_tx_hash)

            # Test not executed tx
            not_executed_transaction_mock = copy.deepcopy(transaction_mock)
            not_executed_transaction_mock["transactionHash"] = None
            mock_get_request.return_value.json = MagicMock(
                return_value=not_executed_transaction_mock
            )
            safe_tx, tx_hash = self.transaction_service_api.get_safe_transaction(
                safe_tx_hash
            )
            self.assertIsNone(tx_hash)
            self.assertIsNone(safe_tx.tx_hash)

            # Test invalid safe tx hash
            safe_tx_invalid_hash = HexBytes(
                "0x06c88df42a8ab64b2b2c5e2b5c8c4df384c267b39929a8416d1518db23f90000"
            )
            with self.assertRaises(ApiSafeTxHashNotMatchingException) as context:
                self.transaction_service_api.get_safe_transaction(safe_tx_invalid_hash)

            safe_tx_hash_expected = transaction_mock.get("safeTxHash")

            self.assertIn(
                f"API safe-tx-hash: {to_0x_hex_str(safe_tx_invalid_hash)} doesn't match the calculated safe-tx-hash: {safe_tx_hash_expected}",
                str(context.exception),
            )

            # Test response not ok
            mock_get_request.return_value.ok = False
            with self.assertRaises(SafeAPIException) as context:
                self.transaction_service_api.get_safe_transaction(safe_tx_hash)
            self.assertIn(
                f"Cannot get transaction with safe-tx-hash={to_0x_hex_str(safe_tx_hash)}:",
                str(context.exception),
            )

    def test_remove_delegate(self):
        with patch.object(
            TransactionServiceApi, "_delete_request"
        ) as mock_delete_request:
            delegate_address = Account().create().address
            delegator_account = Account().create()
            message_hash = self.transaction_service_api.create_delegate_message_hash(
                delegate_address
            )
            signature = to_0x_hex_str(
                HexBytes(delegator_account.unsafe_sign_hash(message_hash).signature)
            )
            self.transaction_service_api.remove_delegate(
                delegate_address, delegator_account.address, signature
            )

            expected_url = f"/api/v2/delegates/{delegate_address}/"
            expected_payload = {
                "delegator": delegator_account.address,
                "signature": signature,
            }
            mock_delete_request.assert_called_once_with(expected_url, expected_payload)

            self.transaction_service_api.remove_delegate(
                delegate_address,
                delegator_account.address,
                signature,
                self.safe_address,
            )

            expected_payload = {
                "safe": self.safe_address,
                "delegator": delegator_account.address,
                "signature": signature,
            }
            mock_delete_request.assert_called_with(expected_url, expected_payload)

    def test_add_delegate(self):
        with patch.object(TransactionServiceApi, "_post_request") as mock_post_request:
            delegate_address = Account().create().address
            delegator_account = Account().create()
            message_hash = self.transaction_service_api.create_delegate_message_hash(
                delegate_address
            )
            signature = to_0x_hex_str(
                HexBytes(delegator_account.unsafe_sign_hash(message_hash).signature)
            )
            label = "test label"
            self.transaction_service_api.add_delegate(
                delegate_address, delegator_account.address, label, signature
            )

            expected_url = "/api/v2/delegates/"
            expected_payload = {
                "delegate": delegate_address,
                "delegator": delegator_account.address,
                "signature": signature,
                "label": label,
            }
            mock_post_request.assert_called_once_with(expected_url, expected_payload)

            self.transaction_service_api.add_delegate(
                delegate_address,
                delegator_account.address,
                label,
                signature,
                self.safe_address,
            )

            expected_payload = {
                "safe": self.safe_address,
                "delegate": delegate_address,
                "delegator": delegator_account.address,
                "signature": signature,
                "label": label,
            }
            mock_post_request.assert_called_with(expected_url, expected_payload)

    def test_decode_data(self):
        with patch.object(TransactionServiceApi, "_post_request") as mock_post_request:
            mock_post_request.return_value.ok = True
            mock_post_request.return_value.json = MagicMock(
                return_value=transaction_data_decoded_mock
            )
            data = HexStr(
                "0x095ea7b3000000000000000000000000e6fc577e87f7c977c4393300417dcc592d90acf8ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff"
            )
            to_address = "0x4127839cdf4F73d9fC9a2C2861d8d1799e9DF40C"
            decoded_data = self.transaction_service_api.decode_data(data, to_address)
            expected_url = "/api/v1/data-decoder/"
            expected_payload = {"data": to_0x_hex_str(HexBytes(data)), "to": to_address}
            mock_post_request.assert_called_once_with(expected_url, expected_payload)
            self.assertEqual(decoded_data.get("method"), "approve")
            self.assertEqual(decoded_data.get("parameters")[0].get("name"), "spender")
            self.assertEqual(decoded_data.get("parameters")[1].get("name"), "value")

            # Test response not ok
            mock_post_request.return_value.ok = False
            with self.assertRaises(SafeAPIException) as context:
                self.transaction_service_api.decode_data(data, to_address)
            self.assertIn(
                "Cannot decode tx data:",
                str(context.exception),
            )


class TestTransactionServiceAPIEnvironment(SimpleTestCase):
    # Not part of TestTransactionServiceAPI, as its setUp skips every test when
    # SAFE_TRANSACTION_SERVICE_API_KEY is not set

    def test_constructor_reads_environment_variables(self):
        """Explicit args win over env vars, env vars win over the defaults, and the env API key is only used on the Safe Transaction Service host."""
        with mock.patch.dict(
            os.environ,
            {
                "SAFE_TRANSACTION_SERVICE_API_KEY": "env-api-key",
                "SAFE_TRANSACTION_SERVICE_REQUEST_TIMEOUT": "25",
            },
        ):
            transaction_service_api = TransactionServiceApi(EthereumNetwork.SEPOLIA)
            self.assertEqual(transaction_service_api.api_key, "env-api-key")
            self.assertEqual(transaction_service_api.request_timeout, 25)

            transaction_service_api = TransactionServiceApi(
                EthereumNetwork.SEPOLIA, api_key="test-api-key", request_timeout=5
            )
            self.assertEqual(transaction_service_api.api_key, "test-api-key")
            self.assertEqual(transaction_service_api.request_timeout, 5)

            # The Safe API key from the environment must not reach a custom service
            transaction_service_api = TransactionServiceApi(
                EthereumNetwork.SEPOLIA, base_url="https://custom-tx-service.example"
            )
            self.assertIsNone(transaction_service_api.api_key)

            transaction_service_api = TransactionServiceApi(
                EthereumNetwork.SEPOLIA,
                base_url="https://custom-tx-service.example",
                api_key="custom-api-key",
            )
            self.assertEqual(transaction_service_api.api_key, "custom-api-key")

            # An empty base_url means the default Safe service, so the env API key is used
            transaction_service_api = TransactionServiceApi(
                EthereumNetwork.SEPOLIA, base_url=""
            )
            self.assertEqual(
                transaction_service_api.base_url,
                f"{TransactionServiceApi.TRANSACTION_SERVICE_BASE_URL}/sep",
            )
            self.assertEqual(transaction_service_api.api_key, "env-api-key")

            # A base_url on the Safe Transaction Service host, e.g. for a chain missing in
            # NETWORK_SHORTNAME, uses the env API key
            transaction_service_api = TransactionServiceApi(
                EthereumNetwork.SEPOLIA,
                base_url=f"{TransactionServiceApi.TRANSACTION_SERVICE_BASE_URL}/new-chain",
            )
            self.assertEqual(transaction_service_api.api_key, "env-api-key")

            # Same host with another scheme, or a host that only starts like it, is not the Safe service
            for not_safe_base_url in (
                "http://api.safe.global/tx-service/sep",
                "https://api.safe.global.attacker.example/tx-service/sep",
                "https://attacker.example/api.safe.global/tx-service/sep",
                "https://api.safe.global@attacker.example/tx-service/sep",
            ):
                with self.subTest(base_url=not_safe_base_url):
                    transaction_service_api = TransactionServiceApi(
                        EthereumNetwork.SEPOLIA, base_url=not_safe_base_url
                    )
                    self.assertIsNone(transaction_service_api.api_key)

        with mock.patch.dict(os.environ, clear=True):
            transaction_service_api = TransactionServiceApi(EthereumNetwork.SEPOLIA)
            self.assertIsNone(transaction_service_api.api_key)
            self.assertEqual(transaction_service_api.request_timeout, 10)

        # docker-compose sets an empty value for `VAR=${VAR}` when VAR is not set
        with mock.patch.dict(
            os.environ, {"SAFE_TRANSACTION_SERVICE_REQUEST_TIMEOUT": ""}
        ):
            transaction_service_api = TransactionServiceApi(EthereumNetwork.SEPOLIA)
            self.assertEqual(transaction_service_api.request_timeout, 10)

    def test_from_ethereum_client_reads_api_key_from_environment(self):
        """from_ethereum_client uses the env API key when none is provided, and an explicit one wins."""
        ethereum_client = MagicMock(spec=EthereumClient)
        ethereum_client.get_network.return_value = EthereumNetwork.SEPOLIA
        with mock.patch.dict(
            os.environ, {"SAFE_TRANSACTION_SERVICE_API_KEY": "env-api-key"}
        ):
            transaction_service_api = TransactionServiceApi.from_ethereum_client(
                ethereum_client
            )
            self.assertEqual(transaction_service_api.api_key, "env-api-key")

            transaction_service_api = TransactionServiceApi.from_ethereum_client(
                ethereum_client, api_key="test-api-key"
            )
            self.assertEqual(transaction_service_api.api_key, "test-api-key")
