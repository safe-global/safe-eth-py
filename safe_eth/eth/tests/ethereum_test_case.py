import logging
import os

from eth_account import Account
from eth_account.signers.local import LocalAccount
from eth_typing import ChecksumAddress, HexAddress, HexStr
from web3 import Web3
from web3.contract import Contract
from web3.types import TxParams, TxReceipt, Wei

from ..ethereum_client import EthereumClient, get_auto_ethereum_client
from ..multicall import Multicall
from ..typing import EthereumData
from .utils import deploy_erc20, send_tx, wait_for_receipt

logger = logging.getLogger(__name__)


_cached_data = {
    "ethereum_client": None,  # Prevents initializing again
}


class EthereumTestCaseMixin:
    ethereum_client: EthereumClient
    ethereum_node_url: str
    w3: Web3
    ethereum_test_account: LocalAccount
    multicall: Multicall

    @classmethod
    def setUpClass(cls):
        super().setUpClass()

        cls.ethereum_test_account = cls.get_ethereum_test_account()
        # Caching ethereum_client to prevent initializing again
        cls.ethereum_client = _cached_data["ethereum_client"]

        if not cls.ethereum_client:
            cls.ethereum_client = get_auto_ethereum_client()
            Multicall.deploy_contract(cls.ethereum_client, cls.ethereum_test_account)
            _cached_data["ethereum_client"] = cls.ethereum_client

        cls.ethereum_node_url = cls.ethereum_client.ethereum_node_url

        cls.w3 = cls.ethereum_client.w3
        cls.multicall = cls.ethereum_client.multicall
        assert cls.multicall, "Multicall must be defined"

    @classmethod
    def get_ethereum_test_account(cls):
        try:
            from django.conf import settings  # noqa: PLC0415

            key = settings.ETHEREUM_TEST_PRIVATE_KEY
        except ModuleNotFoundError:
            key = os.environ.get(
                "ETHEREUM_TEST_PRIVATE_KEY",
                "b0057716d5917badaf911b193b12b910811c1497b5bada8d7711f758981c3773",  # Test mnemonic account 9
            )
        return Account.from_key(key)

    @property
    def gas_price(self):
        return self.w3.eth.gas_price

    def wait_for_receipt(self, tx_hash: EthereumData) -> TxReceipt:
        return wait_for_receipt(self.w3, tx_hash)

    def send_tx(self, tx: TxParams, account: LocalAccount) -> bytes:
        return send_tx(self.w3, tx, account)

    def send_ether(self, to: str, value: int) -> bytes:
        return send_tx(
            self.w3, {"to": to, "value": Wei(value)}, self.ethereum_test_account
        )

    def create_and_fund_account(
        self, initial_ether: float = 0, initial_wei: int = 0
    ) -> LocalAccount:
        account = Account.create()
        if initial_ether > 0.0 or initial_wei > 0:
            self.send_tx(
                {
                    "to": account.address,
                    "value": Wei(
                        self.w3.to_wei(initial_ether, "ether") + Wei(initial_wei)
                    ),
                },
                self.ethereum_test_account,
            )
        return account

    def deploy_erc20(
        self,
        name: str,
        symbol: str,
        owner: str,
        amount: int,
        decimals: int = 18,
    ) -> Contract:
        return deploy_erc20(
            self.w3,
            self.ethereum_test_account,
            name,
            symbol,
            ChecksumAddress(HexAddress(HexStr(owner))),
            amount,
            decimals=decimals,
        )

    def deploy_example_erc20(self, amount: int, owner: str) -> Contract:
        return deploy_erc20(
            self.w3,
            self.ethereum_test_account,
            "Uxio",
            "UXI",
            ChecksumAddress(HexAddress(HexStr(owner))),
            amount,
        )
