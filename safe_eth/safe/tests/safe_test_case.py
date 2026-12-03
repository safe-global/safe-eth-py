import logging
import os
from collections.abc import Callable
from typing import Any, ClassVar
from unittest import TestCase

from eth_account import Account
from eth_typing import ChecksumAddress
from hexbytes import HexBytes
from web3.contract import Contract
from web3.exceptions import Web3RPCError
from web3.types import RPCEndpoint, Wei

from safe_eth.eth.constants import (
    NULL_ADDRESS,
    SAFE_SINGLETON_FACTORY_ADDRESS,
    SAFE_SINGLETON_FACTORY_DEPLOYER_ADDRESS,
)
from safe_eth.eth.contracts import (
    get_compatibility_fallback_handler_contract,
    get_extensible_fallback_handler_contract,
    get_multi_send_contract,
    get_proxy_factory_contract,
    get_safe_V1_0_0_contract,
    get_safe_V1_1_1_contract,
    get_safe_V1_3_0_contract,
    get_safe_V1_4_1_contract,
    get_safe_V1_5_0_contract,
    get_sign_message_lib_contract,
    get_simulate_tx_accessor_V1_4_1_contract,
    get_simulate_tx_accessor_V1_5_0_contract,
)
from safe_eth.eth.exceptions import ContractAlreadyDeployed
from safe_eth.eth.tests.ethereum_test_case import EthereumTestCaseMixin
from safe_eth.eth.tests.utils import send_tx, wait_for_receipt
from safe_eth.eth.utils import get_empty_tx_params
from safe_eth.safe import Safe
from safe_eth.safe.multi_send import MultiSend
from safe_eth.safe.proxy_factory import ProxyFactory, ProxyFactoryV141, ProxyFactoryV150

from ..compatibility_fallback_handler import (
    CompatibilityFallbackHandlerV130,
    CompatibilityFallbackHandlerV141,
    CompatibilityFallbackHandlerV150,
)
from ..extensible_fallback_handler import ExtensibleFallbackHandlerV150
from ..safe import SafeV001, SafeV100, SafeV111, SafeV130, SafeV141, SafeV150

logger = logging.getLogger(__name__)

# Runtime code of the Safe Singleton Factory (CREATE2 with the first 32 bytes of
# calldata as salt and the rest as init code). It is the code returned by the init
# code of the presigned tx in `_send_safe_singleton_factory_presigned_tx`
SAFE_SINGLETON_FACTORY_RUNTIME_CODE = (
    "0x7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffe0"
    "3601600081602082378035828234f58015156039578182fd5b8082525050506014600cf3"
)


class SafeTestCaseMixin(EthereumTestCaseMixin, TestCase):
    compatibility_fallback_handler_V1_5_0: Contract
    compatibility_fallback_handler_V1_4_1: Contract
    compatibility_fallback_handler_V1_3_0: Contract
    extensible_fallback_handler_V1_5_0: Contract
    multi_send: MultiSend
    multi_send_contract: Contract
    proxy_factory: ProxyFactory
    proxy_factory_contract: Contract
    proxy_factory_V1_4_1: ProxyFactoryV141
    safe_contract_V1_5_0: Contract
    safe_contract_V1_4_1: Contract
    safe_contract_V0_0_1: Contract
    safe_contract_V1_0_0: Contract
    safe_contract_V1_1_1: Contract
    safe_contract_V1_3_0: Contract
    safe_contract_address: ChecksumAddress
    simulate_tx_accessor_V1_4_1: Contract
    simulate_tx_accessor_V1_5_0: Contract

    contract_deployers: ClassVar[dict[str, Callable[..., Any]]] = {
        "safe_V0_0_1": SafeV001.deploy_contract,
        "safe_V1_0_0": SafeV100.deploy_contract,
        "safe_V1_1_1": SafeV111.deploy_contract,
        "safe_V1_3_0": SafeV130.deploy_contract,
        "safe_V1_4_1": SafeV141.deploy_contract,
        "safe_V1_5_0": SafeV150.deploy_contract,
        "compatibility_fallback_handler_V1_3_0": CompatibilityFallbackHandlerV130.deploy_contract,
        "compatibility_fallback_handler_V1_4_1": CompatibilityFallbackHandlerV141.deploy_contract,
        "compatibility_fallback_handler_V1_5_0": CompatibilityFallbackHandlerV150.deploy_contract,
        "extensible_fallback_handler_V1_5_0": ExtensibleFallbackHandlerV150.deploy_contract,
        "simulate_tx_accessor_V1_4_1": SafeV141.deploy_simulate_tx_accessor,
        "simulate_tx_accessor_V1_5_0": SafeV150.deploy_simulate_tx_accessor,
        "proxy_factory": ProxyFactoryV150.deploy_contract,
        "proxy_factory_V1_4_1": ProxyFactoryV141.deploy_contract,
        "multi_send_V1_5_0": MultiSend.deploy_contract,
    }

    contract_addresses: ClassVar[dict[str, ChecksumAddress]] = {}

    @property
    def safe_contract(self):
        """Last Safe Contract available."""
        return self.safe_contract_V1_5_0

    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        cls.deploy_safe_singleton_factory()

        if not cls.contract_addresses:
            # First time mixin is called, deploy Safe contracts
            for key, function in cls.contract_deployers.items():
                try:
                    cls.contract_addresses[key] = function(
                        cls.ethereum_client, cls.ethereum_test_account
                    ).contract_address
                except ContractAlreadyDeployed as e:
                    cls.contract_addresses[key] = e.address

        cls.configure_django_settings()
        cls.configure_envvars()

        cls.compatibility_fallback_handler_V1_5_0 = (
            get_compatibility_fallback_handler_contract(
                cls.w3, cls.contract_addresses["compatibility_fallback_handler_V1_5_0"]
            )
        )
        cls.compatibility_fallback_handler_V1_4_1 = (
            get_compatibility_fallback_handler_contract(
                cls.w3, cls.contract_addresses["compatibility_fallback_handler_V1_4_1"]
            )
        )
        cls.compatibility_fallback_handler_V1_3_0 = (
            get_compatibility_fallback_handler_contract(
                cls.w3, cls.contract_addresses["compatibility_fallback_handler_V1_3_0"]
            )
        )
        cls.extensible_fallback_handler_V1_5_0 = (
            get_extensible_fallback_handler_contract(
                cls.w3, cls.contract_addresses["extensible_fallback_handler_V1_5_0"]
            )
        )
        cls.simulate_tx_accessor_V1_5_0 = get_simulate_tx_accessor_V1_5_0_contract(
            cls.w3, cls.contract_addresses["simulate_tx_accessor_V1_5_0"]
        )
        cls.simulate_tx_accessor_V1_4_1 = get_simulate_tx_accessor_V1_4_1_contract(
            cls.w3, cls.contract_addresses["simulate_tx_accessor_V1_4_1"]
        )
        cls.safe_contract_V1_5_0 = get_safe_V1_5_0_contract(
            cls.w3, cls.contract_addresses["safe_V1_5_0"]
        )
        cls.safe_contract_V1_4_1 = get_safe_V1_4_1_contract(
            cls.w3, cls.contract_addresses["safe_V1_4_1"]
        )
        cls.safe_contract_V1_3_0 = get_safe_V1_3_0_contract(
            cls.w3, cls.contract_addresses["safe_V1_3_0"]
        )
        cls.safe_contract_V1_1_1 = get_safe_V1_1_1_contract(
            cls.w3, cls.contract_addresses["safe_V1_1_1"]
        )
        cls.safe_contract_V1_0_0 = get_safe_V1_0_0_contract(
            cls.w3, cls.contract_addresses["safe_V1_0_0"]
        )
        cls.safe_contract_V0_0_1 = get_safe_V1_0_0_contract(
            cls.w3, cls.contract_addresses["safe_V0_0_1"]
        )
        cls.proxy_factory_contract = get_proxy_factory_contract(
            cls.w3, cls.contract_addresses["proxy_factory"]
        )
        cls.proxy_factory = ProxyFactory(
            cls.proxy_factory_contract.address, cls.ethereum_client
        )
        cls.proxy_factory_contract_V_1_4_1 = get_proxy_factory_contract(
            cls.w3, cls.contract_addresses["proxy_factory_V1_4_1"]
        )
        cls.proxy_factory_V1_4_1 = ProxyFactoryV141(
            cls.proxy_factory_contract_V_1_4_1.address, cls.ethereum_client
        )
        cls.multi_send_contract = get_multi_send_contract(
            cls.w3, cls.contract_addresses["multi_send_V1_5_0"]
        )
        cls.multi_send = MultiSend(
            cls.ethereum_client, address=cls.multi_send_contract.address
        )

    @classmethod
    def configure_django_settings(cls):
        """
        Configure settings for django based applications.

        :return:
        """
        try:
            from django.conf import settings  # noqa: PLC0415

            settings.SAFE_CONTRACT_ADDRESS = cls.contract_addresses["safe_V1_5_0"]
            settings.SAFE_DEFAULT_CALLBACK_HANDLER = cls.contract_addresses[
                "compatibility_fallback_handler_V1_5_0"
            ]
            settings.SAFE_MULTISEND_ADDRESS = cls.contract_addresses[
                "multi_send_V1_5_0"
            ]
            settings.SAFE_PROXY_FACTORY_ADDRESS = cls.contract_addresses[
                "proxy_factory"
            ]
            settings.SAFE_V0_0_1_CONTRACT_ADDRESS = cls.contract_addresses[
                "safe_V0_0_1"
            ]
            settings.SAFE_V1_0_0_CONTRACT_ADDRESS = cls.contract_addresses[
                "safe_V1_0_0"
            ]
            settings.SAFE_V1_1_1_CONTRACT_ADDRESS = cls.contract_addresses[
                "safe_V1_1_1"
            ]
            settings.SAFE_V1_3_0_CONTRACT_ADDRESS = cls.contract_addresses[
                "safe_V1_3_0"
            ]
            settings.SAFE_V1_4_1_CONTRACT_ADDRESS = cls.contract_addresses[
                "safe_V1_4_1"
            ]
            settings.SAFE_V1_5_0_CONTRACT_ADDRESS = cls.contract_addresses[
                "safe_V1_5_0"
            ]
            settings.SAFE_SIMULATE_TX_ACCESSOR = cls.contract_addresses[
                "simulate_tx_accessor_V1_5_0"
            ]
            settings.SAFE_VALID_CONTRACT_ADDRESSES = {
                settings.SAFE_CONTRACT_ADDRESS,
                settings.SAFE_V1_4_1_CONTRACT_ADDRESS,
                settings.SAFE_V1_3_0_CONTRACT_ADDRESS,
                settings.SAFE_V1_1_1_CONTRACT_ADDRESS,
                settings.SAFE_V1_0_0_CONTRACT_ADDRESS,
                settings.SAFE_V0_0_1_CONTRACT_ADDRESS,
            }

        except ModuleNotFoundError:
            logger.info("Django library is not installed")

    @classmethod
    def configure_envvars(cls):
        """
        Configure environment variables.

        :return:
        """
        os.environ["SAFE_SIMULATE_TX_ACCESSOR_ADDRESS"] = cls.contract_addresses[
            "simulate_tx_accessor_V1_4_1"
        ]

    @classmethod
    def deploy_safe_singleton_factory(cls) -> bool:
        """
        Deploy Safe Singleton Factory for deterministic deployments and faster tests.

        Tests are faster due to being able to check quickly if contracts are deployed in
        their expected addresses.

        Expected factory address: 0x914d7Fec6aaC8cd542e72Bca78B30650d45643d7

        On anvil the factory code is set with ``anvil_setCode``, as the presigned
        deployment tx has a fixed gas limit of 100k, which runs out of gas on Amsterdam
        (EIP-8037). Other nodes (e.g. ganache, still used by downstream projects) get the
        presigned tx with `1337` chainId, from deployer
        0xE1CB04A0fA36DdD16a06ea828007E35e1a3cBC37.

        :return: `True` if deployed, `False` otherwise
        """
        if cls.ethereum_client.get_singleton_factory_address():
            return False

        try:
            cls.w3.manager.request_blocking(
                RPCEndpoint("anvil_setCode"),
                [SAFE_SINGLETON_FACTORY_ADDRESS, SAFE_SINGLETON_FACTORY_RUNTIME_CODE],
            )
        except Web3RPCError as e:
            # Nodes without the method return -32601 or name it in the error
            # (ganache returns -32700)
            error_code = (e.rpc_response or {}).get("error", {}).get("code")
            if error_code != -32601 and "anvil_setCode" not in str(e):
                raise
            cls._send_safe_singleton_factory_presigned_tx()

        # Clear cached empty singleton factory
        cls.ethereum_client.clear_cache()

        return True

    @classmethod
    def _send_safe_singleton_factory_presigned_tx(cls) -> None:
        raw_tx = HexBytes(
            "0xf8a78085174876e800830186a08080b853604580600e600039806000f350fe7fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffe03601600081602082378035828234f58015156039578182fd5b8082525050506014600cf3820a96a0460c6ea9b8f791e5d9e67fbf2c70aba92bf88591c39ac3747ea1bedc2ef1750ca04b08a4b5cea15a56276513da7a0c0b34f16e89811d5dd911efba5f8625a921cc"
        )
        send_tx(
            cls.w3,
            {
                "to": SAFE_SINGLETON_FACTORY_DEPLOYER_ADDRESS,
                "value": Wei(10000000000000000),
            },
            cls.ethereum_test_account,
        )
        tx_hash = cls.ethereum_client.send_raw_transaction(raw_tx)
        tx_receipt = wait_for_receipt(cls.w3, tx_hash)
        assert tx_receipt["status"] == 1

    def deploy_test_safe(self, *args, **kwargs) -> Safe:
        """
        Deploy the last available Safe.

        :param args:
        :param kwargs:
        :return: Deploy last available Safe
        """
        return self.deploy_test_safe_v1_5_0(*args, **kwargs)

    def _deploy_test_safe(
        self,
        initializer: bytes,
        master_copy_address: ChecksumAddress,
        initial_funding_wei: Wei | None = None,
    ) -> Safe:
        """
        Deploy a Safe given the initializer and master copy (internal method).

        :param initializer:
        :param master_copy_address:
        :param initial_funding_wei: If provided, funds will be sent to the Safe
        :return: A deployed Safe
        """
        ethereum_tx_sent = self.proxy_factory.deploy_proxy_contract_with_nonce(
            self.ethereum_test_account,
            master_copy_address,
            initializer=initializer,
        )
        assert ethereum_tx_sent.contract_address is not None
        self.wait_for_receipt(ethereum_tx_sent.tx_hash)
        safe = Safe(  # type: ignore[abstract]
            ethereum_tx_sent.contract_address,
            self.ethereum_client,
            simulate_tx_accessor_address=self.simulate_tx_accessor_V1_4_1.address,
        )

        if initial_funding_wei:
            self.send_ether(safe.address, initial_funding_wei)

        return safe

    def _deploy_new_test_safe(
        self,
        master_copy_version: str,
        master_copy_address: ChecksumAddress,
        number_owners: int = 3,
        threshold: int | None = None,
        owners: list[ChecksumAddress] | None = None,
        initial_funding_wei: int = 0,
        fallback_handler: ChecksumAddress | None = None,
    ) -> Safe:
        """
        Deploy Safes from 1.1.1 to 1.5.0, as setup method didn't change.

        Internal method.

        :param master_copy_version:
        :param master_copy_address:
        :param number_owners:
        :param threshold:
        :param owners:
        :param initial_funding_wei:
        :param fallback_handler:
        :return: A deployed Safe
        """
        fallback_handler = (
            fallback_handler or self.compatibility_fallback_handler_V1_5_0.address
        )
        owners = (
            owners
            if owners
            else [Account.create().address for _ in range(number_owners)]
        )
        if not threshold:
            threshold = len(owners) - 1 if len(owners) > 1 else 1
        to = NULL_ADDRESS
        data = b""
        payment_token = NULL_ADDRESS
        payment = 0
        payment_receiver = NULL_ADDRESS
        initializer = HexBytes(
            self.safe_contract_V1_5_0.functions.setup(
                owners,
                threshold,
                to,
                data,
                fallback_handler,
                payment_token,
                payment,
                payment_receiver,
            ).build_transaction(get_empty_tx_params())["data"]
        )

        safe = self._deploy_test_safe(
            initializer,
            master_copy_address,
            initial_funding_wei=Wei(initial_funding_wei),
        )

        self.assertEqual(safe.retrieve_version(), master_copy_version)
        self.assertEqual(safe.retrieve_threshold(), threshold)
        self.assertCountEqual(safe.retrieve_owners(), owners)

        return safe

    def deploy_test_safe_v1_5_0(
        self,
        number_owners: int = 3,
        threshold: int | None = None,
        owners: list[ChecksumAddress] | None = None,
        initial_funding_wei: int = 0,
        fallback_handler: ChecksumAddress | None = None,
    ) -> Safe:
        """
        Deploy a Safe v1.5.0.

        :param number_owners:
        :param threshold:
        :param owners:
        :param initial_funding_wei:
        :param fallback_handler:
        :return:
        """
        return self._deploy_new_test_safe(
            "1.5.0",
            self.safe_contract_V1_5_0.address,
            number_owners=number_owners,
            threshold=threshold,
            owners=owners,
            initial_funding_wei=initial_funding_wei,
            fallback_handler=fallback_handler
            or self.compatibility_fallback_handler_V1_5_0.address,
        )

    def deploy_test_safe_v1_4_1(
        self,
        number_owners: int = 3,
        threshold: int | None = None,
        owners: list[ChecksumAddress] | None = None,
        initial_funding_wei: int = 0,
        fallback_handler: ChecksumAddress | None = None,
    ) -> Safe:
        """
        Deploy a Safe v1.4.1.

        :param number_owners:
        :param threshold:
        :param owners:
        :param initial_funding_wei:
        :param fallback_handler:
        :return:
        """
        return self._deploy_new_test_safe(
            "1.4.1",
            self.safe_contract_V1_4_1.address,
            number_owners=number_owners,
            threshold=threshold,
            owners=owners,
            initial_funding_wei=initial_funding_wei,
            fallback_handler=fallback_handler
            or self.compatibility_fallback_handler_V1_4_1.address,
        )

    def deploy_test_safe_v1_3_0(
        self,
        number_owners: int = 3,
        threshold: int | None = None,
        owners: list[ChecksumAddress] | None = None,
        initial_funding_wei: int = 0,
        fallback_handler: ChecksumAddress | None = None,
    ) -> Safe:
        """
        Deploy a Safe v1.3.0.

        :param number_owners:
        :param threshold:
        :param owners:
        :param initial_funding_wei:
        :param fallback_handler:
        :return:
        """
        return self._deploy_new_test_safe(
            "1.3.0",
            self.safe_contract_V1_3_0.address,
            number_owners=number_owners,
            threshold=threshold,
            owners=owners,
            initial_funding_wei=initial_funding_wei,
            fallback_handler=fallback_handler
            or self.compatibility_fallback_handler_V1_3_0.address,
        )

    def deploy_test_safe_v1_1_1(
        self,
        number_owners: int = 3,
        threshold: int | None = None,
        owners: list[ChecksumAddress] | None = None,
        initial_funding_wei: int = 0,
        fallback_handler: ChecksumAddress | None = NULL_ADDRESS,
    ) -> Safe:
        return self._deploy_new_test_safe(
            "1.1.1",
            self.safe_contract_V1_1_1.address,
            number_owners=number_owners,
            threshold=threshold,
            owners=owners,
            initial_funding_wei=initial_funding_wei,
            fallback_handler=fallback_handler,
        )

    def deploy_test_safe_v1_0_0(
        self,
        number_owners: int = 3,
        threshold: int | None = None,
        owners: list[ChecksumAddress] | None = None,
        initial_funding_wei: int = 0,
    ) -> Safe:
        owners = (
            owners
            if owners
            else [Account.create().address for _ in range(number_owners)]
        )
        if not threshold:
            threshold = len(owners) - 1 if len(owners) > 1 else 1
        to = NULL_ADDRESS
        data = b""
        payment_token = NULL_ADDRESS
        payment = 0
        payment_receiver = NULL_ADDRESS
        initializer = HexBytes(
            self.safe_contract_V1_0_0.functions.setup(
                owners, threshold, to, data, payment_token, payment, payment_receiver
            ).build_transaction(get_empty_tx_params())["data"]
        )
        safe = self._deploy_test_safe(
            initializer,
            self.safe_contract_V1_0_0.address,
            initial_funding_wei=Wei(initial_funding_wei),
        )

        self.assertEqual(safe.retrieve_version(), "1.0.0")
        self.assertEqual(safe.retrieve_threshold(), threshold)
        self.assertCountEqual(safe.retrieve_owners(), owners)

        return safe

    def deploy_example_transaction_guard(self) -> ChecksumAddress | None:
        """
        Deploy an example transaction guard.

        :return: An example DebugTransactionGuard (from safe contracts v1.4.1) supporting IERC165
        """
        bytecode = "0x608060405234801561001057600080fd5b50610929806100206000396000f3fe608060405234801561001057600080fd5b50600436106100505760003560e01c806301ffc9a71461005357806375f0bb52146100b657806393271368146102be578063ddbdba63146102f857610051565b5b005b61009e6004803603602081101561006957600080fd5b8101908080357bffffffffffffffffffffffffffffffffffffffffffffffffffffffff1916906020019092919050505061033a565b60405180821515815260200191505060405180910390f35b6102bc60048036036101608110156100cd57600080fd5b81019080803573ffffffffffffffffffffffffffffffffffffffff169060200190929190803590602001909291908035906020019064010000000081111561011457600080fd5b82018360208201111561012657600080fd5b8035906020019184600183028401116401000000008311171561014857600080fd5b91908080601f016020809104026020016040519081016040528093929190818152602001838380828437600081840152601f19601f820116905080830192505050505050509192919290803560ff169060200190929190803590602001909291908035906020019092919080359060200190929190803573ffffffffffffffffffffffffffffffffffffffff169060200190929190803573ffffffffffffffffffffffffffffffffffffffff1690602001909291908035906020019064010000000081111561021657600080fd5b82018360208201111561022857600080fd5b8035906020019184600183028401116401000000008311171561024a57600080fd5b91908080601f016020809104026020016040519081016040528093929190818152602001838380828437600081840152601f19601f820116905080830192505050505050509192919290803573ffffffffffffffffffffffffffffffffffffffff16906020019092919050505061040c565b005b6102f6600480360360408110156102d457600080fd5b81019080803590602001909291908035151590602001909291905050506107de565b005b6103246004803603602081101561030e57600080fd5b81019080803590602001909291905050506108db565b6040518082815260200191505060405180910390f35b60007fe6d7a83a000000000000000000000000000000000000000000000000000000007bffffffffffffffffffffffffffffffffffffffffffffffffffffffff1916827bffffffffffffffffffffffffffffffffffffffffffffffffffffffff1916148061040557507f01ffc9a7000000000000000000000000000000000000000000000000000000007bffffffffffffffffffffffffffffffffffffffffffffffffffffffff1916827bffffffffffffffffffffffffffffffffffffffffffffffffffffffff1916145b9050919050565b600080600033905060018173ffffffffffffffffffffffffffffffffffffffff1663affed0e06040518163ffffffff1660e01b815260040160206040518083038186803b15801561045c57600080fd5b505afa158015610470573d6000803e3d6000fd5b505050506040513d602081101561048657600080fd5b81019080805190602001909291905050500392508073ffffffffffffffffffffffffffffffffffffffff1663d8d11f788f8f8f8f8f8f8f8f8f8d6040518b63ffffffff1660e01b8152600401808b73ffffffffffffffffffffffffffffffffffffffff1681526020018a81526020018060200189600181111561050557fe5b81526020018881526020018781526020018681526020018573ffffffffffffffffffffffffffffffffffffffff1681526020018473ffffffffffffffffffffffffffffffffffffffff16815260200183815260200182810382528a818151815260200191508051906020019080838360005b83811015610592578082015181840152602081019050610577565b50505050905090810190601f1680156105bf5780820380516001836020036101000a031916815260200191505b509b50505050505050505050505060206040518083038186803b1580156105e557600080fd5b505afa1580156105f9573d6000803e3d6000fd5b505050506040513d602081101561060f57600080fd5b8101908080519060200190929190505050915050803373ffffffffffffffffffffffffffffffffffffffff167fa65fef32cd19a6639a4bf7a6d196f132c151e4f0bbd2706f7f831b3a778e1ac08f8f8f8f8f60008f118a8d8d604051808a73ffffffffffffffffffffffffffffffffffffffff1681526020018981526020018060200188600181111561069e57fe5b81526020018781526020018615158152602001858152602001806020018473ffffffffffffffffffffffffffffffffffffffff16815260200183810383528a818151815260200191508051906020019080838360005b8381101561070f5780820151818401526020810190506106f4565b50505050905090810190601f16801561073c5780820380516001836020036101000a031916815260200191505b50838103825285818151815260200191508051906020019080838360005b8381101561077557808201518184015260208101905061075a565b50505050905090810190601f1680156107a25780820380516001836020036101000a031916815260200191505b509b50505050505050505050505060405180910390a3816000808381526020019081526020016000208190555050505050505050505050505050565b6000806000848152602001908152602001600020549050600081141561086c576040517f08c379a00000000000000000000000000000000000000000000000000000000081526004018080602001828103825260138152602001807f436f756c64206e6f7420676574206e6f6e63650000000000000000000000000081525060200191505060405180910390fd5b60008060008581526020019081526020016000208190555080833373ffffffffffffffffffffffffffffffffffffffff167f0dcc0fb56a30b6fe6b188f45b47369bc7f3c928a9748e245a79fc3f54ddd05688560405180821515815260200191505060405180910390a4505050565b6000602052806000526040600020600091509050548156fea26469706673582212206b4220320ac3fc43010ac2089f4931c4c383ca9873db22b0040a28af93142dd864736f6c63430007060033"
        guard_contract = self.w3.eth.contract(abi=[], bytecode=bytecode)
        tx_hash = guard_contract.constructor().transact(
            {"from": self.w3.eth.accounts[0]}
        )
        tx_receipt = self.wait_for_receipt(tx_hash)
        assert tx_receipt["status"] == 1, "Problem deploying example guard"
        return tx_receipt["contractAddress"]

    def deploy_example_module_guard(self) -> ChecksumAddress | None:
        """
        Deploy an example module guard.

        :return: An example DelegateCallTransactionGuard that implements both ITransactionGuard and IModuleGuard
        This guard supports both transaction guard and module guard interfaces with ERC165 support.

        From safe-smart-account v1.5.0 examples/guards/DelegateCallTransactionGuard.sol
        Compiled with solc 0.7.6

        The guard allows delegate calls only to a specified target address.
        For testing, we use NULL_ADDRESS as the target (allows all targets).
        """
        # DelegateCallTransactionGuard bytecode (compiled with solc 0.7.6)
        # Constructor takes one address parameter (target)
        bytecode = "0x60a060405234801561001057600080fd5b506040516109913803806109918339818101604052602081101561003357600080fd5b81019080805190602001909291905050508073ffffffffffffffffffffffffffffffffffffffff1660808173ffffffffffffffffffffffffffffffffffffffff1660601b815250505060805160601c6108ee6100a3600039806105de528061062852806107e752506108ee6000f3fe608060405234801561001057600080fd5b50600436106100665760003560e01c806301ffc9a714610069578063250d6a91146100cc5780632acc37aa14610100578063728c29721461013a57806375f0bb5214610260578063932713681461046857610067565b5b005b6100b46004803603602081101561007f57600080fd5b8101908080357bffffffffffffffffffffffffffffffffffffffffffffffffffffffff191690602001909291905050506104a2565b60405180821515815260200191505060405180910390f35b6100d46105dc565b604051808273ffffffffffffffffffffffffffffffffffffffff16815260200191505060405180910390f35b6101386004803603604081101561011657600080fd5b8101908080359060200190929190803515159060200190929190505050610600565b005b61024a600480360360a081101561015057600080fd5b81019080803573ffffffffffffffffffffffffffffffffffffffff169060200190929190803590602001909291908035906020019064010000000081111561019757600080fd5b8201836020820111156101a957600080fd5b803590602001918460018302840111640100000000831117156101cb57600080fd5b91908080601f016020809104026020016040519081016040528093929190818152602001838380828437600081840152601f19601f820116905080830192505050505050509192919290803560ff169060200190929190803573ffffffffffffffffffffffffffffffffffffffff169060200190929190505050610604565b6040518082815260200191505060405180910390f35b610466600480360361016081101561027757600080fd5b81019080803573ffffffffffffffffffffffffffffffffffffffff16906020019092919080359060200190929190803590602001906401000000008111156102be57600080fd5b8201836020820111156102d057600080fd5b803590602001918460018302840111640100000000831117156102f257600080fd5b91908080601f016020809104026020016040519081016040528093929190818152602001838380828437600081840152601f19601f820116905080830192505050505050509192919290803560ff169060200190929190803590602001909291908035906020019092919080359060200190929190803573ffffffffffffffffffffffffffffffffffffffff169060200190929190803573ffffffffffffffffffffffffffffffffffffffff169060200190929190803590602001906401000000008111156103c057600080fd5b8201836020820111156103d257600080fd5b803590602001918460018302840111640100000000831117156103f457600080fd5b91908080601f016020809104026020016040519081016040528093929190818152602001838380828437600081840152601f19601f820116905080830192505050505050509192919290803573ffffffffffffffffffffffffffffffffffffffff1690602001909291905050506107c5565b005b6104a06004803603604081101561047e57600080fd5b81019080803590602001909291908035151590602001909291905050506108b4565b005b60007fe6d7a83a000000000000000000000000000000000000000000000000000000007bffffffffffffffffffffffffffffffffffffffffffffffffffffffff1916827bffffffffffffffffffffffffffffffffffffffffffffffffffffffff1916148061056d57507f58401ed8000000000000000000000000000000000000000000000000000000007bffffffffffffffffffffffffffffffffffffffffffffffffffffffff1916827bffffffffffffffffffffffffffffffffffffffffffffffffffffffff1916145b806105d557507f01ffc9a7000000000000000000000000000000000000000000000000000000007bffffffffffffffffffffffffffffffffffffffffffffffffffffffff1916827bffffffffffffffffffffffffffffffffffffffffffffffffffffffff1916145b9050919050565b7f000000000000000000000000000000000000000000000000000000000000000081565b5050565b600060018081111561061257fe5b83600181111561061e57fe5b14158061067657507f000000000000000000000000000000000000000000000000000000000000000073ffffffffffffffffffffffffffffffffffffffff168673ffffffffffffffffffffffffffffffffffffffff16145b6106e8576040517f08c379a00000000000000000000000000000000000000000000000000000000081526004018080602001828103825260178152602001807f546869732063616c6c206973207265737472696374656400000000000000000081525060200191505060405180910390fd5b8585858585604051602001808673ffffffffffffffffffffffffffffffffffffffff1660601b815260140185815260200184805190602001908083835b602083106107485780518252602082019150602081019050602083039250610725565b6001836020036101000a03801982511681845116808217855250505050505090500183600181111561077657fe5b60f81b81526001018273ffffffffffffffffffffffffffffffffffffffff1660601b81526014019550505050505060405160208183030381529060405280519060200120905095945050505050565b6001808111156107d157fe5b8860018111156107dd57fe5b14158061083557507f000000000000000000000000000000000000000000000000000000000000000073ffffffffffffffffffffffffffffffffffffffff168b73ffffffffffffffffffffffffffffffffffffffff16145b6108a7576040517f08c379a00000000000000000000000000000000000000000000000000000000081526004018080602001828103825260178152602001807f546869732063616c6c206973207265737472696374656400000000000000000081525060200191505060405180910390fd5b5050505050505050505050565b505056fea2646970667358221220a51abd16563e9e56357c855ea40af8c28fdcad2c399b5492e1ca81391adb125f64736f6c63430007060033"

        # ABI for constructor (takes address parameter)
        abi = [
            {
                "inputs": [
                    {"internalType": "address", "name": "target", "type": "address"}
                ],
                "stateMutability": "nonpayable",
                "type": "constructor",
            }
        ]

        guard_contract = self.w3.eth.contract(abi=abi, bytecode=bytecode)
        # Use NULL_ADDRESS as target (allows all delegate calls for testing)
        tx_hash = guard_contract.constructor(NULL_ADDRESS).transact(
            {"from": self.w3.eth.accounts[0]}
        )
        tx_receipt = self.wait_for_receipt(tx_hash)
        assert tx_receipt["status"] == 1, "Problem deploying example module guard"
        return tx_receipt["contractAddress"]

    def deploy_sign_message_lib(self) -> ChecksumAddress | None:
        """
        Deploy sign message lib.

        :return: Deployed address
        """
        contract = get_sign_message_lib_contract(self.ethereum_client.w3)
        tx_hash = contract.constructor().transact({"from": self.w3.eth.accounts[0]})
        tx_receipt = self.wait_for_receipt(tx_hash)
        assert tx_receipt["status"] == 1, "Problem deploying sign message lib"
        return tx_receipt["contractAddress"]
